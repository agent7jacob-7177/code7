"""Fixtures: every test runs inside a throwaway schema agent_tasks_test_<pid>.

search_path contains only that schema (never public), so unqualified DDL/DML
cannot reach real objects. The password comes from ~/.pgpass via libpq.
"""
import os
from pathlib import Path

import psycopg
import pytest
from psycopg import sql
from psycopg.rows import dict_row


def inline_service(dsn):
    """Expand ``service=NAME`` from ~/.pg_service.conf into explicit parameters.

    psycopg only fails over across hosts it can see itself: with a host list
    hidden inside a libpq service file it keeps retrying the first host. Since
    agent_db is a Patroni cluster, inline the service before connecting.
    """
    import configparser
    from psycopg.conninfo import conninfo_to_dict, make_conninfo
    params = conninfo_to_dict(dsn)
    name = params.pop("service", None)
    if not name:
        return dsn
    parser = configparser.ConfigParser(interpolation=None)
    parser.read([os.environ.get("PGSERVICEFILE", os.path.expanduser("~/.pg_service.conf"))])
    if not parser.has_section(name):
        return dsn
    merged = dict(parser[name])
    merged.update(params)
    return make_conninfo("", **merged)

SQL_DIR = Path(__file__).resolve().parent.parent / "sql"
SQL_FILES = ("001_tasks.sql", "002_functions.sql", "004_projects.sql", "005_project_functions.sql",
             "006_dashboard.sql", "007_ui_functions.sql", "008_notes.sql")
SCHEMA = f"agent_tasks_test_{os.getpid()}"
DSN = os.environ.get("PG_TEST_DSN", "service=agent_db")


def _connect():
    conn = psycopg.connect(inline_service(DSN), autocommit=True, row_factory=dict_row, connect_timeout=10)
    # Timeouts make a blocking claim fail the test instead of hanging it.
    conn.execute("SET lock_timeout = '5s'")
    conn.execute("SET statement_timeout = '30s'")
    conn.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(SCHEMA)))
    return conn


@pytest.fixture(scope="session")
def schema():
    ident = sql.Identifier(SCHEMA)
    with _connect() as conn:
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(ident))
        try:
            for name in SQL_FILES:
                conn.execute((SQL_DIR / name).read_text())
            yield SCHEMA
        finally:
            conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(ident))


@pytest.fixture
def connect(schema):
    """Factory for extra connections; all are closed after the test."""
    opened = []

    def factory():
        opened.append(_connect())
        return opened[-1]

    yield factory
    for conn in opened:
        conn.close()


@pytest.fixture
def db(connect):
    conn = connect()
    conn.execute("TRUNCATE agent_task_deps, agent_task_events, agent_tasks, agent_projects, "
                 "agent_notes, agent_project_events CASCADE")
    return conn


@pytest.fixture
def agent():
    # NOTIFY channels are database-wide, not per schema: use a name that no
    # real dispatcher listens on.
    return f"test_agent_{os.getpid()}"
