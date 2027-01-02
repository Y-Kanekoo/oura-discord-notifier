"""設定管理モジュール - JSON永続化"""

import json
import os
import shutil
import stat
import tempfile
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo

JST = ZoneInfo("Asia/Tokyo")

# 設定ファイルパス
SETTINGS_FILE = Path(__file__).parent.parent / "data" / "settings.json"

# デフォルト設定
DEFAULT_SETTINGS = {
    "steps_goal": 8000,
    "notification_enabled": True,
    "updated_at": None,
    # リマインダー設定
    "bedtime_reminder_enabled": False,
    "bedtime_reminder_time": "22:30",  # HH:MM 形式
    "bedtime_reminder_channel_id": None,
    # 目標達成通知設定
    "goal_notification_enabled": False,
    "goal_notification_channel_id": None,
    "goal_achieved_today": False,  # 今日達成済みフラグ
    "last_goal_check_date": None,
}


class SettingsManager:
    """設定の読み書きをスレッドセーフかつ原子的に管理"""

    def __init__(self, file_path: Path = SETTINGS_FILE):
        self.file_path = file_path
        self._cache: dict[str, Any] | None = None
        self._lock = threading.RLock()
        self._corrupt_pending_backup = False
        self._ensure_file()

    def _target_path(self) -> Path:
        """シンボリックリンクを維持するため実体パスを解決して返す"""
        return self.file_path.resolve()

    def _is_target_corrupt(self, target: Path) -> bool:
        """実体ファイルが破損・非UTF-8・非dict JSON かを判定する"""
        if not target.exists():
            return False
        try:
            with open(target, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            return not isinstance(loaded, dict)
        except (json.JSONDecodeError, UnicodeDecodeError):
            return True
        except OSError:
            return False

    def _ensure_file(self) -> None:
        """設定ファイルの存在確認・初期化"""
        with self._lock:
            target = self._target_path()
            if not self.file_path.parent.exists():
                self.file_path.parent.mkdir(parents=True, exist_ok=True)
            if not target.parent.exists():
                target.parent.mkdir(parents=True, exist_ok=True)
            if not target.exists():
                self._save(DEFAULT_SETTINGS.copy())

    def _load(self) -> dict[str, Any]:
        """設定を読み込み（キャッシュがあればディスクI/Oをスキップ）"""
        with self._lock:
            if self._cache is not None:
                return self._cache.copy()
            target = self._target_path()
            try:
                with open(target, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
            except (json.JSONDecodeError, FileNotFoundError, UnicodeDecodeError):
                if target.exists():
                    self._corrupt_pending_backup = True
                return DEFAULT_SETTINGS.copy()
            if not isinstance(loaded, dict):
                self._corrupt_pending_backup = True
                return DEFAULT_SETTINGS.copy()
            self._cache = loaded
            return self._cache.copy()

    def _save(self, data: dict[str, Any]) -> None:
        """設定を原子的に保存（破損ファイル退避・パーミッション維持・fsync・replace）"""
        with self._lock:
            target = self._target_path()
            if not target.parent.exists():
                target.parent.mkdir(parents=True, exist_ok=True)

            # 既存ファイルが破損・非dict の場合は上書き前に生バイト列を .corrupt へ退避
            if self._corrupt_pending_backup or (self._cache is None and self._is_target_corrupt(target)):
                if target.exists():
                    backup_path = target.with_name(f"{target.name}.corrupt")
                    shutil.copy2(target, backup_path)
                self._corrupt_pending_backup = False

            mode = 0o600
            if target.exists():
                mode = stat.S_IMODE(target.stat().st_mode)

            to_write = data.copy()
            to_write["updated_at"] = datetime.now(JST).isoformat()

            tmp_path: Optional[Path] = None
            replaced = False
            try:
                with tempfile.NamedTemporaryFile(
                    mode="w",
                    encoding="utf-8",
                    dir=target.parent,
                    prefix=f".{target.name}.",
                    suffix=".tmp",
                    delete=False,
                ) as tmp_file:
                    tmp_path = Path(tmp_file.name)
                    json.dump(to_write, tmp_file, ensure_ascii=False, indent=2)
                    tmp_file.flush()
                    os.fsync(tmp_file.fileno())

                os.chmod(tmp_path, mode)
                os.replace(tmp_path, target)
                replaced = True
                self._cache = to_write.copy()
            finally:
                if tmp_path is not None and not replaced:
                    try:
                        tmp_path.unlink()
                    except OSError:
                        pass

    def get(self, key: str, default: Any = None) -> Any:
        """設定値を取得"""
        with self._lock:
            data = self._load()
            return data.get(key, default)

    def set(self, key: str, value: Any) -> None:
        """設定値を保存"""
        with self._lock:
            data = self._load()
            data[key] = value
            self._save(data)

    def get_steps_goal(self) -> int:
        """歩数目標を取得"""
        return self.get("steps_goal", DEFAULT_SETTINGS["steps_goal"])

    def set_steps_goal(self, value: int) -> None:
        """歩数目標を設定"""
        self.set("steps_goal", value)

    def get_all(self) -> dict[str, Any]:
        """全設定を取得"""
        with self._lock:
            return self._load()

    def reset(self) -> None:
        """設定をリセット"""
        with self._lock:
            self._save(DEFAULT_SETTINGS.copy())

    # リマインダー関連
    def get_bedtime_reminder(self) -> dict[str, Any]:
        """就寝リマインダー設定を取得"""
        with self._lock:
            data = self._load()
            return {
                "enabled": data.get("bedtime_reminder_enabled", False),
                "time": data.get("bedtime_reminder_time", "22:30"),
                "channel_id": data.get("bedtime_reminder_channel_id"),
            }

    def set_bedtime_reminder(
        self,
        enabled: bool,
        time: Optional[str] = None,
        channel_id: Optional[int] = None,
    ) -> None:
        """就寝リマインダー設定を保存"""
        with self._lock:
            data = self._load()
            data["bedtime_reminder_enabled"] = enabled
            if time:
                data["bedtime_reminder_time"] = time
            if channel_id:
                data["bedtime_reminder_channel_id"] = channel_id
            self._save(data)

    # 目標達成通知関連
    def get_goal_notification(self) -> dict[str, Any]:
        """目標達成通知設定を取得"""
        with self._lock:
            data = self._load()
            return {
                "enabled": data.get("goal_notification_enabled", False),
                "channel_id": data.get("goal_notification_channel_id"),
                "achieved_today": data.get("goal_achieved_today", False),
                "last_check_date": data.get("last_goal_check_date"),
            }

    def set_goal_notification(self, enabled: bool, channel_id: Optional[int] = None) -> None:
        """目標達成通知設定を保存"""
        with self._lock:
            data = self._load()
            data["goal_notification_enabled"] = enabled
            if channel_id:
                data["goal_notification_channel_id"] = channel_id
            self._save(data)

    def mark_goal_achieved(self, achieved: bool, check_date: Optional[str] = None) -> None:
        """目標達成状態を更新"""
        with self._lock:
            data = self._load()
            data["goal_achieved_today"] = achieved
            if check_date:
                data["last_goal_check_date"] = check_date
            self._save(data)

    def reset_daily_flags(self, current_date: str) -> None:
        """日付が変わったらフラグをリセット"""
        with self._lock:
            data = self._load()
            if data.get("last_goal_check_date") != current_date:
                data["goal_achieved_today"] = False
                data["last_goal_check_date"] = current_date
                self._save(data)
