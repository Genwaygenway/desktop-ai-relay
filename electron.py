#!/usr/bin/env python3
"""Use only an already prepared, hidden Electron client on loopback."""

import http.client
import json
import re

# Reuse the desktop client's existing websocket-client installation without
# importing user startup scripts into the isolated Pi process.
import site
import subprocess
import sys
import time

sys.path.append(site.getusersitepackages())
import websocket


class PageUnavailable(Exception):
    pass


def pages(port):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
    try:
        conn.request("GET", "/json/list")
        rows = [row for row in json.load(conn.getresponse()) if row["type"] == "page"]
    finally:
        conn.close()
    if len(rows) != 1:
        raise PageUnavailable("ambiguous_window" if rows else "page_not_ready")
    url = rows[0]["webSocketDebuggerUrl"]
    if not url.startswith(f"ws://127.0.0.1:{port}/devtools/page/"):
        raise ValueError("unexpected debugger address")
    yield websocket.create_connection(
        url, timeout=5, suppress_origin=True, http_no_proxy=["127.0.0.1"]
    )


def call(ws, method, **params):
    ws.send(json.dumps({"id": 1, "method": method, "params": params}))
    while True:
        r = json.loads(ws.recv())
        if r.get("id") == 1:
            if "error" in r:
                raise RuntimeError(r["error"]["code"])
            return r["result"]


def ev(ws, expr):
    return call(ws, "Runtime.evaluate", expression=expr, returnByValue=True)[
        "result"
    ].get("value")


CLIENTS = {
    "trae": ("cn.trae.app", "/Applications/Trae CN.app/Contents/MacOS/Electron"),
    "qwen": (
        "cn.qwenwork.desktop.mac",
        "/Applications/QwenWorkCN.app/Contents/MacOS/QwenWorkCN",
    ),
}


# Bind only to the requested desktop app and its explicitly loopback-only port.
def endpoint(key):
    bundle, exe = CLIENTS[key]
    check = """import Cocoa
if NSWorkspace.shared.frontmostApplication?.bundleIdentifier == "com.apple.loginwindow" {
    print("locked")
    exit(0)
}
let apps = NSRunningApplication.runningApplications(withBundleIdentifier:CommandLine.arguments[1])
if apps.count==1 { print(apps[0].processIdentifier, apps[0].isHidden && !apps[0].isActive ? "hidden" : "visible") }
else if !apps.isEmpty { print("busy") }"""
    state = subprocess.check_output(
        ["/usr/bin/swift", "-e", check, bundle], text=True
    ).strip()
    if state in ("busy", "locked"):
        return state
    match = re.fullmatch(r"(\d+) (hidden|visible)", state)
    if not match:
        return None
    pid, visibility = match.groups()
    cmd = subprocess.check_output(["/bin/ps", "-p", pid, "-o", "command="], text=True)
    m = re.search(r" --remote-debugging-port=(\d+)\b", cmd)
    if not (
        cmd.startswith(exe + " ")
        and m
        and " --remote-debugging-address=127.0.0.1" in cmd
    ):
        return None
    port = int(m[1])
    local = subprocess.check_output(
        [
            "/usr/sbin/lsof",
            "-nP",
            "-a",
            "-p",
            pid,
            f"-iTCP:{port}",
            "-sTCP:LISTEN",
            "-Fn",
        ],
        text=True,
    )
    if [s for s in local.splitlines() if s.startswith("n")] == [f"n127.0.0.1:{port}"]:
        return (pid, port) if visibility == "hidden" else "busy"


JS = """
(() => {
const t=KEY==='trae', home=t?'.initial-chat-panel-input-wrapper':'.new-task-chat-input';
const roots=[...document.querySelectorAll(home)].filter(x=>x.offsetWidth);
if(document.querySelector('[aria-modal=true],[role="dialog"]'))return 'blocked_dialog';
if(!document.hidden)return 'renderer_visible';
if(!roots.length)return 'not_idle_home';
if(roots.length!==1)return 'ambiguous_window';
// Qwen uses the same editor selector for replies and fresh tasks.
if(!t && [...document.querySelectorAll('button[aria-label="重新生成"],button[aria-label="复制回答"],[data-message-id]')].some(x=>x.offsetWidth))return 'not_idle_home';
const root=roots[0], boxes=root.querySelectorAll('[contenteditable=true]'),
 buttons=root.querySelectorAll(t?'.chat-input-v2-send-button':'button[aria-label="发送消息"]');
if(boxes.length!==1||buttons.length!==1)return 'ambiguous';
const box=boxes[0], b=buttons[0], ds='DeepSeek-V4.1-Flash';
if(![...root.querySelectorAll(t?'.core-model-select-trigger':'button')].some(x=>x.offsetWidth && (x.ariaLabel||x.innerText).trim()===ds))return 'model_unconfirmed';
if(document.querySelector('button[aria-label^="停止"],[role="dialog"],.chat-input-v2-stop-button'))return 'busy';
if(box.querySelector('[contenteditable=false]'))return 'check_draft';
if(!box.offsetWidth||!b.offsetWidth)return 'not_visible_control';
const value=box.innerText.replace(/\\n$/,'');
if(action==='check'||action==='focus'){
 if(value!==''||!b.disabled||box.querySelector('[contenteditable=false]'))return 'check_draft';
 if(action==='focus'){box.focus({preventScroll:true});if(document.activeElement!==box)return 'focus_failed'}
 return 'ready'
}
if(document.activeElement!==box || value!==message||b.disabled)return 'write_unconfirmed';
if(action==='send'){b.click();return 'pressed'}
return 'verified'
})()
"""

NEW_TASK = r"""((token,trae,click)=>{
if(!document.hidden || document.querySelector('[role=dialog],[aria-modal=true]'))return false;
if(!document.body.innerText.split(/\n/).some(line=>line.trim()===token)){
 if(!trae || !/^DZ[A-F0-9]{12}$/.test(token))return false;
 const cards=[...document.querySelectorAll('.turn__agent-row--response .core-finish-card__summary > .markdown-renderer')].filter(x=>x.offsetWidth);
 if(cards.length!==1)return false;
 const card=cards[0],raw=card.textContent.trim(),start='DX'+token.slice(2);
 if(raw.replace(/\s+/g,' ')!==card.innerText.trim().replace(/\s+/g,' '))return false;
 const lines=raw.split(/\n/).map(x=>x.trim());
 if(lines.length<3 || lines[0]!==start || lines.at(-1)!==token || raw.split(start).length!==2 || raw.split(token).length!==2)return false;
}
const boxes=[...document.querySelectorAll('[contenteditable=true],textarea')].filter(box=>box.offsetWidth);
if(boxes.length!==1 || !['','\n'].includes(boxes[0].value ?? boxes[0].innerText)
   || boxes[0].querySelector('[contenteditable=false]'))return false;
const buttons=[...document.querySelectorAll('button,[role=button]')].filter(button=>button.offsetWidth);
if(buttons.some(button=>/^(停止|暂停|Stop generating)/.test(button.ariaLabel||button.innerText)))return false;
const models=[...document.querySelectorAll(trae?'.core-model-select-trigger':'button')].filter(
 model=>model.offsetWidth && (model.ariaLabel||model.innerText).trim()==='DeepSeek-V4.1-Flash');
if(models.length!==1)return false;
const send=buttons.filter(button=>trae?button.matches('.chat-input-v2-send-button'):button.ariaLabel==='发送消息');
if(send.length!==1||!send[0].disabled)return false;
const targets=buttons.filter(button=>trae
  ? button.matches('.task-list-heading-new-task-btn') && (button.ariaLabel||button.innerText)==='新建任务'
  : button.ariaLabel==='新任务' && !button.innerText.trim());
if(targets.length!==1 || targets[0].disabled || !document.hidden)return false;
if(click)targets[0].click();
return true;
})(..."""


# The studio's page/selector checks are shared in design. Keep the T3 payload
# independent from the art studio job protocol and its queue.
def run(key, mode, payload):
    def before_input(state):
        report = {"state": state}
        if mode == "send":
            report["dispatchStage"] = "before_input"
        return report

    ep = endpoint(key)
    if ep == "locked":
        return before_input("desktop_locked")
    if ep == "busy":
        return before_input("not_hidden_or_busy")
    if not ep:
        return before_input("needs_local_cdp")
    sockets = []
    try:
        sockets.extend(pages(ep[1]))
        if len(sockets) != 1:
            return before_input("ambiguous_window")
        ws = sockets[0]
        token = payload.get("token", "")
        prompt = payload.get("prompt", "")
        if (
            mode != "check"
            and not re.fullmatch("DX[A-F0-9]{12}", token)
            and not (mode == "receipt" and re.fullmatch("AY[A-F0-9]{10}", token))
        ):
            return {"state": "invalid_request"}
        if mode == "receipt":
            # Process only the reply delimited by the locally generated nonce.
            script = r"""((start,end,echo,trae)=>{
                if(!document.hidden || document.querySelector('[aria-modal=true],button[aria-label^="停止"],.chat-input-v2-stop-button'))return null;
                let lines=document.body.innerText.split(/\n/).map(x=>x.trim());
                // TRAE renders plain-text newlines as spaces. Only read the completed response.
                if(trae && !echo && !lines.includes(start) && !lines.includes(end)){
                    const cards=[...document.querySelectorAll('.turn__agent-row--response .core-finish-card__summary > .markdown-renderer')].filter(x=>x.offsetWidth);
                    if(cards.length!==1)return null;
                    const card=cards[0],raw=card.textContent.trim();
                    if(raw.replace(/\s+/g,' ')!==card.innerText.trim().replace(/\s+/g,' '))return null;
                    lines=raw.split(/\n/).map(x=>x.trim());
                    if(lines[0]!==start || lines.at(-1)!==end || raw.split(start).length!==2 || raw.split(end).length!==2)return null;
                }
                if(!lines.includes(start))return null;
                if(echo)return {state:'verified'};
                const i=lines.indexOf(start),j=lines.indexOf(end);
                if(i!==lines.lastIndexOf(start)||j!==lines.lastIndexOf(end)||j<=i+1)return null;
                const text=lines.slice(i+1,j).join('\n').trim();
                return text && text.length<60000 ? {state:'verified',text}:null
            })(..."""
            args = [token, "DZ" + token[2:], payload["challenge"] == "1", key == "trae"]
            return ev(ws, script + json.dumps(args) + ")") or {"state": "pending"}

        def step(action):
            args = json.dumps([action, prompt])
            code = JS.replace("KEY", json.dumps(key))
            return (
                ev(ws, "((action,message)=>" + code + ")(..." + args + ")")
                or "view_changed"
            )

        state = step("check")
        for _ in range(4):
            if state != "renderer_visible":
                break
            time.sleep(0.3)
            state = step("check")
        previous = payload.get("previous", "")
        if state == "not_idle_home" and re.fullmatch(r"(?:D[XZ][A-F0-9]{12}|AY[A-F0-9]{10})", previous):
            args = [previous, key == "trae", False]
            if ev(ws, NEW_TASK + json.dumps(args) + ")"):
                if mode == "check":
                    return {"state": "ready_new_task", "deepSeek": True}
                if mode == "send" and prompt and token not in prompt and token[2:] in prompt:
                    args[2] = True
                    if endpoint(key) != ep or not ev(ws, NEW_TASK + json.dumps(args) + ")"):
                        return before_input("navigation_unconfirmed")
                    for _ in range(8):
                        time.sleep(0.25)
                        state = step("check")
                        if state == "ready":
                            break
        if state != "ready" or mode == "check":
            return {**before_input(state), "deepSeek": state == "ready"}
        if mode != "send" or not prompt or token in prompt or token[2:] not in prompt:
            return {"state": "invalid_request"}
        if endpoint(key) != ep or step("focus") != "ready":
            return before_input("focus_failed")
        call(ws, "Input.insertText", text=prompt)
        time.sleep(0.75)
        if step("verify") != "verified" or endpoint(key) != ep:
            return {"state": "write_unconfirmed", "dispatchStage": "draft"}
        state = step("send")
        return {"state": state, "dispatchStage": "submit" if state == "pressed" else "draft"}
    except PageUnavailable as exc:
        return before_input(str(exc))
    finally:
        for ws in sockets:
            ws.close()


if __name__ == "__main__":
    print(json.dumps(run(sys.argv[1], sys.argv[2], json.load(sys.stdin))))
