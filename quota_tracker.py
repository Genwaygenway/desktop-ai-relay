"""Quota tracking and pre-dispatch channel selector for T3 desktop DS."""

import json
import os
import re
import tempfile
import time
from pathlib import Path

import config as cfg
import ds_router as router

BASE = Path(__file__).resolve().parent
STATE = BASE / "state"
STATS_PATH = STATE / "quota-stats.json"

CLIENT_NAMES = {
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

QUOTA_NEGATIVE = re.compile(r"未领取|未签到|未核实|无法核实|未运行|未登录|状态待核|额度待核|余额待核")
WALLET_BALANCE = re.compile(r"钱包可用\s*/\s*当前余额\s*([0-9][0-9,]*(?:\.[0-9]+)?)\s*/")
WALLET_UNVERIFIED = re.compile(r"未核实|无法核实|未运行|未登录|额度待核|余额待核")
QUOTA_EXHAUSTED = re.compile(
    r"已耗尽|已用尽|额度不足|余额为\s*0(?:\.0+)?(?![\d.])"
    r"|剩余\s*0(?:\.0+)?\s*(?:点|积分|额度|智点)"
)
QUOTA_POSITIVE = re.compile(
    r"今日已领取|今日已签到|今日已到账|领取成功|签到成功|已领取|今日已打卡|已打勾"
    r"|今日已领\s*[1-9][0-9,]*"
    r"|(?:今日签到|可用|余额|剩余)\s*(?:余)?\s*[1-9][0-9,]*(?:\.[0-9]+)?\s*(?:点|积分|额度|智点)?"
    r"|已领(?:取)?\s*[1-9][0-9,]*\s*(?:点|积分|额度|智点)"
    r"|可用积分[:：]?\s*[1-9][0-9,]*"
    r"|个人可用智点[:：]?\s*[1-9][0-9,]*"
    r"|积分\s*[1-9][0-9,]*\s*/\s*[1-9][0-9,]*"
    r"|积分\s*[0-9,]+\s*\+\s*[1-9][0-9,]*"
    r"|免费问答服务体验可用|体验版已登录"
)

# Ordered from most specific (actual total balance) to daily-claim fallback.
BALANCE_PATTERNS = (
    (re.compile(r"复查余额\s*([0-9][0-9,]*(?:\.[0-9]+)?)"), "积分"),
    (re.compile(r"积分余额\s*[0-9,.]+\s*(?:→|变为)\s*([0-9][0-9,]*(?:\.[0-9]+)?)"), "积分"),
    (re.compile(r"可用积分\s*[0-9,]+\s*变为\s*([0-9][0-9,]*(?:\.[0-9]+)?)"), "积分"),
    (WALLET_BALANCE, "积分"),
    (re.compile(r"钱包积分\s*([0-9][0-9,]*(?:\.[0-9]+)?)\s*/"), "积分"),
    (re.compile(r"剩余可用\s*([0-9][0-9,]*(?:\.[0-9]+)?)"), "积分"),
    (re.compile(r"个人可用智点[:：]?\s*([0-9][0-9,]*(?:\.[0-9]+)?)"), "智点"),
    (re.compile(r"当前余额\s*([0-9][0-9,]*(?:\.[0-9]+)?)"), "智点"),
    (re.compile(r"可用积分[:：]?\s*([0-9][0-9,]*(?:\.[0-9]+)?)"), "积分"),
    (re.compile(r"^可用\s*([0-9][0-9,]*(?:\.[0-9]+)?)(?=\s*[，。；（(]|\s*$)"), "积分"),
    (re.compile(r"积分\s*[0-9,]+\s*\+\s*([0-9][0-9,]*(?:\.[0-9]+)?)"), "积分"),
    (re.compile(r"积分\s*([0-9][0-9,]*(?:\.[0-9]+)?)\s*/\s*[0-9,]+"), "积分"),
    (re.compile(r"今日签到\s*余\s*([0-9][0-9,]*(?:\.[0-9]+)?)"), "积分"),
    (re.compile(r"(?:可用|余额|剩余)\s*([0-9][0-9,]*(?:\.[0-9]+)?)\s*(积分|额度|智点|点)"), None),
    (re.compile(r"(?:领|已领(?:取)?)\s*([0-9][0-9,]*(?:\.[0-9]+)?)\s*(积分|额度|智点|点)"), None),
)


def _parse_num(raw):
    try:
        return float(raw.replace(",", ""))
    except ValueError:
        return None


def _extract_balance(line):
    for pattern, default_unit in BALANCE_PATTERNS:
        m = pattern.search(line)
        if m:
            val = _parse_num(m.group(1))
            if val is not None:
                unit = default_unit or (m.group(2) if m.lastindex and m.lastindex >= 2 else "积分")
                return val, unit
    return None, None


def _client_evidence(line, name):
    line = line.strip()
    if line.startswith("- " + name):
        return line
    if line.startswith("|"):
        fields = re.split(r"(?<!\\)\|", line)
        if len(fields) >= 4 and fields[1].strip().removeprefix("**").removesuffix("**").strip() == name:
            return fields[2].strip()
    return None


def _read_stats(state_dir=None):
    path = (Path(state_dir) if state_dir else STATE) / "quota-stats.json"
    data = router.read_json_safe(path)
    if not isinstance(data, dict):
        return {"updatedAt": 0, "clients": {}}
    if not isinstance(data.get("clients"), dict):
        data["clients"] = {}
    return data


def _write_stats(data, state_dir=None):
    target_dir = Path(state_dir) if state_dir else STATE
    target_dir.mkdir(mode=0o700, exist_ok=True)
    path = target_dir / "quota-stats.json"
    data["updatedAt"] = time.time()
    fd, tmp = tempfile.mkstemp(prefix=".quota-stats-", dir=target_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fp:
            json.dump(data, fp, ensure_ascii=False, indent=2)
            fp.flush()
            os.fsync(fp.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def _find_log_path(date=None):
    log_dir = cfg.quota_log_dir(home=Path.home())
    today = date or time.strftime("%Y-%m-%d")
    today_path = log_dir / f"{today}.md"
    if today_path.is_file():
        return today_path, today, False
    # Fallback to most recent log file if today's log is not yet created.
    candidates = sorted(log_dir.glob("????-??-??.md"), reverse=True)
    if candidates:
        return candidates[0], candidates[0].stem, True
    return None, today, True


def read_snapshot(date=None, *, state_dir=None):
    """Read latest quota log + usage stats for all 11 desktop DS clients."""
    today = date or time.strftime("%Y-%m-%d")
    log_path, log_date, is_stale = _find_log_path(today)
    lines = log_path.read_text(encoding="utf-8", errors="ignore").splitlines() if log_path else []
    stats = _read_stats(state_dir=state_dir)
    stored_clients = stats.get("clients", {})

    snapshot = {}
    for key in router.ORDER:
        name = CLIENT_NAMES[key]
        verified_today = False
        exhausted = False
        balance = None
        unit = None
        for line in lines:
            evidence = _client_evidence(line, name)
            if evidence is None:
                continue
            if re.search(
                r"状态待核[（(](?:remote_unreachable|remote_locked|page_not_ready|"
                r"page_unresponsive|adapter_unconfirmed|needs_local_cdp|reserved|not_running)[）)]",
                evidence,
            ):
                continue
            b, u = _extract_balance(evidence)
            if QUOTA_EXHAUSTED.search(evidence) or b == 0:
                exhausted = True
                balance = 0.0
                unit = u or unit
                continue
            confirmed_wallet = WALLET_BALANCE.search(evidence) and not WALLET_UNVERIFIED.search(evidence)
            if QUOTA_NEGATIVE.search(evidence) and not confirmed_wallet:
                verified_today = False
                continue
            if QUOTA_POSITIVE.search(evidence) or b is not None:
                if not is_stale:
                    verified_today = True
                if exhausted:
                    balance = None
                exhausted = False
                if b is not None:
                    balance = b
                    unit = u

        rec = stored_clients.get(key, {})
        today_counts = rec.get("byDate", {}).get(today, {})
        dispatches_today = int(today_counts.get("verified", 0))
        failures_today = int(today_counts.get("failed", 0))
        dispatches_total = int(rec.get("totalVerified", 0))

        snapshot[key] = {
            "client": key,
            "name": name,
            "host": router.host_of(key),
            "logDate": log_date,
            "staleLog": is_stale,
            "verifiedToday": verified_today,
            "exhausted": exhausted,
            "balance": balance,
            "unit": unit,
            "dispatchesToday": dispatches_today,
            "failuresToday": failures_today,
            "dispatchesTotal": dispatches_total,
            "lastDispatchAt": rec.get("lastDispatchAt"),
            "lastOutcome": rec.get("lastOutcome"),
            "available": verified_today and not exhausted and (balance is None or balance > 0),
        }
    return snapshot


def plan_route(keys, *, date=None, prefer_higher_quota=True, state_dir=None):
    """Read quota before dispatch and return (ordered_keys, skipped_by_quota, snapshot).

    Rules:
    - Always reads fresh quota snapshot before choosing which client to open.
    - Clients explicitly exhausted or with balance == 0 are filtered out.
    - If a client has no confirmed today quota log, deprioritize/skip when others are verified.
    - When prefer_higher_quota is True, rank verified clients on the same host by higher
      remaining balance first (breaking ties by original channel order), keeping main host
      ahead of remote host unless main has no verified quota.
    """
    keys = tuple(keys)
    snapshot = read_snapshot(date=date, state_dir=state_dir)
    # If no quota log exists at all (e.g., isolated unit test), preserve original order.
    if not any(snapshot[k]["verifiedToday"] or snapshot[k]["exhausted"] for k in keys if k in snapshot):
        return keys, {}, snapshot

    eligible = []
    skipped = {}
    for idx, key in enumerate(keys):
        info = snapshot.get(key)
        if not info:
            eligible.append((idx, key, None))
            continue
        if info["exhausted"] or (info["balance"] is not None and info["balance"] <= 0):
            skipped[key] = "quota_exhausted"
            continue
        if not info["verifiedToday"]:
            skipped[key] = "quota_unconfirmed"
            continue
        eligible.append((idx, key, info))

    if not eligible:
        return (), skipped, snapshot

    if prefer_higher_quota:
        def sort_key(item):
            idx, key, info = item
            host_rank = 0 if router.host_of(key) == "main" else 1
            bal = info["balance"] if (info and info["balance"] is not None) else -1.0
            # Higher balance first within the same host; ties keep original order.
            return (host_rank, -bal, idx)

        eligible.sort(key=sort_key)

    return tuple(k for _, k, _ in eligible), skipped, snapshot


def record_usage(key, outcome="verified", *, task_id=None, date=None, state_dir=None):
    """Record a dispatch attempt/completion in persistent quota-stats.json."""
    if key not in CLIENT_NAMES:
        return
    target_dir = Path(state_dir) if state_dir else STATE
    target_dir.mkdir(mode=0o700, exist_ok=True)
    today = date or time.strftime("%Y-%m-%d")
    try:
        with router.lock(target_dir / "quota-stats.lock"):
            stats = _read_stats(state_dir=target_dir)
            clients = stats.setdefault("clients", {})
            rec = clients.setdefault(
                key,
                {"totalVerified": 0, "totalFailed": 0, "byDate": {}},
            )
            by_date = rec.setdefault("byDate", {})
            day = by_date.setdefault(today, {"verified": 0, "failed": 0})
            if outcome == "verified":
                day["verified"] = int(day.get("verified", 0)) + 1
                rec["totalVerified"] = int(rec.get("totalVerified", 0)) + 1
            else:
                day["failed"] = int(day.get("failed", 0)) + 1
                rec["totalFailed"] = int(rec.get("totalFailed", 0)) + 1
            rec["lastDispatchAt"] = time.time()
            rec["lastOutcome"] = outcome
            if task_id:
                rec["lastTaskId"] = task_id
            # Prune daily buckets older than 30 days to keep file compact.
            if len(by_date) > 30:
                for old_day in sorted(by_date)[:-30]:
                    by_date.pop(old_day, None)
            _write_stats(stats, state_dir=target_dir)
    except (OSError, ValueError, router.Locked):
        # Telemetry must never fail a completed dispatch.
        pass


if __name__ == "__main__":
    ordered, skipped, snap = plan_route(router.ORDER)
    print(
        json.dumps(
            {
                "date": time.strftime("%Y-%m-%d"),
                "recommendedOrder": list(ordered),
                "skippedByQuota": skipped,
                "clients": [snap[k] for k in router.ORDER],
            },
            ensure_ascii=False,
            indent=2,
        )
    )
