"""Restore a Web GUI SQLite snapshot to a new DB_PATH on a stopped destination."""
from __future__ import annotations

import argparse
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory


def validate_backup(source: sqlite3.Connection) -> None:
    source.execute("PRAGMA trusted_schema = OFF")
    schema = dict(source.execute("SELECT name, type FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'"))
    required_columns = {
        "user_profiles": {"user_id", "name", "twitter_id", "birth_month", "birth_day",
                          "start_year", "start_month", "start_day"},
        "server_settings": {"guild_id", "channel_id"},
        "command_permissions": {"guild_id", "command_name", "mode", "role_ids"},
    }
    if "shared_profiles" in schema:
        required_columns["shared_profiles"] = required_columns["user_profiles"]
    for table, required in required_columns.items():
        columns = {row[1] for row in source.execute(f"PRAGMA table_info({table})")}
        if schema.get(table) != "table" or not required <= columns:
            raise ValueError("AnniversaryBot の有効なバックアップを指定してください。")
    if any(kind in {"trigger", "view"} for kind in schema.values()):
        raise ValueError("対応していない SQLite スキーマです。")
    if source.execute("PRAGMA integrity_check(1)").fetchone() != ("ok",):
        raise ValueError("SQLite バックアップが破損しています。")


def restore_backup(backup: Path, destination: Path) -> None:
    backup = backup.resolve(strict=True)
    destination = destination.absolute()
    if destination.exists():
        raise FileExistsError(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".anniversary-restore-", dir=destination.parent) as directory:
        staged = Path(directory) / "anniversary.db"
        with closing(sqlite3.connect(f"{backup.as_uri()}?mode=ro", uri=True)) as source:
            validate_backup(source)
            with closing(sqlite3.connect(staged)) as output:
                source.backup(output)
        os.link(staged, destination)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("backup", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    try:
        restore_backup(args.backup, args.destination)
    except (OSError, ValueError, sqlite3.Error) as error:
        parser.exit(1, f"{error}\n")
    print(args.destination.absolute())
