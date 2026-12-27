// Inspect only existing Codex windows. Do not activate, focus, scroll, type or
// retry a press. The caller verifies delivery independently via App Server.
import AppKit

enum CodexSteer {
    static func isSteer(_ name: String) -> Bool {
        ["Steer", "引导", "插话", "引導", "插話"].contains(name)
    }

    static func children(_ node: AXUIElement) -> [AXUIElement] {
        attr(node,"AXChildren") as? [AXUIElement] ?? []
    }

    static func rowMatches(_ button: AXUIElement, _ message: String) -> Bool {
        guard label(button,"AXRole") == "AXButton",
              isSteer(label(button,"AXTitle")) || isSteer(label(button,"AXDescription")),
              attr(button,"AXEnabled") as? Bool == true,
              let parent = attr(button,"AXParent"), CFGetTypeID(parent) == AXUIElementGetTypeID() else { return false }
        let row = parent as! AXUIElement
        guard label(row,"AXRole") == "AXGroup" else { return false }
        var nodes = children(row), values = [String](), budget = 32
        while let node = nodes.popLast() {
            budget -= 1
            if budget < 0 { return false }
            switch label(node,"AXRole") {
            case "AXGroup": nodes += children(node)
            case "AXStaticText": values.append(label(node,"AXValue"))
            default: break
            }
        }
        return values == [message]
    }

    static func press(in root: AXUIElement, title: String, message: String) throws {
        let windows = attr(root,"AXWindows") as? [AXUIElement] ?? []
        var nodes = windows.filter { attr($0,"AXMinimized") as? Bool != true }
        var pages = [AXUIElement]()
        let deadline = ContinuousClock.now + .seconds(2)
        var budget = 3000
        while let node = nodes.popLast() {
            budget -= 1
            try check(budget > 0 && ContinuousClock.now < deadline, "accessibility_tree_too_large")
            let role = label(node,"AXRole")
            try check(role != "AXSheet" && role != "AXDialog", "gui_busy")
            if role == "AXWebArea" {
                if label(node,"AXTitle") == title { pages.append(node) }
            } else {
                nodes += children(node)
            }
        }
        guard pages.count == 1, let page = pages.first else { throw Block("target_not_visible") }
        var buttons = [AXUIElement]()
        // Allow one repaint of this page only. Never retry AXPress.
        for attempt in 0...1 {
            if attempt == 1 { Thread.sleep(forTimeInterval:0.3) }
            try check(label(page,"AXTitle") == title, "target_not_visible")
            nodes = children(page)
            while let node = nodes.popLast() {
                budget -= 1
                try check(budget > 0 && ContinuousClock.now < deadline, "accessibility_tree_too_large")
                switch label(node,"AXRole") {
                case "AXButton":
                    if rowMatches(node, message) { buttons.append(node) }
                case "AXSheet", "AXDialog": throw Block("gui_busy")
                case "AXStaticText", "AXTextArea", "AXWebArea": break
                default: nodes += children(node)
                }
            }
            if !buttons.isEmpty { break }
        }
        guard buttons.count == 1, let button = buttons.first, label(page,"AXTitle") == title,
              rowMatches(button, message) else { throw Block("target_not_visible") }
        try check(AXUIElementPerformAction(button, "AXPress" as CFString) == .success, "steer_unconfirmed")
    }

    @MainActor static func run(_ req: Request) throws {
        guard req.agent == "codex", let title = req.title, !title.isEmpty,
              let text = req.draft, !text.isEmpty, AXIsProcessTrusted() else { throw Block("wrong_desktop") }
        let path = try req.applicationPath()
        let apps = NSRunningApplication.runningApplications(withBundleIdentifier:"com.openai.codex")
            .filter { $0.executableURL?.path == path && !$0.isHidden }
        guard apps.count == 1, let app = apps.first else { throw Block("target_not_visible") }
        let root = AXUIElementCreateApplication(app.processIdentifier)
        AXUIElementSetMessagingTimeout(root, 0.3)
        try press(in:root, title:title, message:text)
    }
}
