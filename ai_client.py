# -*- coding: utf-8 -*-
"""DeepSeek AI 客户端：识别广告回复 + 生成提醒文案。

调用 DeepSeek Chat Completions 接口（OpenAI 兼容协议）。
所有失败场景都会降级：判定失败按"非广告"处理，文案生成失败回退模板。
"""
from __future__ import annotations

import logging
import time
from typing import Optional

import requests

import config

logger = logging.getLogger("ai")

API_URL = "https://api.deepseek.com/chat/completions"

_SYSTEM = "你是一个贴吧内容安全助手，回复简洁准确，不要输出多余内容。"


def _chat(prompt: str, max_tokens: int = 300, temperature: float = 0.3) -> str:
    """调用一次 DeepSeek chat completions，返回模型回复文本。

    失败时重试一次，仍失败则抛 RuntimeError（由调用方降级处理）。
    """
    key = getattr(config, "DEEPSEEK_API_KEY", "") or ""
    if not key:
        raise RuntimeError("未配置 DEEPSEEK_API_KEY")
    payload = {
        "model": getattr(config, "DEEPSEEK_MODEL", "deepseek-chat"),
        "messages": [
            {"role": "system", "content": _SYSTEM},
            {"role": "user", "content": prompt},
        ],
        "max_tokens": max_tokens,
        "temperature": temperature,
        "stream": False,
    }
    headers = {
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
    }
    timeout = getattr(config, "DEEPSEEK_TIMEOUT", 30)
    last_exc = None
    for attempt in range(2):
        try:
            resp = requests.post(API_URL, json=payload, headers=headers, timeout=timeout)
            resp.raise_for_status()
            data = resp.json()
            return (data["choices"][0]["message"]["content"] or "").strip()
        except (requests.RequestException, KeyError, ValueError, IndexError) as exc:
            last_exc = exc
            logger.warning("DeepSeek 调用失败(第%d次): %s", attempt + 1, exc)
            if attempt == 0:
                time.sleep(1)
    raise RuntimeError(f"DeepSeek 调用失败: {last_exc}")


def is_ad_reply(username: str, content: str) -> Optional[bool]:
    """用 AI 判断一条回复是否属于需要提醒的广告/引流。

    返回 True(广告) / False(非广告)；AI 调用失败返回 None（由调用方按关键词判定兜底）。
    判定规则内置了排除项：卖二手机器/闲置/回收交易不算广告，不需提醒。
    """
    prompt = (
        "请判断下面这条百度贴吧回复是否需要发防广告提醒。\n"
        "铁律1：只要是在卖二手机器/二手物品/回收（内容包含“二手”“回收”“闲置”“出”+物品），一律回答：否。"
        "即使带了微信、V信，也属于正常二手交易，不提醒。\n"
        "铁律2：正常的技术讨论和推荐，回答：否。\n"
        "铁律3：修机师傅/修机林哥/修机哥等修机引流、“关注我/关注里的师傅”等关注引流、"
        "华强北推荐/华强北买手表/华强北手表等华强北模板话术、以及非二手类营销导流（加微信私聊交易、低价诱惑），回答：是。\n"
        "铁律4：只是提到“华强北”“修机”等词，但没有任何具体产品、价格、加微信等交易/导流内容"
        "（如“华强北。。。阿妹离”这种调侃、吐槽、无语、疑问），回答：否。\n"
        f"回复者用户名：{username}\n"
        f"回复内容：{content}\n"
        "只回答一个字：是 或 否。"
    )
    try:
        answer = _chat(prompt, max_tokens=10, temperature=0)
    except RuntimeError as exc:
        logger.warning("AI 判定失败: %s", exc)
        return None
    result = answer.startswith("是")
    logger.info("AI 判定 [%s] 内容[%s...] -> %s", username, content[:30],
                "广告" if result else "非广告")
    return result


def generate_warning(ad_content: str, ad_names: str, category: str = "") -> str:
    """用 AI 生成一条提醒文案正文（不含固定后缀/CTA）。失败返回空串由调用方回退模板。

    ad_content: 命中广告的回复内容（供 AI 参考）
    ad_names:   广告账号用户名（可多个，顿号分隔）
    category:   广告类别关键词（要求文案自然提及，便于防重复自检）
    """
    category_hint = f"\n请在文案中自然地提到广告类型（如：{category}）。" if category else ""
    prompt = (
        "你是一位贴吧热心吧友。楼下的回复被识别为广告引流，请用一段自然、真诚、简洁的话提醒楼主和吧友不要上当。要求：\n"
        "1. 开头就点明这是广告提醒；\n"
        "2. 说明这是引流套路，建议走品牌官方售后或正规渠道，不要私下转账；\n"
        "3. 口吻像普通吧友，不要提到AI，不要用“据悉/根据/经查”等生硬词；\n"
        "4. 必须明确点名发广告的账号（如：发广告的是“修机林哥”），让楼主知道具体是谁；\n"
        "5. 不超过80字。" + category_hint + "\n"
        f"被识别的广告回复：{ad_content}\n"
        f"广告账号：{ad_names}"
    )
    try:
        text = _chat(prompt, max_tokens=200, temperature=0.7)
    except RuntimeError as exc:
        logger.warning("AI 生成文案失败，回退模板: %s", exc)
        return ""
    return text
