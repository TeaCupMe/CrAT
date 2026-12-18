"""PostgreSQL connections and packaged Alembic migrations."""

import argparse
import os
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import Connection, Engine, create_engine
from sqlalchemy.engine import URL, make_url


def database(url: str | URL | None = None) -> Engine:
    value = url or os.getenv("CRAT_DATABASE_URL")
    if not value:
        raise ValueError("Задайте CRAT_DATABASE_URL")
    parsed = make_url(value)
    if parsed.drivername not in {"postgresql", "postgresql+psycopg"}:
        raise ValueError("Требуется PostgreSQL")
    return create_engine(
        parsed.set(drivername="postgresql+psycopg"), pool_pre_ping=True, hide_parameters=True
    )


def migration_config(connection: Connection) -> Config:
    config = Config()
    path = Path(__file__).with_name("migrations")
    config.set_main_option("script_location", str(path).replace("%", "%%"))
    config.attributes["connection"] = connection
    return config


def upgrade(connection: Connection) -> None:
    command.upgrade(migration_config(connection), "head")


def main() -> None:
    parser = argparse.ArgumentParser(description="Миграции базы данных CrAT")
    parser.add_argument("action", choices=("upgrade", "current"))
    args = parser.parse_args()
    try:
        engine = database()
    except ValueError as error:
        parser.error(str(error))
    with engine.begin() as connection:
        if args.action == "upgrade":
            upgrade(connection)
        command.current(migration_config(connection))
