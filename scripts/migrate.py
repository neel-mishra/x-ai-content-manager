"""Idempotent SQL migration runner for x-ai-content-manager.

Applies sql/*.sql files in lexical order, tracking applied basenames in
schema_migrations. Each unapplied file executes with its tracking insert in
a single database transaction.
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from dotenv import load_dotenv
import psycopg

DEFAULT_SQL_DIR = Path(__file__).resolve().parent.parent / "sql"

ENSURE_MIGRATIONS_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    filename TEXT PRIMARY KEY,
    applied_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""


def _select_migration_files(
    sql_files: list[Path],
    *,
    filter_term: str | None = None,
    only: str | None = None,
    up_to: str | None = None,
) -> list[Path]:
    """Filter discovered SQL files according to optional CLI selectors."""
    if only is not None:
        matches = [
            p for p in sql_files
            if p.name == only or p.stem == only or p.name.startswith(only)
        ]
        if not matches:
            raise ValueError(f"No migration file matching --only {only!r}")
        if len(matches) > 1 and not any(p.name == only or p.stem == only for p in matches):
            raise ValueError(f"Ambiguous --only selector {only!r}: {[p.name for p in matches]}")
        exact = [p for p in matches if p.name == only or p.stem == only]
        return exact if exact else matches

    if up_to is not None:
        idx = next(
            (
                i for i, p in enumerate(sql_files)
                if p.name == up_to or p.stem == up_to or p.name.startswith(up_to)
            ),
            None,
        )
        if idx is None:
            raise ValueError(f"No migration file matching --up-to {up_to!r}")
        return sql_files[: idx + 1]

    if filter_term is not None:
        matches = [
            p for p in sql_files
            if p.name == filter_term or p.stem == filter_term or filter_term in p.name
        ]
        if not matches:
            raise ValueError(f"No migration file matching filter {filter_term!r}")
        return matches

    return sql_files


def run_migrations(
    database_url: str | None = None,
    sql_dir: Path | str = DEFAULT_SQL_DIR,
    *,
    filter_term: str | None = None,
    only: str | None = None,
    up_to: str | None = None,
    out=None,
) -> tuple[list[str], list[str]]:
    """Apply pending SQL migrations and return (applied_filenames, skipped_filenames)."""
    load_dotenv()
    dsn = database_url or os.getenv("DATABASE_URL")
    if not dsn:
        raise RuntimeError("DATABASE_URL is not set in environment or .env")

    sql_path = Path(sql_dir)
    if not sql_path.is_dir():
        raise FileNotFoundError(f"SQL directory not found: {sql_path}")

    all_files = sorted(sql_path.glob("*.sql"), key=lambda p: p.name)
    selected = _select_migration_files(
        all_files, filter_term=filter_term, only=only, up_to=up_to
    )

    stream = out if out is not None else sys.stdout
    applied_now: list[str] = []
    skipped_now: list[str] = []

    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(ENSURE_MIGRATIONS_TABLE_SQL)
        rows = conn.execute("SELECT filename FROM schema_migrations").fetchall()
        already_applied = {row[0] for row in rows}

        for path in selected:
            if path.name in already_applied:
                print(f"skipped: {path.name}", file=stream)
                skipped_now.append(path.name)
                continue

            sql_text = path.read_text(encoding="utf-8")
            try:
                with conn.transaction():
                    with conn.cursor() as cur:
                        if sql_text.strip():
                            cur.execute(sql_text)
                        cur.execute(
                            "INSERT INTO schema_migrations (filename) VALUES (%s)",
                            (path.name,),
                        )
            except Exception as exc:
                raise RuntimeError(f"Migration failed in {path.name}: {exc}") from exc

            print(f"applied: {path.name}", file=stream)
            already_applied.add(path.name)
            applied_now.append(path.name)

    return applied_now, skipped_now


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Apply pending SQL migrations in sql/ in lexical order."
    )
    parser.add_argument(
        "filter",
        nargs="?",
        default=None,
        help="Optional substring/basename filter for migration files.",
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--only",
        default=None,
        help="Run only the single migration matching this basename, stem, or prefix.",
    )
    group.add_argument(
        "--up-to",
        default=None,
        help="Run migrations lexically up to and including this basename, stem, or prefix.",
    )
    parser.add_argument(
        "--sql-dir",
        type=Path,
        default=DEFAULT_SQL_DIR,
        help="Directory containing *.sql migration files (default: sql/).",
    )
    args = parser.parse_args(argv)

    if args.filter and (args.only or args.up_to):
        print(
            "Error: positional filter cannot be combined with --only or --up-to",
            file=sys.stderr,
        )
        return 2

    try:
        run_migrations(
            sql_dir=args.sql_dir,
            filter_term=args.filter,
            only=args.only,
            up_to=args.up_to,
        )
    except Exception as exc:
        print(f"Migration error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
