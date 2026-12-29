// Compiled only with -D FIXTURE. No running application or input event is used.
import Foundation
import Vision
import CoreText
import AppKit

func word(_ s: String, x: CGFloat = 0.4, y: CGFloat = 0.6) -> Item {
    Item(text: s, box: CGRect(x: x, y: y, width: 0.09, height: 0.02))
}
func fails(_ reason: String, _ fn: () throws -> Void) {
    do { try fn(); fatalError("expected " + reason) }
    catch let err as Block { precondition(err.reason == reason, err.reason) }
    catch { fatalError("wrong error") }
}
func image(_ text: String) -> CGImage {
    let ctx = CGContext(data: nil, width: 1800, height: 900, bitsPerComponent: 8, bytesPerRow: 7200,
                        space: CGColorSpaceCreateDeviceRGB(), bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue)!
    ctx.setFillColor(gray: 0.1, alpha: 1)
    ctx.fill(CGRect(x: 0, y: 0, width: 1800, height: 900))
    func draw(_ s: String, _ x: Int, _ y: Int) {
        let attrs = [kCTFontAttributeName: CTFontCreateWithName("Helvetica" as CFString, 28, nil),
                     kCTForegroundColorAttributeName: CGColor(gray: 1, alpha: 1)] as CFDictionary
        let line = CTLineCreateWithAttributedString(CFAttributedStringCreate(nil,s as CFString,attrs)!)
        ctx.textPosition = CGPoint(x: x, y: y)
        CTLineDraw(line, ctx)
    }
    let lines = text.components(separatedBy: "\n")
    draw(lines[0], 410, 425)
    draw(lines[1], 410, 375)
    draw("No folder", 410, 285)
    draw("Haiku 5.5 Medium", 1190, 285)
    return ctx.makeImage()!
}

@MainActor
final class HistoryFixture: HistoryNavigator {
    var pages: [View] = []
    var clicks: [String] = []
    var found: Item?
    func press(_ item: Item, hoverOnly: Bool, scroll: Int32, navigating: Bool) async throws -> View {
        clicks.append(scroll != 0 ? (scroll > 0 ? "up" : "down") : item.text)
        if navigating { return View(items:[], vision:false) }
        guard !pages.isEmpty else { throw Block("unexpected_action") }
        return pages.removeFirst()
    }
    func searchHistory(_ view: View, title: String) async throws -> (View, Item?) {
        clicks.append("search")
        return (view,found)
    }
}

@main
struct Test {
    @MainActor static func main() async throws {
        precondition(DesktopIdle.returnFocus(7, 8, 7, unchanged:true))
        precondition(!DesktopIdle.returnFocus(7, 8, 7, unchanged:false))
        precondition(!DesktopIdle.returnFocus(9, 8, 7, unchanged:true))
        precondition(!DesktopIdle.returnFocus(7, 7, 7, unchanged:true))
        precondition(!DesktopIdle.returnFocus(nil, 8, nil, unchanged:true))
        let foreground = DesktopIdle(counts:[1], previous:7)
        let prior = DesktopIdle(counts:[1], previous:8)
        precondition(foreground.forResume(viewer:7, launch:nil).previous == nil)
        precondition(foreground.forResume(viewer:7, launch:prior).previous == 8)
        precondition(prior.forResume(viewer:7, launch:nil).previous == 8)
        precondition(DesktopIdle(counts:[2], previous:7).forResume(viewer:7, launch:prior).previous == nil)
        precondition(DesktopIdle(counts:[2], previous:nil).forResume(viewer:7, launch:prior).previous == nil)
        precondition(CodexSteer.isSteer("引导") && CodexSteer.isSteer("Steer"))
        precondition(!CodexSteer.isSteer("Send") && !CodexSteer.isSteer("取消"))
        var attempts = 0
        let outcome = try await withDesktopRetry { attempt in
            attempts += 1
            if attempt < 2 { throw Block(attempt == 0 ? "gui_interrupted" : "target_in_background") }
            return "submitted"
        }
        precondition(outcome == "submitted" && attempts == 3)
        for reason in ["wrong_desktop", "window_changed", "approval_pending", "gui_busy", "screen_access_required"] {
            var runs = 0
            do {
                try await withDesktopRetry { _ -> Void in runs += 1; throw Block(reason) }
                fatalError("missing terminal error")
            } catch let failure as Block {
                precondition(failure.reason == reason && runs == (reason == "gui_busy" ? 3 : 1))
            }
        }
        let text = "Check the median function.\nReport any failing tests."
        let req = Request(agent: "claude_manager",title:nil,model:"Haiku 5.5",effort:"medium",draft:text,cwd:nil)
        let native = Request(agent:"claude_desktop", title:nil, model:"Haiku 5.5", effort:"medium", draft:text, cwd:nil)
        precondition(native.claude && !native.managed && native.native && req.managed && !req.native)
        let ax = View(items:[Item(text:text,box:.zero,role:"AXTextArea"),
                             Item(text:"No folder",box:.zero,role:"AXButton"),
                             Item(text:"Haiku 5.5 Medium",box:.zero,role:"AXButton")],vision:false)
        try ax.verifyDraft(native)
        try check(try ax.matches("model","Haiku 5.5") && ax.matches("effort","medium"), "native_settings")
        fails("draft_not_verified") { try View(items:Array(ax.items.dropFirst()),vision:false).verifyDraft(native) }
        fails("workspace_not_verified") { try View(items:[ax.items[0]],vision:false).verifyDraft(native) }
        let lines = text.components(separatedBy: "\n")
        let items = [word(lines[0], y:0.35),word(lines[1],y:0.4),word("No folder", y:0.7),
                     word("Haiku 5.5",x:0.58,y:0.7),word("Medium",x:0.68,y:0.7)]
        let view = View(items:items, vision:true)
        try view.verifyDraft(req)
        // A scrolled composer only exposes the last lines. A visible fragment
        // directs the click, but can never substitute for fresh full-text evidence.
        let longText = String(repeating:"保留   空格，换行和 UI/Ul。\n", count:40) + "Check the median function."
        let longDraft = Request(agent:"claude_manager", title:nil, model:nil, effort:nil, draft:longText, cwd:nil)
        precondition(longDraft.readBackText && !native.readBackText)
        try check(try view.draftAnchor(longDraft).text == lines[0], "scrolled_anchor")
        fails("draft_marker_missing") {
            _ = try View(items:Array(items.dropFirst()), vision:true).draftAnchor(longDraft)
        }
        fails("workspace_not_verified") {
            _ = try View(items:items.filter { $0.text != "No folder" }, vision:true).draftAnchor(longDraft)
        }
        let board = NSPasteboard.withUniqueName()
        defer { board.releaseGlobally() }
        func place(_ value: String) {
            board.clearContents()
            precondition(board.setString(value, forType:.string))
        }
        place("prior copy")
        let protected = try DraftClipboard(board)
        fails("draft_copy_unavailable") { try protected.verifyAndRestore("prior copy") }
        place(longText)
        try protected.verifyAndRestore(longText)
        precondition(board.string(forType:.string) == "prior copy")
        for wrong in [String(longText.dropLast()), longText + "x", longText.replacingOccurrences(of:"UI", with:"Ul"),
                      longText.replacingOccurrences(of:"   ", with:" "), "new user copy"] {
            let original = try DraftClipboard(board)
            place(wrong)
            fails("draft_text_mismatch") { try original.verifyAndRestore(longText) }
            precondition(board.string(forType:.string) == wrong)
        }
        board.clearContents()
        board.setString("private", forType:NSPasteboard.PasteboardType("org.nspasteboard.ConcealedType"))
        fails("clipboard_busy") { _ = try DraftClipboard(board) }
        var filtered = items.filter { $0.text != "No folder" }
        filtered.append(word("No folder", x:0.01, y:0.7))
        fails("workspace_not_verified") { try View(items:filtered,vision:true).verifyDraft(req) }
        filtered.append(word("Start from scratch", x:0.3, y:0.7))
        try View(items:filtered, vision:true).verifyDraft(req)
        try check(try view.matches("model","Haiku 5.5"), "wrong_model")
        try check(try view.matches("effort","medium"), "wrong_effort")
        try check(try !view.matches("effort","low"), "wrong_effort")
        fails("draft_marker_missing") { try View(items:Array(items.dropFirst()),vision:true).verifyDraft(req) }
        fails("draft_marker_missing") { try View(items:items+[items[0]],vision:true).verifyDraft(req) }
        fails("draft_extra_text") { try View(items:items + [word("extra text",y:0.45)],vision:true).verifyDraft(req) }
        var caret = items
        caret[1] = word(lines[1] + "l",y:0.4)
        fails("draft_caret_visible") { try View(items:caret,vision:true).verifyDraft(req) }
        fails("claude_usage_limit") { try View(items:items+[word("Usage limit reached")],vision:true).safety() }
        try View(items:items+[word("Usage limit reached")],vision:true).safety(preview:true)
        fails("folder_confirmation_required") { try View(items:[word("Trust this workspace?")],vision:true).safety(preview:true) }
        fails("approval_pending") { try View(items:[word("Allow once")],vision:false).safety() }
        fails("folder_confirmation_required") { try View(items:[word("Use this folder")],vision:true).safety() }
        let warning = [word("Switch model?",x:0.37,y:0.32),
                       word("Sonnet 5.6 will re-read the whole session on your next",x:0.37,y:0.36),
                       word("message, which uses more of your usage.",x:0.37,y:0.39),
                       word("Don’t ask again",x:0.37,y:0.43),
                       word("Cancel",x:0.48,y:0.50),word("Switch model",x:0.6,y:0.50)]
        let modalView = View(items:warning, vision:true)
        try check(try CCSettings.switchButton(modalView,target:"Sonnet 5.6")?.text == "Switch model","wrong_confirmation")
        try check(try CCSettings.switchButton(view,target:"Haiku 5.5") == nil,"unexpected_confirmation")
        fails("model_confirmation_unverified") { _ = try CCSettings.switchButton(modalView,target:"Sonnet 5") }
        for incorrect in [warning+[warning.last!], warning.filter{$0.key != "cancel"},
                          warning.filter{!$0.key.contains("reread")}] {
            fails("model_confirmation_unverified") {
                _ = try CCSettings.switchButton(View(items:incorrect,vision:true),target:"Sonnet 5.6")
            }
        }
        for label in ["Haiku 5.5 Medium l","Haiku 5.5 Mediuml","Haiku 5.5 Medium v"] {
            let control = View(items:[word(label,y:0.94)],vision:true)
            try check(try control.matches("effort","Medium"),"joined_dropdown_marker")
            try check(try control.matches("model","Haiku 5.5"),"joined_dropdown_model")
        }
        let m = [word("Sonnet 5.6",y:0.3),word("Haiku 5.5",y:0.4),word("Effort Low",y:0.5),
                 word("Medium Recommended",x:0.7,y:0.3),word("High",x:0.7,y:0.4),word("Low",x:0.7,y:0.5)]
        let anchor = try view.footer()
        _ = try View(items:m,vision:true).menuChoice("effort","medium",anchor)
        _ = try View(items:m,vision:true).menuChoice("model","Sonnet 5.6",anchor)
        fails("option_not_unique_or_unavailable") { _ = try View(items:m+[m[0]],vision:true).menuChoice("model","Sonnet 5.6",anchor) }
        fails("menu_not_verified") { _ = try View(items:[m[0]],vision:true).menuChoice("model","Sonnet 5.6",anchor) }
        // New session: dropdown below the anchor, effort flyout overlaps the footer row.
        let start = [word(lines[0], y:0.35),word(lines[1], y:0.4),word("+",y:0.59),
                     word("C Start from scratch v",x:0.30,y:0.65),word("Haiku 5.5",x:0.56,y:0.65),
                     word("Medium v",x:0.66,y:0.65)]
        let fresh = View(items:start,vision:true)
        try fresh.verifyDraft(req)
        try check(try fresh.matches("effort","medium"), "dropdown_chevron")
        let origin = try fresh.footer()
        let parent = start + [word("Opus 5.6", x:0.49, y:0.72),word("Sonnet 5.6 2", x:0.49, y:0.76),
                              word("Haiku 5.5", x:0.49, y:0.80),word("Effort", x:0.49, y:0.86),
                              word("Medium", x:0.61, y:0.86)]
        let labels = try View(items:parent,vision:true).modelLabels(origin)
        try check(labels == ["Opus 5.6", "Sonnet 5.6", "Haiku 5.5"], "model_catalog")
        let history = [word("More",x:0.02,y:0.3),word("test",x:0.02,y:0.50),word("test",x:0.5,y:0.50)]
        let listed = View(items:history,vision:true)
        try check(try listed.historyRow("test")?.box.minX == 0.02,"wrong_panel")
        try check(try listed.historyRow("tes") == nil,"partial_match")
        fails("history_ambiguous") { _ = try View(items:history + [history[1]],vision:true).historyRow("test") }
        fails("sidebar_unavailable") { _ = try View(items:[history[1]],vision:true).historyRow("test") }
        let folder = View(items:history + [word("No folder >",x:0.02,y:0.4)],vision:true)
        try check(try folder.collapsedGroup("No folder") != nil,"collapsed_group")
        let bare = word("No folder",x:0.012,y:0.91)
        let last = View(items:[history[0],bare],vision:true)
        try check(try last.collapsedGroup("No folder") != nil,"missing_arrow")
        let open = View(items:[history[0],bare,word("other",x:0.012,y:0.938)],vision:true)
        try check(try open.collapsedGroup("No folder") == nil,"visible_child")
        let expanded = View(items:history + [word("No folder v",x:0.02,y:0.4)],vision:true)
        try check(try expanded.collapsedGroup("No folder") == nil,"already_expanded")
        let popup = history + [word("All",x:0.30,y:0.28),word("Code",x:0.42,y:0.28),
            word("Sessions",x:0.37,y:0.28),word("Projects",x:0.46,y:0.28),
            word("test",x:0.29,y:0.24),word("test",x:0.31,y:0.36)]
        let modal = View(items:popup,vision:true)
        guard let search = HistorySearch(modal) else { throw Block("missing_search") }
        try check(search.inputMatches(modal,"test"),"wrong_query")
        try check(!search.inputMatches(modal,"tes"),"partial_query")
        try check(try search.results(modal,title:"test")?.box.midY == popup.last!.box.midY,"wrong_result")
        let ime = View(items: Array(popup.dropLast(2)) + [word("么点",x:0.29,y:0.24),
            word("Median function with tests",x:0.31,y:0.36)],vision:true)
        try check(try search.results(ime,title:"Median function with tests") != nil,"ime_match")
        try check(try search.results(ime,title:"Median function") == nil,"partial_title")
        fails("history_ambiguous") {
            _ = try search.results(View(items:popup+[popup.last!],vision:true), title:"test")
        }
        try check(HistorySearch(listed) == nil,"false_search")
        let nav = HistoryFixture()
        let folded = View(items:[history[0],word("No folder >",x:0.02,y:0.4)],vision:true)
        nav.pages = [listed]
        let first = try await nav.restoreHistory(folded,title:"test",group:"No folder")
        try check(first == "expand" && nav.clicks == ["No folder >","test"],"wrong_expand")
        nav.clicks = []
        nav.pages = [View(items:[history[0],word("No folder v",x:0.012,y:0.91)],vision:true),listed]
        let lower = try await nav.restoreHistory(last,title:"test",group:"No folder")
        try check(lower == "expand" && nav.clicks == ["No folder","down","test"],"bottom_group")
        let top = View(items:[history[0],word("Search",x:0.03,y:0.10),word("other",x:0.03,y:0.5)],vision:true)
        nav.clicks = []
        nav.pages = [top,listed]
        let scrolled = try await nav.restoreHistory(folded,title:"test",group:nil)
        try check(scrolled == "scroll" && nav.clicks == ["up","search","down","test"],"wrong_scroll")
        nav.clicks = []
        nav.found = popup.last
        let searched = try await nav.restoreHistory(top,title:"test",group:nil)
        try check(searched == "search" && nav.clicks == ["search","test"],"wrong_search")
        nav.clicks = []
        nav.found = nil
        nav.pages = [top]
        do {
            _ = try await nav.restoreHistory(top,title:"test",group:nil)
            throw Block("missing_error")
        } catch let error as Block {
            try check(error.reason == "history_row_not_visible" && nav.clicks == ["search","down"],"unbounded_scroll")
        }
        let submenu = parent + [word("Low", x:0.79, y:0.65),word("Medium", x:0.79, y:0.68),
                                word("High", x:0.79, y:0.71),word("Extra", x:0.79, y:0.74)]
        let down = View(items:submenu,vision:true)
        _ = try down.menuChoice("openEffort","low",origin)
        _ = try down.menuChoice("model","Sonnet 5.6",origin)
        fails("option_not_unique_or_unavailable") { _ = try down.menuChoice("model","Haiku 5",origin) }
        for level in ["low","medium"] {
            try check(try down.menuChoice("effort",level,origin).box.minX == 0.79, "wrong_column")
        }
        fails("effort_menu_not_verified") {
            _ = try View(items:parent,vision:true).menuChoice("effort","medium",origin)
        }
        let checkout = "/Volumes/demo.linkora-branch"
        var created = Request(agent:"claude_manager", title:nil, model:nil, effort:nil, draft:text,
                              cwd:checkout, trustWorktree:true)
        let dialog = [word("Trust this workspace?",y:0.36),
                      word("Claude Code may read, write, or execute files in this",y:0.40),
                      word("/Volumes/demo.",y:0.46),word("linkora-branch",y:0.50),
                      word("Read our security guide for more information.",y:0.54),
                      word("Cancel",x:0.48,y:0.6),word("Trust workspace",x:0.60,y:0.6)]
        let prompt = View(items:dialog,vision:true)
        try check(try prompt.trustButton(created).key == "trustworkspace", "wrong_trust_button")
        fails("folder_confirmation_required") { try prompt.safety() }
        fails("folder_confirmation_required") {
            _ = try View(items:dialog+[dialog[6]],vision:true).trustButton(created)
        }
        for wrong in ["linkora_branch","linkora-branch...","Linkora-branch","linkora-branch other"] {
            var mismatch = dialog
            mismatch[3] = word(wrong,y:0.5)
            fails("folder_confirmation_required") { _ = try View(items:mismatch,vision:true).trustButton(created) }
        }
        var approved = items
        approved[2] = word("C demo.linkora-branch vkg Local v",y:0.7)
        try View(items:approved,vision:true).verifyDraft(created)
        approved[2] = word("• demo.linkora-branchmore v",y:0.7)
        fails("workspace_not_verified") { try View(items:approved,vision:true).verifyDraft(created) }
        created.trustWorktree = false
        fails("folder_confirmation_required") { _ = try prompt.trustButton(created) }
        created.submit = true
        try check(try prompt.trustButton(created).key == "trustworkspace", "normal_workspace")
        for (agent, path) in [("claude_manager",checkout+"-other"), ("claude_manager","/"),
                              ("claude_desktop",checkout), ("codex",checkout)] {
            let other = Request(agent:agent, title:nil, model:nil, effort:nil, draft:text, cwd:path, submit:true)
            fails("folder_confirmation_required") { _ = try prompt.trustButton(other) }
        }
        for i in [0,1,4,5,6] {
            var incomplete = dialog
            incomplete.remove(at:i)
            fails("folder_confirmation_required") { _ = try View(items:incomplete,vision:true).trustButton(created) }
        }
        created.operation = "history"
        fails("folder_confirmation_required") { _ = try prompt.trustButton(created) }
        print("Synthetic checks OK")
        let result = try recognize(image(text))
        let rendered = View(items:result, vision:true)
        print(result.map { $0.text })
        try rendered.verifyDraft(req)
        try check(try rendered.matches("model","Haiku 5.5"), "ocr_model_check")
        try check(try rendered.matches("effort","medium"), "ocr_effort_check")
        print("In-memory Vision fixture OK")
    }
}
