# -*- coding: utf-8 -*-
"""状态存储：记录已提醒 / 已尝试的帖子，避免重复回复，持久化到 state.json。"""
from __future__ import annotations

import json
import logging
import os
import threading
import time

logger = logging.getLogger("state")


class StateStore:
    def __init__(self, path: str = "state.json"):
        self.path = path
        self._lock = threading.Lock()
        self._warned: dict = {}
        self._attempts: dict = {}
        self._load()

    def _load(self) -> None:
        if not os.path.exists(self.path):
            return
        try:
            with open(self.path, encoding="utf-8") as f:
                data = json.load(f)
            self._warned = data.get("warned", {})
            self._attempts = data.get("attempts", {})
        except (OSError, ValueError):
            logger.warning("state.json 解析失败，忽略")
            return

    def _save(self) -> None:
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"warned": self._warned, "attempts": self._attempts},
                      f, ensure_ascii=False, indent=2)
        os.replace(tmp, self.path)

    def is_warned(self, tid, category: str = "通用") -> bool:
        """该帖子是否已提醒过（任何类别都算，保证一个帖子只提醒一次）。

        兼容旧版数据：既匹配纯 tid 记录，也匹配新版 tid:类别 记录。
        """
        key = str(tid)
        prefix = key + ":"
        for k in self._warned:
            if k == key or k.startswith(prefix):
                return True
        return False

    def mark_warned(self, tid, names, category: str = "通用") -> None:
        with self._lock:
            key = f"{str(tid)}:{category}"
            self._warned[key] = {
                "tid": str(tid), "category": category,
                "names": names, "at": int(time.time()),
            }
            self._save()

    def attempts(self, tid) -> int:
        return self._attempts.get(str(tid), 0)

    def bump_attempt(self, tid) -> None:
        with self._lock:
            key = str(tid)
            self._attempts[key] = self._attempts.get(key, 0) + 1
            self._save()

    def warned_today_count(self) -> int:
        today = time.strftime("%Y-%m-%d")
        count = 0
        for entry in self._warned.values():
            if time.strftime("%Y-%m-%d", time.localtime(entry.get("at", 0))) == today:
                count += 1
        return count

    def total_warned(self) -> int:
        """历史累计发出提醒的总条数。"""
        return len(self._warned)

    def warned_by_day(self) -> dict:
        """按天统计发出的提醒条数，返回 {日期: 条数}，按日期排序。"""
        days = {}
        for entry in self._warned.values():
            day = time.strftime("%Y-%m-%d", time.localtime(entry.get("at", 0)))
            days[day] = days.get(day, 0) + 1
        return dict(sorted(days.items()))
