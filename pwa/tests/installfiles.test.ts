// The files Add to Home Screen reads must never be an old copy.
//
// The manifest, the icons and the logo the launch image is painted from are
// unhashed, and the worker served them cache-first under one cache name for
// good, so a phone kept offering the name and icon from whichever deploy it first
// cached, long after the page itself had moved on. They now come from the
// network whenever there is one, and the cache name moved on, so the new
// worker's activate purges the old copies on phones that already hold them.
//
// Under that sits the browser's own cache. The server sends no Cache-Control,
// so a plain fetch may be answered with a copy from before a deploy for as long
// as the browser guesses it fresh: those files, and the shell's background
// refresh, ask the server (no-cache).
//
// The worker runs in a VM of its own over stand-ins, the way push.test.ts does it.
import { readFileSync } from "node:fs";
import { runInNewContext } from "node:vm";
import { describe, expect, it } from "vitest";

const main = readFileSync(new URL("../src/main.ts", import.meta.url), "utf8");
const SW_SOURCE = readFileSync(new URL("../public/sw.js", import.meta.url), "utf8");

const flush = async (): Promise<void> => {
  for (let i = 0; i < 20; i++) await Promise.resolve();
};

type Listener = (event: Record<string, unknown>) => void;

interface Stored {
  [cache: string]: Map<string, string>;
}

/** The worker over a CacheStorage stand-in holding `stored`, and a network
 *  that answers `new <path>` or, offline, refuses. */
function worker(stored: Stored, online = true, refusesNavigationOptions = false) {
  const listeners = new Map<string, Listener>();
  const fetched: Array<{ url: string; init: unknown }> = [];
  const open = (name: string) => {
    stored[name] ??= new Map();
    const cache = stored[name];
    return {
      match: async (key: string | { url: string }) =>
        cache.get(typeof key === "string" ? key : new URL(key.url).pathname),
      put: async (key: string | { url: string }, body: string) =>
        void cache.set(typeof key === "string" ? key : new URL(key.url).pathname, body),
    };
  };
  const caches = {
    keys: async () => Object.keys(stored),
    delete: async (name: string) => delete stored[name],
    open: async (name: string) => open(name),
    match: async (key: string | { url: string }) => {
      for (const name of Object.keys(stored)) {
        const hit = await open(name).match(key);
        if (hit !== undefined) return hit;
      }
      return undefined;
    },
  };
  const response = (body: string) => ({ ok: true, body, clone: () => body });
  runInNewContext(SW_SOURCE, {
    self: {
      addEventListener: (type: string, fn: Listener) => listeners.set(type, fn),
      clients: { claim: () => {} },
      skipWaiting: () => {},
      location: { origin: "https://paratrooper.test" },
      registration: {},
    },
    caches,
    URL,
    Response: { error: () => "network error" },
    fetch: async (request: { url: string; mode: string }, init?: unknown) => {
      fetched.push({ url: new URL(request.url).pathname, init });
      if (!online) throw new TypeError("Failed to fetch");
      if (refusesNavigationOptions && request.mode === "navigate" && init) {
        throw new TypeError("Cannot construct a Request with a navigate Request and options");
      }
      return response(`new ${new URL(request.url).pathname}`);
    },
  });
  const get = async (path: string, mode = "cors"): Promise<unknown> => {
    let answered: Promise<unknown> = Promise.resolve(undefined);
    listeners.get("fetch")!({
      request: { url: `https://paratrooper.test${path}`, method: "GET", mode },
      respondWith: (p: Promise<unknown>) => (answered = p),
    });
    const answer = await answered;
    await flush(); // the cache writes ride behind the answer
    return typeof answer === "object" && answer !== null ? (answer as { body: string }).body : answer;
  };
  const activate = async (): Promise<void> => {
    let waited: Promise<unknown> = Promise.resolve();
    listeners.get("activate")!({ waitUntil: (p: Promise<unknown>) => (waited = p) });
    await waited;
  };
  return { get, activate, fetched, stored };
}

const INSTALL_FILES = ["/manifest.webmanifest", "/icon-192.png", "/icon-512.png", "/splash-logo.png"];
const SHELL = /const SHELL = "([^"]+)";/.exec(SW_SOURCE)![1];

describe("the worker and the files Add to Home Screen reads", () => {
  it("covers the manifest, both icons and the launch-image logo the page points at", () => {
    for (const file of INSTALL_FILES) expect(SW_SOURCE).toContain(`"${file}"`);
    // the icons the page and the manifest point the phone at are among them
    const html = readFileSync(new URL("../index.html", import.meta.url), "utf8");
    const manifest = JSON.parse(
      readFileSync(new URL("../public/manifest.webmanifest", import.meta.url), "utf8"),
    ) as { icons: Array<{ src: string }> };
    for (const icon of manifest.icons) expect(INSTALL_FILES).toContain(icon.src);
    expect(INSTALL_FILES).toContain(/rel="apple-touch-icon" href="([^"]+)"/.exec(html)![1]);
    expect(INSTALL_FILES).toContain(/installStartupImage\("([^"]+)"\)/.exec(main)![1]);
    expect(INSTALL_FILES).toContain(/<link rel="manifest" href="([^"]+)"/.exec(html)![1]);
  });

  it("online, each comes from the network past the browser's cache, never the stale copy", async () => {
    for (const file of INSTALL_FILES) {
      const w = worker({ [SHELL]: new Map([[file, `old ${file}`]]) });
      expect(await w.get(file)).toBe(`new ${file}`);
      expect(w.fetched).toEqual([{ url: file, init: { cache: "no-cache" } }]);
      expect(w.stored[SHELL].get(file)).toBe(`new ${file}`); // kept for offline
    }
  });

  it("offline, the cached copy still answers", async () => {
    const w = worker({ [SHELL]: new Map([["/manifest.webmanifest", "old manifest"]]) }, false);
    expect(await w.get("/manifest.webmanifest")).toBe("old manifest");
  });

  it("everything else keeps its instant open: the shell and the bundle come from cache", async () => {
    const w = worker({
      [SHELL]: new Map([
        ["/", "cached shell"],
        ["/assets/index-abc.js", "cached bundle"],
        ["/topbar-logo.png", "cached logo"],
      ]),
    });
    expect(await w.get("/", "navigate")).toBe("cached shell");
    expect(await w.get("/assets/index-abc.js")).toBe("cached bundle");
    expect(await w.get("/topbar-logo.png")).toBe("cached logo");
    // only the shell's background refresh went out
    expect(w.fetched.map((f) => f.url)).toEqual(["/"]);
  });

  it("the shell's refresh asks the server, not the browser's cache", async () => {
    // the server sends no Cache-Control: a plain fetch could hand back the page
    // from before a deploy, for hours, and store it as the shell again
    const w = worker({ [SHELL]: new Map([["/", "cached shell"]]) });
    expect(await w.get("/", "navigate")).toBe("cached shell");
    expect(w.fetched).toEqual([{ url: "/", init: { cache: "no-cache" } }]);
    expect(w.stored[SHELL].get("/")).toBe("new /");
  });

  it("an engine that refuses options on a navigation still gets the page", async () => {
    const w = worker({}, true, true);
    expect(await w.get("/", "navigate")).toBe("new /");
    expect(w.fetched.map((f) => f.init)).toEqual([{ cache: "no-cache" }, undefined]);
  });

  it("offline, a navigation with nothing cached is a network error, as before", async () => {
    const w = worker({}, false);
    expect(await w.get("/", "navigate")).toBe("network error");
  });

  it("a phone holding the old cache loses it when this worker activates", async () => {
    // v3 is the cache that kept the old manifest for good
    expect(SHELL).not.toBe("paratrooper-shell-v3");
    const w = worker({
      "paratrooper-shell-v3": new Map([["/manifest.webmanifest", '{"short_name": "Old name"}']]),
    });
    await w.activate();
    expect(Object.keys(w.stored)).toEqual([]);
    expect(await w.get("/manifest.webmanifest")).toBe("new /manifest.webmanifest");
  });
});
