"""模型与 URL 解析单测。"""

from __future__ import annotations

import pytest

from app.models import (
    ScrapeConfig,
    ScrapeMeta,
    ScrapeResult,
    Tweet,
    canonical_status_url,
    parse_tweet_url,
)


@pytest.mark.parametrize(
    "url,expected",
    [
        ("https://x.com/user/status/1234567890", "1234567890"),
        ("https://twitter.com/user/status/1234567890", "1234567890"),
        ("https://mobile.twitter.com/user/status/1234567890", "1234567890"),
        ("https://www.x.com/user/status/1234567890", "1234567890"),
        ("https://x.com/user/status/1234567890?s=20&t=abc", "1234567890"),
        ("https://x.com/user/status/1234567890/", "1234567890"),
        ("https://x.com/user/status/1234567890#comments", "1234567890"),
        ("http://x.com/i/web/status/1234567890", "1234567890"),
        ("x.com/user/status/1234567890", "1234567890"),
        ("https://x.com/user/statuses/1234567890", "1234567890"),
        ("1234567890", "1234567890"),
    ],
)
def test_parse_tweet_url(url, expected):
    assert parse_tweet_url(url) == expected


@pytest.mark.parametrize(
    "url",
    [
        "",
        "   ",
        "https://x.com/user",
        "https://x.com/i/bookmarks",
        "not a url at all",
    ],
)
def test_parse_tweet_url_invalid(url):
    with pytest.raises(ValueError):
        parse_tweet_url(url)


def test_canonical_status_url():
    assert canonical_status_url("123", "bob") == "https://x.com/bob/status/123"
    assert canonical_status_url("123") == "https://x.com/i/status/123"


def test_tweet_sort_key():
    tweet = Tweet(id="42", created_at_iso="2026-01-01T00:00:00Z")
    assert tweet.sort_key() == ("2026-01-01T00:00:00Z", 42)


def test_scrape_config_defaults():
    cfg = ScrapeConfig(url="https://x.com/u/status/1")
    assert cfg.strategy == "smart"
    assert cfg.max_depth == 2
    assert cfg.max_tweets == 500
    assert cfg.multi_ranking is True
    assert cfg.include_spam is False
    assert cfg.ranking_modes() == ["Relevance", "Recency"]

    cfg.multi_ranking = False
    assert cfg.ranking_modes() == ["Relevance"]


def test_scrape_result_roundtrip():
    result = ScrapeResult(
        meta=ScrapeMeta(root_id="1", total_tweets=1),
        root=Tweet(id="1", url="https://x.com/i/status/1"),
    )
    dumped = result.model_dump_json()
    assert '"root_id":"1"' in dumped
    restored = ScrapeResult.model_validate_json(dumped)
    assert restored.root.id == "1"
