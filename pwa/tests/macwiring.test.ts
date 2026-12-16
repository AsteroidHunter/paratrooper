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

  it("the window's focus and blur are listened to only in the Mac app", () => {
    const at = main.indexOf('if (MAC) {\n  window.addEventListener("focus"');
    expect(at).toBeGreaterThan(-1);
    const block = main.slice(at, main.indexOf("\n}\n", at));
    expect(block).toContain("windowFocused = true;");
    expect(block).toContain("macAlerts?.looked();");
    expect(block).toContain("windowFocused = false;");
    expect(block).toContain("sendPresence(AWAY_FRAME)");
    expect(main.match(/addEventListener\("focus"/g)).toHaveLength(1);
    expect(main.match(/addEventListener\("blur"/g)).toHaveLength(1);
  });

  it("the tick's sleep check runs only in the Mac app", () => {
    const body = fnBody("keepAliveTick");
    expect(body).toContain("if (MAC && slept(gap, KEEPALIVE_MS)) {");
    expect(body).toMatch(/reason: "slept"/);
  });
});
