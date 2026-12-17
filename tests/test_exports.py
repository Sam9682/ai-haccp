"""Pure unit tests for services/exports (task 4.12). No database needed.
Req 17.1 to 17.8, 6.8.
"""
import csv
import io
import json
import sys
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest
from hypothesis import given, strategies as st

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "backend"))
from services import exports as ex  # noqa: E402
from services.context import Membership, Role, TenantContext  # noqa: E402
from services.errors import ErrorCode, ServiceError  # noqa: E402

D0, D1 = date(2026, 1, 1), date(2026, 1, 31)
NOW = datetime(2026, 2, 1, 12, 0, tzinfo=timezone.utc)


def _ctx(role=Role.MANAGER, can_export=False, scopes=("haccp.export",)):
    return TenantContext(
        user_id=7, organization_id=1, memberships=(Membership(role, 5, can_export),),
        scopes=frozenset(scopes), tenant_establishment_ids=frozenset({5}),
    )


class _Result:
    def __init__(self, rows=()):
        self.rows = list(rows)

    def mappings(self):
        return self

    def all(self):
        return self.rows

    def first(self):
        return self.rows[0] if self.rows else None


class _FakeUow:
    """Records statements. `answers` maps a SQL fragment to the rows to return."""

    def __init__(self, ctx, answers=None):
        self.ctx = ctx
        self.answers = answers or {}
        self.statements = []

    def execute(self, sql, params=None):
        self.statements.append((str(sql), params or {}))
        for fragment, rows in self.answers.items():
            if fragment in str(sql):
                return _Result(rows)
        return _Result()


def _temp_row(i, **kw):
    row = {n: None for n, _ in ex.REGISTERS["temperatures"]}
    row.update(record_id=i, measured_date=date(2026, 1, 2), equipment="Frigo", effective=True,
               temperature=Decimal("-18.00"), compliant=True)
    row.update(kw)
    return row


# --------------------------------------------------------------------------- CSV


def test_csv_format_crlf_no_bom_and_header_order():
    data = ex.render_csv("temperatures", [_temp_row(1)])
    assert not data.startswith(b"\xef\xbb\xbf")
    lines = data.decode("utf-8").split("\r\n")
    assert lines[0] == ",".join(n for n, _ in ex.REGISTERS["temperatures"])
    assert lines[-1] == ""  # CRLF after the last row
    assert "\n" not in data.decode().replace("\r\n", "")


def test_csv_numeric_untouched_text_guarded():
    row = _temp_row(1, equipment="=SUM(A1)", correction_reason="-oops", temperature=Decimal("-18.00"))
    rows = list(csv.DictReader(io.StringIO(ex.render_csv("temperatures", [row]).decode(), newline="")))
    assert rows[0]["temperature"] == "-18.00"
    assert rows[0]["equipment"] == "'=SUM(A1)"
    assert rows[0]["correction_reason"] == "'-oops"
    assert rows[0]["compliant"] == "yes" and rows[0]["effective"] == "yes"


def test_csv_quotes_commas_quotes_and_newlines():
    row = _temp_row(1, equipment='a,"b"\nc')
    parsed = list(csv.DictReader(io.StringIO(ex.render_csv("temperatures", [row]).decode(), newline="")))
    assert parsed[0]["equipment"] == 'a,"b"\nc'


@given(st.lists(st.text(max_size=20), max_size=15))
def test_csv_roundtrip_row_count_and_guard(values):
    rows = [_temp_row(i + 1, equipment=v) for i, v in enumerate(values)]
    parsed = list(csv.DictReader(io.StringIO(ex.render_csv("temperatures", rows).decode(), newline="")))
    assert len(parsed) == len(rows)
    for p, v in zip(parsed, values):
        assert p["equipment"] == ex.guard_formula(v)


def test_guard_prefixes():
    for bad in ("=1", "+1", "-1", "@a", "\tx", "\rx"):
        assert ex.guard_formula(bad) == "'" + bad
    assert ex.guard_formula("Frigo") == "Frigo" and ex.guard_formula("") == ""


# --------------------------------------------------------------------------- chains, JSON, PDF


def test_link_chains_marks_effective_and_reason():
    rows = [
        {"record_id": 1, "supersedes_id": None, "superseded_by": None},
        {"record_id": 2, "supersedes_id": 1, "superseded_by": None},
        {"record_id": 3, "supersedes_id": None, "superseded_by": 9},  # successor outside period
    ]
    out = ex._link_chains(rows, {2: "erreur de saisie"})
    assert [r["effective"] for r in out] == [False, True, False]
    assert out[0]["superseded_by"] == 2 and out[2]["superseded_by"] == 9
    assert out[1]["correction_reason"] == "erreur de saisie"


def test_json_mirrors_rows_and_is_repeatable():
    rows = ex.shape_rows("temperatures", [_temp_row(1), _temp_row(2, supersedes_id=1, effective=False)])
    a = ex.render_json("temperatures", rows, establishment_id=5, start_date=D0, end_date=D1)
    b = ex.render_json("temperatures", rows, establishment_id=5, start_date=D0, end_date=D1)
    assert a == b
    body = json.loads(a)
    assert body["row_count"] == 2 and [r["record_id"] for r in body["rows"]] == [1, 2]
    assert body["rows"][0]["temperature"] == -18.0 and body["rows"][1]["effective"] is False


def test_pdf_is_valid_and_repeatable():
    pytest.importorskip("reportlab")
    rows = ex.shape_rows("incidents", [{"incident_id": 1, "title": "<b>x</b> & y"}])
    a = ex.render_pdf("incidents", rows, establishment_id=5, start_date=D0, end_date=D1)
    b = ex.render_pdf("incidents", rows, establishment_id=5, start_date=D0, end_date=D1)
    assert a.startswith(b"%PDF") and a == b


# --------------------------------------------------------------------------- permission, validation


def test_operator_without_export_right_is_refused_before_any_read():
    uow = _FakeUow(_ctx(Role.OPERATOR, can_export=False))
    with pytest.raises(ServiceError) as err:
        ex.build_export(uow, 5, "temperatures", D0, D1, "csv")
    assert err.value.code is ErrorCode.ACCESS_DENIED
    assert uow.statements == []


def test_missing_scope_is_refused():
    uow = _FakeUow(_ctx(scopes=()))
    with pytest.raises(ServiceError) as err:
        ex.build_export(uow, 5, "temperatures", D0, D1, "csv")
    assert err.value.details["reason"] == "SCOPE_MISSING"


@pytest.mark.parametrize("ctx", [_ctx(Role.MANAGER), _ctx(Role.CLIENT_ADMIN), _ctx(Role.OPERATOR, True)])
def test_allowed_roles_build_an_export(ctx):
    uow = _FakeUow(ctx, {"FROM establishments": [("Europe/Paris",)]})
    out = ex.build_export(uow, 5, "incidents", D0, D1, "csv")
    assert out.row_count == 0 and out.content.startswith(b"incident_id,")


@pytest.mark.parametrize("args", [("bogus", "csv", D0, D1), ("incidents", "xml", D0, D1),
                                  ("incidents", "csv", D1, D0)])
def test_invalid_parameters(args):
    reg, fmt, s, e = args
    with pytest.raises(ServiceError) as err:
        ex.build_export(_FakeUow(_ctx()), 5, reg, s, e, fmt)
    assert err.value.code is ErrorCode.MISSING_CONFIGURATION


def test_temperature_export_returns_every_stored_row():
    stored = [
        {"record_id": 1, "measured_date": D0, "supersedes_id": None, "equipment": "F"},
        {"record_id": 2, "measured_date": D0, "supersedes_id": 1, "equipment": "F"},
    ]
    uow = _FakeUow(_ctx(), {
        "FROM establishments": [("Europe/Paris",)],
        "AND is_governed IS TRUE": stored,
        "FROM record_corrections": [{"correction_id": 2, "reason": "typo"}],
    })
    out = ex.build_export(uow, 5, "temperatures", D0, D1, "csv")
    parsed = list(csv.DictReader(io.StringIO(out.content.decode(), newline="")))
    assert out.row_count == len(stored) == len(parsed)
    assert [p["effective"] for p in parsed] == ["no", "yes"]
    assert parsed[1]["correction_reason"] == "typo" and parsed[0]["superseded_by"] == "2"


# --------------------------------------------------------------------------- delivery


def _export(fmt="csv", size=10):
    return ex.ExportFile("incidents", fmt, b"x" * size, ex.MEDIA_TYPES[fmt], "f." + fmt, 3, 5, D0, D1)


@pytest.fixture
def audit(monkeypatch):
    events = []
    monkeypatch.setattr(ex, "write_event", lambda uow, ctx, action, **kw: events.append((action, kw)))
    return events


def test_inline_up_to_limit_and_audit(audit):
    uow = _FakeUow(_ctx())
    res = ex.store_and_audit(uow, _export(size=10), inline_max=10, now=NOW)
    assert res["delivery"] == "inline" and res["content"] == "x" * 10
    assert not any("export_files" in s for s, _ in uow.statements)
    assert len(audit) == 1 and audit[0][0] == "export_register"
    assert audit[0][1]["details"]["row_count"] == 3


def test_over_limit_and_pdf_use_single_use_hashed_token(audit):
    for exp in (_export(size=11), _export("pdf", 1)):
        uow = _FakeUow(_ctx())
        res = ex.store_and_audit(uow, exp, inline_max=10, now=NOW, base_url="https://h/")
        assert res["delivery"] == "url" and "content" not in res
        token = res["url"].removeprefix("https://h/exports/")
        assert len(token) >= 43  # 256 bits in base64url
        sql, params = next(s for s in uow.statements if "export_files" in s[0])
        assert params["h"] == ex.hash_token(token) and token not in json.dumps(params, default=str)
        assert params["x"] == NOW + timedelta(minutes=10)
        assert (params["o"], params["u"]) == (1, 7)
    assert len(audit) == 2


def test_inline_max_bytes_env():
    assert ex.inline_max_bytes({}) == ex.DEFAULT_INLINE_MAX_BYTES
    assert ex.inline_max_bytes({"EXPORT_INLINE_MAX_BYTES": "5"}) == 5
    assert ex.inline_max_bytes({"EXPORT_INLINE_MAX_BYTES": "abc"}) == ex.DEFAULT_INLINE_MAX_BYTES


def test_consume_download_is_conditional_and_bound():
    uow = _FakeUow(_ctx(), {"UPDATE export_files": [(b"data", "text/csv")]})
    assert ex.consume_download(uow, "tok", now=NOW) == {"content": b"data", "media_type": "text/csv"}
    sql, params = uow.statements[0]
    assert "downloaded_at IS NULL" in sql and "expires_at > :now" in sql
    assert params["h"] == ex.hash_token("tok") and (params["o"], params["u"]) == (1, 7)
    # no row (used, expired, other user) -> None
    assert ex.consume_download(_FakeUow(_ctx()), "tok", now=NOW) is None
    assert ex.consume_download(_FakeUow(_ctx()), "", now=NOW) is None
