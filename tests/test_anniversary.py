"""通知集計ロジックのテスト（Discord 部分はモック）。"""
from asyncio import gather
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from db.database import Database, UserProfile
from cogs.anniversary_cog import AnniversaryCog


@pytest.fixture
async def db(tmp_path):
    d = Database(str(tmp_path / "n.db"))
    await d.init()
    return d


def _profile(guild_id, user_id, **kw):
    base = dict(
        guild_id=guild_id, user_id=user_id, name=f"u{user_id}", twitter_id=None,
        birth_month=4, birth_day=15,
        start_year=2020, start_month=4, start_day=15,
    )
    base.update(kw)
    return UserProfile(**base)


def _make_cog(db):
    cog = AnniversaryCog.__new__(AnniversaryCog)
    members = [SimpleNamespace(id=user_id) for user_id in (1, 10, 20)]
    cog.bot = SimpleNamespace(get_guild=lambda _id: SimpleNamespace(unavailable=False, members=members))
    cog.db = db
    cog._send_to_channel = AsyncMock()
    return cog


async def test_no_channels(db):
    cog = _make_cog(db)
    result = await cog.run_for_date(date(2026, 5, 5))
    assert result == {"birthdays": 0, "anniversaries": 0, "channels": 0}


async def test_only_matching_guild_is_notified(db):
    """guild=1 にだけ対象がいる -> guild=2 のチャンネルには通知が飛ばない。"""
    await db.upsert_profile(_profile(1, 10, birth_month=5, birth_day=5))
    await db.upsert_profile(_profile(2, 20, birth_month=12, birth_day=31))
    await db.set_channel(1, 100)
    await db.set_channel(2, 200)

    cog = _make_cog(db)
    result = await cog.run_for_date(date(2026, 5, 5))
    assert result["birthdays"] == 1
    assert result["anniversaries"] == 0
    assert result["channels"] == 1
    cog._send_to_channel.assert_awaited_once()
    args = cog._send_to_channel.await_args.args
    assert args[0] == 1  # guild_id


async def test_isolated_per_guild(db):
    """同一ユーザー ID が複数ギルドに登録されていても、それぞれのギルドにのみ通知。"""
    await db.upsert_profile(_profile(1, 10, birth_month=5, birth_day=5))
    await db.upsert_profile(_profile(2, 10, birth_month=5, birth_day=5))
    await db.set_channel(1, 100)
    await db.set_channel(2, 200)

    cog = _make_cog(db)
    result = await cog.run_for_date(date(2026, 5, 5))
    assert result["birthdays"] == 2
    assert result["channels"] == 2
    assert cog._send_to_channel.await_count == 2


async def test_notify_absent_includes_legacy_profiles(db):
    await db.upsert_profile(_profile(10, 1, birth_month=5, birth_day=5))
    await db.set_channel(10, 100)
    await db.set_notify_absent(10, True)

    cog = _make_cog(db)
    cog.bot.get_guild = lambda _id: None
    assert (await cog.run_for_date(date(2026, 5, 5)))["birthdays"] == 1


async def test_anniversary_year_calc(db):
    await db.upsert_profile(_profile(1, 1, start_year=2018, start_month=5, start_day=5,
                                     birth_month=1, birth_day=1))
    await db.set_channel(1, 1)
    cog = _make_cog(db)
    result = await cog.run_for_date(date(2026, 5, 5))
    assert result["anniversaries"] == 1
    args = cog._send_to_channel.await_args.args
    assert args[2] == date(2026, 5, 5)


async def test_shared_dates_follow_membership_and_replace_legacy_dates(db):
    await db.set_channel(1, 100)
    await db.set_channel(2, 200)
    await db.set_channel(3, 300)
    await db.set_notify_absent(3, True)
    await db.upsert_profile(_profile(1, 42, birth_month=6, birth_day=1))
    await db.save_shared_profile(_profile(0, 42, require_membership=True))
    guilds = {
        guild_id: SimpleNamespace(unavailable=False, members=[SimpleNamespace(id=42)])
        for guild_id in (1, 2)
    }
    guilds[3] = SimpleNamespace(unavailable=False, members=[])
    cog = _make_cog(db)
    cog.bot.get_guild = guilds.get
    result = await cog.run_for_date(date(2026, 4, 15))
    assert result == {"birthdays": 2, "anniversaries": 2, "channels": 2}
    assert {call.args[0] for call in cog._send_to_channel.await_args_list} == {1, 2}
    assert await cog.targets_for_date(1, date(2026, 6, 1)) == ([], [])
    guilds[2].members.clear()
    assert (await cog.run_for_date(date(2026, 4, 15)))["channels"] == 1


async def test_failed_notification_can_be_retried_once_and_keeps_attempt_history(db):
    today = date(2026, 4, 15)
    await db.set_channel(1, 100)
    await db.upsert_profile(_profile(1, 10, start_month=None, start_day=None))
    guild = SimpleNamespace(id=1, unavailable=False, members=[SimpleNamespace(id=10)], get_member=lambda _id: None)
    original = MagicMock(spec=discord.TextChannel)
    original.guild = guild
    original.send = AsyncMock(side_effect=discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "denied"))
    replacement = MagicMock(spec=discord.TextChannel)
    replacement.guild = guild
    replacement.send = AsyncMock(return_value=SimpleNamespace(id=555))
    cog = AnniversaryCog.__new__(AnniversaryCog)
    cog.db = db
    cog.bot = SimpleNamespace(get_guild=lambda _id: guild, get_channel={100: original, 200: replacement}.get)

    await cog.run_for_date(today)
    [(attempt, retryable)] = await db.list_notification_attempts(1)
    assert retryable and (attempt.status, attempt.reason) == ("failed", "Forbidden")
    assert await cog.retry_notification(2, attempt.id, 42) == "unavailable"
    await db.set_channel(1, 200)
    results = await gather(*[cog.retry_notification(1, attempt.id, 42) for _ in range(2)])
    assert sorted(results) == ["sent", "unavailable"]
    replacement.send.assert_awaited_once()
    await cog.run_for_date(today)
    replacement.send.assert_awaited_once()
    [(sent, sent_retryable), (failed, failed_retryable)] = await db.list_notification_attempts(1)
    assert (sent.status, sent.channel_id, sent.message_id, sent.actor_id) == ("sent", 200, 555, 42)
    assert not sent_retryable and not failed_retryable and failed.id == attempt.id


async def test_uncertain_notification_does_not_offer_retry(db):
    today = date(2026, 4, 15)
    await db.set_channel(1, 100)
    await db.upsert_profile(_profile(1, 10, start_month=None, start_day=None))
    guild = SimpleNamespace(id=1, unavailable=False, members=[SimpleNamespace(id=10)], get_member=lambda _id: None)
    channel = MagicMock(spec=discord.TextChannel)
    channel.guild = guild
    channel.send = AsyncMock(side_effect=TimeoutError)
    cog = AnniversaryCog.__new__(AnniversaryCog)
    cog.db = db
    cog.bot = SimpleNamespace(get_guild=lambda _id: guild, get_channel=lambda _id: channel)
    await cog.run_for_date(today)
    [(attempt, retryable)] = await db.list_notification_attempts(1)
    assert attempt.status == "unknown" and not retryable
    assert await cog.retry_notification(1, attempt.id, 42) == "unavailable"
    channel.send.assert_awaited_once()
