"""Restore a Web GUI SQLite snapshot to a new DB_PATH on a stopped destination."""
from __future__ import annotations

import argparse
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory


def restore_backup(backup: Path, destination: Path) -> None:
    backup = backup.resolve(strict=True)
    destination = destination.absolute()
    if destination.exists():
        raise FileExistsError(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    required_tables = {"user_profiles", "shared_profiles", "server_settings", "command_permissions"}
    with TemporaryDirectory(prefix=".anniversary-restore-", dir=destination.parent) as directory:
        staged = Path(directory) / "anniversary.db"
        with closing(sqlite3.connect(f"{backup.as_uri()}?mode=ro", uri=True)) as source:
            source.execute("PRAGMA trusted_schema = OFF")
            tables = {row[0] for row in source.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            if not required_tables <= tables or source.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise ValueError("AnniversaryBot の有効なバックアップを指定してください。")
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
