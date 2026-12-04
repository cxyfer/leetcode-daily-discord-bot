#!/usr/bin/env python3
from __future__ import annotations

import argparse
import shutil
import sqlite3
from datetime import datetime
from pathlib import Path

DATA_DIR = Path(__file__).resolve().parent
DEFAULT_DB_PATH = DATA_DIR / "data.db"
DEFAULT_INIT_SCRIPT_PATH = DATA_DIR / "init_db_schema.sql"
PRESERVED_TABLES = (
    "server_settings",
    "daily_push_settings",
    "llm_translate_results",
    "llm_inspire_results",
)
LEGACY_COLUMN_ALIASES = {
    "llm_translate_results": {"source": "domain"},
    "llm_inspire_results": {"source": "domain"},
}
LEGACY_DEFAULT_VALUES = {
    "daily_push_settings": {"version": ""},
    "llm_translate_results": {"locale": "zh-TW"},
    "llm_inspire_results": {"locale": "zh-TW"},
}


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Rebuild an existing runtime SQLite database so it only keeps the currently supported runtime tables."
        )
    )
    parser.add_argument(
        "--db-path",
        type=Path,
        default=DEFAULT_DB_PATH,
        help=f"Database file to clean up (default: {DEFAULT_DB_PATH})",
    )
    parser.add_argument(
        "--init-script-path",
        type=Path,
        default=DEFAULT_INIT_SCRIPT_PATH,
        help=f"Runtime schema SQL to apply to the rebuilt database (default: {DEFAULT_INIT_SCRIPT_PATH})",
    )
    parser.add_argument(
        "--backup-path",
        type=Path,
        default=None,
        help="Optional backup destination. Defaults to <db>.YYYYMMDD-HHMMSS.bak",
    )
    parser.add_argument(
        "--skip-vacuum",
        action="store_true",
        help="Skip VACUUM after rebuilding the compact runtime database.",
    )
    return parser.parse_args()


def build_backup_path(db_path: Path, backup_path: Path | None) -> Path:
    if backup_path is not None:
        return backup_path

    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return db_path.with_name(f"{db_path.name}.{timestamp}.bak")


def build_temp_db_path(db_path: Path) -> Path:
    return db_path.with_name(f"{db_path.stem}.cleanup-tmp{db_path.suffix}")


def validate_paths(db_path: Path, init_script_path: Path, backup_path: Path, temp_db_path: Path) -> None:
    if not db_path.exists():
        raise SystemExit(f"Database file not found: {db_path}")
    if not init_script_path.exists():
        raise SystemExit(f"Init SQL file not found: {init_script_path}")
    if backup_path.exists():
        raise SystemExit(f"Backup path already exists: {backup_path}")
    if temp_db_path.exists():
        raise SystemExit(f"Temporary database path already exists: {temp_db_path}")


def table_exists(conn: sqlite3.Connection, schema: str, table_name: str) -> bool:
    row = conn.execute(
        f"SELECT 1 FROM {schema}.sqlite_master WHERE type = 'table' AND name = ?",
        (table_name,),
    ).fetchone()
    return row is not None


def get_table_columns(conn: sqlite3.Connection, schema: str, table_name: str) -> list[str]:
    rows = conn.execute(f'PRAGMA {schema}.table_info("{table_name}")').fetchall()
    return [row[1] for row in rows]


def quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def get_select_expressions(
    table_name: str,
    destination_columns: list[str],
    source_columns: set[str],
) -> list[tuple[str, str]]:
    aliases = LEGACY_COLUMN_ALIASES.get(table_name, {})
    defaults = LEGACY_DEFAULT_VALUES.get(table_name, {})
    expressions: list[tuple[str, str]] = []

    for destination_column in destination_columns:
        if destination_column in source_columns:
            expressions.append((destination_column, quote_ident(destination_column)))
            continue

        source_alias = aliases.get(destination_column)
        if source_alias and source_alias in source_columns:
            expressions.append(
                (
                    destination_column,
                    f"{quote_ident(source_alias)} AS {quote_ident(destination_column)}",
                )
            )
            continue

        default_value = defaults.get(destination_column)
        if default_value is not None:
            expressions.append(
                (
                    destination_column,
                    f"'{default_value}' AS {quote_ident(destination_column)}",
                )
            )

    return expressions


def copy_legacy_daily_push_settings(conn: sqlite3.Connection) -> bool:
    if not table_exists(conn, "old", "server_settings"):
        return False

    legacy_columns = set(get_table_columns(conn, "old", "server_settings"))
    required_columns = {"server_id", "channel_id", "role_id", "post_time", "timezone"}
    if not required_columns.issubset(legacy_columns):
        return False

    created_at_col = (
        "COALESCE(created_at, CURRENT_TIMESTAMP)" if "created_at" in legacy_columns else "CURRENT_TIMESTAMP"
    )
    updated_at_col = (
        "COALESCE(updated_at, CURRENT_TIMESTAMP)" if "updated_at" in legacy_columns else "CURRENT_TIMESTAMP"
    )

    conflicts = conn.execute(
        """
        SELECT legacy.server_id
        FROM old.server_settings AS legacy
        JOIN main.daily_push_settings AS existing
            ON existing.server_id = legacy.server_id AND existing.source = 'leetcode.com'
        WHERE existing.channel_id != legacy.channel_id
           OR existing.role_id IS NOT legacy.role_id
           OR existing.post_time != COALESCE(legacy.post_time, '00:00')
           OR existing.timezone != COALESCE(legacy.timezone, 'UTC')
        """
    ).fetchall()
    if conflicts:
        conflict_ids = ", ".join(str(row[0]) for row in conflicts)
        raise RuntimeError(
            f"Conflicting legacy and normalized leetcode.com push settings for server(s): {conflict_ids}"
        )

    conn.execute(
        f"""
        INSERT OR IGNORE INTO main.daily_push_settings
            (server_id, source, channel_id, role_id, post_time, timezone, version, created_at, updated_at)
        SELECT
            server_id,
            'leetcode.com',
            channel_id,
            role_id,
            COALESCE(post_time, '00:00'),
            COALESCE(timezone, 'UTC'),
            lower(hex(randomblob(6))),
            {created_at_col},
            {updated_at_col}
        FROM old.server_settings
        """
    )

    legacy_count = conn.execute("SELECT COUNT(*) FROM old.server_settings").fetchone()[0]
    migrated_count = conn.execute(
        """
        SELECT COUNT(*)
        FROM old.server_settings AS legacy
        JOIN main.server_settings AS guild ON guild.server_id = legacy.server_id
        JOIN main.daily_push_settings AS push
            ON push.server_id = legacy.server_id AND push.source = 'leetcode.com'
        """
    ).fetchone()[0]
    if migrated_count != legacy_count:
        raise RuntimeError(
            f"Legacy daily push cleanup migration failed: expected={legacy_count}, migrated={migrated_count}"
        )
    return True


def rebuild_database(db_path: Path, init_script_path: Path, temp_db_path: Path) -> list[str]:
    init_sql = init_script_path.read_text(encoding="utf-8")
    copied_tables: list[str] = []

    with sqlite3.connect(temp_db_path) as conn:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.executescript(init_sql)
        conn.execute("ATTACH DATABASE ? AS old", (str(db_path),))

        for table_name in PRESERVED_TABLES:
            if not table_exists(conn, "old", table_name):
                continue

            destination_columns = get_table_columns(conn, "main", table_name)
            source_columns = set(get_table_columns(conn, "old", table_name))
            column_pairs = get_select_expressions(table_name, destination_columns, source_columns)

            if not column_pairs:
                continue

            quoted_columns = ", ".join(quote_ident(destination_column) for destination_column, _ in column_pairs)
            select_columns = ", ".join(select_expression for _, select_expression in column_pairs)
            conn.execute(
                f"INSERT INTO main.{quote_ident(table_name)} ({quoted_columns}) "
                f"SELECT {select_columns} FROM old.{quote_ident(table_name)}"
            )
            copied_tables.append(table_name)

        if copy_legacy_daily_push_settings(conn) and "daily_push_settings" not in copied_tables:
            copied_tables.append("daily_push_settings")

    return copied_tables


def vacuum(db_path: Path) -> None:
    with sqlite3.connect(db_path) as conn:
        conn.execute("VACUUM;")


def main() -> None:
    args = parse_args()
    db_path = args.db_path.expanduser().resolve()
    init_script_path = args.init_script_path.expanduser().resolve()
    backup_path = build_backup_path(db_path, args.backup_path)
    temp_db_path = build_temp_db_path(db_path)

    validate_paths(db_path, init_script_path, backup_path, temp_db_path)

    backup_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(db_path, backup_path)
    print(f"Backup created: {backup_path}")

    copied_tables = rebuild_database(db_path, init_script_path, temp_db_path)
    temp_db_path.replace(db_path)
    print(f"Rebuilt runtime database: {db_path}")

    if copied_tables:
        print("Copied tables: " + ", ".join(copied_tables))
    else:
        print("Copied tables: none")

    if args.skip_vacuum:
        print("VACUUM skipped.")
        return

    vacuum(db_path)
    print(f"VACUUM completed: {db_path}")


if __name__ == "__main__":
    main()
