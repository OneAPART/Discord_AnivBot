from asyncio import get_running_loop
from dataclasses import replace
from datetime import date, datetime
from http.cookies import SimpleCookie
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import parse_qs, urlencode, urlsplit

import aiosqlite
import discord
import pytest
from aiohttp import MultipartWriter, StreamReader
from aiohttp.base_protocol import BaseProtocol
from aiohttp.test_utils import make_mocked_request
from multidict import MultiDict, MultiDictProxy

from cogs.anniversary_cog import AnniversaryCog, JST
from dashboard import LOGIN_COOKIE, Dashboard, Settings, response_headers, token_digest
from db.database import Database, UserProfile, profile_source_revision
from db.restore import RestoreStore
from scripts.restore_backup import restore_backup


def discord_response(payload):
    response = MagicMock()
    response.__aenter__.return_value = SimpleNamespace(
        json=AsyncMock(return_value=payload), raise_for_status=MagicMock(),
    )
    return response


class DashboardClient:
    """Dispatch through aiohttp's router and middleware using in-memory requests."""

    def __init__(self, app):
        self.app = app
        self.cookies = SimpleCookie()

    async def request(self, method, path, *, data=None, params=None, headers=None, multipart=None):
        if params:
            path = f"{path}?{urlencode(params)}"
        cookie = self.cookies.output(header="", sep=";").strip()
        request_args = {}
        headers = {"Cookie": cookie, **(headers or {})}
        if multipart is not None:
            body = bytearray()

            async def write(chunk):
                body.extend(chunk)

            await multipart.write(SimpleNamespace(write=write))
            protocol = BaseProtocol(get_running_loop())
            payload = StreamReader(protocol, limit=256 * 1024)
            payload.feed_data(body)
            payload.feed_eof()
            headers.update({"Content-Type": multipart.content_type, "Content-Length": str(len(body))})
            request_args["payload"] = payload
        request = make_mocked_request(method, path, headers=headers, app=self.app, **request_args)
        if data is not None:
            request._post = MultiDictProxy(MultiDict(data))
        route = await self.app.router.resolve(request)
        response = await response_headers(request, route.handler)
        for name, morsel in response.cookies.items():
            if morsel["max-age"] == "0":
                self.cookies.pop(name, None)
            else:
                self.cookies[name] = morsel.value
        return response


@pytest.fixture
async def dashboard(tmp_path):
    db = Database(str(tmp_path / "dashboard.db"))
    await db.init()
    me = object()
    member = SimpleNamespace(id=42, roles=[], guild_permissions=discord.Permissions.none())
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = 100
    channel.name = "general"
    channel.permissions_for.return_value = discord.Permissions(
        view_channel=True, send_messages=True, embed_links=True
    )
    guilds = {
        guild_id: SimpleNamespace(
            id=guild_id, name=f"guild {guild_id}", owner_id=90 + guild_id, unavailable=False,
            get_member=lambda _id: member, fetch_member=AsyncMock(return_value=member),
            text_channels=[channel], me=me, get_channel={100: channel}.get,
        )
        for guild_id in (1, 2, 3)
    }
    guilds[3].get_member = lambda _id: None
    bot = SimpleNamespace(is_ready=lambda: True, get_guild=guilds.get, guilds=list(guilds.values()))
    http = MagicMock()
    http.post.return_value = discord_response({"access_token": "test-token"})
    http.get.side_effect = [
        discord_response({"id": "42", "username": "<alice>"}),
        discord_response([{"id": "1"}, {"id": "2"}, {"id": "4"}]),
    ]
    settings = Settings("client", "secret", "http://127.0.0.1:8080", "127.0.0.1", 8080)
    app = Dashboard(bot, db, settings, http)
    return DashboardClient(app.app()), app, guilds, member


async def authorize(client, dashboard, user_id=42):
    response = await client.request("GET", "/login")
    assert response.status == 303
    query = parse_qs(urlsplit(response.headers["Location"]).query)
    assert query["scope"] == ["identify guilds"]
    assert query["code_challenge_method"] == ["S256"]
    assert response.cookies[LOGIN_COOKIE]["httponly"]
    callback_query = {"state": query["state"][0], "code": "test-code"}
    callback = await client.request("GET", "/oauth/callback", params=callback_query)
    assert callback.status == 303
    return next(session for _, session in dashboard.sessions.values() if session.user_id == user_id), callback_query


async def test_login_and_save_one_profile_for_all_guilds(dashboard):
    client, app, _, _ = dashboard
    session, callback_query = await authorize(client, app)
    replay = await client.request("GET", "/oauth/callback", params=callback_query)
    assert replay.status == 400

    page = await client.request("GET", "/")
    html = page.text
    assert "&lt;alice&gt;" in html
    assert "guild 1" in html and "guild 2" in html
    assert "guild 3" not in html
    data = MultiDict([
        ("csrf", session.csrf), ("name", "Alice"), ("birthday", "02/29"),
        ("create", "1"),
    ])
    response = await client.request("POST", "/profiles", data=data)
    assert response.status == 303
    profile = await app.db.get_shared_profile(42)
    assert (profile.name, profile.birth_month, profile.birth_day) == ("Alice", 2, 29)
    assert profile.require_membership
    assert await app.db.profiles_to_migrate(42) == []
    assert (await client.request("POST", "/profiles", data=data)).status == 409


async def test_invalid_csrf_does_not_write_profile(dashboard):
    client, app, _, _ = dashboard
    await authorize(client, app)
    response = await client.request("POST", "/profiles", data={"csrf": "invalid", "name": "Alice"})
    assert response.status == 403
    assert await app.db.get_shared_profile(42) is None


async def test_channel_write_requires_manage_guild(dashboard):
    client, app, _, member = dashboard
    session, _ = await authorize(client, app)
    data = {"csrf": session.csrf, "guild": "1", "channel": "100"}
    assert (await client.request("POST", "/channels", data=data)).status == 403
    member.guild_permissions = discord.Permissions(manage_guild=True)
    assert (await client.request("POST", "/channels", data=data)).status == 303
    assert await app.db.get_channel(1) == 100


async def test_web_profile_requires_membership_even_when_absent_notifications_enabled(dashboard):
    _, app, _, _ = dashboard
    await app.db.set_channel(1, 100)
    await app.db.set_notify_absent(1, True)
    await app.db.upsert_profiles([
        UserProfile(1, 42, "Web", None, 4, 15, None, None, None, require_membership=True),
        UserProfile(1, 43, "Discord", None, 4, 15, None, None, None),
    ])
    await app.db.upsert_profile(UserProfile(1, 42, "Edited via Discord", None, 4, 15, None, None, None))
    guild = SimpleNamespace(id=1, members=[], unavailable=False, get_member=lambda _id: None)
    channel = MagicMock(spec=discord.TextChannel)
    channel.guild = guild
    channel.send = AsyncMock(return_value=SimpleNamespace(id=1234))
    cog = AnniversaryCog.__new__(AnniversaryCog)
    cog.bot = SimpleNamespace(get_channel=lambda _id: channel, get_guild=lambda _id: guild)
    cog.db = app.db
    await cog.run_for_date(date(2026, 4, 15))
    channel.send.assert_awaited_once()
    assert channel.send.await_args.kwargs["content"] == "<@43>"


async def test_notification_management_checks_permission_and_only_previews_its_server(dashboard):
    client, app, guilds, member = dashboard
    session, _ = await authorize(client, app)
    today = datetime.now(JST).date()
    await app.db.set_channel(1, 100)
    await app.db.set_channel(2, 200)
    await app.db.upsert_profiles([
        UserProfile(1, 42, "<今日の対象者>", None, today.month, today.day, None, None, None),
        UserProfile(2, 91, "別サーバーの対象者", None, today.month, today.day, None, None, None),
    ])
    guilds[1].members = [member]
    guilds[2].members = [SimpleNamespace(id=91)]
    cog = AnniversaryCog.__new__(AnniversaryCog)
    cog.db = app.db
    cog.bot = app.bot
    attempt = await app.db.claim_notification(1, today.isoformat(), 42, "birthday", 100)
    await app.db.finish_notification(attempt, "failed", reason="Forbidden")
    other_attempt = await app.db.claim_notification(2, today.isoformat(), 91, "birthday", 200)
    await app.db.finish_notification(other_attempt, "failed", reason="Other guild")
    app.bot.get_cog = lambda _name: cog
    form = {"guild": "1", "attempt": str(attempt), "csrf": session.csrf}
    path = "/notifications"
    assert (await client.request("GET", path, params={"guild": "1"})).status == 403
    assert (await client.request("GET", f"{path}/today", params={"guild": "1"})).status == 403
    assert (await client.request("POST", f"{path}/retry", data=form)).status == 403

    member.guild_permissions = discord.Permissions(manage_guild=True)
    history = await client.request("GET", path, params={"guild": "1"})
    assert history.status == 200
    assert "送信失敗" in history.text and "今日の誕生日・活動記念日を表示" in history.text
    assert "Other guild" not in history.text
    preview = await client.request("GET", f"{path}/today", params={"guild": "1"})
    assert preview.status == 200 and "&lt;今日の対象者&gt;" in preview.text
    assert "別サーバーの対象者" not in preview.text
    assert len(await app.db.list_notification_attempts(1)) == 1
    assert (await client.request("POST", f"{path}/retry", data={**form, "csrf": "wrong"})).status == 403
    cross_guild = await client.request("POST", f"{path}/retry", data={**form, "attempt": str(other_attempt)})
    assert cross_guild.headers["Location"].endswith("result=unavailable")

    member.display_avatar = SimpleNamespace(url="https://cdn.discordapp.com/embed/avatars/0.png")
    channel = guilds[1].get_channel(100)
    channel.guild = guilds[1]
    channel.send = AsyncMock(return_value=SimpleNamespace(id=555))
    app.bot.get_channel = guilds[1].get_channel
    retry = await client.request("POST", f"{path}/retry", data=form)
    assert retry.headers["Location"].endswith("result=sent")
    channel.send.assert_awaited_once()
    updated = await client.request("GET", path, params={"guild": "1"})
    assert "送信済み" in updated.text and "https://discord.com/channels/1/100/555" in updated.text
    assert 'action="/notifications/retry"' not in updated.text


async def test_operator_can_manage_notifications_without_guild_membership(dashboard):
    client, app, guilds, _ = dashboard
    session, _ = await authorize(client, app)
    today = datetime.now(JST).date()
    guild = guilds[3]
    guild.members = [SimpleNamespace(id=53)]
    await app.db.set_channel(3, 300)
    await app.db.upsert_profile(UserProfile(3, 53, "外部サーバーの対象者", None, today.month, today.day, None, None, None))
    attempt_id = await app.db.claim_notification(3, today.isoformat(), 53, "birthday", 300)
    await app.db.finish_notification(attempt_id, "failed", reason="Forbidden")
    old_attempt_id = await app.db.claim_notification(4, today.isoformat(), 54, "birthday", 400)
    await app.db.finish_notification(old_attempt_id, "failed", reason="Forbidden")
    channel = MagicMock(spec=discord.TextChannel)
    channel.guild = guild
    channel.send = AsyncMock(return_value=SimpleNamespace(id=555))
    app.bot.get_channel = {300: channel}.get
    cog = AnniversaryCog.__new__(AnniversaryCog)
    cog.bot, cog.db = app.bot, app.db
    app.bot.get_cog = lambda _name: cog
    form = {"guild": "3", "attempt": str(attempt_id), "csrf": session.csrf}
    path = "/notifications"

    assert "guild 3" not in (await client.request("GET", "/")).text
    assert (await client.request("GET", path, params={"guild": "3"})).status == 403
    app.settings = replace(app.settings, operator_ids=frozenset({session.user_id}))
    home = await client.request("GET", "/")
    assert "全サーバーの通知履歴・今日の対象者" in home.text
    assert f'href="{path}?guild=3">guild 3' in home.text
    assert 'href="/channels?guild=3"' not in home.text

    history = await client.request("GET", path, params={"guild": "3"})
    assert history.status == 200 and "送信失敗" in history.text
    preview = await client.request("GET", f"{path}/today", params={"guild": "3"})
    assert preview.status == 200 and "外部サーバーの対象者" in preview.text
    channel.send.assert_not_awaited()
    retry = await client.request("POST", f"{path}/retry", data=form)
    assert retry.headers["Location"].endswith("result=sent")
    channel.send.assert_awaited_once()
    history = await app.db.list_notification_attempts(3)
    assert history[0][0].actor_id == session.user_id
    guild.fetch_member.assert_not_awaited()

    for route in (path, f"{path}/today"):
        assert (await client.request("GET", route, params={"guild": "4"})).status == 403
    old_form = {**form, "guild": "4", "attempt": str(old_attempt_id)}
    assert (await client.request("POST", f"{path}/retry", data=old_form)).status == 403
    guild.unavailable = True
    assert (await client.request("GET", path, params={"guild": "3"})).status == 200
    assert (await client.request("GET", f"{path}/today", params={"guild": "3"})).status == 503


async def test_migration_previews_only_own_data_and_keeps_legacy_values(dashboard):
    client, app, _, _ = dashboard
    await app.db.upsert_profiles([
        UserProfile(1, 42, "First", None, 4, 15, None, None, None),
        UserProfile(2, 42, "Second", None, 5, 16, None, None, None),
        UserProfile(3, 43, "Another user's profile", None, 7, 10, None, None, None),
    ])
    session, _ = await authorize(client, app)
    preview = await client.request("GET", "/", params={"import": "2"})
    assert 'value="Second"' in preview.text and "04/15" in preview.text
    assert "Another user" not in preview.text
    assert (await client.request("GET", "/", params={"import": "3"})).status == 404
    assert await app.db.get_shared_profile(42) is None
    form = {"csrf": session.csrf, "name": "Second", "birthday": "05/16", "create": "1"}
    assert (await client.request("POST", "/profiles", data=form)).status == 303
    assert (await app.db.get_profile(1, 42)).name == "First"
    assert (await app.db.get_shared_profile(42)).name == "Second"
    assert await app.db.notification_profiles(1, 4, 15) == []


async def test_transfer_needs_both_owners_and_can_be_used_once(dashboard):
    from time import time

    client, app, guilds, _ = dashboard
    await app.db.set_channel(1, 100)
    await app.db.set_channel(2, 200)
    await app.db.set_avatar_source(1, "discord")
    source_session, _ = await authorize(client, app)
    source = {"csrf": source_session.csrf, "source": "1", "target": "2"}
    assert (await client.request("POST", "/migration/offer", data=source)).status == 403
    guilds[1].owner_id = source_session.user_id
    assert (await client.request("POST", "/migration/offer", data=source)).status == 200
    now = int(time())
    await app.db.offer_settings_transfer(token_digest("code"), 1, 2, now + 60, now)
    target = {"csrf": source_session.csrf, "target": "2", "token": "code"}
    assert (await client.request("POST", "/migration/preview", data=target)).status == 403
    app.http.get.side_effect = [
        discord_response({"id": "92", "username": "destination owner"}),
        discord_response([{"id": "2"}]),
    ]
    target_client = DashboardClient(app.app())
    guilds[2].fetch_member.return_value = SimpleNamespace(id=92)
    target_session, _ = await authorize(target_client, app, user_id=92)
    target["csrf"] = target_session.csrf
    assert (await target_client.request("POST", "/migration/preview", data=target)).status == 200
    assert (await target_client.request("POST", "/migration/accept", data=target)).status == 303
    assert await app.db.get_avatar_source(2) == "discord"
    assert await app.db.get_channel(2) == 200
    assert (await target_client.request("POST", "/migration/accept", data=target)).status == 409


async def test_operator_backup_restores_to_new_database(dashboard, tmp_path):
    client, app, _, _ = dashboard
    session, _ = await authorize(client, app)
    form = {"csrf": session.csrf}
    assert (await client.request("POST", "/migration/backup", data=form)).status == 403
    app.settings = replace(app.settings, operator_ids=frozenset({session.user_id}))
    await app.db.set_channel(1, 100)
    await app.db.save_shared_profile(UserProfile(0, 42, "Alice", None, 5, 16, None, None, None))
    response = await client.request("POST", "/migration/backup", data=form)
    assert response.status == 200
    backup = tmp_path / "backup.db"
    backup.write_bytes(response.body)
    destination = tmp_path / "restored.db"
    restore_backup(backup, destination)
    restored = Database(str(destination))
    assert await restored.get_channel(1) == 100
    assert (await restored.get_shared_profile(42)).name == "Alice"
    with pytest.raises(FileExistsError):
        restore_backup(backup, destination)


def restore_form(csrf, contents, *, confirmed=True):
    body = MultipartWriter("form-data")
    body.append(csrf).set_content_disposition("form-data", name="csrf")
    body.append(contents).set_content_disposition("form-data", name="backup", filename="backup.db")
    if confirmed:
        body.append("1").set_content_disposition("form-data", name="confirm")
    return body


async def test_web_restore_applies_on_restart_and_keeps_old_database(dashboard, tmp_path):
    client, app, _, _ = dashboard
    session, _ = await authorize(client, app)
    path = "/migration/restore"
    archived = Database(str(tmp_path / "archive.db"))
    await archived.init()
    await archived.set_channel(1, 777)
    archive = (tmp_path / "archive.db").read_bytes()
    await app.db.set_channel(1, 100)
    form = {"csrf": session.csrf}

    response = await client.request("POST", path, multipart=restore_form(session.csrf, archive))
    assert response.status == 403
    app.settings = replace(app.settings, operator_ids=frozenset({session.user_id}))
    assert (await client.request("POST", path, multipart=restore_form("wrong", archive))).status == 403
    assert (await client.request("POST", path, multipart=restore_form(session.csrf, b"broken"))).status == 400
    unconfirmed = restore_form(session.csrf, archive, confirmed=False)
    assert (await client.request("POST", path, multipart=unconfirmed)).status == 400
    assert not app.restore.pending.exists()

    response = await client.request("POST", path, multipart=restore_form(session.csrf, archive))
    assert response.status == 303
    assert (await client.request("POST", path, multipart=restore_form(session.csrf, archive))).status == 409
    assert (await client.request("POST", f"{path}/cancel", data=form)).status == 303
    assert not app.restore.pending.exists()
    assert (await client.request("POST", path, multipart=restore_form(session.csrf, archive))).status == 303
    assert await app.db.get_channel(1) == 100

    restarted = RestoreStore(app.db.path)
    assert restarted.apply_pending()
    assert await app.db.get_channel(1) == 777
    assert await Database(str(restarted.previous)).get_channel(1) == 100
    assert not restarted.apply_pending()
    response = await client.request("POST", f"{path}/previous", data=form)
    assert response.status == 200
    assert "anniversary-before-restore.db" in response.headers["Content-Disposition"]


async def test_old_database_preserves_profiles_for_opt_in(tmp_path):
    path = tmp_path / "legacy.db"
    async with aiosqlite.connect(path) as old:
        await old.executescript("""
            CREATE TABLE user_profiles (
                user_id INTEGER PRIMARY KEY, name TEXT, twitter_id TEXT,
                birth_month INTEGER, birth_day INTEGER, start_year INTEGER,
                start_month INTEGER, start_day INTEGER
            );
            INSERT INTO user_profiles VALUES (42, 'Legacy', NULL, 4, 15, NULL, NULL, NULL);
            INSERT INTO user_profiles VALUES (43, 'Other', NULL, 4, 15, NULL, NULL, NULL);
        """)
    db = Database(str(path))
    await db.init()
    await db.init()
    candidates = await db.profiles_to_migrate(42)
    assert [(profile.guild_id, profile.name) for profile in candidates] == [(0, "Legacy")]
    assert await db.get_shared_profile(42) is None
    assert await db.notification_profiles(None, 4, 15) == []
    assert (await db.preview_profile_merge()).ready == 2


async def test_profile_lookup_is_operator_only_and_searchable(dashboard):
    client, app, guilds, _ = dashboard
    session, _ = await authorize(client, app)
    guilds[1].owner_id = session.user_id
    await app.db.upsert_profiles([
        UserProfile(1, 50, "<Alice>", "@example", 4, 15, 2020, 4, 1),
        UserProfile(2, 51, "Bob", None, 8, 29, None, None, None),
    ])
    await app.db.save_shared_profile(UserProfile(0, 50, "<Alice>", "@example", 4, 15, 2020, 4, 1))
    path = "/migration/profiles"
    assert (await client.request("GET", path)).status == 403
    assert (await client.request("GET", f"{path}/detail", params={"user": "50"})).status == 403
    assert (await client.request("POST", f"{path}/merge", data={"csrf": session.csrf})).status == 403
    app.settings = replace(app.settings, operator_ids=frozenset({session.user_id}))

    result = await client.request("GET", path, params={"q": "EXAMPLE"})
    assert "&lt;Alice&gt;" in result.text and "<Alice>" not in result.text
    assert "Bob" not in result.text
    pending = await client.request("GET", path, params={"pending": "1"})
    assert "Bob" in pending.text and "&lt;Alice&gt;" not in pending.text
    detail = await client.request("GET", f"{path}/detail", params={"user": "50"})
    assert "04/15" in detail.text and "2020/04/01" in detail.text and "@example" in detail.text
    assert "guild 1" in detail.text and "作成済み" in detail.text
    assert f'action="{path}/create"' not in detail.text


async def test_operator_merge_groups_by_discord_id_and_preserves_conflicts(dashboard):
    client, app, _, _ = dashboard
    session, _ = await authorize(client, app)
    app.settings = replace(app.settings, operator_ids=frozenset({session.user_id}))
    first = UserProfile(1, 50, "Same", None, 4, 15, None, None, None)
    await app.db.upsert_profiles([
        first, replace(first, guild_id=2), replace(first, user_id=51),
        replace(first, user_id=52), replace(first, user_id=52, guild_id=2, birth_day=16),
        replace(first, user_id=53), replace(first, user_id=54, birth_day=99),
    ])
    existing = replace(first, guild_id=0, user_id=53, name="Already saved")
    await app.db.save_shared_profile(existing)
    summary = await app.db.preview_profile_merge()
    assert summary.ready == 2 and summary.conflicts == {52} and summary.invalid == {54}
    path = "/migration/profiles"
    form = {"csrf": session.csrf, "revision": summary.revision, "confirm": "1"}
    assert (await client.request("POST", f"{path}/merge", data={**form, "confirm": "0"})).status == 400
    await app.db.upsert_profile(replace(first, user_id=51, birth_day=17))
    assert (await client.request("POST", f"{path}/merge", data=form)).status == 409
    assert await app.db.get_shared_profile(50) is None

    form["revision"] = (await app.db.preview_profile_merge()).revision
    applied = await client.request("POST", f"{path}/merge", data=form)
    assert applied.headers["Location"].endswith("created=2")
    assert (await app.db.get_shared_profile(50)).birth_day == 15
    assert (await app.db.get_shared_profile(51)).birth_day == 17
    assert (await app.db.get_shared_profile(53)).name == "Already saved"
    assert await app.db.get_shared_profile(52) is None
    assert await app.db.get_shared_profile(54) is None
    assert len(await app.db.profiles_to_migrate(50)) == 2
    assert (await client.request("POST", f"{path}/merge", data=form)).status == 409

    detail = await client.request("GET", f"{path}/detail", params={"user": "52"})
    assert "04/15" in detail.text and "04/16" in detail.text
    revision = profile_source_revision(await app.db.profiles_to_migrate(52))
    choice = {"csrf": session.csrf, "revision": revision, "confirm": "1", "user": "52", "source": "2"}
    assert (await client.request("POST", f"{path}/create", data=choice)).status == 303
    assert (await app.db.get_shared_profile(52)).birth_day == 16
    assert (await app.db.get_profile(1, 52)).birth_day == 15
    assert (await client.request("POST", f"{path}/create", data={**choice, "source": "1"})).status == 409
