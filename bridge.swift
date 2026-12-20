import Cocoa
import ApplicationServices

func hasVerifiedEnd(_ value: String, _ end: String, combined: Bool) -> Bool {
    guard !end.isEmpty else { return false }
    if value == end { return true }
    guard combined, end.range(of: "^DZ[A-F0-9]{12}$", options: .regularExpression) != nil,
          value.hasSuffix(end) else { return false }
    let start = "DX" + end.dropFirst(2)
    return value.count > start.count + end.count && value.hasPrefix(start) &&
        value.components(separatedBy: start).count == 2 &&
        value.components(separatedBy: end).count == 2
}

// Local T3 adapter, based on the studio's AX selectors (2026-12-17).
// Normal dispatch runs in the background. Keyboard modes use the verified foreground window.
let args = Array(CommandLine.arguments.dropFirst())
if args == ["--console-activity"] {
    let tracked: [CGEventType] = [.keyDown, .leftMouseDown, .rightMouseDown, .otherMouseDown, .mouseMoved, .scrollWheel]
    let idle = tracked.map { CGEventSource.secondsSinceLastEventType(.hidSystemState, eventType: $0) }.min() ?? .infinity
    if let front = NSWorkspace.shared.frontmostApplication, idle.isFinite, idle >= 0 {
        let lastInput = ProcessInfo.processInfo.systemUptime - idle
        print("{\"front\":\(front.processIdentifier),\"lastInput\":\(lastInput)}")
    }
    exit(0)
}
if args == ["--test-reply-markers"] {
    let start = "DXA1B2C3D4E5F6", end = "DZA1B2C3D4E5F6"
    let cases: [(String, String, Bool, Bool)] = [
        (end, end, false, true),
        (start + "\n正文\n" + end, end, true, true),
        (start + "\n正文\n" + end, end, false, false),
        (start + end, end, true, false),
        (start + start + end, end, true, false),
        (start + end + end, end, true, false),
        ("不匹配" + end, end, true, false),
    ]
    exit(cases.allSatisfy { hasVerifiedEnd($0.0, $0.1, combined: $0.2) == $0.3 } ? 0 : 1)
}
let ids = ["workbuddy":"com.tencent.workbuddy.mac", "doubao":"com.work.pc.doubao",
           "loomy":"com.loomy.desktop", "trae":"cn.trae.app", "phanthy":"com.phanthy.work.desktop",
           "qwen":"cn.qwenwork.desktop.mac"]
guard args.count == 2, let id = ids[args[1]] else { exit(2) }
let key = args[1], mode = args[0]
let ws = NSWorkspace.shared
let original = ws.frontmostApplication?.processIdentifier
let keyboardMode = ["keyboard_clear", "keyboard_probe", "keyboard_send"].contains(mode)
let draftMode = ["draft_snapshot", "clear_draft", "keyboard_clear"].contains(mode)
var keyboardActive = false
var restoreHidden = false
let originalPointer = keyboardMode ? CGEvent(source: nil)?.location : nil
var lastClick: CGPoint?
var restoreDesktop: () -> Void = {}
let paste = NSPasteboard.general.changeCount
var observed = false
let watcher = ws.notificationCenter.addObserver(forName: NSWorkspace.didActivateApplicationNotification,
                                                object: nil, queue: .main) { note in
    if (note.userInfo?[NSWorkspace.applicationUserInfoKey] as? NSRunningApplication)?.bundleIdentifier == id {
        observed = true
    }
}
let sending = ["send", "keyboard_send", "finish_draft"].contains(mode)
var info: [String: Any] = sending ? ["dispatchStage": "before_input"] : [:]
func finish(_ state: String) -> Never {
    restoreDesktop()
    info["state"] = state
    info["activated"] = observed
    info["sameClipboard"] = paste == NSPasteboard.general.changeCount
    info["sameFrontApp"] = original == ws.frontmostApplication?.processIdentifier
    print(String(decoding: try! JSONSerialization.data(withJSONObject: info, options: [.sortedKeys]), as: UTF8.self))
    exit(0)
}
func waitUI(_ seconds: Double) { RunLoop.main.run(until: Date(timeIntervalSinceNow: seconds)) }
let apps = NSRunningApplication.runningApplications(withBundleIdentifier: id)
guard apps.count == 1 else { finish(apps.isEmpty ? "not_running" : "multiple_instances") }
guard AXIsProcessTrusted() else { finish("accessibility_unavailable") }
let app = apps[0]
if key == "workbuddy", let launched = app.launchDate {
    info["clientStartedAt"] = launched.timeIntervalSince1970
}
let root = AXUIElementCreateApplication(app.processIdentifier)
AXUIElementSetMessagingTimeout(root, 0.7)
func read(_ e: AXUIElement, _ name: String) -> AnyObject? {
    var v: CFTypeRef?
    guard AXUIElementCopyAttributeValue(e, name as CFString, &v) == .success else { return nil }
    return v
}
func str(_ e: AXUIElement, _ name: String) -> String { read(e, name) as? String ?? "" }
func flag(_ e: AXUIElement, _ name: String) -> Bool? { read(e, name) as? Bool }
func checkBackground() {
    waitUI(0.012)
    guard let front = ws.frontmostApplication,
          front.bundleIdentifier != "com.apple.loginwindow" else { finish("desktop_locked") }
    if keyboardActive {
        guard app.isActive, !app.isHidden, front.processIdentifier == app.processIdentifier,
              !app.isTerminated else { finish("desktop_handoff") }
        return
    }
    guard !observed, !app.isActive, !app.isTerminated,
          (app.isHidden || key == "workbuddy" || mode == "prepare" || mode == "check_background" || idleMode || keyboardMode || draftMode),
          front.processIdentifier != app.processIdentifier else { finish("not_hidden_or_busy") }
}
func finishReady(_ state: String) -> Never {
    if mode == "prepare", !app.isHidden {
        checkBackground()
        // NSRunningApplication.hide can return before the WindowServer updates isHidden.
        _ = app.hide()
        let deadline = ProcessInfo.processInfo.systemUptime + 2.0
        while !app.isHidden && ProcessInfo.processInfo.systemUptime < deadline {
            waitUI(0.08)
            checkBackground()
        }
        checkBackground()
        guard app.isHidden else { finish("hide_unconfirmed") }
    }
    finish(state)
}
func window() -> AXUIElement {
    guard let wins = read(root, "AXWindows") as? [AXUIElement], wins.count == 1,
          flag(wins[0], "AXModal") != true else { finish("check_windows") }
    return wins[0]
}
func belongsToWindow(_ element: AXUIElement, _ win: AXUIElement) -> Bool {
    let reported = read(element, "AXWindow")
    if reported.map({ CFEqual(win, $0) }) == true { return true }
    // PhanthyWork's hidden web view can return an unusable AXWindow value.
    guard key == "phanthy" else { return false }
    if let reported, CFGetTypeID(reported) == AXUIElementGetTypeID(),
       str(reported as! AXUIElement, "AXRole") == "AXWindow" { return false }
    var child = element
    for _ in 0..<60 {
        guard let parent = read(child, "AXParent"),
              CFGetTypeID(parent) == AXUIElementGetTypeID() else { return false }
        let ancestor = parent as! AXUIElement
        if CFEqual(win, ancestor) { return true }
        if CFEqual(child, ancestor) || str(ancestor, "AXRole") == "AXWindow" { return false }
        child = ancestor
    }
    return false
}
let placeholders = ["workbuddy":"\u{feff}\n今天帮你做些什么？@ 添加上下文，/调用技能与指令",
                    "doubao":"把任务交给豆包工作，/ 使用技能或 @ 添加资料\n", "trae":"\n", "qwen":"\n"]
let hint = placeholders[key] ?? ""
func emptyComposer(_ value: String) -> Bool {
    value == hint || (key == "workbuddy" && ["", "\n", "\u{feff}\n"].contains(value))
}
func normalizeSmartPunctuation(_ text: String) -> String {
    text.replacingOccurrences(of: "\u{201C}", with: "\"")
        .replacingOccurrences(of: "\u{201D}", with: "\"")
        .replacingOccurrences(of: "\u{2018}", with: "'")
        .replacingOccurrences(of: "\u{2019}", with: "'")
        .replacingOccurrences(of: "\u{2014}", with: "--")
}
func matchesDraft(_ value: String, _ expected: String) -> Bool {
    if [expected, expected + "\n", "\u{feff}" + expected, "\u{feff}" + expected + "\n"].contains(value) {
        return true
    }
    let normVal = normalizeSmartPunctuation(value)
    let normExp = normalizeSmartPunctuation(expected)
    return [normExp, normExp + "\n", "\u{feff}" + normExp, "\u{feff}" + normExp + "\n"].contains(normVal)
}
struct Screen {
    var newTask = [AXUIElement]()
    var fields = [AXUIElement]()
    var buttons = [AXUIElement]()
    var models = [AXUIElement]()
    var phanthyDefault = [AXUIElement]()
    var home = false
    var busy = false
    var count = 0
    var blockReason: String?
    var blocked: Bool { blockReason != nil }
    var output = [String]()
    var ownsConversation = false
    var lastReply = false
    var receipt = false
    var completedStudioJob = false
    mutating func walk(_ e: AXUIElement, depth: Int = 0) {
        count += 1
        guard depth < 60, count < 2400 else { finish("scan_limit") }
        let r = str(e, "AXRole")
        guard !r.isEmpty else { finish("view_changed") }
        let c = read(e, "AXDOMClassList") as? [String] ?? []
        let title = str(e, "AXTitle"), desc = str(e, "AXDescription")
        let labels = [title,desc,str(e,"AXHelp")]
        if r == "AXStaticText", !token.isEmpty || !previous.isEmpty || !studioJobPrefix.isEmpty {
            let value = str(e,"AXValue").trimmingCharacters(in:.whitespacesAndNewlines)
            if !message.isEmpty, value == message { ownsConversation = true }
            if !token.isEmpty, value == token { receipt = true }
            if hasVerifiedEnd(value, previous, combined: key == "loomy" || key == "doubao") { lastReply = true }
            if !studioJobPrefix.isEmpty, value.hasPrefix(studioJobPrefix) { completedStudioJob = true }
            if mode == "receipt", !value.isEmpty { output.append(value) }
        }
        if ["AXButton","AXGroup"].contains(r) && (labels.contains(where: { ["停止执行","停止回答","停止输出","取消运行","Stop generating","Stop generation","暂停执行","停止任务"].contains($0) }) ||
          c.contains(where: { $0.contains("stop-generat") || $0.contains("stop-button") || $0.contains("task-running") })) { busy = true }
        if labels.contains("确认支付") { blockReason = "payment_required" }
        else if labels.contains("立即登录") { blockReason = "login_required" }
        else if labels.contains(where: { ["积分不足","额度已用完","余额不足"].contains($0) }) {
            blockReason = "quota_exhausted"
        } else if labels.contains("切换到其他模型") && blockReason == nil {
            blockReason = "model_unconfirmed"
        }
        if blockReason == nil,
           ["AXSheet","AXDialog","AXMenuItem"].contains(r) || str(e,"AXSubrole") == "AXDialog" {
            blockReason = "blocked_dialog"
        }
        if r == "AXTextArea" { fields.append(e) }
        if r == "AXButton" && (labels.contains("停止生成") || labels.contains("停止") || c.contains("cr-send-button--stop")) { busy = true }
        switch key {
        case "workbuddy":
            if c.contains("cr-model-selector__trigger"), desc.hasSuffix("DeepSeek-V4.1-Flash") { models.append(e) }
            if c.contains("cr-send-button"), desc == "发送" { buttons.append(e) }
            if c.contains("wb-home-composer") || c.contains("wb-homepage") || c.contains("homepage-input") { home = true }
            if r == "AXRadioButton", c.contains("conversation-list-tab-button"),
               title == "新建任务" { newTask.append(e) }
        case "doubao":
            if r == "AXButton", c.contains("group/sidebar_nav_item"), labels.contains("新工作任务 ⌘ N") { newTask.append(e) }
            if c.contains("guidance-input-surface") { home = true }
            if r == "AXButton", ["DeepSeek V4.1 Flash 高","DeepSeek V4.1 Flash"].contains(title) { models.append(e) }
            if (r == "AXButton" || r == "AXGroup") && labels.contains("发送") { buttons.append(e) }
        case "loomy":
            if r == "AXButton", c.contains("sidebar-new-task"), labels.contains("新任务") { newTask.append(e) }
            if c.contains("home-composer-topbar") { home = true }
            if r == "AXPopUpButton", (labels.contains("Loomy 模型服务 · deepseek-v4.1-flash-1017") || labels.contains("Loomy 模型服务 · deepseek-v4.1-flash-1214")) { models.append(e) }
            if r == "AXButton", labels.contains("发送") { buttons.append(e) }
        case "trae":
            if c.contains("initial-chat-panel-input-wrapper") { home = true }
            if c.contains("core-model-select-trigger"), str(e,"AXValue") == "DeepSeek-V4.1-Flash" { models.append(e) }
            if c.contains("chat-input-v2-send-button") { buttons.append(e) }
        case "phanthy":
            if r == "AXButton", labels.contains("新建任务") { newTask.append(e) }
            if r == "AXHeading", title == "你有想法，Phanthy有办法" { home = true }
            if r == "AXButton", labels.contains("Phai-A1 expand_more") { phanthyDefault.append(e) }
            if r == "AXButton", labels.contains("deepseek-v4.1-flash-1214 expand_more") ||
                labels.contains("deepseek-v4.1-flash-1214") { models.append(e) }
            if r == "AXButton", labels.contains("运行") { buttons.append(e) }
        case "qwen":
            if c.contains("new-task-chat-input") { home = true }
            if r == "AXPopUpButton", labels.contains("DeepSeek-V4.1-Flash") { models.append(e) }
            if r == "AXButton", labels.contains("发送消息") { buttons.append(e) }
        default: break
        }
        for child in read(e,"AXChildren") as? [AXUIElement] ?? [] { walk(child, depth: depth+1) }
    }
}
func scan() -> Screen {
    var s = Screen()
    s.walk(window())
    checkBackground()
    return s
}
func canRestorePhanthy(_ screen: Screen) -> Bool {
    key == "phanthy" && screen.home && !screen.busy && !screen.blocked && !screen.receipt &&
        screen.models.isEmpty && screen.phanthyDefault.count == 1 && screen.fields.count == 1 &&
        screen.buttons.count == 1 && flag(screen.buttons[0], "AXEnabled") == false &&
        read(screen.fields[0], "AXValue") as? String == ""
}

func restorePhanthy(_ screen: Screen) -> Screen {
    guard mode == "prepare", canRestorePhanthy(screen) else { return screen }
    let win = window(), selector = screen.phanthyDefault[0], field = screen.fields[0]
    guard belongsToWindow(selector, win), belongsToWindow(field, win) else { return screen }
    let wasHidden = app.isHidden
    if wasHidden {
        _ = app.unhide()
        waitUI(0.4)
    }
    defer {
        if wasHidden && !app.isActive && !observed { _ = app.hide() }
    }
    checkBackground()
    guard CFEqual(win, window()), read(field, "AXValue") as? String == "",
          AXUIElementPerformAction(selector, "AXPress" as CFString) == .success else { return screen }
    waitUI(0.7)
    checkBackground()
    let model = "deepseek-v4.1-flash-1214"
    var choices = [AXUIElement](), remaining = 2400
    func find(_ e: AXUIElement, depth: Int = 0) {
        remaining -= 1
        guard remaining > 0 && depth < 55 else { return }
        if str(e, "AXRole") == "AXCheckBox", ["AXTitle", "AXDescription", "AXValue"].contains(where: {
            let name = str(e, $0)
            return name == model || name.hasPrefix(model + ", ")
        }) { choices.append(e) }
        for child in read(e, "AXChildren") as? [AXUIElement] ?? [] { find(child, depth: depth + 1) }
    }
    find(root)
    checkBackground()
    guard CFEqual(win, window()), read(field, "AXValue") as? String == "" else { return screen }
    guard choices.count == 1, belongsToWindow(choices[0], win),
          AXUIElementPerformAction(choices[0], "AXPress" as CFString) == .success else {
        if belongsToWindow(selector, win) { _ = AXUIElementPerformAction(selector, "AXPress" as CFString) }
        return screen
    }
    waitUI(0.7)
    return scan()
}

func editor(_ screen: Screen) -> AXUIElement {
    info["home"] = screen.home
    info["deepSeek"] = screen.models.count == 1
    info["fields"] = screen.fields.count
    info["buttons"] = screen.buttons.count
    guard !screen.receipt else { finish("duplicate") }
    if let block = screen.blockReason { finish(block) }
    guard !screen.busy else { finish("busy") }
    if !screen.home, screen.fields.isEmpty, screen.newTask.isEmpty { finish("page_not_ready") }
    guard screen.home else { finish("not_idle_home") }
    if canRestorePhanthy(screen) { finish("model_reset_to_default") }
    guard screen.models.count == 1 else { finish("model_unconfirmed") }
    guard screen.fields.count == 1 else { finish("editor_ambiguous") }
    let field = screen.fields[0]
    var valueSettable = DarwinBoolean(false)
    let canSetValue = AXUIElementIsAttributeSettable(field,"AXValue" as CFString,&valueSettable) == .success && valueSettable.boolValue
    let current = str(field,"AXValue")
    info["valueSettable"] = canSetValue
    info["emptyValue"] = current.isEmpty || current == "\n" || current == "\u{feff}\n"
    if key == "workbuddy", !emptyComposer(current) { info["draftCharacters"] = current.count }
    info["sendEnabled"] = screen.buttons.first.map { flag($0,"AXEnabled") == true } ?? false
    guard let value = read(field,"AXValue") as? String, emptyComposer(value),
          flag(field,"AXEnabled") == true,
          key == "doubao" ? screen.buttons.isEmpty :
            (screen.buttons.count == 1 && flag(screen.buttons[0],"AXEnabled") == false) else { finish("check_draft") }
    return field
}
func focus(_ box: AXUIElement) {
    checkBackground()
    if flag(box,"AXFocused") != true {
        _ = AXUIElementSetAttributeValue(box,"AXFocused" as CFString,kCFBooleanTrue)
        waitUI(0.25)
    }
}
func exactTarget(_ box: AXUIElement) {
    checkBackground()
    guard belongsToWindow(box, window()), flag(box,"AXFocused") == true,
          read(root,"AXFocusedUIElement").map({ CFEqual(box,$0) }) ?? true else { finish("focus_unconfirmed") }
}
func focusEmptyLoomy(_ box: AXUIElement, window win: AXUIElement) {
    guard key == "loomy", flag(box, "AXFocused") != true else { return }
    checkBackground()
    let view = scan()
    guard CFEqual(win, window()), belongsToWindow(box, win),
          !view.busy, !view.blocked, !view.receipt, view.models.count == 1,
          view.fields.count == 1, CFEqual(view.fields[0], box),
          view.home || view.lastReply, flag(box, "AXEnabled") == true,
          view.buttons.count == 1, flag(view.buttons[0], "AXEnabled") == false,
          read(box, "AXValue") as? String == "" else { finish("view_changed") }
    _ = AXUIElementPerformAction(box, "AXPress" as CFString)
    waitUI(0.35)
    focus(box)
}
// Loomy can lose AX focus while rendering a multiline draft. Never retype it.
func confirmLoomyDraft(_ box: AXUIElement, _ draft: String, _ screen: Screen) {
    let win = window()
    func validate(_ s: Screen) {
        checkBackground()
        guard s.home, !s.busy, !s.blocked, !s.receipt, s.models.count == 1,
              s.fields.count == 1, CFEqual(s.fields[0],box), flag(box,"AXEnabled") == true,
              s.buttons.count == 1, CFEqual(s.buttons[0],screen.buttons[0]),
              flag(s.buttons[0],"AXEnabled") == true, CFEqual(win,window()),
              belongsToWindow(box, win), belongsToWindow(s.buttons[0], win)
        else { finish("view_changed") }
        guard str(box,"AXValue") == draft else { finish("draft_changed") }
    }
    validate(screen)
    if flag(box,"AXFocused") != true {
        guard read(root,"AXFocusedUIElement").map({ CFEqual(box,$0) }) ?? true
        else { finish("focus_unconfirmed") }
        focus(box)
        validate(scan())
        info["refocused"] = true
    }
}
// WorkBuddy's contenteditable rejects AXSelectedText. Direct a single character
// at the verified background process. No paste, Return, or global key events.
func typeInBuddy(_ box: AXUIElement, _ text: String, empty: String) {
    guard key == "workbuddy", mode == "send", !text.isEmpty,
          !text.unicodeScalars.contains(where: CharacterSet.controlCharacters.contains),
          text.allSatisfy({ $0.utf16.count <= 16 }),
          let source = CGEventSource(stateID: .privateState) else { finish("unsupported_input") }
    var prefix = ""
    for (index, character) in text.enumerated() {
        if index % 24 == 0 {
            let state = scan()
            guard state.home, !state.busy, !state.blocked, state.models.count == 1,
                  state.fields.count == 1, CFEqual(state.fields[0],box) else { finish("view_changed") }
        }
        exactTarget(box)
        let before = prefix
        func stillAtPreviousText() -> Bool {
            let value = str(box,"AXValue")
            return before.isEmpty ? value == empty : matchesDraft(value, before)
        }
        guard getppid() > 1, stillAtPreviousText(),
              let down = CGEvent(keyboardEventSource:source, virtualKey:7, keyDown:true),
              let up = CGEvent(keyboardEventSource:source, virtualKey:7, keyDown:false) else { finish("draft_changed") }
        let units = Array(String(character).utf16)
        info["dispatchStage"] = "draft"
        down.flags = []
        up.flags = []
        down.keyboardSetUnicodeString(stringLength:units.count,unicodeString:units)
        up.keyboardSetUnicodeString(stringLength:0,unicodeString:nil)
        down.postToPid(app.processIdentifier)
        up.postToPid(app.processIdentifier)
        prefix.append(character)
        for _ in 0..<(index == 0 ? 60 : 35) {
            waitUI(0.022)
            if matchesDraft(str(box,"AXValue"), prefix) { break }
            guard stillAtPreviousText(), !app.isActive, !observed else { finish("draft_changed") }
        }
        guard matchesDraft(str(box,"AXValue"), prefix) else {
            info["writtenCharacters"] = index
            if index == 0 {
                let unchanged = scan()
                if unchanged.home, !unchanged.busy, !unchanged.blocked,
                   unchanged.models.count == 1, unchanged.fields.count == 1,
                   CFEqual(unchanged.fields[0], box), unchanged.buttons.count == 1,
                   flag(unchanged.buttons[0], "AXEnabled") == false,
                   let value = read(box, "AXValue") as? String, emptyComposer(value) {
                    info["dispatchStage"] = "before_input"
                    finish("input_rejected")
                }
            }
            finish("write_unconfirmed")
        }
    }
    waitUI(0.45)
}
func write(_ box: AXUIElement, text: String, expected: String) {
    exactTarget(box)
    guard read(box,"AXValue") as? String == expected else { finish("draft_changed") }
    if key == "workbuddy" { typeInBuddy(box,text,empty:expected); return }
    let attribute = ["trae","qwen"].contains(key) ? "AXSelectedText" : "AXValue"
    info["dispatchStage"] = "draft"
    guard AXUIElementSetAttributeValue(box,attribute as CFString,text as CFString) == .success else { finish("write_unconfirmed") }
    waitUI(0.6)
    if key == "loomy" {
        var r=CFRange(location:0,length:0)
        let rng=AXValueCreate(.cfRange,&r)!
        _=AXUIElementSetAttributeValue(box,"AXSelectedTextRange" as CFString,rng)
        waitUI(1.0)
    }
    for _ in 0..<15 {
        waitUI(0.2)
        checkBackground()
        if str(box,"AXValue") != expected { break }
    }
    waitUI(0.4)
}

let input = (try? JSONSerialization.jsonObject(with:FileHandle.standardInput.readDataToEndOfFile())) as? [String:String] ?? [:]
let previous = input["previous"] ?? ""
let token = input["token"] ?? ""
let challenge = input["challenge"] == "1"
let message = input["prompt"] ?? ""
let idleMode = mode == "idle_check" || mode == "quit_idle"
let jobID = idleMode ? input["completedStudioJob"] ?? "" : ""
let studioJobPrefix = jobID.range(of: "^[a-f0-9]{32}$", options: .regularExpression) == nil ? "" : "小美研究 \(jobID)。"
let readOnlyCheck = mode == "check" || mode == "prepare" || mode == "check_background"
guard readOnlyCheck || idleMode || draftMode || mode == "keyboard_probe" ||
      (key == "doubao" && mode == "recover") ||
      (key == "workbuddy" && mode == "clear_short_draft") ||
      (mode == "receipt" && challenge && token.range(of:"^AY[A-F0-9]{10}$",options:.regularExpression) != nil) ||
      token.range(of:"^DX[A-F0-9]{12}$",options:.regularExpression) != nil else { finish("invalid_id") }
checkBackground()
if mode == "quit_idle" {
    // Unified idle-quit rule: close whenever no task is actively generating/running
    // (drafts, old conversations, extra popups, or quit-confirm dialogs do not block exit).
    func hasBusy(_ e: AXUIElement, depth: Int = 0, visited: inout Int) -> Bool {
        visited += 1
        guard depth < 60, visited < 3000 else { finish("scan_limit") }
        let r = str(e, "AXRole")
        guard !r.isEmpty else { finish("view_changed") }
        let c = read(e, "AXDOMClassList") as? [String] ?? []
        let labels = [str(e, "AXTitle"), str(e, "AXDescription"), str(e, "AXHelp")]
        if ["AXButton","AXGroup"].contains(r) && (labels.contains(where: { ["停止执行","停止回答","停止输出","取消运行","Stop generating","Stop generation","暂停执行","停止任务"].contains($0) }) ||
          c.contains(where: { $0.contains("stop-generat") || $0.contains("stop-button") || $0.contains("task-running") })) {
            return true
        }
        if r == "AXButton" && (labels.contains("停止生成") || labels.contains("停止") || c.contains("cr-send-button--stop")) {
            return true
        }
        var children: CFTypeRef?
        let status = AXUIElementCopyAttributeValue(e, "AXChildren" as CFString, &children)
        guard status == .success || status == .noValue || status == .attributeUnsupported
        else { finish("view_changed") }
        for child in children as? [AXUIElement] ?? [] {
            if hasBusy(child, depth: depth + 1, visited: &visited) { return true }
        }
        return false
    }
    func anyWindowBusy() -> Bool {
        guard let wins = read(root, "AXWindows") as? [AXUIElement] else { finish("check_windows") }
        for win in wins {
            var visited = 0
            if hasBusy(win, visited: &visited) { return true }
        }
        return false
    }
    func qwenQuitButton() -> AXUIElement? {
        guard key == "qwen", let windows = read(root, "AXWindows") as? [AXUIElement] else { return nil }
        let dialogs = windows.filter { str($0, "AXSubrole") == "AXDialog" }
        guard dialogs.count == 1,
              let elements = read(dialogs[0], "AXChildren") as? [AXUIElement],
              elements.contains(where: {
                  str($0, "AXRole") == "AXStaticText" &&
                  str($0, "AXValue") == "确定要退出 千问办公 吗？"
              }) else { return nil }
        let buttons = elements.filter {
            str($0, "AXRole") == "AXButton" && str($0, "AXTitle") == "退出" && flag($0, "AXEnabled") == true
        }
        return buttons.count == 1 ? buttons[0] : nil
    }
    guard !anyWindowBusy() else { finish("busy") }
    waitUI(0.25)
    checkBackground()
    guard !anyWindowBusy() else { finish("busy") }
    _ = app.terminate()
    let graceDeadline = ProcessInfo.processInfo.systemUptime + 3.5
    while !app.isTerminated && ProcessInfo.processInfo.systemUptime < graceDeadline { waitUI(0.1) }
    if !app.isTerminated, !app.isActive, let button = qwenQuitButton() {
        checkBackground()
        guard !anyWindowBusy() else { finish("busy") }
        if AXUIElementPerformAction(button, kAXPressAction as CFString) == .success {
            let confirmDeadline = ProcessInfo.processInfo.systemUptime + 2.5
            while !app.isTerminated && ProcessInfo.processInfo.systemUptime < confirmDeadline { waitUI(0.1) }
        }
    }
    if !app.isTerminated, !app.isActive {
        guard !anyWindowBusy() else { finish("busy") }
        _ = app.forceTerminate()
        let forceDeadline = ProcessInfo.processInfo.systemUptime + 2.5
        while !app.isTerminated && ProcessInfo.processInfo.systemUptime < forceDeadline { waitUI(0.1) }
    }
    finish(app.isTerminated ? "closed" : "quit_unconfirmed")
}
if mode == "check_background" { info["windowHidden"] = app.isHidden }
var initial = scan()
func activateKeyboardWindow(_ win: AXUIElement) {
    checkBackground()
    restoreHidden = app.isHidden
    _ = app.activate()
    let deadline = ProcessInfo.processInfo.systemUptime + 2
    while !app.isActive && ProcessInfo.processInfo.systemUptime < deadline { waitUI(0.05) }
    keyboardActive = app.isActive
    if keyboardActive {
        restoreDesktop = {
            guard app.isActive, ws.frontmostApplication?.processIdentifier == app.processIdentifier else { return }
            if let point = CGEvent(source: nil)?.location, let lastClick, let originalPointer,
               hypot(point.x - lastClick.x, point.y - lastClick.y) < 2 {
                CGWarpMouseCursorPosition(originalPointer)
            }
            if restoreHidden { _ = app.hide() }
            if let original, let prior = NSRunningApplication(processIdentifier: original) { _ = prior.activate() }
            waitUI(0.18)
        }
    }
    guard keyboardActive, CFEqual(win, window()) else { finish("foreground_unconfirmed") }
    checkBackground()
}
func clickVerified(_ element: AXUIElement, in win: AXUIElement, submitting: Bool = false) {
    checkBackground()
    guard CFEqual(win, window()), belongsToWindow(element, win),
          let pos = read(element, "AXPosition"), let size = read(element, "AXSize"),
          CFGetTypeID(pos) == AXValueGetTypeID(), CFGetTypeID(size) == AXValueGetTypeID() else {
        finish("click_target_unconfirmed")
    }
    var origin = CGPoint.zero, extent = CGSize.zero
    guard AXValueGetValue(pos as! AXValue, .cgPoint, &origin),
          AXValueGetValue(size as! AXValue, .cgSize, &extent),
          extent.width > 0, extent.height > 0 else { finish("click_target_unconfirmed") }
    let point = CGPoint(x: origin.x + extent.width / 2, y: origin.y + extent.height / 2)
    var hit: AXUIElement?
    guard AXUIElementCopyElementAtPosition(AXUIElementCreateSystemWide(), Float(point.x), Float(point.y), &hit) == .success
    else { finish("click_target_unconfirmed") }
    for _ in 0..<32 {
        guard let current = hit else { break }
        if CFEqual(current, element) {
            let source = CGEventSource(stateID: .privateState)
            guard let down = CGEvent(mouseEventSource: source, mouseType: .leftMouseDown, mouseCursorPosition: point, mouseButton: .left),
                  let up = CGEvent(mouseEventSource: source, mouseType: .leftMouseUp, mouseCursorPosition: point, mouseButton: .left)
            else { finish("keyboard_unavailable") }
            checkBackground()
            if submitting { info["dispatchStage"] = "submit" }
            lastClick = point
            down.post(tap: .cghidEventTap)
            up.post(tap: .cghidEventTap)
            waitUI(0.2)
            return
        }
        guard let parent = read(current, "AXParent"), CFGetTypeID(parent) == AXUIElementGetTypeID() else { break }
        hit = (parent as! AXUIElement)
    }
    finish("click_target_unconfirmed")
}
func keyboardKey(_ code: CGKeyCode, flags: CGEventFlags = [], text: String? = nil) {
    checkBackground()
    let source = CGEventSource(stateID: .privateState)
    guard let down = CGEvent(keyboardEventSource: source, virtualKey: code, keyDown: true),
          let up = CGEvent(keyboardEventSource: source, virtualKey: code, keyDown: false) else {
        finish("keyboard_unavailable")
    }
    down.flags = flags
    up.flags = flags
    if let text {
        let units = Array(text.utf16)
        units.withUnsafeBufferPointer {
            down.keyboardSetUnicodeString(stringLength: $0.count, unicodeString: $0.baseAddress)
            up.keyboardSetUnicodeString(stringLength: $0.count, unicodeString: $0.baseAddress)
        }
    }
    down.post(tap: .cghidEventTap)
    up.post(tap: .cghidEventTap)
}
func deleteExactDraft(_ box: AXUIElement, _ win: AXUIElement, _ value: String) {
    clickVerified(box, in: win)
    exactTarget(box)
    guard read(box, "AXValue") as? String == value else { finish("draft_changed") }
    keyboardKey(0, flags: .maskCommand)
    waitUI(0.15)
    exactTarget(box)
    guard let selected = read(box, "AXSelectedText") as? String,
          selected == value || selected == value.trimmingCharacters(in: CharacterSet(charactersIn: "\n\u{feff}")),
          !selected.isEmpty, read(box, "AXValue") as? String == value else { finish("selection_unconfirmed") }
    keyboardKey(51)
}
if draftMode {
    func draftField(_ screen: Screen) -> (AXUIElement, String) {
        if let reason = screen.blockReason { finish(reason) }
        guard !screen.busy, (screen.home || screen.lastReply || (
                screen.models.count == 1 && screen.newTask.count == 1 && screen.buttons.count == 1
              )), screen.fields.count == 1,
              let value = read(screen.fields[0], "AXValue") as? String,
              flag(screen.fields[0], "AXEnabled") == true else { finish("draft_context_unconfirmed") }
        return (screen.fields[0], value)
    }
    let win = window()
    let (box, value) = draftField(initial)
    let context = (app.launchDate?.timeIntervalSince1970).map { String($0) } ?? ""
    guard belongsToWindow(box, win), !context.isEmpty else { finish("draft_context_unconfirmed") }
    let empty = emptyComposer(value) || ["", "\n", "\u{feff}\n"].contains(value)
    if mode == "draft_snapshot" {
        guard !empty else { finish("no_draft") }
        guard value.utf8.count <= 128_000 else { finish("draft_too_large") }
        info["draft"] = value
        info["launch"] = context
        info["pid"] = String(app.processIdentifier)
        finish("draft_saved_snapshot")
    }
    guard !empty, input["expectedDraft"] == value, input["launch"] == context,
          input["pid"] == String(app.processIdentifier) else { finish("draft_changed") }
    if mode == "keyboard_clear" {
        activateKeyboardWindow(win)
        let (currentBox, currentValue) = draftField(scan())
        guard CFEqual(currentBox, box), currentValue == value else { finish("draft_changed") }
        deleteExactDraft(box, win, value)
    } else {
        focus(box)
        exactTarget(box)
        guard read(box, "AXValue") as? String == value else { finish("draft_changed") }
        guard AXUIElementSetAttributeValue(box, "AXValue" as CFString, "" as CFString) == .success
        else { finish("draft_clear_unconfirmed") }
    }
    waitUI(0.65)
    let (updatedBox, updatedValue) = draftField(scan())
    guard CFEqual(win, window()), CFEqual(updatedBox, box),
          emptyComposer(updatedValue) || ["", "\n", "\u{feff}\n"].contains(updatedValue),
          !scan().buttons.contains(where: { flag($0, "AXEnabled") == true })
    else { finish("draft_clear_unconfirmed") }
    finish("draft_cleared")
}
if idleMode {
    func idleEditor(_ screen: Screen) -> AXUIElement {
        if let reason = screen.blockReason { finish(reason) }
        guard !screen.busy else { finish("busy") }
        guard screen.home || screen.lastReply || screen.completedStudioJob else { finish("not_idle_home") }
        guard screen.fields.count == 1, let value = read(screen.fields[0], "AXValue") as? String,
              emptyComposer(value) || ["", "\n", "\u{feff}\n"].contains(value) ||
                (key == "doubao" && value == "发消息或创建任务... / 使用技能 @ 添加资料\n"),
              key == "doubao" ? screen.buttons.isEmpty :
                (screen.buttons.count == 1 && flag(screen.buttons[0], "AXEnabled") == false)
        else { finish("check_draft") }
        return screen.fields[0]
    }
    let win = window()
    let editor = idleEditor(initial)
    waitUI(key == "workbuddy" ? 1.0 : 0.2)
    guard CFEqual(win, window()), CFEqual(editor, idleEditor(scan())) else { finish("view_changed") }
    if mode == "idle_check" { finish("idle") }
    checkBackground()
    guard app.terminate() else { finish("quit_unconfirmed") }
    let deadline = ProcessInfo.processInfo.systemUptime + (key == "qwen" ? 10 : 4)
    while !app.isTerminated && ProcessInfo.processInfo.systemUptime < deadline { waitUI(0.1) }
    finish(app.isTerminated ? "closed" : "quit_unconfirmed")
}
if mode == "clear_short_draft" {
    guard key == "workbuddy", initial.home, !initial.busy, !initial.blocked,
          initial.models.count == 1, initial.fields.count == 1, initial.buttons.count == 1,
          flag(initial.buttons[0], "AXEnabled") == true,
          let value = read(initial.fields[0], "AXValue") as? String,
          !emptyComposer(value), (1...2).contains(value.count) else { finish("clear_conditions_changed") }
    let box = initial.fields[0]
    focus(box)
    exactTarget(box)
    guard read(box, "AXValue") as? String == value,
          AXUIElementSetAttributeValue(box, "AXValue" as CFString, "" as CFString) == .success
    else { finish("draft_clear_unconfirmed") }
    waitUI(0.55)
    guard CFEqual(editor(scan()), box) else { finish("view_changed") }
    finish("short_draft_cleared")
}
if mode == "prepare" { initial = restorePhanthy(initial) }
if mode == "receipt" {
    // Loomy's hidden renderer may suspend. Refresh only the selection of our own input.
    if key == "loomy", initial.fields.count == 1, !message.isEmpty, !initial.blocked, !initial.receipt,
       (initial.home && str(initial.fields[0],"AXValue") == message && !initial.busy) ||
       (initial.ownsConversation && !initial.home && str(initial.fields[0],"AXValue").isEmpty && initial.busy) {
        let field = initial.fields[0]
        exactTarget(field)
        guard [message,""].contains(str(field,"AXValue")) else { finish("view_changed") }
        var range = CFRange(location:0,length:0)
        _ = AXUIElementSetAttributeValue(field,"AXSelectedTextRange" as CFString,AXValueCreate(.cfRange,&range)!)
        waitUI(0.8)
        initial = scan()
    }
    guard !initial.blocked, !initial.busy else { finish("pending") }
    if challenge { finish(initial.receipt ? "verified" : "pending") }
    let end = "DZ" + token.dropFirst(2)
    // WorkBuddy auto-titles can repeat the opening nonce in two navigation labels.
    // Allow one exact pair of standalone delimiters. Keep the strict fallback for
    // a single combined text block and never accept duplicate response frames.
    var lines = initial.output
    if key == "workbuddy",
       let start = lines.firstIndex(of: token), let stop = lines.firstIndex(of: end),
       start < stop, lines.filter({ $0 == token }).count == 1,
       lines.filter({ $0 == end }).count == 1,
       lines.joined(separator:"\n").components(separatedBy:end).count == 2,
       lines.prefix(start).allSatisfy({ !$0.contains(token) ||
           ($0.hasPrefix(token) && $0.count > token.count && $0.count <= 80) }) {
        lines = Array(lines[start...])
    }
    let text = lines.joined(separator:"\n")
    guard let first = text.range(of:token), let last = text.range(of:end,range:first.upperBound..<text.endIndex),
          text.components(separatedBy: token).count == 2, text.components(separatedBy: end).count == 2 else { finish("pending") }
    let answer = text[first.upperBound..<last.lowerBound].trimmingCharacters(in:.whitespacesAndNewlines)
    guard !answer.isEmpty, answer.count < 60000 else { finish("pending") }
    info["text"] = answer
    finish("verified")
}
// Start a new task only after identifying the completed response from our own run.
if ["workbuddy","loomy","phanthy"].contains(key), initial.lastReply, !initial.home,
   !initial.busy, !initial.blocked, initial.models.count == 1, initial.fields.count == 1,
   initial.buttons.count == 1, flag(initial.buttons[0],"AXEnabled") == false,
   initial.newTask.count == 1, flag(initial.newTask[0],"AXEnabled") == true,
   let draft = read(initial.fields[0],"AXValue") as? String,
   ["", "\n", "\u{feff}\n"].contains(draft) {
    if readOnlyCheck { info["deepSeek"] = true; finishReady("ready_new_task") }
    guard mode == "send" else { finish("invalid_request") }
    checkBackground()
    let win = window()
    guard belongsToWindow(initial.newTask[0], win) else { finish("navigation_unconfirmed") }
    guard AXUIElementPerformAction(initial.newTask[0],"AXPress" as CFString) == .success else { finish("navigation_unconfirmed") }
    waitUI(0.6)
    initial = scan()
    // Refresh a suspended renderer only while the verified conversation is still empty.
    if key == "loomy", !initial.home, initial.lastReply, !initial.busy, !initial.blocked,
       initial.fields.count == 1, read(initial.fields[0],"AXValue") as? String == "" {
        let field = initial.fields[0]
        focus(field)
        focusEmptyLoomy(field, window: win)
        initial = scan()
        if !initial.home, flag(field, "AXFocused") == true, CFEqual(win, window()),
           initial.lastReply, initial.fields.count == 1, CFEqual(initial.fields[0], field),
           !initial.busy, !initial.blocked, read(field,"AXValue") as? String == "" {
            exactTarget(field)
            var range = CFRange(location:0,length:0)
            _ = AXUIElementSetAttributeValue(field,"AXSelectedTextRange" as CFString,AXValueCreate(.cfRange,&range)!)
        }
    }
    for _ in 0..<9 {
        if initial.home || initial.busy || initial.blocked { break }
        waitUI(0.3)
        initial = scan()
        guard CFEqual(win, window()) else { finish("view_changed") }
    }
    guard initial.home else { finish("navigation_unconfirmed") }
}
if key == "doubao", initial.fields.count == 1, initial.home, initial.models.count == 1,
   initial.buttons.isEmpty, initial.newTask.count == 1, !initial.busy, !initial.blocked,
   !initial.receipt, flag(initial.newTask[0],"AXEnabled") == true,
   str(initial.fields[0],"AXValue") == "发消息或创建任务... / 使用技能 @ 添加资料\n" {
    if readOnlyCheck { info["deepSeek"] = true; finishReady("ready_new_task") }
    guard mode == "send" else { finish("invalid_request") }
    checkBackground()
    guard AXUIElementPerformAction(initial.newTask[0],"AXPress" as CFString) == .success else { finish("navigation_unconfirmed") }
    waitUI(1.0)
    initial = scan()
}
if key == "doubao", initial.lastReply, initial.home, !initial.busy, !initial.blocked,
   initial.models.count == 1, initial.fields.count == 1, initial.buttons.isEmpty,
   initial.newTask.count == 1, flag(initial.newTask[0],"AXEnabled") == false,
   read(initial.fields[0],"AXValue") as? String == "发消息或创建任务... / 使用技能 @ 添加资料\n" {
    info["deepSeek"] = true
    if mode == "recover" {
        let win = window()
        guard belongsToWindow(initial.fields[0],win), belongsToWindow(initial.newTask[0],win)
        else { finish("view_changed") }
        checkBackground()
        finish(app.terminate() ? "quit_requested" : "quit_unconfirmed")
    }
    finish("verified_session_stalled")
}
if mode == "recover" { finish("recovery_conditions_changed") }
if readOnlyCheck, !initial.home, !initial.busy, !initial.blocked,
   initial.models.count == 1, initial.newTask.count == 1, initial.buttons.count == 1,
   initial.fields.count == 1, let value = read(initial.fields[0], "AXValue") as? String,
   !emptyComposer(value), !["", "\n", "\u{feff}\n"].contains(value) {
    finish("check_draft")
}
if key == "doubao", initial.fields.count == 1, str(initial.fields[0],"AXValue") == "发消息或创建任务... / 使用技能 @ 添加资料\n" {
    finish("new_task_unavailable")
}
if mode == "keyboard_send" || mode == "keyboard_probe" {
    let probe = mode == "keyboard_probe"
    let value = probe ? "DS键鼠验收7" : message
    guard probe || (!value.isEmpty && value.count <= 4000 && !value.contains(token) &&
                    value.contains(token.dropFirst(2)) && isatty(STDIN_FILENO) == 0)
    else { finish("invalid_request") }
    let win = window(), box = editor(initial)
    activateKeyboardWindow(win)
    guard CFEqual(editor(scan()), box) else { finish("view_changed") }
    clickVerified(box, in: win)
    exactTarget(box)
    guard CFEqual(editor(scan()), box), let empty = read(box, "AXValue") as? String else {
        finish("view_changed")
    }
    if !probe { info["dispatchStage"] = "draft" }
    var chunk = ""
    for character in value {
        if (chunk + String(character)).utf16.count > 16 && !chunk.isEmpty {
            keyboardKey(0, text: chunk)
            chunk = ""
        }
        chunk.append(character)
    }
    if !chunk.isEmpty { keyboardKey(0, text: chunk) }
    let deadline = ProcessInfo.processInfo.systemUptime + 2.5
    var filled = scan()
    repeat {
        waitUI(0.25)
        exactTarget(box)
        filled = scan()
        if filled.buttons.count == 1, flag(filled.buttons[0], "AXEnabled") == true,
           let current = read(box, "AXValue") as? String, matchesDraft(current, value) { break }
    } while ProcessInfo.processInfo.systemUptime < deadline
    exactTarget(box)
    if probe {
        info["keyboardReadback"] = matchesDraft(str(box, "AXValue"), value)
        info["home"] = filled.home
        info["models"] = filled.models.count
        info["fields"] = filled.fields.count
        info["buttons"] = filled.buttons.count
        info["busy"] = filled.busy
        info["blocked"] = filled.blocked
        if let button = filled.buttons.first {
            info["sendEnabled"] = flag(button, "AXEnabled") == true
            info["sendInWindow"] = belongsToWindow(button, win)
        }
    }
    guard let written = read(box, "AXValue") as? String, written != empty, matchesDraft(written, value),
          !filled.busy, !filled.blocked, filled.home, filled.models.count == 1,
          filled.fields.count == 1, CFEqual(filled.fields[0], box),
          filled.buttons.count == 1, flag(filled.buttons[0], "AXEnabled") == true,
          belongsToWindow(filled.buttons[0], win) else { finish("write_unconfirmed") }
    if probe {
        deleteExactDraft(box, win, written)
        waitUI(0.45)
        guard CFEqual(editor(scan()), box) else { finish("draft_clear_unconfirmed") }
        finish("keyboard_input_verified")
    }
    guard read(box, "AXValue") as? String == written, getppid() > 1 else { finish("draft_changed") }
    // From this point on the caller treats any interruption as a possible submission.
    clickVerified(filled.buttons[0], in: win, submitting: true)
    finish("pressed")
}
func isattyInput() -> Bool { isatty(STDIN_FILENO) != 0 }
let box: AXUIElement
var expectedSendValue = message
if mode == "finish_draft" {
    guard key == "phanthy", !challenge, !message.isEmpty, input["projectScoped"] == "1", message.count <= 32_000, !message.contains(token), message.contains(token.dropFirst(2)), isatty(STDIN_FILENO) == 0 else { finish("invalid_request") }
    guard initial.home, !initial.busy, !initial.blocked, !initial.receipt,
    initial.models.count == 1, initial.fields.count == 1, initial.buttons.count == 1,
    flag(initial.buttons[0],"AXEnabled") == true,
    flag(initial.fields[0], "AXEnabled") == true, !initial.lastReply else { finish("draft_changed") }
    box = initial.fields[0]
    let win = window()
    guard belongsToWindow(box,win), belongsToWindow(initial.buttons[0],win) else { finish("view_changed") }
    focus(box)
    exactTarget(box)
    let chars = Array(message)
    guard chars.count >= 4, chars[chars.count - 4] == "\u{22}",
    chars[chars.count - 3] == "}", chars[chars.count - 2] == "]",
    chars[chars.count - 1] == "}" else { finish("draft_changed") }
    let expected = String(chars.dropLast(4)) + "”" + "}]}"
    guard let current = read(box,"AXValue") as? String,
          current.utf8.elementsEqual(expected.utf8) else { finish("draft_changed") }
    // PhanthyWork displays a smart quote at the final JSON string terminator.
    // The original instruction and every source character match byte for byte.
    expectedSendValue = expected
    info["verifiedFinalSmartQuote"] = true
} else {
    box = editor(initial)
    if readOnlyCheck { finishReady("ready") }
    // The Python adapter validates the source scope before allowing a larger project envelope.
    let limit = input["projectScoped"] == "1" ? 32_000 : 4_000
    guard mode == "send", !message.isEmpty, message.count <= limit, !message.contains(token),
          message.contains(token.dropFirst(2)), !isattyInput() else { finish("invalid_request") }
    focus(box)
    if key == "loomy" { focusEmptyLoomy(box, window: window()) }
    guard CFEqual(editor(scan()),box), let empty = read(box,"AXValue") as? String,
          emptyComposer(empty) else { finish("view_changed") }
    write(box,text:message,expected:empty)
}
let after = scan()
guard let value = read(box,"AXValue") as? String,
      matchesDraft(value,expectedSendValue),
      after.fields.count == 1, CFEqual(after.fields[0],box) else { finish("write_unconfirmed") }
guard after.buttons.count == 1, flag(after.buttons[0],"AXEnabled") == true,
      after.home, after.models.count == 1, !after.busy, !after.blocked else { finish("check_draft") }
if key == "loomy" { confirmLoomyDraft(box,value,after) }
exactTarget(box)
guard str(box,"AXValue") == value, flag(after.buttons[0],"AXEnabled") == true,
      getppid() > 1 else { finish("draft_changed") }
if key == "phanthy" || key == "loomy" {
    let win = window()
    guard belongsToWindow(box, win), belongsToWindow(after.buttons[0], win) else {
        finish("view_changed")
    }
    checkBackground()
}
info["dispatchStage"] = "submit"
info["clipboardChangedBeforeSubmit"] = paste != NSPasteboard.general.changeCount
let action = AXUIElementPerformAction(after.buttons[0],"AXPress" as CFString)
waitUI(0.45)
finish(action == .success ? "pressed" : "outcome_unknown")
