"""T3 Pi text provider for the existing desktop quota relay."""

import fcntl
import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

import config as cfg
import ds_router as router
import project_scope as scope
import quota_tracker
import remote_2g
import telemetry
from desktop_session import Session
from ds_router import read_json_safe, write_record as journal

BASE = Path(__file__).resolve().parent
STATE = BASE / "state"
STUDIO = cfg.studio_dir()
CLIENTS = {
    "workbuddy": "WorkBuddy",
    "doubao": "豆包工作",
    "loomy": "Loomy",
    "trae": "TRAE CN",
    "phanthy": "PhanthyWork",
    "qwen": "千问办公",
    "raccoon": "商汤小浣熊",
    "lingxi": "WPS 灵犀",
    "officeace": "果办 OfficeAce",
    "codearts": "华为云码道 CodeArts",
    "minimax": "MiniMax Code",
}
MODEL_LABELS = {
    "minimax": "M3.1-Flash",
}
READY_STATES = ("ready", "ready_new_task")


class Blocked(Exception):
    pass


class BeforeInput(Exception):
    pass


BEFORE_INPUT_STOPS = router.BUSY | {
    "blocked_dialog", "client_changed", "desktop_locked", "editor_ambiguous", "focus_failed",
    "focus_unconfirmed", "hide_unconfirmed", "input_rejected", "login_required", "model_unconfirmed",
    "navigation_unconfirmed", "needs_local_cdp", "not_running", "not_visible_control",
    "page_not_ready", "payment_required", "quota_exhausted", "rate_limited",
    "renderer_visible", "verified_session_stalled", "view_changed",
    "desktop_handoff", "foreground_unconfirmed", "click_target_unconfirmed",
    "remote_unreachable", "remote_locked", "remote_disabled",
}

KEYBOARD_RETRY_STATES = {"input_rejected", "focus_failed", "focus_unconfirmed"}


def fallback_enabled(option, key=None):
    try:
        settings = json.loads((STATE / "desktop-fallback.json").read_text())
    except (OSError, ValueError):
        return False
    if not isinstance(settings, dict) or settings.get(option) is not True:
        return False
    if option == "keyboard":
        channels = settings.get("keyboard_channels")
        return isinstance(channels, list) and key in channels
    return True


def studio_state_dir():
    state = STUDIO / "state"
    standalone_default = BASE / "state" / "standalone-studio"
    if STUDIO == standalone_default:
        state.mkdir(mode=0o700, parents=True, exist_ok=True)
    elif not (STUDIO / "app/channel.py").is_file():
        raise Blocked("接力配置盘未挂载")
    return state


def resolve_active():
    path = studio_state_dir() / "channel.json"
    key = json.loads(path.read_text())["active"] if path.exists() else "workbuddy"
    if key not in CLIENTS:
        raise Blocked("桌面接力已暂停或正在关闭，请先核对渠道")
    return key


def quota(key):
    snapshot = quota_tracker.read_snapshot(state_dir=STATE)
    if not snapshot[key]["available"]:
        raise Blocked("没有可确认的当日客户端额度记录")


def latest_cdp_receipt(key):
    marker = STATE / f"last-{key}.json"
    verify = STATE / f"verify-{key}.json"
    relay = STUDIO / "state/relay"
    candidates = [
        (marker, None, r"D[XZ][A-F0-9]{12}"),
        (verify, "verified", r"DX[A-F0-9]{12}"),
    ]
    candidates.extend(
        (path, "receipt_verified", r"AY[A-F0-9]{10}")
        for path in relay.glob(f"echo-*-{key}.json")
    )
    receipts = []
    for path, state, pattern in candidates:
        try:
            with path.open() as fp:
                modified = os.fstat(fp.fileno()).st_mtime_ns
                record = json.load(fp)
        except (OSError, ValueError):
            continue
        if not isinstance(record, dict):
            continue
        if state and (
            record.get("state") != state
            or record.get("key", record.get("channel")) != key
        ):
            continue
        token = record.get("token" if state else "end")
        if isinstance(token, str) and re.fullmatch(pattern, token):
            receipts.append((modified, token))
    return max(receipts, default=(0, None))[1]


def inspect(key, mode, payload=None):
    payload = dict(payload or {})
    idle_mode = mode in ("idle_check", "quit_idle")
    needs_previous = idle_mode or mode in (
        "check", "check_background", "prepare", "send", "recover", "draft_snapshot", "clear_draft",
    )
    if needs_previous and (key in router.LOCAL_CDP or key in router.REMOTE_2G) and not idle_mode:
        if previous := latest_cdp_receipt(key):
            payload["previous"] = previous
    elif needs_previous:
        marker = STATE / ("last-" + key + ".json")
        verify = STATE / ("verify-" + key + ".json")
        studio = STUDIO / "state/relay" / f"echo-{time.strftime('%Y%m%d')}-{key}.json"
        if marker.is_file():
            m = read_json_safe(marker)
            if m and isinstance(m.get("end"), str):
                payload["previous"] = m["end"]
        else:
            if key == "doubao":
                latest = max(
                    (rec for path in STATE.glob("task-*.json")
                     if (rec := read_json_safe(path)) and rec.get("key") == key
                     and rec.get("state") == "verified" and rec.get("received")),
                    key=lambda rec: rec["received"], default=None,
                )
                if latest:
                    payload["previous"] = "DZ" + latest["token"][2:]
            for path, kind in ((verify, "verified"), (studio, "receipt_verified")):
                if "previous" in payload:
                    break
                if path.is_file():
                    rec = read_json_safe(path)
                    if rec and rec.get("state") == kind and rec.get("key", rec.get("channel")) == key:
                        payload["previous"] = rec["token"]
                        break
    if key in router.REMOTE_2G:
        return remote_2g.inspect(key, mode, payload)
    try:
        use_ax = idle_mode or mode in (
            "draft_snapshot", "clear_draft", "keyboard_clear", "keyboard_probe", "keyboard_send",
        )
        cmd = (
            [sys.executable, "-I", str(BASE / "electron.py"), key, mode]
            if key in router.LOCAL_CDP and not use_ax
            else [str(BASE / "bridge"), mode, key]
        )
        proc = subprocess.run(
            cmd,
            input=json.dumps(payload or {}),
            text=True,
            capture_output=True,
            timeout=45 + len(payload.get("prompt", "")) * 0.22
            if key == "workbuddy" and mode == "send"
            else 30 if mode == "keyboard_send" else 16,
            check=True,
            env={"HOME": str(Path.home()), "PATH": "/usr/bin:/bin:/usr/sbin:/sbin"},
        )
        report = json.loads(proc.stdout)
        if not isinstance(report, dict) or not isinstance(report.get("state"), str):
            return {"state": "adapter_unconfirmed"}
        if report["state"] == "verified" and payload.get("challenge") == "0":
            answer = report.get("text")
            if not isinstance(answer, str) or not answer.strip() or len(answer) >= 60000:
                return {"state": "invalid_receipt"}
        return report
    except (OSError, subprocess.SubprocessError, ValueError):
        return {"state": "adapter_unconfirmed"}


def clear_client_draft(key, *, keyboard=False):
    """The caller holds this client's lock. Keep private backups before editing."""
    studio_state = STUDIO / "state"
    if router.pending(studio_state, STATE, key):
        return {"state": "reserved"}
    snapshot = inspect(key, "draft_snapshot")
    value = snapshot.get("draft")
    if snapshot.get("state") != "draft_saved_snapshot":
        return {"state": snapshot["state"]}
    if not isinstance(value, str) or not value.strip("\n\ufeff") or not all(
        isinstance(snapshot.get(field), str) and snapshot[field] for field in ("pid", "launch")
    ):
        return {"state": "draft_context_unconfirmed"}
    backup_dir = STATE / "draft-backups"
    digest = scope.digest(key + "\0" + snapshot["pid"] + "\0" + snapshot["launch"] + "\0" + value)
    backup = backup_dir / f"{key}-{digest[:16]}.json"
    try:
        backup_dir.mkdir(mode=0o700, exist_ok=True)
        if backup_dir.is_symlink() or backup_dir.stat().st_mode & 0o077:
            return {"state": "draft_backup_unavailable"}
        journal(backup, dict(client=key, at=time.time(), draft=value))
    except OSError:
        return {"state": "draft_backup_unavailable"}
    payload = dict(expectedDraft=value, pid=snapshot["pid"], launch=snapshot["launch"])
    cleared = inspect(key, "clear_draft", payload)
    if cleared["state"] in ("draft_clear_unconfirmed", "focus_unconfirmed", "draft_changed"):
        current = inspect(key, "draft_snapshot")
        if current["state"] == "no_draft" and inspect(key, "check")["state"] in READY_STATES:
            cleared = {"state": "draft_cleared"}
        elif keyboard and all(current.get(k) == snapshot[k] for k in ("draft", "pid", "launch")):
            cleared = inspect(key, "keyboard_clear", payload)
    return {"state": cleared["state"], "backup": backup.name}


def close_idle(state, t3, key, *, completed_studio_job=None, check_only=False, close_proof=None):
    """The caller holds the shared channel lock and this client's exclusive lock."""
    try:
        if router.pending(state, t3, key):
            return "reserved"
        if not check_only and key in router.REMOTE_2G and isinstance(close_proof, dict):
            result = inspect(key, "quit_verified", {"closeProof": close_proof})["state"]
            telemetry.emit("desktop_verified_cleanup", state_dir=t3, client=key, state=result)
            if result in ("closed", "desktop_handoff"):
                return result
        payload = {"completedStudioJob": completed_studio_job} if completed_studio_job else None
        mode = "idle_check" if check_only else "quit_idle"
        result = inspect(key, mode, payload)["state"]
        if not check_only and result in (
            "adapter_unconfirmed", "quit_unconfirmed", "view_changed", "page_not_ready",
            "page_unresponsive", "check_windows",
        ):
            time.sleep(0.35)
            result = "reserved" if router.pending(state, t3, key) else inspect(key, mode, payload)["state"]
    except (OSError, ValueError, KeyError):
        # Failure to check or quit must never replace a saved task result.
        result = "quit_unconfirmed"
    if not check_only and result not in ("closed", "not_running"):
        telemetry.emit("desktop_cleanup", state_dir=t3, client=key, state=result)
    return result


def settle_pending(key):
    """Read-only recheck of this client's stale submissions. Caller holds the client lock.

    A pressed task whose reply has since arrived otherwise keeps the client reserved
    until someone runs DS_READ by hand. Never sends, and skips records whose original
    dispatch still holds the task lock.
    """
    for path in STATE.glob("task-*.json"):
        try:
            record = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        token = record.get("token")
        if (record.get("key") != key or record.get("state") not in router.PENDING
                or not isinstance(token, str) or not re.fullmatch(r"DX[A-F0-9]{12}", token)):
            continue
        try:
            with router.lock(path.with_suffix(".lock")):
                record = json.loads(path.read_text())
                if record.get("key") != key or record.get("state") not in router.PENDING:
                    continue
                receipt = inspect(key, "receipt", dict(challenge="0", token=token))
                answer = receipt.get("text")
                if receipt.get("state") == "verified" and isinstance(answer, str) and answer.strip():
                    save_receipt(path, record, answer, late=True)
        except (router.Locked, OSError, ValueError, KeyError):
            continue


def save_receipt(path, record, answer, late=False):
    record.update(
        state="verified",
        received=int(time.time()),
        answer=answer,
        answerHash=scope.digest(answer),
    )
    if late:
        record["late"] = True
    journal(path, record)
    token = record["token"]
    end = token if path.name.startswith("verify-") else "DZ" + token[2:]
    journal(STATE / ("last-" + record["key"] + ".json"), dict(end=end))
    quota_tracker.record_usage(
        record["key"], outcome="verified", task_id=path.stem, state_dir=STATE
    )


def request(key, message, *, max_body=3500):
    # Only these explicit envelopes can leave T3. Exclude orchestration context.
    probes = re.findall(r"(?m)^DS_VERIFY_([a-z]+)_([A-F0-9]{12})[ \t]*$", message)
    tasks = re.findall(r"(?ms)^DS_TASK_([a-f0-9]{16})\n(.+?)\nDS_END[ \t]*$", message)
    if len(probes) + len(tasks) != 1:
        raise Blocked("需要一条独立 DS_TASK 编号及正文，未发送")
    if probes:
        client, nonce = probes[0]
        if client != key:
            raise Blocked("测试目标与实际客户端不符")
        name = "verify-" + key
        prompt = f"不要使用工具或访问任何文件。请把 DX 和 {nonce} 拼接起来，只回复拼接后的字符串。"
    else:
        uid, body = tasks[0]
        if (
            not body.strip()
            or len(body) > max_body
            or re.search(r"(?m)^DS_(?:TASK_|END|VERIFY_)|[\x00-\x08\x0b-\x1f]", body)
        ):
            raise Blocked("请分段并使用独立的纯文本任务编号")
        try:
            scope.clean(body)
        except scope.Denied as exc:
            raise Blocked(str(exc))
        name = "task-" + uid
        nonce = secrets.token_hex(6).upper()
        prompt = (
            "只做文字分析或起草，不使用工具、不读取文件、不采取任何外部操作。"
            f"只用纯文本作答，首行把 DX 和 {nonce} 拼成一个字符串，"
            f"末行把 DZ 和 {nonce} 拼成一个字符串。两行之间写完整答复。任务如下：\n"
            + body
        )
    if key in ("workbuddy", "trae", "doubao") or key in router.REMOTE_2G:
        # Preserve multiline instructions as quoted JSON for Enter-to-send and AXValue clients.
        prefix, separator, content = prompt.partition("任务如下：\n")
        if separator:
            prompt = (
                prefix
                + "任务如下（JSON 字符串）："
                + json.dumps(content, ensure_ascii=False)
            )
    return name, {
        "token": "DX" + nonce,
        "challenge": "1" if probes else "0",
        "prompt": prompt,
        "intentDigest": scope.digest(prompt if probes else body),
    }


# Status questions are local only. Never turn arbitrary prose into a dispatch.
QUESTION = re.compile(
    r"(?:请|帮我|麻烦)?(?:这个|这次|这条|上次|刚才的|原单|任务)?"
    r"(?:(?:失败|报错|错误)(?:了)?[，, ]*(?:查查|查一下|检查一下|排查一下|看看)?(?:原因)?"
    r"|(?:查查|查一下|看看|排查一下)?(?:失败原因|报错原因|原因|进度|状态|任务状态|回执)"
    r"|(?:为什么|怎么)(?:会)?(?:失败|报错)(?:了)?|什么原因|进度如何|现在怎么样了)"
    r"[呢吗啊？?。！! ]*"
)


def status_path(thread):
    return STATE / ("status-" + hashlib.sha256(thread.encode()).hexdigest() + ".json")


def remember_check(thread, key, reason, skipped=None):
    # Separate from the delivery ledger: a preflight failure is not a submission.
    status = dict(at=time.time(), key=key, reason=reason)
    if skipped:
        status["skipped"] = skipped
    journal(status_path(thread), status)


def local_status(thread):
    path = status_path(thread)
    check = json.loads(path.read_text()) if path.is_file() else {}
    latest = None
    for entry in STATE.glob("task-*.json"):
        try:
            record = json.loads(entry.read_text())
        except (OSError, ValueError):
            continue
        if record.get("thread") == thread and (
            latest is None or record["at"] > latest["at"]
        ):
            latest = record
    if check and (latest is None or check["at"] > latest["at"]):
        client = CLIENTS.get(check.get("key"), "桌面 DS")
        reasons = {
            "model_unconfirmed": "未能确认选中的是 DeepSeek",
            "model_reset_to_default": "PhanthyWork 回到了默认模型",
            "all_busy": "当时没有空闲且可用的客户端",
            "needs_local_cdp": "缺少本机连接",
            "not_running": "客户端未运行",
            "not_started_this_dispatch": "本单已尝试启动过一款客户端",
            "startup_in_progress": "另一个客户端正在启动和就绪检查",
            "startup_throttled": "刚尝试过客户端启动，稍后可重试",
            "launch_failed": "客户端启动未确认",
            "quota_unconfirmed": "没有可确认的当日客户端额度记录",
            "hide_unconfirmed": "未确认窗口已收起",
            "not_idle_home": "仍在旧会话或未进入空白任务页",
            "not_hidden_or_busy": "窗口未收起或正被操作",
            "new_task_unavailable": "未找到可用的新任务入口",
            "check_draft": "输入框或发送按钮状态未通过空白检查",
            "reserved": "有在途任务或客户端正被使用",
            "login_required": "客户端要求登录",
            "quota_exhausted": "客户端提示积分或额度不足",
            "payment_required": "客户端出现确认支付",
            "rate_limited": "客户端暂时限流",
            "client_not_installed": "系统未找到客户端",
            "desktop_unavailable": "登录桌面不可用",
            "desktop_locked": "主 G 桌面已锁屏",
            "desktop_awake_unconfirmed": "主 G 临时防休眠未能启动",
            "desktop_in_use": "另一笔任务正在使用主 G 的临时桌面会话",
            "desktop_session_unconfirmed": "未能核实主 G 当前登录会话",
            "desktop_session_changed": "主 G 登录会话状态发生变化",
            "desktop_unlock_preflight_blocked": "主 G 锁屏输入目标未通过核对",
            "desktop_unlock_unconfirmed": "主 G 本次解锁未获确认",
            "desktop_unlock_needs_review": "主 G 上次解锁未获确认，已停止重复尝试",
            "remote_locked": "二 G 桌面已锁屏",
            "remote_unreachable": "二 G 远程连接不可达",
            "launch_script_failed": "二 G 启动脚本无法保存",
            "launch_task_failed": "二 G 无法建立交互式启动任务",
            "launch_unconfirmed": "二 G 启动结果未确认",
            "process_unconfirmed": "二 G 客户端进程状态未确认",
            "page_not_ready": "客户端已启动，输入界面尚未就绪",
            "page_unresponsive": "客户端页面未响应检查",
            "renderer_visible": "客户端页面还未进入隐藏状态",
            "focus_failed": "未确认输入框焦点",
            "focus_unconfirmed": "未确认输入框焦点",
            "input_rejected": "后台键入未进入空白输入框",
            "recent_input_failure": "本次客户端进程近期拒绝过后台输入",
            "verified_session_stalled": "原回稿已核验，客户端的新任务按钮暂不可用",
        }
        skipped = check.get("skipped", {})
        if skipped:
            if all(reason == "desktop_locked" for reason in skipped.values()):
                return "主 G 桌面已锁屏，任务未发送。"
            details = "；".join(
                f"{CLIENTS[key]} {reasons.get(skipped[key], skipped[key])}"
                for key in CLIENTS
                if key in skipped
            )
            return f"任务未发送。各客户端状态：{details}。"
        reason = reasons.get(check["reason"], "未通过发送前检查")
        return f"{client} {reason}，任务未发送。"
    if latest is None:
        return "本会话没有可核对的派单记录，无法判断提交状态。未发送任何消息。"
    state = latest["state"]
    if latest.get("edit") == "review_required":
        return "已收到回稿，补丁未通过校验，需复核原单。"
    if state == "verified":
        return "已核对到本会话的 DS 回稿。"
    if state == "confirmed_unsent":
        return "原单在写入之前停止，发送未触发，可沿用原编号重试。"
    if state == "pressed":
        return "已点击发送，尚未核对到完整回稿。请只查原单，不要重发。"
    if state == "focus_unconfirmed":
        client = CLIENTS.get(latest.get("key"), "桌面 DS")
        return f"{client} 输入框焦点未确认，适配器未点击发送。请核对草稿，不要重发。"
    if state == "write_unconfirmed":
        return "未能确认输入框内容，适配器未点击发送。请核对客户端现场，不要重发。"
    return "原单提交状态未确认。请只查原单，不要重发。"


def execute(key, message, thread, cancel, on_route=None):
    if not thread or key not in CLIENTS:
        raise Blocked("未知会话或客户端")
    if QUESTION.fullmatch(message.strip()):
        return local_status(thread)
    if "DS_" not in message:
        raise Blocked("这里只接受正式 DS 派单，查询原单可直接问「查一下失败原因」或「任务状态」。")
    try:
        with router.lock(studio_state_dir() / "channel.lock", shared=True):
            return dispatch(key, message, thread, cancel, on_route)
    except router.Locked as exc:
        raise Blocked("交接、客户端或同一任务正在使用中，未发送 " + str(exc)) from None


def check_ready(key, cancel, automatic):
    screen = inspect(key, "check")
    if (
        automatic and screen["state"] == "check_draft" and not cancel.is_set()
        and fallback_enabled("clear_drafts")
    ):
        try:
            quota(key)
        except Blocked:
            return {"state": "quota_unconfirmed"}
        cleared = clear_client_draft(key, keyboard=fallback_enabled("keyboard", key))
        if cleared["state"] != "draft_cleared":
            return cleared
        screen = inspect(key, "check")
    if key == "workbuddy" and automatic and not cancel.is_set() and clears_recent_short_draft(screen):
        try:
            quota(key)
        except Blocked:
            return {"state": "quota_unconfirmed"}
        cleared = inspect(key, "clear_short_draft")
        if cleared["state"] != "short_draft_cleared":
            return cleared
        screen = inspect(key, "check")
    preparing = (
        automatic
        and (
            key in ("doubao", "loomy", "phanthy") and screen["state"] == "not_hidden_or_busy"
            or key == "phanthy" and screen["state"] == "model_reset_to_default"
        )
    )
    # Gate recovery on quota too: a doubao restart spends this dispatch's only launch.
    if preparing or screen["state"] in ("not_running", "verified_session_stalled", *READY_STATES):
        try:
            quota(key)
        except Blocked:
            return {"state": "quota_unconfirmed"}
    if preparing and not cancel.is_set():
        screen = inspect(key, "prepare")
        if screen["state"] in READY_STATES:
            screen = inspect(key, "check")
        if (
            automatic and screen["state"] == "check_draft" and not cancel.is_set()
            and fallback_enabled("clear_drafts")
        ):
            cleared = clear_client_draft(key, keyboard=fallback_enabled("keyboard", key))
            if cleared["state"] != "draft_cleared":
                return cleared
            screen = inspect(key, "check")
    # The WorkBuddy home screen can flash briefly during another task.
    if key == "workbuddy" and screen["state"] in READY_STATES and screen.get("deepSeek"):
        for _ in range(3):
            if cancel.wait(2):
                return {"state": "cancelled"}
            screen = inspect(key, "check")
            if screen["state"] not in READY_STATES or not screen.get("deepSeek"):
                break
    if screen["state"] in READY_STATES and not screen.get("deepSeek"):
        return {**screen, "state": "model_unconfirmed"}
    return screen


def clears_recent_short_draft(screen):
    if screen["state"] != "check_draft" or screen.get("draftCharacters") not in (1, 2):
        return False
    started = screen.get("clientStartedAt")
    if started is None:
        return False
    recent = max(
        (rec for path in STATE.glob("task-*.json")
         if (rec := read_json_safe(path)) and rec.get("key") == "workbuddy"),
        key=lambda rec: rec.get("at", 0), default={},
    )
    return (
        recent.get("state") in ("draft_changed", "write_unconfirmed")
        and recent.get("dispatchStage") == "draft"
        and router.same_input_session(recent.get("clientStartedAt"), started)
        and 0 <= time.time() - recent.get("at", 0) < 600
    )


def recover_idle_client(key, cancel):
    if cancel.is_set():
        return "cancelled"
    result = inspect(key, "recover")["state"]
    if result != "quit_requested":
        return result
    for _ in range(12):
        if cancel.wait(0.4):
            return "cancelled"
        if inspect(key, "check")["state"] == "not_running":
            return "not_running"
    return "quit_unconfirmed"


def finish_draft(key, uid, task, thread, cancel, on_route):
    if not task.strip() or len(task) > scope.MAX_TASK_LEN or key != resolve_active() or not isinstance(uid, str) or re.fullmatch('[0-9a-f]{16}', uid) is None:
        raise Blocked('invalid finish_draft request')
    name = 'task-' + uid
    with router.lock(STATE / (name + '.lock')):
        with router.client_lock(STUDIO / 'state', 'phanthy'), Session(STATE) as session:
            path = STATE / (name + '.json')
            if path.is_symlink() or not path.is_file():
                raise Blocked('missing draft record')
            record = json.loads(path.read_text(encoding='utf-8'))
            if not isinstance(record, dict):
                raise Blocked('bad draft record')
            old_token = record.get('token')
            intent_digest = record.get('intentDigest')
            if record.get('key') != 'phanthy' or record.get('state') != 'write_unconfirmed' or record.get('dispatchStage') != 'draft':
                raise Blocked('draft state mismatch')
            if record.get('activated') is not False or record.get('home') is not True or record.get('emptyValue') is not True or record.get('projectScoped') is not True or record.get('deepSeek') is not True:
                raise Blocked('draft scope mismatch')
            if 'finishAttempt' in record or 'answer' in record or 'clipboardChangedBeforeSubmit' in record:
                raise Blocked('draft already handled')
            if not isinstance(old_token, str) or re.fullmatch('DX[0-9A-F]{12}', old_token) is None:
                raise Blocked('bad original token')
            if not isinstance(intent_digest, str) or not intent_digest or scope.digest(task) != intent_digest:
                raise Blocked('intent digest mismatch')
            if router.pending(STUDIO / 'state', STATE, 'phanthy'):
                raise Blocked('pending dispatch exists')
            quota('phanthy')
            grant, body = scope.prepare(uid, task, 'phanthy')
            grant_key = grant.get('key') if isinstance(grant, dict) else getattr(grant, 'key', None)
            if grant_key != key:
                raise Blocked('grant key mismatch')
            raw = request('phanthy', 'DS_TASK_' + uid + '\n' + body + '\nDS_END', max_body=scope.MAX_BODY_LEN)
            payload = raw[1]
            generated_token = payload['token']
            payload['token'] = old_token
            payload['prompt'] = payload['prompt'].replace(generated_token[2:], old_token[2:])
            if scope.digest(payload['prompt']) != record.get('digest'):
                raise Blocked('restored prompt digest mismatch')
            if cancel.is_set():
                raise Blocked('cancelled')
            if reason := session.ensure(key, cancel.wait):
                raise Blocked(CLIENTS[key] + " 原任务待查收，" + reason)
            receipt = inspect('phanthy', 'receipt', payload)
            receipt_state = receipt.get('state') if isinstance(receipt, dict) else getattr(receipt, 'state', None)
            if receipt_state != 'pending':
                raise Blocked('receipt not pending')
            if on_route is not None:
                on_route('phanthy')
            try:
                return deliver('phanthy', name, payload, path, thread, cancel, grant, task, record.get('skipped'), intent_digest, resume=record)
            finally:
                close_idle(STUDIO / 'state', STATE, 'phanthy')

def dispatch(key, message, thread, cancel, on_route):
    project = re.findall(
        r"(?ms)^DS_PROJECT_([0-9a-f]{16})\n(.+?)\nDS_END[ \t]*$", message
    )
    if (
        len(
            re.findall(
                r"(?m)^DS_(?:PROJECT_|TASK_|VERIFY_|RECEIPT_|READ_|CHECK_STUDIO_|FINISH_DRAFT_)",
                message,
            )
        )
        != 1
    ):
        raise Blocked("需要且只允许一条明确的 DS 任务指令")
    resume = re.search(r"(?ms)^DS_FINISH_DRAFT_([a-f0-9]{16})\n(.+?)\nDS_END[ \t]*$", message)
    if resume:
        return finish_draft(key, resume[1], resume[2], thread, cancel, on_route)
    # Only a live match in the client counts. The relay log supplies the ID,
    # never the response, and cannot authorize a new message.
    archived = re.search(r"(?m)^DS_CHECK_STUDIO_([a-z]+)_([0-9]{8})$", message.strip())
    if archived:
        if key != archived[1] or key not in CLIENTS:
            raise Blocked("客户端不匹配")
        src = STUDIO / "state/relay" / f"echo-{archived[2]}-{key}.json"
        if not src.is_file():
            raise Blocked("没有工作室回执记录")
        rec = json.loads(src.read_text())
        if (
            rec.get("channel") != key
            or rec.get("state") != "receipt_verified"
            or not re.fullmatch(r"AY[A-F0-9]{10}", rec.get("token", ""))
        ):
            raise Blocked("没有可核实的编号")
        with router.client_lock(STUDIO / "state", key):
            live = inspect(key, "receipt", dict(challenge="1", token=rec["token"]))
        if live.get("state") != "verified":
            raise Blocked("仅有工作室历史记录，当前未读到原消息")
        return "已从客户端核对工作室原回执 " + rec["token"] + "（T3 仅读取）"
    read_only = re.search(
        r"(?m)^DS_RECEIPT_([a-z]+)_(DX[A-F0-9]{12})$", message.strip()
    )
    lookup = re.search(r"(?m)^DS_READ_([a-f0-9]{16})$", message.strip())
    grant = None
    if project:
        uid, task = project[0]
        name = "task-" + uid
        payload = {"challenge": "0", "intentDigest": scope.digest(task)}
    elif lookup:
        name = "task-" + lookup[1]
        payload = dict(challenge="0")
    elif read_only:
        if read_only[1] != key:
            raise Blocked("查收客户端不匹配")
        name = "verify-" + key
        payload = dict(token=read_only[2], challenge="1")
    else:
        name, payload = request(key, message)
    path = STATE / (name + ".json")
    with router.lock(STATE / (name + ".lock")):
        if read_only or lookup:
            if not path.is_file():
                raise Blocked("未找到原提交记录")
            record = json.loads(path.read_text())
            if lookup:
                key = record.get("key")
                if key not in CLIENTS:
                    raise Blocked("原渠道无效")
                token = record.get("token")
                if not isinstance(token, str) or not re.fullmatch(r"DX[A-F0-9]{12}", token):
                    raise Blocked("原提交回执标记无效")
                payload["token"] = token
            # Older records can be checked by business ID without permitting another send.
            receipt_states = {"pressed", "verified", "outcome_unknown", "adapter_unconfirmed"}
            if lookup:
                receipt_states.update(("write_unconfirmed", "expired_unconfirmed"))
            if (
                record["key"] != key
                or record["token"] != payload["token"]
                or record["state"] not in receipt_states
            ):
                raise Blocked("不符合原提交记录")
            if on_route:
                on_route(key)
            cached = record.get("answer")
            if (
                record["state"] == "verified"
                and isinstance(cached, str)
                and cached
                and scope.digest(cached) == record.get("answerHash")
            ):
                return cached if lookup else payload["token"]
            with router.client_lock(STUDIO / "state", key), Session(STATE) as session:
                if reason := session.ensure(key, cancel.wait):
                    raise Blocked(CLIENTS[key] + " 原任务待查收，" + reason)
                receipt = inspect(key, "receipt", payload)
                if receipt.get("state") != "verified":
                    raise Blocked("未查到匹配的原回复，未发送")
                answer = receipt["text"] if lookup else payload["token"]
                save_receipt(path, record, answer, late=True)
                close_idle(STUDIO / "state", STATE, key)
                return answer
        automatic = payload["challenge"] == "0"
        intent_digest = payload["intentDigest"]
        if path.exists():
            existing = json.loads(path.read_text())
            if not (
                automatic
                and existing["state"] == "confirmed_unsent"
                and existing.get("intentDigest") == intent_digest
                and existing.get("projectScoped", False) == bool(project)
            ):
                raise Blocked("该任务已登记，禁止重发。请核对 " + name)
        active = resolve_active()
        if automatic and key != active:
            raise Blocked("请从接力表当前渠道开始派单")
        keys = router.ORDER[router.ORDER.index(active) :] if automatic else (key,)
        if automatic and not project and fallback_enabled("quota_route"):
            planned_keys, quota_skipped, _ = quota_tracker.plan_route(
                keys, prefer_higher_quota=False, state_dir=STATE
            )
            if planned_keys:
                keys = planned_keys
            elif quota_skipped:
                raise Blocked("没有可确认的当日客户端额度记录 " + str(quota_skipped))
        if project:
            try:
                grant, body = scope.prepare(uid, task, key)
            except (scope.Denied, OSError, ValueError) as exc:
                raise Blocked(
                    "项目授权未通过，未发送。"
                    + (
                        str(exc)
                        if isinstance(exc, scope.Denied)
                        else "请核对路径和授权号"
                    )
                )
            # A pre-routing grant remains pinned to its original client.
            keys = tuple(k for k in keys if k in grant.get("routes", [grant["key"]]))
            message = f"DS_TASK_{uid}\n{body}\nDS_END"
        with closing(router.candidates(
            STUDIO / "state",
            STATE,
            keys,
            lambda k: check_ready(k, cancel, automatic),
            cancel.wait,
            automatic=automatic,
            ready_states=READY_STATES,
            recover=lambda candidate: recover_idle_client(candidate, cancel),
            cleanup=lambda candidate: close_idle(STUDIO / "state", STATE, candidate),
            settle=settle_pending,
        )) as choices:
            for chosen, screen, skipped in choices:
                if cancel.is_set() or screen["state"] == "cancelled":
                    raise Blocked("已取消")
                if not chosen:
                    client, reason = next(
                        (
                            (candidate, reason)
                            for candidate, reason in skipped.items()
                            if reason not in router.BUSY and reason != "reserved"
                        ),
                        (None, screen["state"]),
                    )
                    remember_check(thread, client, reason, skipped)
                    if skipped and all(value == "desktop_locked" for value in skipped.values()):
                        raise Blocked("主 G 桌面已锁屏，任务未发送。")
                    raise Blocked("没有空闲可用的桌面 DS 客户端，未发送 " + str(skipped))
                if screen["state"] not in READY_STATES:
                    reason = screen["state"]
                    remember_check(thread, chosen, reason)
                    raise Blocked(CLIENTS[chosen] + " 未发送，" + reason)
                if on_route:
                    on_route(chosen)
                current_payload = (
                    request(chosen, message, max_body=scope.MAX_BODY_LEN if project else 3500)[1]
                    if project or chosen != key
                    else payload
                )
                try:
                    return deliver(
                        chosen, name, current_payload, path, thread, cancel, grant,
                        task if project else None, skipped, intent_digest,
                    )
                except BeforeInput as exc:
                    if not automatic:
                        raise Blocked(CLIENTS[chosen] + " 未发送，" + str(exc)) from None
                    skipped[chosen] = str(exc)


def deliver(key, name, payload, path, thread, cancel, grant, task, skipped, intent_digest, *, resume=None):
    if grant:
        try:
            scope.compose(grant, task, key)
        except (scope.Denied, OSError, ValueError):
            raise Blocked("提交前项目内容或授权发生变化，未发送")
    if cancel.is_set():
        raise Blocked("已取消")
    if grant:
        payload = {**payload, "projectScoped": "1"}
    record = dict(
        key=key,
        skipped=skipped,
        token=payload["token"],
        at=time.time(),
        thread=thread,
        state="outcome_unknown",
        digest=hashlib.sha256(payload["prompt"].encode()).hexdigest(),
        intentDigest=intent_digest,
    )
    if grant:
        record["projectScoped"] = True
    if resume is not None:
        record["finishAttempt"] = time.time()
        record["draftRecord"] = resume
    journal(path, record)
    result = inspect(key, "finish_draft" if resume is not None else "send", payload)
    if (resume is None and result.get("dispatchStage") == "before_input"
        and result["state"] in KEYBOARD_RETRY_STATES and not cancel.is_set()
        and fallback_enabled("keyboard", key)):
        record["backgroundInput"] = result["state"]
        journal(path, record)
        result = inspect(key, "keyboard_send", payload)
    record.update(result)
    if result.get("dispatchStage") == "before_input" and result["state"] in BEFORE_INPUT_STOPS:
        record.update(state="confirmed_unsent", reason=result["state"])
        journal(path, record)
        if key == "workbuddy" and result["state"] == "input_rejected":
            journal(STATE / "workbuddy-input-rejection.json", {
                "at": record["at"], "clientStartedAt": result.get("clientStartedAt"),
            })
        raise BeforeInput(result["state"])
    journal(path, record)
    if result["state"] == "focus_unconfirmed":
        raise Blocked(CLIENTS[key] + " 输入框焦点未确认，适配器未点击发送。请核对草稿，不要重发。")
    if result["state"] not in ("pressed", "outcome_unknown", "adapter_unconfirmed"):
        raise Blocked(
            CLIENTS[key] + " 未确认提交，" + result["state"] + "，请核对现场，不重发"
        )
    deadline = time.monotonic() + (25 if name.startswith("verify-") else 300)
    receipt_payload = {**payload, "closeWhenVerified": True} if key in router.REMOTE_2G else payload
    while time.monotonic() < deadline and not cancel.wait(1.2):
        receipt = inspect(key, "receipt", receipt_payload)
        if receipt["state"] == "verified":
            answer = payload["token"] if name.startswith("verify-") else receipt["text"]
            if grant and any(file.get("write") or file.get("create") for file in grant["files"]):
                record["edit"] = "review_required"
            save_receipt(path, record, answer)
            if isinstance(receipt.get("closeProof"), dict):
                record["cleanup"] = close_idle(STUDIO / "state", STATE, key, close_proof=receipt["closeProof"])
                journal(path, record)
            if grant:
                if cancel.is_set():
                    raise Blocked("收到回稿，任务已取消，未写入")
                try:
                    # Two clients may finish patches for the same file simultaneously.
                    with (STATE / "apply.lock").open("a") as guard:
                        fcntl.flock(guard, fcntl.LOCK_EX)
                        answer = scope.apply(grant, answer)
                except (scope.Denied, OSError, ValueError, TypeError) as exc:
                    record["edit"] = "review_required"
                    journal(path, record)
                    raise Blocked(
                        "回稿已收到，请复核补丁，不重发。"
                        + (
                            str(exc)
                            if isinstance(exc, scope.Denied)
                            else type(exc).__name__
                        )
                    )
                record["edit"] = "processed"
                journal(path, record)
            return answer
        if receipt["state"] not in (
            "pending",
            "view_changed",
            "adapter_unconfirmed",
            "not_hidden_or_busy",
            "check_windows",
            "invalid_receipt",
        ):
            break
    raise Blocked("没有核对到完整回执，请只核对原任务，不要重发 " + name)
