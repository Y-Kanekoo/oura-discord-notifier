"""グラフ生成モジュール - matplotlib (OO API) を使用"""

import io
import os
import platform
from datetime import datetime
from pathlib import Path
from typing import Literal, Optional

if "MPLCONFIGDIR" not in os.environ:
    config_dir = Path(__file__).parent.parent / "data" / ".matplotlib"
    try:
        config_dir.mkdir(parents=True, exist_ok=True)
        os.environ["MPLCONFIGDIR"] = str(config_dir)
    except OSError:
        pass

import matplotlib  # noqa: E402
import matplotlib.dates as mdates  # noqa: E402
from matplotlib.axes import Axes  # noqa: E402
from matplotlib.backends.backend_agg import FigureCanvasAgg  # noqa: E402
from matplotlib.figure import Figure  # noqa: E402
from matplotlib.ticker import FuncFormatter  # noqa: E402

# クロスプラットフォーム対応の日付フォーマッター（%-mはWindows非互換）
_DATE_FORMATTER = FuncFormatter(lambda x, _: f"{mdates.num2date(x).month}/{mdates.num2date(x).day}")
_STEPS_FORMATTER = FuncFormatter(lambda x, _: f"{int(x):,}")


def _get_japanese_font_families() -> list[str]:
    """OSに応じた日本語フォントファミリーのリストを返す"""
    system = platform.system()
    if system == "Darwin":
        return ["Hiragino Sans", "Hiragino Kaku Gothic ProN", "sans-serif"]
    elif system == "Linux":
        return ["Noto Sans CJK JP", "IPAGothic", "sans-serif"]
    elif system == "Windows":
        return ["Yu Gothic", "MS Gothic", "Meiryo", "sans-serif"]
    return ["sans-serif"]


# 日本語フォント設定（クロスプラットフォーム対応）
matplotlib.rcParams["font.family"] = _get_japanese_font_families()
matplotlib.rcParams["axes.unicode_minus"] = False

# Discordダークテーマの配色定数
_BG_COLOR = "#2C2F33"
_LEGEND_BG = "#23272A"


def _parse_date_num(raw_date: object) -> Optional[float]:
    """ISO 日付文字列を matplotlib の日付数値へ変換する（不正値は None）"""
    if not isinstance(raw_date, str) or not raw_date:
        return None
    try:
        return float(mdates.date2num(datetime.fromisoformat(raw_date)))
    except ValueError:
        return None


def _setup_chart_style(fig: Figure, *axes: Axes) -> None:
    """Discordダークテーマ用のスタイルを設定"""
    fig.patch.set_facecolor(_BG_COLOR)
    for ax in axes:
        ax.set_facecolor(_BG_COLOR)
        ax.tick_params(colors="white")
        for spine in ax.spines.values():
            spine.set_color("white")


def _configure_date_xaxis(ax: Axes, date_nums: list[float], divisor: int, *, rotate: bool = True) -> None:
    """日付X軸の範囲・目盛り間隔・ラベル書式を重複なしで設定する"""
    if not date_nums:
        ax.set_xticks([])
        return
    min_x = min(date_nums)
    max_x = max(date_nums)
    span_days = max(1, int(round(max_x - min_x)) + 1)
    ax.set_xlim(min_x - 0.5, max_x + 0.5)
    ax.xaxis.set_major_formatter(_DATE_FORMATTER)
    ax.xaxis.set_major_locator(mdates.DayLocator(interval=max(1, span_days // divisor)))
    if rotate:
        ax.tick_params(axis="x", labelrotation=45)


def _add_legend_if_any(ax: Axes, *, loc: Literal["upper left", "upper right"], fontsize: Optional[int] = None) -> None:
    """凡例ラベル付きハンドルが存在する場合のみ legend を描画する"""
    handles, _ = ax.get_legend_handles_labels()
    if not handles:
        return
    if fontsize is not None:
        ax.legend(loc=loc, facecolor=_LEGEND_BG, edgecolor="white", labelcolor="white", fontsize=fontsize)
    else:
        ax.legend(loc=loc, facecolor=_LEGEND_BG, edgecolor="white", labelcolor="white")


def _save_chart(fig: Figure) -> io.BytesIO:
    """グラフをPNGバイトストリームとして保存し、Figure を確実に解放する"""
    try:
        FigureCanvasAgg(fig)
        fig.tight_layout()
        buf = io.BytesIO()
        fig.savefig(buf, format="png", dpi=150, facecolor=fig.get_facecolor())
        buf.seek(0)
        return buf
    finally:
        fig.clear()


def generate_score_chart(
    daily_data: list[dict],
    title: str = "スコア推移",
    show_sleep: bool = True,
    show_readiness: bool = True,
    show_activity: bool = True,
) -> io.BytesIO:
    """
    スコア推移グラフを生成

    Args:
        daily_data: 日別データのリスト（date, sleep_score, readiness_score, activity_score）
        title: グラフタイトル
        show_sleep: 睡眠スコアを表示するか
        show_readiness: Readinessスコアを表示するか
        show_activity: 活動スコアを表示するか

    Returns:
        PNG画像のバイトストリーム
    """
    date_nums: list[float] = []
    sleep_scores: list[Optional[float]] = []
    readiness_scores: list[Optional[float]] = []
    activity_scores: list[Optional[float]] = []

    for day in daily_data:
        if not isinstance(day, dict):
            continue
        date_num = _parse_date_num(day.get("date"))
        if date_num is None:
            continue
        date_nums.append(date_num)
        sleep_scores.append(day.get("sleep_score"))
        readiness_scores.append(day.get("readiness_score"))
        activity_scores.append(day.get("activity_score"))

    fig = Figure(figsize=(12, 6))
    try:
        ax = fig.subplots()
        _setup_chart_style(fig, ax)

        # 各スコアをプロット
        if show_sleep:
            valid_dates = [d for d, s in zip(date_nums, sleep_scores) if s is not None]
            valid_scores = [s for s in sleep_scores if s is not None]
            if valid_scores:
                ax.plot(valid_dates, valid_scores, "o-", color="#9B59B6", label="睡眠", linewidth=2, markersize=4)

        if show_readiness:
            valid_dates = [d for d, s in zip(date_nums, readiness_scores) if s is not None]
            valid_scores = [s for s in readiness_scores if s is not None]
            if valid_scores:
                ax.plot(valid_dates, valid_scores, "s-", color="#3498DB", label="Readiness", linewidth=2, markersize=4)

        if show_activity:
            valid_dates = [d for d, s in zip(date_nums, activity_scores) if s is not None]
            valid_scores = [s for s in activity_scores if s is not None]
            if valid_scores:
                ax.plot(valid_dates, valid_scores, "^-", color="#2ECC71", label="活動", linewidth=2, markersize=4)

        # 基準線
        ax.axhline(y=85, color="#27AE60", linestyle="--", alpha=0.5, linewidth=1)
        ax.axhline(y=70, color="#F39C12", linestyle="--", alpha=0.5, linewidth=1)

        # 軸の設定
        ax.set_ylim(40, 100)
        ax.set_ylabel("スコア", color="white", fontsize=12)
        ax.set_xlabel("日付", color="white", fontsize=12)
        ax.set_title(title, color="white", fontsize=14, fontweight="bold")

        # 目盛りの設定
        _configure_date_xaxis(ax, date_nums, divisor=10)

        # グリッド
        ax.grid(True, alpha=0.3, color="white")

        # 凡例
        _add_legend_if_any(ax, loc="upper left")

        return _save_chart(fig)
    except Exception:
        fig.clear()
        raise


def generate_steps_chart(
    daily_data: list[dict],
    goal: int = 8000,
    title: str = "歩数推移",
) -> io.BytesIO:
    """
    歩数推移グラフを生成

    Args:
        daily_data: 日別データのリスト（date, steps）
        goal: 歩数目標
        title: グラフタイトル

    Returns:
        PNG画像のバイトストリーム
    """
    date_nums: list[float] = []
    steps_list: list[Optional[float]] = []

    for day in daily_data:
        if not isinstance(day, dict):
            continue
        date_num = _parse_date_num(day.get("date"))
        if date_num is None:
            continue
        date_nums.append(date_num)
        steps_list.append(day.get("steps"))

    fig = Figure(figsize=(12, 6))
    try:
        ax = fig.subplots()
        _setup_chart_style(fig, ax)

        # 有効なデータのみ抽出
        valid_dates = [d for d, s in zip(date_nums, steps_list) if s is not None]
        valid_steps = [s for s in steps_list if s is not None]

        if valid_steps:
            # 目標達成/未達成で色分け
            colors = ["#2ECC71" if s >= goal else "#E74C3C" for s in valid_steps]
            ax.bar(valid_dates, valid_steps, color=colors, alpha=0.8, width=0.8)

            # 目標ライン
            ax.axhline(y=goal, color="#F39C12", linestyle="--", linewidth=2, label=f"目標: {goal:,}歩")

        # 軸の設定（上限は最小 1.0 を保証して特異軸警告を防止）
        max_steps = max(valid_steps) if valid_steps else float(goal)
        ax.set_ylim(0, max(max_steps * 1.1, goal * 1.2, 1.0))
        ax.set_ylabel("歩数", color="white", fontsize=12)
        ax.set_xlabel("日付", color="white", fontsize=12)
        ax.set_title(title, color="white", fontsize=14, fontweight="bold")

        # 目盛りの設定
        _configure_date_xaxis(ax, date_nums, divisor=10)

        # Y軸のフォーマット（カンマ区切り）
        ax.yaxis.set_major_formatter(_STEPS_FORMATTER)

        # グリッド
        ax.grid(True, alpha=0.3, color="white", axis="y")

        # 凡例
        _add_legend_if_any(ax, loc="upper right")

        return _save_chart(fig)
    except Exception:
        fig.clear()
        raise


def generate_combined_chart(
    daily_data: list[dict],
    goal: int = 8000,
    title: str = "月間サマリー",
) -> io.BytesIO:
    """
    スコアと歩数を組み合わせたグラフを生成

    Args:
        daily_data: 日別データのリスト
        goal: 歩数目標
        title: グラフタイトル

    Returns:
        PNG画像のバイトストリーム
    """
    date_nums: list[float] = []
    sleep_scores: list[Optional[float]] = []
    readiness_scores: list[Optional[float]] = []
    steps_list: list[Optional[float]] = []

    for day in daily_data:
        if not isinstance(day, dict):
            continue
        date_num = _parse_date_num(day.get("date"))
        if date_num is None:
            continue
        date_nums.append(date_num)
        sleep_scores.append(day.get("sleep_score"))
        readiness_scores.append(day.get("readiness_score"))
        steps_list.append(day.get("steps"))

    fig = Figure(figsize=(12, 8))
    try:
        ax1, ax2 = fig.subplots(2, 1, height_ratios=[1, 1])
        _setup_chart_style(fig, ax1, ax2)

        # === 上段: スコア推移 ===
        valid_dates = [d for d, s in zip(date_nums, sleep_scores) if s is not None]
        valid_scores = [s for s in sleep_scores if s is not None]
        if valid_scores:
            ax1.plot(valid_dates, valid_scores, "o-", color="#9B59B6", label="睡眠", linewidth=2, markersize=3)

        valid_dates = [d for d, s in zip(date_nums, readiness_scores) if s is not None]
        valid_scores = [s for s in readiness_scores if s is not None]
        if valid_scores:
            ax1.plot(valid_dates, valid_scores, "s-", color="#3498DB", label="Readiness", linewidth=2, markersize=3)

        ax1.axhline(y=85, color="#27AE60", linestyle="--", alpha=0.5, linewidth=1)
        ax1.axhline(y=70, color="#F39C12", linestyle="--", alpha=0.5, linewidth=1)
        ax1.set_ylim(40, 100)
        ax1.set_ylabel("スコア", color="white", fontsize=10)
        ax1.set_title(title, color="white", fontsize=14, fontweight="bold")
        _configure_date_xaxis(ax1, date_nums, divisor=8, rotate=False)
        ax1.grid(True, alpha=0.3, color="white")
        _add_legend_if_any(ax1, loc="upper left", fontsize=9)

        # === 下段: 歩数推移 ===
        valid_dates = [d for d, s in zip(date_nums, steps_list) if s is not None]
        valid_steps = [s for s in steps_list if s is not None]

        if valid_steps:
            colors = ["#2ECC71" if s >= goal else "#E74C3C" for s in valid_steps]
            ax2.bar(valid_dates, valid_steps, color=colors, alpha=0.8, width=0.8)
            ax2.axhline(y=goal, color="#F39C12", linestyle="--", linewidth=2, label=f"目標: {goal:,}歩")

        max_steps = max(valid_steps) if valid_steps else float(goal)
        ax2.set_ylim(0, max(max_steps * 1.1, goal * 1.2, 1.0))
        ax2.set_ylabel("歩数", color="white", fontsize=10)
        ax2.set_xlabel("日付", color="white", fontsize=10)
        _configure_date_xaxis(ax2, date_nums, divisor=8, rotate=True)
        ax2.yaxis.set_major_formatter(_STEPS_FORMATTER)
        ax2.grid(True, alpha=0.3, color="white", axis="y")
        _add_legend_if_any(ax2, loc="upper right", fontsize=9)

        return _save_chart(fig)
    except Exception:
        fig.clear()
        raise
