"""导出器离线单测。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.exporter import (
    MAX_VISUAL_DEPTH,
    export_json,
    export_markdown,
    export_mermaid,
    save_result,
)
from app.models import ScrapeMeta, Tweet
from app.parser import parse_tweet_detail
from app.tree_builder import build_tree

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


@pytest.fixture()
def result():
    payload = json.loads((FIXTURES / "sample_tweet_detail.json").read_text(encoding="utf-8"))
    tweets = parse_tweet_detail(payload).tweets
    meta = ScrapeMeta(
        source_url="https://x.com/rootuser/status/1000000000000000001",
        scraped_at="2026-12-11T13:30:00Z",
        engine_used="graphql_bfs",
        ranking_modes=["Relevance", "Recency"],
        max_depth=2,
        stop_reason="exhausted",
    )
    return build_tree(tweets, ROOT_ID, meta=meta)


# ---------------------------------------------------------------------------
# JSON
# ---------------------------------------------------------------------------

def test_json_export_structure(result):
    data = json.loads(export_json(result))
    assert set(data.keys()) == {"meta", "ancestors", "root", "orphan_replies"}
    assert data["meta"]["root_id"] == ROOT_ID
    assert data["meta"]["engine_used"] == "graphql_bfs"
    assert data["meta"]["total_tweets"] == 9
    assert data["root"]["id"] == ROOT_ID
    assert data["root"]["replies"][0]["id"] == "1000000000000000002"
    assert data["root"]["replies"][0]["replies"][0]["id"] == "1000000000000000003"
    assert data["ancestors"][0]["id"] == "9999999999999999999"
    assert data["orphan_replies"][0]["id"] == "1000000000000000006"


def test_json_export_is_utf8_readable(result):
    text = export_json(result)
    assert "主帖正文" in text
    assert "\\u" not in text


# ---------------------------------------------------------------------------
# Markdown
# ---------------------------------------------------------------------------

def test_markdown_meta_block(result):
    md = export_markdown(result)
    assert "# X 帖子与回复树导出" in md
    assert "https://x.com/rootuser/status/1000000000000000001" in md
    assert "2026-12-11T13:30:00Z" in md
    assert "graphql_bfs" in md
    assert "Relevance, Recency" in md
    assert "exhausted" in md


def test_markdown_contains_ids_times_and_text(result):
    md = export_markdown(result)
    assert "1000000000000000001" in md
    assert "2026-12-10T08:15:30Z" in md
    assert "主帖正文 https://example.com/real-article" in md
    assert "@rootuser" in md


def test_markdown_contains_media_and_quoted_links(result):
    md = export_markdown(result)
    assert "https://pbs.twimg.com/media/photo.jpg" in md
    assert "https://video.twimg.com/high.mp4" in md
    assert "https://pbs.twimg.com/media/thumb.jpg" in md
    assert "https://example.com/real-article" in md


def test_markdown_has_ancestors_section(result):
    md = export_markdown(result)
    assert "## 上文（主帖之前的对话）" in md
    assert "这是主帖之前的上文内容" in md


def test_markdown_has_orphan_section(result):
    md = export_markdown(result)
    assert "## 未关联到父节点的回复（父评论可能已删除或不可见）" in md
    assert "8888888888888888888" in md


def test_markdown_has_reply_section(result):
    md = export_markdown(result)
    assert "## 回复结构" in md
    assert "## 主帖" in md


def test_markdown_indentation_reflects_depth(result):
    md = export_markdown(result)
    lines = md.splitlines()
    # 根的直属回复缩进 2 空格
    assert any(line.startswith("  - **") for line in lines)
    # 二级回复缩进 4 空格
    assert any(line.startswith("    - **") for line in lines)


def test_markdown_media_is_indented_under_its_tweet(result):
    """媒体行必须挂在所属推文下面，而不是与推文同级。"""
    md = export_markdown(result)
    lines = md.splitlines()
    photo_index = next(i for i, line in enumerate(lines) if "@photouser" in line)
    media_index = next(i for i, line in enumerate(lines) if "- 媒体:" in line)
    # 媒体属于 photouser（二级回复，列表项缩进 4 => 内容缩进 6）
    assert media_index > photo_index
    assert lines[media_index].startswith("      - 媒体:")
    assert lines[media_index + 1].startswith("        - [图片]")


def test_markdown_quoted_tweet_is_indented_under_its_tweet(result):
    md = export_markdown(result)
    lines = md.splitlines()
    quote_index = next(i for i, line in enumerate(lines) if "- 引用推文:" in line)
    # 引用块属于 orphan（二级缩进层级）=> 内容缩进 4
    assert lines[quote_index].startswith("    - 引用推文:")
    assert lines[quote_index + 1].startswith("      - 时间:")


def test_markdown_multiline_body_is_aligned():
    tweets = [
        make_tweet("1"),
        make_tweet("2", parent="1", text="第一行\n第二行\n第三行"),
    ]
    md = export_markdown(build_tree(tweets, "1"))
    lines = md.splitlines()
    idx = next(i for i, line in enumerate(lines) if "第一行" in line)
    assert lines[idx].startswith("    第一行")
    assert lines[idx + 1].startswith("    第二行")
    assert lines[idx + 2].startswith("    第三行")


def test_markdown_depth_is_capped_and_has_parent_hint():
    tweets = [make_tweet("1")]
    for index in range(2, 13):
        tweets.append(
            make_tweet(
                str(index),
                parent=str(index - 1),
                text=f"第 {index} 层回复",
                screen_name=f"u{index}",
            )
        )
    md = export_markdown(build_tree(tweets, "1"))

    item_lines = [line for line in md.splitlines() if line.lstrip().startswith("- **")]
    max_indent = max(len(line) - len(line.lstrip()) for line in item_lines)
    assert max_indent == MAX_VISUAL_DEPTH * 2

    # 深度超过上限（depth > 6）时附带父节点提示
    # 节点 "8" 的深度是 7，父节点是 "7"；节点 "12" 的深度是 11，父节点是 "11"
    assert "↳ 回复 @u7 (#7)" in md
    assert "↳ 回复 @u11 (#11)" in md
    # 深度未超限（节点 "7" 的深度是 6）时不出现提示
    assert "↳ 回复 @u6" not in md


def test_markdown_escapes_author_name():
    tweets = [make_tweet("1")]
    tricky = make_tweet("2", parent="1")
    tricky.author.name = "A | B `c`"
    tweets.append(tricky)
    md = export_markdown(build_tree(tweets, "1"))
    assert "A \\| B \\`c\\`" in md


def test_markdown_preserves_body_text_verbatim():
    tweets = [make_tweet("1"), make_tweet("2", parent="1", text="a | b `c`")]
    md = export_markdown(build_tree(tweets, "1"))
    assert "a | b `c`" in md


# ---------------------------------------------------------------------------
# Mermaid / 落盘
# ---------------------------------------------------------------------------

def test_mermaid_export(result):
    mermaid = export_mermaid(result)
    assert mermaid.startswith("```mermaid")
    assert "graph TD" in mermaid
    assert "t1000000000000000001" in mermaid


def test_save_result_writes_both_files(result, tmp_path):
    json_path, md_path = save_result(result, tmp_path)
    assert json_path.exists() and md_path.exists()
    assert json_path.suffix == ".json"
    assert md_path.suffix == ".md"
    assert json_path.name.startswith(ROOT_ID)

    data = json.loads(json_path.read_text(encoding="utf-8"))
    assert data["root"]["id"] == ROOT_ID
    assert "## 回复结构" in md_path.read_text(encoding="utf-8")
