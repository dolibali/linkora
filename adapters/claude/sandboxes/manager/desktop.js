// macOS Accessibility. Match the account's own Desktop button, never click by position.
ObjC.import("Cocoa");
ObjC.import("ApplicationServices");

function attr(x, key) {
    const out = Ref();
    return $.AXUIElementCopyAttributeValue(x, $(key), out) === 0
        ? ObjC.castRefToObject(out[0]) : null;
}

function label(x, key) {
    const v = attr(x, key);
    return v ? String(ObjC.unwrap(v)) : "";
}

function run(args) {
    if (!$.AXIsProcessTrusted()) return "accessibility_required";
    const deadline = Date.now() + 5500;
    while (true) {
        const result = tryOpen(args);
        // The sandbox may be running before the Manager renders the button.
        // Never repeat an attempted AXPress, including on an uncertain result.
        if (args[0] !== "open" || !["desktop_button_pending", "desktop_button_disabled"].includes(result)
            || Date.now() >= deadline) return result === "desktop_button_pending" ? "desktop_button_unavailable" : result;
        delay(0.35);
    }
}

function tryOpen(args) {
    const apps = $.NSWorkspace.sharedWorkspace.runningApplications;
    const candidates = [];
    const executable = args[1], name = args[2];
    if (!executable || !name) return "desktop_button_unavailable";
    const labels = ["打开 " + name + " 的桌面版", "Open Desktop for " + name, "Open " + name + "'s Desktop"];
    let scanned = 0;
    function visit(x, depth) {
        if (++scanned > 1200 || depth > 25) return;
        if (label(x, "AXRole") === "AXButton" &&
            ["AXTitle", "AXDescription", "AXHelp"].some(k => labels.includes(label(x, k)))) {
            candidates.push(x);
        }
        const children = attr(x, "AXChildren");
        if (children) for (let i = 0; i < children.count; ++i) visit(children.objectAtIndex(i), depth + 1);
    }
    for (let i = 0; i < apps.count; ++i) {
        const a = apps.objectAtIndex(i);
        if (ObjC.unwrap(a.executableURL.path) !== executable) continue;
        if (a.active && args[0] === "open") return "manager_in_use";
        const windows = attr($.AXUIElementCreateApplication(a.processIdentifier), "AXWindows");
        if (windows) for (let j = 0; j < windows.count; ++j) visit(windows.objectAtIndex(j), 0);
    }
    if (scanned > 1200 || candidates.length > 1) return "desktop_button_unavailable";
    if (!candidates.length) return "desktop_button_pending";
    if (args[0] !== "open") return "ready";
    const target = candidates[0];
    if (label(target, "AXEnabled") !== "true") return "desktop_button_disabled";
    return $.AXUIElementPerformAction(target, $("AXPress")) === 0 ? "requested" : "desktop_open_failed";
}
