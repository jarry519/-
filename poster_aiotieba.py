# -*- coding: utf-8 -*-
"""使用 aiotieba（现代客户端协议，与浏览器同款加密）发回帖。

替代已失效的旧表单发帖接口（旧接口对脚本请求一律返回"用户没有权限"）。
注意：add_post 为高风险接口，官方标注高频率调用可能导致账号被封，
务必配合 config 中的 MAX_WARN_PER_DAY / MIN_REPLY_INTERVAL 限频。
"""
from __future__ import annotations

import asyncio
from typing import Tuple


async def _reply(bduss: str, stoken: str, fname: str, tid: int, content: str) -> Tuple[bool, str]:
    import aiotieba

    async with aiotieba.Client(bduss, stoken) as client:
        result = await client.add_post(fname, tid, content)
        if result.err is None:
            return True, "aiotieba add_post success"
        return False, str(result.err)


def reply_thread_aiotieba(bduss: str, stoken: str, fname: str, tid: int, content: str) -> Tuple[bool, str]:
    """同步入口：发一条回帖。返回 (是否成功, 说明)。"""
    try:
        return asyncio.run(_reply(bduss, stoken, fname, tid, content))
    except Exception as exc:
        return False, f"aiotieba 异常: {exc}"
