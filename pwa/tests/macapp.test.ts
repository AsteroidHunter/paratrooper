// Pins for the Mac app's pure decisions (src/macapp.ts). The page's wiring of
// them is pinned in macwiring.test.ts, and the bridge itself is the Mac shell's.
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it, vi } from "vitest";
import {
  KEEP_FRAME,
  LOOK_FRAME,
  TYPING_FRAME,
  TYPING_WAKE_MS,
  createMacAlerts,
  filesFromTransfer,
  focusChange,
  keepAliveLive,
  lookingNow,
  macBridge,
  optionReturnBreaks,
  photosOnly,
  presenceFrame,
  returnSends,
  slept,
  typingWakeDue,
} from "../src/macapp";

const bridge = () => ({ version: "1", notify: vi.fn(), setBadge: vi.fn() });

describe("macBridge", () => {
  it("returns the bridge when it has a version and both calls", () => {
    const b = bridge();
    expect(macBridge({ paratrooperMac: b })).toBe(b);
  });

  it("refuses a window with no bridge, null and undefined", () => {
    expect(macBridge({})).toBeNull();
    expect(macBridge(null)).toBeNull();
    expect(macBridge(undefined)).toBeNull();
    expect(macBridge({ paratrooperMac: null })).toBeNull();
  });

  it("refuses a missing field or a field that is not a function", () => {
    expect(macBridge({ paratrooperMac: { notify() {}, setBadge() {} } })).toBeNull();
    expect(macBridge({ paratrooperMac: { version: 1, notify() {}, setBadge() {} } })).toBeNull();
    expect(macBridge({ paratrooperMac: { version: "1", setBadge() {} } })).toBeNull();
    expect(macBridge({ paratrooperMac: { version: "1", notify: "x", setBadge() {} } })).toBeNull();
    expect(macBridge({ paratrooperMac: { version: "1", notify() {} } })).toBeNull();
  });
});

describe("looking", () => {
  it("is just being visible on the phone, whatever focus says", () => {
    for (const visible of [true, false]) {
      for (const focused of [true, false]) {
        expect(lookingNow(visible, false, focused)).toBe(visible);
      }
    }
  });

  it("needs the window in front on the Mac", () => {
    expect(lookingNow(true, true, true)).toBe(true);
    expect(lookingNow(true, true, false)).toBe(false);
    expect(lookingNow(false, true, true)).toBe(false);
    expect(lookingNow(false, true, false)).toBe(false);
  });
});

describe("the window's focus after a hidden launch", () => {
  it("names a change only when the page's flag and the web view disagree", () => {
    expect(focusChange(false, false)).toBeNull();
    expect(focusChange(true, true)).toBeNull();
    expect(focusChange(false, true)).toBe("gained");
    expect(focusChange(true, false)).toBe("lost");
  });

  it("a page loaded while the window was hidden is looking once the window is shown, with no event", () => {
    // loaded hidden: the web view has no focus, so the flag starts false
    let held = false;
    expect(lookingNow(false, true, held)).toBe(false);
    // the window is shown and in front; no focus event reaches the page, but
    // the next reading of the web view says so and the flag catches up
    const change = focusChange(held, true);
    expect(change).toBe("gained");
    held = change === "gained" ? true : held;
    expect(lookingNow(true, true, held)).toBe(true);
    // and in front again later: nothing to do
    expect(focusChange(held, true)).toBeNull();
  });

  it("another app coming forward after that is seen the same way", () => {
    expect(focusChange(true, false)).toBe("lost");
    expect(lookingNow(true, true, false)).toBe(false);
  });
});

describe("the keep-alive", () => {
  it("runs while visible on the phone and stops when hidden", () => {
    expect(keepAliveLive(true, false)).toBe(true);
    expect(keepAliveLive(false, false)).toBe(false);
  });

  it("keeps running on the Mac with the window closed", () => {
    expect(keepAliveLive(true, true)).toBe(true);
    expect(keepAliveLive(false, true)).toBe(true);
  });

  it("says the ping while looking and the keep byte otherwise", () => {
    expect(presenceFrame(true, "p")).toBe("p");
    expect(presenceFrame(false, "p")).toBe(KEEP_FRAME);
  });

  it("finds a sleep as more than two intervals between ticks", () => {
    expect(slept(25000, 25000)).toBe(false);
    expect(slept(50000, 25000)).toBe(false);
    expect(slept(50001, 25000)).toBe(true);
  });

  it("spells the keep byte the way the server does", () => {
    const app = readFileSync(
      join(dirname(fileURLToPath(import.meta.url)), "../../src/paratrooper/web/app.py"),
      "utf8",
    );
    expect(app).toContain(`PRESENCE_KEEP = "${KEEP_FRAME}"`);
    expect(app).toContain(`PRESENCE_LOOK = "${LOOK_FRAME}"`);
    expect(app).toContain(`PRESENCE_TYPING = "${TYPING_FRAME}"`);
  });

  it("sends the typing signal once per minute window", () => {
    expect(typingWakeDue(5000, null)).toBe(true);
    expect(typingWakeDue(5000 + TYPING_WAKE_MS - 1, 5000)).toBe(false);
    expect(typingWakeDue(5000 + TYPING_WAKE_MS, 5000)).toBe(true);
  });
});

describe("alerts", () => {
  it("rings and counts up for each reply", () => {
    const b = bridge();
    const alerts = createMacAlerts(b);
    alerts.arrived("one");
    alerts.arrived("two");
    expect(b.notify.mock.calls).toEqual([["one"], ["two"]]);
    expect(b.setBadge.mock.calls).toEqual([[1], [2]]);
  });

  it("clears the count once when looked at, and says nothing when there is none", () => {
    const b = bridge();
    const alerts = createMacAlerts(b);
    alerts.looked();
    expect(b.setBadge).not.toHaveBeenCalled();
    alerts.arrived("x");
    alerts.looked();
    alerts.looked();
    expect(b.setBadge.mock.calls).toEqual([[1], [0]]);
  });

  it("resets unconditionally", () => {
    const b = bridge();
    const alerts = createMacAlerts(b);
    alerts.reset();
    alerts.arrived("x");
    alerts.reset();
    expect(b.setBadge.mock.calls).toEqual([[0], [1], [0]]);
    alerts.arrived("y");
    expect(b.setBadge).toHaveBeenLastCalledWith(1);
  });
});

describe("Return sends", () => {
  const key = (over: Partial<Parameters<typeof returnSends>[0]> = {}) => ({
    key: "Enter",
    shiftKey: false,
    altKey: false,
    metaKey: false,
    ctrlKey: false,
    isComposing: false,
    keyCode: 13,
    ...over,
  });

  it("sends on a plain Return", () => {
    expect(returnSends(key())).toBe(true);
  });

  it("adds a line instead on Shift, Option, Command or Control", () => {
    for (const mod of ["shiftKey", "altKey", "metaKey", "ctrlKey"] as const) {
      expect(returnSends(key({ [mod]: true }))).toBe(false);
    }
  });

  it("leaves a Return that is still composing to the input method or dictation", () => {
    expect(returnSends(key({ isComposing: true }))).toBe(false);
    expect(returnSends(key({ keyCode: 229 }))).toBe(false);
  });

  it("ignores every other key", () => {
    expect(returnSends(key({ key: "a" }))).toBe(false);
  });

  it("breaks a line only on Option+Return, and not while composing", () => {
    expect(optionReturnBreaks(key({ altKey: true }))).toBe(true);
    expect(optionReturnBreaks(key())).toBe(false);
    expect(optionReturnBreaks(key({ altKey: true, shiftKey: true }))).toBe(false);
    expect(optionReturnBreaks(key({ altKey: true, metaKey: true }))).toBe(false);
    expect(optionReturnBreaks(key({ altKey: true, isComposing: true }))).toBe(false);
    expect(optionReturnBreaks(key({ altKey: true, keyCode: 229 }))).toBe(false);
    expect(optionReturnBreaks(key({ altKey: true, key: "a" }))).toBe(false);
  });
});

describe("photos only", () => {
  const f = (name: string, type: string) => new File(["x"], name, { type });

  it("keeps image types and drops the rest", () => {
    const keep = f("a.png", "image/png");
    expect(photosOnly([keep, f("a.txt", "text/plain"), f("a.pdf", "application/pdf")])).toEqual([
      keep,
    ]);
  });

  it("judges a file with no type by its name, whatever the case", () => {
    for (const name of ["a.jpg", "a.JPEG", "a.png", "a.gif", "a.webp", "a.HEIC", "a.heif"]) {
      expect(photosOnly([f(name, "")])).toHaveLength(1);
    }
    for (const name of ["a.txt", "a.mov", "png", "a.png.exe"]) {
      expect(photosOnly([f(name, "")])).toHaveLength(0);
    }
  });

  it("trusts a type over a name", () => {
    expect(photosOnly([f("photo.png", "text/plain")])).toHaveLength(0);
  });

  it("reads the files off a transfer, or none", () => {
    expect(filesFromTransfer(null)).toEqual([]);
    const a = f("a.png", "image/png");
    expect(filesFromTransfer({ files: [a] } as unknown as DataTransfer)).toEqual([a]);
  });
});
