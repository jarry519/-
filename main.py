#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""笔记本吧广告号提醒机器人。

流程：
  1. 定时扫描《笔记本吧》最近有新回复的主题帖；
  2. 逐帖扫描回复，用关键词打分识别“修机师傅 / 修机林哥”等广告号；
  3. 命中的真人求助帖下，用自己的账号回一条提醒，告诉大家这是广告。

用法：
  python3 main.py --check-login   # 验证 Cookie 是否有效（先跑这个）
  python3 main.py --once          # 只跑一轮（检测 + 按配置发提醒）
  python3 main.py                 # 持续巡检（默认）
"""
from __future__ import annotations

import argparse
import logging
import random
import sys
import time
from logging.handlers import TimedRotatingFileHandler
from typing import Optional

import config
from detector import clean_html, find_existing_warning, is_suspicious_thread, scan_thread_posts
from state_store import StateStore
from tieba_client import TiebaClient, TiebaError

logger = logging.getLogger("main")


def setup_logging() -> None:
    # 每 12 小时轮转一次，只保留最近 1 份旧日志（约 24 小时量），更老的自动删除
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[
            logging.StreamHandler(sys.stdout),
            TimedRotatingFileHandler(
                "protect.log", when="h", interval=12, backupCount=1, encoding="utf-8"
            ),
        ],
    )


def analyze_matches(matches: list) -> tuple:
    """从命中的广告回复中提取广告号名单与命中的关键词类别（有序去重）。

    类别对应 config.WARNING_BY_KEYWORD 的键，未命中专属关键词时为"通用"。
    """
    names = [m["username"] for m in matches]
    hit_kws = []
    for m in matches:
        for hit in m.get("hits") or []:
            if hit.startswith("文案:"):
                hit_kws.append(hit[len("文案:"):])
    categories = []
    for kw in getattr(config, "WARNING_BY_KEYWORD", {}):
        if any(kw in h or h in kw for h in hit_kws) and kw not in categories:
            categories.append(kw)
    if not categories:
        categories = ["通用"]
    return names, categories


def _ensure_names(text: str, names_clean: list) -> str:
    """点名兜底：文案里缺了哪个广告账号就在开头补全，确保点名不出错。"""
    missing = [n for n in names_clean if n not in text]
    if missing:
        text = f"发广告的是：{'、'.join(missing)}。{text}"
    return text


def build_warning(category: str, names: list, ad_content: str = "",
                  recent_texts: Optional[list] = None) -> str:
    """按广告类别生成提醒文案。

    开启 USE_AI_REPLY 且有广告内容时，整条回复由 DeepSeek 生成（不再拼接固定
    后缀/CTA，避免每条都一个模子）；AI 未启用或生成失败时回退类别模板 + 固定后缀/CTA。
    recent_texts: 最近发过的文案，传给 AI 让它换说法、避免重复。
    无论哪种方式，最后都会确保点出全部广告账号（缺谁补谁）。
    """
    names_clean = [n for n in names if n]
    names_str = "、".join(names_clean) or "这些广告号"
    ai_body = ""
    if getattr(config, "USE_AI_REPLY", False) and ad_content:
        try:
            from ai_client import generate_warning
            ai_body = generate_warning(ad_content, names_str, category, recent_texts)
        except Exception as exc:
            logger.warning("AI 生成文案失败，回退模板: %s", exc)
            ai_body = ""
    if ai_body:
        # AI 全权写完整条回复：只做点名兜底，不加固定后缀/CTA
        return _ensure_names(ai_body, names_clean)
    # ---- 模板兜底（AI 未启用或生成失败）----
    if category == "通用":
        templates = config.WARNING_TEMPLATES
    else:
        templates = config.WARNING_BY_KEYWORD.get(category) or config.WARNING_TEMPLATES
    template = random.choice(templates)
    body = _ensure_names(template.format(names=names_str), names_clean)
    suffix = getattr(config, "TEMPLATE_SUFFIX", "")
    cta = getattr(config, "TEMPLATE_CTA", "")
    text = body
    if suffix:
        try:  # 支持 {no} 随机数占位符，让每条文案带随机差异，防被系统识别为机器人
            text += suffix.format(no=random.randint(1, 999), names=names_str)
        except (KeyError, ValueError):
            text += suffix
    if cta:
        text += cta
    return text


def post_reply(fname: str, tid: int, content: str) -> tuple:
    """发一条回帖（走 aiotieba 现代协议）。返回 (是否成功, 说明)。"""
    try:
        from poster_aiotieba import reply_thread_aiotieba
    except ImportError:
        return False, "未安装 aiotieba，请用 .venv/bin/python 运行（见 README）"
    return reply_thread_aiotieba(config.BDUSS, config.STOKEN, fname, tid, content)


def collect_candidates(client: TiebaClient, self_uid: int = 0) -> list:
    """拉取最近有新回复的主题帖列表（过滤置顶 / 自己 / 人机广告帖 / 过期帖）。"""
    threads = []
    for pn in range(1, config.MAX_PAGES + 1):
        try:
            page = client.get_forum_threads(config.FORUM, pn=pn, rn=30)
            threads.extend(page)
        except TiebaError as exc:
            if "限流" in str(exc):
                logger.warning("拉取帖子列表触发限流，本轮提前结束: %s", exc)
            else:
                logger.error("拉取帖子列表失败(第%d页): %s", pn, exc)
            break
        try:
            # 手机端列表能看到电脑端不返回的"隐藏帖"，合并去重覆盖更全
            page_mob = client.get_forum_threads_mobile(config.FORUM, pn=pn, rn=30)
            threads.extend(page_mob)
        except TiebaError as exc:
            logger.warning("手机端列表失败(第%d页): %s", pn, exc)
        if not page:
            break
        time.sleep(random.uniform(0.8, 1.5))

    now = time.time()
    seen = set()
    candidates = []
    for thread in threads:
        tid = thread.get("id")
        if not tid or tid in seen:
            continue
        seen.add(tid)
        if thread.get("is_top"):  # 置顶公告
            continue
        if self_uid and thread.get("author_id") == self_uid:  # 自己发的帖子（如科普帖）无需提醒
            continue
        last = int(thread.get("last_time_int") or 0)
        if now - last > config.THREAD_FRESH_HOURS * 3600:  # 太久没人回
            continue
        candidates.append(thread)

    # 手动指定的隐藏帖（列表/搜索不到，但知道 tid 就能直接拉取），优先处理。
    # 同样只处理 THREAD_FRESH_HOURS 内有新回复的，避免浪费资源。
    extra_ids = getattr(config, "EXTRA_TIDS", []) or []
    extra_candidates = []
    for raw in extra_ids:
        try:
            tid = int(raw)
        except (TypeError, ValueError):
            logger.warning("EXTRA_TIDS 含非法 tid: %r", raw)
            continue
        if tid in seen:
            continue
        seen.add(tid)
        last = client.get_thread_last_time(tid)
        if last and now - last > config.THREAD_FRESH_HOURS * 3600:
            logger.info("隐藏帖 %s 最后回复已超过 %d 小时，从 EXTRA_TIDS 清除（如需彻底移除请同时删 config.py 中的该 tid）",
                        tid, config.THREAD_FRESH_HOURS)
            if raw in config.EXTRA_TIDS:
                config.EXTRA_TIDS.remove(raw)
            continue
        extra_candidates.append({"id": tid, "title": "", "_author_name": "",
                                 "is_top": False, "last_time_int": last})
        logger.info("加入手动指定隐藏帖 tid=%s", tid)
    candidates = extra_candidates + candidates

    # 每轮扫描上限：候选按最新回复排序，优先处理最活跃的前 N 个（手动指定帖已排在最前，优先保留）
    max_scan = getattr(config, "MAX_SCAN_PER_ROUND", 0)
    if max_scan and len(candidates) > max_scan:
        logger.info("候选帖子 %d 个，本轮仅扫描最活跃的前 %d 个（MAX_SCAN_PER_ROUND）",
                    len(candidates), max_scan)
        candidates = candidates[:max_scan]

    logger.info("候选帖子 %d 个（近 %d 小时有新回复 + 手动指定）", len(candidates), config.THREAD_FRESH_HOURS)
    return candidates


def run_once(client: TiebaClient, state: StateStore, dry_run: bool) -> int:
    """巡检一轮，返回实际发出提醒的数量。"""
    warned = 0
    skipped_warned = 0
    skipped_suspicious = 0
    skipped_attempts = 0
    skipped_no_new = 0
    scanned = 0
    ad_found = 0
    last_reply_at = [0.0]  # 用列表便于闭包内修改
    # 每轮定时清理 state.json 里的过期记录，防止无限占存储
    removed = state.prune_old(getattr(config, "STATE_RETENTION_HOURS", 24 * 7))
    if removed:
        logger.info("state.json 清理旧记录 %d 条（保留最近 %d 小时）",
                    removed, config.STATE_RETENTION_HOURS)
    try:
        self_uid = client.get_self_id()
    except Exception as exc:
        logger.warning("获取自身 user_id 失败（不影响运行）: %s", exc)
        self_uid = 0

    def can_post() -> bool:
        if state.warned_today_count() >= config.MAX_WARN_PER_DAY:
            logger.info("今日提醒已达上限(%d)，停止发帖", config.MAX_WARN_PER_DAY)
            return False
        if time.time() - last_reply_at[0] < config.MIN_REPLY_INTERVAL:
            logger.info("距上次提醒不足 %d 秒，暂缓发帖", config.MIN_REPLY_INTERVAL)
            return False
        return True

    candidates = collect_candidates(client, self_uid)
    for thread in candidates:
        tid = thread["id"]
        title = clean_html(thread.get("title") or "")[:60]
        author = thread.get("_author_name") or ""

        # 已提醒过的帖子：先验证提醒是否还在帖子里，在才跳过。
        # 提醒可能被系统删除（删了就是没提醒过），此时解除标记重新扫描处理。
        if state.is_warned(tid):
            marker = "别误杀我"
            try:
                still_warned = find_existing_warning(client, tid, marker,
                                                     max_pages=config.SCAN_POST_PAGES)
            except TiebaError as exc:
                logger.warning("[%s] 校验旧提醒失败: %s", tid, exc)
                still_warned = True  # 校验失败时保守跳过，避免重复发提醒
            if still_warned:
                skipped_warned += 1
                continue
            logger.info("[%s] 原提醒疑似已被系统删除，解除标记并重新处理该帖", tid)
            state.clear_warned(tid)
        if state.attempts(tid) >= config.MAX_ATTEMPTS:
            skipped_attempts += 1
            continue
        if is_suspicious_thread(thread):
            skipped_suspicious += 1
            logger.info("[%s] 楼主「%s」疑似广告号，跳过该帖: %s", tid, author, title)
            continue

        # 上一轮扫过、且这轮没有新回复的帖子直接跳过（上次记录的最后回复时间未变）
        last_reply = int(thread.get("last_time_int") or 0)
        if last_reply and state.last_scan_time(tid) == last_reply:
            skipped_no_new += 1
            continue

        logger.info("[%s] 楼主「%s」《%s》开始扫描回复", tid, author, title)
        try:
            matches = scan_thread_posts(client, tid, max_pages=config.SCAN_POST_PAGES,
                                        self_uid=self_uid)
        except TiebaError as exc:
            if "限流" in str(exc):
                logger.warning("[%s] 触发限流，本轮提前结束：%s", tid, exc)
                break
            logger.warning("[%s] 扫描失败: %s", tid, exc)
            time.sleep(random.uniform(1, 2))
            continue

        if last_reply:  # 扫描成功后才记录，避免失败时被误跳过
            state.mark_scanned(tid, last_reply)
        time.sleep(random.uniform(0.5, 1.5))  # 扫描节奏，避免突刺

        scanned += 1
        if not matches:
            logger.info("[%s] 未发现广告回复", tid)
            continue

        ad_found += 1
        names, categories = analyze_matches(matches)
        # 前置已确认该帖未提醒过，直接用第一个命中的类别发
        category = categories[0]
        content = build_warning(category, names, matches[0]["content"],
                                state.get_recent_warning_texts())

        if dry_run:
            logger.info("[dry-run] 本应发提醒: %s", content)
            continue

        # 防重复兜底：帖子里已有类似提醒（不限账号）就跳过（state.json 丢失时兜底）
        # marker 用提醒文案固定特征词，任何账号发的相似提醒都能识别
        marker = "别误杀我"
        try:
            already = find_existing_warning(client, tid, marker,
                                            max_pages=config.SCAN_POST_PAGES)
        except TiebaError as exc:
            logger.warning("[%s] 自检已发状态失败: %s", tid, exc)
            already = False
        if already:
            state.mark_warned(tid, names, category)
            continue

        state.bump_attempt(tid)
        if not can_post():
            logger.info("[%s] 限频，跳过实际发帖（已记录检测结果）", tid)
            continue

        ok, msg = post_reply(config.FORUM, tid, content)
        if ok:
            state.mark_warned(tid, names, category)
            state.add_warning_text(content)  # 记录已发文案，供 AI 后续生成时避免重复
            warned += 1
            last_reply_at[0] = time.time()
            logger.info("[%s] 提醒已发出(%d/%d, %s): %s", tid, warned, config.MAX_WARN_PER_DAY, category, msg)
            time.sleep(config.MIN_REPLY_INTERVAL)
        else:
            logger.error("[%s] 回复失败: %s", tid, msg)
    logger.info("本轮成果：候选 %d 帖 → 扫描 %d 帖，发现广告回复 %d 帖，发出提醒 %d 条。"
                "跳过明细：已提醒 %d、无新回复 %d、可疑楼主 %d、尝试过多 %d",
                len(candidates), scanned, ad_found, warned,
                skipped_warned, skipped_no_new, skipped_suspicious, skipped_attempts)
    return warned


def print_stats(state: StateStore) -> None:
    """打印历史发帖统计。"""
    total = state.total_warned()
    today = state.warned_today_count()
    print("======== 提醒统计 ========")
    print(f"历史累计已发: {total} 条")
    print(f"今天已发:     {today} 条")
    by_day = state.warned_by_day()
    if by_day:
        print("按天分布:")
        for day, count in by_day.items():
            print(f"  {day}  {count} 条")
    else:
        print("（暂无记录）")
    print("==========================")


def main() -> None:
    parser = argparse.ArgumentParser(description="笔记本吧广告号提醒机器人")
    parser.add_argument("--check-login", action="store_true", help="验证 Cookie 后退出")
    parser.add_argument("--once", action="store_true", help="只跑一轮后退出")
    parser.add_argument("--stats", action="store_true", help="打印历史提醒统计后退出")
    parser.add_argument("--interval", type=int, default=None, help="覆盖巡检间隔(秒)")
    args = parser.parse_args()

    setup_logging()

    if args.stats:
        print_stats(StateStore())
        sys.exit(0)

    try:
        client = TiebaClient(config.BDUSS, config.STOKEN)
    except TiebaError as exc:
        logger.error(exc)
        sys.exit(1)

    if args.check_login:
        info = client.check_login()
        if not info["ok"]:
            logger.error("Cookie 无效或已过期: %s", info["msg"])
            sys.exit(1)
        logger.info("Cookie 有效，登录用户: %s", info.get("user"))
        try:
            threads = client.get_forum_threads(config.FORUM, rn=1)
            fid = client.get_fid(config.FORUM)
            logger.info("成功读取《%s》帖子列表（fid=%s），示例标题: %s",
                        config.FORUM, fid, (threads[0].get("title") if threads else "无"))
        except TiebaError as exc:
            logger.error("读取贴吧失败: %s", exc)
            sys.exit(1)
        sys.exit(0)

    state = StateStore()
    dry_run = config.DRY_RUN
    if dry_run:
        logger.warning("当前为试运行模式(DRY_RUN=True)，只检测不会真的发帖")
    logger.info("历史累计已发提醒 %d 条（今天 %d 条）",
                state.total_warned(), state.warned_today_count())
    logger.info("开始巡检《%s》，每日提醒上限 %d 条", config.FORUM, config.MAX_WARN_PER_DAY)

    interval = args.interval or config.POLL_INTERVAL
    while True:
        run_once(client, state, dry_run)
        if args.once:
            break
        logger.info("本轮完成，%d 秒后继续…", interval)
        time.sleep(interval)


if __name__ == "__main__":
    main()
