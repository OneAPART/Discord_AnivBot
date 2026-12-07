"""Queue an uploaded SQLite snapshot and apply it before the Bot opens the database."""
from __future__ import annotations

import os
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from scripts.restore_backup import validate_backup


MAX_UPLOAD_BYTES = 64 * 1024 * 1024


class RestoreStore:
    def __init__(self, db_path: str):
        self.database = Path(db_path).absolute()
        self.directory = self.database.with_name(f".{self.database.name}.restore")
        self.pending = self.directory / "pending.db"
        self.previous = self.directory / "before-restore.db"
        self.original = self.directory / "applying-original.db"

    def queue(self, upload: Path) -> None:
        self.directory.mkdir(mode=0o700, exist_ok=True)
        if self.pending.exists():
            raise FileExistsError(self.pending)
        self._publish(upload, self.pending, validate=True)

    def cancel(self) -> None:
        self.pending.unlink(missing_ok=True)

    def apply_pending(self) -> bool:
        if not self.pending.exists():
            self.original.unlink(missing_ok=True)
            return False
        if not self.original.exists():
            self._publish(self.database, self.original)
        # Keep the original until pending is removed so a restart during apply is retryable.
        self._publish(self.original, self.previous)
        with closing(sqlite3.connect(f"{self.pending.as_uri()}?mode=ro", uri=True)) as source:
            validate_backup(source)
            with closing(sqlite3.connect(self.database)) as live:
                source.backup(live)
        self.pending.unlink()
        self.original.unlink(missing_ok=True)
        return True

    @staticmethod
    def _publish(source_path: Path, destination: Path, *, validate: bool = False) -> None:
        with TemporaryDirectory(prefix="stage-", dir=destination.parent) as directory:
            staged = Path(directory) / "snapshot.db"
            uri = f"{source_path.resolve(strict=True).as_uri()}?mode=ro"
            with closing(sqlite3.connect(uri, uri=True)) as source:
                if validate:
                    validate_backup(source)
                with closing(sqlite3.connect(staged)) as snapshot:
                    source.backup(snapshot)
            os.replace(staged, destination)
