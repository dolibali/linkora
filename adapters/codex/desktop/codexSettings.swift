// ChatGPT Desktop uses a Radix popup. AXPress can report success without opening
// it. Navigate by the live AX focus and labels, never by screen coordinates.
import AppKit

@MainActor
extension Controls {
    func checkCodexTitle() throws {
        guard !req.managed, let expected = req.title else { throw Block("wrong_desktop") }
        var queue = [window], pages = [String]()
        while let node = queue.popLast() {
            if label(node,"AXRole") == "AXWebArea" {
                pages.append(label(node,"AXTitle"))
                continue
            }
            if let children = attr(node,"AXChildren") as? [AXUIElement] {
                queue.append(contentsOf:children)
            }
            try check(queue.count < 500, "accessibility_tree_too_large")
        }
        try check(pages == [expected], "target_not_visible")
    }

    func codexSettings(_ initial: View) async throws -> String {
        try checkCodexTitle()
        let popup = try single(initial.items.filter { $0.role=="AXPopUpButton" && isModel($0.key) },
                               "model_control_unavailable")
        guard let button = popup.element else { throw Block("model_control_unavailable") }
        let levels = ["low","medium","high","xhigh","max","ultra","persistent"]
        let localized = [["low","轻度","低"],["medium","中","标准"],["high","高","深度"],
                         ["xhigh","extrahigh","极高"],["max","最大"],["ultra","超高"],["persistent","持续"]]
        func current() throws -> (String,Int) {
            let name = label(button,"AXTitle")
            guard let effort = name.split(whereSeparator:{$0.isWhitespace}).last,
                  let index = localized.firstIndex(where:{$0.contains(norm(String(effort)))}) else {
                throw Block("effort_menu_not_verified")
            }
            return (norm(String(name.dropLast(effort.count))),index)
        }
        func focus() throws -> AXUIElement {
            try guardWindow()
            try checkCodexTitle()
            guard app.isActive, let value = attr(root,"AXFocusedUIElement"),
                  CFGetTypeID(value) == AXUIElementGetTypeID() else { throw Block("target_in_background") }
            return value as! AXUIElement
        }
        func key(_ code: CGKeyCode, on node: AXUIElement) async throws {
            try check(CFEqual(try focus(),node), "window_changed")
            guard let down = CGEvent(keyboardEventSource:nil,virtualKey:code,keyDown:true),
                  let up = CGEvent(keyboardEventSource:nil,virtualKey:code,keyDown:false) else {
                throw Block("control_unavailable")
            }
            down.flags=[]; up.flags=[]
            down.postToPid(app.processIdentifier)
            up.postToPid(app.processIdentifier)
            try await Task.sleep(nanoseconds:code==36 || code==53 ? 320_000_000 : 145_000_000)
        }
        func menu(_ labels: [String]) async throws -> AXUIElement {
            let view = try await read()
            let items = view.items.filter { $0.role=="AXMenuItem" }
            let selected = try single(items.filter { labels.contains($0.key) }, "option_not_unique_or_unavailable")
            guard let wanted = selected.element, items.count <= 40 else { throw Block("menu_not_verified") }
            for step in 0...items.count {
                let node = try focus()
                if CFEqual(node,wanted) { return node }
                try check(items.contains(where: { CFEqual(node,$0.element) }),"menu_not_verified")
                try await key(step == 0 ? 115 : 125,on:node) // Home, Down
            }
            throw Block("option_not_unique_or_unavailable")
        }
        let effort = req.effort.flatMap { levels.firstIndex(of:$0) }
        try check(effort != nil || req.effort == nil,"unsupported_effort_label")
        let model = req.model.map(norm)
        let initialValue = try current()
        let change = model != nil && model != initialValue.0
        if !change && (effort == nil || effort == initialValue.1) { return "verified" }
        if !app.isActive {
            let previous=NSWorkspace.shared.frontmostApplication
            try guardWindow()
            try check(app.activate(options:[]),"target_in_background")
            Self.activatedPath=app.executableURL?.path ?? ""
            Self.restoreApp=previous
            try await Task.sleep(nanoseconds:450_000_000)
        }
        try guardWindow()
        try checkCodexTitle()
        try check((attr(button,"AXExpanded") as? Bool)==false && app.isActive,"gui_busy")
        try check(AXUIElementSetAttributeValue(button,"AXFocused" as CFString,kCFBooleanTrue) == .success,
                  "control_unavailable")
        try await Task.sleep(nanoseconds:100_000_000)
        try await key(125,on:button)
        if change, let model {
            try await key(36,on:menu(["选择模型","selectmodel","choosemodel","model"]))
            try await key(36,on:menu([model]))
            try check(try current().0 == model,"model_not_verified")
        }
        if let effort {
            for _ in levels {
                let index = try current().1
                if index == effort { break }
                let node = try await menu(["强度","effort","reasoningeffort"])
                try await key(index < effort ? 124 : 123,on:node)
                try check(try current().1 != index,"effort_not_verified")
            }
        }
        let selected = try focus()
        try check(label(selected,"AXRole")=="AXMenuItem","menu_not_verified")
        try await key(53,on:selected)
        try check((attr(button,"AXExpanded") as? Bool)==false,"menu_not_closed")
        let actual = try current()
        try check(actual.0 == (model ?? initialValue.0) && (effort == nil || effort == actual.1),"setting_not_verified")
        try guardWindow()
        try checkCodexTitle()
        return "verified"
    }
}
