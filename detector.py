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

import config

logger = logging.getLogger("detector")

# ---------- 特征库（按你的观察自行增删） ----------
# 排除特征：命中（用户名或文案）则视为"卖二手机器"类，不回复提醒
EXCLUDE_KEYWORDS = ["二手", "回收"]

# 用户名强特征：只要命中即高度可疑
USERNAME_STRONG = ["修机", "维修", "师傅", "修电"]

# 文案特征：高置信（命中直接拉高分数）—— 修机师傅 / 关注引流 / 华强北模板话术
# 注：裸词"华强北"也保持高置信（避免 AI 不可用时漏检），调侃/无语类由 AI 铁律4 否决
CONTENT_HIGH = [
    "修机师傅", "修机林哥", "修机哥", "专业修机", "电脑维修",
    "关注我", "关注的", "关注下", "关注里", "关注了", "关注师傅",
    "华强北推荐", "华强北买手表", "华强北手表", "华强北",
    "加v", "加V", "加微信", "V信",
]

# 文案特征：中等置信（组合命中也可达标）
# 注：“私信/私发/私聊”单独处理（可能被分隔符拆开，如“私。信”），去掉标点后匹配，交由 AI 复核
CONTENT_MED = [
    "修机", "师傅", "工作室", "上门维修", "估价",
    "原装", "以旧换新", "换电池", "屏幕", "进水", "虚焊",
]

# 楼主帖子为广告的强特征：命中则跳过该帖（人机自己发的引流帖）
THREAD_AD_TITLE = ["免费", "进群", "加v", "加V", "V信", "微信", "报价", "估价", "优惠", "福利", "低价"]

HIT_THRESHOLD = 3  # 分数达到该值判定为广告号

_TAG_RE = re.compile(r"<[^>]+>")
_ENTITY_RE = re.compile(r"&[a-zA-Z]+;|&#\d+;")
# 广告词可能被分隔符拆开绕过（如“私。信”），匹配前去掉常见标点/空格
_STRIP_PUNCT_RE = re.compile(r"[。，,．.！!？?；;、\s]+")
# “京东搜”话术（引导去京东搜指定店铺/关键词），允许字间插分隔符绕过：京/东/搜、京。东。搜、京东 搜…
_JD_SEARCH_RE = re.compile(r"京[。，,．.！!？?；;、/|\\\s\-]*东[。，,．.！!？?；;、/|\\\s\-]*搜")
# “学生特惠333”“学生优惠888”等带数字的专属优惠话术，诱导搜索特定关键词，基本都是广告
_STUDENT_DEAL_RE = re.compile(r"学生(?:特惠|优惠|福利|专属)\s*\d+")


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
    """判断一条回复是否来自广告号。返回 (是否可疑, 分数, 命中特征列表)。

    命中排除特征（如"二手/回收"这类卖二手机器）时直接判定为非广告，不回复。
    """
    text = (username or "") + " " + (content or "")
    for kw in EXCLUDE_KEYWORDS:
        if kw in text:
            return False, 0, [f"排除:{kw}"]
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
    # “私信/私发/私聊/私V/私我”可能被分隔符拆开（如“私。信”“私 发”），去标点后再匹配；
    # 单独命中只有 1 分（不足阈值），但会送 AI 复核，由 AI 判断是否为广告导流
    if any(kw in _STRIP_PUNCT_RE.sub("", content)
           for kw in ("私信", "私发", "私聊", "私v", "私V", "私我")):
        score += 1
        hits.append("文案:私信")
    # “京东搜XX”营销话术，允许字间插分隔符（京/东/搜 等），交由 AI 复核是否广告导流
    if _JD_SEARCH_RE.search(content):
        score += 1
        hits.append("文案:京东搜")
    # “学生特惠333”等带数字的专属优惠话术，诱导搜索特定关键词，直接判广告
    if _STUDENT_DEAL_RE.search(content):
        score += 3
        hits.append("文案:学生特惠")
    return score >= HIT_THRESHOLD, score, hits


def scan_thread_posts(client, tid: int, max_pages: int = 3, rn: int = 30,
                      self_uid: int = 0) -> List[dict]:
    """扫描主题帖回复，找出广告号。返回命中列表。

    判定方式由 config 决定：
      - USE_KEYWORD_DETECT=True（关键词模式）：关键词打分初筛，仅对分数>0 的可疑回复
        用 DeepSeek 逐条复核（每帖最多 AI_CONFIRM_MAX 条），AI 不可用时按关键词判定兜底；
      - USE_KEYWORD_DETECT=False（AI 全量模式，当前使用）：把整个帖子的全部回复一次性
        交给 DeepSeek，让它指出哪些是广告（每帖只调 1 次 AI，且能看到完整上下文），
        AI 失败时按无广告处理。
    self_uid: 自己的 user_id，用于跳过自己发的楼层（已发的提醒不算广告）。
    """
    use_ai = getattr(config, "USE_AI_DETECT", False)
    use_keywords = getattr(config, "USE_KEYWORD_DETECT", True)

    # ---- 第一步：拉取全部楼层，先收集再统一判定 ----
    op_text = ""  # 楼主正文，留给 AI 当上下文
    candidates: list = []  # [(post, username, content)]
    for pn in range(1, max_pages + 1):
        posts, total_pages = client.get_thread_posts(tid, pn=pn, rn=rn)
        for post in posts:
            username = post.get("_author_name") or ""
            content = clean_html(post.get("content") or "")
            if post.get("floor") == 1:  # 楼主楼层不是"回复"；正文留作上下文
                if content and not op_text:
                    op_text = content[:200]
                continue
            if self_uid and post.get("author_id") == self_uid:  # 自己发的楼层（含已发提醒）不算广告
                continue
            if content:
                candidates.append((post, username, content))
        if pn >= total_pages:
            break
        time.sleep(random.uniform(0.3, 0.7))  # 翻页节奏，避免触发限流
    if not candidates:
        return []

    matches: List[dict] = []
    if not use_keywords:
        # ---- 第二步(AI 全量模式)：整帖一次性判定 ----
        if not use_ai:
            return []
        from ai_client import find_ad_replies
        ad_indices = []
        try:
            ad_indices = find_ad_replies([(p.get("floor"), u, c) for p, u, c in candidates],
                                         op_text) or []
        except Exception as exc:
            logger.warning("AI 全帖判定异常: %s", exc)
            ad_indices = []
        for i in ad_indices:
            post, username, content = candidates[i]
            matches.append({
                "floor": post.get("floor"),
                "pid": post.get("id"),
                "username": username,
                "content": content[:80],
                "score": 0,
                "hits": ["AI确认"],
            })
        if matches:
            logger.info("tid=%s 命中 %d 条广告回复: %s",
                        tid, len(matches),
                        [(m["floor"], m["username"], m["score"]) for m in matches])
        return matches

    # ---- 第二步(关键词模式)：逐条打分，可疑送 AI 复核 ----
    ai_checked = 0
    ai_max = getattr(config, "AI_CONFIRM_MAX", 5)
    for post, username, content in candidates:
        is_scam, score, hits = classify_reply(username, content)
        if use_ai and score > 0 and ai_checked < ai_max:
            # AI 判是→广告；判否→剔除；AI 不可用(None)→保留关键词判定兜底
            from ai_client import is_ad_reply
            result = None
            try:
                result = is_ad_reply(username, content)
            except Exception as exc:
                logger.warning("AI 复核失败: %s", exc)
            if result is True:
                is_scam = True
                hits.append("AI确认")
            elif result is False:
                is_scam = False
                hits.append("AI否决")
            ai_checked += 1
        if is_scam:
            matches.append({
                "floor": post.get("floor"),
                "pid": post.get("id"),
                "username": username,
                "content": content[:80],
                "score": score,
                "hits": hits,
            })
    if matches:
        logger.info("tid=%s 命中 %d 条广告回复: %s",
                    tid, len(matches),
                    [(m["floor"], m["username"], m["score"]) for m in matches])
    return matches


def find_existing_warning(client, tid: int, marker: str,
                          max_pages: int = 3, rn: int = 30) -> bool:
    """检查该帖是否已存在提醒（不限账号，state.json 丢失/重置时兜底）。

    两层判断：
      1. marker 快路径：帖子任意楼层包含 marker（提醒文案的固定特征词）即视为已提醒；
      2. AI 兜底：marker 没命中时，把最新一屏回复交给 AI 语义判断是否已有“防广告提醒”，
         兼容旧版本发的、没有固定 marker 的提醒文案。
    楼层从最后一页往前扫，优先覆盖最新回复区（提醒通常较新）。
    """
    floors: list = []
    for pn in range(max_pages, 0, -1):
        try:
            posts, total_pages = client.get_thread_posts(tid, pn=pn, rn=rn)
        except Exception as exc:
            logger.warning("tid=%s 翻页拉取失败(pn=%d): %s", tid, pn, exc)
            continue
        if not posts:
            continue  # 页码超出实际楼层数，继续往前找
        for post in posts:
            content = clean_html(post.get("content") or "")
            if not content:
                continue
            floors.append((post.get("_author_name") or "", content))
            if marker and marker in content:
                logger.info("tid=%s 已存在类似提醒(floor=%s, 作者=%s)，无需重复发",
                            tid, post.get("floor"), post.get("_author_name") or "")
                return True
        if pn <= 1:
            break
        time.sleep(random.uniform(0.3, 0.7))
    # AI 兜底：无固定 marker 的旧版提醒，交给 AI 语义判断是否已有防广告提醒
    if floors:
        from ai_client import has_warning_in_posts
        try:
            already = has_warning_in_posts(floors)
        except Exception as exc:
            logger.warning("AI 判断已有提醒失败: %s", exc)
            already = None
        if already is True:
            logger.info("tid=%s AI 判定帖子已有防广告提醒，无需重复发", tid)
            return True
    return False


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
