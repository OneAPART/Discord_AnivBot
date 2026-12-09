"""毎日 JST 00:00 に誕生日 / 活動記念日を通知する Cog。"""
from __future__ import annotations

import logging
from collections import defaultdict
from datetime import date, datetime, time, timezone, timedelta

import discord
from discord.ext import commands, tasks

from db.database import Database, UserProfile
from ui.modals import TwitterLinkView
from utils.avatar import resolve_avatar_url
from utils.validators import twitter_url

JST = timezone(timedelta(hours=9))
NOTIFY_TIME = time(hour=0, minute=0, tzinfo=JST)

log = logging.getLogger(__name__)


class AnniversaryCog(commands.Cog):
    def __init__(self, bot: commands.Bot, db: Database):
        self.bot = bot
        self.db = db
        self.daily_notify.start()

    def cog_unload(self) -> None:
        self.daily_notify.cancel()

    # --------------------------------------------------------------
    # Daily task
    # --------------------------------------------------------------
    @tasks.loop(time=NOTIFY_TIME)
    async def daily_notify(self) -> None:
        today = datetime.now(JST).date()
        await self.run_for_date(today)

    async def run_for_date(self, target_date: date, *, actor_id: int | None = None) -> dict:
        """指定日付について通知ロジックを実行する。テスト・手動再実行用。

        当日のプロフィールを取得し、対象がいるサーバーに通知する。

        Returns:
            集計結果 {'birthdays': int, 'anniversaries': int, 'channels': int}
        """
        log.info("Notify run for: %s", target_date.isoformat())
        try:
            channels = await self.db.all_channels()
            profiles = await self.db.notification_profiles(None, target_date.month, target_date.day)
        except Exception:
            log.exception("DB 取得に失敗しました")
            return {"birthdays": 0, "anniversaries": 0, "channels": 0}

        total_b = 0
        total_a = 0
        notified_channels = 0
        by_guild: dict[int, list[UserProfile]] = defaultdict(list)
        for profile in profiles:
            by_guild[profile.guild_id].append(profile)

        for guild_id, channel_id, notify_absent, avatar_source in channels:
            birthdays, anniversaries = self.eligible_targets(
                guild_id, target_date, by_guild[guild_id] + by_guild[0], notify_absent
            )

            if not birthdays and not anniversaries:
                continue

            total_b += len(birthdays)
            total_a += len(anniversaries)
            notified_channels += 1
            await self._send_to_channel(
                guild_id,
                channel_id,
                target_date,
                birthdays,
                anniversaries,
                avatar_source=avatar_source,
                actor_id=actor_id,
            )

        return {
            "birthdays": total_b,
            "anniversaries": total_a,
            "channels": notified_channels,
        }

    async def targets_for_date(self, guild_id: int, target_date: date):
        profiles = await self.db.notification_profiles(guild_id, target_date.month, target_date.day)
        return self.eligible_targets(guild_id, target_date, profiles, await self.db.get_notify_absent(guild_id))

    def eligible_targets(
        self, guild_id: int, target_date: date, profiles: list[UserProfile], notify_absent: bool,
    ):
        month, day = target_date.month, target_date.day
        guild = self.bot.get_guild(guild_id)
        members = {member.id for member in guild.members} if guild and not guild.unavailable else set()
        eligible = [
            profile for profile in profiles
            if profile.user_id in members or (notify_absent and not profile.require_membership)
        ]
        return (
            [profile for profile in eligible if (profile.birth_month, profile.birth_day) == (month, day)],
            [profile for profile in eligible if (profile.start_month, profile.start_day) == (month, day)],
        )

    @daily_notify.before_loop
    async def _before(self) -> None:
        await self.bot.wait_until_ready()

    @daily_notify.error
    async def _on_error(self, error: Exception) -> None:
        log.exception("daily_notify でエラー: %s", error)

    # --------------------------------------------------------------
    # Senders
    # --------------------------------------------------------------
    async def _send_to_channel(
        self,
        guild_id: int,
        channel_id: int,
        target_date: date,
        birthdays: list[UserProfile],
        anniversaries: list[UserProfile],
        avatar_source: str = "twitter",
        actor_id: int | None = None,
    ) -> None:
        for kind, profiles in (("birthday", birthdays), ("anniversary", anniversaries)):
            for profile in profiles:
                try:
                    await self._deliver(
                        guild_id, channel_id, target_date, kind, profile, avatar_source, actor_id=actor_id,
                    )
                except Exception:
                    log.exception("通知履歴の処理に失敗 guild=%s user=%s kind=%s", guild_id, profile.user_id, kind)

    async def retry_notification(self, guild_id: int, attempt_id: int, actor_id: int) -> str:
        attempt = await self.db.get_notification_attempt(guild_id, attempt_id)
        if attempt is None or attempt.status != "failed":
            return "unavailable"
        channel_id = await self.db.get_channel(guild_id)
        if channel_id is None:
            return "no_channel"
        target_date = date.fromisoformat(attempt.target_date)
        birthdays, anniversaries = await self.targets_for_date(guild_id, target_date)
        profiles = birthdays if attempt.kind == "birthday" else anniversaries
        profile = next((profile for profile in profiles if profile.user_id == attempt.user_id), None)
        if profile is None:
            return "not_eligible"
        return await self._deliver(
            guild_id, channel_id, target_date, attempt.kind, profile,
            await self.db.get_avatar_source(guild_id), retry_id=attempt_id, actor_id=actor_id,
        )

    async def _delivery_channel(self, guild_id: int, channel_id: int):
        channel = self.bot.get_channel(channel_id)
        if channel is None:
            channel = await self.bot.fetch_channel(channel_id)
        if isinstance(channel, discord.TextChannel) and channel.guild.id == guild_id:
            return channel
        return None

    async def _deliver(
        self, guild_id: int, channel_id: int, target_date: date, kind: str,
        profile: UserProfile, avatar_source: str, *, retry_id: int | None = None,
        actor_id: int | None = None,
    ) -> str:
        attempt_id = await self.db.claim_notification(
            guild_id, target_date.isoformat(), profile.user_id, kind, channel_id,
            retry_id=retry_id, actor_id=actor_id,
        )
        if attempt_id is None:
            return "unavailable"
        status, reason, message_id = "failed", None, None
        try:
            channel = await self._delivery_channel(guild_id, channel_id)
            guild = self.bot.get_guild(guild_id)
            member = guild.get_member(profile.user_id) if guild else None
            if channel is None:
                reason = "channel_unavailable"
            elif profile.require_membership and (member is None or guild.unavailable):
                reason = "recipient_unavailable"
            else:
                if kind == "birthday":
                    content, embed, view = self._birthday_payload(profile, member, avatar_source)
                else:
                    content, embed, view = self._anniversary_payload(profile, target_date.year, member, avatar_source)
        except Exception as error:
            reason = type(error).__name__
        else:
            if reason is None:
                try:
                    message = await channel.send(
                        content=content, embed=embed, view=view,
                        allowed_mentions=discord.AllowedMentions(everyone=False, roles=False, users=True),
                    )
                    status, message_id = "sent", message.id
                except Exception as error:
                    if not isinstance(error, discord.HTTPException) or not 400 <= error.status < 500:
                        status = "unknown"
                    reason = type(error).__name__
        await self.db.finish_notification(attempt_id, status, message_id=message_id, reason=reason)
        if status == "sent":
            log.info("通知送信済み guild=%s attempt=%s message=%s", guild_id, attempt_id, message_id)
        else:
            log.warning("通知結果=%s guild=%s attempt=%s reason=%s", status, guild_id, attempt_id, reason)
        return status

    # --------------------------------------------------------------
    # Payload builders
    # --------------------------------------------------------------
    def _birthday_payload(
        self,
        p: UserProfile,
        member: discord.abc.User | None = None,
        avatar_source: str = "twitter",
    ) -> tuple[str, discord.Embed, discord.ui.View | None]:
        embed = discord.Embed(
            title="🎂 Happy Birthday! 🎂",
            description=f"**{p.name}** さん、お誕生日おめでとうございます！🎉",
            color=discord.Color.magenta(),
        )
        avatar = resolve_avatar_url(
            source=avatar_source, twitter_id=p.twitter_id, member=member
        )
        if avatar:
            embed.set_thumbnail(url=avatar)
        if p.twitter_id:
            embed.add_field(
                name="Twitter",
                value=f"[{p.twitter_id}]({twitter_url(p.twitter_id)})",
            )
        view = TwitterLinkView(p.twitter_id) if p.twitter_id else None
        return (f"<@{p.user_id}>", embed, view)

    def _anniversary_payload(
        self,
        p: UserProfile,
        current_year: int,
        member: discord.abc.User | None = None,
        avatar_source: str = "twitter",
    ) -> tuple[str, discord.Embed, discord.ui.View | None]:
        years = current_year - (p.start_year or current_year)
        embed = discord.Embed(
            title="🎉 活動記念日 🎉",
            description=(
                f"**{p.name}** さん、活動 **{years}周年** おめでとうございます！🥳\n"
                f"({p.start_year}年{p.start_month}月{p.start_day}日 〜)"
            ),
            color=discord.Color.gold(),
        )
        avatar = resolve_avatar_url(
            source=avatar_source, twitter_id=p.twitter_id, member=member
        )
        if avatar:
            embed.set_thumbnail(url=avatar)
        if p.twitter_id:
            embed.add_field(
                name="Twitter",
                value=f"[{p.twitter_id}]({twitter_url(p.twitter_id)})",
            )
        view = TwitterLinkView(p.twitter_id) if p.twitter_id else None
        return (f"<@{p.user_id}>", embed, view)


async def setup(bot: commands.Bot):
    await bot.add_cog(AnniversaryCog(bot, bot.db))  # type: ignore[attr-defined]
