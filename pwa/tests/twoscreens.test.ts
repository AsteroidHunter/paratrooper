// Pins for two screens on one conversation (wired in main.ts, served by
// /api/send and /ws in src/paratrooper/web/app.py).
//
// Before this, a message sent from one device was stored and answered to the
// sender alone; the job marker that followed went to every socket, so another
// open screen moved its catch-up mark past a message it never received. Now
// each page load names itself, and the server sends a send to every other
// screen that did.
//
// main.ts boots a real shell at import time and cannot load under node, so the
// wiring is pinned by reading its source, the way resume.test.ts does.
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

const here = dirname(fileURLToPath(import.meta.url));
const main = readFileSync(join(here, "..", "src", "main.ts"), "utf8");

describe("each screen names itself", () => {
  it("makes one client id per page load, from newId", () => {
    const declared = main.match(/^const CLIENT_ID = /gm) ?? [];
    expect(declared).toHaveLength(1);
    expect(main).toContain("const CLIENT_ID = newId();");
  });

  it("sends the id on the socket address", () => {
    expect(main).toContain("&client=${CLIENT_ID}");
    expect(main).toMatch(/\/ws\?token=.*&thread=\$\{THREAD_ID\}&client=\$\{CLIENT_ID\}&since=/);
  });

  it("sends the id on every send", () => {
    const send = main.slice(main.indexOf('fetch("/api/send"'));
    expect(send.slice(0, 1500)).toContain("client_id: CLIENT_ID,");
  });
});

describe("a frame that comes twice renders once", () => {
  it("keeps applyEvent idempotent by seq", () => {
    const apply = main.slice(main.indexOf("function applyEvent(m: ServerMsg)"));
    const head = apply.slice(0, 400);
    expect(head).toContain("if (store.has(seq))");
  });
});
