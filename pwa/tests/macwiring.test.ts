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
