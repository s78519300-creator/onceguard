import os
import sys
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "examples"))

# Set ONCEGUARD_TEST_DSN (for example postgresql://postgres@127.0.0.1:5432/postgres)
# to run every ledger test against a real Postgres server as well as SQLite.
DSN = os.environ.get("ONCEGUARD_TEST_DSN")
BACKENDS = ["sqlite", "postgres"] if DSN else ["sqlite"]


def fresh_schema_dsn() -> str:
    """A DSN that points at a new, empty schema, so tests never share rows."""
    import psycopg

    schema = f"og_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute(f"CREATE SCHEMA {schema}")
    joiner = "&" if "?" in DSN else "?"
    return f"{DSN}{joiner}options=-csearch_path%3D{schema}"


@pytest.fixture(params=BACKENDS)
def ledger_target(request, tmp_path):
    """Something ``open_ledger`` accepts: a file path or a Postgres DSN."""
    return str(tmp_path / "ledger.db") if request.param == "sqlite" else fresh_schema_dsn()
