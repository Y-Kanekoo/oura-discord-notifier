"""CodeRabbit のレビュー設定を検証する。"""

from pathlib import Path

import pytest
import yaml


def _check_review_profile(source: str) -> None:
    config = yaml.safe_load(source)
    assert isinstance(config, dict), "CodeRabbit の設定はマッピングで指定してください"
    reviews = config.get("reviews", {})
    assert isinstance(reviews, dict), "reviews はマッピングで指定してください"
    assert "profile" not in reviews or reviews["profile"] in ("quiet", "chill", "assertive"), (
        "reviews.profile は省略するか、quiet、chill、assertive のいずれかを指定してください"
    )


def test_repository_review_profile() -> None:
    config_path = Path(__file__).resolve().parents[1] / ".coderabbit.yaml"
    _check_review_profile(config_path.read_text(encoding="utf-8"))


@pytest.mark.parametrize(
    "source",
    ["{}", "reviews: {}", "reviews: {profile: quiet}", "reviews: {profile: chill}", "reviews: {profile: assertive}"],
)
def test_allowed_review_profile(source: str) -> None:
    _check_review_profile(source)


@pytest.mark.parametrize("value", ["default", "unknown", "null", "true", "[chill]"])
def test_invalid_review_profile(value: str) -> None:
    with pytest.raises(AssertionError, match=r"reviews\.profile"):
        _check_review_profile(f"reviews: {{profile: {value}}}")
