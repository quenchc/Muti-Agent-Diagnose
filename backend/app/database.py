import os
from collections.abc import Iterator
from contextlib import contextmanager
from functools import lru_cache

import psycopg
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from sqlalchemy import Engine, create_engine
from sqlalchemy.orm import DeclarativeBase, Session


class Base(DeclarativeBase):
    pass


def _conninfo() -> str:
    override = os.environ.get("CXO_DATABASE_URL")
    if override:
        return make_conninfo(override, connect_timeout=2)
    return make_conninfo(
        host=os.environ.get("POSTGRES_HOST", "postgres"),
        port=os.environ.get("POSTGRES_PORT", "5432"),
        dbname=os.environ.get("POSTGRES_DB", "cxo_diag"),
        user=os.environ.get("POSTGRES_USER", "cxo_diag"),
        password=os.environ["POSTGRES_PASSWORD"],
        connect_timeout=2,
    )


def database_connection() -> psycopg.Connection:
    """Connection for the existing, separately reviewed billing queries."""
    conninfo = _conninfo()
    options = conninfo_to_dict(conninfo).get("options", "")
    return psycopg.connect(conninfo, options=f"{options} -c statement_timeout=2000".strip())


@lru_cache(maxsize=1)
def _engine(conninfo: str) -> Engine:
    return create_engine(
        "postgresql+psycopg://",
        connect_args=conninfo_to_dict(conninfo),
        pool_pre_ping=True,
        hide_parameters=True,
    )


def get_engine() -> Engine:
    return _engine(_conninfo())


@contextmanager
def session_scope(engine: Engine | None = None) -> Iterator[Session]:
    """Give a service operation one session and commit or roll back as a unit."""
    with Session(engine if engine is not None else get_engine()) as session, session.begin():
        yield session
