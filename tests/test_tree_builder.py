"""回复树重建器离线单测。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.models import Tweet
from app.parser import parse_tweet_detail
from app.tree_builder import build_tree, merge_tweets, select_root_id

FIXTURES = Path(__file__).parent / "fixtures"
ROOT_ID = "1000000000000000001"


def make_tweet(
    tid: str,
    *,
    parent: str | None = None,
    text: str = "",
    created: str = "2026-01-01T00:00:00Z",
    screen_name: str = "user",
) -> Tweet:
    return Tweet(
        id=tid,
        conversation_id=ROOT_ID,
        in_reply_to_id=parent,
        created_at_iso=created,
        created_at_raw=created,
        url=f"https://x.com/{screen_name}/status/{tid}",
        text=text,
        author={"id": "1", "name": screen_name, "screen_name": screen_name},
    )


def walk_all(node: Tweet):
    """深度优先遍历节点及其全部子节点。"""
    yield node
    for child in node.replies:
        yield from walk_all(child)


@pytest.fixture()
def fixture_tweets():
    payload = json.loads((FIXTURES / "sample_tweet_detail.json").read_text(encoding="utf-8"))
    return parse_tweet_detail(payload).tweets


# ---------------------------------------------------------------------------
# 祖先分离
# ---------------------------------------------------------------------------

def test_ancestors_are_separated(fixture_tweets):
    result = build_tree(fixture_tweets, ROOT_ID)
    assert [t.id for t in result.ancestors] == ["9999999999999999999"]
    assert result.root.id == ROOT_ID
    # 祖先不会混进回复树
    all_reply_ids = set()
    stack = list(result.root.replies)
    while stack:
        node = stack.pop()
        all_reply_ids.add(node.id)
        stack.extend(node.replies)
    assert "9999999999999999999" not in all_reply_ids


def test_ancestors_sorted_earliest_first():
    root = make_tweet("3", parent="2", created="2026-01-03T00:00:00Z")
    mid = make_tweet("2", parent="1", created="2026-01-02T00:00:00Z")
    top = make_tweet("1", created="2026-01-01T00:00:00Z")
    result = build_tree([root, mid, top], "3")
    assert [t.id for t in result.ancestors] == ["1", "2"]


# ---------------------------------------------------------------------------
# 回复挂载
# ---------------------------------------------------------------------------

def test_nested_replies_are_mounted(fixture_tweets):
    result = build_tree(fixture_tweets, ROOT_ID)
    root = result.root
    assert [r.id for r in root.replies] == ["1000000000000000002", "1000000000000000008"]

    second = root.replies[0]
    assert [r.id for r in second.replies] == ["1000000000000000003"]
    third = second.replies[0]
    assert [r.id for r in third.replies] == ["1000000000000000004"]


def test_module_and_lazy_replies_mounted(fixture_tweets):
    result = build_tree(fixture_tweets, ROOT_ID)
    module_reply = next(r for r in result.root.replies if r.id == "1000000000000000008")
    assert [r.id for r in module_reply.replies] == ["1000000000000000009"]


def test_depth_is_computed(fixture_tweets):
    result = build_tree(fixture_tweets, ROOT_ID)
    assert result.root.depth == 0
    first = result.root.replies[0]
    assert first.depth == 1
    assert first.replies[0].depth == 2
    assert first.replies[0].replies[0].depth == 3


def test_orphan_replies_are_collected(fixture_tweets):
    result = build_tree(fixture_tweets, ROOT_ID)
    assert [t.id for t in result.orphan_replies] == ["1000000000000000006"]
    orphan = result.orphan_replies[0]
    # 孤儿之间的父子关系在 orphan_replies 内部保留
    assert [r.id for r in orphan.replies] == ["1000000000000000007"]
    assert result.meta.orphan_count == 1


def test_orphan_forest_with_multiple_roots():
    tweets = [
        make_tweet("1"),
        make_tweet("2", parent="missing-1"),
        make_tweet("3", parent="missing-2"),
        make_tweet("4", parent="2"),
        make_tweet("5", parent="4"),
    ]
    result = build_tree(tweets, "1")
    assert [t.id for t in result.orphan_replies] == ["2", "3"]
    orphan_two = next(t for t in result.orphan_replies if t.id == "2")
    assert [r.id for r in orphan_two.replies] == ["4"]
    assert [r.id for r in orphan_two.replies[0].replies] == ["5"]


def test_reply_to_ancestor_becomes_top_level_reply():
    tweets = [
        make_tweet("1"),
        make_tweet("2", parent="1"),
        make_tweet("3", parent="2"),
        make_tweet("4", parent="1"),
    ]
    result = build_tree(tweets, "2")
    # "1" 是 "2" 的祖先；"4" 回复祖先 → 挂入 root.replies 顶层
    assert [t.id for t in result.ancestors] == ["1"]
    assert [r.id for r in result.root.replies] == ["3", "4"]
    assert result.orphan_replies == []


# ---------------------------------------------------------------------------
# 环防御
# ---------------------------------------------------------------------------

def test_cycle_reference_does_not_loop_forever():
    # "2" 的父节点是 "3"，"3" 的父节点是 "2" —— 互相引用形成环
    tweets = [
        make_tweet("1"),
        make_tweet("2", parent="3"),
        make_tweet("3", parent="2"),
    ]
    result = build_tree(tweets, "1")
    assert result.root.id == "1"

    seen = set()
    for node in walk_all(result.root):
        assert node.id not in seen, "同一个节点不应出现两次"
        seen.add(node.id)

    # 环上的节点不能丢失：必须出现在孤儿森林中（彼此保持嵌套关系）
    orphan_ids = set()
    for orphan in result.orphan_replies:
        orphan_ids.update(node.id for node in walk_all(orphan))
    assert {"2", "3"} <= orphan_ids


def test_cycle_members_are_not_dropped():
    tweets = [
        make_tweet("1"),
        make_tweet("2", parent="1"),
        make_tweet("3", parent="4"),
        make_tweet("4", parent="3"),
    ]
    result = build_tree(tweets, "1")
    assert [r.id for r in result.root.replies] == ["2"]
    orphan_ids = set()
    for orphan in result.orphan_replies:
        orphan_ids.update(node.id for node in walk_all(orphan))
    assert {"3", "4"} <= orphan_ids


def test_self_referencing_tweet_does_not_hang():
    tweets = [make_tweet("1"), make_tweet("2", parent="2")]
    result = build_tree(tweets, "1")
    assert result.root.id == "1"
    assert result.root.replies == []
    # 指向自身的节点作为孤儿保留，且不会无限递归
    assert [t.id for t in result.orphan_replies] == ["2"]
    assert result.orphan_replies[0].replies == []


# ---------------------------------------------------------------------------
# 去重与排序
# ---------------------------------------------------------------------------

def test_dedup_keeps_longer_text():
    short = make_tweet("1", text="短")
    long = make_tweet("1", text="这是一个更长的正文内容")
    merged = merge_tweets([short, long])
    assert len(merged) == 1
    assert merged["1"].text == "这是一个更长的正文内容"


def test_dedup_keeps_more_complete_fields():
    rich = make_tweet("1", text="正文", screen_name="rich")
    poor = make_tweet("1", text="正文", screen_name="poor")
    rich.author.avatar_url = "https://example.com/a.jpg"
    merged = merge_tweets([poor, rich])
    assert merged["1"].author.screen_name == "rich"


def test_stable_sorting_of_siblings():
    tweets = [
        make_tweet("1"),
        make_tweet("30", parent="1", created="2026-01-02T00:00:00Z"),
        make_tweet("20", parent="1", created="2026-01-02T00:00:00Z"),
        make_tweet("10", parent="1", created="2026-01-01T00:00:00Z"),
    ]
    result = build_tree(tweets, "1")
    # 同一时间按 int(id) 升序
    assert [r.id for r in result.root.replies] == ["10", "20", "30"]


def test_select_root_id_prefers_conversation_match():
    tweets = [
        make_tweet("9", parent="8"),
        make_tweet("8"),
    ]
    merged = merge_tweets(tweets)
    assert select_root_id(merged, "8") == "8"
    assert select_root_id(merged, "") == "8"


# ---------------------------------------------------------------------------
# 元信息
# ---------------------------------------------------------------------------

def test_meta_counts(fixture_tweets):
    result = build_tree(fixture_tweets, ROOT_ID)
    assert result.meta.total_tweets == 9
    assert result.meta.ancestor_count == 1
    assert result.meta.orphan_count == 1
    assert result.meta.reply_count_captured == 7
    assert result.meta.root_id == ROOT_ID


def test_build_tree_with_empty_input():
    result = build_tree([], "123")
    assert result.root.id == "123"
    assert result.meta.total_tweets == 0
    assert result.ancestors == []
    assert result.orphan_replies == []
