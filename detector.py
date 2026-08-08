# -*- coding: utf-8 -*-
"""广告 / 诈骗文案检测。

针对笔记本吧常见的“修机师傅 / 修机林哥 / 关注的”类机器人回复：
  - 从用户名特征判断（如用户名含“修机、师傅、维修”等）
  - 从回复文案关键词打分判断
命中置信度达到阈值即视为广告号。
"""
from __future__ import annotations

import logging
import random
import re
import time
from typing import List, Optional

logger = logging.getLogger("detector")

# ---------- 特征库（按你的观察自行增删） ----------
# 用户名强特征：只要命中即高度可疑
USERNAME_STRONG = ["修机", "维修", "师傅", "修电", "回收"]

# 文案特征：高置信（命中直接拉高分数）
CONTENT_HIGH = [
    "修机师傅", "修机林哥", "修机哥", "专业修机", "电脑维修",
    "关注我", "关注的", "关注下", "加v", "加V", "加微信", "V信",
]

# 文案特征：中等置信（组合命中也可达标）
CONTENT_MED = [
    "修机", "师傅", "私聊", "私信", "上门维修", "回收", "估价",
    "原装", "以旧换新", "换电池", "屏幕", "进水", "虚焊",
]

# 楼主帖子为广告的强特征：命中则跳过该帖（人机自己发的引流帖）
THREAD_AD_TITLE = ["免费", "进群", "加v", "加V", "V信", "微信", "报价", "估价", "优惠", "福利", "低价"]

HIT_THRESHOLD = 3  # 分数达到该值判定为广告号

_TAG_RE = re.compile(r"<[^>]+>")
_ENTITY_RE = re.compile(r"&[a-zA-Z]+;|&#\d+;")


def clean_html(text) -> str:
    """把贴吧返回的内容（字符串或内容块数组）归一化为纯文本。

    新版接口 content 可能是 list：字符串 + 图片等 dict 块。
    """
    if text is None:
        return ""
    if isinstance(text, list):
        parts = []
        for block in text:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict):
                parts.append(block.get("text") or block.get("alt") or block.get("name") or "")
        text = " ".join(parts)
    elif not isinstance(text, str):
        text = str(text)
    text = _TAG_RE.sub(" ", text)
    text = _ENTITY_RE.sub(" ", text)
    return re.sub(r"\s+", " ", text).strip()


def classify_reply(username: str, content: str) -> tuple:
    """判断一条回复是否来自广告号。返回 (是否可疑, 分数, 命中特征列表)。"""
    score = 0
    hits: List[str] = []
    for pat in USERNAME_STRONG:
        if pat in (username or ""):
            score += 2
            hits.append(f"用户名:{pat}")
    for kw in CONTENT_HIGH:
        if kw in content:
            score += 3
            hits.append(f"文案:{kw}")
    for kw in CONTENT_MED:
        if kw in content:
            score += 1
            hits.append(f"文案:{kw}")
    return score >= HIT_THRESHOLD, score, hits


def scan_thread_posts(client, tid: int, max_pages: int = 3, rn: int = 30) -> List[dict]:
    """扫描主题帖回复，找出广告号。返回命中列表。"""
    matches: List[dict] = []
    for pn in range(1, max_pages + 1):
        posts, total_pages = client.get_thread_posts(tid, pn=pn, rn=rn)
        for post in posts:
            if post.get("floor") == 1:  # 楼主自己的楼层不是"回复"，跳过避免误报
                continue
            username = post.get("_author_name") or ""
            content = clean_html(post.get("content") or "")
            is_scam, score, hits = classify_reply(username, content)
            if is_scam:
                matches.append({
                    "floor": post.get("floor"),
                    "pid": post.get("id"),
                    "username": username,
                    "content": content[:80],
                    "score": score,
                    "hits": hits,
                })
        if pn >= total_pages:
            break
        time.sleep(random.uniform(0.3, 0.7))  # 翻页节奏，避免触发限流
    if matches:
        logger.info("tid=%s 命中 %d 条广告回复: %s",
                    tid, len(matches),
                    [(m["floor"], m["username"], m["score"]) for m in matches])
    return matches


def is_suspicious_thread(thread: dict) -> bool:
    """判断主题帖本身是否人机广告帖（是则跳过，只提醒真人楼主发的帖子）。"""
    username = thread.get("_author_name") or ""
    title = thread.get("title") or ""
    for pat in USERNAME_STRONG:
        if pat in username:
            return True
    for kw in THREAD_AD_TITLE:
        if kw in title:
            return True
    return False
