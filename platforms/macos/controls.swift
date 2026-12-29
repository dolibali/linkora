// Linkora's local, one-shot macOS helper. All labels and screenshots stay in memory.
// Only the managed Linux desktop may fall back from Accessibility to window OCR.
import AppKit
import ApplicationServices
import ScreenCaptureKit
import Vision

struct Request: Decodable {
    let agent: String
    let title, model, effort, draft, cwd: String?
    var operation: String? = nil
    var group: String? = nil
    var idle: DesktopIdle? = nil
    var submit: Bool? = nil
    var trustWorktree: Bool? = nil
    var preview: Bool { draft != nil && submit != true }
    var appPath: String? = nil
    var native: Bool { agent == "claude_desktop" }
    var claude: Bool { managed || native }
    var managed: Bool { agent == "claude_manager" }
    // Only the new-session flow supplies a guest-verified cwd. Previews
    // retain the narrower exception for a worktree just created by Linkora.
    var mayConfirmWorkspace: Bool {
        guard managed, operation == nil, title == nil, let draft, let cwd,
              cwd.hasPrefix("/"), cwd != "/", !cwd.contains(where: { $0.isNewline }) else { return false }
        return trustWorktree == true || (submit == true && !draft.isEmpty)
    }

    func applicationPath() throws -> String {
        guard let root = appPath, root.hasPrefix("/"), let bundle = Bundle(path:root),
              let executable = bundle.executableURL else { throw Block("wrong_desktop") }
        switch (agent, bundle.bundleIdentifier) {
        case ("codex", "com.openai.codex"), ("claude_desktop", "com.anthropic.claudefordesktop"):
            return executable.path
        case ("claude_manager", "dev.zoe.claude-manager"):
            guard let viewer = Bundle(path:root + "/Contents/Helpers/Claude.app"),
                  viewer.bundleIdentifier == "dev.zoe.claude-manager.desktop",
                  let path = viewer.executableURL else { throw Block("wrong_desktop") }
            return path.path
        default: throw Block("wrong_desktop")
        }
    }
}

// Pointer motion alone is harmless. The viewer also checks pointer ownership
// immediately before each click. No event tap or resident idle monitor.
struct DesktopIdle: Codable {
    let counts: [UInt32]
    let previous: Int32?
    var isolatedDraft: Bool? = nil
    var viewerPID: Int32? = nil
    private static let events: [CGEventType] = [.keyDown, .keyUp, .flagsChanged,
        .leftMouseDown, .leftMouseUp, .rightMouseDown, .rightMouseUp, .otherMouseDown,
        .otherMouseUp, .leftMouseDragged, .rightMouseDragged, .otherMouseDragged, .scrollWheel]
    static func sample() -> [UInt32] {
        events.map { CGEventSource.counterForEventType(.hidSystemState, eventType:$0) }
    }
    var unchanged: Bool { counts == Self.sample() }

    // A guest URI can still make Electron raise its macOS viewer. Never
    // undo an intervening app switch or input, even on a slow launch.
    static func returnFocus(_ current: Int32?, _ previous: Int32?, _ viewer: Int32?, unchanged: Bool) -> Bool {
        unchanged && current != nil && previous != nil && current == viewer && viewer != previous
    }

    func forResume(viewer: Int32, launch: DesktopIdle?) -> DesktopIdle {
        // Restore a pre-launch app only if opening the viewer brought it forward.
        let origin = previous == viewer && launch?.counts == counts ? launch?.previous : previous
        return DesktopIdle(counts:counts, previous:origin == viewer ? nil : origin, viewerPID:viewer)
    }

    @MainActor static func resume(_ req: Request) async throws -> DesktopIdle {
        let path = try req.applicationPath()
        let workspace = NSWorkspace.shared
        if req.operation == "resumeFocus", let saved = req.idle {
            let end = ContinuousClock.now + .milliseconds(2200)
            while saved.unchanged, ContinuousClock.now < end {
                guard let front = workspace.frontmostApplication else { break }
                if front.processIdentifier != saved.previous {
                    if front.executableURL?.path == path,
                       let pid = saved.previous, let prior = NSRunningApplication(processIdentifier:pid),
                       returnFocus(front.processIdentifier, pid, saved.viewerPID, unchanged:saved.unchanged) {
                        prior.activate(options: [])
                    }
                    break
                }
                try await Task.sleep(nanoseconds:50_000_000)
            }
            return saved
        }
        let viewers = workspace.runningApplications.filter { $0.executableURL?.path == path }
        guard !viewers.isEmpty else { throw Block("viewer_not_open") }
        guard viewers.count == 1, let viewer = viewers.first else { throw Block("gui_busy") }
        if AXIsProcessTrusted(),
           let windows = attr(AXUIElementCreateApplication(viewer.processIdentifier), "AXWindows") as? [AXUIElement],
           windows.isEmpty { throw Block("viewer_not_open") }
        let snapshot = try await wait(forResume:true)
        return snapshot.forResume(viewer:viewer.processIdentifier, launch:req.idle)
    }

    @MainActor static func wait(forResume: Bool = false) async throws -> DesktopIdle {
        let deadline = ContinuousClock.now + .milliseconds(1400)
        repeat {
            let before = sample()
            let quiet = events.allSatisfy {
                CGEventSource.secondsSinceLastEventType(.hidSystemState, eventType:$0) >= 0.18
            }
            if quiet && !CGEventSource.buttonState(.hidSystemState, button:.left)
                && !CGEventSource.buttonState(.hidSystemState, button:.right)
                && CGEventSource.flagsState(.hidSystemState).intersection([.maskCommand,.maskAlternate,.maskShift,.maskControl]).isEmpty
                && before == sample() {
                return DesktopIdle(counts:before, previous:NSWorkspace.shared.frontmostApplication?.processIdentifier)
            }
            try await Task.sleep(nanoseconds: 100_000_000)
        } while ContinuousClock.now < deadline
        // A native link can proceed during input. Skip any later focus change.
        if forResume { return DesktopIdle(counts:sample(), previous:nil) }
        throw Block("gui_busy")
    }
}

// Retry only transient loss of focus or input before a confirmed action.
// Returning from the sending primitive, even with an uncertain result, ends
// the operation. Never repeat a deep link, approval, or message submission.
@MainActor
func withDesktopRetry<T>(_ action: (Int) async throws -> T) async throws -> T {
    let deadline = ContinuousClock.now + .seconds(25)
    for attempt in 0..<3 {
        do { return try await action(attempt) }
        catch let e as Block {
            guard attempt < 2, ContinuousClock.now < deadline,
                  ["gui_busy", "gui_interrupted", "target_in_background", "window_occluded"].contains(e.reason)
            else { throw e }
            try await Task.sleep(nanoseconds: UInt64(attempt + 1) * 300_000_000)
        }
    }
    throw Block("gui_busy")
}

struct Block: Error {
    let reason: String
    let field: String?
    let options: [String]
    init(_ value: String, field: String? = nil, options: [String] = []) {
        reason = value
        self.field = field
        self.options = Array(options.prefix(12))
    }
}

func check(_ ok: Bool, _ reason: String) throws {
    if !ok { throw Block(reason) }
}

func norm(_ s: String) -> String {
    s.lowercased().filter { $0.isLetter || $0.isNumber }
}

func compact(_ s: String) -> String {
    s.filter { !$0.isWhitespace }
}

func attr(_ e: AXUIElement, _ key: String) -> CFTypeRef? {
    var value: CFTypeRef?
    return AXUIElementCopyAttributeValue(e, key as CFString, &value) == .success ? value : nil
}

func label(_ e: AXUIElement, _ key: String) -> String {
    attr(e, key) as? String ?? ""
}

struct Item {
    let text: String
    let box: CGRect  // normalized, top-left origin
    var element: AXUIElement? = nil
    var role: String = ""
    var pressable: Bool { element == nil || ["AXButton","AXMenuButton","AXPopUpButton","AXMenuItem",
        "AXRadioButton","AXCheckBox","AXComboBox"].contains(role) }
    var key: String { norm(text) }
}

let families = ["gpt"] + CCSettings.families
let efforts = ["low","medium","high","extra","max","xhigh","extrahigh","ultra","persistent","低","中","高","极高"]
func isModel(_ key: String) -> Bool {
    families.contains { key.hasPrefix($0) && key.dropFirst($0.count).first?.isNumber == true }
}

func single(_ items: [Item], _ reason: String) throws -> Item {
    try check(items.count == 1, reason)
    return items[0]
}

struct View {
    let items: [Item]
    let vision: Bool

    var hasWorkspacePrompt: Bool {
        items.contains { $0.key.contains("trustthisworkspace") || $0.key == "trustworkspace" }
    }

    // Match all path lines in the dialog, preserving case, spaces and punctuation.
    func trustButton(_ request: Request) throws -> Item {
        let reason = "folder_confirmation_required"
        guard vision, request.mayConfirmWorkspace, let path = request.cwd else { throw Block(reason) }
        let title = try single(items.filter { $0.key == "trustthisworkspace" }, reason)
        let yes = try single(items.filter { $0.key == "trustworkspace" }, reason)
        let no = try single(items.filter { $0.key == "cancel" && abs($0.box.midY - yes.box.midY) < 0.012 },reason)
        let column = items.filter { abs($0.box.minX - title.box.minX) < 0.012 &&
            $0.box.minY > title.box.maxY && $0.box.maxY < yes.box.minY }.sorted { $0.box.midY < $1.box.midY }
        guard title.box.minX < 0.5, yes.box.midX > 0.5, no.box.maxX < yes.box.minX,
              column.first?.key.hasPrefix("claudecodemayreadwriteorexecute") == true,
              column.last?.key.hasPrefix("readoursecurityguide") == true,
              let first = column.firstIndex(where: { $0.text.hasPrefix("/") }),
              column[first...].dropLast().map({ $0.text }).joined() == path else { throw Block(reason) }
        return yes
    }

    // A dense draft behind the modal can hide its buttons from full-window OCR.
    // Re-read only the row below the guide from the same frame. Click targets
    // still come from recognized labels and must pass trustButton's full checks.
    func recoverTrustButtons(_ image: CGImage) throws -> View {
        let keys = ["cancel", "trustworkspace"].filter { key in !items.contains { $0.key == key } }
        guard !keys.isEmpty,
              let title = try? single(items.filter { $0.key == "trustthisworkspace" }, "title"),
              let guide = try? single(items.filter { $0.key.hasPrefix("readoursecurityguide") &&
                  abs($0.box.minX - title.box.minX) < 0.012 && $0.box.minY > title.box.maxY }, "guide")
        else { return self }
        let scale = CGAffineTransform(scaleX: CGFloat(image.width), y: CGFloat(image.height))
        let h = max(title.box.height, guide.box.height)
        let row = CGRect(x: title.box.minX, y: guide.box.maxY, width: 1 - 2 * title.box.minX, height: 5 * h)
        let pixels = row.applying(scale).integral.intersection(CGRect(x: 0, y: 0, width: image.width, height: image.height))
        guard row.width > 0, !pixels.isEmpty, let crop = image.cropping(to: pixels) else { return self }
        let buttons = try recognize(crop).filter { keys.contains($0.key) }.map { item in
            let rect = item.box.applying(CGAffineTransform(scaleX: pixels.width, y: pixels.height))
                .offsetBy(dx: pixels.minX, dy: pixels.minY)
            return Item(text: item.text, box: rect.applying(scale.inverted()))
        }
        return View(items: items + buttons, vision: vision)
    }

    func safety(preview: Bool = false, inspectTrust: Bool = false) throws {
        if !inspectTrust && hasWorkspacePrompt {
            throw Block("folder_confirmation_required")
        }
        for item in items where item.text.count < 180 {
            let k = item.key
            if !preview && (k.contains("usagelimitreached") || k.contains("youvehityourlimit") || k.contains("已达使用上限")) {
                throw Block("claude_usage_limit")
            }
            if k.contains("confirmfolder") || k.contains("usethisfolder") || k.contains("trustthisfolder")
                || k.contains("信任此文件夹") || k.contains("确认文件夹") {
                throw Block("folder_confirmation_required")
            }
            if ["allowonce","alwaysallow","allowaccess","允许一次","始终允许"].contains(k) {
                throw Block("approval_pending")
            }
        }
    }

    func verifyDraft(_ request: Request) throws {
        guard let prompt = request.draft else { return }
        if prompt.isEmpty {
            try check(request.preview && request.trustWorktree == true, "draft_not_verified")
        } else if vision {
            // Match whole OCR lines, including the first line and the complete
            // prompt. Never guess a truncated line or correct punctuation before sending.
            let lines = items.filter { $0.box.midY > 0.18 && $0.box.midY < 0.965 }
                .sorted { $0.box.midY < $1.box.midY }
            let token = String(compact(prompt).prefix(14))
            let start = try single(lines.filter { compact($0.text).hasPrefix(token) }, "draft_marker_missing")
            let bottom = try footer().box.minY
            // Ignore only the separate attachment control below the input lines.
            let content = lines.filter { line in
                let plus = line.text == "+" && line.box.minY > start.box.maxY &&
                    bottom - line.box.midY < 3.6 * start.box.height
                return !plus && line.box.midY >= start.box.midY && line.box.midY < bottom &&
                    abs(line.box.minX - start.box.minX) < 0.022
            }
            let visible = compact(content.map { $0.text }.joined())
            if visible != compact(prompt) {
                if visible.hasPrefix(compact(prompt)) {
                    // A just-focused composer can render its caret as a final l or I.
                    // Wait for a clean frame. Never discard a trailing character.
                    if ["|", "l", "I"].contains(String(visible.dropFirst(compact(prompt).count))) {
                        throw Block("draft_caret_visible")
                    }
                    throw Block("draft_extra_text")
                }
                throw Block("draft_not_verified")
            }
        } else {
            let matches = items.filter { ["AXTextArea","AXTextField"].contains($0.role) && $0.text == prompt }
            _ = try single(matches, "draft_not_verified")
        }
        try verifyWorkspace(request)
    }

    func verifyWorkspace(_ request: Request) throws {
        // The sidebar also has a "No folder" group, even for a project draft.
        // Only the workspace selection on the model row identifies this composer.
        var rows = items.filter { $0.pressable }
        if vision {
            let anchor = try footer().box
            rows = rows.filter { abs($0.box.midY - anchor.midY) < 0.018 &&
                                 $0.box.maxX < anchor.minX && $0.box.minX > 0.10 }
        }
        if let path = request.cwd {
            let folder = URL(fileURLWithPath: path).lastPathComponent
            try check(rows.contains { row in
                if row.text == path || row.text == folder || row.text == folder + " Local" { return true }
                guard vision else { return false }
                // Strip only the separately rendered folder icon and disclosure chevron.
                guard let name = row.text.range(of: folder, options: .literal) else { return false }
                let before = String(row.text[..<name.lowerBound])
                let after = String(row.text[name.upperBound...])
                return ["", "• ", "C "].contains(before) &&
                    ["", " v", " ▾", " v Local v", " vkg Local v", " Local"].contains(after)
            }, "workspace_not_verified")
        } else {
            let empty = ["nofolder","nofolderlocal","无文件夹","startfromscratch","startfromscratchlocal"]
            try check(rows.contains { item in
                if empty.contains(item.key) { return true }
                // Vision may group the dropdown chevron with the workspace label.
                guard vision else { return false }
                return ["startfromscratchv","cstartfromscratch","cstartfromscratchv","nofolderv"].contains(item.key)
            }, "workspace_not_verified")
        }
    }

    func footer() throws -> Item {
        let candidates = items.filter { item in
            item.pressable && isModel(item.key) && (!vision || item.box.midY > 0.5)
        }
        let last = try single(candidates, "model_control_unavailable")
        guard vision else { return last }
        return CCSettings.footer(last, items)
    }

    func matches(_ field: String, _ value: String) throws -> Bool {
        let base = try footer()
        let key = norm(value)
        try check(!key.isEmpty, "invalid_settings")
        if field == "model" {
            return base.key == key || efforts.contains { base.key == key + $0 }
        }
        let levels = key == "xhigh" ? ["xhigh", "extrahigh"] : [key]
        let actual = efforts.sorted { $0.count > $1.count }.first { base.key.hasSuffix($0) }
        if let actual { return levels.contains(actual) }
        return !vision && items.filter { $0.pressable && levels.contains($0.key) }.count == 1
    }

    func menuRows(_ field: String, _ anchor: Item) throws -> [Item] {
        var rows = items.filter { $0.pressable }
        if vision {
            return try CCSettings.menuRows(field,anchor,rows)
        } else {
            rows = rows.filter { $0.role == "AXMenuItem" || $0.role == "AXRadioButton" || $0.role == "AXButton" }
            if let control = anchor.element {
                rows.removeAll { item in item.element.map { CFEqual($0, control) } ?? false }
            }
        }
        return rows
    }

    func modelLabels(_ anchor: Item) throws -> [String] {
        let labels = try menuRows("model", anchor).filter { isModel($0.key) }.map { item in
            let words = item.text.split(whereSeparator: { $0.isWhitespace })
            if words.count > 1, words.last?.count == 1, words.last?.first?.isNumber == true,
               isModel(norm(words.dropLast().joined())) {
                return words.dropLast().joined(separator: " ")
            }
            return item.text
        }
        try check(labels.count >= 2 && Set(labels.map(norm)).count == labels.count, "menu_not_verified")
        return labels
    }

    func effortLabels(_ anchor: Item) throws -> [String] {
        let labels = try menuRows("effort", anchor).map { $0.key.replacingOccurrences(of: "recommended", with: "") }
            .filter { efforts.contains($0) }
        try check(!labels.isEmpty && Set(labels).count == labels.count, "effort_menu_not_verified")
        return labels
    }

    func menuChoice(_ field: String, _ value: String, _ anchor: Item) throws -> Item {
        let key = norm(value)
        let rows = try menuRows(field, anchor)
        let options = rows.filter { item in
            let text = item.key
            if field == "openEffort" { return CCSettings.isEffort(text) }
            if field == "model" {
                // A separate shortcut number may follow a label. Don't match a partial version.
                let parts = item.text.split(whereSeparator: { $0.isWhitespace })
                return text == key || (parts.last?.count == 1 && parts.last?.first?.isNumber == true &&
                                       norm(parts.dropLast().joined()) == key)
            }
            return text == key || text == key + "recommended" || (key == "xhigh" && text == "extrahigh")
        }
        guard options.count == 1 else {
            // Return only names from a verified menu. Never return OCR lines
            // from outside it, prompt content or actionable screen coordinates.
            let choices: [String]
            if field == "model" { choices = (try? modelLabels(anchor)) ?? [] }
            else if field == "effort" { choices = (try? effortLabels(anchor)) ?? [] }
            else { choices = [] }
            throw Block("option_not_unique_or_unavailable", field:field, options:choices)
        }
        return options[0]
    }
}

func accessibleItems(_ root: AXUIElement, history: Bool = false) throws -> [Item] {
    var queue = [root], out = [Item](), seen = Set<CFHashCode>()
    while let e = queue.popLast() {
        if !seen.insert(CFHash(e)).inserted { continue }
        try check(seen.count <= 1800, "accessibility_tree_too_large")
        let role = label(e, "AXRole")
        if role == "AXSheet" || role == "AXDialog" { throw Block("confirmation_required") }
        if ["AXButton","AXMenuButton","AXMenuItem","AXPopUpButton","AXComboBox","AXRadioButton",
            "AXCheckBox","AXTextField","AXTextArea","AXStaticText"].contains(role) || (history && ["AXLink", "AXRow"].contains(role)) {
            let names = ["AXTextField","AXTextArea","AXStaticText"].contains(role)
                ? ["AXValue","AXTitle","AXDescription"] : ["AXTitle","AXDescription","AXValue"]
            if let name = names.lazy.map({ label(e, $0) }).first(where: { !$0.isEmpty }) {
                out.append(Item(text: name, box: .zero, element: e, role: role))
            }
        }
        if let children = attr(e, "AXChildren") as? [AXUIElement] {
            queue.append(contentsOf: children)
        }
    }
    return out
}

func recognize(_ image: CGImage) throws -> [Item] {
    let task = VNRecognizeTextRequest()
    task.recognitionLevel = .accurate
    task.usesLanguageCorrection = false
    task.recognitionLanguages = ["en-US", "zh-Hans"]
    try VNImageRequestHandler(cgImage: image, options: [:]).perform([task])
    return (task.results ?? []).compactMap { line in
        guard let text = line.topCandidates(1).first, text.confidence >= 0.55 else { return nil }
        let b = line.boundingBox
        return Item(text: text.string, box: CGRect(x: b.minX, y: 1 - b.maxY, width: b.width, height: b.height))
    }
}

@available(macOS 14.0, *)
@MainActor
final class Controls {
    static var idle: DesktopIdle?
    static var restoreApp: NSRunningApplication?
    static var originalWindow: AXUIElement?
    static var trustAttempted = false
    static var activatedPath = ""
    let req: Request
    let app: NSRunningApplication
    let root: AXUIElement
    let window: AXUIElement
    let title: String
    var surface: SCWindow?
    var via: String { surface == nil ? "ax" : "vision" }

    init(_ request: Request) throws {
        req = request
        try check(req.title == nil || (req.draft == nil && req.submit != true), "wrong_desktop")
        if let m = req.model { try check(isModel(norm(m)), "unsupported_model_label") }
        if let e = req.effort { try check(efforts.contains(norm(e)), "unsupported_effort_label") }
        try check(AXIsProcessTrusted(), "accessibility_required")
        let path = try request.applicationPath()
        let apps = NSWorkspace.shared.runningApplications.filter {
            $0.executableURL?.path == path &&
                (!request.native || $0.bundleIdentifier == "com.anthropic.claudefordesktop")
        }
        let restoring = request.managed && request.operation == "restore"
        if restoring && apps.isEmpty { throw Block("viewer_not_open") }
        try check(apps.count == 1, "target_app_not_unique")
        app = apps[0]
        root = AXUIElementCreateApplication(app.processIdentifier)
        AXUIElementSetMessagingTimeout(root, 0.6)
        guard let selected = attr(root, "AXFocusedWindow"), CFGetTypeID(selected) == AXUIElementGetTypeID() else {
            // A running guest can outlive its viewer. Never reopen a hidden,
            // minimized or ambiguous window based only on missing focus.
            if restoring, let windows = attr(root, "AXWindows") as? [AXUIElement], windows.isEmpty {
                throw Block("viewer_not_open")
            }
            throw Block("target_not_visible")
        }
        window = selected as! AXUIElement
        title = label(window, "AXTitle")
        if let op = request.operation {
            try check(request.claude && ["models","restore"].contains(op) && request.submit != true &&
                request.trustWorktree != true && request.draft == nil && !title.isEmpty, "wrong_desktop")
        } else if !req.claude, request.title != nil {
            try checkCodexTitle()
        } else if let name = request.title {
            let suffixes = request.claude ? ["Claude"] : ["Codex", "ChatGPT"]
            try check(title == name || suffixes.contains { title == name + " — " + $0 || title == name + " - " + $0 },
                      "target_not_visible")
        } else {
            try check(request.claude && !title.isEmpty && request.draft != nil &&
                      (request.draft?.isEmpty == false || request.trustWorktree == true) &&
                      (request.preview || request.draft?.trimmingCharacters(in: .whitespacesAndNewlines).hasPrefix("/") == false),
                      "draft_not_verified")
        }
        try guardWindow()
    }

    func guardWindow(input: Bool = false) throws {
        guard let now = attr(root, "AXFocusedWindow"), CFEqual(window, now),
              label(window, "AXTitle") == title, !app.isTerminated,
              (attr(window, "AXMinimized") as? Bool) != true else { throw Block("window_changed") }
        try check(Self.idle?.unchanged == true, "gui_interrupted")
        if let w = surface {
            try check(w.isOnScreen, "target_not_visible")
            if input { try check(app.isActive, "target_in_background") }
            let info = CGWindowListCopyWindowInfo(.optionIncludingWindow, w.windowID) as? [[String:Any]]
            guard let bounds = info?.first?[kCGWindowBounds as String] as? [String: Any],
                  let frame = CGRect(dictionaryRepresentation: bounds as CFDictionary), frame == w.frame else {
                throw Block("window_changed")
            }
        }
    }

    func read(inspectTrust: Bool = false) async throws -> View {
        try guardWindow()
        if surface == nil {
            let ax = try accessibleItems(window, history: req.native && req.operation == "restore")
            if !req.managed || ax.contains(where: { $0.pressable && isModel($0.key) }) {
                let view = View(items: ax, vision: false)
                try view.safety(preview: req.preview || req.operation != nil)
                return view
            }
            // A Linux desktop exported as a single image has no buttons in the Mac AX tree.
            try check(CGPreflightScreenCaptureAccess(), "screen_access_required")
            // A recently activated Stage Manager thumbnail may still be animating.
            // Recheck only this same focused window, before issuing any input.
            let attempts = req.operation == "restore" ? 4 : 1
            for attempt in 1...attempts {
                let content = try await SCShareableContent.excludingDesktopWindows(true, onScreenWindowsOnly: true)
                let candidates = content.windows.filter { $0.owningApplication?.processID == app.processIdentifier &&
                    $0.title == title && $0.windowLayer == 0 }
                try check(candidates.count == 1, "target_not_visible")
                let frame = candidates[0].frame
                if req.operation != "restore" || (frame.width >= 480 && frame.height >= 320) {
                    surface = candidates[0]
                    break
                }
                try check(attempt < attempts && app.isActive, "target_not_visible")
                try await Task.sleep(nanoseconds: 230_000_000)
                try guardWindow()
            }
        }
        guard let w = surface else { throw Block("target_not_visible") }
        try guardWindow()
        let filter = SCContentFilter(desktopIndependentWindow: w)
        let config = SCStreamConfiguration()
        let multiplier = CGFloat(filter.pointPixelScale)
        config.width = Int(w.frame.width * multiplier)
        config.height = Int(w.frame.height * multiplier)
        config.showsCursor = false
        config.ignoreShadowsSingleWindow = true
        let image = try await SCScreenshotManager.captureImage(contentFilter: filter, configuration: config)
        var items = try recognize(image)
        if let draft = req.draft, draft.hasPrefix("[linkora:") {
            // Window OCR sometimes drops the marker colon. Re-read only that line
            // from the same image and still require the literal marker and full text.
            let header = compact(String(draft.prefix { !$0.isNewline }))
            let candidates = items.indices.filter { items[$0].key.hasPrefix("linkora") &&
                items[$0].box.midY > 0.18 && items[$0].box.minX > 0.15 }
            if candidates.count == 1, let index = candidates.first, compact(items[index].text) != header {
                let box = items[index].box
                let pixels = box.applying(CGAffineTransform(scaleX: CGFloat(image.width), y: CGFloat(image.height)))
                if let line = image.cropping(to: pixels.insetBy(dx: -7, dy: -6).integral) {
                    let words = try recognize(line)
                    if words.count == 1 && compact(words[0].text) == header {
                        items[index] = Item(text: words[0].text, box: box)
                    }
                }
            }
        }
        var view = View(items: items, vision: true)
        if inspectTrust && req.mayConfirmWorkspace && view.hasWorkspacePrompt {
            view = try view.recoverTrustButtons(image)
        }
        try guardWindow()
        try view.safety(preview: req.preview || req.operation != nil, inspectTrust: inspectTrust)
        return view
    }

    func press(_ item: Item, hoverOnly: Bool = false, scroll: Int32 = 0, navigating: Bool = false) async throws -> View {
        try guardWindow(input: true)
        if let e = item.element {
            try check(!hoverOnly && scroll == 0, "control_unavailable")
            try check((attr(e,"AXEnabled") as? Bool) != false &&
                      AXUIElementPerformAction(e, "AXPress" as CFString) == .success, "control_unavailable")
        } else if let w = surface {
            let p = CGPoint(x: w.frame.minX + item.box.midX * w.frame.width,
                            y: w.frame.minY + item.box.midY * w.frame.height)
            // Remote desktop surfaces receive pointer motion separately from button events.
            guard let move = CGEvent(mouseEventSource: nil, mouseType: .mouseMoved, mouseCursorPosition: p, mouseButton: .left),
                  let down = CGEvent(mouseEventSource: nil, mouseType: .leftMouseDown, mouseCursorPosition: p, mouseButton: .left),
                  let up = CGEvent(mouseEventSource: nil, mouseType: .leftMouseUp, mouseCursorPosition: p, mouseButton: .left)
            else { throw Block("control_unavailable") }
            // Manager forwards real window pointer events. Reject occluded targets, user
            // activity or a focus change rather than posting to an arbitrary window.
            guard let height = NSScreen.screens.first?.frame.height,
                  let original = CGEvent(source: nil)?.location else { throw Block("control_unavailable") }
            func ownsPoint() -> Bool {
                let point = NSPoint(x: p.x, y: height - p.y)
                return NSWindow.windowNumber(at: point, belowWindowWithWindowNumber: 0) == Int(w.windowID)
            }
            func atTarget() -> Bool {
                guard let now = CGEvent(source: nil)?.location else { return false }
                return abs(now.x - p.x) < 1.5 && abs(now.y - p.y) < 1.5
            }
            try check(ownsPoint(), "window_occluded")
            move.post(tap: .cgSessionEventTap)
            defer { if atTarget() && Self.idle?.unchanged == true { CGWarpMouseCursorPosition(original) } }
            try await Task.sleep(nanoseconds: 85_000_000)
            try guardWindow(input: true)
            try check(ownsPoint() && atTarget(), "gui_busy")
            if scroll != 0 {
                guard let wheel = CGEvent(scrollWheelEvent2Source: nil, units: .pixel, wheelCount: 1,
                                          wheel1: scroll, wheel2: 0, wheel3: 0) else { throw Block("scroll_unavailable") }
                wheel.location = p
                wheel.post(tap: .cgSessionEventTap)
                try await Task.sleep(nanoseconds: 400_000_000)
                return try await read()
            }
            if hoverOnly {
                try await Task.sleep(nanoseconds: 120_000_000)
                return try await read(inspectTrust: true)
            }
            down.setIntegerValueField(.mouseEventClickState, value: 1)
            up.setIntegerValueField(.mouseEventClickState, value: 1)
            down.timestamp = DispatchTime.now().uptimeNanoseconds
            down.post(tap: .cgSessionEventTap)
            try? await Task.sleep(nanoseconds: 40_000_000)
            up.timestamp = DispatchTime.now().uptimeNanoseconds
            up.post(tap: .cgSessionEventTap)
            // The viewer processes clicks asynchronously; don't restore the pointer too soon.
            try? await Task.sleep(nanoseconds: 80_000_000)
        } else { throw Block("control_unavailable") }
        try await Task.sleep(nanoseconds: 280_000_000)
        // Navigation may legitimately replace the title. The guest checks the UUID.
        if navigating { return View(items: [], vision: false) }
        return try await read()
    }

    static func prepare(_ req: Request) async throws -> (Controls, View) {
        let viewerPath = try req.applicationPath()
        activatedPath = viewerPath
        if let saved = req.idle, saved.unchanged, idle == nil {
            idle = saved
            if let pid = saved.previous, req.managed, req.submit == true,
               let previous = NSRunningApplication(processIdentifier: pid), previous.executableURL?.path != viewerPath,
               NSWorkspace.shared.frontmostApplication?.executableURL?.path == viewerPath {
                restoreApp = previous
            }
        } else {
            idle = try await DesktopIdle.wait()
        }
        // Deep links can return before their new window is ready. Never repeat a trust click.
        var mayTrust = req.mayConfirmWorkspace && !trustAttempted
        let deadline = ContinuousClock.now + .seconds(12)
        for attempt in 0...16 {
            do {
                let ui = try Controls(req)
                if mayTrust || req.idle?.isolatedDraft == true || req.readBackText {
                    try check(req.managed && ui.title == "Claude", "window_changed")
                }
                if let originalWindow {
                    try check(CFEqual(originalWindow, ui.window), "window_changed")
                } else {
                    originalWindow = ui.window
                }
                let changeSettings = req.title != nil && (req.model != nil || req.effort != nil)
                if req.managed && (mayTrust || req.operation != nil || req.submit == true || req.readBackText || changeSettings) {
                    if !ui.app.isActive {
                        // Check for usable AX controls before raising an image-only viewer we cannot read.
                        if req.operation == "restore" && !CGPreflightScreenCaptureAccess() {
                            _ = try await ui.read()
                        }
                        let previous = NSWorkspace.shared.frontmostApplication
                        try ui.guardWindow()
                        try check(ui.app.activate(options: []), "target_in_background")
                        restoreApp = previous
                        try await Task.sleep(nanoseconds: 700_000_000)
                    }
                    try check(ui.app.isActive, "target_in_background")
                }
                var view: View
                do {
                    view = try await ui.read(inspectTrust: mayTrust)
                } catch let e as Block where e.reason == "window_changed" && restoreApp != nil && ui.surface != nil {
                    // Stage Manager may still be resizing after activation. Discard
                    // only the stale capture. Verify the same AX window before input.
                    ui.surface = nil
                    try ui.guardWindow()
                    try await Task.sleep(nanoseconds: 350_000_000)
                    view = try await ui.read(inspectTrust: mayTrust)
                }
                if mayTrust && view.hasWorkspacePrompt {
                    // Manager draws its own cursor into the guest image. If it obscures
                    // the path, move off the text once and compare the whole path again.
                    if (try? view.trustButton(req)) == nil, view.vision {
                        let cancel = try single(view.items.filter { $0.key == "cancel" }, "folder_confirmation_required")
                        view = try await ui.press(cancel, hoverOnly: true)
                    }
                    let button = try view.trustButton(req)
                    mayTrust = false
                    trustAttempted = true
                    view = try await ui.press(button)
                }
                if req.title == nil {
                    do {
                        view = try await ui.verifiedDraft(view)
                    } catch let e as Block where mayTrust && e.reason == "folder_confirmation_required" {
                        // The prompt can appear between the initial capture and the draft readback.
                        throw Block("draft_not_verified")
                    }
                }
                return (ui, view)
            } catch let e as Block {
                if e.reason == "viewer_not_open", attempt < 4 {
                    try await Task.sleep(nanoseconds: 250_000_000)
                    continue
                }
                let settling = trustAttempted && e.reason == "folder_confirmation_required"
                let retryRead = ["draft_not_verified","draft_caret_visible","draft_extra_text","draft_marker_missing",
                    "target_not_visible","model_control_unavailable","workspace_not_verified","window_changed"]
                let caret = e.reason == "draft_caret_visible"
                guard req.draft != nil, attempt < 16, ContinuousClock.now < deadline,
                      settling || retryRead.contains(e.reason) else { throw e }
                // Vary the interval to avoid sampling the same caret blink phase.
                let delay: UInt64 = caret ? UInt64(45 + 107 * (attempt % 4)) * 1_000_000 : 350_000_000
                try await Task.sleep(nanoseconds: delay)
            }
        }
        throw Block("draft_not_verified")
    }

    func dismissMenu() throws {
        try guardWindow(input: true)
        guard let down = CGEvent(keyboardEventSource: nil, virtualKey: 53, keyDown: true),
              let up = CGEvent(keyboardEventSource: nil, virtualKey: 53, keyDown: false)
        else { throw Block("menu_not_closed") }
        down.flags = []
        up.flags = []
        down.postToPid(app.processIdentifier)
        up.postToPid(app.processIdentifier)
    }

    func effortMenu(_ menu: View, _ anchor: Item) async throws -> View {
        let row = try menu.menuChoice("openEffort", "", anchor)
        if menu.vision {
            // Some Manager versions open on hover. Clicking again can close the flyout.
            var next = try await press(row, hoverOnly:true)
            if (try? next.effortLabels(anchor)) != nil { return next }
            try await Task.sleep(nanoseconds:240_000_000)
            next = try await read()
            if (try? next.effortLabels(anchor)) != nil { return next }
            return try await press(next.menuChoice("openEffort", "", anchor))
        }
        return try await press(row)
    }

    func inspectModels(_ initial: View) async throws -> [String: Any] {
        let anchor = try initial.footer()
        let menu = try await press(anchor)
        var opened = true
        defer { if opened { try? dismissMenu() } }
        let labels = try menu.modelLabels(anchor)
        let levels = try await effortMenu(menu,anchor)
        let names = try levels.effortLabels(anchor)
        // Escape is scoped to this viewer and only issued for a verified open menu.
        for _ in 0..<2 {
            try dismissMenu()
            opened = false
            try await Task.sleep(nanoseconds: 230_000_000)
            let current = try await read()
            if (try? current.footer().key) == anchor.key, (try? current.modelLabels(anchor)) == nil {
                return ["status": "models", "models": labels, "current": anchor.text,
                        "current_efforts": names, "via": via]
            }
            guard (try? current.modelLabels(anchor)) != nil else { break }
        }
        throw Block("menu_not_closed")
    }

    func verifiedDraft(_ view: View) async throws -> View {
        var current = view
        for delay in [40, 195, 85, 300] {
            do {
                if current.vision && req.readBackText {
                    _ = try current.draftAnchor(req)
                } else {
                    try current.verifyDraft(req)
                }
                return current
            } catch let reason as Block where current.vision &&
                    ["draft_caret_visible","draft_not_verified","draft_marker_missing"].contains(reason.reason) {
                try await Task.sleep(nanoseconds:UInt64(delay) * 1_000_000)
                current = try await read()
            }
        }
        try current.verifyDraft(req)
        return current
    }

    func execute(_ initial: View) async throws -> String {
        if !req.claude { return try await codexSettings(initial) }
        var view = initial
        // A matching model warning can remain open after a previously interrupted change.
        if req.managed, req.title != nil, let model = req.model,
           let button = try CCSettings.switchButton(view, target:model) {
            view = try await press(button)
            try check(try view.matches("model",model), "setting_not_verified")
        }
        for (field, value) in [("model",req.model),("effort",req.effort)] {
            guard let value else { continue }
            if try view.matches(field, value) { continue }
            let anchor = try view.footer()
            let separate = view.items.filter { !view.vision && $0.pressable && efforts.contains($0.key) }
            let direct = field == "effort" && separate.count == 1
            var menu = try await press(direct ? separate[0] : anchor)
            if !direct && field == "effort" {
                menu = try await effortMenu(menu,anchor)
            }
            view = try await press(menu.menuChoice(field, value, anchor))
            if req.managed && field == "model", let button = try CCSettings.switchButton(view, target:value) {
                view = try await press(button)
            }
            try check(try view.matches(field, value), "setting_not_verified")
            if req.title == nil { view = try await verifiedDraft(view) }
        }
        if let model = req.model { try check(try view.matches("model", model), "model_not_verified") }
        if let effort = req.effort { try check(try view.matches("effort", effort), "effort_not_verified") }
        try guardWindow()
        if view.vision && req.readBackText { try await verifySelectedText(view) }
        // An explicit submit is mandatory. Preview cannot press Send or Return.
        guard req.submit == true, req.draft != nil else { return "verified" }
        if !view.vision {
            let send = try single(view.items.filter { $0.pressable && ["send","sendmessage","发送","发送消息"].contains($0.key) },
                                  "send_not_unique")
            guard let e = send.element, (attr(e,"AXEnabled") as? Bool) == true else { throw Block("send_disabled") }
            try guardWindow()
            return AXUIElementPerformAction(e, "AXPress" as CFString) == .success ? "submitted" : "unknown"
        }
        // Return must go to the composer, not a menu item. Focus the verified
        // prompt itself, then check the draft and settings again after the click.
        if !req.readBackText {
            guard let draft = req.draft else { throw Block("draft_not_verified") }
            let token = String(compact(draft).prefix(14))
            let first = try single(view.items.filter { compact($0.text).hasPrefix(token) }, "draft_not_verified")
            view = try await press(first)
            view = try await verifiedDraft(view)
            if let model = req.model { try check(try view.matches("model",model), "model_not_verified") }
            if let effort = req.effort { try check(try view.matches("effort",effort), "effort_not_verified") }
        }
        // Target the managed desktop PID, never the system-wide keyboard. One attempt only.
        guard let down = CGEvent(keyboardEventSource: nil, virtualKey: 36, keyDown: true),
              let up = CGEvent(keyboardEventSource: nil, virtualKey: 36, keyDown: false)
        else { throw Block("send_disabled") }
        try guardWindow(input: true)
        down.flags = []
        up.flags = []
        down.postToPid(app.processIdentifier)
        try? await Task.sleep(nanoseconds:45_000_000)
        up.postToPid(app.processIdentifier)
        // The viewer forwards keys asynchronously. Restoring the host focus
        // immediately can lose Return. Only the guest receipt proves delivery.
        try? await Task.sleep(nanoseconds:580_000_000)
        return "submitted"
    }
}

#if !FIXTURE
@main
struct Main {
    @MainActor static func main() async {
        var reply: [String: Any] = ["status": "blocked", "reason": "desktop_ui_unavailable"]
        do {
            guard #available(macOS 14.0, *) else { throw Block("macos_14_required") }
            defer {
                if let previous = Controls.restoreApp,
                    NSWorkspace.shared.frontmostApplication?.executableURL?.path == Controls.activatedPath,
                    Controls.idle?.unchanged == true {
                    previous.activate(options: [])
                }
            }
            let req = try JSONDecoder().decode(Request.self, from: FileHandle.standardInput.readDataToEndOfFile())
            if req.operation == "accessibility" || req.operation == "permissions" {
                // Query the actual controls process without opening a permission dialog.
                let state = AXIsProcessTrusted() ? "granted" : "denied"
                var result = ["accessibility":state]
                if req.operation == "permissions" && req.managed {
                    result["screen_capture"] = CGPreflightScreenCaptureAccess() ? "granted" : "denied"
                }
                FileHandle.standardOutput.write(try JSONSerialization.data(withJSONObject: result))
                return
            }
            if req.operation == "steer" {
                try CodexSteer.run(req)
                FileHandle.standardOutput.write(try JSONSerialization.data(withJSONObject: ["status":"verified","via":"ax"]))
                return
            }
            if req.managed && (req.operation == "resumeIdle" || req.operation == "resumeFocus") {
                let snapshot = try await DesktopIdle.resume(req)
                FileHandle.standardOutput.write(try JSONEncoder().encode(snapshot))
                return
            }
            if req.operation == "idle" {
                let viewerPath = try req.applicationPath()
                var snapshot = try await withDesktopRetry { _ in try await DesktopIdle.wait() }
                // The guest may reuse the Mac viewer. Only admit a new composer
                // from a background viewer without an existing draft or dialog.
                let viewers = NSWorkspace.shared.runningApplications.filter {
                    req.managed && $0.executableURL?.path == viewerPath
                }
                if viewers.count == 1, let viewer = viewers.first, !viewer.isActive,
                   let windows = attr(AXUIElementCreateApplication(viewer.processIdentifier),
                                      "AXWindows") as? [AXUIElement],
                   !windows.isEmpty, windows.allSatisfy({ !["", "Claude"].contains(label($0,"AXTitle")) }) {
                    snapshot.isolatedDraft = true
                }
                FileHandle.standardOutput.write(try JSONEncoder().encode(snapshot))
                return
            }
            reply = try await withDesktopRetry { _ -> [String: Any] in
                let (ui, view) = try await Controls.prepare(req)
                if req.operation == "models" {
                    return try await ui.inspectModels(view)
                }
                if req.operation == "restore" {
                    guard let name = req.title else { throw Block("missing_desktop_target") }
                    if req.managed && [name,name+" — Claude",name+" - Claude"].contains(ui.title) {
                        return ["status":"verified","via":ui.via,"path":"focused"]
                    }
                    if req.native {
                        let row = try single(view.items.filter {
                            ["AXButton","AXLink","AXRow"].contains($0.role) && $0.text == name
                        }, "history_row_not_visible")
                        _ = try await ui.press(row, navigating:true)
                        return ["status":"verified", "via":"ax", "path":"visible"]
                    }
                    let path = try await ui.restoreHistory(view, title:name, group:req.group)
                    return ["status":"verified", "via":ui.via, "path":path]
                }
                return ["status":try await ui.execute(view), "via":ui.via]
            }
        } catch let failure as Block {
            reply["reason"] = failure.reason
            if let field = failure.field {
                reply["field"] = field
                reply["options"] = failure.options
            }
        } catch {}
        if let data = try? JSONSerialization.data(withJSONObject: reply) { FileHandle.standardOutput.write(data) }
    }
}
#endif
