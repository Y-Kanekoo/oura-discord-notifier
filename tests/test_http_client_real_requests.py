"""Issue #34: 実 requests / urllib3 を経由したローカルループバック HTTP オフライン結合テスト.

Oura API / Discord Webhook への実通信は一切行わず、127.0.0.1:0 にバインドした
ローカル ThreadingHTTPServer と合成フィクスチャだけで GET / JSON POST /
フォーム POST / リトライ / タイムアウト / 診断ログ秘匿を検証する。
"""

from __future__ import annotations

import json
import logging
import threading
from dataclasses import dataclass, field
from datetime import date
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
from typing import Callable, Optional
from urllib.parse import parse_qs, urlparse

import pytest
import requests

import oura_auth
from discord_client import DiscordClient
from oura_client import OuraClient

SYNTHETIC_OURA_TOKEN = "synthetic_oura_token_for_loopback_test"
SYNTHETIC_ROTATED_TOKEN = "synthetic_oura_rotated_token_test"
SYNTHETIC_WEBHOOK_PATH = "/api/webhooks/000000000000000000/synthetic_loopback_webhook"
SENSITIVE_BODY_SENTINEL = "SENSITIVE_UPSTREAM_BODY_SENTINEL"


@dataclass
class RecordedRequest:
    method: str
    path: str
    query: dict[str, list[str]]
    headers: dict[str, str]
    raw_body: bytes

    @property
    def json_body(self) -> dict:
        return json.loads(self.raw_body.decode("utf-8"))

    @property
    def form_body(self) -> dict[str, list[str]]:
        return parse_qs(self.raw_body.decode("utf-8"))


@dataclass
class FakeHTTPResponse:
    status: int = 200
    body: bytes = b""
    content_type: str = "application/json; charset=utf-8"
    block_event: Optional[threading.Event] = None


@dataclass
class LoopbackServerState:
    port: int
    requests: list[RecordedRequest] = field(default_factory=list)
    responder: Callable[[RecordedRequest], FakeHTTPResponse] = field(
        default=lambda _req: FakeHTTPResponse(status=200, body=b'{"data": []}')
    )
    release_events: list[threading.Event] = field(default_factory=list)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def record(self, req: RecordedRequest) -> None:
        with self._lock:
            self.requests.append(req)

    def create_blocking_event(self) -> threading.Event:
        event = threading.Event()
        self.release_events.append(event)
        return event


class _OfflineLoopbackHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def server_bind(self) -> None:
        # 既定の HTTPServer.server_bind は socket.getfqdn を呼ぶため、TCPServer.server_bind のみ実行する。
        super(HTTPServer, self).server_bind()
        host, port = self.server_address[:2]
        self.server_name = str(host)
        self.server_port = int(port)


@pytest.fixture
def loopback_server(monkeypatch, loopback_port_guard):
    """127.0.0.1 のエフェメラルポートにのみバインドしたローカル HTTP サーバー."""
    for env_var in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(env_var, raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")

    state_holder: list[LoopbackServerState] = []

    class Handler(BaseHTTPRequestHandler):
        def _handle(self) -> None:
            length = int(self.headers.get("Content-Length", "0") or "0")
            raw_body = self.rfile.read(length) if length > 0 else b""
            parsed = urlparse(self.path)
            recorded = RecordedRequest(
                method=self.command,
                path=parsed.path,
                query=parse_qs(parsed.query),
                headers={k.lower(): v for k, v in self.headers.items()},
                raw_body=raw_body,
            )
            state = state_holder[0]
            state.record(recorded)
            reply = state.responder(recorded)
            if reply.block_event is not None:
                reply.block_event.wait(timeout=5.0)
                return

            self.send_response(reply.status)
            if reply.status != 204:
                self.send_header("Content-Type", reply.content_type)
                self.send_header("Content-Length", str(len(reply.body)))
            self.end_headers()
            if reply.body and reply.status != 204:
                self.wfile.write(reply.body)

        def do_GET(self) -> None:  # noqa: N802
            self._handle()

        def do_POST(self) -> None:  # noqa: N802
            self._handle()

        def log_message(self, format: str, *args) -> None:  # noqa: A002
            # テスト出力を汚さないためアクセスログを抑制する。
            return

    server = _OfflineLoopbackHTTPServer(("127.0.0.1", 0), Handler)
    port = int(server.server_address[1])
    state = LoopbackServerState(port=port)
    state_holder.append(state)

    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()

    with loopback_port_guard(port):
        try:
            yield state
        finally:
            for event in state.release_events:
                event.set()
            server.shutdown()
            server.server_close()
            thread.join(timeout=2.0)


def _json_response(payload: dict, status: int = 200) -> FakeHTTPResponse:
    return FakeHTTPResponse(
        status=status,
        body=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        content_type="application/json; charset=utf-8",
    )


class TestOuraClientRealHTTP:
    """実 requests.get / requests.post 経由での OuraClient 結合テスト."""

    def test_oura_get_sleep_sends_bearer_header_query_params_and_parses_json(
        self, loopback_server, monkeypatch, sample_sleep_data
    ):
        monkeypatch.setattr(OuraClient, "BASE_URL", f"{loopback_server.base_url}/v2/usercollection")
        loopback_server.responder = lambda _req: _json_response({"data": [sample_sleep_data]})

        client = OuraClient(SYNTHETIC_OURA_TOKEN, timeout=2.0, max_retries=1)
        result = client.get_sleep(date(2026, 2, 17))

        assert result == sample_sleep_data
        assert len(loopback_server.requests) == 1
        req = loopback_server.requests[0]
        assert req.method == "GET"
        assert req.path == "/v2/usercollection/daily_sleep"
        assert req.query == {"start_date": ["2026-02-17"], "end_date": ["2026-02-17"]}
        assert req.headers["authorization"] == f"Bearer {SYNTHETIC_OURA_TOKEN}"
        assert req.headers["user-agent"] == oura_auth.USER_AGENT

    def test_oura_get_sleep_details_offsets_start_date_over_real_http(
        self, loopback_server, monkeypatch, sample_sleep_details
    ):
        monkeypatch.setattr(OuraClient, "BASE_URL", f"{loopback_server.base_url}/v2/usercollection")
        rest_nap = {"day": "2026-02-17", "type": "rest", "total_sleep_duration": 1800}
        loopback_server.responder = lambda _req: _json_response({"data": [rest_nap, sample_sleep_details]})

        client = OuraClient(SYNTHETIC_OURA_TOKEN, timeout=2.0, max_retries=1)
        result = client.get_sleep_details(date(2026, 2, 17))

        assert result == sample_sleep_details
        req = loopback_server.requests[0]
        assert req.path == "/v2/usercollection/sleep"
        assert req.query == {"start_date": ["2026-02-16"], "end_date": ["2026-02-17"]}

    def test_oura_401_raises_http_error_without_oauth(self, loopback_server, monkeypatch):
        monkeypatch.setattr(OuraClient, "BASE_URL", f"{loopback_server.base_url}/v2/usercollection")
        loopback_server.responder = lambda _req: _json_response({"detail": "unauthorized"}, status=401)

        client = OuraClient(SYNTHETIC_OURA_TOKEN, timeout=2.0, max_retries=2, retry_backoff=0.01)
        with pytest.raises(requests.HTTPError) as exc_info:
            client.get_sleep(date(2026, 2, 17))

        assert exc_info.value.response is not None
        assert exc_info.value.response.status_code == 401
        assert len(loopback_server.requests) == 2

    def test_oura_401_refreshes_oauth_token_over_real_http_post_and_retries(
        self, loopback_server, monkeypatch, sample_sleep_data
    ):
        monkeypatch.setattr(OuraClient, "BASE_URL", f"{loopback_server.base_url}/v2/usercollection")
        monkeypatch.setattr(oura_auth, "TOKEN_URL", f"{loopback_server.base_url}/oauth/token")
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        saved: list[tuple[str, str]] = []
        monkeypatch.setattr(
            oura_auth, "save_github_secret", lambda name, value, _token: saved.append((name, value)) or True
        )

        def responder(req: RecordedRequest) -> FakeHTTPResponse:
            if req.method == "POST" and req.path == "/oauth/token":
                return _json_response(
                    {
                        "access_token": SYNTHETIC_ROTATED_TOKEN,
                        "refresh_token": "synthetic_new_refresh_token",
                        "expires_in": 3600,
                    }
                )
            if req.headers.get("authorization") == f"Bearer {SYNTHETIC_ROTATED_TOKEN}":
                return _json_response({"data": [sample_sleep_data]})
            return _json_response({"detail": "expired"}, status=401)

        loopback_server.responder = responder
        resolver = oura_auth.TokenResolver(
            client_id="synthetic_client_id",
            client_secret="synthetic_client_secret",
            refresh_token="synthetic_old_refresh_token",
            access_token=SYNTHETIC_OURA_TOKEN,
            expires_at="1",
            write_token="synthetic_write_token",
        )
        client = OuraClient(SYNTHETIC_OURA_TOKEN, timeout=2.0, max_retries=2, token_resolver=resolver)
        result = client.get_sleep(date(2026, 2, 17))

        assert result == sample_sleep_data
        assert [r.method for r in loopback_server.requests] == ["GET", "POST", "GET"]
        token_req = loopback_server.requests[1]
        assert token_req.path == "/oauth/token"
        assert "application/x-www-form-urlencoded" in token_req.headers["content-type"]
        assert token_req.form_body == {
            "grant_type": ["refresh_token"],
            "refresh_token": ["synthetic_old_refresh_token"],
            "client_id": ["synthetic_client_id"],
            "client_secret": ["synthetic_client_secret"],
        }
        assert loopback_server.requests[2].headers["authorization"] == f"Bearer {SYNTHETIC_ROTATED_TOKEN}"
        assert ("OURA_ACCESS_TOKEN", SYNTHETIC_ROTATED_TOKEN) in saved

    @pytest.mark.parametrize("status_code", [429, 500])
    def test_oura_retryable_status_recovers_on_second_attempt(
        self, loopback_server, monkeypatch, sample_sleep_data, status_code
    ):
        monkeypatch.setattr(OuraClient, "BASE_URL", f"{loopback_server.base_url}/v2/usercollection")
        responses = iter(
            [
                _json_response({"detail": "temporary"}, status=status_code),
                _json_response({"data": [sample_sleep_data]}, status=200),
            ]
        )
        loopback_server.responder = lambda _req: next(responses)

        client = OuraClient(SYNTHETIC_OURA_TOKEN, timeout=2.0, max_retries=3, retry_backoff=0.01)
        result = client.get_sleep(date(2026, 2, 17))

        assert result == sample_sleep_data
        assert len(loopback_server.requests) == 2

    @pytest.mark.parametrize("status_code", [429, 500])
    def test_oura_retryable_status_exhausted_raises_http_error(self, loopback_server, monkeypatch, status_code):
        monkeypatch.setattr(OuraClient, "BASE_URL", f"{loopback_server.base_url}/v2/usercollection")
        loopback_server.responder = lambda _req: _json_response({"detail": "failed"}, status=status_code)

        client = OuraClient(SYNTHETIC_OURA_TOKEN, timeout=2.0, max_retries=2, retry_backoff=0.01)
        with pytest.raises(requests.HTTPError) as exc_info:
            client.get_sleep(date(2026, 2, 17))

        assert exc_info.value.response is not None
        assert exc_info.value.response.status_code == status_code
        assert len(loopback_server.requests) == 2

    def test_oura_timeout_raises_read_timeout(self, loopback_server, monkeypatch):
        monkeypatch.setattr(OuraClient, "BASE_URL", f"{loopback_server.base_url}/v2/usercollection")
        gate = loopback_server.create_blocking_event()
        loopback_server.responder = lambda _req: FakeHTTPResponse(block_event=gate)

        client = OuraClient(SYNTHETIC_OURA_TOKEN, timeout=0.1, max_retries=1, retry_backoff=0.01)
        with pytest.raises(requests.ReadTimeout):
            client.get_sleep(date(2026, 2, 17))

        assert len(loopback_server.requests) == 1

    def test_oura_malformed_json_raises_json_decode_error(self, loopback_server, monkeypatch):
        monkeypatch.setattr(OuraClient, "BASE_URL", f"{loopback_server.base_url}/v2/usercollection")
        loopback_server.responder = lambda _req: FakeHTTPResponse(status=200, body=b"{not-valid-json")

        client = OuraClient(SYNTHETIC_OURA_TOKEN, timeout=2.0, max_retries=1, retry_backoff=0.01)
        with pytest.raises(requests.exceptions.JSONDecodeError):
            client.get_sleep(date(2026, 2, 17))

    def test_oura_daily_stress_failure_returns_none_with_safe_diagnostic(self, loopback_server, monkeypatch, caplog):
        caplog.set_level(logging.WARNING)
        monkeypatch.setattr(OuraClient, "BASE_URL", f"{loopback_server.base_url}/v2/usercollection")
        loopback_server.responder = lambda _req: FakeHTTPResponse(
            status=500, body=f'{{"detail": "{SENSITIVE_BODY_SENTINEL}"}}'.encode("utf-8")
        )

        client = OuraClient(SYNTHETIC_OURA_TOKEN, timeout=2.0, max_retries=1, retry_backoff=0.01)
        assert client.get_daily_stress(date(2026, 2, 17)) is None
        assert "provider=oura" in caplog.text
        assert "status=500" in caplog.text
        assert SYNTHETIC_OURA_TOKEN not in caplog.text
        assert SENSITIVE_BODY_SENTINEL not in caplog.text


class TestDiscordClientRealHTTP:
    """実 requests.post 経由での DiscordClient 結合テスト."""

    def test_discord_send_message_204_sends_utf8_json_payload(self, loopback_server):
        loopback_server.responder = lambda _req: FakeHTTPResponse(status=204)
        client = DiscordClient(f"{loopback_server.base_url}{SYNTHETIC_WEBHOOK_PATH}", timeout=2.0, max_retries=1)

        ok = client.send_message("合成テスト通知: 睡眠スコア 82", avatar_url="https://example.invalid/avatar.png")

        assert ok is True
        assert len(loopback_server.requests) == 1
        req = loopback_server.requests[0]
        assert req.method == "POST"
        assert req.path == SYNTHETIC_WEBHOOK_PATH
        assert req.headers["content-type"].startswith("application/json")
        assert req.json_body == {
            "content": "合成テスト通知: 睡眠スコア 82",
            "username": "Oura Ring Bot",
            "avatar_url": "https://example.invalid/avatar.png",
        }

    def test_discord_send_embed_and_chunked_health_report_204(self, loopback_server):
        loopback_server.responder = lambda _req: FakeHTTPResponse(status=204)
        client = DiscordClient(f"{loopback_server.base_url}{SYNTHETIC_WEBHOOK_PATH}", timeout=2.0, max_retries=1)

        assert (
            client.send_embed(
                title="睡眠サマリー",
                description="合成データ",
                color=0x9B59B6,
                fields=[{"name": "スコア", "value": "82", "inline": True}],
                footer="offline-test",
            )
            is True
        )

        sections = [{"title": f"セクション{i}", "description": f"値{i}"} for i in range(11)]
        assert client.send_health_report("朝レポート", sections) is True

        assert len(loopback_server.requests) == 3
        embed_payload = loopback_server.requests[0].json_body
        assert embed_payload["embeds"][0]["footer"] == {"text": "offline-test"}
        chunk1 = loopback_server.requests[1].json_body
        chunk2 = loopback_server.requests[2].json_body
        assert chunk1["content"] == "朝レポート"
        assert len(chunk1["embeds"]) == 10
        assert "content" not in chunk2
        assert len(chunk2["embeds"]) == 1

    def test_discord_200_ok_response_parsed_and_strict_204_contract_preserved(self, loopback_server, caplog):
        caplog.set_level(logging.WARNING)
        loopback_server.responder = lambda _req: _json_response({"id": "synthetic_msg_1"}, status=200)
        client = DiscordClient(f"{loopback_server.base_url}{SYNTHETIC_WEBHOOK_PATH}", timeout=2.0, max_retries=1)

        raw_response = client._post({"content": "wait-true-check"})
        assert raw_response is not None
        assert raw_response.status_code == 200
        assert raw_response.json() == {"id": "synthetic_msg_1"}

        # send_message は Discord Webhook の 204 No Content 契約のみ True を返す。
        assert client.send_message("strict-204-check") is False
        assert "status=200" in caplog.text

    @pytest.mark.parametrize("status_code", [400, 401, 404])
    def test_discord_4xx_does_not_retry_and_hides_response_body(self, loopback_server, caplog, status_code):
        caplog.set_level(logging.WARNING)
        loopback_server.responder = lambda _req: _json_response(
            {"message": SENSITIVE_BODY_SENTINEL}, status=status_code
        )
        client = DiscordClient(
            f"{loopback_server.base_url}{SYNTHETIC_WEBHOOK_PATH}", timeout=2.0, max_retries=3, retry_backoff=0.01
        )

        assert client.send_message("4xx-test") is False
        assert len(loopback_server.requests) == 1
        assert f"status={status_code}" in caplog.text
        assert SENSITIVE_BODY_SENTINEL not in caplog.text
        assert SYNTHETIC_WEBHOOK_PATH not in caplog.text

    def test_discord_429_retries_with_retry_after_and_succeeds(self, loopback_server):
        responses = iter(
            [
                _json_response({"retry_after": 0.01, "message": "rate limited"}, status=429),
                FakeHTTPResponse(status=204),
            ]
        )
        loopback_server.responder = lambda _req: next(responses)
        client = DiscordClient(
            f"{loopback_server.base_url}{SYNTHETIC_WEBHOOK_PATH}", timeout=2.0, max_retries=3, retry_backoff=0.01
        )

        assert client.send_message("rate-limit-recovery") is True
        assert len(loopback_server.requests) == 2

    def test_discord_5xx_retries_and_recovers(self, loopback_server):
        responses = iter([FakeHTTPResponse(status=503, body=b"unavailable"), FakeHTTPResponse(status=204)])
        loopback_server.responder = lambda _req: next(responses)
        client = DiscordClient(
            f"{loopback_server.base_url}{SYNTHETIC_WEBHOOK_PATH}", timeout=2.0, max_retries=3, retry_backoff=0.01
        )

        assert client.send_message("503-recovery") is True
        assert len(loopback_server.requests) == 2

    def test_discord_500_exhausted_returns_false_without_leaking_body(self, loopback_server, caplog):
        caplog.set_level(logging.WARNING)
        loopback_server.responder = lambda _req: FakeHTTPResponse(
            status=500, body=SENSITIVE_BODY_SENTINEL.encode("utf-8")
        )
        client = DiscordClient(
            f"{loopback_server.base_url}{SYNTHETIC_WEBHOOK_PATH}", timeout=2.0, max_retries=2, retry_backoff=0.01
        )

        assert client.send_message("500-exhausted") is False
        assert len(loopback_server.requests) == 2
        assert "status=500" in caplog.text
        assert SENSITIVE_BODY_SENTINEL not in caplog.text
        assert SYNTHETIC_WEBHOOK_PATH not in caplog.text

    def test_discord_timeout_returns_false_without_leaking_url(self, loopback_server, caplog):
        caplog.set_level(logging.WARNING)
        gate = loopback_server.create_blocking_event()
        loopback_server.responder = lambda _req: FakeHTTPResponse(block_event=gate)
        client = DiscordClient(
            f"{loopback_server.base_url}{SYNTHETIC_WEBHOOK_PATH}", timeout=0.1, max_retries=1, retry_backoff=0.01
        )

        assert client.send_message("timeout-test") is False
        assert len(loopback_server.requests) == 1
        assert "error=timeout" in caplog.text
        assert SYNTHETIC_WEBHOOK_PATH not in caplog.text


def test_external_hosts_remain_blocked_even_while_loopback_server_active(loopback_server, network_attempt_log):
    """ループバック許可中でも外部ホストへの実通信は監査フックで遮断されることを確認する."""
    before = len(network_attempt_log)
    with pytest.raises(RuntimeError, match="offline test attempted network"):
        requests.get("https://api.ouraring.com/v2/usercollection/daily_sleep", timeout=1.0)
    assert len(network_attempt_log) > before
    # 意図的に誘発した遮断記録だけを差し戻し、no_provider_network の後検証を維持する。
    del network_attempt_log[before:]
