"""导出器：树状 JSON 与缩进式 Markdown（可选 Mermaid）。"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from .models import ScrapeResult, Tweet

__all__ = [
    "MAX_VISUAL_DEPTH",
    "export_json",
    "export_markdown",
    "export_mermaid",
    "save_result",
    "result_filename_stem",
]

#: Markdown 渲染的最大可视深度，超过后不再继续缩进
MAX_VISUAL_DEPTH = 6

#: 每层缩进空格数
INDENT_UNIT = 2


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------

def _indent(depth: int) -> str:
    """按深度生成缩进字符串（深度超过上限时钳制）。"""
    return " " * (INDENT_UNIT * max(0, min(depth, MAX_VISUAL_DEPTH)))


def _escape_inline(text: str) -> str:
    """转义会破坏 Markdown 行内结构的字符。"""
    if not text:
        return ""
    return text.replace("\\", "\\\\").replace("|", "\\|").replace("`", "\\`")


def _text_block(text: str, indent: str) -> list[str]:
    """把正文拆成多行，并对齐到当前列表项缩进。"""
    if not text:
        return []
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    body_indent = indent + " " * INDENT_UNIT
    return [body_indent + line.rstrip() for line in lines]


def _timestamp(tweet: Tweet) -> str:
    return tweet.created_at_iso or tweet.created_at_raw or ""


def _author_line(tweet: Tweet) -> str:
    handle = f"@{tweet.author.screen_name}" if tweet.author.screen_name else "@unknown"
    name = _escape_inline(tweet.author.name)
    if name and name != handle.lstrip("@"):
        return f"**{name}** {handle}"
    return f"**{handle}**"


# ---------------------------------------------------------------------------
# JSON
# ---------------------------------------------------------------------------

def export_json(result: ScrapeResult) -> str:
    """导出树状嵌套 JSON 字符串。"""
    return result.model_dump_json(indent=2, ensure_ascii=False)


# ---------------------------------------------------------------------------
# Markdown
# ---------------------------------------------------------------------------

def _render_media_lines(tweet: Tweet, indent: str) -> list[str]:
    """媒体行。``indent`` 为该块的基础缩进。"""
    lines: list[str] = []
    if not tweet.media:
        return lines
    lines.append(f"{indent}- 媒体:")
    for item in tweet.media:
        label = "图片" if item.type == "photo" else ("动图" if item.type == "animated_gif" else "视频")
        parts = [f"[{label}]({item.url})"]
        if item.thumbnail_url:
            parts.append(f"[缩略图]({item.thumbnail_url})")
        lines.append(f"{indent}  - {' · '.join(parts)}")
    return lines


def _render_quoted_lines(tweet: Tweet, indent: str) -> list[str]:
    """引用推文块。``indent`` 为该块的基础缩进。"""
    quoted = tweet.quoted_tweet
    if quoted is None:
        return []
    inner = indent + " " * INDENT_UNIT
    handle = f"@{quoted.author_screen_name}" if quoted.author_screen_name else "@unknown"
    title = _escape_inline(quoted.author_name)
    header = f"**{title}** {handle}" if title and title != handle.lstrip("@") else f"**{handle}**"
    lines = [f"{indent}- 引用推文: {header} · `{quoted.id}`"]
    if quoted.created_at_iso:
        lines.append(f"{inner}- 时间: {quoted.created_at_iso}")
    lines.extend(_text_block(quoted.text, indent))
    if quoted.url:
        lines.append(f"{inner}- 链接: {quoted.url}")
    return lines


def _render_metrics(tweet: Tweet, indent: str) -> list[str]:
    metrics = tweet.metrics
    return [
        f"{indent}- 统计: 回复 {metrics.reply_count} · 转发 {metrics.retweet_count} · "
        f"喜欢 {metrics.like_count} · 引用 {metrics.quote_count} · 浏览 {metrics.view_count}"
    ]


def _render_reply_item(tweet: Tweet, depth: int, parent: Tweet | None) -> list[str]:
    """渲染单条回复（列表项 + 正文 + 媒体 + 引用）。"""
    indent = _indent(depth)
    body_indent = indent + " " * INDENT_UNIT
    lines: list[str] = []
    header = (
        f"{indent}- {_author_line(tweet)} · `{tweet.id}` · "
        f"{_timestamp(tweet)}"
    )
    lines.append(header)

    # 深度超限时附加父节点提示
    if depth > MAX_VISUAL_DEPTH:
        parent_handle = ""
        parent_id = ""
        if parent is not None:
            parent_handle = parent.author.screen_name
            parent_id = parent.id
        else:
            parent_handle = tweet.in_reply_to_screen_name or ""
            parent_id = tweet.in_reply_to_id or ""
        if parent_handle or parent_id:
            note = f"↳ 回复 @{parent_handle}" if parent_handle else "↳ 回复"
            if parent_id:
                note += f" (#{parent_id})"
            lines.append(f"{body_indent}{note}")

    if tweet.in_reply_to_id and (parent is None or tweet.in_reply_to_id != parent.id):
        lines.append(f"{body_indent}- in_reply_to_id: `{tweet.in_reply_to_id}`")

    lines.extend(_text_block(tweet.text, indent))
    lines.extend(_render_media_lines(tweet, body_indent))
    lines.extend(_render_quoted_lines(tweet, body_indent))
    return lines


def _render_children(tweet: Tweet, depth: int) -> list[str]:
    lines: list[str] = []
    for child in tweet.replies:
        lines.extend(_render_reply_item(child, depth, tweet))
        lines.extend(_render_children(child, depth + 1))
    return lines


def export_markdown(result: ScrapeResult) -> str:
    """导出缩进式 Markdown 文本。"""
    meta = result.meta
    root = result.root
    lines: list[str] = []

    # --- 元信息 -----------------------------------------------------------
    lines.append("# X 帖子与回复树导出")
    lines.append("")
    lines.append(f"- **原帖链接**: {meta.source_url or root.url}")
    lines.append(f"- **抓取时间**: {meta.scraped_at}")
    lines.append(f"- **抓取模式**: {meta.engine_used or 'unknown'}")
    if meta.ranking_modes:
        lines.append(f"- **排序模式**: {', '.join(meta.ranking_modes)}")
    lines.append(f"- **最大深度**: {meta.max_depth}")
    lines.append(f"- **推文总数**: {meta.total_tweets}")
    lines.append(f"- **抓取回复数**: {meta.reply_count_captured}")
    lines.append(f"- **上文条数**: {meta.ancestor_count}")
    lines.append(f"- **缺失父节点数**: {meta.orphan_count}")
    lines.append(f"- **不可用推文数**: {meta.unavailable_count}")
    lines.append(f"- **是否截断**: {'是' if meta.truncated else '否'}")
    lines.append(f"- **停止原因**: {meta.stop_reason or 'unknown'}")
    lines.append("")

    # --- 上文 -------------------------------------------------------------
    if result.ancestors:
        lines.append("## 上文（主帖之前的对话）")
        lines.append("")
        for index, ancestor in enumerate(result.ancestors, start=1):
            lines.extend(_render_reply_item(ancestor, index, None))
        lines.append("")

    # --- 主帖 -------------------------------------------------------------
    lines.append("## 主帖")
    lines.append("")
    lines.append(f"- **作者**: {root.author.name or '未知'} (@{root.author.screen_name or 'unknown'})")
    lines.append(f"- **ID**: `{root.id}`")
    lines.append(f"- **发布时间**: {root.created_at_iso or '未知'}")
    if root.created_at_raw:
        lines.append(f"- **原始时间**: {root.created_at_raw}")
    lines.append(f"- **链接**: {root.url}")
    lines.append(f"- **正文**:")
    lines.append("")
    if root.text:
        lines.extend(_text_block(root.text, ""))
    else:
        lines.append("  （无正文）")
    lines.append("")
    lines.extend(_render_media_lines(root, "  "))
    lines.extend(_render_quoted_lines(root, "  "))
    lines.extend(_render_metrics(root, "  "))
    lines.append("")

    # --- 回复结构 ---------------------------------------------------------
    lines.append("## 回复结构")
    lines.append("")
    if root.replies:
        for child in root.replies:
            lines.extend(_render_reply_item(child, 1, root))
            lines.extend(_render_children(child, 2))
    else:
        lines.append("- （未捕获到回复）")
    lines.append("")

    # --- 孤儿回复 ---------------------------------------------------------
    if result.orphan_replies:
        lines.append("## 未关联到父节点的回复（父评论可能已删除或不可见）")
        lines.append("")
        for orphan in result.orphan_replies:
            lines.extend(_render_reply_item(orphan, 1, None))
            lines.extend(_render_children(orphan, 2))
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


# ---------------------------------------------------------------------------
# Mermaid（可选）
# ---------------------------------------------------------------------------

def export_mermaid(result: ScrapeResult) -> str:
    """导出 Mermaid 树图（可选功能）。"""
    lines = ["```mermaid", "graph TD"]

    def label(tweet: Tweet) -> str:
        handle = tweet.author.screen_name or "unknown"
        preview = (tweet.text or "").replace('"', "'").replace("\n", " ")[:40]
        return f"{handle}: {preview}"

    def walk(tweet: Tweet, parent_id: str | None) -> None:
        node_id = f"t{tweet.id}"
        lines.append(f'    {node_id}["{label(tweet)}"]')
        if parent_id:
            lines.append(f"    {parent_id} --> {node_id}")
        for child in tweet.replies:
            walk(child, node_id)

    walk(result.root, None)
    for orphan in result.orphan_replies:
        walk(orphan, None)
    lines.append("```")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# 落盘
# ---------------------------------------------------------------------------

def result_filename_stem(root_id: str, timestamp: datetime | None = None) -> str:
    """生成导出文件名主干：``{tweet_id}_{timestamp}``。"""
    ts = timestamp or datetime.now(timezone.utc)
    return f"{root_id or 'unknown'}_{ts.strftime('%Y%m%d_%H%M%S')}"


def save_result(
    result: ScrapeResult,
    outputs_dir: Path | str,
    timestamp: datetime | None = None,
) -> tuple[Path, Path]:
    """把结果写入 ``{tweet_id}_{timestamp}.json`` 与 ``.md``。"""
    directory = Path(outputs_dir)
    directory.mkdir(parents=True, exist_ok=True)
    stem = result_filename_stem(result.meta.root_id or result.root.id, timestamp)
    json_path = directory / f"{stem}.json"
    md_path = directory / f"{stem}.md"

    json_path.write_text(export_json(result), encoding="utf-8")
    md_path.write_text(export_markdown(result), encoding="utf-8")
    return json_path, md_path
