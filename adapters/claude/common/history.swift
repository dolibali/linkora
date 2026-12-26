// Only navigate in the verified desktop viewer. This driver never pastes, submits, or sends Return.
import AppKit

struct HistorySearch {
    let tabs: CGFloat
    let left: CGFloat

    init?(_ view: View) {
        guard view.vision else { return nil }
        let tabs = view.items.filter { $0.box.minX > 0.13 && $0.box.midY < 0.48 }
        for code in tabs where ["code","代码"].contains(code.key) {
            let row = tabs.filter { abs($0.box.midY - code.box.midY) < 0.012 }
            guard let all = row.first(where: { ["all","全部"].contains($0.key) && $0.box.maxX < code.box.minX }),
                  row.contains(where: { ["sessions","会话"].contains($0.key) }),
                  row.contains(where: { ["projects","项目","scheduled","定时任务"].contains($0.key) })
            else { continue }
            self.tabs = code.box.midY
            self.left = all.box.minX
            return
        }
        return nil
    }

    func results(_ view: View, title: String) throws -> Item? {
        let rows = view.items.filter {
            $0.text == title && abs($0.box.minX - left) < 0.028 &&
            $0.box.midY > tabs + 0.025 && $0.box.midY < 0.84
        }
        try check(rows.count <= 1, "history_ambiguous")
        return rows.first
    }

    func inputMatches(_ view: View, _ query: String) -> Bool {
        view.items.contains { row in
            abs(row.box.minX - left) < 0.025 && row.box.midY < tabs - 0.012 &&
            row.box.midY > tabs - 0.088 && row.text.lowercased() == query.lowercased()
        }
    }
}

extension View {
    var searchButton: Item? {
        let buttons = items.filter { ["search","搜索"].contains($0.key) &&
            $0.box.minX < 0.08 && $0.box.midY < 0.36 }
        return buttons.count == 1 ? buttons[0] : nil
    }

    var sidebarHeader: Item? {
        let headers = items.filter { ["more","更多"].contains($0.key) &&
            $0.box.minX < 0.085 && $0.box.midY < 0.45 }
        return headers.count == 1 ? headers[0] : nil
    }

    var sidebarRows: [Item] {
        let edge = sidebarHeader?.box.maxY ?? 0.085
        return items.filter { $0.box.minX < 0.07 && $0.box.maxX < 0.36 &&
            $0.box.midY > edge && $0.box.midY < 0.95 }
    }

    func historyRow(_ title: String, scrolled: Bool = false) throws -> Item? {
        try check(vision && (sidebarHeader != nil || scrolled), "sidebar_unavailable")
        try check(!title.isEmpty && !title.contains("…") && !title.hasSuffix("..."), "history_row_not_visible")
        let hits = sidebarRows.filter { $0.text == title }
        try check(hits.count <= 1, "history_ambiguous")
        return hits.first
    }

    func collapsedGroup(_ group: String?) throws -> Item? {
        guard let group, !group.isEmpty else { return nil }
        let names = group == "No folder" ? [group, "无文件夹", "无目录"] : [group]
        let rows = sidebarRows
        let matches = rows.filter { item in
            names.contains { name in
                guard item.text.hasPrefix(name) else { return false }
                let marker = String(item.text.dropFirst(name.count)).trimmingCharacters(in: .whitespaces)
                if [">","›","❯","〉","▸","▶"].contains(marker) { return true }
                // Vision can drop the right chevron from the final No folder header.
                // Only accept it as a last, otherwise empty group, never above a listed chat.
                return group == "No folder" && marker.isEmpty && item.box.minX < 0.04 &&
                    !rows.contains { $0.box.midY > item.box.maxY }
            }
        }
        try check(matches.count <= 1, "history_ambiguous")
        return matches.first
    }
}

@available(macOS 14.0, *)
@MainActor
extension Controls {
    // Send a short title prefix only into an identified search dialog, never the chat composer.
    func searchKeys(_ query: String) async throws {
        let letters = Array("abcdefghijklmnopqrstuvwxyz0123456789 ")
        let keys: [CGKeyCode] = [0,11,8,2,14,3,5,4,34,38,40,37,46,45,31,35,12,15,1,17,32,9,13,7,16,6,
                                 29,18,19,20,21,23,22,26,28,25,49]
        for ch in query {
            try guardWindow(input: true)
            let key = letters.firstIndex(of:ch).map { keys[$0] }
            for down in [true,false] {
                guard let event = CGEvent(keyboardEventSource:nil,virtualKey:key ?? 0xffff,keyDown:down)
                else { throw Block("search_input_unavailable") }
                event.flags = []
                if key == nil {
                    let chars = Array(String(ch).utf16)
                    event.keyboardSetUnicodeString(stringLength: chars.count, unicodeString: chars)
                }
                event.postToPid(app.processIdentifier)
            }
            try await Task.sleep(nanoseconds: 42_000_000)
        }
    }

    func searchHistory(_ view: View, title: String) async throws -> (View, Item?) {
        guard let button = view.searchButton else { return (view,nil) }
        var popup = try await press(button)
        if HistorySearch(popup) == nil {
            try await Task.sleep(nanoseconds: 420_000_000)
            popup = try await read()
        }
        guard let menu = HistorySearch(popup) else {
            try check(popup.searchButton != nil && popup.sidebarHeader != nil, "search_not_verified")
            return (popup, nil)
        }
        // Close only a search that we opened and still own. Never send Escape
        // on a focus change or when the user resumed typing.
        func match(_ menu: HistorySearch) throws -> Item? {
            do { return try menu.results(popup,title:title) }
            catch {
                try? dismissMenu()
                throw error
            }
        }
        if let hit = try match(menu) { return (popup, hit) }
        // A space can commit a partial title in the guest's input method.
        let words = title.lowercased().split { !$0.isLetter && !$0.isNumber }
        let query = String((words.max(by: { $0.count < $1.count }) ?? "").prefix(24))
            .trimmingCharacters(in:.whitespaces)
        if !query.isEmpty && (menu.inputMatches(popup, "Search") || menu.inputMatches(popup, "搜索")) {
            try await searchKeys(query)
            try await Task.sleep(nanoseconds: 750_000_000)
            popup = try await read()
            guard let updated = HistorySearch(popup) else { throw Block("search_not_verified") }
            // The query can be transliterated. Only a unique, full result title is actionable.
            if let hit = try match(updated) {
                return (popup, hit)
            }
        }
        try dismissMenu()
        try await Task.sleep(nanoseconds: 720_000_000)
        var back = try await read()
        // The first Escape may only cancel text composition.
        if HistorySearch(back) != nil {
            try dismissMenu()
            try await Task.sleep(nanoseconds: 350_000_000)
            back = try await read()
        }
        try check(HistorySearch(back) == nil && back.sidebarHeader != nil, "search_not_closed")
        return (back,nil)
    }
}

@MainActor
protocol HistoryNavigator {
    func press(_ item: Item, hoverOnly: Bool, scroll: Int32, navigating: Bool) async throws -> View
    func searchHistory(_ view: View, title: String) async throws -> (View, Item?)
}

@available(macOS 14.0, *)
extension Controls: HistoryNavigator {}

extension HistoryNavigator {
    func restoreHistory(_ initial: View, title: String, group: String?) async throws -> String {
        try check(HistorySearch(initial) == nil, "search_already_open")
        var view = initial
        let deadline = ContinuousClock.now + .seconds(17)
        var expanded = false
        // Long lists can scroll all the way past the fixed-looking More row.
        // Only scroll up until the navigation header is established; never click blindly.
        var scrolled = false
        func locate() async throws -> Item? {
            if let hit = try view.historyRow(title, scrolled:scrolled) { return hit }
            if !expanded, let row = try view.collapsedGroup(group) {
                expanded = true
                view = try await press(row,hoverOnly:false,scroll:0,navigating:false)
                if let hit = try view.historyRow(title, scrolled:scrolled) { return hit }
                if row.box.midY > 0.80, try await scroll(-300) {
                    return try view.historyRow(title, scrolled:true)
                }
            }
            return nil
        }
        func scroll(_ amount: Int32) async throws -> Bool {
            try check(ContinuousClock.now < deadline, "history_search_timeout")
            let rows = view.sidebarRows
            guard let anchor = rows.min(by: { abs($0.box.midY-0.5) < abs($1.box.midY-0.5) }) else { return false }
            view = try await press(anchor,hoverOnly:false,scroll:amount,navigating:false)
            scrolled = true
            return rows.map(\.text) != view.sidebarRows.map(\.text)
        }
        if view.sidebarHeader == nil {
            let column = view.sidebarRows.filter { $0.box.minX < 0.04 }
            try check(view.vision && column.count >= 4 && (try? view.footer()) != nil, "sidebar_unavailable")
            for _ in 0..<6 {
                if view.sidebarHeader != nil { break }
                if try await !scroll(430) { break }
            }
            try check(view.sidebarHeader != nil, "sidebar_unavailable")
        }
        if let hit = try await locate() {
            _ = try await press(hit,hoverOnly:false,scroll:0,navigating:true)
            return expanded ? "expand" : "sidebar"
        }
        for _ in 0..<6 {
            if view.searchButton != nil { break }
            if try await !scroll(430) { break }
        }
        let (back, result) = try await searchHistory(view,title:title)
        if let result {
            _ = try await press(result,hoverOnly:false,scroll:0,navigating:true)
            return "search"
        }
        view = back
        for step in 0...8 {
            if let hit = try await locate() {
                _ = try await press(hit,hoverOnly:false,scroll:0,navigating:true)
                return expanded ? "expand" : "scroll"
            }
            if step == 8 { break }
            if try await !scroll(-430) { break }
        }
        throw Block("history_row_not_visible")
    }
}
