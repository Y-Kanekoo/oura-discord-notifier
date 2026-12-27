"""テスト共通フィクスチャ"""

import sys
from contextlib import contextmanager
from pathlib import Path

# src/ をPythonパスに追加
sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

import pytest


@pytest.fixture
def sample_sleep_data():
    """サンプル睡眠データ"""
    return {
        "score": 82,
        "day": "2026-02-17",
        "contributors": {
            "deep_sleep": 80,
            "efficiency": 85,
            "latency": 90,
            "rem_sleep": 78,
            "restfulness": 75,
            "timing": 88,
            "total_sleep": 82,
        },
    }


@pytest.fixture
def sample_sleep_details():
    """サンプル睡眠詳細データ"""
    return {
        "bedtime_start": "2026-02-16T23:30:00+09:00",
        "bedtime_end": "2026-02-17T07:00:00+09:00",
        "total_sleep_duration": 25200,  # 7時間
        "deep_sleep_duration": 5400,  # 1.5時間
        "rem_sleep_duration": 7200,  # 2時間
        "light_sleep_duration": 12600,  # 3.5時間
        "lowest_heart_rate": 52,
        "average_hrv": 45.3,
        "time_in_bed": 27000,  # 7.5時間
        "type": "long_sleep",
        "day": "2026-02-17",
    }


@pytest.fixture
def sample_readiness_data():
    """サンプルReadinessデータ"""
    return {
        "score": 78,
        "day": "2026-02-17",
        "contributors": {
            "recovery_index": 80,
            "resting_heart_rate": 75,
            "hrv_balance": 82,
        },
    }


@pytest.fixture
def sample_activity_data():
    """サンプル活動データ"""
    return {
        "score": 85,
        "day": "2026-02-17",
        "steps": 9500,
        "active_calories": 350,
        "total_calories": 2200,
    }


# HTTP stub をすり抜ける通信が例外として握りつぶされても teardown で失敗させる.
_NETWORK_ATTEMPTS = []
_ALLOWED_LOOPBACK_PORTS: set[int] = set()


def _is_allowed_loopback(event, args) -> bool:
    if not _ALLOWED_LOOPBACK_PORTS:
        return False
    if event == "socket.connect" and len(args) >= 2:
        address = args[1]
        return (
            isinstance(address, tuple)
            and len(address) >= 2
            and address[0] == "127.0.0.1"
            and address[1] in _ALLOWED_LOOPBACK_PORTS
        )
    if event == "socket.getaddrinfo" and len(args) >= 2:
        host, port = args[0], args[1]
        if host != "127.0.0.1":
            return False
        try:
            return int(port) in _ALLOWED_LOOPBACK_PORTS
        except (TypeError, ValueError):
            return False
    return False


@contextmanager
def allow_loopback_port(port: int):
    """ローカル偽サーバー向けの 127.0.0.1:<port> 通信だけを明示的に許可する."""
    _ALLOWED_LOOPBACK_PORTS.add(port)
    try:
        yield
    finally:
        _ALLOWED_LOOPBACK_PORTS.discard(port)


def _deny_network(event, args):
    if event in {"socket.connect", "socket.getaddrinfo", "socket.gethostbyname", "socket.sendto"}:
        if _is_allowed_loopback(event, args):
            return
        _NETWORK_ATTEMPTS.append(event)
        raise RuntimeError("offline test attempted network")


sys.addaudithook(_deny_network)


@pytest.fixture
def loopback_port_guard():
    """ローカル偽サーバー向けの 127.0.0.1:<port> 通信だけを許可するコンテキストマネージャを返す."""
    return allow_loopback_port


@pytest.fixture
def network_attempt_log():
    """監査フックが記録したネットワーク遮断履歴を返す（遮断検証テスト用）."""
    return _NETWORK_ATTEMPTS


@pytest.fixture(autouse=True)
def no_provider_network():
    before = len(_NETWORK_ATTEMPTS)
    yield
    assert len(_NETWORK_ATTEMPTS) == before, "unexpected network attempt"
