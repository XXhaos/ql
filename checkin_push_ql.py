#!/usr/bin/env python3
"""
任务名称
name: 签到汇总推送
定时规则
cron: 9 0 * * *
"""

from __future__ import annotations

import argparse
import asyncio
import builtins
import datetime as dt
import fcntl
import glob
import html
import inspect
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
QL_DB_PATH = "/ql/data/db/database.sqlite"
STATE_PATH = (
    "/ql/data/config/checkin_digest_state.json"
    if os.path.isdir("/ql/data/config")
    else os.path.join(SCRIPT_DIR, ".checkin_digest_state.json")
)
STATE_LOCK_PATH = "/tmp/ql_checkin_state.lock"
FLUSH_LOCK_PATH = "/tmp/ql_checkin_flush.lock"

DEVICE_PARAMS = {
    "device_model": "QingLong Checkin",
    "system_version": "Linux 6.1",
    "app_version": "2.1.0",
    "lang_code": "zh-hans",
    "system_lang_code": "zh-hans",
}

CATEGORY_ICONS = {
    "社区与资讯": "🌐",
    "Telegram 机器人": "🤖",
}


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
    if os.path.exists(QL_DB_PATH):
        try:
            conn = sqlite3.connect(f"file:{QL_DB_PATH}?mode=ro", uri=True, timeout=5)
            try:
                row = conn.execute(
                    "SELECT value FROM Envs WHERE name = ? AND status = 0 ORDER BY id DESC LIMIT 1",
                    (name,),
                ).fetchone()
                if row and row[0]:
                    return str(row[0]).strip()
            finally:
                conn.close()
        except Exception:
            pass
    return ""


def _load_state_unlocked() -> Dict[str, Any]:
    if not os.path.exists(STATE_PATH):
        return {"pending": {}, "last_pushed": None, "last_trigger_ts": 0.0, "bot_ids": {}}
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError("invalid state root")
        data.setdefault("pending", {})
        data.setdefault("last_pushed", None)
        data.setdefault("last_trigger_ts", 0.0)
        data.setdefault("bot_ids", {})
        return data
    except Exception:
        return {"pending": {}, "last_pushed": None, "last_trigger_ts": 0.0, "bot_ids": {}}


def _save_state_unlocked(state: Dict[str, Any]) -> None:
    parent = os.path.dirname(STATE_PATH)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp_path = f"{STATE_PATH}.tmp.{os.getpid()}"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    os.replace(tmp_path, STATE_PATH)


class ExclusiveFileLock:
    def __init__(self, path: str, blocking: bool = True):
        self.path = path
        self.blocking = blocking
        self.fd: Optional[int] = None

    def __enter__(self) -> bool:
        self.fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
        flags = fcntl.LOCK_EX if self.blocking else (fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            fcntl.flock(self.fd, flags)
            return True
        except BlockingIOError:
            os.close(self.fd)
            self.fd = None
            return False

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        if self.fd is not None:
            try:
                fcntl.flock(self.fd, fcntl.LOCK_UN)
            except Exception:
                pass
            os.close(self.fd)
            self.fd = None


def is_flush_locked() -> bool:
    with ExclusiveFileLock(FLUSH_LOCK_PATH, blocking=False) as acquired:
        return not acquired


def _get_ql_jwt_and_crons() -> Tuple[Optional[str], List[Dict[str, Any]]]:
    if not os.path.exists(QL_DB_PATH):
        return None, []
    conn = sqlite3.connect(f"file:{QL_DB_PATH}?mode=ro", uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    try:
        jwt_tok = None
        for (info_str,) in conn.execute("SELECT info FROM Auths ORDER BY id DESC").fetchall():
            if not info_str:
                continue
            try:
                info = json.loads(info_str) if isinstance(info_str, str) else {}
                if isinstance(info, dict) and info.get("token"):
                    jwt_tok = info["token"]
                    break
            except Exception:
                pass
        crons = [
            dict(r)
            for r in conn.execute(
                "SELECT id, name, command, schedule, isDisabled, status, log_path FROM Crontabs"
            ).fetchall()
        ]
        return jwt_tok, crons
    finally:
        conn.close()


def _trigger_push_cron_or_bg() -> None:
    try:
        jwt_tok, crons = _get_ql_jwt_and_crons()
        push_cron = next(
            (
                c
                for c in crons
                if "checkin_push_ql.py" in (c.get("command") or "")
                and not c.get("isDisabled")
            ),
            None,
        )
        if jwt_tok and push_cron:
            if int(push_cron.get("status", 1)) == 0:
                return
            req = urllib.request.Request(
                "http://127.0.0.1:5700/api/crons/run",
                data=json.dumps([push_cron["id"]]).encode("utf-8"),
                headers={
                    "Authorization": f"Bearer {jwt_tok}",
                    "Content-Type": "application/json",
                },
                method="PUT",
            )
            with urllib.request.urlopen(req, timeout=8) as resp:
                body = json.loads(resp.read().decode("utf-8"))
                if body.get("code") == 200:
                    print("已自动触发青龙「签到汇总推送」任务")
                    return
    except Exception as exc:
        print(f"通过青龙 API 触发汇总任务失败，回退后台直发：{exc}", file=sys.stderr)

    # 兜底：后台独立子进程延迟汇总推送
    subprocess.Popen(
        [sys.executable, os.path.abspath(__file__), "--flush", "--initial-delay", "4"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    print("已启动后台汇总推送进程")


def submit_report(report: Dict[str, Any]) -> None:
    """统一签到结果接收接口（供 Python 模块直接调用或 --report CLI 调用）。"""
    source = str(report.get("source") or "").strip()
    if not source:
        raise ValueError("report.source 不能为空")

    now = dt.datetime.now()
    entry = {
        "source": source,
        "category": str(report.get("category") or "其他签到").strip(),
        "name": str(report.get("name") or source).strip(),
        "order": int(report.get("order", 50)),
        "status": str(report.get("status") or "ok").strip(),
        "items": list(report.get("items") or []),
        "mark_read_bots": list(report.get("mark_read_bots") or []),
        "date": now.strftime("%Y-%m-%d"),
        "timestamp": time.time(),
    }

    should_trigger = False
    with ExclusiveFileLock(STATE_LOCK_PATH, blocking=True):
        state = _load_state_unlocked()
        # 清理跨天的陈旧未推送缓存，防止隔天旧数据混入
        today_str = entry["date"]
        stale_keys = [
            k
            for k, v in state["pending"].items()
            if isinstance(v, dict) and v.get("date") != today_str
        ]
        for k in stale_keys:
            del state["pending"][k]

        state["pending"][source] = entry

        # 判断是否处于每日 00:08 定时窗口（00:09 由青龙自身的「签到汇总推送」定时触发）
        _, crons = _get_ql_jwt_and_crons()
        scheduled_0009_enabled = any(
            "checkin_push_ql.py" in (c.get("command") or "")
            and not c.get("isDisabled")
            and str(c.get("schedule") or "").strip().startswith("9 0 ")
            for c in crons
        )
        in_daily_0008_window = scheduled_0009_enabled and (
            (now.hour == 0 and now.minute in (7, 8))
            or (now.hour == 0 and now.minute == 9 and now.second < 15)
        )

        if not in_daily_0008_window and not is_flush_locked():
            if time.time() - float(state.get("last_trigger_ts") or 0.0) > 6.0:
                state["last_trigger_ts"] = time.time()
                should_trigger = True

        _save_state_unlocked(state)

    print(f"[{entry['name']}] 签到结果已提交至统一汇总推送队列")
    if should_trigger:
        _trigger_push_cron_or_bg()


def _get_running_checkin_crons() -> List[Dict[str, Any]]:
    _, crons = _get_ql_jwt_and_crons()
    running = []
    for c in crons:
        if c.get("isDisabled"):
            continue
        cmd = c.get("command") or ""
        if "checkin_push_ql.py" in cmd:
            continue
        if "_ql." in cmd and int(c.get("status", 1)) == 0:
            running.append(c)
    return running


def _detect_crashed_unreported_crons(
    pending: Dict[str, Any], window_seconds: float = 600.0
) -> List[Dict[str, Any]]:
    """检测最近 10 分钟内运行失败且未能上报到统一队列的签到任务，防止静默崩溃漏报。"""
    _, crons = _get_ql_jwt_and_crons()
    now_ts = time.time()
    known_cmds = {
        "ithome": "ithome_ql",
        "nodeseek": "nodeseek_ql",
        "tg_bot": "tg_bot_ql",
    }
    reported_markers = {known_cmds.get(src, src) for src in pending.keys()}

    crashed: List[Dict[str, Any]] = []
    for c in crons:
        if c.get("isDisabled"):
            continue
        cmd = c.get("command") or ""
        if "checkin_push_ql.py" in cmd or "_ql." not in cmd:
            continue
        if any(m in cmd for m in reported_markers):
            continue

        # 检查该任务最近日志是否在最近窗口内异常退出
        log_rel = (c.get("log_path") or "").strip("/")
        candidates: List[str] = []
        if log_rel:
            p = os.path.join("/ql/data/log", log_rel)
            if os.path.isfile(p):
                candidates.append(p)
            elif os.path.isdir(p):
                candidates.extend(glob.glob(os.path.join(p, "*.log")))
        if not candidates:
            continue
        latest_log = max(candidates, key=os.path.getmtime)
        if now_ts - os.path.getmtime(latest_log) > window_seconds:
            continue
        try:
            tail = open(latest_log, encoding="utf-8", errors="ignore").read()[-600:]
            if "失败 ❌" in tail or "退出码" in tail:
                crashed.append(
                    {
                        "source": f"crash_{c['id']}",
                        "category": "异常任务",
                        "name": c.get("name") or cmd,
                        "order": 99,
                        "status": "error",
                        "items": [
                            {
                                "status": "error",
                                "label": c.get("name") or cmd,
                                "detail": "任务异常退出且未上报结果，请查看青龙执行日志",
                            }
                        ],
                        "mark_read_bots": [],
                    }
                )
        except Exception:
            pass
    return crashed


def _is_nodemaid_checkin_text(text: str) -> bool:
    t = (text or "").strip()
    if not t:
        return False
    # NodeSeek 官方通知机器人 @nodemaid_bot 的签到推送格式为：“🍗🍗🍗...\n今天的签到收益是5个🍗...”
    if "签到" in t or "🍗" in t:
        # 排除包含“评论了你的帖子 / 给你发了一条私信 / @了我”的论坛互动通知
        if not any(k in t for k in ("私信", "评论了", "@了我", "回复了")):
            return True
    return False


# NodeSeek 脚本报错中「结果不确定」的类型：请求可能已在服务端执行成功，只是脚本没有等到响应
NODESEEK_UNCERTAIN_HINTS = (
    "cloudflare",
    "timeout",
    "超时",
    "浏览器",
    "不可用",
    "http 5",
    "不是 json",
    "econn",
    "socket",
    "network",
)
NODESEEK_DEFAULT_CONFIRM_WAIT = 300.0


def _nodemaid_checkin_summary(text: str) -> str:
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    picked = [ln for ln in lines if "签到" in ln] or lines
    return " ".join(picked)[:120] or "签到成功"


async def _find_today_nodemaid_checkin(
    max_wait: float, since: Optional[dt.datetime] = None
) -> Optional[Tuple[str, dt.datetime]]:
    """在 @nodemaid_bot 中查找今天（本地时区 00:00 之后）的签到收益通知，最多轮询等待 max_wait 秒。"""
    api_id_raw = get_env_value("TG_SIGN_API_ID")
    api_hash = get_env_value("TG_SIGN_API_HASH")
    session_str = get_env_value("TG_SIGN_SESSION")
    if not (api_id_raw and api_hash and session_str):
        print("未配置 TG_SIGN_* 凭证，无法通过 @nodemaid_bot 复核 NodeSeek 签到结果", file=sys.stderr)
        return None

    from telethon import TelegramClient
    from telethon.sessions import StringSession

    if since is None:
        since = dt.datetime.now().astimezone().replace(hour=0, minute=0, second=0, microsecond=0)

    client = TelegramClient(
        StringSession(session_str),
        int(api_id_raw),
        api_hash,
        **DEVICE_PARAMS,
    )
    try:
        await client.connect()
        if not await client.is_user_authorized():
            print("TG_SIGN_SESSION 未授权，无法复核 NodeSeek 签到结果", file=sys.stderr)
            return None
        start = time.monotonic()
        last_log = start
        while True:
            msgs = await client.get_messages("@nodemaid_bot", limit=10)
            for m in msgs:
                if m.out or not _is_nodemaid_checkin_text(m.raw_text or ""):
                    continue
                if m.date.astimezone() >= since:
                    return (m.raw_text or "", m.date.astimezone())
            now_mono = time.monotonic()
            if now_mono - start >= max_wait:
                return None
            if now_mono - last_log >= 30:
                print(f"仍在等待 @nodemaid_bot 的今日签到通知（已等待 {int(now_mono - start)} 秒）...")
                last_log = now_mono
            await asyncio.sleep(5)
    except Exception as exc:
        print(f"通过 @nodemaid_bot 复核 NodeSeek 签到结果时出错：{exc}", file=sys.stderr)
        return None
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass


def _reconcile_nodeseek_with_nodemaid(reports: List[Dict[str, Any]]) -> None:
    """NodeSeek 脚本报错时，以 @nodemaid_bot 的今日签到通知为准复核最终结果（就地修改 reports）。"""
    for rep in reports:
        if rep.get("source") != "nodeseek":
            continue
        items = rep.get("items") or []
        # @nodemaid_bot 只对应绑定的单个 NodeSeek 账号，多账号时无法区分，跳过复核
        if len(items) != 1 or str(items[0].get("status") or "ok") == "ok":
            continue
        item = items[0]
        detail = str(item.get("detail") or "")
        uncertain = any(h in detail.lower() for h in NODESEEK_UNCERTAIN_HINTS)
        try:
            wait_cfg = float(get_env_value("NODESEEK_CONFIRM_WAIT") or NODESEEK_DEFAULT_CONFIRM_WAIT)
        except ValueError:
            wait_cfg = NODESEEK_DEFAULT_CONFIRM_WAIT
        max_wait = max(0.0, wait_cfg) if uncertain else 0.0
        print(
            f"NodeSeek 脚本报告失败，正在通过 @nodemaid_bot 复核今日实际签到结果"
            f"（最多等待 {int(max_wait)} 秒）..."
        )
        found = asyncio.run(_find_today_nodemaid_checkin(max_wait))
        if found:
            text, when = found
            item["status"] = "ok"
            item["detail"] = (
                f"{_nodemaid_checkin_summary(text)}"
                f"（脚本当时未等到响应，已由 @nodemaid_bot 于 {when:%H:%M:%S} 确认签到成功）"
            )
            item["script_error"] = detail
            rep["status"] = "ok"
            mark_bots = list(rep.get("mark_read_bots") or [])
            if "@nodemaid_bot" not in mark_bots:
                mark_bots.append("@nodemaid_bot")
            rep["mark_read_bots"] = mark_bots
            print(f"✅ @nodemaid_bot 已确认 NodeSeek 今日签到成功（{when:%H:%M:%S}），已修正汇总结果")
        elif max_wait > 0:
            item["detail"] = f"{detail}（已等待 {int(max_wait)} 秒，@nodemaid_bot 仍未发送今日签到通知）"
            print("❌ @nodemaid_bot 未发送今日签到通知，维持失败结果")


async def _mark_and_verify_bots_read(
    bots_to_mark: List[str],
    all_mentioned_bots: List[str],
    cached_bot_ids: Dict[str, int],
    wait_for_nodemaid_new_msg: bool,
) -> Dict[str, Any]:
    """对所有签到成功的关联机器人执行未读清理 + 真实未读数复核，并解析所有关联机器人的数字 user_id 供返回栈跳转链接使用。"""
    unique_bots = list(dict.fromkeys(b for b in bots_to_mark if b))
    unique_mentioned = list(dict.fromkeys(b for b in all_mentioned_bots if b))
    bot_ids: Dict[str, int] = {str(k).lower(): int(v) for k, v in (cached_bot_ids or {}).items() if v}
    summary: Dict[str, Any] = {
        "total": len(unique_bots),
        "clean": 0,
        "preserved": [],  # List[str] 例如 "@nodemaid_bot 保留 1 条未读互动"
        "errors": [],     # List[str] 例如 "@xxx: 错误原因"
        "bot_ids": bot_ids,
    }
    need_id_lookup = [b for b in unique_mentioned if b.lower() not in bot_ids]
    if not unique_bots and not need_id_lookup:
        return summary

    api_id_raw = get_env_value("TG_SIGN_API_ID")
    api_hash = get_env_value("TG_SIGN_API_HASH")
    session_str = get_env_value("TG_SIGN_SESSION")
    if not (api_id_raw and api_hash and session_str):
        if unique_bots:
            msg = "缺少 TG_SIGN_* 凭证，无法执行未读清理"
            print(msg, file=sys.stderr)
            summary["errors"].append(msg)
        return summary

    try:
        from telethon import TelegramClient, functions
        from telethon.sessions import StringSession
    except Exception as exc:
        if unique_bots:
            msg = f"Telethon 加载失败：{exc}"
            print(msg, file=sys.stderr)
            summary["errors"].append(msg)
        return summary

    force_nodemaid = get_env_value("TG_READ_NODEMAID_FORCE") == "1"

    client = TelegramClient(
        StringSession(session_str),
        int(api_id_raw),
        api_hash,
        **DEVICE_PARAMS,
    )
    try:
        await client.connect()
        if not await client.is_user_authorized():
            if unique_bots:
                msg = "TG_SIGN_SESSION 会话未授权或已失效"
                print(msg, file=sys.stderr)
                summary["errors"].append(msg)
            return summary

        # 先补齐未缓存的关联机器人数字 user_id（即便某机器人签到失败无需标已读，也为其生成返回栈链接）
        for b in need_id_lookup:
            if b in unique_bots:
                continue
            try:
                ent_only = await client.get_entity(b)
                if getattr(ent_only, "id", None):
                    bot_ids[b.lower()] = int(ent_only.id)
            except Exception:
                pass

        for bot in unique_bots:
            try:
                ent = await client.get_entity(bot)
                if getattr(ent, "id", None):
                    bot_ids[bot.lower()] = int(ent.id)
                is_nodemaid = "nodemaid" in bot.lower()

                # 若 NodeSeek 刚刚完成今日首次签到，等待最多 12 秒让 @nodemaid_bot 推送到达
                if is_nodemaid and wait_for_nodemaid_new_msg:
                    deadline = time.monotonic() + 12.0
                    now_utc = dt.datetime.now(dt.timezone.utc)
                    while time.monotonic() < deadline:
                        recent = await client.get_messages(ent, limit=4)
                        has_fresh_checkin = any(
                            not m.out
                            and _is_nodemaid_checkin_text(m.raw_text or "")
                            and (now_utc - m.date).total_seconds() < 900
                            for m in recent
                        )
                        if has_fresh_checkin:
                            break
                        await asyncio.sleep(1.5)

                peer_dialogs = await client(
                    functions.messages.GetPeerDialogsRequest(peers=[ent])
                )
                if not peer_dialogs.dialogs:
                    summary["errors"].append(f"{bot}: 未获取到会话状态")
                    continue
                dialog = peer_dialogs.dialogs[0]
                unread_count = int(getattr(dialog, "unread_count", 0) or 0)
                read_max_id = int(getattr(dialog, "read_inbox_max_id", 0) or 0)

                if unread_count <= 0:
                    print(f"机器人 {bot} 复核未读数为 0（已读）")
                    summary["clean"] += 1
                    continue

                if is_nodemaid and not force_nodemaid:
                    unread_msgs = await client.get_messages(
                        ent, limit=max(unread_count + 5, 15), min_id=read_max_id
                    )
                    incoming_unread = [m for m in unread_msgs if not m.out and m.id > read_max_id]
                    checkin_msgs = [
                        m for m in incoming_unread if _is_nodemaid_checkin_text(m.raw_text or "")
                    ]
                    if not checkin_msgs:
                        other_cnt = len(incoming_unread) or unread_count
                        print(f"机器人 {bot} 有 {other_cnt} 条非签到未读提醒，保留未读状态")
                        summary["preserved"].append(f"{bot} 保留 {other_cnt} 条未读互动")
                        continue

                    max_checkin_id = max(m.id for m in checkin_msgs)
                    older_other = [
                        m
                        for m in incoming_unread
                        if m.id < max_checkin_id and not _is_nodemaid_checkin_text(m.raw_text or "")
                    ]
                    if older_other:
                        print(
                            f"机器人 {bot} 在签到通知前另有 {len(older_other)} 条未读私信/互动提醒，保留未读状态"
                        )
                        summary["preserved"].append(
                            f"{bot} 保留 {len(older_other)} 条未读私信/回复"
                        )
                        continue

                    await client.send_read_acknowledge(
                        ent, max_id=max_checkin_id, clear_mentions=False
                    )
                    after_pd = await client(
                        functions.messages.GetPeerDialogsRequest(peers=[ent])
                    )
                    rem = int(getattr(after_pd.dialogs[0], "unread_count", 0) or 0)
                    newer_other = [
                        m
                        for m in incoming_unread
                        if m.id > max_checkin_id and not _is_nodemaid_checkin_text(m.raw_text or "")
                    ]
                    if rem == 0:
                        print(f"已将 {bot} 的签到通知（msg#{max_checkin_id}）标为已读并复核通过")
                        summary["clean"] += 1
                    elif newer_other:
                        summary["preserved"].append(f"{bot} 已读签到通知，保留 {rem} 条新互动")
                    else:
                        summary["errors"].append(f"{bot}: 标已读后仍剩 {rem} 条未读")
                else:
                    await client.send_read_acknowledge(
                        ent, max_id=0, clear_mentions=True, clear_reactions=True
                    )
                    after_pd = await client(
                        functions.messages.GetPeerDialogsRequest(peers=[ent])
                    )
                    rem = int(getattr(after_pd.dialogs[0], "unread_count", 0) or 0)
                    if rem == 0:
                        print(f"已将 {bot} 未读消息标为已读并复核未读数为 0")
                        summary["clean"] += 1
                    else:
                        summary["errors"].append(f"{bot}: 标已读后仍剩 {rem} 条未读")
            except Exception as exc:
                err_txt = f"{bot}: {type(exc).__name__}({exc})"
                print(f"清理/复核 {bot} 未读状态时出错：{err_txt}", file=sys.stderr)
                summary["errors"].append(err_txt)
    except Exception as exc:
        err_txt = f"Telegram 连接失败：{exc}"
        print(err_txt, file=sys.stderr)
        summary["errors"].append(err_txt)
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass

    return summary


def _format_item_header_html(
    badge: str, label: str, bot_ids: Optional[Dict[str, int]] = None
) -> str:
    m = re.match(r"^(.*?)\s*\((@[A-Za-z0-9_]+)\)$", label.strip())
    if m and m.group(1).strip():
        main_title = html.escape(m.group(1).strip())
        bot_handle = m.group(2)  # 例如 "@nodemaid_bot"
        uid = (bot_ids or {}).get(bot_handle.lower())
        if uid:
            # 使用 tg://openmessage?user_id=<id> + 零宽分隔符避免被客户端识别为普通 @mention：
            # 普通 @bot 在 Telegram Android (MessagesController.openChatOrProfileWith) 中因 user.bot=true 会强制 closeLast=true 销毁上一页，
            # 而 tg://openmessage 走 LaunchActivity 压栈打开，点击左上角返回箭头可直接回到「青龙面板」机器人会话页。
            display_handle = "@\u200b" + html.escape(bot_handle[1:])
            return (
                f'{badge} <b>{main_title}</b> '
                f'(<a href="tg://openmessage?user_id={uid}">{display_handle}</a>)'
            )
        return f"{badge} <b>{main_title}</b> ({html.escape(bot_handle)})"
    return f"{badge} <b>{html.escape(label)}</b>"


def _strip_leading_status_emoji(text: str) -> str:
    return re.sub(r"^(?:[✅❌⚠️✔️]+\s*)+", "", (text or "").strip())


def _format_unread_status_line(unread_summary: Optional[Dict[str, Any]]) -> str:
    if not unread_summary or int(unread_summary.get("total", 0)) == 0:
        return "未读清理：本次无关联机器人需清理"

    total = int(unread_summary.get("total", 0))
    clean = int(unread_summary.get("clean", 0))
    preserved = list(unread_summary.get("preserved") or [])
    errors = list(unread_summary.get("errors") or [])

    if errors:
        err_brief = "；".join(errors[:2])
        if len(errors) > 2:
            err_brief += f" 等 {len(errors)} 项"
        return f"未读清理：❌ 异常（已读 {clean}/{total} · {err_brief}）"

    if preserved:
        pres_brief = "；".join(preserved)
        return f"未读清理：✅ 已读 {clean}/{total}（{pres_brief}）"

    return f"未读清理：✅ 全部已读（{clean}/{total} 个机器人）"


def format_digest_messages(
    reports: List[Dict[str, Any]], unread_summary: Optional[Dict[str, Any]] = None
) -> Tuple[str, str, List[str]]:
    """返回 (plain_title, plain_body, html_chunks)。"""
    ordered = sorted(reports, key=lambda r: (int(r.get("order", 50)), r.get("name", "")))

    total_items = 0
    ok_items = 0
    bad_items = 0

    grouped: Dict[str, List[Dict[str, Any]]] = {}
    category_order: List[str] = []

    for rep in ordered:
        cat = rep.get("category") or "其他签到"
        if cat not in grouped:
            grouped[cat] = []
            category_order.append(cat)
        items = rep.get("items") or [
            {
                "status": rep.get("status", "ok"),
                "label": rep.get("name", rep.get("source", "未知")),
                "detail": "",
            }
        ]
        for it in items:
            total_items += 1
            st = str(it.get("status") or rep.get("status") or "ok")
            if st == "ok":
                ok_items += 1
            else:
                bad_items += 1
        grouped[cat].append({"report": rep, "items": items})

    today_str = dt.datetime.now().strftime("%Y-%m-%d")
    unread_errors = list((unread_summary or {}).get("errors") or [])
    has_err = (bad_items > 0) or bool(unread_errors)
    title_icon = "⚠️" if has_err else "📋"
    plain_title = (
        f"每日签到汇总异常（{today_str}）" if has_err else f"每日签到汇总（{today_str}）"
    )
    status_line = (
        f"签到状态：成功 {ok_items} / 异常 {bad_items}（共 {total_items} 项）"
        if bad_items > 0
        else f"签到状态：全部成功（{ok_items}/{total_items}）"
    )
    unread_line = _format_unread_status_line(unread_summary)

    html_sections: List[str] = [
        f"{title_icon} <b>{html.escape(plain_title)}</b>\n"
        f"{html.escape(status_line)}\n"
        f"{html.escape(unread_line)}"
    ]
    plain_sections: List[str] = [f"{status_line}\n{unread_line}"]

    for cat in category_order:
        icon = CATEGORY_ICONS.get(cat, "📌")
        cat_html_lines = [f"━━━━━━━━━━━━━━\n{icon} <b>{html.escape(cat)}</b>"]
        cat_plain_lines = [f"【{cat}】"]

        for entry in grouped[cat]:
            for it in entry["items"]:
                st = str(it.get("status") or "ok")
                badge = "✅" if st == "ok" else ("⚠️" if st == "warn" else "❌")
                label = str(it.get("label") or entry["report"].get("name") or "").strip()
                detail = _strip_leading_status_emoji(str(it.get("detail") or ""))

                header_html = _format_item_header_html(
                    badge, label, (unread_summary or {}).get("bot_ids")
                )
                if detail:
                    cat_html_lines.append(
                        f"{header_html}\n{html.escape(detail)}"
                    )
                    cat_plain_lines.append(f"{badge} {label}：{detail}")
                else:
                    cat_html_lines.append(header_html)
                    cat_plain_lines.append(f"{badge} {label}")

        html_sections.append("\n\n".join(cat_html_lines))
        plain_sections.append("\n".join(cat_plain_lines))

    full_html = "\n\n".join(html_sections)
    plain_body = "\n\n".join(plain_sections)

    # 安全分片（Telegram 单条消息上限 4096 字符）
    chunks: List[str] = []
    if len(full_html) <= 3900:
        chunks.append(full_html)
    else:
        cur = ""
        for sec in html_sections:
            candidate = f"{cur}\n\n{sec}" if cur else sec
            if len(candidate) <= 3900:
                cur = candidate
            else:
                if cur:
                    chunks.append(cur)
                cur = sec
        if cur:
            chunks.append(cur)

    return plain_title, plain_body, chunks


def send_unified_telegram_or_ql(
    plain_title: str, plain_body: str, html_chunks: List[str]
) -> None:
    bot_token = get_env_value("TG_BOT_TOKEN")
    chat_id = get_env_value("TG_USER_ID")
    api_host = (get_env_value("TG_API_HOST") or "https://api.telegram.org").rstrip("/")

    if bot_token and chat_id:
        try:
            url = f"{api_host}/bot{bot_token}/sendMessage"
            for chunk in html_chunks:
                payload = {
                    "chat_id": chat_id,
                    "text": chunk,
                    "parse_mode": "HTML",
                    "disable_web_page_preview": True,
                }
                req = urllib.request.Request(
                    url,
                    data=json.dumps(payload).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=15) as resp:
                    res_data = json.loads(resp.read().decode("utf-8"))
                    if not res_data.get("ok"):
                        raise RuntimeError(f"Telegram Bot API 返回异常：{res_data}")
            print("统一汇总通知已通过 Telegram Bot 成功发送")
            return
        except Exception as exc:
            print(f"直连 Telegram Bot 发送失败，回退青龙系统通知：{exc}", file=sys.stderr)

    res = _call_qlapi("systemNotify", {"title": plain_title, "content": plain_body})
    if isinstance(res, dict) and res.get("code") in (None, 200):
        print("统一汇总通知已通过 QLAPI.systemNotify 提交")
        return

    for candidate in ("/ql/data/scripts", SCRIPT_DIR):
        if candidate not in sys.path:
            sys.path.insert(0, candidate)
    import notify  # type: ignore

    notify.send(plain_title, plain_body)
    print("统一汇总通知已通过 notify.py 提交")


def flush_digest(initial_delay: float = 0.0, max_wait_seconds: float = 240.0) -> int:
    with ExclusiveFileLock(FLUSH_LOCK_PATH, blocking=False) as acquired:
        if not acquired:
            print("已有另一个「签到汇总推送」实例正在运行，本次跳过避免重复推送")
            return 0

        if initial_delay > 0:
            time.sleep(initial_delay)

        # 等待所有正在运行中的签到任务全部执行完毕
        wait_start = time.monotonic()
        last_logged_names = ""
        last_logged_at = 0.0
        while time.monotonic() - wait_start < max_wait_seconds:
            running = _get_running_checkin_crons()
            if not running:
                break
            names = "、".join(c.get("name") or str(c.get("id")) for c in running)
            now_mono = time.monotonic()
            if names != last_logged_names or (now_mono - last_logged_at) >= 15.0:
                print(f"等待正在运行的签到任务完成：{names} ...")
                last_logged_names = names
                last_logged_at = now_mono
            time.sleep(2.5)

        # 给最后一个刚结束的签到任务留 2 秒落盘缓冲
        time.sleep(2.0)

        with ExclusiveFileLock(STATE_LOCK_PATH, blocking=True):
            state = _load_state_unlocked()
            today_str = dt.datetime.now().strftime("%Y-%m-%d")
            pending_map: Dict[str, Any] = {
                k: v
                for k, v in (state.get("pending") or {}).items()
                if isinstance(v, dict) and v.get("date") == today_str
            }
            crashed_extras = _detect_crashed_unreported_crons(pending_map)
            for cr in crashed_extras:
                pending_map[cr["source"]] = cr

            if pending_map:
                reports = list(pending_map.values())
                state["pending"] = {}
                state["last_pushed"] = {
                    "date": today_str,
                    "pushed_at": dt.datetime.now().isoformat(timespec="seconds"),
                    "reports": reports,
                }
                _save_state_unlocked(state)
            else:
                last_pushed = state.get("last_pushed")
                if isinstance(last_pushed, dict) and last_pushed.get("date") == today_str:
                    print("当前队列无新上报记录，重发今日最近一次签到汇总")
                    reports = list(last_pushed.get("reports") or [])
                else:
                    print("今日暂无任何待推送的签到记录")
                    return 0

        if not reports:
            print("今日暂无任何可展示的签到结果")
            return 0

        # NodeSeek 若因请求超时等「结果不确定」原因报错，以 @nodemaid_bot 的今日签到通知为准复核
        _reconcile_nodeseek_with_nodemaid(reports)

        # 收集所有签到成功后需要清理并复核未读消息的机器人，以及所有条目中提及的机器人用户名
        bots_to_mark: List[str] = []
        all_mentioned_bots: List[str] = []
        wait_nodemaid_fresh = False
        for rep in reports:
            for b in rep.get("mark_read_bots") or []:
                if b:
                    bots_to_mark.append(str(b).strip())
                    all_mentioned_bots.append(str(b).strip())
            for it in rep.get("items") or []:
                lbl = str(it.get("label") or "")
                for uname in re.findall(r"@[A-Za-z0-9_]+", lbl):
                    all_mentioned_bots.append(uname)
            if rep.get("source") == "nodeseek" and rep.get("status") == "ok":
                items_txt = " ".join(
                    str(it.get("detail") or "") for it in (rep.get("items") or [])
                )
                if ("签到收益" in items_txt or "获得" in items_txt) and "已" not in items_txt.split("；")[0]:
                    wait_nodemaid_fresh = True

        with ExclusiveFileLock(STATE_LOCK_PATH, blocking=True):
            cached_bot_ids = dict((_load_state_unlocked().get("bot_ids") or {}))

        unread_summary = asyncio.run(
            _mark_and_verify_bots_read(
                bots_to_mark, all_mentioned_bots, cached_bot_ids, wait_nodemaid_fresh
            )
        )

        if unread_summary.get("bot_ids") and unread_summary["bot_ids"] != cached_bot_ids:
            with ExclusiveFileLock(STATE_LOCK_PATH, blocking=True):
                st_upd = _load_state_unlocked()
                st_upd["bot_ids"] = unread_summary["bot_ids"]
                _save_state_unlocked(st_upd)

        plain_title, plain_body, html_chunks = format_digest_messages(
            reports, unread_summary
        )
        print("================ 汇总推送预览 ================")
        print(f"{plain_title}\n\n{plain_body}")
        print("==============================================")
        send_unified_telegram_or_ql(plain_title, plain_body, html_chunks)
        return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="青龙签到结果统一接收与汇总推送服务")
    parser.add_argument(
        "--report",
        action="store_true",
        help="从标准输入读取单次签到结果 JSON 并写入统一推送队列",
    )
    parser.add_argument(
        "--flush",
        action="store_true",
        help="等待所有运行中签到脚本完成后发送合并推送（无参数默认执行此模式）",
    )
    parser.add_argument(
        "--initial-delay",
        type=float,
        default=5.0,
        help="汇总开始前的初始等待秒数",
    )
    args = parser.parse_args()

    if args.report:
        raw = sys.stdin.read()
        if not raw.strip():
            raise SystemExit("标准输入为空，需要传入签到结果 JSON")
        submit_report(json.loads(raw))
        return

    sys.exit(flush_digest(initial_delay=args.initial_delay))


if __name__ == "__main__":
    main()
