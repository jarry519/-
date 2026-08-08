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

    def is_warned(self, tid) -> bool:
        return str(tid) in self._warned

    def mark_warned(self, tid, names) -> None:
        with self._lock:
            self._warned[str(tid)] = {"names": names, "at": int(time.time())}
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
