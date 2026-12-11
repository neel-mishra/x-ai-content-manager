"""Tests for scripts/migrate.py idempotency, selection, and rollback."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import psycopg
import pytest

from scripts.migrate import DEFAULT_SQL_DIR, _select_migration_files, run_migrations

ROOT = Path(__file__).resolve().parent.parent


def _db_url() -> str | None:
    return os.getenv("DATABASE_URL")


def test_select_migration_files_filters():
    files = [
        Path("001_initial.sql"),
        Path("011_schema_migrations.sql"),
        Path("012_critic_feedback.sql"),
    ]
    assert _select_migration_files(files) == files
    assert _select_migration_files(files, only="011") == [Path("011_schema_migrations.sql")]
    assert _select_migration_files(files, up_to="011") == files[:2]
    assert _select_migration_files(files, filter_term="critic") == [Path("012_critic_feedback.sql")]

    with pytest.raises(ValueError):
        _select_migration_files(files, only="999_missing")


@pytest.mark.skipif(not _db_url(), reason="DATABASE_URL not set")
def test_migration_runner_is_idempotent():
    dsn = _db_url()
    expected_files = sorted(p.name for p in DEFAULT_SQL_DIR.glob("*.sql"))
    assert "011_schema_migrations.sql" in expected_files
    assert "012_critic_feedback.sql" in expected_files

    # First run (applies any pending migrations).
    run_migrations(database_url=dsn)

    # Second run must apply zero files and skip all of them.
    applied_second, skipped_second = run_migrations(database_url=dsn)
    assert applied_second == []
    assert skipped_second == expected_files

    # Subprocess invocation must also exit 0 and print skipped lines.
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts/migrate.py")],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "applied:" not in proc.stdout
    for name in expected_files:
        assert f"skipped: {name}" in proc.stdout

    # Verify tracking table and additive 012 table exist.
    with psycopg.connect(dsn) as conn:
        recorded = {
            row[0]
            for row in conn.execute("SELECT filename FROM schema_migrations").fetchall()
        }
        assert set(expected_files).issubset(recorded)

        tables = {
            row[0]
            for row in conn.execute(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = 'public'"
            ).fetchall()
        }
        assert {"schema_migrations", "critic_feedback", "drafts", "approvals"}.issubset(tables)


@pytest.mark.skipif(not _db_url(), reason="DATABASE_URL not set")
def test_migration_runner_rolls_back_failing_file(tmp_path: Path):
    dsn = _db_url()
    failing_name = "999_test_failing_migration.sql"
    bad_sql = tmp_path / failing_name
    bad_sql.write_text(
        "CREATE TABLE test_should_not_exist (id INT);\n"
        "SELECT * FROM definitely_missing_table_xyz;\n",
        encoding="utf-8",
    )

    with pytest.raises(RuntimeError, match="999_test_failing_migration.sql"):
        run_migrations(database_url=dsn, sql_dir=tmp_path)

    with psycopg.connect(dsn) as conn:
        exists_tbl = conn.execute(
            "SELECT to_regclass('public.test_should_not_exist')"
        ).fetchone()[0]
        assert exists_tbl is None

        recorded = conn.execute(
            "SELECT 1 FROM schema_migrations WHERE filename = %s",
            (failing_name,),
        ).fetchone()
        assert recorded is None
