"""Register export (Req 17.1 to 17.8, 6.8).

Five registers (temperatures, cleanings, incidents, corrective actions, modification
history) in CSV, JSON and PDF.

- Rows come only from the database, read in one read-only REPEATABLE READ transaction,
  so a whole export sees one snapshot (Req 17.4). Nothing is built from conversation.
- CSV: UTF-8 without BOM, RFC 4180 quoting, CRLF, one header row, fixed column order,
  deterministic row order. Text columns that start with `=`, `+`, `-`, `@`, tab or CR get
  a leading apostrophe. Numeric, date, time and boolean columns are never altered, so
  `-18.00` stays numeric.
- The temperatures and cleanings registers hold every stored row of the period: originals
  and corrections, with `effective`, `supersedes_id`, `superseded_by` and
  `correction_reason`, so the effective value and the history are both visible
  (Req 17.6, 17.8).
- Delivery (Req 17.5): CSV and JSON up to EXPORT_INLINE_MAX_BYTES come back inline. Larger
  files and every PDF are stored in `export_files` under the SHA-256 of a 256-bit random
  token. The token is bound to user and tenant, valid 10 minutes, good for one download.
- Permission is checked first (Manager, Client_Admin, or an Operator with `can_export`).
  Each export writes one audit event. A refusal is audited in its own transaction.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import secrets
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from typing import Any, Iterable, Mapping, Optional, Sequence

from .audit import write_event, write_failure_event
from .context import TenantContext, check_permission
from .errors import ErrorCode, ServiceError
from .uow import UnitOfWork, unit_of_work

__all__ = [
    "DEFAULT_INLINE_MAX_BYTES",
    "DOWNLOAD_TOKEN_TTL",
    "ExportFile",
    "FORMATS",
    "REGISTERS",
    "build_export",
    "consume_download",
    "export_register",
    "generate_token",
    "guard_formula",
    "hash_token",
    "inline_max_bytes",
    "render_csv",
    "render_json",
    "render_pdf",
    "shape_rows",
    "store_and_audit",
]

DEFAULT_INLINE_MAX_BYTES = 200 * 1024
DOWNLOAD_TOKEN_TTL = timedelta(minutes=10)

FORMATS = ("csv", "json", "pdf")
MEDIA_TYPES = {
    "csv": "text/csv; charset=utf-8",
    "json": "application/json; charset=utf-8",
    "pdf": "application/pdf",
}

# Column kinds: "text" columns get the formula guard, every other kind is left alone.
_T, _N, _D = "text", "num", "other"

REGISTERS: Mapping[str, tuple] = {
    "temperatures": (
        ("record_id", _N), ("measured_date", _D), ("measured_time", _D), ("measured_at", _D),
        ("recorded_at", _D), ("equipment_id", _N), ("equipment", _T), ("temperature", _N),
        ("threshold_min", _N), ("threshold_max", _N), ("compliant", _D), ("deviation", _N),
        ("policy_version", _N), ("recorded_by", _N), ("source", _T), ("supersedes_id", _N),
        ("superseded_by", _N), ("effective", _D), ("correction_reason", _T),
    ),
    "cleanings": (
        ("record_id", _N), ("measured_date", _D), ("measured_time", _D), ("measured_at", _D),
        ("recorded_at", _D), ("zone_id", _N), ("zone", _T), ("result", _T),
        ("observations", _T), ("policy_version", _N), ("performed_by", _N), ("source", _T),
        ("supersedes_id", _N), ("superseded_by", _N), ("effective", _D),
        ("correction_reason", _T),
    ),
    "incidents": (
        ("incident_id", _N), ("created_at", _D), ("source_record_type", _T),
        ("source_record_id", _N), ("title", _T), ("description", _T), ("severity", _T),
        ("category", _T), ("status", _T), ("deviation", _N), ("has_corrective_action", _D),
        ("closed_by", _N), ("closed_at", _D), ("closure_treatment", _T),
    ),
    "corrective_actions": (
        ("action_id", _N), ("incident_id", _N), ("declared_at", _D), ("performed_at", _D),
        ("description", _T), ("product_disposition", _T), ("verification_record_type", _T),
        ("verification_record_id", _N), ("declared_by", _N),
    ),
    "modification_history": (
        ("correction_id", _N), ("corrected_at", _D), ("record_type", _T),
        ("original_record_id", _N), ("correcting_record_id", _N), ("reason", _T),
        ("corrected_by", _N),
    ),
}
_BOOL_COLUMNS = frozenset({"compliant", "effective", "has_corrective_action"})
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


# --------------------------------------------------------------------------- pure helpers


def inline_max_bytes(environ: Optional[Mapping[str, str]] = None) -> int:
    env = os.environ if environ is None else environ
    try:
        value = int(str(env.get("EXPORT_INLINE_MAX_BYTES", "")).strip())
    except ValueError:
        return DEFAULT_INLINE_MAX_BYTES
    return value if value >= 0 else DEFAULT_INLINE_MAX_BYTES


def guard_formula(value: str) -> str:
    """Prefix an apostrophe to a text value a spreadsheet could read as a formula."""
    return "'" + value if value.startswith(_FORMULA_PREFIXES) else value


def generate_token() -> str:
    """256 random bits, URL-safe."""
    return secrets.token_urlsafe(32)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _utc_iso(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def _plain(name: str, value: Any) -> Any:
    """Normalize a database value to a JSON-able Python value (None stays None)."""
    if value is None:
        return None
    if name in _BOOL_COLUMNS:
        return bool(value)
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, datetime):
        return _utc_iso(value)
    if isinstance(value, (date, time)):
        return value.isoformat()
    return value


def _cell(name: str, kind: str, value: Any) -> str:
    """Text of one CSV or PDF cell."""
    if value is None:
        return ""
    if name in _BOOL_COLUMNS:
        return "yes" if value else "no"
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, float):
        return repr(value)
    if isinstance(value, datetime):
        return _utc_iso(value)
    if isinstance(value, (date, time)):
        return value.isoformat()
    text = str(value)
    return guard_formula(text) if kind == _T else text


def _validate(register_type: str, fmt: str, start: date, end: date) -> None:
    problems = []
    if register_type not in REGISTERS:
        problems.append({"path": "register_type", "problem": "INVALID_VALUE"})
    if fmt not in FORMATS:
        problems.append({"path": "format", "problem": "INVALID_VALUE"})
    if not isinstance(start, date) or isinstance(start, datetime):
        problems.append({"path": "start_date", "problem": "INVALID_VALUE"})
    if not isinstance(end, date) or isinstance(end, datetime):
        problems.append({"path": "end_date", "problem": "INVALID_VALUE"})
    if not problems and start > end:
        problems.append({"path": "start_date", "problem": "AFTER_END_DATE"})
    if problems:
        raise ServiceError(
            ErrorCode.MISSING_CONFIGURATION,
            "Paramètres d'export invalides.",
            {"fields": problems},
        )


def _link_chains(rows: list, reasons: Mapping[Any, Any]) -> list:
    """Add `superseded_by`, `effective` and `correction_reason` to record rows.

    A row is superseded when another stored row points at it through `supersedes_id`.
    The reference may fall outside the exported period, so it is computed over the rows
    read for the whole chain (see `_chain_links`), passed in `reasons` and `rows`.
    """
    successor: dict = {}
    for r in rows:
        sid = r.get("supersedes_id")
        if sid is not None:
            # Lowest id wins when two rows claim the same predecessor, so the output is stable.
            successor[sid] = min(successor.get(sid, r["record_id"]), r["record_id"])
    out = []
    for r in rows:
        row = dict(r)
        row["superseded_by"] = successor.get(r["record_id"], r.get("superseded_by"))
        row["effective"] = row["superseded_by"] is None
        row["correction_reason"] = reasons.get(r["record_id"])
        out.append(row)
    return out


def shape_rows(register_type: str, rows: Iterable[Mapping[str, Any]]) -> list:
    """Project rows onto the fixed column order of the register (missing keys become None)."""
    names = [c[0] for c in REGISTERS[register_type]]
    return [{n: r.get(n) for n in names} for r in rows]


# --------------------------------------------------------------------------- renderers


def render_csv(register_type: str, rows: Sequence[Mapping[str, Any]]) -> bytes:
    """CSV bytes: UTF-8, no BOM, RFC 4180 quoting, CRLF, one header row."""
    columns = REGISTERS[register_type]
    buf = io.StringIO(newline="")
    writer = csv.writer(buf, dialect="excel", lineterminator="\r\n", quoting=csv.QUOTE_MINIMAL)
    writer.writerow([c[0] for c in columns])
    for r in rows:
        writer.writerow([_cell(n, k, r.get(n)) for n, k in columns])
    return buf.getvalue().encode("utf-8")


def render_json(
    register_type: str, rows: Sequence[Mapping[str, Any]], *, establishment_id: int,
    start_date: date, end_date: date,
) -> bytes:
    """JSON mirror of the CSV rows, same order. Holds no generation time, so it is repeatable."""
    names = [c[0] for c in REGISTERS[register_type]]
    body = {
        "register_type": register_type,
        "establishment_id": establishment_id,
        "period": {"start_date": start_date.isoformat(), "end_date": end_date.isoformat()},
        "columns": names,
        "row_count": len(rows),
        "rows": [{n: _plain(n, r.get(n)) for n in names} for r in rows],
    }
    return json.dumps(body, ensure_ascii=False, indent=2).encode("utf-8")


def render_pdf(
    register_type: str, rows: Sequence[Mapping[str, Any]], *, establishment_id: int,
    start_date: date, end_date: date,
) -> bytes:
    """PDF of the same rows (reportlab). `invariant=1` removes dates and random ids."""
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A3, landscape
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
    from xml.sax.saxutils import escape

    columns = REGISTERS[register_type]
    styles = getSampleStyleSheet()
    cell_style = ParagraphStyle("cell", parent=styles["BodyText"], fontSize=6, leading=7)
    head_style = ParagraphStyle("head", parent=cell_style, fontName="Helvetica-Bold")

    data = [[Paragraph(escape(n), head_style) for n, _ in columns]]
    for r in rows:
        # No formula guard in a PDF: nobody opens it in a spreadsheet.
        data.append([
            Paragraph(escape(_cell(n, _D, r.get(n))), cell_style) for n, _ in columns
        ])
    table = Table(data, repeatRows=1)
    table.setStyle(TableStyle([
        ("GRID", (0, 0), (-1, -1), 0.25, colors.grey),
        ("BACKGROUND", (0, 0), (-1, 0), colors.lightgrey),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
    ]))
    title = (
        f"Registre : {register_type} - établissement {establishment_id} - "
        f"du {start_date.isoformat()} au {end_date.isoformat()} - {len(rows)} ligne(s)"
    )
    out = io.BytesIO()
    doc = SimpleDocTemplate(
        out, pagesize=landscape(A3), leftMargin=10 * mm, rightMargin=10 * mm,
        topMargin=10 * mm, bottomMargin=10 * mm, title=title, author="", invariant=1,
    )
    doc.build([Paragraph(escape(title), styles["Heading3"]), Spacer(1, 4 * mm), table])
    return out.getvalue()


# --------------------------------------------------------------------------- reading


def _rows(uow: UnitOfWork, sql: str, params: dict) -> list:
    return [dict(r) for r in uow.execute(sql, params).mappings().all()]


def _timezone_of(uow: UnitOfWork, establishment_id: int) -> str:
    row = uow.execute(
        "SELECT timezone FROM establishments WHERE id = :e AND organization_id = :o",
        {"e": establishment_id, "o": uow.ctx.organization_id},
    ).first()
    if row is None:
        raise ServiceError(ErrorCode.ACCESS_DENIED, details={"reason": "RESOURCE_NOT_ACCESSIBLE"})
    return row[0] or "UTC"


def _corrections(uow: UnitOfWork, establishment_id: int, record_type: str) -> dict:
    """correcting record id -> reason, for the whole establishment (chains cross periods)."""
    rows = _rows(
        uow,
        "SELECT correction_id, reason FROM record_corrections WHERE organization_id = :o "
        "AND establishment_id = :e AND record_type = :t ORDER BY id",
        {"o": uow.ctx.organization_id, "e": establishment_id, "t": record_type},
    )
    return {r["correction_id"]: r["reason"] for r in rows}


def _successors(uow: UnitOfWork, table: str, ids: Sequence[int]) -> dict:
    """predecessor id -> lowest successor id, for successors that may lie outside the period."""
    if not ids:
        return {}
    rows = _rows(
        uow,
        f"SELECT supersedes_id, MIN(id) AS successor FROM {table} "  # fixed table names
        "WHERE organization_id = :o AND supersedes_id = ANY(:ids) GROUP BY supersedes_id",
        {"o": uow.ctx.organization_id, "ids": list(ids)},
    )
    return {r["supersedes_id"]: r["successor"] for r in rows}


def _read_temperatures(uow, establishment_id, start, end, tz) -> list:
    rows = _rows(
        uow,
        "SELECT id AS record_id, measured_date, measured_time, measured_at, recorded_at, "
        "equipment_ref_id AS equipment_id, location AS equipment, temperature, threshold_min, "
        "threshold_max, compliant, deviation, policy_version, recorded_by, source, supersedes_id "
        "FROM temperature_logs WHERE organization_id = :o AND establishment_id = :e "
        "AND is_governed IS TRUE AND measured_date >= :d0 AND measured_date <= :d1 "
        "ORDER BY measured_date, measured_time NULLS FIRST, id",
        {"o": uow.ctx.organization_id, "e": establishment_id, "d0": start, "d1": end},
    )
    return _chain(uow, rows, "temperature_logs", _corrections(uow, establishment_id, "temperature"))


def _read_cleanings(uow, establishment_id, start, end, tz) -> list:
    rows = _rows(
        uow,
        "SELECT r.id AS record_id, r.measured_date, r.measured_time, r.measured_at, "
        "r.recorded_at, r.zone_id, r.area AS zone, r.result, r.observations, r.policy_version, "
        "r.performed_by, r.source, r.supersedes_id "
        "FROM cleaning_records r WHERE r.organization_id = :o AND r.establishment_id = :e "
        "AND r.is_governed IS TRUE AND r.measured_date >= :d0 AND r.measured_date <= :d1 "
        "ORDER BY r.measured_date, r.measured_time NULLS FIRST, r.id",
        {"o": uow.ctx.organization_id, "e": establishment_id, "d0": start, "d1": end},
    )
    return _chain(uow, rows, "cleaning_records", _corrections(uow, establishment_id, "cleaning"))


def _chain(uow, rows: list, table: str, reasons: Mapping[Any, Any]) -> list:
    outside = _successors(uow, table, [r["record_id"] for r in rows])
    for r in rows:
        r["superseded_by"] = outside.get(r["record_id"])
    return _link_chains(rows, reasons)


def _local_day(column: str) -> str:
    return f"(({column}) AT TIME ZONE :tz)::date"


def _read_incidents(uow, establishment_id, start, end, tz) -> list:
    return _rows(
        uow,
        "SELECT id AS incident_id, created_at, source_record_type, source_record_id, title, "
        "description, severity, category, status, deviation, has_corrective_action, closed_by, "
        "closed_at, closure_treatment FROM incidents WHERE organization_id = :o "
        "AND establishment_id = :e AND is_governed IS TRUE "
        f"AND {_local_day('created_at')} >= :d0 AND {_local_day('created_at')} <= :d1 "
        "ORDER BY created_at, id",
        {"o": uow.ctx.organization_id, "e": establishment_id, "d0": start, "d1": end, "tz": tz},
    )


def _read_actions(uow, establishment_id, start, end, tz) -> list:
    return _rows(
        uow,
        "SELECT id AS action_id, incident_id, declared_at, performed_at, description, "
        "product_disposition, verification_record_type, verification_record_id, declared_by "
        "FROM corrective_actions WHERE organization_id = :o AND establishment_id = :e "
        f"AND {_local_day('declared_at')} >= :d0 AND {_local_day('declared_at')} <= :d1 "
        "ORDER BY declared_at, id",
        {"o": uow.ctx.organization_id, "e": establishment_id, "d0": start, "d1": end, "tz": tz},
    )


def _read_history(uow, establishment_id, start, end, tz) -> list:
    return _rows(
        uow,
        "SELECT id AS correction_id, corrected_at, record_type, original_id AS original_record_id, "
        "correction_id AS correcting_record_id, reason, corrected_by FROM record_corrections "
        "WHERE organization_id = :o AND establishment_id = :e "
        f"AND {_local_day('corrected_at')} >= :d0 AND {_local_day('corrected_at')} <= :d1 "
        "ORDER BY corrected_at, id",
        {"o": uow.ctx.organization_id, "e": establishment_id, "d0": start, "d1": end, "tz": tz},
    )


_READERS = {
    "temperatures": _read_temperatures,
    "cleanings": _read_cleanings,
    "incidents": _read_incidents,
    "corrective_actions": _read_actions,
    "modification_history": _read_history,
}


# --------------------------------------------------------------------------- build


@dataclass(frozen=True)
class ExportFile:
    register_type: str
    format: str
    content: bytes
    media_type: str
    filename: str
    row_count: int
    establishment_id: int
    start_date: date
    end_date: date


def build_export(
    uow: UnitOfWork,
    establishment_id: int,
    register_type: str,
    start_date: date,
    end_date: date,
    fmt: str,
) -> ExportFile:
    """Read the register inside `uow` (read-only, REPEATABLE READ) and render it.

    The caller opens the transaction. Permission is checked here, before any data read.
    """
    _validate(register_type, fmt, start_date, end_date)
    check_permission(uow.ctx, "export_register", establishment_id)
    tz = _timezone_of(uow, establishment_id)
    rows = shape_rows(
        register_type, _READERS[register_type](uow, establishment_id, start_date, end_date, tz)
    )
    if fmt == "csv":
        content = render_csv(register_type, rows)
    elif fmt == "json":
        content = render_json(register_type, rows, establishment_id=establishment_id,
                              start_date=start_date, end_date=end_date)
    else:
        content = render_pdf(register_type, rows, establishment_id=establishment_id,
                             start_date=start_date, end_date=end_date)
    filename = f"{register_type}_{start_date.isoformat()}_{end_date.isoformat()}.{fmt}"
    return ExportFile(register_type, fmt, content, MEDIA_TYPES[fmt], filename, len(rows),
                      establishment_id, start_date, end_date)


# --------------------------------------------------------------------------- delivery


def store_and_audit(
    uow: UnitOfWork,
    export: ExportFile,
    *,
    inline_max: Optional[int] = None,
    now: Optional[datetime] = None,
    base_url: Optional[str] = None,
) -> dict:
    """Write the audit event and decide the delivery. Runs in a normal (writable) transaction.

    CSV and JSON of at most `inline_max` bytes are returned inline. Anything else is stored
    in `export_files` behind a single-use token and returned as a URL.
    """
    ctx = uow.ctx
    limit = inline_max_bytes() if inline_max is None else inline_max
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    inline = export.format in ("csv", "json") and len(export.content) <= limit

    result: dict = {
        "register_type": export.register_type,
        "format": export.format,
        "establishment_id": export.establishment_id,
        "filename": export.filename,
        "media_type": export.media_type,
        "row_count": export.row_count,
        "size_bytes": len(export.content),
    }
    if inline:
        result["delivery"] = "inline"
        result["content"] = export.content.decode("utf-8")
    else:
        token = generate_token()
        expires_at = now + DOWNLOAD_TOKEN_TTL
        uow.execute(
            "INSERT INTO export_files (token_hash, organization_id, user_id, content, "
            "media_type, expires_at) VALUES (:h, :o, :u, :c, :m, :x)",
            {"h": hash_token(token), "o": ctx.organization_id, "u": ctx.user_id,
             "c": export.content, "m": export.media_type, "x": expires_at},
        )
        prefix = (base_url if base_url is not None else os.getenv("PUBLIC_BASE_URL", "")).rstrip("/")
        result["delivery"] = "url"
        result["url"] = f"{prefix}/exports/{token}"
        result["expires_at"] = expires_at.isoformat()
        result["single_use"] = True

    write_event(
        uow, ctx, "export_register", result="success", resource_type="register",
        resource_id=export.register_type, establishment_id=export.establishment_id,
        details={
            "register_type": export.register_type, "format": export.format,
            "period_from": export.start_date.isoformat(), "period_to": export.end_date.isoformat(),
            "row_count": export.row_count,
        },
        now=now,
    )
    return result


def export_register(
    ctx: TenantContext,
    establishment_id: int,
    register_type: str,
    start_date: date,
    end_date: date,
    fmt: str,
    *,
    engine=None,
    inline_max: Optional[int] = None,
    now: Optional[datetime] = None,
    base_url: Optional[str] = None,
) -> dict:
    """Entry point of the `export_register` tool.

    1. Read and render in a read-only REPEATABLE READ transaction (one snapshot).
    2. Store the file when needed and append the audit event in a second transaction.
    A refusal or failure is audited in an independent transaction.
    """
    try:
        with unit_of_work(ctx, read_only=True, isolation="REPEATABLE READ", engine=engine) as ro:
            export = build_export(ro, establishment_id, register_type, start_date, end_date, fmt)
            ro.commit()  # read-only: rolls back, nothing to persist
        with unit_of_work(ctx, engine=engine) as uow:
            result = store_and_audit(
                uow, export, inline_max=inline_max, now=now, base_url=base_url
            )
            uow.commit()
        return result
    except ServiceError as exc:
        write_failure_event(
            ctx, "export_register", result="failure", resource_type="register",
            establishment_id=establishment_id if isinstance(establishment_id, int) else None,
            details={
                "register_type": register_type if register_type in REGISTERS else None,
                "format": fmt if fmt in FORMATS else None,
                "error_code": exc.code.value,
            },
        )
        raise


def consume_download(
    uow: UnitOfWork, token: str, *, now: Optional[datetime] = None
) -> Optional[dict]:
    """Return `{content, media_type}` once for a valid token, else None.

    The update is conditional, so two concurrent downloads cannot both win. A token is
    refused when it is unknown, expired, already used, or bound to another user or tenant.
    The caller (the `/exports/{token}` endpoint) also checks that the user is still active.
    """
    if not isinstance(token, str) or not token:
        return None
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    row = uow.execute(
        "UPDATE export_files SET downloaded_at = :now WHERE token_hash = :h "
        "AND organization_id = :o AND user_id = :u AND downloaded_at IS NULL "
        "AND expires_at > :now RETURNING content, media_type",
        {"now": now, "h": hash_token(token), "o": uow.ctx.organization_id, "u": uow.ctx.user_id},
    ).first()
    if row is None:
        return None
    return {"content": bytes(row[0]), "media_type": row[1]}
