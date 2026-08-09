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


def build_warning(category: str, names: list, ad_content: str = "") -> str:
    """按广告类别生成提醒文案。

    开启 USE_AI_REPLY 且有广告内容时，用 DeepSeek 生成正文（失败回退模板）；
    否则用对应类别的模板文案。通用类别用兜底模板，专属类别用对应文案。
    无论哪种方式，都会确保在正文中点名发广告的账号。
    """
    names_clean = [n for n in names if n]
    names_str = "、".join(names_clean) or "这些广告号"
    body = ""
    if getattr(config, "USE_AI_REPLY", False) and ad_content:
        try:
            from ai_client import generate_warning
            body = generate_warning(ad_content, names_str, category)
        except Exception as exc:
            logger.warning("AI 生成文案失败，回退模板: %s", exc)
            body = ""
    if not body:
        if category == "通用":
            templates = config.WARNING_TEMPLATES
        else:
            templates = config.WARNING_BY_KEYWORD.get(category) or config.WARNING_TEMPLATES
        template = random.choice(templates)
        body = template.format(names=names_str)
    # 点名兜底：正文没提到任何广告账号时，开头强制点名
    if names_clean and not any(n in body for n in names_clean):
        body = f"发广告的是：{names_str}。{body}"
    suffix = getattr(config, "TEMPLATE_SUFFIX", "")
    cta = getattr(config, "TEMPLATE_CTA", "")
    text = body + (suffix if suffix else "")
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
        extra_candidates.append({"id": tid, "title": "", "_author_name": "", "is_top": False})
        logger.info("加入手动指定隐藏帖 tid=%s", tid)
    candidates = extra_candidates + candidates

    logger.info("候选帖子 %d 个（近 %d 小时有新回复 + 手动指定）", len(candidates), config.THREAD_FRESH_HOURS)
    return candidates


def run_once(client: TiebaClient, state: StateStore, dry_run: bool) -> int:
    """巡检一轮，返回实际发出提醒的数量。"""
    warned = 0
    skipped_warned = 0
    last_reply_at = [0.0]  # 用列表便于闭包内修改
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

    for thread in collect_candidates(client, self_uid):
        tid = thread["id"]
        title = clean_html(thread.get("title") or "")[:60]
        author = thread.get("_author_name") or ""

        if state.is_warned(tid):  # 已提醒过的帖子直接跳过，不扫描、不调用 AI
            skipped_warned += 1
            continue
        if state.attempts(tid) >= config.MAX_ATTEMPTS:
            continue
        if is_suspicious_thread(thread):
            logger.info("[%s] 楼主「%s」疑似广告号，跳过该帖: %s", tid, author, title)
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

        time.sleep(random.uniform(0.5, 1.5))  # 扫描节奏，避免突刺

        if not matches:
            logger.info("[%s] 未发现广告回复", tid)
            continue

        names, categories = analyze_matches(matches)
        # 前置已确认该帖未提醒过，直接用第一个命中的类别发
        category = categories[0]
        content = build_warning(category, names, matches[0]["content"])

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
            warned += 1
            last_reply_at[0] = time.time()
            logger.info("[%s] 提醒已发出(%d/%d, %s): %s", tid, warned, config.MAX_WARN_PER_DAY, category, msg)
            time.sleep(config.MIN_REPLY_INTERVAL)
        else:
            logger.error("[%s] 回复失败: %s", tid, msg)
    if skipped_warned:
        logger.info("本轮跳过已提醒过的帖子 %d 个（识别到了但无需重复发）", skipped_warned)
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
