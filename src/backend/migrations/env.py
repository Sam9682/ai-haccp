"""Alembic environment.

Connects as the table owner using DATABASE_URL_OWNER. Models are deliberately
not imported: revisions are self-contained SQL so that they do not change when
models.py changes.
"""
import os
from logging.config import fileConfig

from alembic import context
from sqlalchemy import create_engine, pool

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name, disable_existing_loggers=False)

target_metadata = None


def _database_url() -> str:
    url = os.environ.get("DATABASE_URL_OWNER")
    if not url:
        raise RuntimeError("DATABASE_URL_OWNER is not set; Alembic runs as the owner role.")
    # The project depends on psycopg2; pin the driver so newer SQLAlchemy
    # releases do not default a bare "postgresql://" URL to psycopg 3.
    for bare in ("postgresql://", "postgres://"):
        if url.startswith(bare):
            url = "postgresql+psycopg2://" + url[len(bare):]
    return url


def run_migrations_offline() -> None:
    context.configure(
        url=_database_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    engine = create_engine(_database_url(), poolclass=pool.NullPool)
    with engine.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata)
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
