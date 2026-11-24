// Pins for the compose box's grey hint (src/composehint.ts and its wiring in
// main.ts renderChat): the nine dispatch prompts, word for word, one picked at random each
// time the chat opens, and never the one this device showed the time before.
import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";
import { COMPOSE_HINT_KEY, COMPOSE_HINTS, pickComposeHint } from "../src/composehint";

const main = readFileSync(new URL("../src/main.ts", import.meta.url), "utf8");
const renderChat = /function renderChat\(\)[\s\S]*?\n\}/.exec(main)?.[0] ?? "";

/** A seeded stand-in for Math.random, so a long run is the same run every time. */
function seeded(seed: number): () => number {
  let state = seed >>> 0;
  return () => {
    state = (state * 1664525 + 1013904223) >>> 0;
    return state / 2 ** 32;
  };
}

describe("the hints are the nine dispatch prompts, exactly", () => {
  it("in their order and their characters", () => {
    expect(COMPOSE_HINTS).toEqual([
      "Dispatch for HQ?",
      "Wire your orders …",
      "Carrier pigeon inbound …",
      "Balloon's up …",
      "Over the top …",
      "Sortie at dawn …",
      "From the trenches …",
      "Drop from the biplane …",
      "Signal the aerodrome …",
    ]);
    expect(COMPOSE_HINTS).toHaveLength(9);
    expect(new Set(COMPOSE_HINTS).size).toBe(COMPOSE_HINTS.length);
    // the one that named the board went with the split
    for (const line of COMPOSE_HINTS) expect(line.toLowerCase()).not.toContain("board");
  });

  it("every trailing ellipsis is one character after an ordinary space", () => {
    for (const hint of COMPOSE_HINTS) {
      expect(hint).not.toContain("...");
      if (hint.includes("…")) expect(hint.endsWith(" …")).toBe(true);
    }
  });
});

describe("the draw", () => {
  it("can land on any hint, from a fresh device", () => {
    const seen = new Set<string>();
    const random = seeded(7);
    for (let i = 0; i < 2000; i++) seen.add(pickComposeHint(null, random));
    expect([...seen].sort()).toEqual([...COMPOSE_HINTS].sort());
  });

  it("the edges of Math.random's range stay inside the list", () => {
    expect(pickComposeHint(null, () => 0)).toBe(COMPOSE_HINTS[0]);
    expect(pickComposeHint(null, () => 0.9999999999)).toBe(COMPOSE_HINTS[COMPOSE_HINTS.length - 1]);
  });

  it("two consecutive picks never match", () => {
    for (const seed of [1, 2, 3, 42, 2026]) {
      const random = seeded(seed);
      let last: string | null = null;
      for (let i = 0; i < 1000; i++) {
        const next = pickComposeHint(last, random);
        expect(next).not.toBe(last);
        expect(COMPOSE_HINTS).toContain(next);
        last = next;
      }
    }
    // including when the draw would have landed on the last one
    for (const last of COMPOSE_HINTS) {
      for (const r of [0, 0.25, 0.5, 0.75, 0.9999999999]) {
        expect(pickComposeHint(last, () => r)).not.toBe(last);
      }
    }
  });

  it("a remembered hint no longer in the list leaves the whole list in the draw", () => {
    const seen = new Set<string>();
    const random = seeded(11);
    for (let i = 0; i < 2000; i++) seen.add(pickComposeHint("Message Paratrooper", random));
    expect(seen.size).toBe(COMPOSE_HINTS.length);
  });

  it("a list of one still answers", () => {
    expect(pickComposeHint("only", Math.random, ["only"])).toBe("only");
  });
});

describe("the chat asks for one each time it opens", () => {
  it("draws against this device's last hint, keeps the new one, and shows it", () => {
    expect(renderChat).toContain("pickComposeHint(localStorage.getItem(COMPOSE_HINT_KEY))");
    expect(renderChat).toContain("localStorage.setItem(COMPOSE_HINT_KEY, hint)");
    expect(renderChat).toContain("textEl.placeholder = hint");
    expect(COMPOSE_HINT_KEY).toBe("paratrooper_compose_hint");
  });

  it("the box's markup carries no hint of its own", () => {
    expect(renderChat).toContain('<textarea id="text" rows="1" data-owned-focus></textarea>');
    expect(main).not.toMatch(/placeholder="\$\{/);
    expect(main).not.toContain("PROMPTS");
  });
});

describe("the send button has a name", () => {
  it("a screen reader says Send, not the arrow", () => {
    expect(renderChat).toContain(
      '<button type="submit" id="sendbtn" class="send" aria-label="Send">↑</button>',
    );
  });
});
