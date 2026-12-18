"""Identity_Links between an Identity_Provider ``sub`` and an AI-HACCP user.

Requirements 6.5, 6.6, 6.8. Links are made and removed by an administrator
through the CLI (no web UI):

    python -m oauth.sso_links link   --admin ADMIN_EMAIL --user USER_EMAIL --sub SUB
    python -m oauth.sso_links unlink --admin ADMIN_EMAIL (--user USER_EMAIL | --sub SUB)

Run from ``src/backend`` with ``DATABASE_URL_AUTH`` set (role ``haccp_auth``).
A ``sub`` links to one user, and a user has one link per provider. A second
link is refused; remove the first one before relinking. Each change writes an
audit entry (``sso_link_created`` / ``sso_link_removed``) with the administrator
as actor. Accounts are never created here.
"""
import argparse
import os
import sys
from typing import Optional

import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError

from .audit import AuthAuditor
from .identity import find_user
from .store import sso_identities

DEFAULT_PROVIDER = "agentic-ai"
ADMIN_ROLES = ("admin", "client_admin")


class LinkError(ValueError):
    """The link cannot be created or removed. The message is safe to show."""


def find_linked_user(conn, sub: str, provider: str = DEFAULT_PROVIDER):
    """User linked to ``sub``, shaped like ``identity.find_user``, or None."""
    if not isinstance(sub, str) or not sub:
        return None
    if conn.dialect.name == "postgresql":
        return conn.execute(sa.text("SELECT * FROM auth_find_user_by_sso(:sub)"),
                            {"sub": sub}).first()
    return conn.execute(sa.text(
        "SELECT u.id, u.email, u.password_hash, u.name, u.role, u.organization_id, u.is_active "
        "FROM sso_identities s JOIN users u ON u.id = s.user_id "
        "WHERE s.provider = :p AND s.subject = :sub LIMIT 1"),
        {"p": provider, "sub": sub}).first()


def _user_by_id(conn, user_id: int):
    # Direct lookup works on SQLite. On PostgreSQL ``users`` is hidden by RLS,
    # so the caller resolves users by e-mail through auth_find_user instead.
    return conn.execute(sa.text(
        "SELECT id, email, password_hash, name, role, organization_id, is_active "
        "FROM users WHERE id = :i"), {"i": user_id}).first()


def _audit(engine, action: str, admin, user_id: int, organization_id, provider: str,
           auditor=None) -> None:
    (auditor or AuthAuditor(engine))(action, {
        "user_id": admin.id,
        "organization_id": admin.organization_id if admin.organization_id is not None
        else organization_id,
        "linked_user_id": user_id,
        "provider": provider,
    })


def _require_admin(admin) -> None:
    if admin is None or not admin.is_active or admin.role not in ADMIN_ROLES:
        raise LinkError("the administrator is unknown, inactive or not an administrator")


def create_link(engine, admin, user, sub: str, provider: str = DEFAULT_PROVIDER,
                auditor=None) -> None:
    """Link ``sub`` to ``user``. Refuses a second link for the same sub or user."""
    _require_admin(admin)
    sub = (sub or "").strip()
    if not sub:
        raise LinkError("sub is required")
    if user is None or not user.is_active:
        raise LinkError("the user is unknown or inactive")
    if user.organization_id is None:
        raise LinkError("the user has no organization")
    try:
        with engine.begin() as conn:
            taken = conn.execute(sa.select(sso_identities.c.subject, sso_identities.c.user_id).where(
                sso_identities.c.provider == provider,
                sa.or_(sso_identities.c.subject == sub,
                       sso_identities.c.user_id == user.id))).first()
            if taken is not None:
                raise LinkError("this sub is already linked" if taken.subject == sub
                                else "this user is already linked")
            conn.execute(sso_identities.insert().values(
                provider=provider, subject=sub, user_id=user.id, created_by=admin.id))
    except IntegrityError:
        # A concurrent insert won the race on one of the unique constraints.
        raise LinkError("this sub or user is already linked") from None
    _audit(engine, "sso_link_created", admin, user.id, user.organization_id, provider, auditor)


def remove_link(engine, admin, user=None, sub: Optional[str] = None,
                provider: str = DEFAULT_PROVIDER, auditor=None) -> None:
    """Remove the link of ``user`` or of ``sub``. A removed link refuses login."""
    _require_admin(admin)
    if user is None and not sub:
        raise LinkError("a user or a sub is required")
    cond = [sso_identities.c.provider == provider]
    if user is not None:
        cond.append(sso_identities.c.user_id == user.id)
    if sub:
        cond.append(sso_identities.c.subject == sub)
    with engine.begin() as conn:
        row = conn.execute(sa.select(sso_identities.c.user_id).where(*cond)).first()
        if row is None:
            raise LinkError("no such link")
        conn.execute(sso_identities.delete().where(*cond))
        linked = user if user is not None else _user_by_id_safe(conn, row.user_id)
    org = getattr(linked, "organization_id", None)
    _audit(engine, "sso_link_removed", admin, row.user_id, org, provider, auditor)


def _user_by_id_safe(conn, user_id: int):
    try:
        return _user_by_id(conn, user_id)
    except Exception:
        return None


def _lookup(engine, email: str):
    with engine.connect() as conn:
        return find_user(conn, email)


def main(argv=None, engine=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m oauth.sso_links",
                                     description="Manage SSO identity links.")
    sub_cmds = parser.add_subparsers(dest="command", required=True)
    link = sub_cmds.add_parser("link", help="link a provider sub to a user")
    link.add_argument("--admin", required=True, help="e-mail of the administrator")
    link.add_argument("--user", required=True, help="e-mail of the AI-HACCP user")
    link.add_argument("--sub", required=True, help="provider subject identifier")
    unlink = sub_cmds.add_parser("unlink", help="remove a link")
    unlink.add_argument("--admin", required=True, help="e-mail of the administrator")
    unlink.add_argument("--user", help="e-mail of the linked user")
    unlink.add_argument("--sub", help="provider subject identifier")
    args = parser.parse_args(argv)
    try:
        if engine is None:
            url = (os.environ.get("DATABASE_URL_AUTH") or "").strip()
            if not url:
                raise LinkError("DATABASE_URL_AUTH is not set")
            engine = sa.create_engine(url)
        admin = _lookup(engine, args.admin)
        if args.command == "link":
            user = _lookup(engine, args.user)
            create_link(engine, admin, user, args.sub)
            print(f"linked {args.user}")
        else:
            if not args.user and not args.sub:
                raise LinkError("a user or a sub is required")
            user = _lookup(engine, args.user) if args.user else None
            if args.user and user is None:
                raise LinkError("the user is unknown")
            remove_link(engine, admin, user, args.sub)
            print("link removed")
    except (LinkError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
