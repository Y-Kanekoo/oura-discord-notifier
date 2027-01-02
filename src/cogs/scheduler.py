"""バックグラウンドタスク（リマインダー・目標達成通知）"""

import logging
from datetime import time
from typing import Any, Optional

import discord
from discord.ext import commands, tasks

from bot_utils import (
    get_jst_now,
    get_jst_today,
    get_oura_client,
    parse_time_str,
    run_sync,
    settings,
)
from diagnostics import safe_diagnostic

logger = logging.getLogger(__name__)

MAX_GOAL_SEND_ATTEMPTS_PER_DAY = 3


class SchedulerCog(commands.Cog):
    """バックグラウンドタスク"""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._goal_send_failures_date: Optional[str] = None
        self._goal_send_failures: int = 0

    def _resolve_channel(self, raw_channel_id: Any) -> Any:
        """設定されたチャンネルIDを検証してチャンネルオブジェクトを返す"""
        if raw_channel_id is None or isinstance(raw_channel_id, bool):
            return None
        try:
            channel_id = int(raw_channel_id)
        except (TypeError, ValueError):
            return None
        if channel_id <= 0:
            return None
        return self.bot.get_channel(channel_id)

    async def cog_load(self):
        """Cog読み込み時にスケジューラーを開始"""
        self.scheduler_loop.start()

    def cog_unload(self):
        """Cog解放時にスケジューラーを停止"""
        self.scheduler_loop.cancel()

    @tasks.loop(minutes=1)
    async def scheduler_loop(self):
        """就寝リマインダーと目標達成通知を定期チェック"""
        now = get_jst_now()
        today_str = now.date().isoformat()

        # JST 日付が変わったら当日送信失敗カウンタをリセット
        if self._goal_send_failures_date != today_str:
            self._goal_send_failures_date = today_str
            self._goal_send_failures = 0

        # 日付が変わったらフラグをリセット
        try:
            settings.reset_daily_flags(today_str)
        except Exception as exc:
            logger.warning("%s", safe_diagnostic(exc, provider="bot", operation="scheduler"))

        # 就寝リマインダー
        try:
            br = settings.get_bedtime_reminder()
            if br.get("enabled"):
                target_time_str = br.get("time", "22:30")
                try:
                    target_time = parse_time_str(target_time_str)
                except ValueError:
                    target_time = time(hour=22, minute=30)

                if now.hour == target_time.hour and now.minute == target_time.minute:
                    channel = self._resolve_channel(br.get("channel_id"))
                    if channel is not None:
                        try:
                            await channel.send(
                                ":crescent_moon: そろそろ就寝時間です。\n画面から目を離して、ゆっくり休みましょう。"
                            )
                        except Exception as exc:
                            logger.warning("%s", safe_diagnostic(exc, provider="discord", operation="bedtime_reminder"))
        except Exception as exc:
            logger.warning("%s", safe_diagnostic(exc, provider="bot", operation="bedtime_reminder"))

        # 目標達成通知
        try:
            goal_info = settings.get_goal_notification()
            if (
                goal_info.get("enabled")
                and not goal_info.get("achieved_today")
                and self._goal_send_failures < MAX_GOAL_SEND_ATTEMPTS_PER_DAY
            ):
                channel = self._resolve_channel(goal_info.get("channel_id"))
                if channel is not None:
                    oura = get_oura_client()
                    activity = await run_sync(oura.get_activity, get_jst_today())
                    if activity:
                        steps = activity.get("steps")
                        goal = settings.get_steps_goal()
                        if steps is not None and goal and steps >= goal:
                            should_mark_achieved = False
                            try:
                                await channel.send(
                                    f":tada: 今日の歩数目標を達成しました！\n**{steps:,} / {goal:,} 歩** おつかれさまです！"
                                )
                                should_mark_achieved = True
                            except (discord.Forbidden, discord.NotFound) as exc:
                                logger.warning(
                                    "%s",
                                    safe_diagnostic(exc, provider="discord", operation="goal_notification"),
                                )
                                should_mark_achieved = True
                            except Exception as exc:
                                # 一時的な Discord 送信失敗のみ日次リトライ上限に加算する
                                self._goal_send_failures += 1
                                logger.warning(
                                    "%s",
                                    safe_diagnostic(exc, provider="discord", operation="goal_notification"),
                                )

                            if should_mark_achieved:
                                try:
                                    settings.mark_goal_achieved(True, today_str)
                                except Exception as exc:
                                    # 永続化失敗時はメモリ上のブレーカーを閉じて連投を防ぐ
                                    self._goal_send_failures = MAX_GOAL_SEND_ATTEMPTS_PER_DAY
                                    logger.warning(
                                        "%s",
                                        safe_diagnostic(exc, provider="bot", operation="goal_notification"),
                                    )
        except Exception as exc:
            logger.warning("%s", safe_diagnostic(exc, provider="bot", operation="goal_notification"))

    @scheduler_loop.before_loop
    async def before_scheduler_loop(self):
        """Bot起動を待ってからスケジューラーを開始"""
        await self.bot.wait_until_ready()


async def setup(bot: commands.Bot):
    await bot.add_cog(SchedulerCog(bot))
