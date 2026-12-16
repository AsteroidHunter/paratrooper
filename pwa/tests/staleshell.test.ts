// A stale shell must correct itself on every screen, on the first open.
//
// The worker paints the cached shell (index.html: its meta, its bundle) first,
// and the version check that corrects it ran only from ws.onopen, so the gate
// and the sign-in card, which have no socket, kept a stale shell for the whole
// open. The check now runs at boot on every face (pinned below, on the
// module's last lines) and when the gate comes back on screen. The server sends
// no Cache-Control, so health is never cached and the new page is fetched past
// the browser's cache, which could otherwise hand back the old one.
//
// main.ts cannot load under node, so its blocks are cut out by name and run in
// a VM over stand-ins, the way profile.test.ts does it.
import { readFileSync } from "node:fs";
import { runInNewContext } from "node:vm";
import { beforeAll, describe, expect, it } from "vitest";
import { transformWithEsbuild } from "vite";

const main = readFileSync(new URL("../src/main.ts", import.meta.url), "utf8");

function sourceBetween(start: string, end: string): string {
  const at = main.indexOf(start);
  const until = main.indexOf(end, at + start.length);
  expect(at, `missing ${start}`).toBeGreaterThanOrEqual(0);
  expect(until, `missing ${end}`).toBeGreaterThan(at);
  return main.slice(at, until);
}

const flush = async (): Promise<void> => {
  for (let i = 0; i < 20; i++) await Promise.resolve();
};

let updateBlock = "";
let resumeBlock = "";

beforeAll(async () => {
  const ts = async (code: string, name: string) =>
    (await transformWithEsbuild(code, name, { loader: "ts" })).code;
  updateBlock = await ts(
    sourceBetween("const REFRESHED_KEY", "// The socket never announces"),
    "update.ts",
  );
  resumeBlock = await ts(
    sourceBetween("function resumeVisible(): void {", "function resumeHidden("),
    "resume.ts",
  );
});

// --- the page's update check ---------------------------------------------------

/** One open of a page built at `built`, against a server answering `server`. */
function page(built: string, server: string | "offline", session = new Map<string, string>()) {
  const steps: string[] = [];
  const fetched: Array<{ url: string; init: unknown }> = [];
  const overlays: unknown[] = [];
  const cacheNames = ["paratrooper-shell-v4", "playground-x"];
  const caches = {
    keys: async () => [...cacheNames],
    delete: async (name: string) => {
      steps.push(`delete ${name}`);
      return true;
    },
  };
  const context: Record<string, unknown> = {
    __BUILT_AT__: "built",
    __SERVER_VERSION__: built,
    profile: null,
    adoptProfile: () => {},
    console: { log: () => {} },
    sessionStorage: {
      getItem: (key: string) => session.get(key) ?? null,
      setItem: (key: string, value: string) => void session.set(key, value),
    },
    document: {
      getElementById: (id: string) => (id === "updating" && overlays.length ? {} : null),
      createElement: () => ({}),
      body: {
        appendChild: (el: unknown) => {
          steps.push("overlay");
          overlays.push(el);
        },
      },
    },
    caches,
    window: { caches },
    location: { reload: () => void steps.push("reload") },
    fetch: async (url: string, init?: unknown) => {
      fetched.push({ url, init });
      if (url === "/api/health") {
        if (server === "offline") throw new TypeError("Failed to fetch");
        return { json: async () => ({ ok: true, version: server, profile: "plain" }) };
      }
      steps.push(`fetch ${url}`);
      return { ok: true };
    },
  };
  runInNewContext(updateBlock, context);
  return {
    steps,
    fetched,
    session,
    check: async () => {
      await (context.checkServerVersion as () => Promise<void>)();
      await flush();
    },
  };
}

describe("the version check", () => {
  it("a stale page updates itself once: overlay, caches dropped, new page fetched, reload", async () => {
    const p = page("old1234", "new5678");
    await p.check();
    expect(p.steps).toEqual([
      "overlay",
      "delete paratrooper-shell-v4",
      "delete playground-x",
      "fetch /",
      "reload",
    ]);
  });

  it("asks the server past every cache, and fetches the new page past the browser's", async () => {
    // the server sends no Cache-Control, so a default fetch may be answered by
    // the browser's heuristic cache: an old health answer, or the old page,
    // which the reload would then paint again
    const p = page("old1234", "new5678");
    await p.check();
    expect(p.fetched).toEqual([
      { url: "/api/health", init: { cache: "no-store" } },
      { url: "/", init: { cache: "no-cache" } },
    ]);
  });

  it("an up-to-date page does nothing: no overlay, no cache touched, no reload", async () => {
    const p = page("new5678", "new5678");
    await p.check();
    expect(p.steps).toEqual([]);
    expect(p.fetched.map((f) => f.url)).toEqual(["/api/health"]);
  });

  it("local dev never reloads, whichever side says dev", async () => {
    for (const [built, server] of [
      ["dev", "new5678"],
      ["old1234", "dev"],
    ]) {
      const p = page(built, server);
      await p.check();
      expect(p.steps).toEqual([]);
    }
  });

  it("one try per deploy: the boot's check and the socket's on one open reload once", async () => {
    const session = new Map<string, string>();
    const first = page("old1234", "new5678", session);
    await Promise.all([first.check(), first.check()]);
    expect(first.steps.filter((s) => s === "reload")).toHaveLength(1);
    // and the page the reload brings, were it still old, does not loop
    const again = page("old1234", "new5678", session);
    await again.check();
    expect(again.steps).toEqual([]);
    // a later deploy is a new version, and gets its own try
    const later = page("old1234", "abcdef0", session);
    await later.check();
    expect(later.steps).toContain("reload");
  });

  it("offline changes nothing: the cached page is all there is", async () => {
    const p = page("old1234", "offline");
    await p.check();
    expect(p.steps).toEqual([]);
  });
});

// --- the gate coming back on screen ------------------------------------------

function resume(socket: object | null) {
  let checks = 0;
  const context: Record<string, unknown> = {
    ws: socket,
    openResumeWindow: () => {},
    resumeReconnect: () => false,
    checkServerVersion: async () => void (checks += 1),
    keepAliveSync: () => {},
    sendPresence: () => {},
    KEEPALIVE_FRAME: "p",
    MAC: null,
    windowFocused: true,
    resumeWasFollowing: true,
    resumeAwayByHand: false,
    resumePinDecision: () => "pin",
    armResumeRide: () => false,
    holdDiagRecord: () => {},
  };
  runInNewContext(`${resumeBlock}\nresumeVisible();`, context);
  return checks;
}

describe("the gate coming back on screen", () => {
  it("checks the version itself, having no socket to check it from", () => {
    expect(resume(null)).toBe(1);
  });

  it("the chat leaves it to its socket's onopen, as before", () => {
    expect(resume({ readyState: 1 })).toBe(0);
    const onopen = sourceBetween("ws.onopen = () => {", "ws.onmessage");
    expect(onopen).toContain("void checkServerVersion();");
  });
});

// --- the boot --------------------------------------------------------------------

describe("the boot asks on every face", () => {
  it("starts the check after the signed-in and the gate branches both, at the module's end", () => {
    // main.ts cannot load under node, and profile.test.ts and emptyhistory.test.ts
    // run the source up to this block, so the call has to sit after its closing
    // brace: inside or before it, it would fire inside their harnesses
    const boot = main.slice(main.lastIndexOf("if (token) {"));
    const chat = boot.indexOf("renderChat()");
    const gate = boot.indexOf("renderTokenGate()");
    const check = boot.indexOf("void checkServerVersion();");
    expect(chat).toBeGreaterThanOrEqual(0);
    expect(gate).toBeGreaterThan(chat);
    expect(check).toBeGreaterThan(gate);
    expect(boot.slice(0, check)).toContain("\n}\n");
  });
});
