"""SQLite (aiosqlite) を用いた非同期データアクセス層。

すべてのプロフィールはサーバー (guild) 単位で管理する。
複合主キー: (guild_id, user_id)
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Optional

import aiosqlite

from utils.validators import normalize_twitter, parse_md, parse_ymd


SCHEMA = """
CREATE TABLE IF NOT EXISTS user_profiles (
    guild_id     INTEGER NOT NULL,
    user_id      INTEGER NOT NULL,
    name         TEXT    NOT NULL,
    twitter_id   TEXT,
    birth_month  INTEGER,
    birth_day    INTEGER,
    start_year   INTEGER,
    start_month  INTEGER,
    start_day    INTEGER,
    require_membership INTEGER NOT NULL DEFAULT 0,
    updated_at   TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (guild_id, user_id)
);

CREATE TABLE IF NOT EXISTS server_settings (
    guild_id      INTEGER PRIMARY KEY,
    channel_id    INTEGER NOT NULL,
    notify_absent INTEGER NOT NULL DEFAULT 0,
    avatar_source TEXT    NOT NULL DEFAULT 'twitter',
    updated_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS command_permissions (
    guild_id     INTEGER NOT NULL,
    command_name TEXT    NOT NULL,
    mode         TEXT    NOT NULL,
    role_ids     TEXT,
    updated_at   TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (guild_id, command_name)
);

CREATE TABLE IF NOT EXISTS shared_profiles (
    user_id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    twitter_id TEXT,
    birth_month INTEGER,
    birth_day INTEGER,
    start_year INTEGER,
    start_month INTEGER,
    start_day INTEGER,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS server_setting_transfers (
    token_hash TEXT PRIMARY KEY,
    source_guild_id INTEGER NOT NULL,
    target_guild_id INTEGER NOT NULL,
    notify_absent INTEGER NOT NULL,
    avatar_source TEXT NOT NULL,
    expires_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS notification_attempts (
    id INTEGER PRIMARY KEY,
    guild_id INTEGER NOT NULL,
    target_date TEXT NOT NULL,
    user_id INTEGER NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('birthday', 'anniversary')),
    channel_id INTEGER NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('sending', 'sent', 'failed', 'unknown')),
    actor_id INTEGER,
    message_id INTEGER,
    reason TEXT,
    started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    finished_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_notification_history ON notification_attempts(guild_id, id DESC);
CREATE INDEX IF NOT EXISTS idx_notification_event
    ON notification_attempts(guild_id, target_date, user_id, kind, id DESC);
CREATE UNIQUE INDEX IF NOT EXISTS idx_notification_delivery
    ON notification_attempts(guild_id, target_date, user_id, kind)
    WHERE status IN ('sending', 'sent', 'unknown');

CREATE INDEX IF NOT EXISTS idx_birth      ON user_profiles(guild_id, birth_month, birth_day);
CREATE INDEX IF NOT EXISTS idx_start_date ON user_profiles(guild_id, start_month, start_day);
CREATE INDEX IF NOT EXISTS idx_profile_user ON user_profiles(user_id);
CREATE INDEX IF NOT EXISTS idx_shared_birth ON shared_profiles(birth_month, birth_day);
CREATE INDEX IF NOT EXISTS idx_shared_start ON shared_profiles(start_month, start_day);
"""

SHARED_PROFILE_COLUMNS = "0 AS guild_id, 1 AS require_membership, shared_profiles.*"
PROFILE_FIELDS = "user_id, name, twitter_id, birth_month, birth_day, start_year, start_month, start_day"


@dataclass
class UserProfile:
    guild_id: int
    user_id: int
    name: str
    twitter_id: Optional[str]
    birth_month: Optional[int]
    birth_day: Optional[int]
    start_year: Optional[int]
    start_month: Optional[int]
    start_day: Optional[int]
    require_membership: bool = False


@dataclass
class CommandPermission:
    guild_id: int
    command_name: str
    mode: str
    role_ids: list[int]


@dataclass(frozen=True)
class NotificationAttempt:
    id: int
    guild_id: int
    target_date: str
    user_id: int
    kind: str
    channel_id: int
    status: str
    actor_id: int | None
    message_id: int | None
    reason: str | None
    started_at: str
    finished_at: str | None


@dataclass(frozen=True)
class ProfileMerge:
    ready: int
    conflicts: frozenset[int]
    invalid: frozenset[int]
    revision: str


def _profile_values(profile: UserProfile) -> tuple:
    return (
        profile.user_id, profile.name, profile.twitter_id, profile.birth_month,
        profile.birth_day, profile.start_year, profile.start_month, profile.start_day,
    )


def profile_source_revision(profiles: list[UserProfile]) -> str:
    values = [(profile.guild_id, *_profile_values(profile)) for profile in profiles]
    return hashlib.sha256(json.dumps(values, ensure_ascii=True, default=repr).encode()).hexdigest()


def can_create_from_profile(profile: UserProfile) -> bool:
    try:
        if (
            not 0 < profile.user_id <= 2**63 - 1
            or not 1 <= len(profile.name) <= 64
            or not profile.name.strip()
        ):
            return False
        normalize_twitter(profile.twitter_id)
        if (profile.birth_month, profile.birth_day) != (None, None):
            parse_md(f"{profile.birth_month:02d}/{profile.birth_day:02d}")
        if (profile.start_year, profile.start_month, profile.start_day) != (None, None, None):
            parse_ymd(f"{profile.start_year:04d}/{profile.start_month:02d}/{profile.start_day:02d}")
        return True
    except (AttributeError, TypeError, ValueError):
        return False


async def _profile_sources(db: aiosqlite.Connection) -> str:
    current = f"SELECT guild_id, require_membership, {PROFILE_FIELDS} FROM user_profiles"
    async with db.execute("PRAGMA table_info(_legacy_user_profiles)") as cur:
        columns = {row[1] for row in await cur.fetchall()}
    if set(PROFILE_FIELDS.split(", ")) <= columns:
        current += f" UNION ALL SELECT 0, 1, {PROFILE_FIELDS} FROM _legacy_user_profiles"
    return current


async def _fetch_profile_sources(db: aiosqlite.Connection, user_id: int) -> list[UserProfile]:
    sources = await _profile_sources(db)
    async with db.execute(
        f"SELECT * FROM ({sources}) WHERE user_id = ? ORDER BY guild_id", (user_id,),
    ) as cur:
        return [_row_to_profile(row) for row in await cur.fetchall()]


INSERT_SHARED_PROFILE = f"""
    INSERT INTO shared_profiles ({PROFILE_FIELDS})
    VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(user_id)
"""


def _row_to_profile(r) -> UserProfile:
    return UserProfile(
        guild_id=r["guild_id"],
        user_id=r["user_id"],
        name=r["name"],
        twitter_id=r["twitter_id"],
        birth_month=r["birth_month"],
        birth_day=r["birth_day"],
        start_year=r["start_year"],
        start_month=r["start_month"],
        start_day=r["start_day"],
        require_membership=bool(r["require_membership"]),
    )


class Database:
    def __init__(self, path: str):
        self.path = path

    # ---------- 初期化 ----------
    async def init(self) -> None:
        async with aiosqlite.connect(self.path) as db:
            await self._migrate_legacy_user_profiles(db)
            await db.executescript(SCHEMA)
            await self._migrate_columns(db)
            await db.commit()

    async def _migrate_legacy_user_profiles(self, db: aiosqlite.Connection) -> None:
        """旧スキーマ (guild_id 列を持たない) を _legacy_user_profiles に退避する。

        旧データはサーバーが特定できないため自動移行はせず、退避のみ行う。
        ユーザーは各サーバーで /profile を再登録する。必要なら手動 SQL で移行可能。
        """
        async with db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='user_profiles'"
        ) as cur:
            exists = await cur.fetchone()
        if not exists:
            return
        async with db.execute("PRAGMA table_info(user_profiles)") as cur:
            cols = {row[1] for row in await cur.fetchall()}
        if "guild_id" in cols:
            return  # 既に新スキーマ
        # 旧スキーマ -> リネーム退避
        await db.execute(
            "ALTER TABLE user_profiles RENAME TO _legacy_user_profiles"
        )

    async def _migrate_columns(self, db: aiosqlite.Connection) -> None:
        """既存 DB に不足しているカラムを追加する。"""
        async with db.execute("PRAGMA table_info(user_profiles)") as cur:
            profile_cols = {row[1] for row in await cur.fetchall()}
        if "require_membership" not in profile_cols:
            await db.execute(
                "ALTER TABLE user_profiles ADD COLUMN require_membership INTEGER NOT NULL DEFAULT 0"
            )

        async with db.execute("PRAGMA table_info(server_settings)") as cur:
            cols = {row[1] for row in await cur.fetchall()}
        if "notify_absent" not in cols:
            await db.execute(
                "ALTER TABLE server_settings ADD COLUMN notify_absent INTEGER NOT NULL DEFAULT 0"
            )
        if "avatar_source" not in cols:
            await db.execute(
                "ALTER TABLE server_settings ADD COLUMN avatar_source TEXT NOT NULL DEFAULT 'twitter'"
            )

    # ---------- user_profiles ----------
    async def upsert_profile(self, profile: UserProfile) -> None:
        await self.upsert_profiles([profile])

    async def upsert_profiles(self, profiles: list[UserProfile]) -> None:
        sql = """
        INSERT INTO user_profiles
            (guild_id, user_id, name, twitter_id, birth_month, birth_day,
             start_year, start_month, start_day, require_membership, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
        ON CONFLICT(guild_id, user_id) DO UPDATE SET
            name        = excluded.name,
            twitter_id  = excluded.twitter_id,
            birth_month = excluded.birth_month,
            birth_day   = excluded.birth_day,
            start_year  = excluded.start_year,
            start_month = excluded.start_month,
            start_day   = excluded.start_day,
            require_membership = MAX(user_profiles.require_membership, excluded.require_membership),
            updated_at  = CURRENT_TIMESTAMP;
        """
        async with aiosqlite.connect(self.path) as db:
            await db.executemany(
                sql,
                [
                    (
                        profile.guild_id,
                        profile.user_id,
                        profile.name,
                        profile.twitter_id,
                        profile.birth_month,
                        profile.birth_day,
                        profile.start_year,
                        profile.start_month,
                        profile.start_day,
                        profile.require_membership,
                    )
                    for profile in profiles
                ],
            )
            await db.commit()

    async def get_profile(
        self, guild_id: int, user_id: int
    ) -> Optional[UserProfile]:
        async with aiosqlite.connect(self.path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT * FROM user_profiles WHERE guild_id = ? AND user_id = ?",
                (guild_id, user_id),
            ) as cur:
                row = await cur.fetchone()
        return _row_to_profile(row) if row else None

    async def delete_profile(self, guild_id: int, user_id: int) -> bool:
        async with aiosqlite.connect(self.path) as db:
            cur = await db.execute(
                "DELETE FROM user_profiles WHERE guild_id = ? AND user_id = ?",
                (guild_id, user_id),
            )
            await db.commit()
            return cur.rowcount > 0

    async def get_shared_profile(self, user_id: int) -> UserProfile | None:
        async with aiosqlite.connect(self.path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                f"SELECT {SHARED_PROFILE_COLUMNS} FROM shared_profiles WHERE user_id = ?",
                (user_id,),
            ) as cur:
                row = await cur.fetchone()
        return _row_to_profile(row) if row else None

    async def save_shared_profile(self, profile: UserProfile, *, create_only: bool = False) -> bool:
        conflict = "DO NOTHING" if create_only else """
            DO UPDATE SET name = excluded.name, twitter_id = excluded.twitter_id,
                birth_month = excluded.birth_month, birth_day = excluded.birth_day,
                start_year = excluded.start_year, start_month = excluded.start_month,
                start_day = excluded.start_day, updated_at = CURRENT_TIMESTAMP
        """
        async with aiosqlite.connect(self.path) as db:
            async with db.execute(
                f"{INSERT_SHARED_PROFILE} {conflict}", _profile_values(profile),
            ) as cur:
                changed = cur.rowcount > 0
            await db.commit()
        return changed

    async def profiles_to_migrate(self, user_id: int) -> list[UserProfile]:
        async with aiosqlite.connect(self.path) as db:
            db.row_factory = aiosqlite.Row
            return await _fetch_profile_sources(db, user_id)

    async def list_profile_accounts(
        self, query: str, after: int, limit: int, *, pending_only: bool = False,
    ) -> list[tuple[int, str, bool, int]]:
        async with aiosqlite.connect(self.path) as db:
            sources = await _profile_sources(db)
            async with db.execute(
                f"""WITH rows AS (
                        SELECT user_id, name, twitter_id, 0 AS shared FROM ({sources})
                        UNION ALL SELECT user_id, name, twitter_id, 1 FROM shared_profiles
                    )
                    SELECT user_id, COALESCE(MAX(CASE WHEN shared = 1 THEN name END), MIN(name)),
                           MAX(shared), SUM(1 - shared)
                    FROM rows WHERE user_id > ? GROUP BY user_id
                    HAVING (? = '' OR CAST(user_id AS TEXT) = ?
                            OR MAX(INSTR(LOWER(name), LOWER(?))) > 0
                            OR MAX(INSTR(LOWER(COALESCE(twitter_id, '')), LOWER(?))) > 0)
                       AND (? = 0 OR MAX(shared) = 0)
                    ORDER BY user_id LIMIT ?""",
                (after, query, query, query, query, pending_only, limit),
            ) as cur:
                return [(uid, name, bool(shared), count) for uid, name, shared, count in await cur.fetchall()]

    async def preview_profile_merge(self) -> ProfileMerge:
        async with aiosqlite.connect(self.path) as db:
            db.row_factory = aiosqlite.Row
            summary, _ = await self._profile_merge_candidates(db)
            return summary

    async def apply_profile_merge(self, revision: str) -> int | None:
        async with aiosqlite.connect(self.path) as db:
            db.row_factory = aiosqlite.Row
            await db.execute("BEGIN IMMEDIATE")
            summary, eligible = await self._profile_merge_candidates(db)
            if summary.revision != revision:
                return None
            async with db.executemany(f"{INSERT_SHARED_PROFILE} DO NOTHING", map(_profile_values, eligible)) as cur:
                created = cur.rowcount
            await db.commit()
            return created

    async def apply_profile_source(self, user_id: int, guild_id: int, revision: str) -> bool:
        async with aiosqlite.connect(self.path) as db:
            db.row_factory = aiosqlite.Row
            await db.execute("BEGIN IMMEDIATE")
            candidates = await _fetch_profile_sources(db, user_id)
            if profile_source_revision(candidates) != revision:
                return False
            source = next((candidate for candidate in candidates if candidate.guild_id == guild_id), None)
            if source is None or not can_create_from_profile(source):
                return False
            async with db.execute(f"{INSERT_SHARED_PROFILE} DO NOTHING", _profile_values(source)) as cur:
                created = cur.rowcount == 1
            await db.commit()
            return created

    @staticmethod
    async def _profile_merge_candidates(db: aiosqlite.Connection) -> tuple[ProfileMerge, list[UserProfile]]:
        sources = await _profile_sources(db)
        async with db.execute(
            f"""SELECT * FROM ({sources}) AS candidate
                WHERE NOT EXISTS (SELECT 1 FROM shared_profiles WHERE user_id = candidate.user_id)
                ORDER BY candidate.user_id, candidate.guild_id""",
        ) as cur:
            profiles = [_row_to_profile(row) for row in await cur.fetchall()]
        groups: dict[int, list[UserProfile]] = {}
        for profile in profiles:
            groups.setdefault(profile.user_id, []).append(profile)
        eligible = []
        conflicts: set[int] = set()
        invalid: set[int] = set()
        for user_id, group in groups.items():
            if len({_profile_values(profile) for profile in group}) > 1:
                conflicts.add(user_id)
            elif can_create_from_profile(group[0]):
                eligible.append(group[0])
            else:
                invalid.add(user_id)
        return ProfileMerge(
            len(eligible), frozenset(conflicts), frozenset(invalid), profile_source_revision(profiles),
        ), eligible

    async def notification_profiles(
        self, guild_id: int | None, month: int, day: int
    ) -> list[UserProfile]:
        matches_date = "(birth_month = ? AND birth_day = ?) OR (start_month = ? AND start_day = ?)"
        date_params = (month, day, month, day)
        configured = "guild_id IN (SELECT guild_id FROM server_settings)"
        guild_filter = "guild_id = ?" if guild_id is not None else configured
        guild_params = (guild_id,) if guild_id is not None else ()
        async with aiosqlite.connect(self.path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                f"""SELECT guild_id, require_membership, user_id, name, twitter_id,
                           birth_month, birth_day, start_year, start_month, start_day
                    FROM user_profiles
                    WHERE {guild_filter} AND ({matches_date})
                      AND NOT EXISTS (
                          SELECT 1 FROM shared_profiles WHERE user_id = user_profiles.user_id
                      )
                    UNION ALL
                    SELECT 0, 1, user_id, name, twitter_id, birth_month, birth_day,
                           start_year, start_month, start_day
                    FROM shared_profiles WHERE {matches_date}""",
                (*guild_params, *date_params, *date_params),
            ) as cur:
                rows = await cur.fetchall()
        return [_row_to_profile(row) for row in rows]

    async def find_birthdays(
        self, guild_id: int, month: int, day: int
    ) -> list[UserProfile]:
        return await self._find_by_md(guild_id, "birth_month", "birth_day", month, day)

    async def find_anniversaries(
        self, guild_id: int, month: int, day: int
    ) -> list[UserProfile]:
        return await self._find_by_md(guild_id, "start_month", "start_day", month, day)

    async def _find_by_md(
        self, guild_id: int, m_col: str, d_col: str, month: int, day: int
    ) -> list[UserProfile]:
        sql = (
            f"SELECT * FROM user_profiles "
            f"WHERE guild_id = ? AND {m_col} = ? AND {d_col} = ?"
        )
        async with aiosqlite.connect(self.path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(sql, (guild_id, month, day)) as cur:
                rows = await cur.fetchall()
        return [_row_to_profile(r) for r in rows]

    async def list_profiles(
        self, guild_id: int, user_ids: list[int] | None = None
    ) -> list[UserProfile]:
        """指定サーバーのプロフィール一覧。user_ids 指定時はそれに含まれるもののみ。"""
        async with aiosqlite.connect(self.path) as db:
            db.row_factory = aiosqlite.Row
            if user_ids is None:
                async with db.execute(
                    "SELECT * FROM user_profiles WHERE guild_id = ?",
                    (guild_id,),
                ) as cur:
                    rows = await cur.fetchall()
            else:
                if not user_ids:
                    return []
                placeholders = ",".join("?" for _ in user_ids)
                async with db.execute(
                    f"SELECT * FROM user_profiles "
                    f"WHERE guild_id = ? AND user_id IN ({placeholders})",
                    (guild_id, *user_ids),
                ) as cur:
                    rows = await cur.fetchall()
        return [_row_to_profile(r) for r in rows]

    async def list_member_profiles(self, guild_id: int, member_ids: list[int]) -> list[UserProfile]:
        profiles = {}
        async with aiosqlite.connect(self.path) as db:
            db.row_factory = aiosqlite.Row
            for offset in range(0, len(member_ids), 500):
                group = member_ids[offset:offset + 500]
                placeholders = ",".join("?" for _ in group)
                for columns, table, where, params in (
                    ("*", "user_profiles", "guild_id = ? AND ", (guild_id, *group)),
                    (SHARED_PROFILE_COLUMNS, "shared_profiles", "", group),
                ):
                    async with db.execute(
                        f"SELECT {columns} FROM {table} WHERE {where}user_id IN ({placeholders})",
                        params,
                    ) as cur:
                        for row in await cur.fetchall():
                            profiles[row["user_id"]] = _row_to_profile(row)
        return list(profiles.values())

    # ---------- server_settings ----------
    async def set_channel(self, guild_id: int, channel_id: int) -> None:
        sql = """
        INSERT INTO server_settings (guild_id, channel_id, updated_at)
        VALUES (?, ?, CURRENT_TIMESTAMP)
        ON CONFLICT(guild_id) DO UPDATE SET
            channel_id = excluded.channel_id,
            updated_at = CURRENT_TIMESTAMP;
        """
        async with aiosqlite.connect(self.path) as db:
            await db.execute(sql, (guild_id, channel_id))
            await db.commit()

    async def get_channel(self, guild_id: int) -> Optional[int]:
        async with aiosqlite.connect(self.path) as db:
            async with db.execute(
                "SELECT channel_id FROM server_settings WHERE guild_id = ?",
                (guild_id,),
            ) as cur:
                row = await cur.fetchone()
        return row[0] if row else None

    async def set_notify_absent(self, guild_id: int, value: bool) -> None:
        async with aiosqlite.connect(self.path) as db:
            cur = await db.execute(
                "UPDATE server_settings SET notify_absent = ?, updated_at = CURRENT_TIMESTAMP WHERE guild_id = ?",
                (1 if value else 0, guild_id),
            )
            if cur.rowcount == 0:
                raise LookupError(
                    "channel 未設定です。先に /config channel でチャンネルを設定してください。"
                )
            await db.commit()

    async def get_notify_absent(self, guild_id: int) -> bool:
        async with aiosqlite.connect(self.path) as db:
            async with db.execute(
                "SELECT notify_absent FROM server_settings WHERE guild_id = ?",
                (guild_id,),
            ) as cur:
                row = await cur.fetchone()
        return bool(row[0]) if row else False

    async def set_avatar_source(self, guild_id: int, source: str) -> None:
        """`twitter` または `discord` を設定。channel 未設定なら LookupError。"""
        if source not in ("twitter", "discord"):
            raise ValueError(f"unknown avatar source: {source}")
        async with aiosqlite.connect(self.path) as db:
            cur = await db.execute(
                "UPDATE server_settings SET avatar_source = ?, updated_at = CURRENT_TIMESTAMP WHERE guild_id = ?",
                (source, guild_id),
            )
            if cur.rowcount == 0:
                raise LookupError(
                    "channel 未設定です。先に /config channel でチャンネルを設定してください。"
                )
            await db.commit()

    async def get_avatar_source(self, guild_id: int) -> str:
        async with aiosqlite.connect(self.path) as db:
            async with db.execute(
                "SELECT avatar_source FROM server_settings WHERE guild_id = ?",
                (guild_id,),
            ) as cur:
                row = await cur.fetchone()
        return row[0] if row else "twitter"

    async def all_channels(self) -> list[tuple[int, int, bool, str]]:
        """全 (guild_id, channel_id, notify_absent, avatar_source) を返す。"""
        async with aiosqlite.connect(self.path) as db:
            async with db.execute(
                "SELECT guild_id, channel_id, notify_absent, avatar_source FROM server_settings"
            ) as cur:
                return [
                    (r[0], r[1], bool(r[2]), r[3] or "twitter")
                    for r in await cur.fetchall()
                ]

    async def offer_settings_transfer(
        self, token_hash: str, source_id: int, target_id: int, expires_at: int, now: int
    ) -> bool:
        async with aiosqlite.connect(self.path) as db:
            await db.execute("DELETE FROM server_setting_transfers WHERE expires_at <= ?", (now,))
            async with db.execute(
                """INSERT INTO server_setting_transfers
                   SELECT ?, guild_id, ?, notify_absent, avatar_source, ?
                   FROM server_settings WHERE guild_id = ?""",
                (token_hash, target_id, expires_at, source_id),
            ) as cur:
                created = cur.rowcount == 1
            await db.commit()
        return created

    async def preview_settings_transfer(self, token_hash: str, target_id: int, now: int):
        async with aiosqlite.connect(self.path) as db:
            async with db.execute(
                """SELECT source_guild_id, notify_absent, avatar_source FROM server_setting_transfers
                   WHERE token_hash = ? AND target_guild_id = ? AND expires_at > ?""",
                (token_hash, target_id, now),
            ) as cur:
                return await cur.fetchone()

    async def accept_settings_transfer(self, token_hash: str, target_id: int, now: int) -> bool:
        async with aiosqlite.connect(self.path) as db:
            await db.execute("BEGIN IMMEDIATE")
            async with db.execute(
                """SELECT notify_absent, avatar_source FROM server_setting_transfers
                   WHERE token_hash = ? AND target_guild_id = ? AND expires_at > ?""",
                (token_hash, target_id, now),
            ) as cur:
                settings = await cur.fetchone()
            if settings is None:
                return False
            async with db.execute(
                """UPDATE server_settings
                   SET notify_absent = ?, avatar_source = ?, updated_at = CURRENT_TIMESTAMP
                   WHERE guild_id = ?""",
                (*settings, target_id),
            ) as cur:
                if cur.rowcount != 1:
                    return False
            await db.execute("DELETE FROM server_setting_transfers WHERE token_hash = ?", (token_hash,))
            await db.commit()
        return True

    # ---------- notification_attempts ----------
    async def claim_notification(
        self, guild_id: int, target_date: str, user_id: int, kind: str, channel_id: int,
        *, retry_id: int | None = None, actor_id: int | None = None,
    ) -> int | None:
        async with aiosqlite.connect(self.path) as db:
            await db.execute("BEGIN IMMEDIATE")
            async with db.execute(
                """SELECT id, status FROM notification_attempts
                   WHERE guild_id = ? AND target_date = ? AND user_id = ? AND kind = ?
                   ORDER BY id DESC LIMIT 1""",
                (guild_id, target_date, user_id, kind),
            ) as cur:
                latest = await cur.fetchone()
            if (retry_id is None and latest is not None) or (
                retry_id is not None and latest != (retry_id, "failed")
            ):
                return None
            async with db.execute(
                """INSERT INTO notification_attempts
                       (guild_id, target_date, user_id, kind, channel_id, status, actor_id)
                   VALUES (?, ?, ?, ?, ?, 'sending', ?)""",
                (guild_id, target_date, user_id, kind, channel_id, actor_id),
            ) as cur:
                attempt_id = cur.lastrowid
            await db.commit()
            return attempt_id

    async def finish_notification(
        self, attempt_id: int, status: str, *, message_id: int | None = None, reason: str | None = None,
    ) -> None:
        async with aiosqlite.connect(self.path) as db:
            await db.execute(
                """UPDATE notification_attempts
                   SET status = ?, message_id = ?, reason = ?, finished_at = CURRENT_TIMESTAMP
                   WHERE id = ? AND status = 'sending'""",
                (status, message_id, reason, attempt_id),
            )
            await db.commit()

    async def get_notification_attempt(self, guild_id: int, attempt_id: int) -> NotificationAttempt | None:
        async with aiosqlite.connect(self.path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT * FROM notification_attempts WHERE guild_id = ? AND id = ?", (guild_id, attempt_id)
            ) as cur:
                row = await cur.fetchone()
        return NotificationAttempt(**dict(row)) if row else None

    async def list_notification_attempts(
        self, guild_id: int, *, before: int | None = None, limit: int = 30,
    ) -> list[tuple[NotificationAttempt, bool]]:
        before_clause = "AND history.id < ?" if before is not None else ""
        params = (guild_id, before, limit) if before is not None else (guild_id, limit)
        async with aiosqlite.connect(self.path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                f"""SELECT history.*, history.status = 'failed' AND NOT EXISTS (
                        SELECT 1 FROM notification_attempts AS newer
                        WHERE newer.guild_id = history.guild_id AND newer.target_date = history.target_date
                          AND newer.user_id = history.user_id AND newer.kind = history.kind AND newer.id > history.id
                    ) AS retryable
                    FROM notification_attempts AS history WHERE history.guild_id = ? {before_clause}
                    ORDER BY history.id DESC LIMIT ?""",
                params,
            ) as cur:
                rows = await cur.fetchall()
        entries = []
        for row in rows:
            entry = dict(row)
            retryable = bool(entry.pop("retryable"))
            entries.append((NotificationAttempt(**entry), retryable))
        return entries

    # ---------- command_permissions ----------
    async def set_permission(
        self,
        guild_id: int,
        command_name: str,
        mode: str,
        role_ids: list[int] | None = None,
    ) -> None:
        if mode not in ("owner", "everyone", "role"):
            raise ValueError(f"unknown mode: {mode}")
        csv = ",".join(str(r) for r in (role_ids or []))
        sql = """
        INSERT INTO command_permissions
            (guild_id, command_name, mode, role_ids, updated_at)
        VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
        ON CONFLICT(guild_id, command_name) DO UPDATE SET
            mode       = excluded.mode,
            role_ids   = excluded.role_ids,
            updated_at = CURRENT_TIMESTAMP;
        """
        async with aiosqlite.connect(self.path) as db:
            await db.execute(sql, (guild_id, command_name, mode, csv))
            await db.commit()

    async def get_permission(
        self, guild_id: int, command_name: str
    ) -> Optional[CommandPermission]:
        async with aiosqlite.connect(self.path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT * FROM command_permissions WHERE guild_id = ? AND command_name = ?",
                (guild_id, command_name),
            ) as cur:
                row = await cur.fetchone()
        if not row:
            return None
        ids = [int(s) for s in (row["role_ids"] or "").split(",") if s]
        return CommandPermission(
            guild_id=row["guild_id"],
            command_name=row["command_name"],
            mode=row["mode"],
            role_ids=ids,
        )

    async def list_permissions(self, guild_id: int) -> list[CommandPermission]:
        async with aiosqlite.connect(self.path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT * FROM command_permissions WHERE guild_id = ?",
                (guild_id,),
            ) as cur:
                rows = await cur.fetchall()
        return [
            CommandPermission(
                guild_id=r["guild_id"],
                command_name=r["command_name"],
                mode=r["mode"],
                role_ids=[int(s) for s in (r["role_ids"] or "").split(",") if s],
            )
            for r in rows
        ]
