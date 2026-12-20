#!/usr/bin/env node
/**
 * 2G (Windows) Electron CDP bridge for T3 Desktop DS orchestration.
 * Zero external dependencies (uses Node 26 built-in fetch + WebSocket).
 * Loopback-only (127.0.0.1). Never exposes ports externally.
 */
import { execFileSync, spawnSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

const HOME = os.homedir();
const LOCAL_APP = process.env.LOCALAPPDATA || path.join(HOME, "AppData", "Local");
const BASE_DIR = path.join(HOME, ".t3", "ds-desktop");

const CLIENTS = {
  raccoon: {
    name: "商汤小浣熊",
    port: 19221,
    exe: "C:\\Program Files\\@raccoonoffice-desktop\\商汤小浣熊.exe",
    pageMatch: (p) => p.type === "page" && p.url.startsWith("raccoon-desktop://"),
    modelRe: /DeepSeek[\s-]*V4\.1[\s-]*Fla/i,
    modelSelectors: ['button[aria-label="选择模型与推理强度"]'],
    boxSelector: "div.tiptap.ProseMirror[contenteditable=true]",
    sendSelector: 'button[aria-label="发送"]',
    stopSelector: 'button[aria-label="停止"], button[aria-label^="停止生成"], button[aria-label^="停止回答"]',
    newTaskSelector: 'button[aria-label="新建任务"]',
    enterSends: false,
  },
  lingxi: {
    name: "WPS 灵犀",
    port: 19222,
    exe: path.join(LOCAL_APP, "Programs", "lingxi-desktop", "WPS 灵犀.exe"),
    pageMatch: (p) => p.type === "page" && p.url.includes("lingxi.wps.cn"),
    modelRe: /DeepSeek[\s-]*V4\.1[\s-]*Fla/i,
    modelSelectors: [".check-skill-button", "button"],
    boxSelector: "div.editor[contenteditable=true]",
    sendSelector: ".voice-send-btn:not(.voice-send-btn--voice)",
    stopSelector: 'button[aria-label*="停止"], .voice-send-btn--stop, [class*="stop-btn"]',
    newTaskSelector: ".claw-aside__action",
    enterSends: true,
  },
  officeace: {
    name: "果办 OfficeAce",
    port: 19223,
    exe: path.join(LOCAL_APP, "Programs", "OfficeAce", "OfficeAce.exe"),
    pageMatch: (p) => p.type === "page" && p.url.startsWith("https://127.0.0.1"),
    modelRe: /DeepSeek[\s-]*V4\.1[\s-]*Fla/i,
    modelSelectors: ["button", "div"],
    boxSelector: "div[contenteditable=true]",
    sendSelector: "",
    stopSelector: 'button[aria-label*="停止"], button[title*="停止"]',
    newTaskSelector: "button.ui-menu-item",
    enterSends: true,
  },
  codearts: {
    name: "华为云码道 CodeArts",
    port: 19224,
    exe: path.join(LOCAL_APP, "Programs", "CodeArts", "CodeArts.exe"),
    pageMatch: (p) => p.type === "page" && p.url.includes("CodeArts"),
    modelRe: /DeepSeek[\s-]*V4\.1[\s-]*Fla/i,
    modelSelectors: ['button[title="模型"]'],
    boxSelector: "textarea.mc-textarea",
    sendSelector: "button.mc-button",
    stopSelector: 'button[aria-label*="停止"], button[title*="停止"], .mc-stop-btn',
    newTaskSelector: "button, [role=button], div",
    enterSends: true,
  },
  minimax: {
    name: "MiniMax Code",
    port: 19225,
    exe: path.join(LOCAL_APP, "Programs", "MiniMax Code", "MiniMax Code.exe"),
    pageMatch: (p) => p.type === "page" && p.url.startsWith("app://"),
    modelRe: /M3\.1[\s-]*Fla/i,
    modelSelectors: [".mavis-model-selector-trigger"],
    boxSelector: "div.tiptap.ProseMirror[contenteditable=true]",
    sendSelector: 'button[aria-label="发送消息"], button[aria-label="发送"]',
    stopSelector: 'button[aria-label*="停止"], button[aria-label*="终止"]',
    newTaskSelector: 'button[aria-label="新建任务"]',
    enterSends: true,
  },
};

function isScreenLocked() {
  try {
    const out = execFileSync("tasklist", ["/FI", "IMAGENAME eq LogonUI.exe", "/NH"], {
      encoding: "utf-8",
      timeout: 3000,
    });
    return out.includes("LogonUI.exe");
  } catch {
    return false;
  }
}

function runPsUtf8(script, timeout = 8000) {
  const b64 = Buffer.from(script, "utf16le").toString("base64");
  return spawnSync("powershell", ["-NoProfile", "-EncodedCommand", b64], {
    encoding: "utf-8",
    timeout,
  });
}

function isProcessRunning(exePath) {
  const stem = path.basename(exePath, ".exe");
  const r = runPsUtf8(`if (Get-Process -Name ${JSON.stringify(stem)} -ErrorAction SilentlyContinue) { Write-Output "YES" } else { Write-Output "NO" }`);
  const result = (r.stdout || "").trim();
  if (r.status !== 0 || !["YES", "NO"].includes(result)) return null;
  return result === "YES";
}

async function getCdpPage(cfg) {
  let rows;
  try {
    const res = await fetch(`http://127.0.0.1:${cfg.port}/json/list`, {
      signal: AbortSignal.timeout(3000),
    });
    if (!res.ok) return null;
    rows = await res.json();
    if (!Array.isArray(rows)) return null;
  } catch {
    return null;
  }
  const matched = rows.filter(cfg.pageMatch);
  if (matched.length === 1) return matched[0];
  if (matched.length > 1) return { ambiguous: true };
  const pages = rows.filter((p) => p.type === "page");
  if (pages.length === 1) return pages[0];
  return pages.length > 1 ? { ambiguous: true } : { empty: true };
}

class CDPClient {
  constructor(wsUrl) {
    this.wsUrl = wsUrl;
    this.id = 0;
    this.ws = null;
    this.pending = new Map();
  }
  async connect(timeoutMs = 5000) {
    return new Promise((resolve, reject) => {
      const ws = new WebSocket(this.wsUrl);
      const timer = setTimeout(() => {
        try { ws.close(); } catch {}
        reject(new Error("cdp_connect_timeout"));
      }, timeoutMs);
      ws.onopen = () => {
        clearTimeout(timer);
        this.ws = ws;
        resolve();
      };
      ws.onmessage = (ev) => {
        try {
          const msg = JSON.parse(ev.data.toString());
          if (msg.id && this.pending.has(msg.id)) {
            const { resolve: res, reject: rej, timer: t } = this.pending.get(msg.id);
            clearTimeout(t);
            this.pending.delete(msg.id);
            if (msg.error) rej(new Error(msg.error.message || "cdp_error"));
            else res(msg.result);
          }
        } catch {}
      };
      ws.onerror = (err) => {
        clearTimeout(timer);
        reject(err);
      };
    });
  }
  call(method, params = {}, timeoutMs = 8000) {
    const id = ++this.id;
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        this.pending.delete(id);
        reject(new Error("cdp_call_timeout"));
      }, timeoutMs);
      this.pending.set(id, { resolve, reject, timer });
      this.ws.send(JSON.stringify({ id, method, params }));
    });
  }
  async eval(expression) {
    const r = await this.call("Runtime.evaluate", {
      expression,
      returnByValue: true,
      awaitPromise: true,
    });
    if (r?.exceptionDetails) {
      throw new Error(r.exceptionDetails.text || "eval_exception");
    }
    return r?.result?.value;
  }
  close() {
    try { this.ws?.close(); } catch {}
  }
}

function buildCheckExpr(key, cfg, previous) {
  return `(() => {
    const vis = (el) => {
      if (!el) return false;
      const r = el.getBoundingClientRect();
      return r.width > 0 && r.height > 0;
    };
    const key = ${JSON.stringify(key)};
    const modelRe = new RegExp(${JSON.stringify(cfg.modelRe.source)}, "i");
    const bodyText = document.body?.innerText || "";

    // 1. Check login wall / quota exhausted / rate limit
    if (/请先登录|扫码登录|立即登录|手机号登录/.test(bodyText) && !document.querySelector(${JSON.stringify(cfg.boxSelector)})) {
      return { state: "login_required", deepSeek: false };
    }
    if (/积分不足|额度已用尽|余额不足|今日额度已用完/.test(bodyText) && document.querySelector('[role="dialog"], [aria-modal="true"]')) {
      return { state: "quota_exhausted", deepSeek: false };
    }

    // 2. Check generating / stop button
    const stopSel = ${JSON.stringify(cfg.stopSelector)};
    if (stopSel) {
      const stops = [...document.querySelectorAll(stopSel)].filter(vis);
      if (stops.length > 0) return { state: "busy", deepSeek: true };
    }

    // 3. Check editor box
    const boxes = [...document.querySelectorAll(${JSON.stringify(cfg.boxSelector)})].filter(vis);
    if (boxes.length === 0) return { state: "not_idle_home", deepSeek: false };
    if (boxes.length > 1) return { state: "editor_ambiguous", deepSeek: false };
    const box = boxes[0];
    const rawVal = (box.tagName === "TEXTAREA" || box.tagName === "INPUT") ? box.value : box.innerText;
    const val = (rawVal || "").replace(/^\\n|\\n$/g, "").trim();

    // 4. Confirm target model
    const modelSels = ${JSON.stringify(cfg.modelSelectors)};
    let modelFound = false;
    let modelText = "";
    for (const sel of modelSels) {
      for (const el of document.querySelectorAll(sel)) {
        if (!vis(el)) continue;
        const txt = ((el.textContent || "") + " " + (el.innerText || "")).replace(/\\s+/g, " ").trim();
        if (txt.length <= 80 && modelRe.test(txt)) {
          modelFound = true;
          modelText = txt;
          break;
        }
      }
      if (modelFound) break;
    }
    if (!modelFound) {
      // Fallback: check body text near input area
      const formText = (box.closest("form")?.textContent || box.parentElement?.parentElement?.parentElement?.textContent || "");
      if (modelRe.test(formText)) {
        modelFound = true;
        modelText = formText.match(modelRe)?.[0] || "";
      }
    }
    if (!modelFound) return { state: "model_unconfirmed", deepSeek: false };

    // 5. Draft check
    if (val !== "") return { state: "check_draft", deepSeek: true, draftCharacters: val.length };

    // 6. Check if on an old conversation with previous verified token
    const prev = ${JSON.stringify(previous || "")};
    const hasConversation = (() => {
      if (key === "raccoon") return !bodyText.includes("你的任务，一爪搞定");
      if (key === "lingxi") return !bodyText.includes("你说，灵犀来做");
      if (key === "officeace") return !bodyText.includes("有什么需要我办的");
      if (key === "codearts") return !bodyText.includes("让每个想法触手可及");
      if (key === "minimax") return !bodyText.includes("问任何问题") && !bodyText.includes("下午好呀") && !bodyText.includes("上午好") && !bodyText.includes("晚上好");
      return false;
    })();

    if (hasConversation) {
      if (prev && bodyText.includes(prev)) {
        return { state: "ready_new_task", deepSeek: true, model: modelText };
      }
      // If there is no previous token but we see completed DX/DZ markers or conversation messages, still treat as ready_new_task only if we can find a new task button and not busy
      return { state: "not_idle_home", deepSeek: true, model: modelText };
    }

    return { state: "ready", deepSeek: true, model: modelText };
  })()`;
}

function buildClickNewTaskExpr(key) {
  return `(() => {
    const vis = (el) => { if (!el) return false; const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
    const key = ${JSON.stringify(key)};
    let btn = null;
    if (key === "raccoon" || key === "minimax") {
      btn = [...document.querySelectorAll('button[aria-label="新建任务"]')].find(vis);
    } else if (key === "lingxi") {
      btn = [...document.querySelectorAll('.claw-aside__action')].find(el => vis(el) && (el.innerText || "").includes("新任务"));
    } else if (key === "officeace") {
      btn = [...document.querySelectorAll('button, [role=button]')].find(el => vis(el) && (el.innerText || "").includes("新建任务"));
    } else if (key === "codearts") {
      btn = [...document.querySelectorAll('button, [role=button], div, span')].find(el => vis(el) && (el.innerText || "").trim() === "新建任务");
    }
    if (!btn || btn.disabled) return false;
    btn.click();
    return true;
  })()`;
}

function buildReceiptExpr(token, echo, stopSelector) {
  const end = "DZ" + token.slice(2);
  return `(() => {
    const vis = (el) => { if (!el) return false; const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
    const globalStop = 'button[aria-label="停止"], button[aria-label^="停止生成"], button[aria-label^="停止回答"], button[aria-label="终止"], button[title="停止"], button[title^="停止生成"], .voice-send-btn--stop, .mc-stop-btn';
    const stopSelector = ${JSON.stringify(stopSelector || "")};
    const stops = [...document.querySelectorAll([globalStop, stopSelector].filter(Boolean).join(","))].filter(vis);
    if (stops.length > 0) return { state: "pending" };
    const start = ${JSON.stringify(token)};
    const end = ${JSON.stringify(end)};
    const echo = ${JSON.stringify(!!echo)};
    const raw = (document.body?.innerText || "");
    const lines = raw.split(/\\r?\\n/).map(s => s.trim());
    if (!lines.includes(start)) {
      // Some UIs join lines with spaces inside a single bubble; check raw occurrences
      if (echo && raw.includes(start)) return { state: "verified", text: start };
      return { state: "pending" };
    }
    if (echo) return { state: "verified", text: start };
    const i = lines.indexOf(start);
    const j = lines.indexOf(end);
    if (i < 0 || j <= i + 1) return { state: "pending" };
    if (i !== lines.lastIndexOf(start) || j !== lines.lastIndexOf(end)) return { state: "pending" };
    let text = lines.slice(i + 1, j).join("\\n").trim();
    // If the reply contains a fenced/rendered JSON code block, extract exact textContent from <code>
    // to avoid HTML whitespace collapsing (e.g. 4-space indentation turning into 1 space).
    const nodes = [...document.querySelectorAll("div, article, section, main")].filter(el => {
      const t = el.innerText || "";
      return t.includes(start) && t.includes(end);
    });
    if (nodes.length > 0) {
      nodes.sort((a, b) => (a.innerText || "").length - (b.innerText || "").length);
      const box = nodes[0];
      const codeNodes = [...box.querySelectorAll("pre code")].filter(c => c.getBoundingClientRect().width > 0);
      const candidates = codeNodes.length ? codeNodes : [...box.querySelectorAll("pre")].filter(c => c.getBoundingClientRect().width > 0);
      const jsonCodes = candidates
        .map(c => (c.textContent || "").trim())
        .filter(t => t.startsWith("{") || t.startsWith("["));
      if (jsonCodes.length === 1) {
        text = jsonCodes[0];
      }
    }
    const firstNl = text.indexOf(String.fromCharCode(10));
    if (firstNl > 0) {
      const head = text.slice(0, firstNl).trim().toLowerCase();
      const rest = text.slice(firstNl + 1).trim();
      if ((head === "json" || head === "复制" || head === "copy") && (rest.startsWith("{") || rest.startsWith("["))) {
        text = rest;
      }
    }
    if (!text || text.length >= 60000) return { state: "pending" };
    return { state: "verified", text };
  })()`;
}

function buildQuotaExpr(key, cfg) {
  return `(() => {
    const key = ${JSON.stringify(key)};
    const body = (document.body?.innerText || "").replace(/\\s+/g, " ");
    const out = { key, loggedIn: true, summary: "" };
    if (/请先登录|扫码登录|立即登录/.test(body) && body.length < 400) {
      out.state = "login_required";
      out.loggedIn = false;
      out.summary = "未登录";
      return out;
    }
    if (!document.querySelector(${JSON.stringify(cfg.boxSelector)})) return { state: "page_not_ready" };
    out.state = "ok";
    if (key === "raccoon") {
      const el = document.querySelector('button[aria-label^="可用积分"]');
      const aria = el?.getAttribute("aria-label") || "";
      if (!/\\d/.test(aria)) return { state: "page_not_ready" };
      const checked = body.includes("今日已打卡");
      const hasCheckin = !checked && (body.includes("去打卡") || body.includes("打卡抽好礼"));
      out.summary = (aria || "商汤小浣熊已登录") + (checked ? "（今日已打卡）" : hasCheckin ? "（检测到打卡入口）" : "");
      out.hasCheckin = hasCheckin;
      out.checkedToday = checked;
    } else if (key === "lingxi") {
      const el = document.querySelector('button[aria-label^="个人可用智点"]');
      const points = el?.getAttribute("aria-label") || "";
      if (!/\\d/.test(points)) return { state: "page_not_ready" };
      const m = body.match(/DeepSeek[^\\s]*/i);
      out.summary = "WPS 灵犀已登录，免费问答服务体验可用" + (m ? "（" + m[0] + "）" : "") + (points ? "，" + points : "") + "，每月领取";
    } else if (key === "officeace") {
      const m = body.match(/积分\\s*\\d+\\s*\\/\\s*\\d+/);
      if (!m || m[0].replace(/\\s/g, "").endsWith("积分0/0")) return { state: "page_not_ready" };
      out.summary = "果办 OfficeAce 可用 " + m[0];
    } else if (key === "codearts") {
      const hasDs = /DeepSeek-V4\\.1-Fla/i.test(body);
      if (!hasDs) return { state: "page_not_ready" };
      out.summary = "华为云码道 CodeArts 体验版已登录，可用 DeepSeek-V4.1-Flash";
    } else if (key === "minimax") {
      const el = document.querySelector('button[aria-label^="用量:"]');
      const aria = el?.getAttribute("aria-label") || "";
      if (!/\\d/.test(aria)) return { state: "page_not_ready" };
      out.summary = "MiniMax Code " + aria + "（模型 M3.1-Flash）";
    }
    return out;
  })()`;
}

function buildDraftExpr(key, cfg, previous, expected, locked) {
  return `(() => {
    if (!${locked} && document.hasFocus()) return { state: "desktop_handoff" };
    const check = ${buildCheckExpr(key, cfg, previous)};
    if (["ready", "ready_new_task"].includes(check.state) || (check.state === "not_idle_home" && check.deepSeek)) {
      return { state: "no_draft" };
    }
    if (check.state !== "check_draft") return check;
    const boxes = [...document.querySelectorAll(${JSON.stringify(cfg.boxSelector)})]
      .filter(el => el.getClientRects().length > 0);
    if (boxes.length !== 1) return { state: "draft_context_unconfirmed" };
    const box = boxes[0], native = box.tagName === "TEXTAREA";
    if (!native && (!box.isContentEditable ||
        [...box.querySelectorAll("*")].some(el => !["P", "BR"].includes(el.tagName) || el.getAttribute("contenteditable") === "false"))) {
      return { state: "draft_context_unconfirmed" };
    }
    const draft = native ? box.value : box.innerText;
    const launch = String(performance.timeOrigin);
    if (!draft?.trim() || draft.length > 32000) return { state: "draft_context_unconfirmed" };
    if (${expected === null}) return { state: "draft_saved_snapshot", draft, launch };
    const expected = ${JSON.stringify(expected)};
    if (launch !== expected.launch || draft !== expected.expectedDraft) return { state: "draft_changed" };
    box.focus({ preventScroll: true });
    if (document.activeElement !== box || (native ? box.value : box.innerText) !== draft) {
      return { state: "focus_unconfirmed" };
    }
    if (native) {
      box.select();
    } else {
      const range = document.createRange();
      range.selectNodeContents(box);
      const selection = window.getSelection();
      if (!selection) return { state: "focus_unconfirmed" };
      selection.removeAllRanges();
      selection.addRange(range);
    }
    document.execCommand("delete");
    return { state: "draft_clear_unconfirmed" };
  })()`;
}

function launchClient(key, cfg) {
  if (!fs.existsSync(cfg.exe)) return { state: "client_not_installed" };
  fs.mkdirSync(BASE_DIR, { recursive: true });
  const cmdPath = path.join(BASE_DIR, `launch_${key}.cmd`);
  const content = `@echo off\r\nstart "" /MIN "${cfg.exe}" --remote-debugging-address=127.0.0.1 --remote-debugging-port=${cfg.port}\r\n`;
  // PowerShell uses literal single-quoted strings, including the actual CMD line breaks.
  const literal = (value) => "'" + value.replaceAll("'", "''") + "'";
  const ps = `[System.IO.File]::WriteAllText(${literal(cmdPath)}, ${literal(content)}, [System.Text.Encoding]::GetEncoding(936))`;
  if (runPsUtf8(ps).status !== 0) return { state: "launch_script_failed" };
  const taskName = `T3DsLaunch_${key}`;
  const created = spawnSync("schtasks", ["/Create", "/F", "/TN", taskName, "/SC", "ONCE", "/ST", "23:59", "/IT", "/TR", `"${cmdPath}"`], { timeout: 5000 });
  if (created.status !== 0) return { state: "launch_task_failed" };
  const started = spawnSync("schtasks", ["/Run", "/TN", taskName], { timeout: 5000 });
  const removed = spawnSync("schtasks", ["/Delete", "/F", "/TN", taskName], { timeout: 5000 });
  return {
    state: started.status === 0 ? "started" : "launch_unconfirmed",
    taskRemoved: removed.status === 0,
  };
}

function lockedClientIdentity(cfg) {
  if (!isScreenLocked()) return null;
  let rows;
  try {
    rows = execFileSync("netstat", ["-ano", "-p", "tcp"], {
      encoding: "utf-8", timeout: 3000,
    }).split(/\r?\n/).map(line => line.trim().split(/\s+/));
  } catch {
    return null;
  }
  const owners = rows.filter(row =>
    row[0] === "TCP" && row[1] === `127.0.0.1:${cfg.port}` && row[2] === "0.0.0.0:0"
  ).map(row => Number(row[4]));
  if (owners.length !== 1 || !Number.isSafeInteger(owners[0]) || owners[0] <= 0) return null;
  const pid = owners[0];
  const probe = runPsUtf8(`
    $app = Get-Process -Id ${pid} -ErrorAction SilentlyContinue
    if ($app -and $app.Path -ieq ${psLiteral(cfg.exe)} -and
        (Get-Process LogonUI -ErrorAction SilentlyContinue | Where-Object SessionId -eq $app.SessionId)) {
      [string] $app.StartTime.ToFileTimeUtc()
    }
  `);
  const started = (probe.stdout || "").trim();
  return probe.status === 0 && /^\d{16,20}$/.test(started) ? { pid, started, observed: Date.now() } : null;
}

function psLiteral(value) {
  return "'" + value.replaceAll("'", "''") + "'";
}

function quitVerifiedClient(cfg, proof) {
  if (!proof || !Number.isSafeInteger(proof.pid) || proof.pid <= 0 ||
      typeof proof.started !== "string" || !/^\d{16,20}$/.test(proof.started) ||
      !Number.isSafeInteger(proof.observed) || Date.now() - proof.observed > 20000 ||
      Date.now() < proof.observed) {
    return { state: "quit_unconfirmed" };
  }
  const exe = psLiteral(cfg.exe);
  const stem = psLiteral(path.basename(cfg.exe, ".exe"));
  const ps = `
    $ErrorActionPreference = 'Stop'
    $parent = Get-Process -Id ${proof.pid} -ErrorAction SilentlyContinue
    function ClientInstances {
      @(Get-Process -Name ${stem} -ErrorAction SilentlyContinue | Where-Object { $_.Path -ieq ${exe} })
    }
    if (-not $parent) {
      if (@(ClientInstances).Count -eq 0) { 'CLOSED' } else { 'IDENTITY_CHANGED' }
      exit
    }
    if ($parent.Path -ine ${exe} -or [string] $parent.StartTime.ToFileTimeUtc() -ne '${proof.started}') {
      'IDENTITY_CHANGED'; exit
    }
    function ConsoleLocked {
      [bool](Get-Process LogonUI -ErrorAction SilentlyContinue | Where-Object SessionId -eq $parent.SessionId)
    }
    if (-not (ConsoleLocked)) { 'DESKTOP_HANDOFF'; exit }
    # Limit termination to the verified process tree and exact application executable.
    $snapshot = @(ClientInstances)
    $known = @{}
    $known[$parent.Id] = $true
    $session = @(Get-CimInstance Win32_Process -Filter ("SessionId = " + $parent.SessionId))
    $processes = @{}
    foreach ($proc in $session) { $processes[[int] $proc.ProcessId] = $proc }
    do {
      $previous = $known.Count
      foreach ($proc in $session) {
        $parentId = [int] $proc.ParentProcessId
        if ($known.ContainsKey($parentId) -and $processes[$parentId] -and
            $proc.CreationDate -ge $processes[$parentId].CreationDate) {
          $known[[int] $proc.ProcessId] = $true
        }
      }
    } while ($previous -ne $known.Count)
    if ($snapshot | Where-Object { -not $known.ContainsKey($_.Id) }) { 'IDENTITY_CHANGED'; exit }
    $started = @{}
    foreach ($proc in $snapshot) { $started[$proc.Id] = $proc.StartTime.ToFileTimeUtc() }
    if (-not (ConsoleLocked)) { 'DESKTOP_HANDOFF'; exit }
    try { $parent.CloseMainWindow() | Out-Null } catch {}
    for ($i=0; $i -lt 5 -and @(ClientInstances).Count -gt 0; $i++) { Start-Sleep -Milliseconds 250 }
    if (-not (ConsoleLocked)) { 'DESKTOP_HANDOFF'; exit }
    foreach ($proc in @(ClientInstances)) {
      if ($started[$proc.Id] -eq $proc.StartTime.ToFileTimeUtc()) {
        Stop-Process -InputObject $proc -Force -ErrorAction SilentlyContinue
      }
    }
    for ($i=0; $i -lt 8 -and @(ClientInstances).Count -gt 0; $i++) { Start-Sleep -Milliseconds 250 }
    if (@(ClientInstances).Count -eq 0) { 'CLOSED' } else { 'STILL_RUNNING' }
  `;
  const result = runPsUtf8(ps, 14000);
  if (result.status !== 0) return { state: "quit_unconfirmed" };
  switch ((result.stdout || "").trim()) {
    case "CLOSED": return { state: "closed" };
    case "DESKTOP_HANDOFF": return { state: "desktop_handoff" };
    case "IDENTITY_CHANGED": return { state: "quit_identity_changed" };
    default: return { state: "quit_unconfirmed" };
  }
}

function quitClientGraceful(cfg) {
  const stem = path.basename(cfg.exe, ".exe");
  const ps = `
    $procs = Get-Process -Name ${JSON.stringify(stem)} -ErrorAction SilentlyContinue
    if (-not $procs) { Write-Output "CLOSED"; exit 0 }
    $procs | ForEach-Object { try { $_.CloseMainWindow() | Out-Null } catch {} }
    Start-Sleep -Milliseconds 1500
    $left = Get-Process -Name ${JSON.stringify(stem)} -ErrorAction SilentlyContinue
    if ($left) {
      $left | Where-Object { $procs.Id -contains $_.Id } |
        ForEach-Object { try { Stop-Process -Id $_.Id -Force -ErrorAction SilentlyContinue } catch {} }
      Start-Sleep -Milliseconds 800
    }
    $after = @(Get-Process -Name ${JSON.stringify(stem)} -ErrorAction SilentlyContinue).Count
    if ($after -eq 0) { Write-Output "CLOSED" } else { Write-Output "STILL_RUNNING" }
  `;
  const r = runPsUtf8(ps);
  return { state: (r.stdout || "").includes("CLOSED") ? "closed" : "quit_unconfirmed" };
}

async function main() {
  const [, , mode, key] = process.argv;
  if (!key || !CLIENTS[key]) {
    console.log(JSON.stringify({ state: "invalid_client" }));
    return;
  }
  const cfg = CLIENTS[key];
  let payload = {};
  try {
    const stdin = fs.readFileSync(0, "utf-8").trim();
    if (stdin) payload = JSON.parse(stdin);
  } catch {}

  const beforeInput = (state, extra = {}) => ({
    state,
    ...(mode === "send" ? { dispatchStage: "before_input" } : {}),
    ...extra,
  });

  if (mode === "quit_verified") {
    console.log(JSON.stringify(quitVerifiedClient(cfg, payload.closeProof)));
    return;
  }
  if (mode === "launch") {
    const existing = await getCdpPage(cfg);
    if (existing && !existing.ambiguous && !existing.empty) {
      console.log(JSON.stringify({ state: "running" }));
      return;
    }
    const running = isProcessRunning(cfg.exe);
    if (running !== false) {
      console.log(JSON.stringify({ state: running ? "needs_local_cdp" : "process_unconfirmed" }));
      return;
    }
    console.log(JSON.stringify(launchClient(key, cfg)));
    return;
  }

  const page = await getCdpPage(cfg);
  if (!page) {
    const running = isProcessRunning(cfg.exe);
    // Locking the Windows console does not prevent starting this client's loopback CDP.
    console.log(JSON.stringify(beforeInput(
      running === null ? "process_unconfirmed" : running ? "needs_local_cdp" : "not_running",
    )));
    return;
  }
  if (page.ambiguous) {
    console.log(JSON.stringify(beforeInput("ambiguous_window")));
    return;
  }
  if (page.empty) {
    console.log(JSON.stringify(beforeInput("page_not_ready")));
    return;
  }

  const cdp = new CDPClient(page.webSocketDebuggerUrl);
  let stage = "before_input";
  try {
    await cdp.connect();
    if (mode === "check" || mode === "check_background") {
      const res = await cdp.eval(buildCheckExpr(key, cfg, payload.previous));
      console.log(JSON.stringify(res || { state: "view_changed" }));
      return;
    }
    if (mode === "draft_snapshot" || mode === "clear_draft") {
      const clearing = mode === "clear_draft";
      if (clearing && payload.pid !== page.id) {
        console.log(JSON.stringify({ state: "draft_changed" }));
        return;
      }
      const required = clearing ? { launch: payload.launch, expectedDraft: payload.expectedDraft } : null;
      const activity = await cdp.eval(buildDraftExpr(key, cfg, payload.previous, required, isScreenLocked()));
      if (clearing && activity?.state === "draft_clear_unconfirmed") {
        await new Promise(resolve => setTimeout(resolve, 300));
        const after = await cdp.eval(buildDraftExpr(key, cfg, payload.previous, null, isScreenLocked()));
        if (after?.state === "no_draft") {
          console.log(JSON.stringify({ state: "draft_cleared" }));
          return;
        }
      }
      console.log(JSON.stringify(activity?.state === "draft_saved_snapshot"
        ? { ...activity, pid: page.id }
        : { state: activity?.state || "draft_context_unconfirmed" }));
      return;
    }
    if (mode === "quota") {
      const res = await cdp.eval(buildQuotaExpr(key, cfg));
      console.log(JSON.stringify(res || { state: "page_not_ready" }));
      return;
    }
    if (mode === "idle_check" || mode === "quit_idle") {
      const locked = isScreenLocked();
      const inspectActivity = `(() => {
        if (!document.body || document.readyState === "loading") return "page_not_ready";
        if (!${locked} && document.hasFocus()) return "desktop_handoff";
        const stops = document.querySelectorAll(${JSON.stringify(cfg.stopSelector)});
        if ([...stops].some(el => el.getClientRects().length > 0)) return "busy";
        return "idle";
      })()`;
      let activity = await cdp.eval(inspectActivity);
      if (mode === "quit_idle" && activity === "idle") {
        await new Promise(resolve => setTimeout(resolve, 250));
        activity = await cdp.eval(inspectActivity);
      }
      if (activity === "idle" && mode === "quit_idle") {
        cdp.close();
        console.log(JSON.stringify(quitClientGraceful(cfg)));
      } else {
        console.log(JSON.stringify({ state: activity || "view_changed" }));
      }
      return;
    }
    if (mode === "receipt") {
      const token = payload.token || "";
      if (!/^(?:DX[A-F0-9]{12}|AY[A-F0-9]{10})$/.test(token)) {
        console.log(JSON.stringify({ state: "invalid_request" }));
        return;
      }
      const res = await cdp.eval(buildReceiptExpr(token, payload.challenge === "1", cfg.stopSelector));
      if (res?.state === "verified" && cfg.pageMatch(page) && payload.closeWhenVerified === true) {
        const closeProof = lockedClientIdentity(cfg);
        if (closeProof) res.closeProof = closeProof;
      }
      console.log(JSON.stringify(res || { state: "pending" }));
      return;
    }
    if (mode === "send") {
      const token = payload.token || "";
      const prompt = payload.prompt || "";
      if (!/^DX[A-F0-9]{12}$/.test(token) || !prompt || prompt.includes(token) || !prompt.includes(token.slice(2))) {
        console.log(JSON.stringify(beforeInput("invalid_request")));
        return;
      }
      let check = await cdp.eval(buildCheckExpr(key, cfg, payload.previous));
      if (!check) {
        console.log(JSON.stringify(beforeInput("view_changed")));
        return;
      }
      if (check.state === "ready_new_task") {
        const clicked = await cdp.eval(buildClickNewTaskExpr(key));
        if (!clicked) {
          console.log(JSON.stringify(beforeInput("navigation_unconfirmed")));
          return;
        }
        for (let i = 0; i < 10; i++) {
          await new Promise((r) => setTimeout(r, 250));
          check = await cdp.eval(buildCheckExpr(key, cfg, ""));
          if (check?.state === "ready") break;
        }
      }
      if (check?.state !== "ready") {
        console.log(JSON.stringify(beforeInput(check?.state || "view_changed")));
        return;
      }
      // Focus editor
      const focused = await cdp.eval(`(() => {
        const box = [...document.querySelectorAll(${JSON.stringify(cfg.boxSelector)})].find(el => el.getBoundingClientRect().width > 0);
        if (!box) return false;
        box.focus({ preventScroll: true });
        if (document.activeElement !== box && !box.contains(document.activeElement)) {
          box.click();
          box.focus({ preventScroll: true });
        }
        return document.activeElement === box || box.contains(document.activeElement);
      })()`);
      if (!focused) {
        console.log(JSON.stringify(beforeInput("focus_failed")));
        return;
      }
      // Insert text via CDP Input.insertText
      stage = "draft";
      await cdp.call("Input.insertText", { text: prompt });
      await new Promise((r) => setTimeout(r, 150));
      // Verify draft content
      const verified = await cdp.eval(`((expected) => {
        const box = [...document.querySelectorAll(${JSON.stringify(cfg.boxSelector)})].find(el => el.getBoundingClientRect().width > 0);
        if (!box) return { ok: false, len: 0 };
        const raw = (box.tagName === "TEXTAREA" || box.tagName === "INPUT") ? box.value : box.innerText;
        const val = (raw || "").replace(/^\\n|\\n$/g, "");
        return { ok: val === expected, len: val.length };
      })(${JSON.stringify(prompt)})`);
      if (!verified?.ok) {
        console.log(JSON.stringify({ state: "write_unconfirmed", dispatchStage: "draft", writtenCharacters: verified?.len || 0 }));
        return;
      }
      // Submit: click send button if available and enabled, otherwise dispatch Enter
      let submitted = false;
      if (cfg.sendSelector) {
        submitted = await cdp.eval(`(() => {
          const btns = [...document.querySelectorAll(${JSON.stringify(cfg.sendSelector)})].filter(el => el.getBoundingClientRect().width > 0);
          const b = btns.find(el => !el.disabled && el.getAttribute("aria-disabled") !== "true");
          if (!b) return false;
          b.click();
          return true;
        })()`);
      }
      if (!submitted && cfg.enterSends) {
        await cdp.call("Input.dispatchKeyEvent", {
          type: "rawKeyDown",
          windowsVirtualKeyCode: 13,
          nativeVirtualKeyCode: 13,
          key: "Enter",
          code: "Enter",
        });
        await cdp.call("Input.dispatchKeyEvent", {
          type: "char",
          text: "\r",
          unmodifiedText: "\r",
        });
        await cdp.call("Input.dispatchKeyEvent", {
          type: "keyUp",
          windowsVirtualKeyCode: 13,
          nativeVirtualKeyCode: 13,
          key: "Enter",
          code: "Enter",
        });
        submitted = true;
      }
      if (!submitted) {
        console.log(JSON.stringify({ state: "write_unconfirmed", dispatchStage: "draft" }));
        return;
      }
      console.log(JSON.stringify({ state: "pressed", dispatchStage: "submit" }));
      return;
    }
    console.log(JSON.stringify({ state: "unsupported_mode" }));
  } catch (err) {
    const knownState = err?.message === "cdp_call_timeout" ? "page_unresponsive"
      : err?.message === "cdp_connect_timeout" ? "page_not_ready" : null;
    const result = mode !== "send" ? { state: knownState || "adapter_unconfirmed" }
      : stage === "before_input" ? beforeInput(knownState ? "page_not_ready" : "view_changed")
      : { state: "outcome_unknown", dispatchStage: stage };
    console.log(JSON.stringify(result));
  } finally {
    cdp.close();
  }
}

main();
