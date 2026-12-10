#!/usr/bin/env python3
"""
任务名称
name: Telegram机器人签到
定时规则
cron: 8 0 * * *
"""

from __future__ import annotations

import asyncio
import base64
import builtins
import inspect
import json
import os
import random
import re
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, List, Optional, Tuple

from telethon import TelegramClient
from telethon.errors import (
    BotResponseTimeoutError,
    DataInvalidError,
    FloodWaitError,
    MessageIdInvalidError,
)
from telethon.sessions import StringSession

DEVICE_PARAMS = {
    "device_model": "QingLong Checkin",
    "system_version": "Linux 6.1",
    "app_version": "2.1.0",
    "lang_code": "zh-hans",
    "system_lang_code": "zh-hans",
}

EXPIRED_HINTS = ("过期", "失效", "重新", "刷新", "expired", "invalid", "timeout")
FAILURE_HINTS = ("失败", "错误", "异常", "未绑定", "请先登录", "error", "failed", "回答错误", "验证失败", "超时")


@dataclass
class BotTask:
    bot: str
    mode: str  # "text" | "button" | "vision"
    command: str
    button_text: str = ""
    remark: str = ""

    @property
    def display_name(self) -> str:
        if self.remark and self.remark != self.bot:
            return f"{self.remark} ({self.bot})"
        return self.bot

    @property
    def short_label(self) -> str:
        return self.remark if self.remark else self.bot


def _call_qlapi(method_name: str, payload: Any) -> Any:
    qlapi = getattr(builtins, "QLAPI", None)
    fn = getattr(qlapi, method_name, None) if qlapi is not None else None
    if fn is None:
        return None
    res = fn(payload)
    if inspect.isawaitable(res):
        try:
            loop = asyncio.get_event_loop()
            if not loop.is_running():
                return loop.run_until_complete(res)
        except Exception:
            pass
    return res


def send_ql_notify(title: str, content: str) -> None:
    try:
        res = _call_qlapi("systemNotify", {"title": title, "content": content})
        if isinstance(res, dict):
            code = res.get("code")
            if code is not None and code != 200:
                raise RuntimeError(res.get("message") or f"systemNotify 返回 {code}")
            print("青龙系统推送已提交")
            return
        if res is not None:
            print("青龙系统推送已提交")
            return
    except Exception as exc:
        print(f"QLAPI.systemNotify 调用异常，尝试兼容 notify.py：{exc}", file=sys.stderr)

    for candidate in ("/ql/data/scripts", os.path.dirname(os.path.abspath(__file__))):
        if candidate not in sys.path:
            sys.path.insert(0, candidate)
    try:
        import notify  # type: ignore

        notify.send(title, content)
        print("青龙兼容推送已提交")
    except Exception as exc:
        print(f"青龙推送失败：{exc}", file=sys.stderr)


def get_env_value(name: str) -> str:
    val = os.environ.get(name, "").strip()
    if val:
        return val
    try:
        res = _call_qlapi("getEnvs", {"searchValue": name})
        items = res.get("data", []) if isinstance(res, dict) else (res or [])
        for item in items:
            if (
                isinstance(item, dict)
                and str(item.get("name", "")).strip() == name
                and int(item.get("status", 0) or 0) == 0
            ):
                v = str(item.get("value", "")).strip()
                if v:
                    return v
    except Exception:
        pass
    return ""


def parse_bot_line(raw_line: str, remark: str = "") -> Optional[BotTask]:
    line = raw_line.strip()
    if not line or line.startswith("#"):
        return None
    parts = [p.strip() for p in line.split("|")]
    if len(parts) < 2:
        raise ValueError(f"机器人配置格式错误（至少需要 2 列）：{raw_line}")

    bot = parts[0]
    if not bot.startswith("@") and not bot.lstrip("-").isdigit():
        bot = "@" + bot

    second_lower = parts[1].lower()
    if second_lower in ("vision", "captcha", "img", "看图", "图像"):
        cmd = parts[2] if len(parts) >= 3 and parts[2] else "/checkin"
        btn_txt = parts[3] if len(parts) >= 4 else ""
        return BotTask(bot=bot, mode="vision", command=cmd, button_text=btn_txt, remark=remark.strip())

    if second_lower in ("button", "btn", "click", "按钮"):
        cmd = parts[2] if len(parts) >= 3 and parts[2] else "/start"
        btn_txt = parts[3] if len(parts) >= 4 and parts[3] else "签到"
        return BotTask(bot=bot, mode="button", command=cmd, button_text=btn_txt, remark=remark.strip())

    if second_lower in ("text", "cmd", "command", "文字", "指令"):
        if len(parts) < 3 or not parts[2]:
            raise ValueError(f"text 模式缺少要发送的指令：{raw_line}")
        btn_txt = parts[3] if len(parts) >= 4 else ""
        return BotTask(bot=bot, mode="text", command=parts[2], button_text=btn_txt, remark=remark.strip())

    # 兼容两列简写：@SomeBot | /checkin
    return BotTask(bot=bot, mode="text", command=parts[1], remark=remark.strip())


def load_bot_tasks() -> List[BotTask]:
    tasks: List[BotTask] = []
    used_qlapi = False
    try:
        res = _call_qlapi("getEnvs", {"searchValue": "TG_SIGN_BOT"})
        if isinstance(res, dict) and isinstance(res.get("data"), list):
            used_qlapi = True
            for item in res["data"]:
                if not isinstance(item, dict):
                    continue
                if str(item.get("name", "")).strip() != "TG_SIGN_BOT":
                    continue
                if int(item.get("status", 0) or 0) != 0:
                    continue
                remark = str(item.get("remarks") or "").strip()
                value = str(item.get("value") or "")
                for line in value.splitlines():
                    task = parse_bot_line(line, remark=remark)
                    if task:
                        tasks.append(task)
    except Exception as exc:
        print(f"读取 QLAPI 环境变量异常，回退环境变量读取：{exc}", file=sys.stderr)

    if not tasks and not used_qlapi:
        raw = os.environ.get("TG_SIGN_BOT", "")
        for chunk in re.split(r"[&\n]+", raw):
            task = parse_bot_line(chunk)
            if task:
                tasks.append(task)

    return tasks


def compact_text(text: str) -> str:
    lines = [re.sub(r"\s+", " ", ln).strip() for ln in text.strip().splitlines()]
    lines = [ln for ln in lines if ln]
    if not lines:
        return "（无文本内容）"
    return " | ".join(lines[:6])


def find_callback_button(msg: Any, keyword: str) -> Optional[Any]:
    if not getattr(msg, "buttons", None):
        return None
    kw = keyword.strip().lower()
    for row in msg.buttons:
        for btn in row:
            # 仅匹配标准内联回调按钮（MessageButton.data 非空，自动排除 WebApp / 外链 URL 按钮）
            raw_btn = getattr(btn, "button", None)
            has_cb_data = (
                getattr(btn, "data", None) is not None
                or getattr(raw_btn, "data", None) is not None
            )
            if not has_cb_data:
                continue
            txt = (getattr(btn, "text", "") or "").strip()
            if kw in txt.lower():
                return btn
    return None


def extract_callback_buttons(msg: Any) -> List[Tuple[str, Any]]:
    result: List[Tuple[str, Any]] = []
    if not getattr(msg, "buttons", None):
        return result
    for row in msg.buttons:
        for btn in row:
            raw_btn = getattr(btn, "button", None)
            has_cb_data = (
                getattr(btn, "data", None) is not None
                or getattr(raw_btn, "data", None) is not None
            )
            if not has_cb_data:
                continue
            txt = (getattr(btn, "text", "") or "").strip()
            if txt:
                result.append((txt, btn))
    return result


def has_image_media(msg: Any) -> bool:
    if getattr(msg, "photo", None) is not None:
        return True
    doc = getattr(msg, "document", None)
    if doc is not None and str(getattr(doc, "mime_type", "")).startswith("image/"):
        return True
    return False


async def fetch_new_bot_reply(
    client: TelegramClient,
    entity: Any,
    after_msg_id: int,
    timeout: float = 12.0,
    settle_delay: float = 1.3,
) -> List[Any]:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        msgs = await client.get_messages(entity, limit=6, min_id=after_msg_id)
        bot_msgs = [m for m in reversed(msgs) if not m.out]
        if bot_msgs:
            await asyncio.sleep(settle_delay)
            msgs2 = await client.get_messages(entity, limit=8, min_id=after_msg_id)
            bot_msgs2 = [m for m in reversed(msgs2) if not m.out]
            return bot_msgs2 or bot_msgs
        await asyncio.sleep(0.8)
    return []


async def fast_fetch_vision_reply(
    client: TelegramClient,
    entity: Any,
    after_msg_id: int,
    timeout: float = 12.0,
) -> List[Any]:
    """专为限时看图验证码设计的高频轮询：一旦出现带图+带按钮的消息立即返回，零多余等待"""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    first_seen_at: Optional[float] = None

    while loop.time() < deadline:
        msgs = await client.get_messages(entity, limit=6, min_id=after_msg_id)
        bot_msgs = [m for m in reversed(msgs) if not m.out]
        if bot_msgs:
            # 如果已经拿到了带图片和回调按钮的验证码消息，分秒必争直接返回！
            for m in reversed(bot_msgs):
                if has_image_media(m) and extract_callback_buttons(m):
                    return bot_msgs
            # 如果只收到了纯文字（可能是“正在生成验证码...”或“今日已签到”），最多再等 0.8 秒确认没有后续图片
            if first_seen_at is None:
                first_seen_at = loop.time()
            elif loop.time() - first_seen_at >= 0.8:
                return bot_msgs
        await asyncio.sleep(0.3)
    return []


async def click_and_collect(
    client: TelegramClient,
    entity: Any,
    panel_msg: Any,
    target_btn: Any,
    latest_id: int,
    wait_seconds: float = 6.5,
) -> Tuple[str, str]:
    orig_text = panel_msg.raw_text or ""
    try:
        cb_ans = await target_btn.click()
    except (MessageIdInvalidError, DataInvalidError, BotResponseTimeoutError) as exc:
        return "expired", f"按钮不可用或超时（{type(exc).__name__}）"

    toast = (getattr(cb_ans, "message", None) or "").strip()
    effective_wait = 2.2 if toast else wait_seconds
    bot_msgs = await fetch_new_bot_reply(
        client, entity, after_msg_id=latest_id, timeout=effective_wait, settle_delay=1.0
    )
    if bot_msgs:
        texts = [compact_text(m.raw_text or "") for m in bot_msgs if (m.raw_text or "").strip()]
        joined = " ; ".join(texts) if texts else "收到机器人响应"
        norm_toast = re.sub(r"[^\w\u4e00-\u9fff]+", "", toast)
        norm_joined = re.sub(r"[^\w\u4e00-\u9fff]+", "", joined)
        if toast and norm_toast and norm_toast not in norm_joined:
            joined = f"{joined}（提示：{toast}）"
        return "ok", joined

    if toast:
        lower_toast = toast.lower()
        if any(h in lower_toast for h in EXPIRED_HINTS):
            return "expired", toast
        return "ok", f"弹窗提示：{toast}"

    # 检查机器人是否直接原地编辑了原面板消息
    try:
        refreshed = await client.get_messages(entity, ids=panel_msg.id)
        if refreshed and (refreshed.raw_text or "") != orig_text:
            return "ok", compact_text(refreshed.raw_text or "")
    except Exception:
        pass

    return "expired", "点击旧面板按钮后无任何新消息或提示响应"


async def sign_button_bot(client: TelegramClient, task: BotTask) -> str:
    entity = await client.get_entity(task.bot)
    history = await client.get_messages(entity, limit=50)
    latest_id = history[0].id if history else 0

    # 1. 优先复用最近历史记录中的内联签到按钮
    for msg in history:
        if msg.out:
            continue
        btn = find_callback_button(msg, task.button_text)
        if btn is not None:
            status, detail = await click_and_collect(client, entity, msg, btn, latest_id)
            if status == "ok":
                return f"[复用面板] {detail}"
            print(f"{task.bot} 历史面板不可复用（{detail}），发送 {task.command} 重新唤出面板...")
            break

    # 2. 兜底发送面板指令唤出新面板再点击
    sent = await client.send_message(entity, task.command)
    bot_msgs = await fetch_new_bot_reply(client, entity, after_msg_id=sent.id, timeout=14.0, settle_delay=1.0)
    if not bot_msgs:
        raise RuntimeError(f"发送 {task.command} 后超时未收到机器人回复")

    new_latest_id = max(m.id for m in bot_msgs)
    for msg in reversed(bot_msgs):
        btn = find_callback_button(msg, task.button_text)
        if btn is not None:
            await asyncio.sleep(0.8)
            status, detail = await click_and_collect(
                client, entity, msg, btn, new_latest_id, wait_seconds=8.0
            )
            if status == "ok":
                return f"[新面板] {detail}"
            raise RuntimeError(f"新面板点击「{task.button_text}」仍未成功：{detail}")

    # 若发送兜底指令后直接返回了文本结果（无按钮）
    fallback_txt = " ; ".join(compact_text(m.raw_text or "") for m in bot_msgs if (m.raw_text or "").strip())
    raise RuntimeError(f"机器人回复中未找到「{task.button_text}」按钮，回复内容：{fallback_txt}")


async def sign_text_bot(client: TelegramClient, task: BotTask) -> str:
    entity = await client.get_entity(task.bot)
    sent = await client.send_message(entity, task.command)
    bot_msgs = await fetch_new_bot_reply(client, entity, after_msg_id=sent.id, timeout=15.0, settle_delay=1.5)
    if not bot_msgs:
        raise RuntimeError(f"发送 {task.command} 后 15 秒内未收到回复")

    # 若配置了第 4 列按钮文字（或回复中带有需要二次确认点击的按钮）
    if task.button_text:
        new_latest_id = max(m.id for m in bot_msgs)
        for msg in reversed(bot_msgs):
            btn = find_callback_button(msg, task.button_text)
            if btn is not None:
                await asyncio.sleep(0.8)
                status, detail = await click_and_collect(
                    client, entity, msg, btn, new_latest_id, wait_seconds=8.0
                )
                if status == "ok":
                    return detail
                raise RuntimeError(f"二次点击按钮「{task.button_text}」失败：{detail}")

    texts = [compact_text(m.raw_text or "") for m in bot_msgs if (m.raw_text or "").strip()]
    return " ; ".join(texts) if texts else "收到非文本回复"


def ask_vision_llm(img_bytes: bytes, options: List[str], caption: str = "") -> str:
    api_key = get_env_value("TG_VISION_API_KEY")
    api_base = get_env_value("TG_VISION_API_BASE") or "https://open.bigmodel.cn/api/paas/v4"
    model = get_env_value("TG_VISION_MODEL") or "glm-4v-flash"

    if not api_key:
        raise RuntimeError("缺少 TG_VISION_API_KEY 环境变量，请在青龙环境变量中配置智谱 API Key")

    b64_img = base64.b64encode(img_bytes).decode("utf-8")
    options_str = "、".join(f"「{opt}」" for opt in options)
    hint_line = f"题目提示：{caption}\n" if caption else ""
    prompt = (
        f"{hint_line}"
        f"请观察图片，从以下候选按钮中选出最准确描述图片内容的一项：{options_str}。\n"
        f"只输出你选中的那个按钮文字本身，严禁输出引号、标点或任何解释。"
    )

    url = f"{api_base.rstrip('/')}/chat/completions"
    payload = {
        "model": model,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:image/jpeg;base64,{b64_img}"},
                    },
                ],
            }
        ],
        "temperature": 0.01,
        "max_tokens": 24,
    }

    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
            "User-Agent": "QingLong-TG-Checkin/2.1",
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            resp_data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"视觉模型 API 请求失败 (HTTP {exc.code}): {err_body}") from exc

    answer = (resp_data["choices"][0]["message"]["content"] or "").strip()
    clean_ans = answer.strip("「」\"'‘’“”。.！! \n\t")
    for opt in options:
        if opt == clean_ans:
            return opt
    for opt in options:
        if opt in clean_ans or clean_ans in opt:
            return opt
    raise RuntimeError(f"AI 返回「{answer}」未能匹配任何候选按钮 {options}")


async def sign_vision_bot(client: TelegramClient, task: BotTask) -> str:
    entity = await client.get_entity(task.bot)
    sent = await client.send_message(entity, task.command)
    bot_msgs = await fast_fetch_vision_reply(client, entity, after_msg_id=sent.id, timeout=12.0)
    if not bot_msgs:
        raise RuntimeError(f"发送 {task.command} 后 12 秒内未收到回复")

    # 可选兼容：若配置了第 4 列前置按钮（如先点面板上的“签到”再出图），未配第 4 列则直接跳过此步
    if task.button_text:
        for msg in reversed(bot_msgs):
            entry_btn = find_callback_button(msg, task.button_text)
            if entry_btn is not None:
                prev_latest = max(m.id for m in bot_msgs)
                cb_ans = await entry_btn.click()
                toast = (getattr(cb_ans, "message", None) or "").strip()
                if any(w in toast for w in ("已签", "重复", "明天")):
                    return f"弹窗提示：{toast}"
                new_msgs = await fast_fetch_vision_reply(client, entity, after_msg_id=prev_latest, timeout=5.0)
                if new_msgs:
                    bot_msgs = new_msgs
                else:
                    await asyncio.sleep(0.8)
                    refreshed = await client.get_messages(entity, ids=msg.id)
                    if refreshed:
                        bot_msgs = [refreshed]
                break

    t_start = time.monotonic()
    target_msg = None
    btn_pairs: List[Tuple[str, Any]] = []
    for msg in reversed(bot_msgs):
        pairs = extract_callback_buttons(msg)
        all_btn_text = " ".join(t for t, _ in pairs)
        raw_txt = msg.raw_text or ""
        # 防误触：若机器人返回的是带“今日已签/已签到”的主面板或提示，直接结束，绝不乱点按钮
        if any(w in all_btn_text or w in raw_txt for w in ("今日已签", "已签到", "重复签到", "明天再来")):
            return compact_text(raw_txt) if raw_txt.strip() else f"检测到已签状态（{all_btn_text}）"

        if has_image_media(msg) and pairs:
            target_msg = msg
            btn_pairs = pairs
            break

    if target_msg is None:
        texts = [compact_text(m.raw_text or "") for m in bot_msgs if (m.raw_text or "").strip()]
        summary = " ; ".join(texts) if texts else "未检测到验证图片及内联按钮"
        if any(w in summary for w in ("已签", "重复", "明天", "成功", "获得")):
            return summary
        raise RuntimeError(f"未收到图片验证码面板，机器人回复：{summary}")

    # 排除非答案类的控制按钮，避免干扰 AI 四选一
    ignore_kws = ("刷新", "换一张", "取消", "关闭", "返回", "放弃")
    valid_pairs = [(t, b) for t, b in btn_pairs if not any(k in t for k in ignore_kws)]
    if valid_pairs:
        btn_pairs = valid_pairs

    img_bytes = await client.download_media(target_msg, file=bytes)
    if not img_bytes:
        raise RuntimeError("下载验证码图片失败（内容为空）")

    options = [txt for txt, _ in btn_pairs]
    caption = compact_text(target_msg.raw_text or "") if (target_msg.raw_text or "").strip() else ""

    loop = asyncio.get_running_loop()
    chosen_text = await loop.run_in_executor(None, ask_vision_llm, img_bytes, options, caption)

    chosen_btn = next(btn for txt, btn in btn_pairs if txt == chosen_text)
    # 若下载+AI识图总耗时不足 0.8 秒，补齐一点微停顿防外挂检测；若已超过 0.8 秒则立刻点击不浪费一毫秒
    elapsed = time.monotonic() - t_start
    if elapsed < 0.8:
        await asyncio.sleep(0.8 - elapsed)

    total_cost = time.monotonic() - t_start
    print(f"  -> [AI识图] 候选: {options} | 命中: {chosen_text} (耗时 {total_cost:.2f}s)")

    new_latest_id = max(m.id for m in bot_msgs)
    status, detail = await click_and_collect(
        client, entity, target_msg, chosen_btn, new_latest_id, wait_seconds=6.5
    )
    if status == "ok":
        return f"[识图:{chosen_text} | {total_cost:.1f}s] {detail}"
    raise RuntimeError(f"点击识图按钮「{chosen_text}」后未获确认：{detail}")


def is_apparent_failure(reply_summary: str) -> bool:
    # 若包含明确已签或成功字样则视为正常
    if any(ok_word in reply_summary for ok_word in ("签到成功", "已签", "重复签到", "明天再来", "获得")):
        return False
    lower = reply_summary.lower()
    return any(h in lower for h in FAILURE_HINTS)


def submit_or_fallback_notify(
    status: str,
    items: List[dict],
    mark_read_bots: List[str],
    fallback_title: str,
    fallback_body: str,
) -> None:
    script_dir = os.path.dirname(os.path.abspath(__file__))
    if script_dir not in sys.path:
        sys.path.insert(0, script_dir)
    try:
        import checkin_push_ql  # type: ignore

        checkin_push_ql.submit_report(
            {
                "source": "tg_bot",
                "category": "Telegram 机器人",
                "name": "Telegram 机器人",
                "order": 30,
                "status": status,
                "items": items,
                "mark_read_bots": mark_read_bots,
            }
        )
        return
    except Exception as exc:
        print(f"提交统一汇总队列失败，回退单独通知：{exc}", file=sys.stderr)
    send_ql_notify(fallback_title, fallback_body)


async def mark_bot_read_safely(client: TelegramClient, bot_ref: str) -> bool:
    try:
        await client.send_read_acknowledge(
            bot_ref, max_id=0, clear_mentions=True, clear_reactions=True
        )
        return True
    except Exception as exc:
        print(f"  -> 标记 {bot_ref} 已读时忽略异常：{exc}", file=sys.stderr)
        return False


async def run_all() -> int:
    api_id_raw = get_env_value("TG_SIGN_API_ID")
    api_hash = get_env_value("TG_SIGN_API_HASH")
    session_str = get_env_value("TG_SIGN_SESSION")

    if not api_id_raw or not api_hash or not session_str:
        raise RuntimeError(
            "缺少 Telegram 凭证环境变量，请在青龙环境变量中检查 TG_SIGN_API_ID、TG_SIGN_API_HASH、TG_SIGN_SESSION"
        )

    tasks = load_bot_tasks()
    if not tasks:
        raise RuntimeError("未找到任何启用的 TG_SIGN_BOT 环境变量配置")

    no_jitter = os.environ.get("TG_SIGN_NO_JITTER", "").strip() == "1"
    jitter_max = int(os.environ.get("TG_SIGN_JITTER_MAX", "25") or "0")
    if not no_jitter and jitter_max > 0:
        delay = random.uniform(3.0, float(jitter_max))
        print(f"防风控随机延迟 {delay:.1f} 秒后开始执行...")
        await asyncio.sleep(delay)

    print(f"Telegram 机器人签到开始，共 {len(tasks)} 个机器人")
    client = TelegramClient(
        StringSession(session_str),
        int(api_id_raw),
        api_hash,
        **DEVICE_PARAMS,
    )

    failures = 0
    lines: List[str] = []
    report_items: List[dict] = []
    succeeded_bots: List[str] = []

    await client.connect()
    try:
        if not await client.is_user_authorized():
            raise RuntimeError("TG_SIGN_SESSION 会话已失效或未授权，请重新扫码更新 TG_SIGN_SESSION")

        me = await client.get_me()
        me_label = f"{getattr(me, 'first_name', '') or ''} (@{getattr(me, 'username', None) or me.id})".strip()
        print(f"当前登录账号：{me_label}")

        for idx, task in enumerate(tasks):
            if idx > 0:
                await asyncio.sleep(random.uniform(2.0, 4.5))
            print(f"[{idx + 1}/{len(tasks)}] 正在签到：{task.display_name} (mode={task.mode})")
            try:
                if task.mode == "button":
                    result = await sign_button_bot(client, task)
                elif task.mode == "vision":
                    result = await sign_vision_bot(client, task)
                else:
                    result = await sign_text_bot(client, task)

                print(f"  -> {result}")
                if is_apparent_failure(result):
                    failures += 1
                    lines.append(f"⚠️ {task.display_name}\n{result}")
                    report_items.append(
                        {"status": "warn", "label": task.display_name, "detail": result}
                    )
                else:
                    lines.append(f"✅ {task.display_name}\n{result}")
                    report_items.append(
                        {"status": "ok", "label": task.display_name, "detail": result}
                    )
                    succeeded_bots.append(task.bot)
                    await asyncio.sleep(0.5)
                    await mark_bot_read_safely(client, task.bot)
            except FloodWaitError as exc:
                failures += 1
                msg = f"触发 Telegram 限流，需等待 {exc.seconds} 秒"
                print(f"  -> ❌ {msg}", file=sys.stderr)
                lines.append(f"❌ {task.display_name}\n{msg}")
                report_items.append(
                    {"status": "error", "label": task.display_name, "detail": msg}
                )
            except Exception as exc:
                failures += 1
                msg = str(exc)
                print(f"  -> ❌ {msg}", file=sys.stderr)
                lines.append(f"❌ {task.display_name}\n{msg}")
                report_items.append(
                    {"status": "error", "label": task.display_name, "detail": msg}
                )

        # 结束前对所有签到成功的机器人再做一次兜底已读确认，确保延迟到达的附加回复也被清除未读角标
        if succeeded_bots:
            await asyncio.sleep(0.8)
            read_ok = 0
            for bot_ref in dict.fromkeys(succeeded_bots):
                if await mark_bot_read_safely(client, bot_ref):
                    read_ok += 1
            print(f"已将 {read_ok} 个签到成功的机器人对话标记为已读")
    finally:
        await client.disconnect()

    title = "Telegram 机器人签到异常" if failures else "Telegram 机器人签到完成"
    submit_or_fallback_notify(
        status="error" if failures else "ok",
        items=report_items,
        mark_read_bots=list(dict.fromkeys(succeeded_bots)),
        fallback_title=title,
        fallback_body="\n\n".join(lines),
    )
    return 1 if failures else 0


def main() -> None:
    try:
        code = asyncio.run(run_all())
        sys.exit(code)
    except Exception as exc:
        err = str(exc)
        print(f"Telegram 机器人签到执行失败：{err}", file=sys.stderr)
        submit_or_fallback_notify(
            status="error",
            items=[{"status": "error", "label": "Telegram 签到配置", "detail": err}],
            mark_read_bots=[],
            fallback_title="Telegram 签到配置异常",
            fallback_body=err,
        )
        sys.exit(1)


if __name__ == "__main__":
    main()