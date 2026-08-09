# -*- coding: utf-8 -*-
"""百度贴吧 API 客户端。

基于浏览器 Cookie（BDUSS / STOKEN）访问非官方接口：
  - 读取：c.tieba.baidu.com/c/f/frs/page（主题帖列表）、c/f/pb/page（楼层）
  - 回复：c.tieba.baidu.com/c/p/commit/post/add（客户端接口，需 MD5 签名）

仅供学习交流与防骗提醒使用，请合理控制请求频率。
"""
from __future__ import annotations

import hashlib
import logging
import random
import string
import time
from typing import List, Optional, Tuple
from urllib.parse import quote

import requests

logger = logging.getLogger("tieba")

# 客户端接口签名密钥（公开逆向资料中通用）
APP_CLIENT_SIGN_SECRET = "tiebaclient!!!"
# 模拟客户端标识
APP_CLIENT_VERSION = "11.0.0.0"


def _md5(text: str) -> str:
    return hashlib.md5(text.encode("utf-8")).hexdigest()


def _sign(payload: dict) -> str:
    """客户端接口签名：参数按 key 排序拼接为 k=v，追加密钥后取 MD5。"""
    raw = "".join(f"{k}={v}" for k, v in sorted(payload.items()))
    return _md5(raw + APP_CLIENT_SIGN_SECRET)


class TiebaError(Exception):
    pass


def _ok(code) -> bool:
    return code in (0, "0")


class TiebaClient:
    """贴吧客户端。"""

    def __init__(self, bduss: str, stoken: str = "", timeout: int = 15):
        if not bduss:
            raise TiebaError("BDUSS 为空，请先在 config.py 中填入你的 Cookie")
        self.bduss = bduss
        self.stoken = stoken
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                          "(KHTML, like Gecko) Chrome/120.0 Safari/537.36",
            "Referer": "https://tieba.baidu.com/",
        })
        self._fid_cache: dict[str, int] = {}
        self._client_id = "wappc_" + "".join(random.choices(string.hexdigits, k=16))

    # ---------- 基础请求 ----------
    def _cookie_str(self) -> str:
        cookies = [f"BDUSS={self.bduss}"]
        if self.stoken:
            cookies.append(f"STOKEN={self.stoken}")
        return "; ".join(cookies)

    def _request_json(self, method: str, url: str, **kwargs) -> dict:
        """带重试退避的 JSON 请求。

        429 限流时自动等待后重试，重试次数用尽抛 TiebaError("触发限流...")，
        供上层识别后暂停本轮扫描。
        """
        for attempt in range(4):
            try:
                resp = self.session.request(method, url, timeout=self.timeout, **kwargs)
            except requests.RequestException as exc:
                if attempt == 3:
                    raise TiebaError(f"请求失败: {exc}")
                time.sleep(2 * (attempt + 1))
                continue
            if resp.status_code == 429:
                if attempt == 3:
                    raise TiebaError("触发贴吧限流(429)，本轮暂停")
                wait = 3 * (attempt + 1)
                logger.warning("触发限流(429)，%d 秒后重试", wait)
                time.sleep(wait)
                continue
            if resp.status_code >= 500:
                if attempt == 3:
                    raise TiebaError(f"服务端错误 HTTP {resp.status_code}")
                time.sleep(2 * (attempt + 1))
                continue
            if resp.status_code != 200:
                raise TiebaError(f"HTTP {resp.status_code}")
            if not resp.text:
                return {}
            try:
                return resp.json()
            except ValueError:
                raise TiebaError("响应不是合法 JSON")
        raise TiebaError("重试次数用尽")

    def _get_json(self, url: str, params: Optional[dict] = None, referer: Optional[str] = None) -> dict:
        headers = {"Cookie": self._cookie_str()}
        if referer:
            headers["Referer"] = referer
        return self._request_json("GET", url, params=params, headers=headers)

    def _app_request(self, url: str, data: dict) -> dict:
        """发送 c.tieba.baidu.com 客户端接口请求。

        该接口现在对全部请求校验签名：把业务参数与 _client_* 字段
        一起按 key 排序拼成 k=v 串，追加密钥做 MD5。
        """
        payload = dict(data)
        payload["_client_id"] = self._client_id
        payload["_client_type"] = "2"
        payload["_client_version"] = APP_CLIENT_VERSION
        payload["_phone_imei"] = "000000000000000"
        payload["sign"] = _sign(payload)
        headers = {
            "Cookie": self._cookie_str(),
            "User-Agent": f"bdtb for Android {APP_CLIENT_VERSION}",
            "Referer": "https://tieba.baidu.com/",
        }
        return self._request_json("POST", url, data=payload, headers=headers)

    # ---------- 登录态 ----------
    def check_login(self) -> dict:
        """验证 Cookie 是否有效，返回 {ok, user}。

        注：/dc/common/tbs 的 is_login 字段对缺浏览器指纹 Cookie 的请求
        会误报 0，所以改用 /i/sys/user_json 做权威验证。
        """
        try:
            data = self._get_json("https://tieba.baidu.com/i/sys/user_json")
        except Exception as exc:
            return {"ok": False, "msg": str(exc)}
        if data.get("id"):
            name = data.get("raw_name") or data.get("name") or data.get("user_name")
            return {"ok": True, "user": name or data.get("id")}
        return {"ok": False, "msg": f"user_json 未返回用户信息: {data}"}

    def get_tbs(self) -> str:
        data = self._get_json("https://tieba.baidu.com/dc/common/tbs")
        tbs = data.get("tbs")
        if not tbs:
            raise TiebaError(f"获取 tbs 失败: {data}")
        return tbs

    def get_self_id(self) -> int:
        """获取当前账号的 user_id（用于识别自己的帖子）。"""
        data = self._get_json("https://tieba.baidu.com/i/sys/user_json")
        return int(data.get("id") or 0)

    # ---------- 读取 ----------
    def get_forum_threads(self, fname: str, pn: int = 1, rn: int = 30) -> List[dict]:
        """获取贴吧主题帖列表（每页最多约 30 条），按最新回复排序。"""
        result = self._app_request("https://c.tieba.baidu.com/c/f/frs/page", {
            "kw": fname,
            "pn": str(pn),
            "rn": str(rn),
            "q_type": "2",
            "sort_type": "1",
        })
        if not _ok(result.get("error_code")):
            raise TiebaError(f"获取帖子列表失败: {result.get('error_msg') or result}")
        forum = result.get("forum") or {}
        if forum.get("id"):
            self._fid_cache[fname] = int(forum["id"])
        threads = result.get("thread_list") or []
        user_map = {u.get("id"): (u.get("name_show") or u.get("name") or "")
                    for u in (result.get("user_list") or [])}
        for thread in threads:
            thread["_author_name"] = user_map.get(thread.get("author_id"), "")
        return threads

    MOBILE_FRS_URL = "https://tieba.baidu.com/mg/f/getFrsData"

    def get_forum_threads_mobile(self, fname: str, pn: int = 1, rn: int = 30) -> List[dict]:
        """手机端贴吧列表接口，能看到电脑端列表不返回的"隐藏帖"。

        返回结构与 get_forum_threads 一致（含 id/title/is_top/author_id/last_time_int/_author_name），
        方便上层直接合并去重。
        """
        headers = {
            "User-Agent": ("Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 "
                           "(KHTML, like Gecko) Chrome/120.0 Mobile Safari/537.36"),
            "Referer": f"https://tieba.baidu.com/f?kw={quote(fname)}",
            "Cookie": self._cookie_str(),
        }
        params = {
            "kw": fname, "rn": str(rn), "pn": str(pn), "is_good": "0", "cid": "0",
            "sort_type": "1", "fr": "", "default_pro": "1", "only_thread_list": "0",
            "eqid": "", "refer": "tieba.baidu.com",
        }
        data = self._request_json("GET", self.MOBILE_FRS_URL, params=params, headers=headers)
        if not _ok(data.get("errno")):
            raise TiebaError(f"手机端列表失败: {data.get('errmsg') or data}")
        threads = (data.get("data") or {}).get("thread_list") or []
        out = []
        for t in threads:
            author = t.get("author") or {}
            tid = t.get("id") or t.get("tid")
            if not tid:
                continue
            out.append({
                "id": tid,
                "title": t.get("title") or "",
                "is_top": t.get("is_top"),
                "author_id": author.get("id"),
                "last_time_int": t.get("last_time_int"),
                "_author_name": author.get("name_show") or author.get("name") or "",
            })
        return out

    def get_fid(self, fname: str) -> int:
        """获取贴吧 fid（拉一次列表自动缓存）。"""
        if fname not in self._fid_cache:
            self.get_forum_threads(fname, rn=1)
        return self._fid_cache.get(fname, 0)

    def get_thread_posts(self, tid: int, pn: int = 1, rn: int = 30) -> Tuple[List[dict], int]:
        """获取主题帖楼层。返回 (posts, 总页数)。"""
        result = self._app_request("https://c.tieba.baidu.com/c/f/pb/page", {
            "kz": str(tid),
            "pn": str(pn),
            "rn": str(rn),
            "with_floor": "1",
            "q_type": "2",
        })
        if not _ok(result.get("error_code")):
            raise TiebaError(f"获取帖子内容失败 tid={tid}: {result.get('error_msg') or result}")
        posts = result.get("post_list") or []
        user_map = {u.get("id"): (u.get("name_show") or u.get("name") or "")
                    for u in (result.get("user_list") or [])}
        for post in posts:
            post["_author_name"] = user_map.get(post.get("author_id"), "")
        total_pages = int((result.get("page") or {}).get("total_page") or 1)
        return posts, total_pages

    def get_thread_last_time(self, tid: int) -> int:
        """获取主题帖最后回复时间（unix 秒），失败返回 0。

        用于隐藏帖的新鲜度判断：多页帖子最多拉第 5 页取楼层时间近似，
        避免对超长帖过度请求。
        """
        try:
            posts, total_pages = self.get_thread_posts(tid, pn=1, rn=30)
            if not posts:
                return 0
            last_pn = min(total_pages, 5)
            if last_pn > 1:
                posts, _ = self.get_thread_posts(tid, pn=last_pn, rn=30)
            for post in reversed(posts):
                t = int(post.get("time") or 0)
                if t:
                    return t
        except Exception as exc:
            logger.warning("获取帖子最后回复时间失败 tid=%s: %s", tid, exc)
        return 0

    # ---------- 回复 ----------
    def reply_thread(self, fname: str, tid: int, content: str, fallback_app: bool = True) -> Tuple[bool, str]:
        """回复主题帖（即回复楼主发的帖子）。优先网页接口（返回错误信息明确），失败回退客户端接口。"""
        ok, msg = self._reply_web(fname, tid, content)
        if ok or not fallback_app:
            return ok, msg
        logger.warning("网页接口回复失败(%s)，尝试客户端接口回退", msg)
        return self._reply_app(fname, tid, content)

    def _reply_web(self, fname: str, tid: int, content: str) -> Tuple[bool, str]:
        fid = self.get_fid(fname)
        tbs = self.get_tbs()
        data = {
            "ie": "utf-8",
            "kw": fname,
            "fid": str(fid),
            "tid": str(tid),
            "floor": "1",
            "content": content,
            "tbs": tbs,
        }
        try:
            result = self._request_json("POST", "https://tieba.baidu.com/f/commit/post/add",
                                        data=data,
                                        headers={
                                            "Cookie": self._cookie_str(),
                                            "Referer": f"https://tieba.baidu.com/p/{tid}",
                                            "X-Requested-With": "XMLHttpRequest",
                                        })
        except TiebaError as exc:
            return False, f"网页接口异常: {exc}"
        if not result:
            return False, "网页接口返回空响应"
        if "no" in result:
            no = result.get("no")
            if _ok(no):
                return True, "网页接口 success"
            err = result.get("error") or result.get("err_code") or result.get("data")
            return False, f"no={no} {err}"
        return self._parse_app_result(result)

    def _reply_app(self, fname: str, tid: int, content: str) -> Tuple[bool, str]:
        fid = self.get_fid(fname)
        tbs = self.get_tbs()
        payload = {
            "anonymous": "1",
            "content": content,
            "cookies": f"BDUSS={self.bduss};",
            "fid": str(fid),
            "kw": fname,
            "tbs": tbs,
            "tid": str(tid),
        }
        try:
            result = self._app_request("https://c.tieba.baidu.com/c/p/commit/post/add", payload)
        except Exception as exc:
            return False, f"请求异常: {exc}"
        return self._parse_app_result(result)

    @staticmethod
    def _parse_app_result(result: dict) -> Tuple[bool, str]:
        code = result.get("error_code")
        if _ok(code):
            return True, f"客户端接口 {result.get('error_msg') or 'success'}"
        msg = result.get("error_msg") or result.get("msg") or str(result)
        return False, f"error_code={code} {msg}"
