"""回复树重建：祖先分离、子树挂载、孤儿归集、环防御与稳定排序。"""

from __future__ import annotations

from collections import defaultdict
from typing import Iterable

from .models import ScrapeMeta, ScrapeResult, Tweet

__all__ = ["merge_tweets", "build_tree", "select_root_id"]


# ---------------------------------------------------------------------------
# 去重合并
# ---------------------------------------------------------------------------

def _completeness(tweet: Tweet) -> tuple:
    """字段完整度评分：正文长度优先，其次已填充字段数量。"""
    filled = 0
    if tweet.text:
        filled += 3
    if tweet.created_at_iso:
        filled += 2
    if tweet.author.screen_name:
        filled += 2
    if tweet.author.name:
        filled += 1
    if tweet.author.avatar_url:
        filled += 1
    if tweet.author.id:
        filled += 1
    if tweet.media:
        filled += 1
    if tweet.quoted_tweet is not None:
        filled += 1
    if tweet.in_reply_to_id:
        filled += 1
    if tweet.conversation_id:
        filled += 1
    return (len(tweet.text or ""), filled)


def _backfill_tweet(target: Tweet, source: Tweet) -> None:
    """用 ``source`` 中的非空字段补齐 ``target`` 的缺失字段（不覆盖已有信息）。"""
    if not target.in_reply_to_id and source.in_reply_to_id:
        target.in_reply_to_id = source.in_reply_to_id
    if not target.in_reply_to_screen_name and source.in_reply_to_screen_name:
        target.in_reply_to_screen_name = source.in_reply_to_screen_name
    if not target.conversation_id and source.conversation_id:
        target.conversation_id = source.conversation_id
    if not target.author.id and source.author.id:
        target.author.id = source.author.id
    if not target.author.name and source.author.name:
        target.author.name = source.author.name
    if not target.author.screen_name and source.author.screen_name:
        target.author.screen_name = source.author.screen_name
    if not target.author.avatar_url and source.author.avatar_url:
        target.author.avatar_url = source.author.avatar_url
    if not target.created_at_iso and source.created_at_iso:
        target.created_at_iso = source.created_at_iso
        target.created_at_raw = target.created_at_raw or source.created_at_raw
    if not target.media and source.media:
        target.media = source.media
    if target.quoted_tweet is None and source.quoted_tweet is not None:
        target.quoted_tweet = source.quoted_tweet
    target.metrics.reply_count = max(target.metrics.reply_count, source.metrics.reply_count)
    target.metrics.retweet_count = max(target.metrics.retweet_count, source.metrics.retweet_count)
    target.metrics.like_count = max(target.metrics.like_count, source.metrics.like_count)
    target.metrics.quote_count = max(target.metrics.quote_count, source.metrics.quote_count)
    target.metrics.view_count = max(target.metrics.view_count, source.metrics.view_count)


def merge_tweets(tweets: Iterable[Tweet]) -> dict[str, Tweet]:
    """按 ``id`` 合并去重，保留正文更长、字段更全的版本并双向补齐独有字段。"""
    merged: dict[str, Tweet] = {}
    for tweet in tweets:
        if not tweet or not tweet.id:
            continue
        existing = merged.get(tweet.id)
        if existing is None:
            merged[tweet.id] = tweet.model_copy(deep=True)
            continue
        if _completeness(tweet) > _completeness(existing):
            winner = tweet.model_copy(deep=True)
            _backfill_tweet(winner, existing)
            merged[tweet.id] = winner
        else:
            _backfill_tweet(existing, tweet)
    return merged


def select_root_id(merged: dict[str, Tweet], root_id: str = "") -> str:
    """在已抓取推文中定位根推文 ID。"""
    if root_id and root_id in merged:
        return root_id

    # 优先选择 conversation_id 与 root_id 一致的推文
    if root_id:
        for tid, tweet in merged.items():
            if tweet.conversation_id == root_id and not tweet.in_reply_to_id:
                return tid
        for tid, tweet in merged.items():
            if tweet.conversation_id == root_id:
                return tid

    # 退而求其次：没有被回复的推文中最早的一条
    candidates = [t for t in merged.values() if not t.in_reply_to_id]
    if not candidates:
        candidates = list(merged.values())
    if not candidates:
        return ""
    candidates.sort(key=lambda t: t.sort_key())
    return candidates[0].id


# ---------------------------------------------------------------------------
# 建树
# ---------------------------------------------------------------------------

def build_tree(
    tweets: Iterable[Tweet],
    root_id: str = "",
    *,
    meta: ScrapeMeta | None = None,
) -> ScrapeResult:
    """把扁平的推文列表重建为回复树。

    规则：

    1. 以 ``id`` 去重合并（保留正文更长、字段更全的版本）。
    2. 沿 ``in_reply_to_id`` 向上回溯，抽出主帖的祖先链到 ``ancestors``。
    3. 父节点存在于抓取集合中的挂入对应父节点的 ``replies``；
       父节点缺失（被删 / 私密 / 未展开）的归入 ``orphan_replies``，
       孤儿之间的父子关系在 ``orphan_replies`` 内部组装为子森林。
    4. 父节点属于 ``ancestors`` 的回复视为「主帖上文下的顶层回复」，
       挂入 ``root.replies`` 顶层（与 X 网页呈现一致）。
    5. ``depth`` 自根向下逐层 +1；同级按 ``(created_at_iso, int(id))`` 升序稳定排序。
    """
    merged = merge_tweets(tweets)
    if not merged:
        empty_meta = meta or ScrapeMeta()
        empty_meta.total_tweets = 0
        root = Tweet(id=root_id or "unknown", url="")
        return ScrapeResult(meta=empty_meta, ancestors=[], root=root, orphan_replies=[])

    resolved_root_id = select_root_id(merged, root_id)
    root = merged[resolved_root_id].model_copy(deep=True)

    # --- 2. 分离祖先 ------------------------------------------------------
    ancestors: list[Tweet] = []
    ancestor_ids: set[str] = set()
    cursor = merged.get(resolved_root_id)
    while cursor is not None:
        parent_id = cursor.in_reply_to_id
        if not parent_id or parent_id in ancestor_ids:
            break
        parent = merged.get(parent_id)
        if parent is None:
            break
        ancestor = parent.model_copy(deep=True)
        ancestors.append(ancestor)
        ancestor_ids.add(ancestor.id)
        cursor = parent
    ancestors.sort(key=lambda t: t.sort_key())

    # --- 3. 分类剩余节点 ---------------------------------------------------
    candidates = {
        tid: tweet
        for tid, tweet in merged.items()
        if tid != resolved_root_id and tid not in ancestor_ids
    }

    children: dict[str, list[Tweet]] = defaultdict(list)
    orphan_roots: list[Tweet] = []
    root_level: list[Tweet] = []

    for tweet in candidates.values():
        parent_id = tweet.in_reply_to_id
        if not parent_id:
            orphan_roots.append(tweet)
        elif parent_id in ancestor_ids:
            # 回复「主帖上文」的推文：在网页上以顶层回复呈现
            root_level.append(tweet)
        elif parent_id in merged:
            children[parent_id].append(tweet)
        else:
            orphan_roots.append(tweet)

    attached: set[str] = set()

    def build_subtree(node: Tweet, depth: int, path: frozenset[str]) -> None:
        node.depth = depth
        node.replies = []
        kids = sorted(children.get(node.id, []), key=lambda t: t.sort_key())
        for child in kids:
            if child.id in path or child.id in attached:
                # 环引用或已被挂载：跳过，防止死循环
                continue
            attached.add(child.id)
            child_copy = child.model_copy(deep=True)
            build_subtree(child_copy, depth + 1, path | {child.id})
            node.replies.append(child_copy)

    # --- 4. 挂载主帖子树 --------------------------------------------------
    root = root.model_copy(deep=True)
    build_subtree(root, 0, frozenset({resolved_root_id}))
    attached.add(resolved_root_id)

    # 顶层回复（回复祖先的推文）
    for tweet in root_level:
        if tweet.id in attached:
            continue
        attached.add(tweet.id)
        copy = tweet.model_copy(deep=True)
        build_subtree(copy, 1, frozenset({resolved_root_id, copy.id}))
        root.replies.append(copy)

    root.replies.sort(key=lambda t: t.sort_key())

    # --- 5. 孤儿森林 -------------------------------------------------------
    orphan_roots_sorted = sorted(orphan_roots, key=lambda t: t.sort_key())
    orphan_replies: list[Tweet] = []
    for orphan in orphan_roots_sorted:
        if orphan.id in attached:
            continue
        attached.add(orphan.id)
        copy = orphan.model_copy(deep=True)
        build_subtree(copy, 1, frozenset({resolved_root_id, copy.id}))
        orphan_replies.append(copy)

    # 未能从根到达的节点（例如互为父节点形成的环）同样不能丢失，
    # 作为额外的孤儿根保留，并挂上其可达的子节点。
    for tid, tweet in sorted(candidates.items(), key=lambda kv: kv[1].sort_key()):
        if tweet.id in attached:
            continue
        attached.add(tweet.id)
        copy = tweet.model_copy(deep=True)
        build_subtree(copy, 1, frozenset({resolved_root_id, copy.id}))
        orphan_replies.append(copy)

    orphan_replies.sort(key=lambda t: t.sort_key())

    # --- 元信息 -----------------------------------------------------------
    result_meta = meta or ScrapeMeta()
    result_meta.root_id = resolved_root_id
    result_meta.total_tweets = len(merged)
    result_meta.ancestor_count = len(ancestors)
    result_meta.orphan_count = len(orphan_replies)
    result_meta.reply_count_captured = max(
        0, len(merged) - 1 - len(ancestors)
    )
    result_meta.truncated = result_meta.truncated or False

    return ScrapeResult(
        meta=result_meta,
        ancestors=ancestors,
        root=root,
        orphan_replies=orphan_replies,
    )
