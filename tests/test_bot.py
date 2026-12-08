"""Discord Bot のエントリーポイントのユニットテスト"""

import logging
from unittest.mock import AsyncMock, MagicMock, call

import pytest
from discord.ext import commands

import bot


@pytest.fixture
def mock_bot(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    instance = MagicMock(spec=commands.Bot)
    monkeypatch.setattr(bot, "bot", instance)
    return instance


def test_create_bot_enables_message_content_intent() -> None:
    instance = bot.create_bot()

    assert instance.command_prefix == "!"
    assert instance.intents.message_content is True


async def test_on_ready_logs_synced_command_count(mock_bot: MagicMock, caplog: pytest.LogCaptureFixture) -> None:
    sync = AsyncMock(return_value=[object(), object()])
    mock_bot.tree.sync = sync

    with caplog.at_level(logging.INFO, logger=bot.__name__):
        await bot.on_ready()

    sync.assert_awaited_once_with()
    assert (bot.__name__, logging.INFO, "スラッシュコマンド 2 個を同期しました") in caplog.record_tuples


async def test_on_ready_logs_sync_error(mock_bot: MagicMock, caplog: pytest.LogCaptureFixture) -> None:
    sync = AsyncMock(side_effect=RuntimeError("同期失敗のテスト"))
    mock_bot.tree.sync = sync

    with caplog.at_level(logging.ERROR, logger=bot.__name__):
        await bot.on_ready()

    sync.assert_awaited_once_with()
    assert (bot.__name__, logging.ERROR, "コマンド同期エラー: 同期失敗のテスト") in caplog.record_tuples


async def test_load_extensions_loads_all_cogs(mock_bot: MagicMock) -> None:
    await bot.load_extensions()

    assert mock_bot.load_extension.await_args_list == [call(extension) for extension in bot.COG_EXTENSIONS]


async def test_load_extensions_attempts_remaining_cogs_after_failure(mock_bot: MagicMock) -> None:
    failed_extension, *remaining_extensions = bot.COG_EXTENSIONS
    failure = RuntimeError("Cog 読み込み失敗のテスト")
    mock_bot.load_extension.side_effect = [failure] + [None] * len(remaining_extensions)

    with pytest.raises(RuntimeError) as exc_info:
        await bot.load_extensions()

    assert failed_extension in str(exc_info.value)
    assert mock_bot.load_extension.await_args_list == [call(extension) for extension in bot.COG_EXTENSIONS]


def test_main_exits_when_token_is_missing(monkeypatch: pytest.MonkeyPatch, mock_bot: MagicMock) -> None:
    monkeypatch.delenv("DISCORD_BOT_TOKEN", raising=False)
    load_extensions = AsyncMock()
    monkeypatch.setattr(bot, "load_extensions", load_extensions)

    with pytest.raises(SystemExit) as exc_info:
        bot.main()

    assert exc_info.value.code == 1
    load_extensions.assert_not_called()
    mock_bot.start.assert_not_called()


def test_main_loads_extensions_and_starts_bot(monkeypatch: pytest.MonkeyPatch, mock_bot: MagicMock) -> None:
    token = "dummy-token-for-tests"
    monkeypatch.setenv("DISCORD_BOT_TOKEN", token)
    load_extensions = AsyncMock()
    mock_bot.attach_mock(load_extensions, "load_extensions")
    monkeypatch.setattr(bot, "load_extensions", load_extensions)

    bot.main()

    load_extensions.assert_awaited_once_with()
    mock_bot.start.assert_awaited_once_with(token)
    mock_bot.assert_has_calls([call.load_extensions(), call.start(token)])
