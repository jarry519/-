# -*- coding: utf-8 -*-
"""DeepSeek AI 客户端：识别广告回复 + 生成提醒文案。

调用 DeepSeek Chat Completions 接口（OpenAI 兼容协议）。
所有失败场景都会降级：判定失败按"非广告"处理，文案生成失败回退模板。
"""
from __future__ import annotations

import logging
import re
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
        "华强北推荐/华强北买手表/华强北手表等华强北模板话术、"
        "诱导去任何平台（京东/淘宝/pdd/抖音/闲鱼等）搜索特定店铺/商家/关键词/优惠码来获得优惠"
        "（如“去京东搜XX店铺有优惠”“去pdd搜XX关键词领券”“搜学生特惠333”“京东sou/京东so”等，"
        "“搜”也常写成拼音 sou/so；只要诱导搜索就能获得优惠/便宜/领券/福利，一律广告；"
        "仅建议去平台看某具体型号/产品比价、没有优惠诱导的不算）、"
        "以“XX工作室”名义出电脑/卖机/揽客的营销（如“XX工作室出电脑”“工作室出笔记本”“工作室装机”）、"
        "以及非二手类营销导流"
        "（引导私信/私发/私聊交易、加微信、低价诱惑），回答：是。\n"
        "铁律4：只是提到“华强北”“修机”“私信”“京东搜”“搜索”“工作室”“领券”等词，但没有任何具体产品、"
        "价格、加微信、出电脑/揽客等交易/导流内容"
        "（如“华强北。。。阿妹离”这种调侃、吐槽、无语、疑问，或“可以私信我”“私信我就行”"
        "“京东搜一下就能查到”“你可以搜索看看”，以及“去pdd/京东/淘宝看看某型号价格比价”"
        "“下单前记得领券”“领券再买更划算”"
        "这种不诱导搜索特定关键词/店铺/优惠码、不带私聊/加V/导流意图的普通建议；"
        "但如果“领券/优惠”附带诱导去搜索特定关键词/店铺/优惠码，仍按铁律3算广告），回答：否。\n"
        "铁律5：识别时要联想变体——广告号常用拼音、谐音、英文缩写规避关键词"
        "（例如“搜”写成“sou/so”、“微信”写成“wx/vx”、“关注”写成“gz”、“加V”写成“jv”等），"
        "遇到这类写法要结合上下文判断是否仍是同一种广告套路，不要因为写法变体就漏判；"
        "但只有变体词、没有产品/价格/导流内容时仍按铁律4判非广告。\n"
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


def find_ad_replies(replies: list, op_text: str = "") -> Optional[list]:
    """用 AI 一次性判断整个帖子的回复里哪些是广告，返回广告条目的下标（0 基）。

    相比逐条判定：每个帖子只调一次 AI，调用量骤减，且 AI 能看到完整上下文、判断更准。
    replies: [(floor, username, content), ...]（已排除楼主楼层与自己楼层）
    op_text: 楼主正文（供上下文参考，可不传）
    失败或解析失败返回 None（调用方按无广告处理）。
    注意：列表里用真实的"楼层号"标注（如"3楼 xxx: …"），并要求 AI 按楼层号回报，
    避免 AI 把"列表第几条"和"楼层号"搞混、点错人。
    """
    floors: list = []
    lines: list = []
    for i, (floor, username, content) in enumerate(replies):
        if floor is None:  # 极少数情况楼层缺失，用列表位置兜底
            floor = i
        floors.append(floor)
        lines.append(f"{floor}楼 {username}: {content[:80]}")
    if not lines:
        return []
    op_hint = f"\n楼主正文：{op_text[:200]}" if op_text else ""
    sample = "\n".join(lines)
    prompt = (
        "下面是一个百度贴吧帖子的所有回复（楼主楼层已排除）" + op_hint
        + "。请判断哪些回复是广告/引流/营销，需要提醒吧友防骗。规则：\n"
        "1. 卖二手机器/二手物品/回收（含“二手”“回收”“闲置”“出”+物品）是正常交易，不算广告；\n"
        "2. 正常的技术讨论、推荐、调侃、疑问不算广告；单纯建议去pdd/京东/淘宝等平台"
        "看某具体型号/产品比价、提醒领平台优惠券（如“记得领券”“下单前领券”）、"
        "不诱导搜索特定关键词/店铺/优惠码、不带私聊/加V/导流的购买建议也不算；\n"
        "3. 以下属于广告：修机师傅/修机林哥等修机引流；“关注我/关注里的师傅”等关注引流；"
        "华强北推荐/华强北手表等华强北模板话术；"
        "诱导去任何平台（京东/淘宝/pdd/抖音/闲鱼等）搜索特定店铺/商家/关键词/优惠码来获得优惠"
        "（如“去京东搜XX店铺有优惠”“去pdd搜XX关键词领券”“搜学生特惠333”“京东sou”等，"
        "“搜”也可能写成拼音 sou/so；只要诱导搜索就能优惠/领券/便宜的一律广告；"
        "仅建议看具体型号比价的不算）；"
        "以“XX工作室”名义出电脑/卖机/揽客；以及非二手类营销导流"
        "（引导私信/私聊交易、加微信、低价诱惑）。\n"
        "4. 识别时要联想变体——广告号常用拼音、谐音、英文缩写规避（如“搜”→“sou/so”、"
        "“微信”→“wx/vx”、“关注”→“gz”等），遇到这类写法结合上下文判断是否仍是广告套路，"
        "不要因写法变体漏判；但只有变体词、没有产品/价格/导流内容的仍不算广告；"
        "只是说“京东搜/sou一下就能查到”“你可以搜索看看”这类普通建议"
        "（没指特定店铺/关键词、没产品没价格没导流）也不算广告。\n"
        "5. 结合上下文：与楼主主题/讨论内容完全无关、像模板硬插进来的回复，更要怀疑是广告"
        "（广告号常到处刷同一条固定话术）；这类无关回复只要带一点营销/引流/优惠特征就判广告；"
        "只是无关的纯闲聊/玩笑/跑题不算广告。\n"
        f"帖子回复：\n{sample}\n"
        "只输出广告回复的楼层号（上面每条开头标注的“xx楼”数字），用英文逗号分隔；"
        "没有就输出：无"
    )
    try:
        answer = _chat(prompt, max_tokens=50, temperature=0)
    except RuntimeError as exc:
        logger.warning("AI 全帖判定失败: %s", exc)
        return None
    if not answer.strip() or "无" in answer:
        return []
    indices = []
    for part in re.split(r"[，,、\s]+", answer):
        if part.isdigit():
            floor = int(part)
            if floor not in floors:
                logger.warning("AI 全帖判定返回的楼层号 %d 不在回复列表里", floor)
                continue
            i = floors.index(floor)
            if i not in indices:
                indices.append(i)
    if not indices:
        logger.warning("AI 全帖判定返回无法解析: %r", answer)
        return []
    return indices


def has_warning_in_posts(replies: list) -> Optional[bool]:
    """用 AI 判断帖子里是否已存在“防广告/防骗提醒”。

    replies: [(作者名, 回复内容), ...]，取最新一部分代表性楼层。
    用于防重复：兼容旧版本发的、没有固定 marker 的提醒文案。
    返回 True(已有提醒) / False(未提醒)；AI 失败返回 None（由调用方按 marker 兜底）。
    """
    sample = "\n".join(
        f"{i + 1}. {name}: {content[:60]}"
        for i, (name, content) in enumerate(replies[-40:])
    )
    prompt = (
        "下面是一个百度贴吧帖子的部分回复。请判断是否已经有人发过“防广告/防骗提醒”——"
        "即提醒大家注意某个账号是广告、是引流、别上当、别被骗、认准官方渠道这类话，"
        "目的在于警示吧友不要上当。注意：\n"
        "- 广告号自己的推广发言、正常讨论、普通提问都不算提醒；\n"
        "- 只要存在一条明确的防骗/防广告提醒就算“是”。\n"
        f"帖子回复：\n{sample}\n"
        "只回答一个字：是 或 否。"
    )
    try:
        answer = _chat(prompt, max_tokens=10, temperature=0)
    except RuntimeError as exc:
        logger.warning("AI 判断已有提醒失败: %s", exc)
        return None
    result = answer.startswith("是")
    logger.info("AI 判断帖子是否已有防广告提醒 -> %s", "已提醒" if result else "未提醒")
    return result


def generate_warning(ad_content: str, ad_names: str, category: str = "",
                     recent_texts: Optional[list] = None) -> str:
    """用 AI 生成一条完整的提醒回复（含自证 marker）。失败返回空串由调用方回退模板。

    AI 模式下整条文案都由 AI 写、不再拼接固定后缀/CTA，避免每条结尾千篇一律。
    ad_content: 命中广告的回复内容（供 AI 参考）
    ad_names:   广告账号用户名（可多个，顿号分隔）
    category:   广告类别关键词（"通用"等非具体类别时不提示）
    recent_texts: 最近发过的提醒文案列表，要求 AI 换说法、避免和这些雷同
    """
    category_hint = ""
    if category and category != "通用":
        category_hint = f"\n请在文案中自然地提到广告类型（如：{category}）。"
    recent_hint = ""
    if recent_texts:
        recent_hint = (
            "\n之前已经发过的提醒文案（请务必换句式、换用词、换说法，不要和这些雷同）：\n"
            + "\n".join(f"{i}. {t[:80]}" for i, t in enumerate(recent_texts, 1)) + "\n"
        )
    prompt = (
        "你是一位贴吧热心吧友。楼下有回复被识别为广告引流，请发一条完整的提醒回复，让楼主和吧友不要上当。要求：\n"
        "1. 开头就点明这是广告提醒；\n"
        "2. 点一句这是引流套路、别私下转账就行；\n"
        "3. 必须明确点名发广告的账号（如：发广告的是“修机林哥”）；\n"
        "4. 口吻自然口语化，像普通吧友发言，不要提到AI，不要用“据悉/根据/经查”等生硬词；\n"
        "5. 话术要多变，每次换句式、换用词、换说法，避免和之前的提醒雷同；\n"
        "6. 结尾用一句短话自证是善意提醒，这句话必须包含“别误杀我”四个字"
        "（例如“好心提醒，别误杀我”）；\n"
        "7. 整条回复尽量简短，不超过40字。" + category_hint + recent_hint + "\n"
        f"被识别的广告回复：{ad_content}\n"
        f"广告账号：{ad_names}"
    )
    try:
        text = _chat(prompt, max_tokens=200, temperature=0.7)
    except RuntimeError as exc:
        logger.warning("AI 生成文案失败，回退模板: %s", exc)
        return ""
    return text
