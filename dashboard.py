"""Discord ログインと記念日通知設定のダッシュボード。"""
from __future__ import annotations

import base64
import hashlib
import logging
import os
import secrets
import sqlite3
import tempfile
from asyncio import Lock, TimeoutError, to_thread
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from html import escape
from pathlib import Path
from time import monotonic, time
from urllib.parse import urlencode, urlsplit

import aiosqlite
import discord
from aiohttp import BodyPartReader, ClientError, ClientSession, ClientTimeout, web
from discord.ext import commands

from cogs.anniversary_cog import AnniversaryCog, JST
from db.database import Database, UserProfile, can_create_from_profile, profile_source_revision
from db.restore import MAX_UPLOAD_BYTES, RestoreStore
from utils.validators import normalize_twitter, parse_md_optional, parse_ymd_optional


DISCORD_API = "https://discord.com/api/v10"
LOGIN_COOKIE = "anniversary_login"
SESSION_COOKIE = "anniversary_session"
SESSION_SECONDS = 8 * 60 * 60
LOGIN_SECONDS = 10 * 60
CSS_PATH = Path(__file__).with_name("dashboard.css")
log = logging.getLogger(__name__)
PROFILE_PAGE_SIZE = 25
NOTIFICATION_STATUS_LABELS = {
    "sending": "処理中・結果未確定", "sent": "送信済み",
    "failed": "送信失敗", "unknown": "送信結果未確定",
}
NOTIFICATION_RETRY_LABELS = {
    "sent": "再送しました。",
    "failed": "再送に失敗しました。最新の記録を確認してください。",
    "unknown": "再送結果を確認できませんでした。Discord の通知チャンネルを確認してください。",
    "unavailable": "この記録は再送できません。最新の記録を確認してください。",
    "no_channel": "通知チャンネルを設定してから再送してください。",
    "not_eligible": "現在のプロフィール・在籍条件では、この通知の対象外です。",
}
NOTIFICATION_REASON_LABELS = {
    "channel_unavailable": "チャンネルを取得できません",
    "recipient_unavailable": "対象者の在籍を確認できません",
    "Forbidden": "Bot の権限が不足しています",
    "NotFound": "チャンネルが見つかりません",
}


@dataclass(frozen=True)
class Settings:
    client_id: str
    client_secret: str
    base_url: str
    host: str
    port: int
    operator_ids: frozenset[int] = frozenset()

    @classmethod
    def from_env(cls) -> Settings | None:
        base_url = os.getenv("WEB_BASE_URL", "").rstrip("/")
        if not base_url:
            return None
        url = urlsplit(base_url)
        if (
            not url.hostname or url.username is not None or url.path or url.query or url.fragment
            or (url.scheme != "https" and not (
                url.scheme == "http" and url.hostname in {"localhost", "127.0.0.1", "::1"}
            ))
        ):
            raise ValueError("WEB_BASE_URL には HTTPS のオリジンを設定してください。")
        client_id = os.getenv("WEB_CLIENT_ID", "")
        client_secret = os.getenv("WEB_CLIENT_SECRET", "")
        if not client_id or not client_secret:
            raise ValueError("WEB_CLIENT_ID と WEB_CLIENT_SECRET を設定してください。")
        return cls(
            client_id, client_secret, base_url,
            os.getenv("WEB_BIND_HOST", "127.0.0.1"), int(os.getenv("WEB_PORT", "8080")),
            frozenset(int(value.strip()) for value in os.getenv("WEB_OPERATOR_IDS", "").split(",")
                      if value.strip()),
        )

    @property
    def callback(self) -> str:
        return f"{self.base_url}/oauth/callback"


@dataclass(frozen=True)
class Session:
    user_id: int
    display_name: str
    guild_ids: frozenset[int]
    csrf: str


class Dashboard:
    def __init__(self, bot: commands.Bot, db: Database, settings: Settings, http: ClientSession):
        self.bot = bot
        self.db = db
        self.settings = settings
        self.http = http
        self.restore = RestoreStore(db.path)
        self.restore_lock = Lock()
        self.login_attempts: dict[str, tuple[float, str]] = {}
        self.sessions: dict[str, tuple[float, Session]] = {}

    def app(self) -> web.Application:
        app = web.Application(middlewares=[response_headers], client_max_size=16 * 1024)
        app.add_routes([
            web.get("/", self.index),
            web.get("/dashboard.css", self.styles),
            web.get("/login", self.login, allow_head=False),
            web.get("/oauth/callback", self.callback),
            web.post("/logout", self.logout),
            web.post("/profiles", self.save_profiles),
            web.get("/channels", self.channels),
            web.post("/channels", self.save_channel),
            web.get("/notifications", self.notification_history),
            web.get("/notifications/today", self.notifications_today),
            web.post("/notifications/retry", self.retry_notification),
            web.get("/migration", self.migration),
            web.post("/migration/offer", self.offer_transfer),
            web.post("/migration/preview", self.preview_transfer),
            web.post("/migration/accept", self.accept_transfer),
            web.post("/migration/backup", self.backup),
            web.post("/migration/restore", self.queue_restore),
            web.post("/migration/restore/cancel", self.cancel_restore),
            web.post("/migration/restore/previous", self.download_previous),
            web.get("/migration/profiles", self.operator_profiles),
            web.get("/migration/profiles/detail", self.operator_profile_detail),
            web.post("/migration/profiles/merge", self.operator_profile_merge),
            web.post("/migration/profiles/create", self.operator_profile_create),
        ])
        return app

    def set_cookie(self, response: web.StreamResponse, name: str, value: str, age: int) -> None:
        response.set_cookie(
            name, value, max_age=age, httponly=True, samesite="Lax",
            secure=self.settings.base_url.startswith("https://"),
        )

    async def styles(self, _request: web.Request) -> web.Response:
        return web.Response(text=CSS_PATH.read_text(encoding="utf-8"), content_type="text/css")

    async def login(self, request: web.Request) -> web.StreamResponse:
        self.login_attempts.pop(request.cookies.get(LOGIN_COOKIE, ""), None)
        state = secrets.token_urlsafe(32)
        verifier = secrets.token_urlsafe(48)
        digest = hashlib.sha256(verifier.encode("ascii")).digest()
        challenge = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
        remember(self.login_attempts, state, verifier, LOGIN_SECONDS)
        query = urlencode({
            "client_id": self.settings.client_id,
            "response_type": "code",
            "redirect_uri": self.settings.callback,
            "scope": "identify guilds",
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        })
        response = web.HTTPSeeOther(f"https://discord.com/oauth2/authorize?{query}")
        self.set_cookie(response, LOGIN_COOKIE, state, LOGIN_SECONDS)
        return response

    async def callback(self, request: web.Request) -> web.StreamResponse:
        state = request.query.get("state", "")
        if not state or state != request.cookies.get(LOGIN_COOKIE):
            raise web.HTTPBadRequest(text="ログインを最初からやり直してください。")
        attempt = self.login_attempts.pop(state, None)
        if not attempt or attempt[0] <= monotonic():
            raise web.HTTPBadRequest(text="ログインの有効期限が切れました。")
        response = web.HTTPSeeOther("/")
        response.del_cookie(LOGIN_COOKIE)
        if "error" in request.query:
            return response
        if request.query.get("iss", "https://discord.com") != "https://discord.com":
            raise web.HTTPBadRequest(text="Discord のログイン応答を確認できませんでした。")
        code = request.query.get("code")
        if not code:
            raise web.HTTPBadRequest(text="Discord の認証コードを取得できませんでした。")
        try:
            async with self.http.post(f"{DISCORD_API}/oauth2/token", data={
                "client_id": self.settings.client_id,
                "client_secret": self.settings.client_secret,
                "grant_type": "authorization_code",
                "redirect_uri": self.settings.callback,
                "code": code,
                "code_verifier": attempt[1],
            }, allow_redirects=False) as token_response:
                token_response.raise_for_status()
                token = (await token_response.json())["access_token"]
            user = await self.discord_get("/users/@me", token)
            guilds = await self.discord_get("/users/@me/guilds", token)
            session = Session(
                int(user["id"]), user.get("global_name") or user["username"],
                frozenset(int(guild["id"]) for guild in guilds), secrets.token_urlsafe(32),
            )
        except (ClientError, TimeoutError, ValueError, KeyError, TypeError):
            raise web.HTTPBadGateway(text="Discord に接続できませんでした。ログインをやり直してください。")
        self.sessions.pop(request.cookies.get(SESSION_COOKIE, ""), None)
        session_id = secrets.token_urlsafe(32)
        remember(self.sessions, session_id, session, SESSION_SECONDS)
        self.set_cookie(response, SESSION_COOKIE, session_id, SESSION_SECONDS)
        return response

    async def discord_get(self, path: str, token: str):
        async with self.http.get(
            f"{DISCORD_API}{path}", headers={"Authorization": f"Bearer {token}"}, allow_redirects=False,
        ) as response:
            response.raise_for_status()
            return await response.json()

    def session(self, request: web.Request) -> Session | None:
        key = request.cookies.get(SESSION_COOKIE, "")
        entry = self.sessions.get(key)
        if entry and entry[0] > monotonic():
            return entry[1]
        self.sessions.pop(key, None)
        return None

    async def authorized_form(self, request: web.Request):
        session = self.session(request)
        if session is None:
            raise web.HTTPSeeOther("/")
        form = await request.post()
        csrf = form.get("csrf")
        if not isinstance(csrf, str) or not secrets.compare_digest(csrf.encode(), session.csrf.encode()):
            raise web.HTTPForbidden(text="ページを開き直してから操作してください。")
        return session, form

    async def logout(self, request: web.Request) -> web.StreamResponse:
        await self.authorized_form(request)
        self.sessions.pop(request.cookies.get(SESSION_COOKIE, ""), None)
        response = web.HTTPSeeOther("/")
        response.del_cookie(SESSION_COOKIE)
        return response

    def guild(self, session: Session, guild_id: int) -> discord.Guild:
        if not self.bot.is_ready():
            raise web.HTTPServiceUnavailable(text="Bot が Discord に接続するまでお待ちください。")
        guild = self.bot.get_guild(guild_id) if guild_id in session.guild_ids else None
        if guild is None or guild.unavailable:
            raise web.HTTPForbidden(text="このサーバーは現在利用できません。")
        return guild

    async def member(self, guild: discord.Guild, session: Session) -> discord.Member:
        try:
            return await guild.fetch_member(session.user_id)
        except (discord.NotFound, discord.Forbidden):
            raise web.HTTPForbidden(text="サーバーの在籍を確認できませんでした。")
        except discord.HTTPException:
            raise web.HTTPBadGateway(text="Discord で在籍情報を確認できませんでした。")

    async def index(self, request: web.Request) -> web.Response:
        session = self.session(request)
        if session is None:
            return page("""
                <section class="card sign-in">
                  <h1>記念日通知</h1>
                  <p>誕生日や活動記念日を一度登録すると、参加中の Discord サーバーでお祝いを受け取れます。</p>
                  <form action="/login" method="get"><button>Discord でログイン</button></form>
                </section>
            """)
        shared = await self.db.get_shared_profile(session.user_id)
        profile = shared
        candidates = await self.db.profiles_to_migrate(session.user_id) if shared is None else []
        draft = request.query.get("import")
        if draft is not None and shared is None:
            source = 0 if draft == "0" else snowflake(draft)
            profile = next((candidate for candidate in candidates if candidate.guild_id == source), None)
            if profile is None:
                raise web.HTTPNotFound(text="移行できるプロフィールが見つかりません。")
        rows = []
        settings = []
        operator = session.user_id in self.settings.operator_ids
        channels = {guild_id for guild_id, *_ in await self.db.all_channels()}
        guilds = sorted(self.bot.guilds, key=lambda item: item.name.casefold()) if self.bot.is_ready() else []
        for guild in guilds:
            if guild.unavailable:
                continue
            member = guild.get_member(session.user_id)
            if member is None:
                continue
            name = escape(guild.name)
            if guild.id in session.guild_ids and member.guild_permissions.manage_guild:
                notifications = "" if operator else (
                    f'<a href="/notifications?guild={guild.id}">通知履歴・今日の対象者</a>'
                )
                settings.append(f'''
                    <li><a href="/channels?guild={guild.id}">{name}</a>
                        {notifications}</li>
                ''')
            status = "通知先未設定"
            if guild.id in channels:
                status = "通知対象" if shared else "保存後に通知対象"
            rows.append(f'<li><span>{name}</span><small>{status}</small></li>')
        notice = '<p class="notice" role="status">設定を保存しました。</p>' if "saved" in request.query else ""
        options = "".join(rows) or "<li>Bot と共通のサーバーが見つかりません。</li>"
        fields = profile_fields(profile, session.display_name)
        migration = profile_migration(candidates, self.bot)
        creating = "1" if shared is None else "0"
        server_settings = (
            '<section class="card"><h2>通知チャンネル</h2><ul class="servers">'
            + "".join(settings) + "</ul></section>" if settings else ""
        )
        operator_notifications = ""
        if operator:
            server_links = "".join(
                f'<li><a href="/notifications?guild={guild.id}">{escape(guild.name)}</a><small>{guild.id}</small></li>'
                for guild in guilds
            ) or "<li>Bot の参加サーバーを取得できません。</li>"
            operator_notifications = f'''
                <section id="all-notifications" class="card migration-sources">
                  <h2>全サーバーの通知履歴・今日の対象者</h2>
                  <ul class="servers">{server_links}</ul>
                </section>
            '''
        return page(f'''
            <div class="intro"><h1>記念日通知</h1>
              <p>プロフィールを一度保存すると、本人と Bot が所属し、通知先を設定したサーバーで JST 00:00 のお祝いに使われます。</p>
            </div>
            {notice}
            {migration}
            <form action="/profiles" method="post" id="profile" class="profile-grid">
              <input type="hidden" name="csrf" value="{session.csrf}">
              <input type="hidden" name="create" value="{creating}">
              <section class="card"><h2>プロフィール</h2>{fields}
                <button>共通プロフィールを保存</button>
              </section>
              <section class="card"><h2>通知するサーバー</h2><ul class="servers">{options}</ul>
              </section>
            </form>
            {server_settings}
            {operator_notifications}
            <p><a href="/migration">移行</a></p>
        ''', session)

    async def save_profiles(self, request: web.Request) -> web.StreamResponse:
        session, form = await self.authorized_form(request)
        name = form_text(form, "name").strip()
        if not 1 <= len(name) <= 64:
            raise web.HTTPBadRequest(text="表示名は1〜64文字で入力してください。")
        try:
            twitter = normalize_twitter(form_text(form, "twitter"))
            birth_month, birth_day = parse_md_optional(form_text(form, "birthday"))
            start_year, start_month, start_day = parse_ymd_optional(form_text(form, "start"))
        except ValueError as error:
            raise web.HTTPBadRequest(text=str(error))
        saved = await self.db.save_shared_profile(
            UserProfile(
                0, session.user_id, name, twitter, birth_month, birth_day,
                start_year, start_month, start_day, require_membership=True,
            ),
            create_only=form.get("create") == "1",
        )
        if not saved:
            raise web.HTTPConflict(text="共通プロフィールは保存済みです。トップから内容を確認してください。")
        return web.HTTPSeeOther("/?saved=1")

    async def managed_guild(self, session: Session, guild_id: int) -> tuple[discord.Guild, discord.Member]:
        guild = self.guild(session, guild_id)
        member = await self.member(guild, session)
        if not member.guild_permissions.manage_guild:
            raise web.HTTPForbidden(text="この操作にはサーバー管理権限が必要です。")
        return guild, member

    async def channels(self, request: web.Request) -> web.Response:
        session = self.session(request)
        if session is None:
            raise web.HTTPSeeOther("/")
        guild, member = await self.managed_guild(session, snowflake(request.query.get("guild")))
        current = await self.db.get_channel(guild.id)
        options = []
        for channel in guild.text_channels:
            if channel.permissions_for(member).view_channel and can_post(channel, guild.me):
                selected = " selected" if channel.id == current else ""
                options.append(f'<option value="{channel.id}"{selected}>#{escape(channel.name)}</option>')
        if not options:
            return page(
                '<section class="card"><h1>通知チャンネル</h1><p>Bot が送信できるチャンネルがありません。</p></section>',
                session,
            )
        return page(f'''
            <section class="card narrow"><h1>通知チャンネル</h1><p>{escape(guild.name)}</p>
              <form action="/channels" method="post">
                <input type="hidden" name="csrf" value="{session.csrf}">
                <input type="hidden" name="guild" value="{guild.id}">
                <label>投稿先<select name="channel" required>
                  <option value="">チャンネルを選択</option>{"".join(options)}
                </select></label>
                <button>通知先を保存</button>
              </form>
            </section>
        ''', session)

    async def save_channel(self, request: web.Request) -> web.StreamResponse:
        session, form = await self.authorized_form(request)
        guild, member = await self.managed_guild(session, snowflake(form.get("guild")))
        channel = guild.get_channel(snowflake(form.get("channel")))
        if (
            not isinstance(channel, discord.TextChannel)
            or not channel.permissions_for(member).view_channel
            or not can_post(channel, guild.me)
        ):
            raise web.HTTPBadRequest(text="Bot が投稿できるチャンネルを選んでください。")
        await self.db.set_channel(guild.id, channel.id)
        return web.HTTPSeeOther("/?saved=1")

    def notification_cog(self) -> AnniversaryCog:
        cog = self.bot.get_cog("AnniversaryCog")
        if cog is None:
            raise web.HTTPServiceUnavailable(text="通知機能の準備ができていません。")
        return cog

    async def notification_guild(
        self, session: Session, guild_id: int, *, history_only: bool = False,
    ) -> discord.Guild:
        if session.user_id not in self.settings.operator_ids:
            guild, _ = await self.managed_guild(session, guild_id)
            return guild
        if not self.bot.is_ready():
            raise web.HTTPServiceUnavailable(text="Bot が Discord に接続するまでお待ちください。")
        guild = self.bot.get_guild(guild_id)
        if guild is None:
            raise web.HTTPForbidden(text="Bot が参加していないサーバーです。")
        if guild.unavailable and not history_only:
            raise web.HTTPServiceUnavailable(text="Discord のサーバー情報を取得できません。しばらくしてからお試しください。")
        return guild

    async def notification_history(self, request: web.Request) -> web.Response:
        session = self.session(request)
        if session is None:
            raise web.HTTPSeeOther("/")
        guild = await self.notification_guild(session, snowflake(request.query.get("guild")), history_only=True)
        before = snowflake(request.query["before"]) if "before" in request.query else None
        history = await self.db.list_notification_attempts(guild.id, before=before, limit=31)
        rows = []
        for entry, retryable in history[:30]:
            retry = ""
            if retryable:
                retry = f'''
                    <form action="/notifications/retry" method="post">{csrf_field(session)}
                      <input type="hidden" name="guild" value="{guild.id}">
                      <input type="hidden" name="attempt" value="{entry.id}">
                      <button aria-label="送信記録 {entry.id} を再送">再送</button>
                    </form>
                '''
            if entry.message_id:
                retry = f'<a href="https://discord.com/channels/{guild.id}/{entry.channel_id}/{entry.message_id}">投稿を開く</a>'
            kind = "誕生日" if entry.kind == "birthday" else "活動記念日"
            status = NOTIFICATION_STATUS_LABELS[entry.status]
            reason = NOTIFICATION_REASON_LABELS.get(entry.reason, entry.reason)
            actor = str(entry.actor_id) if entry.actor_id else "Bot"
            timestamp = datetime.fromisoformat(entry.finished_at or entry.started_at)
            local_time = timestamp.replace(tzinfo=timezone.utc).astimezone(JST).strftime("%Y-%m-%d %H:%M:%S")
            rows.append(f'''
                <tr><td>{escape(entry.target_date)}</td><td>{entry.user_id} · {kind}</td>
                    <td>{status}{f" · {escape(reason)}" if reason else ""}</td>
                    <td>{local_time}</td>
                    <td>{actor}</td><td>{entry.channel_id}</td><td>{retry}</td></tr>
            ''')
        if not rows:
            rows.append('<tr><td colspan="7">送信記録がありません。</td></tr>')
        next_link = ""
        if len(history) > 30:
            next_link = f'<a href="/notifications?guild={guild.id}&amp;before={history[29][0].id}">以前の記録</a>'
        result = NOTIFICATION_RETRY_LABELS.get(request.query.get("result", ""))
        notice = f'<p class="notice" role="status">{result}</p>' if result else ""
        return page(f'''
            <div class="intro"><a href="/">トップに戻る</a><h1>通知履歴</h1><p>{escape(guild.name)}</p></div>
            {notice}
            <section class="card">
              <form method="get" action="/notifications/today">
                <input type="hidden" name="guild" value="{guild.id}">
                <button>今日の誕生日・活動記念日を表示</button>
              </form>
              <div class="table-scroll"><table>
                <thead><tr><th scope="col">通知日（日本時間）</th><th scope="col">対象ユーザーと種別</th>
                  <th scope="col">結果</th><th scope="col">記録時刻（日本時間）</th><th scope="col">操作した人</th>
                  <th scope="col">チャンネル ID</th><th scope="col">操作</th></tr></thead>
                <tbody>{"".join(rows)}</tbody>
              </table></div>
              <nav class="profile-pages" aria-label="送信履歴のページ">
                <a href="/notifications?guild={guild.id}">最新の記録</a>{next_link}
              </nav>
            </section>
        ''', session)

    async def notifications_today(self, request: web.Request) -> web.Response:
        session = self.session(request)
        if session is None:
            raise web.HTTPSeeOther("/")
        guild = await self.notification_guild(session, snowflake(request.query.get("guild")))
        today = datetime.now(JST).date()
        birthdays, anniversaries = await self.notification_cog().targets_for_date(guild.id, today)
        listing = []
        for label, profiles in (("誕生日", birthdays), ("活動記念日", anniversaries)):
            names = "".join(f"<li>{escape(profile.name)} <small>{profile.user_id}</small></li>" for profile in profiles)
            body = f'<ul class="servers">{names}</ul>' if names else "<p>対象者はいません。</p>"
            listing.append(f'<section class="card"><h2>{label} · {len(profiles)} 名</h2>{body}</section>')
        configured = await self.db.get_channel(guild.id)
        note = "" if configured else "<p>このサーバーの通知チャンネルは未設定です。</p>"
        return page(f'''
            <div class="intro"><a href="/notifications?guild={guild.id}">通知履歴に戻る</a>
              <h1>今日の誕生日・活動記念日</h1><p>{today.isoformat()}（日本時間）· {escape(guild.name)}</p>{note}
            </div>
            <div class="profile-grid">{"".join(listing)}</div>
        ''', session)

    async def retry_notification(self, request: web.Request) -> web.StreamResponse:
        session, form = await self.authorized_form(request)
        guild = await self.notification_guild(session, snowflake(form.get("guild")))
        attempt_id = snowflake(form.get("attempt"))
        result = await self.notification_cog().retry_notification(guild.id, attempt_id, session.user_id)
        return web.HTTPSeeOther(f"/notifications?guild={guild.id}&result={result}")

    async def owned_guild(self, session: Session, guild_id: int) -> discord.Guild:
        guild = self.guild(session, guild_id)
        await self.member(guild, session)
        if guild.owner_id != session.user_id:
            raise web.HTTPForbidden(text="この操作は対象サーバーのオーナーが実施してください。")
        return guild

    async def migration(self, request: web.Request) -> web.StreamResponse:
        session = self.session(request)
        if session is None:
            raise web.HTTPSeeOther("/")
        owned = [guild for guild in self.bot.guilds if
                 guild.id in session.guild_ids and not guild.unavailable and guild.owner_id == session.user_id]
        options = "".join(f'<option value="{guild.id}">{escape(guild.name)}</option>' for guild in owned)
        csrf = csrf_field(session)
        backup = ""
        if session.user_id in self.settings.operator_ids:
            if self.restore.pending.exists():
                restore = f'''
                    <p class="notice" role="status">復元を予約済みです。次回の Bot 起動時に反映されます。</p>
                    <form action="/migration/restore/cancel" method="post">{csrf}
                      <button>復元の予約を取り消す</button>
                    </form>
                '''
            else:
                restore = f'''
                    <form action="/migration/restore" method="post" enctype="multipart/form-data">
                      {csrf}
                      <label>SQLite バックアップ
                        <input type="file" name="backup" accept=".db,.sqlite,.sqlite3" required>
                      </label>
                      <p>最大64 MiB。次回起動時に全サーバーのデータを置き換え、現在の DB を退避します。</p>
                      <label class="choice"><input type="checkbox" name="confirm" value="1" required>
                        次回起動時にこのバックアップから復元する
                      </label>
                      <button>バックアップを検証して復元を予約</button>
                    </form>
                '''
            previous = f'''
                <form action="/migration/restore/previous" method="post">{csrf}
                  <button>前回の復元直前の DB を取得</button>
                </form>
            ''' if self.restore.previous.is_file() else ""
            backup = f'''
                <section class="card migration-sources"><h2>プロフィール管理</h2>
                  <p>保存済みの登録を照会し、初回の共通プロフィールを作成できます。</p>
                  <a href="/migration/profiles">プロフィール照会・名寄せ</a>
                </section>
                <section class="card migration-sources"><h2>通知管理</h2>
                  <a href="/#all-notifications">全サーバーの通知履歴・今日の対象者</a>
                </section>
                <section class="card"><h2>稼働ホストの移設</h2>
                  <p>全サーバーのデータを含む SQLite バックアップを取得します。</p>
                  <form action="/migration/backup" method="post">{csrf}
                    <button>DB バックアップを取得</button>
                  </form>
                </section>
                <section class="card migration-sources"><h2>DB を復元</h2>{restore}{previous}</section>
            '''
        transfer = f'''
            <section class="card"><h2>移行コードを発行</h2>
              <form action="/migration/offer" method="post">{csrf}
                <label>移行元<select name="source" required>{options}</select></label>
                <label>移行先の Discord サーバー ID<input name="target" inputmode="numeric" required></label>
                <button>発行する</button>
              </form>
            </section>
            <section class="card"><h2>移行を受け入れる</h2>
              <form action="/migration/preview" method="post">{csrf}
                <label>移行先<select name="target" required>{options}</select></label>
                <label>移行コード<input name="token" autocomplete="off" maxlength="80" required></label>
                <button>内容を確認</button>
              </form>
            </section>
        ''' if options else "<p>サーバー間の設定移行は各サーバーのオーナーが操作します。</p>"
        return page(f'''
            <h1>移行</h1>
            <p>サーバー間ではアバター取得元と旧プロフィールの不在通知設定を移行できます。</p>
            <div class="profile-grid">{transfer}</div>{backup}
        ''', session)

    async def offer_transfer(self, request: web.Request) -> web.Response:
        session, form = await self.authorized_form(request)
        source = await self.owned_guild(session, snowflake(form.get("source")))
        target_id = snowflake(form.get("target"))
        target = self.bot.get_guild(target_id)
        if target_id == source.id or target is None or target.unavailable:
            raise web.HTTPBadRequest(text="Bot が参加している別のサーバー ID を指定してください。")
        token = secrets.token_urlsafe(32)
        now = int(time())
        created = await self.db.offer_settings_transfer(
            token_digest(token), source.id, target_id, now + 1800, now,
        )
        if not created:
            raise web.HTTPBadRequest(text="移行元の通知チャンネルを設定してください。")
        return page(f'''
            <section class="card narrow"><h1>移行コード</h1>
              <p>このコードは30分間有効です。移行先のオーナーに渡してください。</p>
              <p><code>{escape(token)}</code></p><a href="/migration">移行に戻る</a>
            </section>
        ''', session)

    async def preview_transfer(self, request: web.Request) -> web.Response:
        session, form = await self.authorized_form(request)
        target = await self.owned_guild(session, snowflake(form.get("target")))
        token = form_text(form, "token").strip()
        settings = await self.db.preview_settings_transfer(token_digest(token), target.id, int(time()))
        if settings is None:
            raise web.HTTPBadRequest(text="移行コードが無効か、有効期限が切れています。")
        if await self.db.get_channel(target.id) is None:
            raise web.HTTPBadRequest(text="先に移行先の通知チャンネルを設定してください。")
        source_id, notify_absent, avatar_source = settings
        absent = "有効" if notify_absent else "無効"
        return page(f'''
            <section class="card narrow"><h1>移行内容を確認</h1>
              <p>移行元のサーバー ID {source_id} から {escape(target.name)} に反映します。</p>
              <ul><li>旧プロフィールの不在通知 {absent}</li>
                  <li>アバター取得元 {escape(avatar_source)}</li></ul>
              <p>移行先の通知チャンネルとロール設定を使用します。</p>
              <form action="/migration/accept" method="post">{csrf_field(session)}
                <input type="hidden" name="target" value="{target.id}">
                <input type="hidden" name="token" value="{escape(token)}">
                <button>設定を反映する</button>
              </form>
            </section>
        ''', session)

    async def accept_transfer(self, request: web.Request) -> web.StreamResponse:
        session, form = await self.authorized_form(request)
        target = await self.owned_guild(session, snowflake(form.get("target")))
        token = form_text(form, "token").strip()
        applied = await self.db.accept_settings_transfer(token_digest(token), target.id, int(time()))
        if not applied:
            raise web.HTTPConflict(text="設定を移行できませんでした。コードと通知チャンネルを確認してください。")
        return web.HTTPSeeOther("/?saved=1")

    async def backup(self, request: web.Request) -> web.Response:
        session, _ = await self.authorized_form(request)
        if session.user_id not in self.settings.operator_ids:
            raise web.HTTPForbidden(text="DB バックアップの権限がありません。")
        with tempfile.TemporaryDirectory(prefix="anniversary-backup-") as directory:
            snapshot = Path(directory) / "anniversary-backup.db"
            async with aiosqlite.connect(self.db.path) as source, aiosqlite.connect(snapshot) as destination:
                await source.backup(destination)
            data = await to_thread(snapshot.read_bytes)
        return web.Response(
            body=data, content_type="application/vnd.sqlite3",
            headers={"Content-Disposition": 'attachment; filename="anniversary-backup.db"'},
        )

    async def queue_restore(self, request: web.Request) -> web.StreamResponse:
        session = self.session(request)
        if session is None or session.user_id not in self.settings.operator_ids:
            raise web.HTTPForbidden(text="DB 復元の権限がありません。")
        content_length = request.content_length
        if content_length is not None and content_length > MAX_UPLOAD_BYTES + 65536:
            raise restore_too_large(content_length)
        try:
            parts = await request.multipart()
            csrf = await parts.next()
            if not isinstance(csrf, BodyPartReader) or csrf.name != "csrf":
                raise web.HTTPForbidden(text="ページを開き直してから操作してください。")
            value = await csrf.read_chunk()
            if not csrf.at_eof() or not secrets.compare_digest(value, session.csrf.encode()):
                raise web.HTTPForbidden(text="ページを開き直してから操作してください。")
            upload = await parts.next()
            if not isinstance(upload, BodyPartReader) or upload.name != "backup" or not upload.filename:
                raise web.HTTPBadRequest(text="SQLite バックアップを選択してください。")
            with tempfile.TemporaryDirectory(prefix="anniversary-upload-") as directory:
                path = Path(directory) / "upload.db"
                size = 0
                with path.open("wb") as output:
                    while chunk := await upload.read_chunk(256 * 1024):
                        size += len(chunk)
                        if size > MAX_UPLOAD_BYTES:
                            raise restore_too_large(size)
                        output.write(chunk)
                confirmation = await parts.next()
                if (
                    not isinstance(confirmation, BodyPartReader) or confirmation.name != "confirm"
                    or await confirmation.read_chunk() != b"1" or not confirmation.at_eof()
                ):
                    raise web.HTTPBadRequest(text="復元の確認欄にチェックしてください。")
                async with self.restore_lock:
                    await to_thread(self.restore.queue, path)
        except FileExistsError:
            raise web.HTTPConflict(text="復元は予約済みです。先に予約を取り消してください。")
        except (sqlite3.Error, ValueError, AssertionError):
            raise web.HTTPBadRequest(text="AnniversaryBot の有効な SQLite バックアップを指定してください。")
        return web.HTTPSeeOther("/migration")

    async def cancel_restore(self, request: web.Request) -> web.StreamResponse:
        await self.restore_operator_form(request)
        async with self.restore_lock:
            await to_thread(self.restore.cancel)
        return web.HTTPSeeOther("/migration")

    async def download_previous(self, request: web.Request) -> web.StreamResponse:
        await self.restore_operator_form(request)
        if not self.restore.previous.is_file():
            raise web.HTTPNotFound(text="復元前の DB がありません。")
        return web.FileResponse(
            self.restore.previous,
            headers={"Content-Disposition": 'attachment; filename="anniversary-before-restore.db"',
                     "Content-Type": "application/vnd.sqlite3"},
        )

    async def restore_operator_form(self, request: web.Request) -> None:
        session, _ = await self.authorized_form(request)
        if session.user_id not in self.settings.operator_ids:
            raise web.HTTPForbidden(text="DB 復元の権限がありません。")

    def profile_operator(self, session: Session | None) -> Session:
        if session is None:
            raise web.HTTPSeeOther("/")
        if session.user_id not in self.settings.operator_ids:
            raise web.HTTPForbidden(text="プロフィール管理の権限がありません。")
        return session

    async def operator_profiles(self, request: web.Request) -> web.Response:
        session = self.profile_operator(self.session(request))
        query = request.query.get("q", "").strip()
        if len(query) > 80:
            raise web.HTTPBadRequest(text="検索条件は80文字以内にしてください。")
        pending = request.query.get("pending") == "1"
        after = snowflake(request.query["after"]) if "after" in request.query else 0
        accounts = await self.db.list_profile_accounts(
            query, after, PROFILE_PAGE_SIZE + 1, pending_only=pending,
        )
        summary = await self.db.preview_profile_merge()
        rows = []
        for user_id, name, shared, count in accounts[:PROFILE_PAGE_SIZE]:
            status = "作成済み" if shared else "未作成"
            if user_id in summary.conflicts:
                status = "内容の相違"
            elif user_id in summary.invalid:
                status = "入力値の要確認"
            rows.append(f"""
              <tr><td><a href="/migration/profiles/detail?user={user_id}">{user_id}</a></td>
                <td>{escape(str(name or "—"))}</td><td>{status}</td><td>{count}</td></tr>
            """)
        results = "".join(rows) or '<tr><td colspan="4">該当するプロフィールがありません。</td></tr>'
        filters = {"q": query, "pending": int(pending)}
        links = []
        if after:
            links.append(f'<a href="/migration/profiles?{escape(urlencode(filters))}">先頭へ</a>')
        if len(accounts) > PROFILE_PAGE_SIZE:
            next_query = urlencode({**filters, "after": accounts[PROFILE_PAGE_SIZE - 1][0]})
            links.append(f'<a href="/migration/profiles?{escape(next_query)}">次へ</a>')
        checked = " checked" if pending else ""
        notice = ""
        count_text = request.query.get("created", "")
        if count_text.isascii() and count_text.isdecimal() and len(count_text) <= 12:
            notice = f'<p class="notice" role="status">共通プロフィールを {int(count_text)} 件作成しました。</p>'
        button_state = "" if summary.ready else " disabled"
        return page(f'''
            <div class="intro"><a href="/migration">移行に戻る</a><h1>プロフィール照会・名寄せ</h1></div>
            {notice}
            <section class="card migration-sources"><h2>保存済みプロフィール</h2>
              <form action="/migration/profiles" method="get" class="profile-search">
                <label>Discord ユーザー ID、表示名、X ID
                  <input name="q" value="{escape(query)}" maxlength="80">
                </label>
                <label class="choice"><input type="checkbox" name="pending" value="1"{checked}>
                  共通プロフィール未作成のみ
                </label>
                <button>検索</button>
              </form>
              <div class="table-scroll"><table>
                <thead><tr><th scope="col">Discord ユーザー ID</th><th scope="col">表示名</th>
                  <th scope="col">共通プロフィール</th><th scope="col">元の登録件数</th></tr></thead>
                <tbody>{results}</tbody>
              </table></div>
              <nav class="profile-pages" aria-label="プロフィールのページ">{" ".join(links)}</nav>
            </section>
            <section class="card"><h2>共通プロフィールを初回作成</h2>
              <p>検索条件にかかわらず全登録を確認し、Discord ユーザー ID が同じ登録を比較します。</p>
              <p>作成対象 {summary.ready} 件 ／ 内容の相違 {len(summary.conflicts)} 件 ／ 入力値の要確認 {len(summary.invalid)} 件</p>
              <p>内容が異なる場合は、ユーザー ID を開いて採用する登録を確認してください。</p>
              <form action="/migration/profiles/merge" method="post">
                {csrf_field(session)}
                <input type="hidden" name="revision" value="{summary.revision}">
                {profile_publish_confirmation()}
                <button{button_state}>対象の {summary.ready} 件を一括作成</button>
              </form>
            </section>
        ''', session)

    async def operator_profile_detail(self, request: web.Request) -> web.Response:
        session = self.profile_operator(self.session(request))
        user_id = snowflake(request.query.get("user"))
        shared = await self.db.get_shared_profile(user_id)
        sources = await self.db.profiles_to_migrate(user_id)
        if shared is None and not sources:
            raise web.HTTPNotFound(text="プロフィールが見つかりません。")
        can_choose = shared is None and any(can_create_from_profile(source) for source in sources)
        rows = []
        if shared:
            rows.append(profile_detail_row(shared, "共通プロフィール", ""))
        for source in sources:
            guild = self.bot.get_guild(source.guild_id) if source.guild_id else None
            origin = f"サーバー {source.guild_id}" if source.guild_id else "サーバー ID のない旧登録"
            if guild:
                origin = f"{guild.name}（{origin}）"
            choice = ""
            if can_choose and can_create_from_profile(source):
                choice = f'''
                    <label class="choice"><input type="radio" name="source" value="{source.guild_id}" required>
                      この登録を使う</label>
                '''
            elif shared is None:
                choice = "入力値の要確認"
            rows.append(profile_detail_row(source, origin, choice))
        table = f'''
            <div class="table-scroll"><table>
              <thead><tr><th scope="col">保存先</th><th scope="col">表示名</th>
                <th scope="col">誕生日</th><th scope="col">活動開始日</th>
                <th scope="col">X ID</th><th scope="col">採用する登録</th></tr></thead>
              <tbody>{"".join(rows)}</tbody>
            </table></div>
        '''
        if can_choose:
            table = f'''
                <form method="post" action="/migration/profiles/create">
                  {csrf_field(session)}
                  <input type="hidden" name="user" value="{user_id}">
                  <input type="hidden" name="revision" value="{profile_source_revision(sources)}">
                  {table}{profile_publish_confirmation()}
                  <button>選んだ内容で共通プロフィールを作成</button>
                </form>
            '''
        elif shared:
            table += "<p>共通プロフィールは作成済みです。登録した本人が Web GUI で編集できます。</p>"
        return page(f'''
            <div class="intro"><a href="/migration/profiles">プロフィール一覧に戻る</a></div>
            <section class="card"><h1>プロフィールの詳細</h1>
              <p>Discord ユーザー ID {user_id}</p>{table}
            </section>
        ''', session)

    async def operator_profile_merge(self, request: web.Request) -> web.StreamResponse:
        session, form = await self.authorized_form(request)
        self.profile_operator(session)
        revision = confirmed_profile_revision(form)
        created = await self.db.apply_profile_merge(revision)
        if created is None:
            raise web.HTTPConflict(text="登録内容が変更されました。一覧からもう一度確認してください。")
        log.info("Profile merge applied operator=%s created=%s", session.user_id, created)
        return web.HTTPSeeOther(f"/migration/profiles?created={created}")

    async def operator_profile_create(self, request: web.Request) -> web.StreamResponse:
        session, form = await self.authorized_form(request)
        self.profile_operator(session)
        revision = confirmed_profile_revision(form)
        user_id = snowflake(form.get("user"))
        source = form.get("source")
        guild_id = 0 if source == "0" else snowflake(source)
        if not await self.db.apply_profile_source(user_id, guild_id, revision):
            raise web.HTTPConflict(text="共通プロフィールが作成済みか、参照元が変更されました。詳細を確認してください。")
        log.info("Profile created from source operator=%s user=%s guild=%s", session.user_id, user_id, guild_id)
        return web.HTTPSeeOther("/migration/profiles?created=1")


def confirmed_profile_revision(form) -> str:
    if form.get("confirm") != "1":
        raise web.HTTPBadRequest(text="通知への反映を確認してください。")
    revision = form_text(form, "revision")
    if len(revision) != 64 or any(character not in "0123456789abcdef" for character in revision):
        raise web.HTTPBadRequest(text="内容を開き直してから作成してください。")
    return revision


def profile_publish_confirmation() -> str:
    return """
      <label class="choice"><input type="checkbox" name="confirm" value="1" required>
        作成したプロフィールが、本人と Bot が所属する通知設定済みのサーバーで使われることを確認しました。
      </label>
    """


def profile_detail_row(profile: UserProfile, origin: str, choice: str) -> str:
    birthday = profile_date(profile.birth_month, profile.birth_day)
    anniversary = profile_date(profile.start_year, profile.start_month, profile.start_day)
    fields = (origin, profile.name, birthday, anniversary, profile.twitter_id)
    return "<tr>" + "".join(f"<td>{escape(str(value or '—'))}</td>" for value in fields) + f"<td>{choice}</td></tr>"


def profile_date(*parts: int | None) -> str:
    if all(part is None for part in parts):
        return "—"
    return "/".join(str(part).zfill(2) if part is not None else "?" for part in parts)


def restore_too_large(size: int) -> web.HTTPRequestEntityTooLarge:
    return web.HTTPRequestEntityTooLarge(
        max_size=MAX_UPLOAD_BYTES, actual_size=size, text="バックアップは64 MiB以内にしてください。",
    )


def token_digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def csrf_field(session: Session) -> str:
    return f'<input type="hidden" name="csrf" value="{session.csrf}">'


def can_post(channel: discord.TextChannel, member: discord.Member | None) -> bool:
    if member is None:
        return False
    permissions = channel.permissions_for(member)
    return permissions.view_channel and permissions.send_messages and permissions.embed_links


def remember(entries: dict, key: str, value, age: int) -> None:
    now = monotonic()
    while entries:
        oldest = next(iter(entries))
        if entries[oldest][0] > now:
            break
        del entries[oldest]
    if len(entries) >= 4096:
        del entries[next(iter(entries))]
    entries[key] = (now + age, value)


def snowflake(value) -> int:
    if isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) <= 19:
        identifier = int(value)
        if 0 < identifier <= 2**63 - 1:
            return identifier
    raise web.HTTPBadRequest(text="サーバーまたはチャンネルの指定が不正です。")


def form_text(form, name: str) -> str:
    value = form.get(name, "")
    if not isinstance(value, str):
        raise web.HTTPBadRequest(text="入力形式が不正です。")
    return value


def profile_fields(profile: UserProfile | None, display_name: str) -> str:
    name = escape(profile.name if profile else display_name)
    twitter = escape(profile.twitter_id or "") if profile else ""
    birthday = (
        f"{profile.birth_month:02d}/{profile.birth_day:02d}"
        if profile and profile.birth_month and profile.birth_day else ""
    )
    start = (
        f"{profile.start_year:04d}/{profile.start_month:02d}/{profile.start_day:02d}"
        if profile and profile.start_year and profile.start_month and profile.start_day else ""
    )
    return f'''
        <label>表示名<input name="name" value="{name}" maxlength="64" required></label>
        <label>誕生日 <small>任意</small><input name="birthday" value="{birthday}" placeholder="04/15" maxlength="5"></label>
        <label>活動開始日 <small>任意</small><input name="start" value="{start}" placeholder="2018/04/15" maxlength="10"></label>
        <label>X（Twitter）ID <small>任意</small><input name="twitter" value="{twitter}" placeholder="@example" maxlength="16"></label>
    '''


def profile_migration(candidates: list[UserProfile], bot: commands.Bot) -> str:
    if not candidates:
        return ""
    rows = []
    for candidate in candidates:
        guild = bot.get_guild(candidate.guild_id) if candidate.guild_id else None
        source = guild.name if guild else (
            f"サーバー {candidate.guild_id}" if candidate.guild_id else "旧バージョンの登録"
        )
        birthday = (
            f"{candidate.birth_month:02d}/{candidate.birth_day:02d}"
            if candidate.birth_month and candidate.birth_day else "未登録"
        )
        start = (
            f"{candidate.start_year:04d}/{candidate.start_month:02d}/{candidate.start_day:02d}"
            if candidate.start_year and candidate.start_month and candidate.start_day else "未登録"
        )
        rows.append(f'''
            <li><span>{escape(source)} · {escape(candidate.name)}
                <small>誕生日 {birthday} ／ 活動開始日 {start} ／ X {escape(candidate.twitter_id or "未登録")}</small>
              </span><a href="/?import={candidate.guild_id}#profile">入力欄に読み込む</a></li>
        ''')
    return (
        '<section class="card migration-sources"><h2>既存プロフィールを引き継ぐ</h2>'
        '<p>使いたい内容を読み込み、確認してから共通プロフィールとして保存してください。</p>'
        f'<ul class="servers">{"".join(rows)}</ul></section>'
    )


def page(content: str, session: Session | None = None, *, status: int = 200) -> web.Response:
    account = ""
    if session:
        account = f'''
            <form action="/logout" method="post" class="account">
              <input type="hidden" name="csrf" value="{session.csrf}">
              <span>{escape(session.display_name)}</span><button class="quiet">ログアウト</button>
            </form>
        '''
    return web.Response(content_type="text/html", status=status, text=f'''
        <!doctype html><html lang="ja"><head><meta charset="utf-8">
        <meta name="viewport" content="width=device-width, initial-scale=1">
        <title>記念日通知 | AnniversaryBot</title><link rel="stylesheet" href="/dashboard.css">
        </head><body><header><div class="bar"><a href="/">AnniversaryBot</a>{account}</div></header>
        <main>{content}</main></body></html>
    ''')


@web.middleware
async def response_headers(request: web.Request, handler):
    try:
        response = await handler(request)
    except web.HTTPRedirection as redirect:
        response = redirect
    except web.HTTPException as error:
        response = page(
            f'<section class="card narrow"><h1>操作を完了できませんでした</h1>'
            f'<p>{escape(error.text)}</p><a href="/">トップに戻る</a></section>',
            status=error.status,
        )
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Content-Security-Policy"] = (
        "default-src 'none'; style-src 'self'; form-action 'self' https://discord.com; "
        "base-uri 'none'; frame-ancestors 'none'"
    )
    return response


@asynccontextmanager
async def run_dashboard(bot: commands.Bot, db: Database, settings: Settings | None):
    if settings is None:
        yield
        return
    async with ClientSession(timeout=ClientTimeout(total=10)) as http:
        runner = web.AppRunner(Dashboard(bot, db, settings, http).app(), access_log=None)
        await runner.setup()
        try:
            await web.TCPSite(runner, settings.host, settings.port).start()
            yield
        finally:
            await runner.cleanup()
