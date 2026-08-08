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

import config
from detector import clean_html, is_suspicious_thread, scan_thread_posts
from state_store import StateStore
from tieba_client import TiebaClient, TiebaError

logger = logging.getLogger("main")


def setup_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[
            logging.StreamHandler(sys.stdout),
            logging.FileHandler("protect.log", encoding="utf-8"),
        ],
    )


def build_warning(names: list) -> str:
    template = random.choice(config.WARNING_TEMPLATES)
    body = template.format(names="、".join(n for n in names if n) or "这些广告号")
    suffix = getattr(config, "TEMPLATE_SUFFIX", "")
    return body + suffix if suffix else body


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
        except TiebaError as exc:
            if "限流" in str(exc):
                logger.warning("拉取帖子列表触发限流，本轮提前结束: %s", exc)
            else:
                logger.error("拉取帖子列表失败(第%d页): %s", pn, exc)
            break
        if not page:
            break
        threads.extend(page)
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
    logger.info("候选帖子 %d 个（近 %d 小时有新回复）", len(candidates), config.THREAD_FRESH_HOURS)
    return candidates


def run_once(client: TiebaClient, state: StateStore, dry_run: bool) -> int:
    """巡检一轮，返回实际发出提醒的数量。"""
    warned = 0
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

        if state.is_warned(tid):
            continue
        if state.attempts(tid) >= config.MAX_ATTEMPTS:
            continue
        if is_suspicious_thread(thread):
            logger.info("[%s] 楼主「%s」疑似广告号，跳过该帖: %s", tid, author, title)
            continue

        logger.info("[%s] 楼主「%s」《%s》开始扫描回复", tid, author, title)
        try:
            matches = scan_thread_posts(client, tid, max_pages=config.SCAN_POST_PAGES)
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

        names = [m["username"] for m in matches]
        content = build_warning(names)

        if dry_run:
            logger.info("[dry-run] 本应发提醒: %s", content)
            continue

        state.bump_attempt(tid)
        if not can_post():
            logger.info("[%s] 限频，跳过实际发帖（已记录检测结果）", tid)
            continue

        ok, msg = post_reply(config.FORUM, tid, content)
        if ok:
            state.mark_warned(tid, names)
            warned += 1
            last_reply_at[0] = time.time()
            logger.info("[%s] 提醒已发出(%d/%d): %s", tid, warned, config.MAX_WARN_PER_DAY, msg)
            time.sleep(config.MIN_REPLY_INTERVAL)
        else:
            logger.error("[%s] 回复失败: %s", tid, msg)
    return warned


def main() -> None:
    parser = argparse.ArgumentParser(description="笔记本吧广告号提醒机器人")
    parser.add_argument("--check-login", action="store_true", help="验证 Cookie 后退出")
    parser.add_argument("--once", action="store_true", help="只跑一轮后退出")
    parser.add_argument("--interval", type=int, default=None, help="覆盖巡检间隔(秒)")
    args = parser.parse_args()

    setup_logging()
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
