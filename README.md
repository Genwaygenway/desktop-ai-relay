# Desktop AI Relay

A local RPC orchestrator and scoped source-patch gateway for coordinating installed desktop AI clients across macOS and optional remote Windows hosts.

> **Scope & Compliance Notice**: This project provides local locking, routing, crash-safe receipt verification, and scoped file-patch application for desktop apps you already have installed and authenticated on your own machines. It does not bundle credentials, bypass authentication/paywalls, or automate account creation. Users are solely responsible for complying with each vendor's Terms of Service.

## Architecture

```mermaid
flowchart LR
    Caller["Orchestrator / Pi RPC Client"] --> Provider["provider (Pi RPC)"]
    Provider --> Desktop["desktop.py (Ledger & Safety Gates)"]
    Desktop --> Router["ds_router.py (flock + Bounded ColdStart)"]
    Desktop --> Scope["project_scope.py (One-Time Scoped Patch Grant)"]
    Router --> MacAX["bridge.swift (macOS Accessibility)"]
    Router --> MacCDP["electron.py (Loopback CDP)"]
    Router --> SSH["remote_2g.py (SSH ControlMaster + Circuit Breaker)"]
    SSH --> WinBridge["bridges/win_bridge.mjs (Windows Loopback CDP)"]
    Desktop --> Telemetry["telemetry.py (Sanitized JSONL Events)"]
```

## Key Reliability Guarantees

- **Per-Client Exclusive Locking (`flock`)**: Prevents concurrent writes or window collisions across multiple callers.
- **Pre-Input vs Post-Input Failure Isolation**: Only provable `before_input` failures (`confirmed_unsent`) ever fall through to the next client. Ambiguous states (`pressed`, `outcome_unknown`) are never auto-resent; replies are collected read-only via `DS_READ_<id>`.
- **Bounded Cold-Start Fallthrough**: Per-host startup locks with 25s cooldown on `launch_failed`, while allowing bounded fallthrough (`MAX_LAUNCHES_PER_HOST=2`) when a freshly launched client is non-idle.
- **Cross-Host SSH Circuit Breaker**: OpenSSH exit `255` trips a short host-level breaker (default `15s`) so unreachable secondary hosts fail fast instead of stalling every channel sequentially.
- **One-Time Scoped Source Patching (`project_scope.py`)**: Clients never receive filesystem permissions. The local host sends only approved line ranges, validates exact unique replacements, rejects symlinks/hidden/traversal/sensitive paths, and applies edits atomically.
- **Windows Cold Start and Cleanup**: A locked Windows session can cold-start a missing client and use its loopback CDP endpoint. After a verified reply has been saved, the relay can close the same process tree when the console remains locked and the process identity still matches. Otherwise it checks the live interface before attempting to close an idle client.
- **Sanitized Observability & Self-Healing (`doctor.py`, `telemetry.py`)**: Zero prompt/reply/credential logging; `doctor.py --fix-stale` safely archives abandoned `pressed` records without resending.

## Quick Start

### 1. Prerequisites
- **macOS host**: Python 3.10+, Xcode Command Line Tools (`swiftc`).
- **Optional remote Windows host**: OpenSSH server + Node.js 22+ (zero npm packages required for `bridges/win_bridge.mjs`).
- **Local CDP and the full test suite**: Install `websocket-client` in the Python environment used by the relay.

### 2. Configure & Build
```bash
git clone https://github.com/Genwaygenway/desktop-ai-relay.git
cd desktop-ai-relay
cp config.example.json config.json
# Edit config.json (leave remote_host empty for single-machine mode)

python3 -m pip install 'websocket-client>=1.8,<2'
make build
make doctor
make test
```

### 3. Configuration (`config.json` or `DS_DESKTOP_*` env vars)

| Key | Env Var | Default | Description |
| :--- | :--- | :--- | :--- |
| `studio_dir` | `DS_DESKTOP_STUDIO_DIR` | `./state/standalone-studio` | Shared lock/channel state directory |
| `quota_log_dir` | `DS_DESKTOP_QUOTA_LOG_DIR` | `./state/quota-log` | Daily quota verification Markdown logs |
| `remote_host` | `DS_DESKTOP_REMOTE_HOST` | `""` (disabled) | SSH alias for optional Windows secondary host |
| `remote_script` | `DS_DESKTOP_REMOTE_SCRIPT` | `%USERPROFILE%\.t3\ds-desktop\win_bridge.mjs` | Path to `win_bridge.mjs` on remote host |
| `remote_breaker_sec` | `DS_DESKTOP_REMOTE_BREAKER_SEC` | `15` | Circuit breaker cooldown after SSH exit 255 |
| `provider_id` | `DS_DESKTOP_PROVIDER_ID` | `pi_desktop_ds_relay` | Local Pi RPC provider instance ID |
| `display_name` | `DS_DESKTOP_DISPLAY_NAME` | `Desktop DS Relay` | Display name in T3 settings |
| `stale_pressed_hours` | `DS_DESKTOP_STALE_PRESSED_HOURS` | `2.0` | Threshold for `doctor.py` stale pending alerts |

### 4. Send a test task

1. Install and sign in to at least one supported client. Grant macOS Accessibility permission for the local adapter where needed.
2. In `quota_log_dir`, create a Markdown file named with today's date (`YYYY-MM-DD.md`). Write a bullet with the client's display name and the balance you verified in its own interface, such as `- WorkBuddy: 可用 100 积分。` using your actual balance.
3. Run `python3 -B install.py` to register the Pi RPC provider in T3 Code, then run `make status` to inspect the configured channels. From the provider's `desktop-ds/workbuddy` starting channel, submit the following with a new 16-character lowercase hexadecimal task ID.

```text
DS_TASK_018ab472e05cf639
Reply with the words "Desktop relay test" between the requested receipt markers.
DS_END
```

The relay can start a supported idle client, verify its reply and close it when the session and client state permit. If a submission is uncertain, use `DS_READ_018ab472e05cf639` to check that original task.

For an optional Windows secondary host, copy `bridges/win_bridge.mjs` to `%USERPROFILE%\.t3\ds-desktop\win_bridge.mjs` on that host and set `remote_host` to the SSH alias for the Windows account that runs the clients.

## Supported Desktop Clients (Official Homepages)

> Install and sign in to any subset of the clients below manually from their official portals. The relay **never downloads installers, automates account signup/sign-in, or auto-clicks daily check-in buttons**; it only orchestrates already-installed clients and optionally audits quota logs read-only.

### macOS Local Host (Primary)

| Key | Client | Transport | Official Portal |
| :--- | :--- | :--- | :--- |
| `workbuddy` | WorkBuddy (Tencent) | macOS Accessibility | https://www.codebuddy.cn/work/ |
| `doubao` | Doubao Work (豆包工作) | macOS Accessibility | https://www.doubao.com/work |
| `loomy` | Loomy (iFLYTEK 科大讯飞) | macOS Accessibility | https://loomy.xunfei.cn/download |
| `trae` | TRAE CN (ByteDance) | Local Loopback CDP | https://www.trae.com.cn |
| `phanthy` | PhanthyWork | macOS Accessibility | https://code.phanthy.com/download |
| `qwen` | Qwen Work (千问办公) | Local Loopback CDP | https://qwenwork.cn/download |

### Optional Windows Secondary Host (via SSH + `bridges/win_bridge.mjs`)

| Key | Client | Transport | Official Portal |
| :--- | :--- | :--- | :--- |
| `raccoon` | SenseTime Raccoon (商汤小浣熊) | Windows Loopback CDP (`19221`) | https://www.xiaohuanxiong.com/download |
| `lingxi` | WPS Lingxi (WPS 灵犀) | Windows Loopback CDP (`19222`) | https://lingxi.wps.cn/official/download |
| `officeace` | Huawei Cloud OfficeAce (果办) | Windows Loopback CDP (`19223`) | https://www.huaweicloud.com/product/officeace/download.html |
| `codearts` | Huawei Cloud CodeArts (华为云码道) | Windows Loopback CDP (`19224`) | https://codearts.huaweicloud.com/ |
| `minimax` | MiniMax Code | Windows Loopback CDP (`19225`) | https://agent.minimax.cn/download |

## Common Operations

```bash
# Concurrent readiness check across all channels
make status

# Health check & safe stale-pending recovery
python3 -B doctor.py
python3 -B doctor.py --fix-stale

# Full test suite + privacy/hardcoding audit
make test
make audit-privacy

# Register / unregister as local T3 Pi RPC provider
python3 -B install.py
python3 -B install.py --remove
```

## License

[MIT](LICENSE)
