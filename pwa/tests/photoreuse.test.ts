// Pins for photoreuse.ts and its main.ts wiring: a Try Again sends a
// still-stored photo's key again instead of uploading it a second time (a
// photo can be up to 25 MB, and the failed send already paid for it once).
import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";
import { REUSE_MARGIN_MS, reusableKey, stagedUntil } from "../src/photoreuse";

const main = readFileSync(new URL("../src/main.ts", import.meta.url), "utf8");

function fn(name: string): string {
  const start = main.search(new RegExp(`\\n(?:async )?function ${name}\\(`));
  expect(start, `${name} not found`).toBeGreaterThan(-1);
  const end = main.indexOf("\n}\n", start);
  return main.slice(start, end + 2);
}

describe("a photo already stored is sent again by its key", () => {
  const t0 = 1_700_000_000_000;

  it("is reused until the store's expiry, less the margin for the worker", () => {
    const until = stagedUntil(t0, 3600);
    expect(until).toBe(t0 + 3600 * 1000 - REUSE_MARGIN_MS);
    const staged = { key: "1700000000-abc.jpg", until: until! };
    expect(reusableKey(staged, t0)).toBe("1700000000-abc.jpg");
    expect(reusableKey(staged, until! - 1)).toBe("1700000000-abc.jpg");
    expect(reusableKey(staged, until!)).toBeNull();
    expect(reusableKey(staged, until! + 60_000)).toBeNull();
  });

  it("is never reused without a usable expiry from the server", () => {
    for (const bad of [undefined, null, "3600", 0, -5, Number.NaN, Number.POSITIVE_INFINITY]) {
      expect(stagedUntil(t0, bad)).toBeNull();
    }
    // an expiry shorter than the margin leaves no safe time to reuse it in
    expect(stagedUntil(t0, REUSE_MARGIN_MS / 1000)).toBeNull();
    expect(reusableKey(undefined, t0)).toBeNull();
    expect(reusableKey({ key: "", until: t0 + 1 }, t0)).toBeNull();
  });
});

describe("main.ts wires it", () => {
  it("a send reuses a stored key before it builds a form or uploads anything", () => {
    const transmit = fn("transmit");
    const reuse = transmit.indexOf("reusableKey(stagedUploads.get(file), Date.now())");
    expect(reuse).toBeGreaterThan(-1);
    expect(reuse).toBeLessThan(transmit.indexOf("new FormData()"));
    expect(reuse).toBeLessThan(transmit.indexOf('fetch("/api/upload"'));
    expect(transmit).toMatch(/if \(reused\) \{\s*keys\.push\(reused\);[^\n]*\n\s*continue;/);
  });

  it("an accepted upload is remembered with the store's expiry, timed from before the request", () => {
    const transmit = fn("transmit");
    const started = transmit.indexOf("const uploadedAt = Date.now();");
    expect(started).toBeGreaterThan(-1);
    expect(started).toBeLessThan(transmit.indexOf('fetch("/api/upload"'));
    expect(transmit).toContain("const until = stagedUntil(uploadedAt, staged.expires_in);");
    expect(transmit).toContain(
      "if (until !== null) stagedUploads.set(file, { key: staged.inbox_key, until });",
    );
  });

  it("a failed send keeps its keys on disk, and a reopened one gets them back", () => {
    const persist = fn("persistFailed");
    expect(persist).toContain("const staged = stagedUploads.get(f);");
    expect(persist).toContain("...(staged ? { key: staged.key, until: staged.until } : {}),");
    const restore = fn("restoreOutbox");
    expect(restore).toContain(
      'if (f.key && typeof f.until === "number") stagedUploads.set(file, { key: f.key, until: f.until });',
    );
  });

  it("the picker still takes every photo that was picked", () => {
    expect(main).toContain("const picked = Array.from(el?.files ?? []);");
    expect(main).toContain("takePicks(MAC ? photosOnly(picked) : picked);");
  });
});
