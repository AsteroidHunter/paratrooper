// Pins for how main.ts wires the Mac app's behaviours (src/macapp.ts holds the
// decisions). main.ts boots a real shell at import time and cannot load under
// node, so the wiring is pinned by reading its source, the way resume.test.ts
// and installsteps.test.ts do. Every Mac behaviour is gated on the bridge, so
// the phone's code path stays what it was.
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

const here = dirname(fileURLToPath(import.meta.url));
const main = readFileSync(join(here, "..", "src", "main.ts"), "utf8");
const splash = readFileSync(join(here, "..", "src", "splash.ts"), "utf8");

describe("the bridge", () => {
  it("is read once from the window, at load", () => {
    expect(main.match(/^const MAC = macBridge\(window\);/gm)).toHaveLength(1);
  });
});

describe("sign-in", () => {
  it("the Mac app gets the password card, not the iPhone steps", () => {
    expect(main).toContain("if (isInstalledWindow(navigator) || MAC) {");
  });

  it("isInstalledWindow still has exactly one definition and is not widened", () => {
    expect(splash.match(/export function isInstalledWindow/g)).toHaveLength(1);
    expect(splash).not.toContain("paratrooperMac");
  });
});

function fnBody(name: string): string {
  const at = main.indexOf(`function ${name}(`);
  expect(at).toBeGreaterThan(-1);
  return main.slice(at, main.indexOf("\n}\n", at));
}

describe("looking and the keep-alive", () => {
  it("looking is the decision's, from the page, the bridge and the window's focus", () => {
    expect(fnBody("looking")).toContain("lookingNow(pageVisible(), MAC !== null, windowFocused)");
  });

  it("a fresh socket says it is looking only when it is", () => {
    const at = main.indexOf("ws.onopen = () => {");
    expect(main.slice(at, main.indexOf("\n  };", at))).toContain(
      "if (looking()) sendPresence(KEEPALIVE_FRAME)",
    );
  });

  it("the Mac says its look with the frame that wakes nothing, the phone keeps the ping", () => {
    expect(fnBody("onTheWire")).toContain("MAC && frame === KEEPALIVE_FRAME ? LOOK_FRAME : frame");
    expect(fnBody("sendPresence")).toContain("ws.send(onTheWire(frame))");
    expect(fnBody("keepAliveTick")).toContain(
      "ws?.send(onTheWire(presenceFrame(looking(), KEEPALIVE_FRAME)))",
    );
  });

  it("typing asks for the wake only in the Mac app, off the box's input event", () => {
    const body = fnBody("macTypingWake");
    expect(body).toContain("if (!MAC) return;");
    expect(body).toContain("typingWakeDue(now, lastTypingWakeAt)");
    expect(body).toContain("sendPresence(TYPING_FRAME)");
    const at = main.indexOf('textEl.addEventListener("input", () => {');
    expect(main.slice(at, main.indexOf("\n  });", at))).toContain("macTypingWake();");
  });

  it("the window's focus and blur are listened to only in the Mac app", () => {
    const at = main.indexOf('if (MAC) {\n  // Photos go into the tray');
    expect(at).toBeGreaterThan(-1);
    const block = main.slice(at, main.indexOf("\n}\n", at));
    expect(block).toContain('window.addEventListener("focus"');
    expect(block).toContain('addEventListener("focus", windowGainedFocus)');
    expect(block).toContain('addEventListener("blur", windowLostFocus)');
    expect(block).toContain('addEventListener("pageshow", syncWindowFocus)');
    expect(fnBody("windowGainedFocus")).toContain("windowFocused = true;");
    expect(fnBody("windowGainedFocus")).toContain("macAlerts?.looked();");
    expect(fnBody("windowLostFocus")).toContain("windowFocused = false;");
    expect(fnBody("windowLostFocus")).toContain("sendPresence(AWAY_FRAME)");
    expect(main.match(/addEventListener\("focus"/g)).toHaveLength(1);
    expect(main.match(/addEventListener\("blur"/g)).toHaveLength(1);
  });

  it("the flag is re-read from the web view when the window is shown, the app activates, a reply lands and each tick", () => {
    const sync = fnBody("syncWindowFocus");
    expect(sync).toContain("if (!MAC) return;");
    expect(sync).toContain("focusChange(windowFocused, document.hasFocus())");
    // the visibility handler, the notify frame and the keep-alive tick all re-read it first
    const vis = main.indexOf('document.addEventListener("visibilitychange"');
    expect(main.slice(vis, main.indexOf("clearBadge();", vis))).toContain("syncWindowFocus();");
    const note = main.indexOf('if (m.kind === "notify") {');
    expect(main.slice(note, main.indexOf("return;", note))).toMatch(
      /syncWindowFocus\(\);[^\n]*\n\s*if \(macAlerts && !looking\(\)/,
    );
    expect(fnBody("keepAliveTick")).toContain("syncWindowFocus();");
  });

  it("the tick's sleep check runs only in the Mac app", () => {
    const body = fnBody("keepAliveTick");
    expect(body).toContain("if (MAC && slept(gap, KEEPALIVE_MS)) {");
    expect(body).toMatch(/reason: "slept"/);
  });
});

describe("banners and the badge", () => {
  it("the alerts exist only with a bridge", () => {
    expect(main).toContain("const macAlerts = MAC ? createMacAlerts(MAC) : null;");
  });

  it("a notify frame rings only the Mac app, only when nobody is looking, and is never stored", () => {
    const at = main.indexOf('if (m.kind === "notify") {');
    expect(at).toBeGreaterThan(-1);
    const block = main.slice(at, main.indexOf("return;", at));
    expect(block).toContain('macAlerts && !looking() && typeof m.text === "string"');
    expect(block).toContain("macAlerts.arrived(m.text)");
    // inside the branch for frames with no seq, before the typing line
    const seqGate = main.lastIndexOf("if (!m.seq) {", at);
    expect(seqGate).toBeGreaterThan(-1);
    expect(main.indexOf('if (m.kind === "typing") showTyping()', at)).toBeGreaterThan(at);
  });

  it("signing out clears the count", () => {
    expect(fnBody("leaveChat")).toContain("macAlerts?.reset();");
  });

  it("web push is switched off in the Mac app", () => {
    expect(main).toContain("supported: () => !MAC && pushApisSupported(reg),");
  });
});

describe("Mac keys", () => {
  it("Return sends through the form, only in the Mac app", () => {
    const at = main.indexOf("if (MAC) {\n    textEl.addEventListener(\"keydown\"");
    expect(at).toBeGreaterThan(-1);
    const block = main.slice(at, main.indexOf("\n  }\n", at));
    expect(block).toContain("if (optionReturnBreaks(e)) {");
    expect(block).toContain('textEl.setRangeText("\\n"');
    expect(block).toContain("if (!returnSends(e)) return;");
    expect(block).toContain("e.preventDefault();");
    expect(block).toContain("requestSubmit()");
    expect(main.match(/textEl\.addEventListener\("keydown"/g)).toHaveLength(1);
  });
});

describe("photos from the picker, paste and drop", () => {
  it("one function puts files in the tray, and the picker goes through it", () => {
    expect(main.match(/^function takePicks\(/gm)).toHaveLength(1);
    expect(fnBody("takePicks")).toContain("pendingFiles.push(...files);");
    expect(main).toContain("takePicks(MAC ? photosOnly(picked) : picked);");
  });

  it("paste and drop are taken only in the Mac app, and only photos", () => {
    const at = main.indexOf("if (MAC) {\n  // Photos go into the tray");
    expect(at).toBeGreaterThan(-1);
    const block = main.slice(at, main.indexOf('window.addEventListener("focus"', at));
    expect(block).toContain('document.addEventListener("paste"');
    expect(block).toContain('document.addEventListener("dragover"');
    expect(block).toContain('document.addEventListener("drop"');
    expect(block).toContain("takePicks(photos)");
    expect(block).toContain("takePicks(photosOnly(filesFromTransfer(e.dataTransfer)))");
    expect(main.match(/addEventListener\("paste"/g)).toHaveLength(1);
    expect(main.match(/addEventListener\("drop"/g)).toHaveLength(1);
  });
});
