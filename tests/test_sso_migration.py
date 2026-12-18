"""Migration 0007 (sso_identities, sso_state_used): structure and SQL checks."""
import importlib.util
import pathlib
import pytest
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from oauth import identity, sso_links
from oauth.store import metadata
VERSIONS = pathlib.Path(__file__).resolve().parent.parent / "src/backend/migrations/versions"
@pytest.fixture(scope="module")
def mig():
    pytest.importorskip("alembic")
    spec = importlib.util.spec_from_file_location("m0007", VERSIONS / "0007_sso_identities.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module
def test_revision_chain_and_grants_only_for_auth(mig):
    assert mig.down_revision == "0006_roles_grants_rls"
    sql = mig._grants()
    assert "TO haccp_auth" in sql
    assert "TO haccp_app" not in sql
    assert "FROM PUBLIC" in sql
def test_function_is_security_definer_with_fixed_search_path(mig):
    assert "SECURITY DEFINER" in mig.FIND_BY_SSO_SQL
    assert "search_path = public, pg_temp" in mig.FIND_BY_SSO_SQL
def test_unique_constraints_in_ddl(mig):
    ddl = mig.CREATE_TABLES_SQL[0]
    assert "UNIQUE (provider, subject)" in ddl
    assert "UNIQUE (provider, user_id)" in ddl
def test_core_tables_enforce_one_link_per_sub_and_per_user():
    engine = sa.create_engine("sqlite://")
    metadata.create_all(engine)
    ins = sa.text("INSERT INTO sso_identities (subject, user_id) VALUES (:s, :u)")
    with engine.begin() as c:
        c.execute(ins, {"s": "a", "u": 1})
    for s, u in (("a", 2), ("b", 1)):
        with pytest.raises(IntegrityError), engine.begin() as c:
            c.execute(ins, {"s": s, "u": u})
def test_downgrade_drops_only_its_objects(mig, monkeypatch):
    seen = []
    monkeypatch.setattr(mig.op, "execute", seen.append)
    mig.downgrade()
    assert len(seen) == 3
    assert all(s.startswith("DROP") for s in seen)
    assert {"sso_identities", "sso_state_used", "auth_find_user_by_sso"} == {
        t for s in seen for t in ("sso_identities", "sso_state_used", "auth_find_user_by_sso") if t in s}


# --- Task 2.3: upgrade/downgrade keep existing data; links and login ---
def test_upgrade_is_additive_and_grants_nothing_to_app(mig, monkeypatch):
    seen = []
    monkeypatch.setattr(mig.op, "execute", seen.append)
    mig.upgrade()
    text = "\n".join(seen)
    assert text.count("CREATE TABLE IF NOT EXISTS") == 2
    for forbidden in ("DROP ", "ALTER TABLE", "DELETE FROM", "UPDATE ", "TRUNCATE", "ON TABLE users"):
        assert forbidden not in text
    assert "TO haccp_app" not in text
    assert "TO haccp_auth" in text


def _engine_with_users():
    engine = sa.create_engine("sqlite://", poolclass=sa.pool.StaticPool)
    with engine.begin() as c:
        c.execute(sa.text(
            "CREATE TABLE users (id INTEGER PRIMARY KEY, email TEXT, password_hash TEXT, name TEXT, "
            "role TEXT, organization_id INTEGER, is_active BOOLEAN)"))
        c.execute(sa.text(
            "INSERT INTO users VALUES (1,'adm@x.fr','h','Adm','admin',7,1),"
            "(2,'ann@x.fr','h','Ann','user',7,1),(3,'bob@x.fr','h','Bob','user',7,1)"))
    metadata.create_all(engine)
    return engine


def _user(engine, uid):
    with engine.connect() as c:
        return c.execute(sa.text(
            "SELECT id, email, password_hash, name, role, organization_id, is_active "
            "FROM users WHERE id = :i"), {"i": uid}).first()


def test_downgrade_removes_new_tables_and_keeps_users(mig, monkeypatch):
    engine = _engine_with_users()
    seen = []
    monkeypatch.setattr(mig.op, "execute", seen.append)
    mig.downgrade()
    with engine.begin() as c:
        for stmt in seen:
            if stmt.startswith("DROP TABLE"):  # DROP FUNCTION is PostgreSQL only
                c.execute(sa.text(stmt))
    names = set(sa.inspect(engine).get_table_names())
    assert not names & {"sso_identities", "sso_state_used"}
    assert "users" in names
    with engine.connect() as c:
        assert c.execute(sa.text("SELECT count(*) FROM users")).scalar() == 3


@pytest.fixture
def linked():
    engine = _engine_with_users()
    audit = []
    return engine, _user(engine, 1), audit, lambda action, data: audit.append((action, data))


def test_duplicate_sub_and_duplicate_user_are_rejected(linked):
    engine, admin, audit, auditor = linked
    sso_links.create_link(engine, admin, _user(engine, 2), "u_ann", auditor=auditor)
    with pytest.raises(sso_links.LinkError, match="sub is already linked"):
        sso_links.create_link(engine, admin, _user(engine, 3), "u_ann", auditor=auditor)
    with pytest.raises(sso_links.LinkError, match="user is already linked"):
        sso_links.create_link(engine, admin, _user(engine, 2), "u_other", auditor=auditor)
    with engine.connect() as c:
        assert c.execute(sa.text("SELECT count(*) FROM sso_identities")).scalar() == 1
    assert [a for a, _ in audit] == ["sso_link_created"]
    assert audit[0][1]["user_id"] == 1 and audit[0][1]["linked_user_id"] == 2


def test_removed_link_refuses_strict_login_and_is_audited(linked):
    engine, admin, audit, auditor = linked
    sso_links.create_link(engine, admin, _user(engine, 2), "u_ann", auditor=auditor)
    info = {"sub": "u_ann", "amr": ["pwd", "mfa"]}
    ok = identity.authenticate_sso(engine, "t", lambda t: info, mode="strict")
    assert ok is not None and ok.user_id == 2
    sso_links.remove_link(engine, admin, sub="u_ann", auditor=auditor)
    assert identity.authenticate_sso(engine, "t", lambda t: info, mode="strict") is None
    assert [a for a, _ in audit] == ["sso_link_created", "sso_link_removed"]
    with pytest.raises(sso_links.LinkError, match="no such link"):
        sso_links.remove_link(engine, admin, sub="u_ann", auditor=auditor)
    sso_links.create_link(engine, admin, _user(engine, 3), "u_ann", auditor=auditor)


def test_only_active_administrators_manage_links(linked):
    engine, _admin, _audit, auditor = linked
    with pytest.raises(sso_links.LinkError):
        sso_links.create_link(engine, _user(engine, 2), _user(engine, 3), "s", auditor=auditor)
    with pytest.raises(sso_links.LinkError):
        sso_links.create_link(engine, None, _user(engine, 3), "s", auditor=auditor)
