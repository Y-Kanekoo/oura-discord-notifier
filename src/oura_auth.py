"""Oura OAuth トークンの解決と安全な保存。"""

import logging
import math
import os
import subprocess
import sys
import threading
import time

import requests

from diagnostics import OuraAuthError, OuraCredentialsError, suppress_http_debug_logs

TOKEN_URL = "https://api.ouraring.com/oauth/token"
USER_AGENT = "oura-discord-notifier/1.0"
REPOSITORY = "Y-Kanekoo/oura-discord-notifier"
KEYCHAIN_SERVICE = "oura-discord-notifier"
DEFAULT_EXPIRES_IN = 300
DEFAULT_REFRESH_FAILURE_COOLDOWN = 60.0
logger = logging.getLogger(__name__)


def save_github_secret(name: str, value: str, write_token: str) -> bool:
    """gh には値を標準入力だけで渡す。"""
    try:
        result = subprocess.run(
            ["gh", "secret", "set", name, "--repo", REPOSITORY],
            input=value,
            text=True,
            capture_output=True,
            check=False,
            timeout=30,
            env={**os.environ, "GH_TOKEN": write_token},
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


def _keychain_value(name: str) -> str | None:
    if sys.platform != "darwin":
        return None
    try:
        import keyring

        return keyring.get_password(KEYCHAIN_SERVICE, name)
    except Exception:
        logger.warning("Keychain の読み取りに失敗しました")
        return None


def _save_keychain(name: str, value: str) -> bool:
    if sys.platform != "darwin":
        return False
    try:
        import keyring

        keyring.set_password(KEYCHAIN_SERVICE, name, value)
        return True
    except Exception:
        return False


def _parse_expires_in(raw: object) -> int:
    """expires_in を安全に正の整数秒へ変換する（不正時はデフォルト値へフォールバック）。"""
    if raw is None or isinstance(raw, bool):
        logger.warning(
            "Oura OAuth の expires_in が不正なためデフォルト値(%d秒)を使用します",
            DEFAULT_EXPIRES_IN,
        )
        return DEFAULT_EXPIRES_IN
    try:
        if isinstance(raw, int):
            parsed = raw
        elif isinstance(raw, (float, str)):
            as_float = float(raw)
            if not math.isfinite(as_float):
                raise OverflowError("non-finite expires_in")
            parsed = int(as_float)
        else:
            raise TypeError("unsupported expires_in type")
    except (ValueError, TypeError, OverflowError):
        logger.warning(
            "Oura OAuth の expires_in が不正なためデフォルト値(%d秒)を使用します",
            DEFAULT_EXPIRES_IN,
        )
        return DEFAULT_EXPIRES_IN
    if parsed <= 0:
        logger.warning(
            "Oura OAuth の expires_in が0以下のためデフォルト値(%d秒)を使用します",
            DEFAULT_EXPIRES_IN,
        )
        return DEFAULT_EXPIRES_IN
    return parsed


class TokenResolver:
    """1プロセス内で最新のトークンを排他制御付きで保持する。"""

    def __init__(
        self,
        client_id: str | None,
        client_secret: str | None,
        refresh_token: str | None,
        access_token: str | None,
        expires_at: str | None = None,
        write_token: str | None = None,
        refresh_failure_cooldown: float = DEFAULT_REFRESH_FAILURE_COOLDOWN,
    ) -> None:
        self._lock = threading.RLock()
        self.client_id = client_id
        self.client_secret = client_secret
        self.refresh_token = refresh_token
        self.access_token = access_token
        self.write_token = write_token
        self.refresh_failure_cooldown = refresh_failure_cooldown
        self._failed_refresh_token: str | None = None
        self._failed_refresh_at: float | None = None
        try:
            self.expires_at: int | None = int(expires_at) if expires_at else None
        except (ValueError, TypeError):
            self.expires_at = None

    @classmethod
    def from_environment(cls) -> "TokenResolver":
        def token_value(name: str) -> str | None:
            if not os.environ.get("GITHUB_ACTIONS"):
                stored = _keychain_value(name)
                if stored:
                    return stored
            return os.environ.get(name)

        return cls(
            token_value("OURA_CLIENT_ID"),
            token_value("OURA_CLIENT_SECRET"),
            token_value("OURA_REFRESH_TOKEN"),
            token_value("OURA_ACCESS_TOKEN"),
            token_value("OURA_ACCESS_TOKEN_EXPIRES_AT"),
            os.environ.get("SECRETS_WRITE_TOKEN"),
        )

    @property
    def oauth_ready(self) -> bool:
        return bool(self.client_id and self.client_secret and self.refresh_token)

    def resolve(self) -> str:
        with self._lock:
            if self.oauth_ready:
                if self.access_token and self.expires_at and time.time() < self.expires_at - 60:
                    return self.access_token
                return self.refresh()
            if self.access_token:
                return self.access_token
            raise OuraCredentialsError("Oura 認証情報が設定されていません")

    def refresh_for_401(self, failed_access_token: str) -> str:
        """401 応答時のリフレッシュ（他スレッドで更新済みなら POST を省略する）。"""
        with self._lock:
            if self.access_token and self.access_token != failed_access_token:
                return self.access_token
            return self.refresh()

    def refresh(self) -> str:
        with self._lock:
            if not self.oauth_ready:
                raise OuraCredentialsError("Oura OAuth 認証情報が揃っていません")
            if (
                self._failed_refresh_token is not None
                and self._failed_refresh_token == self.refresh_token
                and self._failed_refresh_at is not None
                and (time.monotonic() - self._failed_refresh_at) < self.refresh_failure_cooldown
            ):
                raise OuraAuthError("Oura OAuth の更新に失敗しました。再認可が必要な可能性があります")

            suppress_http_debug_logs()
            try:
                response = requests.post(
                    TOKEN_URL,
                    data={
                        "grant_type": "refresh_token",
                        "refresh_token": self.refresh_token,
                        "client_id": self.client_id,
                        "client_secret": self.client_secret,
                    },
                    headers={"User-Agent": USER_AGENT},
                    timeout=10,
                )
                response.raise_for_status()
                payload = response.json()
                if not isinstance(payload, dict):
                    raise ValueError
                access_token = payload["access_token"]
                refresh_token = payload["refresh_token"]
                if (
                    not isinstance(access_token, str)
                    or not access_token
                    or not isinstance(refresh_token, str)
                    or not refresh_token
                ):
                    raise ValueError
            except (requests.RequestException, KeyError, TypeError, ValueError):
                self._failed_refresh_token = self.refresh_token
                self._failed_refresh_at = time.monotonic()
                raise OuraAuthError("Oura OAuth の更新に失敗しました。再認可が必要な可能性があります") from None

            # 単回使用リフレッシュトークンは発行済みのため、expires_in 不正でも破棄しない
            expires_in = _parse_expires_in(payload.get("expires_in"))
            expires_at = int(time.time()) + expires_in

            # メモリを先に更新し、その後に永続化する（永続化失敗でも今回の実行は継続）
            self.access_token = access_token
            self.refresh_token = refresh_token
            self.expires_at = expires_at
            self._failed_refresh_token = None
            self._failed_refresh_at = None

            self._persist(access_token, refresh_token, expires_at)
            return access_token

    def _persist(self, access_token: str, refresh_token: str, expires_at: int) -> None:
        values = {
            "OURA_REFRESH_TOKEN": refresh_token,
            "OURA_ACCESS_TOKEN": access_token,
            "OURA_ACCESS_TOKEN_EXPIRES_AT": str(expires_at),
        }
        if os.environ.get("GITHUB_ACTIONS"):
            if not self.write_token:
                logger.warning("SECRETS_WRITE_TOKEN がないため次回 refresh 後は再認可が必要です")
                return
            for name, value in values.items():
                if not save_github_secret(name, value, self.write_token):
                    logger.warning("GitHub Secret %s の更新に失敗しました。次回は再認可が必要な可能性があります", name)
            return
        if sys.platform == "darwin":
            for name, value in values.items():
                if not _save_keychain(name, value):
                    logger.warning("Keychain %s の更新に失敗しました", name)
        else:
            logger.warning("更新した Oura トークンを永続化できませんでした。次回は再認可が必要です")
