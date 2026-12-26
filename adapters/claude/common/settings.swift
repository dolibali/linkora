// Claude Manager image controls. Update labels and relative layout here.
// All identity, input, delivery and postcondition checks stay in the host.
import Foundation

enum CCSettings {
    static let families = ["opus","sonnet","haiku","fable","claudeopus","claudesonnet","claudehaiku","claudefable"]
    static let effortLabels = ["effort","reasoningeffort","推理强度"]
    static let switchLabels = ["switchmodel","切换模型"]
    static let cancelLabels = ["cancel","取消"]

    static func isEffort(_ key: String) -> Bool {
        effortLabels.contains { label in key == label || efforts.contains { key == label + $0 } }
    }

    // Verify the warning, its named model, and the aligned Cancel / Switch pair.
    // Generic confirmations, unrelated permissions and the checkbox are never targets.
    static func switchButton(_ view: View, target: String) throws -> Item? {
        guard view.vision else { return nil }
        let candidates = view.items.filter { switchLabels.contains($0.key) }
        guard !candidates.isEmpty else { return nil }
        let reason = "model_confirmation_unverified"
        let pairs = candidates.filter { button in
            view.items.filter { cancelLabels.contains($0.key) && $0.box.maxX < button.box.minX &&
                abs($0.box.midY - button.box.midY) < max($0.box.height,button.box.height) * 0.75 }.count == 1
        }
        let button = try single(pairs, reason)
        let header = try single(candidates.filter { $0.box.maxY < button.box.minY && $0.box.minX < button.box.minX },reason)
        let warning = view.items.filter { row in
            row.box.midY > header.box.maxY && row.box.midY < button.box.minY &&
            abs(row.box.minX - header.box.minX) < max(row.box.height,header.box.height)
        }.sorted { $0.box.midY < $1.box.midY }.map(\.key).joined()
        let key = norm(target)
        guard isModel(key), ["will","将","会"].contains(where:{ warning.hasPrefix(key + $0) }),
              ["reread","重新读取","重新阅读"].contains(where:warning.contains),
              ["session","conversation","会话","对话"].contains(where:warning.contains)
        else { throw Block(reason) }
        return button
    }

    static func footer(_ last: Item, _ items: [Item]) -> Item {
        // Vision can join the adjacent chevron or divider to a known effort.
        func cleaned(_ text: String) -> String {
            guard let icon = text.last, "vVlI|".contains(icon) else { return text }
            let part = String(text.dropLast()).trimmingCharacters(in:.whitespaces)
            return efforts.contains(where: norm(part).hasSuffix) ? part : text
        }
        let right = items.filter { abs($0.box.midY - last.box.midY) < 0.014 &&
            $0.box.midX > last.box.midX && $0.box.minX - last.box.maxX < 0.04 &&
            efforts.contains(norm(cleaned($0.text))) }
        if right.count == 1 {
            return Item(text: last.text + " " + cleaned(right[0].text), box: last.box.union(right[0].box))
        }
        if cleaned(last.text) != last.text { return Item(text: cleaned(last.text), box:last.box) }
        return last
    }

    static func menuRows(_ field: String, _ anchor: Item, _ items: [Item]) throws -> [Item] {
        var rows = items
        // Existing sessions open upwards, the new composer can open downwards.
        // Identify the model list by its Effort row and aligned model labels.
        let nearby = rows.filter { abs($0.box.midX - anchor.box.midX) < 0.43 &&
                                   abs($0.box.midY - anchor.box.midY) < 0.58 }
        let effortRows = nearby.filter { isEffort($0.key) }
        guard effortRows.count == 1 else {
            // If the Effort caption changed, report only aligned model labels.
            // They are diagnostics, never a target for a speculative click.
            let candidates = nearby.filter { isModel($0.key) && abs($0.box.midY - anchor.box.midY) > 0.018 }
            let aligned = candidates.filter { item in
                candidates.contains { other in other.key != item.key &&
                    abs(other.box.minX - item.box.minX) < 0.02 &&
                    (other.box.midY < anchor.box.midY) == (item.box.midY < anchor.box.midY) }
            }
            throw Block("menu_not_verified", field:"model", options:aligned.map(\.text))
        }
        let effortRow = effortRows[0]
        let models = nearby.filter { isModel($0.key) && abs($0.box.minX - effortRow.box.minX) < 0.02 &&
            $0.box.midY < effortRow.box.midY && abs($0.box.midY - anchor.box.midY) > 0.018 &&
            ($0.box.midY < anchor.box.midY) == (effortRow.box.midY < anchor.box.midY) }
        try check(Set(models.map { $0.key }).count >= 2, "menu_not_verified")
        if field == "openEffort" { return [effortRow] }
        rows = models
        if field == "effort" {
            // The current setting can occur in both the footer and the parent menu.
            // Only use a column of distinct values in the separate submenu.
            let levels = nearby.filter { efforts.contains($0.key.replacingOccurrences(of: "recommended", with: "")) }
            rows = levels.filter { candidate in
                let column = levels.filter { abs($0.box.minX - candidate.box.minX) < 0.017 }
                return Set(column.map { $0.key }).count >= 3
            }
            try check(!rows.isEmpty, "effort_menu_not_verified")
        }
        return rows
    }
}
