"""PR-A ハードニング回帰テスト（H-01〜H-03, H-05〜H-10, G1〜G14, S1〜S5）."""

from __future__ import annotations

import io
import json
import logging
import os
import stat
import threading
import time
import warnings
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
from typing import Any, Callable
from unittest.mock import AsyncMock, MagicMock, Mock, patch
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

import discord
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import pytest
import requests
from discord.ext import commands
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.figure import Figure

import bot_utils
import chart
import main
import oura_auth
from cogs.general import GeneralCog
from cogs.health import HealthCog
from cogs.report import ReportCog
from cogs.scheduler import MAX_GOAL_SEND_ATTEMPTS_PER_DAY, SchedulerCog
from cogs.settings_cog import SettingsCog
from cogs.settings_cog import setup as setup_settings_cog
from diagnostics import OuraAuthError, OuraCredentialsError, safe_diagnostic
from discord_client import DiscordClient, _embed_char_count
from formatter import (
    format_duration,
    format_morning_report,
    format_night_report,
    format_noon_report,
    format_readiness_section,
    format_sleep_section,
    format_sleep_summary_section,
)
from oura_auth import DEFAULT_EXPIRES_IN, TokenResolver
from oura_client import OuraClient
from settings import DEFAULT_SETTINGS, SettingsManager

JST = ZoneInfo("Asia/Tokyo")
SYNTHETIC_SECRET_TOKEN = "synthetic_newline_bearer\nSECRET_LEAK_SENTINEL"


def _make_interaction() -> AsyncMock:
    interaction = AsyncMock(spec=discord.Interaction)
    interaction.response = AsyncMock()
    interaction.response.defer = AsyncMock()
    interaction.response.send_message = AsyncMock()
    interaction.followup = AsyncMock()
    interaction.followup.send = AsyncMock()
    interaction.channel = MagicMock()
    interaction.channel.id = 555123
    return interaction


def _make_discord_http_error(cls: type[discord.HTTPException], status: int, text: str = "secret body") -> Exception:
    resp = MagicMock()
    resp.status = status
    resp.reason = "Error"
    return cls(resp, text)


def _make_http_response(status: int, body: bytes = b"", headers: dict[str, str] | None = None) -> requests.Response:
    resp = requests.Response()
    resp.status_code = status
    resp._content = body
    resp.url = "https://example.invalid/test"
    if headers:
        resp.headers.update(headers)
    return resp


# =============================================================================
# H-01 / D3: Oura v2 Null-Field Safety
# =============================================================================


class TestNullFieldFormatting:
    def test_sleep_section_score_none_renders_placeholder_and_gray(self):
        section = format_sleep_section(
            {"score": None, "day": "2026-02-17"},
            prev_sleep={"score": 80},
            weekly_avg_sleep=82.0,
        )
        assert section["description"] == "**スコア: --** (スコア未算出)"
        assert "計測中" not in section["description"]
        assert section["color"] == 0x808080

    def test_sleep_section_score_zero_preserved(self):
        section = format_sleep_section({"score": 0, "day": "2026-02-17"})
        assert "**スコア: 0**" in section["description"]
        assert section["color"] == 0xFF0000

    @pytest.mark.parametrize("contributors", [None, "invalid", ["not", "a", "dict"]])
    def test_readiness_section_score_none_and_non_dict_contributors(self, contributors):
        section = format_readiness_section(
            {"score": None, "contributors": contributors},
            prev_readiness={"score": 75},
            weekly_avg_readiness=78.0,
        )
        assert section["description"] == "**スコア: --** (スコア未算出)"
        assert section["color"] == 0x808080
        assert section["fields"] == []

    def test_morning_report_uses_70_only_for_policy_never_displayed(self):
        data = {
            "sleep": {"score": None, "day": "2026-02-17"},
            "sleep_details": None,
            "readiness": {"score": None, "contributors": None},
            "date": "2026-02-17",
        }
        _, sections = format_morning_report(data)
        readiness_section = sections[1]
        policy_section = sections[2]
        assert "**スコア: --** (スコア未算出)" in readiness_section["description"]
        assert "70" not in readiness_section["description"]
        assert "維持" in policy_section["title"]

    def test_sleep_summary_section_score_none(self):
        section = format_sleep_summary_section({"score": None, "day": "2026-02-17"})
        assert section is not None
        assert "**スコア: --** (スコア未算出)" in section["description"]
        assert section["color"] == 0x808080

    def test_noon_report_skips_when_steps_none_and_clamps_progress_bar(self):
        _, sections, should_send = format_noon_report({"steps": None}, steps_goal=8000, current_hour=13)
        assert should_send is False
        assert sections == []

        # 負の歩数でもプログレスバーは [0, 10] にクランプされる
        _, sections_neg, should_send_neg = format_noon_report({"steps": -500}, steps_goal=8000, current_hour=13)
        assert should_send_neg is True
        bar_line = sections_neg[0]["description"].splitlines()[1].strip("`")
        assert len(bar_line) == 10
        assert bar_line == "░" * 10

    def test_night_report_null_scores_and_prev_zero_comparison(self):
        # readiness=60 (<70) かつ sleep=None のとき、早め就寝推奨に "--" が表示され "70" は表示されない
        _, sections = format_night_report(
            {"score": 60},
            {"score": None},
            {"score": None, "steps": None, "active_calories": None},
        )
        result_section, reminder_section = sections[0], sections[1]
        assert "**活動スコア: --** (スコア未算出)" in result_section["description"]
        assert result_section["fields"][0]["value"] == "--"
        assert result_section["fields"][1]["value"] == "--"
        assert result_section["fields"][2]["value"] == "60"
        assert "Readiness: 60 / 昨夜の睡眠: --" in reminder_section["description"]
        assert "70" not in reminder_section["description"]

        # 両方 None のときは判定フォールバック 70 により通常ルーティン、かつ Readiness 欄は "--"
        _, sections_both_none = format_night_report(
            {"score": None},
            {"score": None},
            {"score": 85, "steps": 9000, "active_calories": 300},
            prev_activity={"score": 0},
        )
        assert "(+85)" in sections_both_none[0]["description"]
        assert sections_both_none[0]["fields"][2]["value"] == "--"
        assert "コンディション良好" in sections_both_none[1]["description"]

    def test_format_duration_accepts_float(self):
        assert format_duration(5400.9) == "1時間30分"
        assert format_duration(1800.4) == "30分"

    async def test_health_cog_activity_and_steps_null_fields(self):
        bot = MagicMock(spec=commands.Bot)
        cog = HealthCog(bot)

        # /activity で全項目 None
        interaction = _make_interaction()
        with (
            patch("cogs.health.get_jst_today", return_value=date(2026, 2, 23)),
            patch("cogs.health.get_oura_client", return_value=MagicMock()),
            patch(
                "cogs.health.run_sync",
                new=AsyncMock(
                    return_value={"score": None, "steps": None, "active_calories": None, "total_calories": None}
                ),
            ),
        ):
            await cog.activity_command.callback(cog, interaction, date_str=None)

        embed = interaction.followup.send.call_args.kwargs["embed"]
        assert "**スコア: --** (スコア未算出)" in embed.description
        assert embed.color.value == 0x808080
        assert all(f.value == "--" for f in embed.fields)

        # /steps で steps=None → 未取得警告
        interaction_steps = _make_interaction()
        with (
            patch("cogs.health.get_jst_today", return_value=date(2026, 2, 23)),
            patch("cogs.health.get_oura_client", return_value=MagicMock()),
            patch("cogs.health.run_sync", new=AsyncMock(return_value={"steps": None})),
        ):
            await cog.steps_command.callback(cog, interaction_steps)
        assert "活動データがまだありません" in interaction_steps.followup.send.call_args.args[0]

    async def test_general_cog_null_activity_fields(self):
        bot = MagicMock(spec=commands.Bot)
        cog = GeneralCog(bot)

        msg_steps = AsyncMock(spec=discord.Message)
        msg_steps.reply = AsyncMock()
        with (
            patch("cogs.general.get_jst_today", return_value=date(2026, 2, 23)),
            patch("cogs.general.get_oura_client", return_value=MagicMock()),
            patch("cogs.general.run_sync", new=AsyncMock(return_value={"steps": None})),
        ):
            await cog._dispatch_handler(msg_steps, "steps", "今日の歩数", None)
        assert "活動データがまだありません" in msg_steps.reply.call_args.args[0]

        msg_act = AsyncMock(spec=discord.Message)
        msg_act.reply = AsyncMock()
        with (
            patch("cogs.general.get_jst_today", return_value=date(2026, 2, 23)),
            patch("cogs.general.get_oura_client", return_value=MagicMock()),
            patch("cogs.general.run_sync", new=AsyncMock(return_value={"score": None, "steps": None})),
        ):
            await cog._dispatch_handler(msg_act, "activity", "活動スコア", None)
        reply_text = msg_act.reply.call_args.args[0]
        assert "**--** (スコア未算出)" in reply_text
        assert "歩数: --" in reply_text

    async def test_report_cog_days_none_defaults_and_passes_jst_end_date(self):
        bot = MagicMock(spec=commands.Bot)
        cog = ReportCog(bot)
        today = date(2026, 2, 23)
        monthly = {
            "start_date": "2026-01-25",
            "end_date": "2026-02-23",
            "daily_data": [{"date": "2026-02-20", "steps": 10000}],
            "stats": {},
            "totals": {},
        }

        interaction_month = _make_interaction()
        mock_run_sync_month = AsyncMock(return_value=monthly)
        oura = MagicMock()
        with (
            patch("cogs.report.get_jst_today", return_value=today),
            patch("cogs.report.get_oura_client", return_value=oura),
            patch("cogs.report.run_sync", new=mock_run_sync_month),
            patch("cogs.report.settings"),
        ):
            await cog.month_command.callback(cog, interaction_month, days=None)
        mock_run_sync_month.assert_awaited_once_with(oura.get_monthly_data, end_date=today, days=30)

        interaction_graph = _make_interaction()
        mock_run_sync_graph = AsyncMock(return_value=monthly)
        with (
            patch("cogs.report.get_jst_today", return_value=today),
            patch("cogs.report.get_oura_client", return_value=oura),
            patch("cogs.report.run_sync", new=mock_run_sync_graph),
            patch("cogs.report.settings") as mock_settings,
            patch(
                "cogs.report.asyncio.to_thread", new=AsyncMock(return_value=io.BytesIO(b"fake_image_data"))
            ) as mock_to_thread,
        ):
            mock_settings.get_steps_goal.return_value = 8000
            await cog.graph_command.callback(cog, interaction_graph, graph_type="combined", days=None)
        mock_run_sync_graph.assert_awaited_once_with(oura.get_monthly_data, end_date=today, days=14)
        mock_to_thread.assert_awaited_once()


# =============================================================================
# H-02 / G3 / G4 / S1 / S4: OAuth Concurrency, Cooldown, Token Protection
# =============================================================================


class TestOAuthHardening:
    def test_five_thread_concurrent_401_success_sends_single_refresh_post(self, monkeypatch):
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        monkeypatch.setattr(oura_auth, "save_github_secret", lambda *args: True)

        post_count = 0
        post_lock = threading.Lock()
        barrier = threading.Barrier(5)

        def fake_post(*args, **kwargs):
            nonlocal post_count
            with post_lock:
                post_count += 1
            time.sleep(0.03)
            return _make_http_response(
                200,
                json.dumps(
                    {"access_token": "rotated-access", "refresh_token": "rotated-refresh", "expires_in": 3600}
                ).encode(),
            )

        def fake_get(url, headers=None, **kwargs):
            auth = (headers or {}).get("Authorization")
            if auth == "Bearer old-access":
                barrier.wait(timeout=2.0)
                return _make_http_response(401, b'{"detail":"expired"}')
            if auth == "Bearer rotated-access":
                return _make_http_response(200, b'{"data":[{"day":"2026-02-17","score":88}]}')
            return _make_http_response(500, b"{}")

        monkeypatch.setattr(requests, "post", fake_post)
        monkeypatch.setattr(requests, "get", fake_get)

        resolver = TokenResolver("cid", "csec", "r1", "old-access", str(int(time.time()) + 3600), "wtoken")
        client = OuraClient("old-access", token_resolver=resolver, max_retries=2, retry_backoff=0.01)

        results: list[dict | None] = []
        errors: list[Exception] = []

        def worker():
            try:
                results.append(client.get_sleep(date(2026, 2, 17)))
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5.0)

        assert errors == []
        assert len(results) == 5
        assert all(r and r["score"] == 88 for r in results)
        assert post_count == 1

    def test_five_thread_concurrent_401_failure_sends_single_refresh_post(self, monkeypatch):
        post_count = 0
        post_lock = threading.Lock()
        barrier = threading.Barrier(5)

        def fake_post(*args, **kwargs):
            nonlocal post_count
            with post_lock:
                post_count += 1
            time.sleep(0.03)
            raise requests.Timeout("refresh timeout")

        def fake_get(url, headers=None, **kwargs):
            barrier.wait(timeout=2.0)
            return _make_http_response(401, b'{"detail":"expired"}')

        monkeypatch.setattr(requests, "post", fake_post)
        monkeypatch.setattr(requests, "get", fake_get)

        resolver = TokenResolver("cid", "csec", "r1", "old-access", str(int(time.time()) + 3600), "wtoken")
        client = OuraClient("old-access", token_resolver=resolver, max_retries=2, retry_backoff=0.01)

        errors: list[Exception] = []

        def worker():
            try:
                client.get_sleep(date(2026, 2, 17))
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5.0)

        assert len(errors) == 5
        assert all(isinstance(e, OuraAuthError) for e in errors)
        assert post_count == 1

    def test_s1_bot_startup_cooldown_retains_resolver_and_recovers_on_new_refresh_token(self, monkeypatch):
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        monkeypatch.setenv("OURA_CLIENT_ID", "cid")
        monkeypatch.setenv("OURA_CLIENT_SECRET", "csec")
        monkeypatch.setenv("OURA_REFRESH_TOKEN", "r1")
        monkeypatch.setenv("OURA_ACCESS_TOKEN", "expired-access")
        monkeypatch.setenv("OURA_ACCESS_TOKEN_EXPIRES_AT", "1")
        monkeypatch.setattr(bot_utils, "_oura_client", None)
        monkeypatch.setattr(bot_utils, "_token_resolver", None)
        monkeypatch.setattr(oura_auth, "save_github_secret", lambda *args: True)

        posted_tokens: list[str] = []

        def fake_post(url, data=None, **kwargs):
            rt = (data or {}).get("refresh_token", "")
            posted_tokens.append(rt)
            if rt == "r1":
                return _make_http_response(400, b'{"error":"invalid_grant"}')
            return _make_http_response(
                200,
                json.dumps({"access_token": "recovered-access", "refresh_token": "r3", "expires_in": 3600}).encode(),
            )

        monkeypatch.setattr(requests, "post", fake_post)

        # 60秒以内に5回呼び出しても POST /oauth/token は 1 回だけ
        for _ in range(5):
            with pytest.raises(OuraAuthError):
                bot_utils.get_oura_client()
        assert posted_tokens == ["r1"]

        # 再認可でリフレッシュトークンが変更されたら即座に再生成して自動復旧する
        monkeypatch.setenv("OURA_REFRESH_TOKEN", "r2")
        client = bot_utils.get_oura_client()
        assert client.access_token == "recovered-access"
        assert client.max_retry_wait == 20.0
        assert posted_tokens == ["r1", "r2"]

        # 後片付け
        monkeypatch.setattr(bot_utils, "_oura_client", None)
        monkeypatch.setattr(bot_utils, "_token_resolver", None)

    @pytest.mark.parametrize(
        "bad_expires_in",
        [
            None,
            "__MISSING__",
            True,
            False,
            0,
            -60,
            "invalid",
            1e999,
            float("inf"),
            float("-inf"),
            float("nan"),
            "1e999",
        ],
    )
    def test_g4_s4_bad_expires_in_preserves_rotated_tokens_and_memory_first(self, monkeypatch, bad_expires_in):
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        body: dict[str, Any] = {"access_token": "fresh-access", "refresh_token": "fresh-refresh"}
        if bad_expires_in != "__MISSING__":
            body["expires_in"] = bad_expires_in

        resp = Mock(status_code=200, raise_for_status=Mock(), json=Mock(return_value=body))
        monkeypatch.setattr(requests, "post", Mock(return_value=resp))

        resolver = TokenResolver("cid", "csec", "old-refresh", "old-access", "1", "write-token")
        memory_before_persist: list[tuple[str | None, str | None]] = []

        def fake_save(name: str, value: str, token: str) -> bool:
            memory_before_persist.append((resolver.access_token, resolver.refresh_token))
            return True

        monkeypatch.setattr(oura_auth, "save_github_secret", fake_save)

        before = int(time.time())
        token = resolver.refresh()
        assert token == "fresh-access"
        assert resolver.access_token == "fresh-access"
        assert resolver.refresh_token == "fresh-refresh"
        assert resolver.expires_at is not None
        assert before + DEFAULT_EXPIRES_IN <= resolver.expires_at <= before + DEFAULT_EXPIRES_IN + 5
        # メモリ更新が永続化より先に完了していること
        assert memory_before_persist
        assert all(pair == ("fresh-access", "fresh-refresh") for pair in memory_before_persist)


# =============================================================================
# H-03 / G5 / G6: Diagnostics, Error Classification & Zero __context__ Leakage
# =============================================================================


class TestDiagnosticsAndZeroContextLeakage:
    def test_safe_diagnostic_auth_and_discord_http_exception(self):
        assert safe_diagnostic(OuraAuthError("raw secret"), provider="bot", operation="sleep") == (
            "provider=bot operation=sleep error=auth"
        )
        assert safe_diagnostic(OuraCredentialsError("raw secret"), provider="bot", operation="settings") == (
            "provider=bot operation=settings error=auth"
        )
        forbidden = _make_discord_http_error(discord.Forbidden, 403, text="SECRET_BODY_DO_NOT_LOG")
        diag = safe_diagnostic(forbidden, provider="discord", operation="goal_notification")
        assert diag == "provider=discord operation=goal_notification error=http status=403"
        assert "SECRET_BODY" not in diag

    async def test_g5_newline_token_invalid_header_and_failing_reply_no_leak_or_context(self, caplog, capsys):
        caplog.set_level(logging.DEBUG)
        bot = MagicMock(spec=commands.Bot)

        captured_contexts: list[BaseException | None] = []

        async def failing_send(*args, **kwargs):
            err = _make_discord_http_error(discord.HTTPException, 500, text="discord fail")
            try:
                raise err
            except Exception as caught:
                captured_contexts.append(caught.__context__)
                raise

        # 1) HealthCog: InvalidHeader (ValueError サブクラス) は日付エラー扱いせず、except 外で応答
        health_cog = HealthCog(bot)
        interaction = _make_interaction()
        interaction.followup.send = AsyncMock(side_effect=failing_send)
        with (
            patch("cogs.health.get_jst_today", return_value=date(2026, 2, 23)),
            patch("cogs.health.get_oura_client", return_value=MagicMock()),
            patch(
                "cogs.health.run_sync",
                new=AsyncMock(side_effect=requests.exceptions.InvalidHeader(SYNTHETIC_SECRET_TOKEN)),
            ),
        ):
            await health_cog.sleep_command.callback(health_cog, interaction, date_str=None)

        # 2) ReportCog
        report_cog = ReportCog(bot)
        interaction_r = _make_interaction()
        interaction_r.followup.send = AsyncMock(side_effect=failing_send)
        with patch(
            "cogs.report.get_oura_client", side_effect=requests.exceptions.InvalidHeader(SYNTHETIC_SECRET_TOKEN)
        ):
            await report_cog.week_command.callback(report_cog, interaction_r, date_str=None)

        # 3) GeneralCog
        general_cog = GeneralCog(bot)
        message = AsyncMock(spec=discord.Message)
        message.reply = AsyncMock(side_effect=failing_send)
        with patch(
            "cogs.general.get_oura_client", side_effect=requests.exceptions.InvalidHeader(SYNTHETIC_SECRET_TOKEN)
        ):
            await general_cog._dispatch_handler(message, "sleep", "睡眠スコアは？", None)

        # 4) SettingsCog
        settings_cog = SettingsCog(bot)
        interaction_s = _make_interaction()
        interaction_s.response.send_message = AsyncMock(side_effect=failing_send)
        with patch("cogs.settings_cog.settings") as mock_settings:
            mock_settings.get_all.side_effect = RuntimeError(SYNTHETIC_SECRET_TOKEN)
            await settings_cog.settings_command.callback(settings_cog, interaction_s)

        assert len(captured_contexts) == 4
        # すべての応答送信失敗で __context__ が None であること（G5）
        assert all(ctx is None for ctx in captured_contexts)
        captured = capsys.readouterr()
        for text in (caplog.text, captured.out, captured.err):
            assert "SECRET_LEAK_SENTINEL" not in text
            assert "synthetic_newline_bearer" not in text
        assert all(record.exc_info is None for record in caplog.records)

    async def test_g6_auth_error_shows_reauth_guidance_not_invalid_date(self):
        bot = MagicMock(spec=commands.Bot)
        cog = HealthCog(bot)

        for err in (OuraAuthError("refresh failed"), OuraCredentialsError("missing creds")):
            interaction = _make_interaction()
            with (
                patch("cogs.health.get_jst_today", return_value=date(2026, 2, 23)),
                patch("cogs.health.get_oura_client", side_effect=err),
            ):
                await cog.sleep_command.callback(cog, interaction, date_str="2026-02-22")
            msg = interaction.followup.send.call_args.args[0]
            assert "再認可が必要な可能性があります" in msg
            assert "error=auth" in msg
            assert "日付形式が不正" not in msg

    def test_parse_date_overflow_raises_value_error(self):
        with pytest.raises(ValueError):
            bot_utils.parse_date("9999999999日前")
        with pytest.raises(ValueError):
            bot_utils.parse_date("-9999999999")


# =============================================================================
# H-05 / G7 / G8: Discord Webhook Retry Budget & Payload Caps
# =============================================================================


class TestDiscordClientHardening:
    def test_max_retries_zero_raises_value_error(self):
        with pytest.raises(ValueError, match="max_retries"):
            DiscordClient("https://example.invalid/hook", max_retries=0)

    def test_429_over_budget_aborts_immediately_without_sleep(self, monkeypatch):
        sleeps: list[float] = []
        monkeypatch.setattr(time, "sleep", sleeps.append)
        post = Mock(return_value=_make_http_response(429, b'{"retry_after": 99999}'))
        monkeypatch.setattr(requests, "post", post)

        client = DiscordClient("https://example.invalid/hook", max_retries=3, max_retry_wait=30.0)
        assert client.send_message("hello") is False
        assert post.call_count == 1
        assert sleeps == []

    @pytest.mark.parametrize("raw_retry_after", [-5, 0, True, "bad", float("nan"), float("inf")])
    def test_429_invalid_retry_after_falls_back_to_backoff(self, monkeypatch, raw_retry_after):
        sleeps: list[float] = []
        monkeypatch.setattr(time, "sleep", sleeps.append)

        bad_429 = MagicMock()
        bad_429.status_code = 429
        bad_429.json.return_value = {"retry_after": raw_retry_after}
        # MagicMock の headers でも G8 により str 以外は無視される
        ok_204 = _make_http_response(204)

        post = Mock(side_effect=[bad_429, ok_204])
        monkeypatch.setattr(requests, "post", post)

        client = DiscordClient("https://example.invalid/hook", max_retries=3, retry_backoff=0.25)
        assert client.send_message("hello") is True
        assert sleeps == [0.25]

    def test_429_header_retry_after_used_and_http_date_falls_back(self, monkeypatch):
        sleeps: list[float] = []
        monkeypatch.setattr(time, "sleep", sleeps.append)

        r1 = _make_http_response(429, b"not-json", headers={"Retry-After": "1.5"})
        r2 = _make_http_response(429, b"not-json", headers={"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"})
        r3 = _make_http_response(204)
        monkeypatch.setattr(requests, "post", Mock(side_effect=[r1, r2, r3]))

        client = DiscordClient("https://example.invalid/hook", max_retries=3, retry_backoff=0.5)
        assert client.send_message("hello") is True
        assert sleeps == [1.5, 1.0]

    def test_embed_limits_and_6000_char_batching(self, monkeypatch):
        sent_payloads: list[dict[str, Any]] = []

        def fake_post(url, json=None, **kwargs):
            sent_payloads.append(json)
            return _make_http_response(204)

        monkeypatch.setattr(requests, "post", fake_post)
        client = DiscordClient("https://example.invalid/hook", max_retries=1)

        # 過大なコンテンツとフィールドを上限内に切り詰める
        assert client.send_message("A" * 2500) is True
        assert len(sent_payloads[-1]["content"]) == 2000

        oversized_fields = [{"name": "", "value": ""}] + [
            {"name": "N" * 300, "value": "V" * 1200, "inline": True} for _ in range(30)
        ]
        assert client.send_embed("T" * 300, "D" * 5000, fields=oversized_fields, footer="F" * 2500) is True
        embed = sent_payloads[-1]["embeds"][0]
        assert len(embed["title"]) <= 256
        assert len(embed["description"]) <= 4096
        assert len(embed["fields"]) <= 25
        assert embed["fields"][0]["name"] == "-"
        assert embed["fields"][0]["value"] == "-"
        assert len(embed["footer"]["text"]) <= 2048
        assert _embed_char_count(embed) <= 6000

        # 2500文字の Embed x 3 → 6000文字上限により 2 バッチに分割される
        sent_payloads.clear()
        sections = [{"title": f"S{i}", "description": "X" * 2500} for i in range(3)]
        assert client.send_health_report("Title", sections) is True
        assert len(sent_payloads) == 2
        assert len(sent_payloads[0]["embeds"]) == 2
        assert len(sent_payloads[1]["embeds"]) == 1
        for payload in sent_payloads:
            assert sum(_embed_char_count(e) for e in payload["embeds"]) <= 6000

    def test_send_health_report_shared_total_retry_budget(self, monkeypatch):
        sleeps: list[float] = []
        monkeypatch.setattr(time, "sleep", sleeps.append)
        responses = iter(
            [
                _make_http_response(429, b'{"retry_after": 4.0}'),
                _make_http_response(204),
                _make_http_response(429, b'{"retry_after": 2.0}'),
            ]
        )
        post = Mock(side_effect=lambda *a, **k: next(responses))
        monkeypatch.setattr(requests, "post", post)

        client = DiscordClient(
            "https://example.invalid/hook",
            max_retries=3,
            max_retry_wait=10.0,
            total_retry_wait_budget=5.0,
        )
        sections = [{"title": f"S{i}", "description": "X" * 2500} for i in range(3)]
        assert client.send_health_report("Title", sections) is False
        # 1バッチ目で 4.0s 消費 → 2バッチ目は残予算 1.0s < 2.0s のため即中断
        assert sleeps == [4.0]
        assert post.call_count == 3


# =============================================================================
# H-06 / G7 / G8 / G9 / G14 / S2 / S3: OuraClient Pagination, Retry-After & D8
# =============================================================================


class _LoopbackServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def server_bind(self) -> None:
        super(HTTPServer, self).server_bind()
        host, port = self.server_address[:2]
        self.server_name = str(host)
        self.server_port = int(port)


@pytest.fixture
def local_oura_server(monkeypatch, loopback_port_guard):
    for env_var in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(env_var, raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")

    recorded: list[tuple[str, dict[str, list[str]]]] = []
    handler_fn: list[Callable[[str, dict[str, list[str]]], tuple[int, dict[str, str], bytes]]] = [
        lambda _p, _q: (200, {}, b'{"data": []}')
    ]

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            query = parse_qs(parsed.query)
            recorded.append((parsed.path, query))
            status, extra_headers, body = handler_fn[0](parsed.path, query)
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            for k, v in extra_headers.items():
                self.send_header(k, v)
            self.end_headers()
            if body:
                self.wfile.write(body)

        def log_message(self, format: str, *args) -> None:
            return

    server = _LoopbackServer(("127.0.0.1", 0), Handler)
    port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    with loopback_port_guard(port):
        try:
            yield f"http://127.0.0.1:{port}", recorded, handler_fn
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2.0)


class TestOuraClientHardening:
    def test_max_retries_zero_raises_value_error(self):
        with pytest.raises(ValueError, match="max_retries"):
            OuraClient("tok", max_retries=0)

    @pytest.mark.parametrize("status_code", [429, 503])
    def test_s2_retry_after_over_budget_raises_without_retry_or_sleep(self, monkeypatch, status_code):
        sleeps: list[float] = []
        monkeypatch.setattr(time, "sleep", sleeps.append)
        get = Mock(
            return_value=_make_http_response(status_code, b'{"detail":"busy"}', headers={"Retry-After": "99999"})
        )
        monkeypatch.setattr(requests, "get", get)

        client = OuraClient("tok", max_retries=3, retry_backoff=0.01, max_retry_wait=20.0)
        with pytest.raises(requests.HTTPError) as exc_info:
            client.get_sleep(date(2026, 2, 17))
        assert exc_info.value.response is not None
        assert exc_info.value.response.status_code == status_code
        assert get.call_count == 1
        assert sleeps == []

    def test_g7_total_retry_wait_budget_aborts_across_requests(self, monkeypatch):
        sleeps: list[float] = []
        monkeypatch.setattr(time, "sleep", sleeps.append)
        r1 = _make_http_response(429, b"{}", headers={"Retry-After": "4.0"})
        r2 = _make_http_response(200, b'{"data": []}')
        r3 = _make_http_response(429, b"{}", headers={"Retry-After": "2.0"})
        get = Mock(side_effect=[r1, r2, r3])
        monkeypatch.setattr(requests, "get", get)

        client = OuraClient("tok", max_retries=3, max_retry_wait=10.0, total_retry_wait_budget=5.0)
        assert client._get("daily_sleep") == {"data": []}
        assert sleeps == [4.0]

        # 残予算 1.0s < 2.0s → 即座に中断（sleep せず、1 GET のみ）
        with pytest.raises(requests.HTTPError):
            client._get("daily_sleep")
        assert get.call_count == 3
        assert sleeps == [4.0]

    def test_g8_magicmock_and_http_date_retry_after_fall_back_to_backoff(self, monkeypatch):
        sleeps: list[float] = []
        monkeypatch.setattr(time, "sleep", sleeps.append)
        m1 = MagicMock(status_code=429)  # headers.get(...) は MagicMock（str ではない）
        m2 = _make_http_response(503, b"{}", headers={"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"})
        m3 = _make_http_response(200, b'{"data": []}')
        monkeypatch.setattr(requests, "get", Mock(side_effect=[m1, m2, m3]))

        client = OuraClient("tok", max_retries=3, retry_backoff=0.25)
        assert client._get("daily_sleep") == {"data": []}
        assert sleeps == [0.25, 0.5]

    def test_g9_real_http_loopback_pagination_and_retry_after(self, local_oura_server, monkeypatch):
        base_url, recorded, handler_fn = local_oura_server
        monkeypatch.setattr(OuraClient, "BASE_URL", f"{base_url}/v2/usercollection")

        def responder(path: str, query: dict[str, list[str]]):
            token = query.get("next_token", [None])[0]
            if token is None:
                return (
                    200,
                    {},
                    json.dumps({"data": [{"day": "2026-02-15", "score": 80}], "next_token": "tok_p2"}).encode(),
                )
            return (
                200,
                {},
                json.dumps({"data": [{"day": "2026-02-16", "score": 85}], "next_token": None}).encode(),
            )

        handler_fn[0] = responder
        client = OuraClient("tok", timeout=2.0, max_retries=2, retry_backoff=0.01)
        caller_params = {"start_date": "2026-02-15", "end_date": "2026-02-16"}
        items = client._get_paginated("daily_sleep", caller_params)
        assert len(items) == 2
        assert caller_params == {"start_date": "2026-02-15", "end_date": "2026-02-16"}
        assert "next_token" not in caller_params
        # 2ページ目でも元の start_date / end_date が保持されている
        assert recorded[1][1] == {
            "start_date": ["2026-02-15"],
            "end_date": ["2026-02-16"],
            "next_token": ["tok_p2"],
        }

        # 実 HTTP ループバックでの Retry-After 予算超過 → 1 GET / 0 sleep
        recorded.clear()
        sleeps: list[float] = []
        monkeypatch.setattr(time, "sleep", sleeps.append)
        handler_fn[0] = lambda _p, _q: (429, {"Retry-After": "99999"}, b'{"detail":"rate limited"}')
        with pytest.raises(requests.HTTPError):
            client.get_sleep(date(2026, 2, 17))
        assert len(recorded) == 1
        assert sleeps == []

    def test_g9_pagination_cycle_max_pages_and_null_items(self, monkeypatch, caplog):
        caplog.set_level(logging.WARNING)
        client = OuraClient("tok", max_retries=1)

        # サイクル検出
        pages = iter(
            [
                _make_http_response(
                    200, b'{"data": [null, "bad", {"day": "2026-02-15", "score": 80}], "next_token": "dup_tok"}'
                ),
                _make_http_response(200, b'{"data": null, "next_token": "dup_tok"}'),
            ]
        )
        monkeypatch.setattr(requests, "get", Mock(side_effect=lambda *a, **k: next(pages)))
        res = client.get_sleep_range(date(2026, 2, 15), date(2026, 2, 16))
        assert res == {"2026-02-15": {"day": "2026-02-15", "score": 80}}
        assert "重複した next_token" in caplog.text
        assert "dup_tok" not in caplog.text

        # MAX_PAGES 打ち切り
        caplog.clear()
        counter = 0

        def infinite_pages(*a, **k):
            nonlocal counter
            counter += 1
            return _make_http_response(
                200,
                json.dumps({"data": [{"day": f"2026-01-{counter:02d}"}], "next_token": f"page_{counter}"}).encode(),
            )

        monkeypatch.setattr(requests, "get", Mock(side_effect=infinite_pages))
        items = client._get_paginated("daily_sleep", {"start_date": "2026-01-01", "end_date": "2026-01-31"})
        assert counter == OuraClient.MAX_PAGES
        assert len(items) == OuraClient.MAX_PAGES
        assert "上限" in caplog.text

    def test_s3_heartrate_without_day_and_sleep_details_bedtime_end_fallback(self, monkeypatch):
        client = OuraClient("tok", max_retries=1)

        # 1) heartrate レコードは day フィールドを持たないが全ページ保持される
        hr_pages = iter(
            [
                _make_http_response(
                    200,
                    json.dumps(
                        {
                            "data": [{"bpm": 62, "source": "awake", "timestamp": "2026-02-17T01:00:00+09:00"}],
                            "next_token": "p2",
                        }
                    ).encode(),
                ),
                _make_http_response(
                    200,
                    json.dumps(
                        {
                            "data": [{"bpm": 58, "source": "rest", "timestamp": "2026-02-17T02:00:00+09:00"}],
                            "next_token": None,
                        }
                    ).encode(),
                ),
            ]
        )
        monkeypatch.setattr(requests, "get", Mock(side_effect=lambda *a, **k: next(hr_pages)))
        hr = client.get_heart_rate(date(2026, 2, 17))
        assert len(hr) == 2
        assert [row["bpm"] for row in hr] == [62, 58]

        # 2) get_sleep_details で day 欠損かつ UTC bedtime_end → JST 変換で 2026-02-17 に一致
        sleep_payload = {
            "data": [
                {"type": "long_sleep", "bedtime_end": "2026-02-15T22:00:00Z", "total_sleep_duration": 20000},
                {"type": "long_sleep", "bedtime_end": "2026-02-16T22:00:00Z", "total_sleep_duration": 25200},
            ]
        }
        monkeypatch.setattr(
            requests, "get", Mock(return_value=_make_http_response(200, json.dumps(sleep_payload).encode()))
        )
        detail = client.get_sleep_details(date(2026, 2, 17))
        assert detail is not None
        assert detail["total_sleep_duration"] == 25200

    def test_g14_d8_period_data_keeps_zero_score_and_excludes_zero_or_none_steps(self, monkeypatch):
        def fake_get(url, **kwargs):
            if "daily_sleep" in url:
                return _make_http_response(
                    200,
                    json.dumps(
                        {
                            "data": [
                                {"day": "2026-02-16", "score": 0},
                                {"day": "2026-02-17", "score": 80},
                                {"day": None, "score": 99},
                            ]
                        }
                    ).encode(),
                )
            if "daily_readiness" in url:
                return _make_http_response(
                    200,
                    json.dumps(
                        {"data": [{"day": "2026-02-16", "score": None}, {"day": "2026-02-17", "score": 70}]}
                    ).encode(),
                )
            return _make_http_response(
                200,
                json.dumps(
                    {
                        "data": [
                            {"day": "2026-02-16", "score": 0, "steps": 0},
                            {"day": "2026-02-17", "score": 80, "steps": 10000},
                            {"day": "2026-02-18", "score": None, "steps": None},
                        ]
                    }
                ).encode(),
            )

        monkeypatch.setattr(requests, "get", Mock(side_effect=fake_get))
        client = OuraClient("tok", max_retries=1)
        period = client._build_period_data(date(2026, 2, 16), date(2026, 2, 18))
        assert period["sleep_scores"] == [0, 80]
        assert period["readiness_scores"] == [70]
        assert period["activity_scores"] == [0, 80]
        # D8: steps=0 および steps=None は平均集計用 steps_list から除外
        assert period["steps_list"] == [10000]


# =============================================================================
# H-07 / G10: Atomic Settings Persistence
# =============================================================================


class TestSettingsHardening:
    def test_g10_symlink_mode_utf8_corrupt_backup_and_jst_timestamp(self, tmp_path):
        real_dir = tmp_path / "real"
        real_dir.mkdir()
        real_file = real_dir / "settings.json"
        raw_corrupt = b"\xff\xfe\x00corrupt-utf8-bytes"
        real_file.write_bytes(raw_corrupt)
        os.chmod(real_file, 0o644)

        link_file = tmp_path / "link_settings.json"
        link_file.symlink_to(real_file)

        mgr = SettingsManager(link_file)
        assert mgr.get("steps_goal") == DEFAULT_SETTINGS["steps_goal"]

        # 書き込み時に生バイトが .corrupt へ退避され、シンボリックリンクと 0o644 が維持される
        mgr.set_steps_goal(9500)
        backup = real_dir / "settings.json.corrupt"
        assert backup.exists()
        assert backup.read_bytes() == raw_corrupt
        assert link_file.is_symlink()
        assert link_file.resolve() == real_file.resolve()
        assert stat.S_IMODE(real_file.stat().st_mode) == 0o644
        updated_at = mgr.get("updated_at")
        assert isinstance(updated_at, str) and updated_at.endswith("+09:00")

    def test_g10_non_dict_json_backed_up_and_new_file_mode_600(self, tmp_path):
        # 新規ファイルは 0o600
        fresh = tmp_path / "fresh.json"
        SettingsManager(fresh)
        assert stat.S_IMODE(fresh.stat().st_mode) == 0o600

        # 非 dict JSON はデフォルト返却かつ上書き前に .corrupt へ退避
        bad_list = tmp_path / "list_settings.json"
        bad_list.write_text("[1, 2, 3]", encoding="utf-8")
        mgr = SettingsManager(bad_list)
        assert mgr.get("steps_goal") == DEFAULT_SETTINGS["steps_goal"]
        mgr.reset_daily_flags("2026-02-23")
        assert (tmp_path / "list_settings.json.corrupt").read_text(encoding="utf-8") == "[1, 2, 3]"

    def test_settings_thread_safety(self, tmp_path):
        mgr = SettingsManager(tmp_path / "concurrent.json")
        errors: list[Exception] = []

        def writer(i: int):
            try:
                mgr.set_steps_goal(5000 + i)
                _ = mgr.get_all()
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=writer, args=(i,)) for i in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5.0)
        assert errors == []
        loaded = json.loads((tmp_path / "concurrent.json").read_text(encoding="utf-8"))
        assert isinstance(loaded, dict)


# =============================================================================
# H-08 / G13: Chart OO API, Zero Warnings, Zero Duplicate Ticks
# =============================================================================


class TestChartHardening:
    @staticmethod
    def _series(num_days: int) -> list[dict[str, Any]]:
        base = date(2026, 1, 1)
        return [
            {
                "date": (base + timedelta(days=i)).isoformat(),
                "sleep_score": 80 + (i % 10),
                "readiness_score": 75 + (i % 8),
                "activity_score": 70 + (i % 12),
                "steps": 6000 + i * 50,
            }
            for i in range(num_days)
        ]

    @pytest.mark.parametrize(
        "name,data,goal",
        [
            ("0d", [], 8000),
            (
                "1d",
                [{"date": "2026-02-10", "sleep_score": 80, "readiness_score": 75, "activity_score": 70, "steps": 5000}],
                8000,
            ),
            (
                "2d",
                [
                    {
                        "date": "2026-02-10",
                        "sleep_score": 80,
                        "readiness_score": 75,
                        "activity_score": 70,
                        "steps": 5000,
                    },
                    {
                        "date": "2026-02-11",
                        "sleep_score": 82,
                        "readiness_score": 77,
                        "activity_score": 72,
                        "steps": 6000,
                    },
                ],
                8000,
            ),
            ("7d", None, 8000),
            ("30d", None, 8000),
            ("90d", None, 8000),
            (
                "sparse_90d",
                [
                    {
                        "date": "2026-01-01",
                        "sleep_score": 80,
                        "readiness_score": 75,
                        "activity_score": 70,
                        "steps": 5000,
                    },
                    {
                        "date": "2026-03-31",
                        "sleep_score": 85,
                        "readiness_score": 80,
                        "activity_score": 78,
                        "steps": 9000,
                    },
                ],
                8000,
            ),
            (
                "all_none",
                [
                    {
                        "date": "2026-02-10",
                        "sleep_score": None,
                        "readiness_score": None,
                        "activity_score": None,
                        "steps": None,
                    },
                    {
                        "date": "2026-02-11",
                        "sleep_score": None,
                        "readiness_score": None,
                        "activity_score": None,
                        "steps": None,
                    },
                ],
                8000,
            ),
            (
                "constant_zero",
                [
                    {"date": "2026-02-10", "sleep_score": 50, "readiness_score": 50, "activity_score": 50, "steps": 0},
                    {"date": "2026-02-11", "sleep_score": 50, "readiness_score": 50, "activity_score": 50, "steps": 0},
                ],
                0,
            ),
            (
                "malformed_dates",
                [
                    {"date": "not-a-date", "sleep_score": 80, "steps": 5000},
                    {"date": None, "sleep_score": 82, "steps": 6000},
                    {
                        "date": "2026-02-12",
                        "sleep_score": 84,
                        "readiness_score": 79,
                        "activity_score": 75,
                        "steps": 7000,
                    },
                ],
                8000,
            ),
        ],
    )
    def test_g13_chart_matrix_zero_warnings_zero_duplicate_ticks_zero_leaks(self, name, data, goal):
        if data is None:
            data = self._series(int(name.rstrip("d")))

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            for buf in (
                chart.generate_score_chart(data),
                chart.generate_steps_chart(data, goal=goal),
                chart.generate_combined_chart(data, goal=goal),
            ):
                assert buf.read(4) == b"\x89PNG"

        first_party_warnings = [w for w in caught if "chart.py" in str(w.filename) or "matplotlib" in str(w.filename)]
        assert first_party_warnings == [], (
            f"Unexpected warnings for {name}: {[str(w.message) for w in first_party_warnings]}"
        )
        assert plt.get_fignums() == []

        # X 軸目盛りラベルの重複ゼロを直接検証
        date_nums = [d for row in data if (d := chart._parse_date_num(row.get("date"))) is not None]
        for divisor in (10, 8):
            fig = Figure(figsize=(12, 6))
            try:
                ax = fig.subplots()
                chart._configure_date_xaxis(ax, date_nums, divisor=divisor)
                FigureCanvasAgg(fig).draw()
                labels = [
                    f"{mdates.num2date(t).month}/{mdates.num2date(t).day}"
                    for t in ax.get_xticks()
                    if ax.get_xlim()[0] <= t <= ax.get_xlim()[1]
                ]
                assert len(labels) == len(set(labels)), f"Duplicate tick labels for {name} (div={divisor}): {labels}"
            finally:
                fig.clear()


# =============================================================================
# H-09 / P1-1 / G1 / S5 / D4: Blank Env Vars, /sleep Shorthand & Scheduler
# =============================================================================


class TestEnvSleepAndSchedulerHardening:
    def test_blank_env_var_uses_default_and_night_report_target_wake_time(self, monkeypatch):
        monkeypatch.setenv("DAILY_STEPS_GOAL", "   ")
        assert main.get_env_var("DAILY_STEPS_GOAL", "8000") == "8000"

        monkeypatch.setenv("DISCORD_WEBHOOK_URL", "   ")
        with pytest.raises(SystemExit) as exc_info:
            main.get_env_var("DISCORD_WEBHOOK_URL")
        assert exc_info.value.code == 1

        # send_night_report で空白 TARGET_WAKE_TIME が "07:00" にフォールバックする
        monkeypatch.setenv("DISCORD_WEBHOOK_URL", "https://example.invalid/hook")
        monkeypatch.setenv("TARGET_WAKE_TIME", "   ")
        oura = MagicMock()
        oura.get_readiness.return_value = {"score": 80}
        oura.get_sleep.return_value = {"score": 80}
        oura.get_activity.return_value = {"score": 80, "steps": 8000, "active_calories": 300}
        oura.get_weekly_data.return_value = {"averages": {}}
        seen_wake: list[str] = []

        def fake_format_night(*args):
            seen_wake.append(args[5])
            return "night", [{"title": "ok", "description": "ok"}]

        with (
            patch("main.get_oura_client", return_value=oura),
            patch("main.DiscordClient") as mock_discord_cls,
            patch("main.format_night_report", side_effect=fake_format_night),
        ):
            mock_discord_cls.return_value.send_health_report.return_value = True
            assert main.send_night_report() is True
        assert seen_wake == ["07:00"]

    @pytest.mark.parametrize("bad_input", ["0", "100", "²"])
    async def test_d4_sleep_rejects_zero_three_digits_and_superscript(self, bad_input):
        bot = MagicMock(spec=commands.Bot)
        cog = HealthCog(bot)
        interaction = _make_interaction()
        with (
            patch("cogs.health.get_jst_today", return_value=date(2026, 2, 23)),
            patch("cogs.health.get_oura_client") as mock_oura,
        ):
            await cog.sleep_command.callback(cog, interaction, date_str=bad_input)
        assert "日付形式が不正" in interaction.followup.send.call_args.args[0]
        mock_oura.assert_not_called()

    async def test_d4_sleep_fullwidth_digit_multiday_and_mmdd_single_day(self):
        bot = MagicMock(spec=commands.Bot)
        cog = HealthCog(bot)

        # 全角 "３" → 複数日取得
        interaction_fw = _make_interaction()
        oura = MagicMock()
        mock_run_sync = AsyncMock(
            side_effect=[
                {"2026-02-22": {"score": 80, "day": "2026-02-22"}},
                {},
            ]
        )
        with (
            patch("cogs.health.get_jst_today", return_value=date(2026, 2, 23)),
            patch("cogs.health.get_oura_client", return_value=oura),
            patch("cogs.health.run_sync", new=mock_run_sync),
        ):
            await cog.sleep_command.callback(cog, interaction_fw, date_str="３")
        assert "直近3日間" in interaction_fw.followup.send.call_args.kwargs["content"]

        # 4桁 "0217" → parse_date で単日 2026-02-17
        interaction_mmdd = _make_interaction()
        mock_run_sync_single = AsyncMock(side_effect=[{"score": 82, "day": "2026-02-17"}, None])
        with (
            patch("cogs.health.get_jst_today", return_value=date(2026, 2, 23)),
            patch("bot_utils.get_jst_today", return_value=date(2026, 2, 23)),
            patch("cogs.health.get_oura_client", return_value=oura),
            patch("cogs.health.run_sync", new=mock_run_sync_single),
        ):
            await cog.sleep_command.callback(cog, interaction_mmdd, date_str="0217")
        assert mock_run_sync_single.await_args_list[0].args == (oura.get_sleep, date(2026, 2, 17))

    @pytest.mark.parametrize(
        "mode,expected_oura,expected_send",
        [
            ("normal", 1, 1),
            ("forbidden", 1, 1),
            ("not_found", 1, 1),
            ("transient", MAX_GOAL_SEND_ATTEMPTS_PER_DAY, MAX_GOAL_SEND_ATTEMPTS_PER_DAY),
            ("channel_none", 0, 0),
            ("mark_oserror", 1, 1),
        ],
    )
    async def test_g1_scheduler_60_tick_matrix(self, mode, expected_oura, expected_send, caplog):
        caplog.set_level(logging.WARNING)
        bot = MagicMock(spec=commands.Bot)
        channel = AsyncMock()
        if mode == "forbidden":
            channel.send = AsyncMock(side_effect=_make_discord_http_error(discord.Forbidden, 403))
        elif mode == "not_found":
            channel.send = AsyncMock(side_effect=_make_discord_http_error(discord.NotFound, 404))
        elif mode == "transient":
            channel.send = AsyncMock(side_effect=RuntimeError("transient gateway error"))
        else:
            channel.send = AsyncMock()

        bot.get_channel = MagicMock(return_value=None if mode == "channel_none" else channel)
        cog = SchedulerCog(bot)

        state = {"achieved": False}
        oura_calls = 0

        def fake_get_goal():
            return {"enabled": True, "achieved_today": state["achieved"], "channel_id": 888}

        def fake_mark(achieved: bool, check_date: str | None = None):
            if mode == "mark_oserror":
                raise OSError("disk full")
            state["achieved"] = achieved

        async def fake_run_sync(func, *args, **kwargs):
            nonlocal oura_calls
            oura_calls += 1
            return {"steps": 12000}

        mock_settings = MagicMock()
        mock_settings.get_bedtime_reminder.return_value = {"enabled": False}
        mock_settings.get_goal_notification.side_effect = fake_get_goal
        mock_settings.get_steps_goal.return_value = 8000
        mock_settings.mark_goal_achieved.side_effect = fake_mark

        with (
            patch("cogs.scheduler.settings", mock_settings),
            patch("cogs.scheduler.get_jst_now", return_value=datetime(2026, 2, 23, 15, 0, tzinfo=JST)),
            patch("cogs.scheduler.get_jst_today", return_value=date(2026, 2, 23)),
            patch("cogs.scheduler.get_oura_client", return_value=MagicMock()),
            patch("cogs.scheduler.run_sync", side_effect=fake_run_sync),
        ):
            for _ in range(60):
                await cog.scheduler_loop.coro(cog)

        assert (oura_calls, channel.send.call_count) == (expected_oura, expected_send)
        assert all(record.exc_info is None for record in caplog.records)

        if mode == "forbidden":
            assert "status=403" in caplog.text
        if mode == "not_found":
            assert "status=404" in caplog.text

        # transient の日次カウンタは翌日 JST ロールオーバーでリセットされる
        if mode == "transient":
            channel.send = AsyncMock()
            with (
                patch("cogs.scheduler.settings", mock_settings),
                patch("cogs.scheduler.get_jst_now", return_value=datetime(2026, 2, 24, 9, 0, tzinfo=JST)),
                patch("cogs.scheduler.get_jst_today", return_value=date(2026, 2, 24)),
                patch("cogs.scheduler.get_oura_client", return_value=MagicMock()),
                patch("cogs.scheduler.run_sync", side_effect=fake_run_sync),
            ):
                await cog.scheduler_loop.coro(cog)
            assert channel.send.call_count == 1

    async def test_s5_oura_failure_does_not_exhaust_goal_send_budget(self):
        bot = MagicMock(spec=commands.Bot)
        channel = AsyncMock()
        channel.send = AsyncMock()
        bot.get_channel = MagicMock(return_value=channel)
        cog = SchedulerCog(bot)

        state = {"achieved": False}
        mock_settings = MagicMock()
        mock_settings.get_bedtime_reminder.return_value = {"enabled": False}
        mock_settings.get_goal_notification.side_effect = lambda: {
            "enabled": True,
            "achieved_today": state["achieved"],
            "channel_id": 888,
        }
        mock_settings.get_steps_goal.return_value = 8000
        mock_settings.mark_goal_achieved.side_effect = lambda achieved, _d=None: state.update({"achieved": achieved})

        # Oura API が 4 回失敗したあと 5 回目に復旧しても、当日通知が 1 回送信される
        tick = 0

        async def flaky_oura(func, *args, **kwargs):
            nonlocal tick
            tick += 1
            if tick <= 4:
                raise requests.Timeout("oura temporary outage")
            return {"steps": 12000}

        with (
            patch("cogs.scheduler.settings", mock_settings),
            patch("cogs.scheduler.get_jst_now", return_value=datetime(2026, 2, 23, 15, 0, tzinfo=JST)),
            patch("cogs.scheduler.get_jst_today", return_value=date(2026, 2, 23)),
            patch("cogs.scheduler.get_oura_client", return_value=MagicMock()),
            patch("cogs.scheduler.run_sync", side_effect=flaky_oura),
        ):
            for _ in range(5):
                await cog.scheduler_loop.coro(cog)

        assert channel.send.call_count == 1
        assert state["achieved"] is True


# =============================================================================
# H-10: SettingsCog Direct Unit & Error-Redaction Coverage
# =============================================================================


class TestSettingsCogCommands:
    async def test_goal_command_valid_invalid_and_error_redaction(self, tmp_path, caplog):
        caplog.set_level(logging.WARNING)
        sm = SettingsManager(tmp_path / "settings.json")
        bot = MagicMock(spec=commands.Bot)
        cog = SettingsCog(bot)

        with patch("cogs.settings_cog.settings", sm):
            # 範囲外
            inter_low = _make_interaction()
            await cog.goal_command.callback(cog, inter_low, value=500)
            assert "1,000 〜 100,000" in inter_low.response.send_message.call_args.args[0]

            # 正常更新
            inter_ok = _make_interaction()
            await cog.goal_command.callback(cog, inter_ok, value=12000)
            assert "12,000" in inter_ok.response.send_message.call_args.args[0]
            assert sm.get_steps_goal() == 12000

        # 例外時はトークン・生エラーを漏らさず safe_diagnostic を返す
        inter_err = _make_interaction()
        with patch("cogs.settings_cog.settings") as mock_s:
            mock_s.get_steps_goal.side_effect = RuntimeError(SYNTHETIC_SECRET_TOKEN)
            await cog.goal_command.callback(cog, inter_err, value=10000)
        reply = inter_err.response.send_message.call_args.args[0]
        assert "provider=bot operation=goal error=unexpected" in reply
        assert "SECRET_LEAK_SENTINEL" not in reply
        assert "SECRET_LEAK_SENTINEL" not in caplog.text

    async def test_settings_command_displays_embed(self, tmp_path):
        sm = SettingsManager(tmp_path / "settings.json")
        sm.set_bedtime_reminder(enabled=True, time="23:15", channel_id=123456)
        sm.set_goal_notification(enabled=True, channel_id=789012)
        cog = SettingsCog(MagicMock(spec=commands.Bot))

        inter = _make_interaction()
        with patch("cogs.settings_cog.settings", sm):
            await cog.settings_command.callback(cog, inter)
        embed = inter.response.send_message.call_args.kwargs["embed"]
        assert "現在の設定" in embed.title
        assert len(embed.fields) == 3

    async def test_bedtime_reminder_and_goal_notification_commands(self, tmp_path):
        sm = SettingsManager(tmp_path / "settings.json")
        cog = SettingsCog(MagicMock(spec=commands.Bot))

        with patch("cogs.settings_cog.settings", sm):
            # bedtime_reminder: チャンネルなし
            inter_no_ch = _make_interaction()
            inter_no_ch.channel = None
            await cog.bedtime_reminder_command.callback(cog, inter_no_ch, enabled=True)
            assert "チャンネルを特定できません" in inter_no_ch.response.send_message.call_args.args[0]

            # bedtime_reminder: 不正時刻
            inter_bad_time = _make_interaction()
            await cog.bedtime_reminder_command.callback(cog, inter_bad_time, enabled=True, time_str="99:99")
            assert "HH:MM" in inter_bad_time.response.send_message.call_args.args[0]

            # bedtime_reminder: 正常設定
            inter_br_ok = _make_interaction()
            await cog.bedtime_reminder_command.callback(cog, inter_br_ok, enabled=True, time_str="22:45")
            assert "有効" in inter_br_ok.response.send_message.call_args.args[0]
            assert sm.get_bedtime_reminder()["time"] == "22:45"

            # goal_notification: チャンネルなし
            inter_gn_no_ch = _make_interaction()
            inter_gn_no_ch.channel = None
            await cog.goal_notification_command.callback(cog, inter_gn_no_ch, enabled=True)
            assert "チャンネルを特定できません" in inter_gn_no_ch.response.send_message.call_args.args[0]

            # goal_notification: 有効 → 無効（achieved_today クリア）
            inter_gn_on = _make_interaction()
            await cog.goal_notification_command.callback(cog, inter_gn_on, enabled=True)
            assert sm.get_goal_notification()["enabled"] is True

            sm.mark_goal_achieved(True, "2026-02-23")
            inter_gn_off = _make_interaction()
            await cog.goal_notification_command.callback(cog, inter_gn_off, enabled=False)
            gn_state = sm.get_goal_notification()
            assert gn_state["enabled"] is False
            assert gn_state["achieved_today"] is False

        # setup() 登録確認
        bot = MagicMock(spec=commands.Bot)
        bot.add_cog = AsyncMock()
        await setup_settings_cog(bot)
        bot.add_cog.assert_awaited_once()
