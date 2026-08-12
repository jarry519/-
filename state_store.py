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
        self._scanned: dict = {}  # tid -> 该帖扫描时的最后回复时间(last_time_int)，用于"无新回复跳过"
        self._recent_warnings: list = []  # 最近发过的提醒文案，供 AI 生成时避免重复
        self._load()

    def _load(self) -> None:
        if not os.path.exists(self.path):
            return
        try:
            with open(self.path, encoding="utf-8") as f:
                data = json.load(f)
            self._warned = data.get("warned", {})
            # 兼容旧版 attempts 纯数字格式：迁移为 {"n": 次数, "at": 时间戳}；无时间戳的旧记录 at=0，首次清理时移除
            self._attempts = {}
            for k, v in (data.get("attempts", {}) or {}).items():
                if isinstance(v, dict):
                    self._attempts[k] = v
                else:
                    self._attempts[k] = {"n": int(v), "at": 0}
            self._scanned = data.get("scanned", {})
            self._recent_warnings = data.get("recent_warnings", []) or []
        except (OSError, ValueError):
            logger.warning("state.json 解析失败，忽略")
            return

    def _save(self) -> None:
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"warned": self._warned, "attempts": self._attempts,
                       "scanned": self._scanned, "recent_warnings": self._recent_warnings},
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

    def clear_warned(self, tid) -> None:
        """解除该帖的已提醒标记（提醒被系统删除后需要重新提醒时调用）。"""
        with self._lock:
            key = str(tid)
            stale = [k for k in self._warned if k == key or k.startswith(key + ":")]
            for k in stale:
                del self._warned[k]
            if stale:
                self._save()

    def get_recent_warning_texts(self) -> list:
        """最近发过的提醒文案（按时间顺序），供 AI 生成时避免重复。"""
        return list(self._recent_warnings)

    def add_warning_text(self, text: str, keep: int = 10) -> None:
        """记录一条已发出的提醒文案，只保留最近 keep 条，防止 state.json 膨胀。"""
        with self._lock:
            if not text:
                return
            self._recent_warnings.append(text)
            self._recent_warnings = self._recent_warnings[-keep:]
            self._save()

    def attempts(self, tid) -> int:
        entry = self._attempts.get(str(tid))
        if isinstance(entry, dict):
            return int(entry.get("n", 0))
        return int(entry or 0)

    def bump_attempt(self, tid) -> None:
        with self._lock:
            key = str(tid)
            entry = self._attempts.get(key)
            n = (entry.get("n", 0) if isinstance(entry, dict) else int(entry or 0)) + 1
            self._attempts[key] = {"n": n, "at": int(time.time())}
            self._save()

    def last_scan_time(self, tid) -> int:
        """该帖上次扫描时的最后回复时间，0 表示从未扫过（或没有该时间戳）。"""
        return int(self._scanned.get(str(tid), 0))

    def mark_scanned(self, tid, last_time: int) -> None:
        """记录该帖已在本轮扫描，记下当时的最新回复时间。"""
        with self._lock:
            self._scanned[str(tid)] = int(last_time)
            self._save()

    def prune_old(self, retention_hours: float) -> int:
        """定时清理过期的 warned/attempts/scanned 记录，防止 state.json 无限增长。

        返回本次清理掉的记录条数。超过保留窗口的旧提醒记录会同时从统计里消失
        （--stats 只反映最近 retention_hours 内的数据）。
        """
        with self._lock:
            cutoff = time.time() - retention_hours * 3600
            old_total = len(self._warned) + len(self._attempts) + len(self._scanned)
            self._warned = {k: v for k, v in self._warned.items()
                            if int(v.get("at", 0)) >= cutoff}
            self._attempts = {k: v for k, v in self._attempts.items()
                              if int(v.get("at", 0)) >= cutoff}
            self._scanned = {k: v for k, v in self._scanned.items() if v >= cutoff}
            removed = old_total - len(self._warned) - len(self._attempts) - len(self._scanned)
            if removed:
                self._save()
            return removed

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
