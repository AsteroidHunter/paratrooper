// Pins for the Mac app's pure decisions (src/macapp.ts). The page's wiring of
// them is pinned in macwiring.test.ts, and the bridge itself is the Mac shell's.
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it, vi } from "vitest";
import {
  KEEP_FRAME,
  createMacAlerts,
  keepAliveLive,
  lookingNow,
  macBridge,
  presenceFrame,
  slept,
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
