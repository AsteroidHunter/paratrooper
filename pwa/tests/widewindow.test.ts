// Pins for the wide-window rules (styles.css, photobox.ts, main.ts).
//
// A Mac window can be any width, and nothing in the stylesheet changed with
// width: a reply bubble stretched to three quarters of the window, and photos
// followed. The fix is gated on the input, not a size: `(hover: hover) and
// (pointer: fine)` is something an iPhone never matches in any orientation, so
// the phone keeps every number it has. These pins keep the rules to that one
// block and keep the photo's reserved seat equal to the box it renders in.
// styles.css and main.ts are read as text (main.ts cannot load under node).
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

const here = dirname(fileURLToPath(import.meta.url));
const read = (name: string) => readFileSync(join(here, "..", "src", name), "utf8");
const css = read("styles.css");
const photobox = read("photobox.ts");
const main = read("main.ts");

const GATE = "@media (hover: hover) and (pointer: fine) {";

function gateBlock(): string {
  const at = css.indexOf(GATE);
  expect(at).toBeGreaterThan(-1);
  return css.slice(at, css.indexOf("\n}\n", at));
}

describe("the wide-window gate", () => {
  it("is one block, holding exactly three rules", () => {
    expect(css.split(GATE)).toHaveLength(2);
    const body = gateBlock().slice(GATE.length);
    const rules = body.split("\n").filter((l) => l.trim() !== "");
    expect(rules).toEqual([
      "  .thread { --shot-cap: 20em; }",
      "  .msg { max-width: min(75%, 32em); }",
      "  .msg.shot { max-width: min(75%, var(--shot-cap)); }",
    ]);
  });

  it("is the only place the stylesheet tests an input, and no media query tests a width", () => {
    const queries = [...css.matchAll(/@media[^{]*\{/g)].map((m) => m[0]);
    for (const q of queries) expect(q).not.toMatch(/width|height/);
    expect(css.match(/\(pointer: fine\)/g)).toHaveLength(1);
  });

  it("registers the photo cap as a length that starts at 0px", () => {
    expect(css).toMatch(
      /@property --shot-cap \{\s*syntax: "<length>";\s*inherits: true;\s*initial-value: 0px;\s*\}/,
    );
  });

  it("comes after the rules it narrows", () => {
    const gate = css.indexOf(GATE);
    expect(css.indexOf("\n.msg {")).toBeLessThan(gate);
    expect(css.indexOf("\n.msg.shot img {")).toBeLessThan(gate);
  });
});

describe("the photo's seat follows the cap", () => {
  it("photoBox takes the cap and keeps the smaller of the two", () => {
    expect(photobox).toContain("capPx = 0");
    expect(photobox).toContain("if (capPx > 0) cap = Math.min(cap, capPx);");
  });

  it("main.ts reads the cap back in pixels only when the stylesheet gave one", () => {
    expect(main).toContain('getPropertyValue("--shot-cap")');
    expect(main).toContain('value.endsWith("px")');
  });

  it("main.ts passes it to photoBox", () => {
    expect(main).toContain("photoBox(nat[0], nat[1], rowW, shotCap())");
  });
});
