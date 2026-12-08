#!/usr/bin/env python3
"""
任务名称
name: Telegram机器人签到
定时规则
cron: 12 0 * * *
"""

from __future__ import annotations

import asyncio
import builtins
import inspect
import os
import random
import re
import sys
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
FAILURE_HINTS = ("失败", "错误", "异常", "未绑定", "请先登录", "error", "failed")


@dataclass
class BotTask:
    bot: str
    mode: str  # "text" | "button"
    command: str
    button_text: str = ""
    remark: str = ""

    @property
    def display_name(self) -> str:
        if self.remark and self.remark != self.bot:
            return f"{self.remark} ({self.bot})"
        return self.bot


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
        if toast and toast not in joined:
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


def is_apparent_failure(reply_summary: str) -> bool:
    # 若包含明确已签或成功字样则视为正常
    if any(ok_word in reply_summary for ok_word in ("签到成功", "已签", "重复签到", "明天再来", "获得")):
        return False
    lower = reply_summary.lower()
    return any(h in lower for h in FAILURE_HINTS)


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
                else:
                    result = await sign_text_bot(client, task)

                print(f"  -> {result}")
                if is_apparent_failure(result):
                    failures += 1
                    lines.append(f"⚠️ {task.display_name}\n{result}")
                else:
                    lines.append(f"✅ {task.display_name}\n{result}")
            except FloodWaitError as exc:
                failures += 1
                msg = f"触发 Telegram 限流，需等待 {exc.seconds} 秒"
                print(f"  -> ❌ {msg}", file=sys.stderr)
                lines.append(f"❌ {task.display_name}\n{msg}")
            except Exception as exc:
                failures += 1
                msg = str(exc)
                print(f"  -> ❌ {msg}", file=sys.stderr)
                lines.append(f"❌ {task.display_name}\n{msg}")
    finally:
        await client.disconnect()

    title = "Telegram 机器人签到异常" if failures else "Telegram 机器人签到完成"
    send_ql_notify(title, "\n\n".join(lines))
    return 1 if failures else 0


def main() -> None:
    try:
        code = asyncio.run(run_all())
        sys.exit(code)
    except Exception as exc:
        err = str(exc)
        print(f"Telegram 机器人签到执行失败：{err}", file=sys.stderr)
        send_ql_notify("Telegram 签到配置异常", err)
        sys.exit(1)


if __name__ == "__main__":
    main()
