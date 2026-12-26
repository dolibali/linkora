// The Manager viewer exposes pixels, not the guest editor's value.
// Vision locates the field. Only a fresh exact copy can attest to a long prompt.
import AppKit

extension Request {
    var readBackText: Bool {
        guard managed, let draft, draft.utf8.count > 96 || draft.contains(where: { $0.isNewline })
        else { return false }
        // Tiny lines have no useful anchor. Keep the normal short-draft check.
        return draft.split(whereSeparator: { $0.isNewline }).contains { compact(String($0)).count >= 8 }
    }
}

extension View {
    func draftAnchor(_ req: Request) throws -> Item {
        guard vision, req.readBackText, let draft = req.draft else { throw Block("draft_not_verified") }
        try verifyWorkspace(req)
        let footer = try footer().box
        let expected = compact(draft)
        // The top may be scrolled offscreen. Any visible line inside the composer
        // can direct a click, but a fragment alone can never authorize Return.
        let lines = items.filter {
            $0.box.minX > 0.12 && $0.box.minX < footer.minX && $0.box.midY > 0.18 &&
            $0.box.maxY < footer.minY && footer.minY - $0.box.midY < 0.45
        }.sorted { $0.box.midY > $1.box.midY }
        for item in lines {
            let text = compact(item.text)
            if text.count >= 8 && (expected.contains(text.prefix(8)) || expected.contains(text.suffix(8))) {
                return item
            }
        }
        throw Block("draft_marker_missing")
    }
}

@available(macOS 14.0, *)
@MainActor
extension Controls {
    private func draftKey(_ code: CGKeyCode, _ flags: CGEventFlags = []) async throws {
        try guardWindow(input: true)
        guard let down = CGEvent(keyboardEventSource:nil, virtualKey:code, keyDown:true),
              let up = CGEvent(keyboardEventSource:nil, virtualKey:code, keyDown:false)
        else { throw Block("draft_copy_unavailable") }
        down.flags = flags
        up.flags = flags
        down.postToPid(app.processIdentifier)
        try? await Task.sleep(nanoseconds:30_000_000)
        up.postToPid(app.processIdentifier)
        try await Task.sleep(nanoseconds:75_000_000)
    }

    func verifySelectedText(_ view: View) async throws {
        guard title == "Claude", let text = req.draft else { throw Block("wrong_desktop") }
        let focused = try await press(view.draftAnchor(req))
        try focused.verifyWorkspace(req)
        if let m = req.model { try check(try focused.matches("model", m), "model_not_verified") }
        if let e = req.effort { try check(try focused.matches("effort", e), "effort_not_verified") }
        let board = NSPasteboard.general
        let prior = try DraftClipboard(board)
        try await draftKey(0, .maskCommand) // Select All in the guest editor
        try check(board.changeCount == prior.initial, "clipboard_busy")
        try await draftKey(8, .maskCommand) // Copy
        for _ in 0..<20 {
            if board.changeCount != prior.initial { break }
            try await Task.sleep(nanoseconds:50_000_000)
        }
        try guardWindow(input: true)
        try prior.verifyAndRestore(text)
        try await draftKey(124) // Collapse the selection before Return.
        try guardWindow(input: true)
    }
}

struct DraftClipboard {
    let board: NSPasteboard
    let initial: Int
    private let saved: [NSPasteboardItem]

    init(_ board: NSPasteboard) throws {
        self.board = board
        initial = board.changeCount
        var limit = 8 * 1024 * 1024
        saved = try (board.pasteboardItems ?? []).map { item in
            guard !item.types.contains(where: {
                $0.rawValue.contains("ConcealedType") || $0.rawValue.contains("TransientType")
            }) else { throw Block("clipboard_busy") }
            let clone = NSPasteboardItem()
            for type in item.types {
                guard let data = item.data(forType:type), data.count <= limit, clone.setData(data, forType:type)
                else { throw Block("clipboard_busy") }
                limit -= data.count
            }
            return clone
        }
        try check(board.changeCount == initial, "clipboard_busy")
    }

    func verifyAndRestore(_ expected: String) throws {
        let revision = board.changeCount
        try check(revision != initial, "draft_copy_unavailable")
        try check(board.string(forType:.string)?.utf8.elementsEqual(expected.utf8) == true, "draft_text_mismatch")
        // Restore only the copy we just recognized, never a subsequent user copy.
        try check(board.changeCount == revision, "clipboard_busy")
        board.clearContents()
        if !saved.isEmpty { try check(board.writeObjects(saved), "clipboard_busy") }
    }
}
