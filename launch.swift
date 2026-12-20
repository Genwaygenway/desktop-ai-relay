import AppKit

// Only start a missing client. Request a hidden launch without taking focus.
let id = CommandLine.arguments[1]
let workspace = NSWorkspace.shared
guard NSRunningApplication.runningApplications(withBundleIdentifier: id).isEmpty else {
    print("running")
    exit(0)
}
guard let url = workspace.urlForApplication(withBundleIdentifier: id) else {
    print("client_not_installed")
    exit(0)
}
guard let front = workspace.frontmostApplication, front.bundleIdentifier != "com.apple.loginwindow" else {
    print("desktop_unavailable")
    exit(0)
}
let config = NSWorkspace.OpenConfiguration()
config.activates = false
config.hides = true
config.addsToRecentItems = false
let requested = Date()
var selfActivated = 0
let observer = workspace.notificationCenter.addObserver(
    forName: NSWorkspace.didActivateApplicationNotification, object: nil, queue: .main
) { note in
    if let target = note.userInfo?[NSWorkspace.applicationUserInfoKey] as? NSRunningApplication,
       target.bundleIdentifier == id {
        selfActivated += 1
        // Electron clients can briefly self-activate while creating their initial window.
        // Immediately hide this freshly launched process and restore the previous front app.
        if let date = target.launchDate, date >= requested.addingTimeInterval(-0.5) {
            _ = target.hide()
            if !front.isTerminated, front.bundleIdentifier != id {
                _ = front.activate(options: [])
            }
        }
    }
}
workspace.openApplication(at: url, configuration: config) { app, error in
    guard error == nil, let app, app.bundleIdentifier == id else { exit(1) }
    // Electron can show its first window several seconds after macOS hides it.
    // Never hide a pre-existing process or a window the user has taken over.
    guard let date = app.launchDate, date >= requested.addingTimeInterval(-0.5) else {
        print("running")
        exit(0)
    }
    func settle(_ tick: Int) {
        guard !app.isTerminated else { exit(1) }
        if app.isActive || !app.isHidden {
            _ = app.hide()
            if app.isActive, !front.isTerminated, front.bundleIdentifier != id {
                _ = front.activate(options: [])
            }
        }
        if tick == 0 {
            if app.isHidden && !app.isActive {
                print("started")
            } else {
                print("not_hidden_or_busy")
            }
            exit(0)
        }
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.5) { settle(tick - 1) }
    }
    settle(12)
}
RunLoop.main.run()
