// The chat's first picture after the password card, and what may move it.
//
// The device report, on the Mac app: enter the token, press Return, and the chat
// opens at the very top and races down to the newest message instead of opening
// there. The catch-up that fills a signed-in thread had been landed as a RESUME.
// A visibility edge while the card was up (the Mac window shown after its page
// loads or brought back to the front, the phone back from wherever the token
// was copied) had opened the resume window, so the catch-up's first message
// armed the landing: it held the empty thread's top through the commit, painted
// the whole thread there, and rode it down while older pages piled in above,
// each one throwing the ride back up a page. And because the loading cover had
// lifted off the card long before, every bubble of it popped in like a reply.
//
// A thread now says when it has been on screen (main.ts threadShown): its first
// picture is the saved copy painted at launch or the first catch-up committed.
// Before that the landing does not arm and the replay does not enter, so the
// commit pins its own end in the task it lands in, and the first frame the
// browser paints is already resting at the newest message.
//
// These cases run the app's own code for all of that, cut out of main.ts by name
// and run in one VM context the way emptyhistory.test.ts does it: the replay
// commit and settle, the boot pin, the bottom pin, the replay apply, the whole
// resume block (window, landing, arrival, both edges), the fresh shell's reset
// and the cold open's saved-copy paint. The harness owns only what sits
// underneath: a thread box of fixed-height rows with a clamped scroll, the
// frame clock, timers, and an applyEvent that does what the real one does at
// the tail (store the frame, then resumeArrival, then the pin).
import { readFileSync } from "node:fs";
import { runInNewContext } from "node:vm";
import { beforeAll, describe, expect, it } from "vitest";
import { transformWithEsbuild } from "vite";
import { createBootGate } from "../src/bootgate";
import {
  RESUME_WINDOW_MS,
  replayAnimates,
  resumePinDecision,
  resumeRideDecision,
  settleVerdict,
} from "../src/resume";
import { maxScrollTop } from "../src/viewport";

const main = readFileSync(new URL("../src/main.ts", import.meta.url), "utf8");

function sourceBetween(start: string, end: string): string {
  const at = main.indexOf(start);
  const until = main.indexOf(end, at + start.length);
  expect(at, `missing ${start}`).toBeGreaterThanOrEqual(0);
  expect(until, `missing ${end}`).toBeGreaterThan(at);
  return main.slice(at, until);
}

let script = "";

// lastSeq, the replay buffer and the landing's hold are lexical bindings,
// invisible from outside the script, so the probe is appended inside it and
// reads and moves the app's own copies.
const PROBE = `
globalThis.__probe = {
  get lastSeq() { return lastSeq; },
  set lastSeq(v) { lastSeq = v; },
  get landingHold() { return landingHold; },
  buffer(frames) {
    for (const m of frames) {
      replayBuffer.push(m);
      if (m.seq > replayBufferMax) replayBufferMax = m.seq;
    }
  },
};
`;

beforeAll(async () => {
  const blocks = [
    // the cursors, the replay buffer and the thread's first-picture mark
    sourceBetween("let lastSeq = 0;", "// The client-side event store"),
    // the ride's state and the landing's hold
    sourceBetween("let glide: Glide | null = null;", "// --- the one place the bottom geometry lands"),
    sourceBetween("function scrollToBottom(", "// the jump tap's glide"),
    // the replay settle and its one-task commit
    sourceBetween("async function probeReplayTail(", "// After the settle, ask the server"),
    sourceBetween("function applyReplay(", "// A truly fresh open must LAND"),
    sourceBetween("async function bootSettlePin(", "function connect(): void {"),
    // the resume: the landing, the window, a message arriving in it, both edges
    sourceBetween("let rideRun = 0;", "// A back-forward-cache restore"),
    // renderChat's fresh-shell reset, the replay lines of it
    "function freshShell(): void {\n" +
      sourceBetween("  bootGate.reset(); // fresh shell", "  tokenGate = null;") +
      "}\n",
    sourceBetween("async function bootFromCache(): Promise<void> {", "\nif (token) {"),
  ];
  script =
    (await transformWithEsbuild(blocks.join("\n"), "signinlanding.ts", { loader: "ts" })).code +
    PROBE;
});

// --- what sits underneath ----------------------------------------------------

interface Frame {
  seq: number;
  role: string;
  kind: string;
  payload: string;
}

const ROW = 60;

/** The thread box: fixed-height rows and a scrollTop clamped to its range. */
class FakeThread {
  rows: number[] = [];
  clientHeight = 600;
  private top = 0;
  get scrollHeight(): number {
    return this.rows.length * ROW;
  }
  get scrollTop(): number {
    return this.top;
  }
  set scrollTop(v: number) {
    this.top = Math.max(0, Math.min(v, Math.max(0, this.scrollHeight - this.clientHeight)));
  }
  scrollTo(o: { top: number }): void {
    this.scrollTop = o.top;
  }
  querySelectorAll(): never[] {
    return []; // no pictures here: the boot pin's decode wait has nothing to wait on
  }
  get end(): number {
    return Math.max(0, this.scrollHeight - this.clientHeight);
  }
}

interface Probe {
  lastSeq: number;
  landingHold: boolean;
  buffer(frames: Frame[]): void;
}

const tick = () => new Promise((r) => setImmediate(r));

function frames(from: number, n: number): Frame[] {
  return Array.from({ length: n }, (_, i) => ({
    seq: from + i,
    role: i % 2 ? "agent" : "user",
    kind: i % 2 ? "done" : "text",
    payload: "hi",
  }));
}

function harness() {
  const store = new Map<number, Frame>();
  const shell: { thread: FakeThread | null } = { thread: null }; // the password card is up
  const rafs: Array<() => void> = [];
  const timers = new Map<number, { at: number; run: () => void }>();
  let clock = 0;
  let nextTimer = 1;
  const glides: string[] = []; // every ride the app asked for, by owner
  const applied: Array<{ seq: number; entered: boolean; top: number }> = [];
  const records: Array<[string, unknown]> = [];
  let saved: { frames: Frame[]; lastSeq: number } | null = null;

  const context: Record<string, unknown> = {
    document: {
      getElementById: (id: string) => (id === "thread" ? shell.thread : null),
    },
    performance: { now: () => 1_000_000 + clock },
    setTimeout: (run: () => void, ms = 0) => {
      const id = nextTimer++;
      timers.set(id, { at: clock + ms, run });
      return id;
    },
    clearTimeout: (id: number | null) => {
      if (id != null) timers.delete(id);
    },
    requestAnimationFrame: (run: () => void) => {
      rafs.push(run);
      return rafs.length;
    },
    cancelAnimationFrame: () => {},
    // the app's state that lives outside the cut blocks
    token: "tok",
    THREAD_ID: "default",
    store,
    bootGate: createBootGate(),
    suppressAnim: true,
    pinInstant: false,
    foldHeld: false,
    followTail: true,
    scrolledUpByHand: false,
    lastGestureAt: -Infinity,
    springMotionAt: -Infinity,
    tailGen: 0,
    MAC: null,
    windowFocused: true,
    KEEPALIVE_FRAME: "p",
    AWAY_FRAME: "a",
    RESUME_WINDOW_MS,
    // the decisions, the real ones
    replayAnimates,
    resumePinDecision,
    resumeRideDecision,
    settleVerdict,
    maxScrollTop,
    // the cover lifted long ago: off the password card, or there never was one
    // (a Mac window or a browser tab)
    loadingScreen: { lifted: () => true },
    pageVisible: () => true,
    threadEl: () => shell.thread,
    // what applyEvent does with a frame, as far as any of this reads it: store
    // it, draw its row with or without the entrance, and at the tail ask the
    // resume first and pin after, in that order (main.ts applyEvent)
    applyEvent: (m: Frame) => {
      if (store.has(m.seq)) return;
      store.set(m.seq, m);
      const t = shell.thread!;
      const isTail = m.seq > probe().lastSeq;
      if (isTail) probe().lastSeq = m.seq;
      t.rows.push(m.seq);
      if (isTail) {
        (context.resumeArrival as () => void)();
        if (context.followTail) (context.scrollToBottom as () => void)();
      }
      applied.push({ seq: m.seq, entered: !context.suppressAnim, top: t.scrollTop });
    },
    setFollowTail: (next: boolean) => {
      context.followTail = next;
    },
    startGlide: (owner = "jump") => {
      glides.push(owner);
    },
    // collaborators the cut blocks call, none of which decides anything here
    holdDiagRecord: (kind: string, data: unknown) => records.push([kind, data]),
    noteSpringAppWrite: () => {},
    scrollGhostWrite: () => {},
    springReseat: () => {},
    noteThreadStart: () => {},
    tryApplyOlder: () => {},
    reconcileRetracts: async () => {},
    settleLoadingScreen: async () => {},
    resumeReconnect: () => false,
    checkServerVersion: async () => {},
    keepAliveSync: () => {},
    sendPresence: () => {},
    armBootFrameGuard: () => {},
    restoreProfile: () => null,
    cacheGet: async () => saved,
    foldOnce: (apply: () => void) => apply(),
    connect: () => {},
  };
  runInNewContext(script, context);
  const probe = () => (context as { __probe: Probe }).__probe;

  /** the catch-up a socket delivers: buffered while it streams, settled as one task */
  function catchUp(batch: Frame[]): void {
    context.suppressAnim = true; // connect(): the catch-up replay must not animate or glide
    (context.bootGate as ReturnType<typeof createBootGate>).reconnect();
    probe().buffer(batch);
    (context.bootGate as ReturnType<typeof createBootGate>).tailKnown(
      Math.max(...batch.map((m) => m.seq)),
    );
    (context.replaySettle as () => void)();
  }

  return {
    shell,
    glides,
    applied,
    records,
    probe,
    catchUp,
    /** the password card is accepted: renderChat builds a fresh, empty shell */
    signIn(): FakeThread {
      shell.thread = new FakeThread();
      (context.freshShell as () => void)();
      return shell.thread;
    },
    /** the page going away and coming back, through the one visibility listener's two calls */
    hidden: () => (context.resumeHidden as () => void)(),
    visible: () => (context.resumeVisible as () => void)(),
    /** the phone's saved copy of the thread, painted by the cold open */
    save(batch: Frame[]): void {
      saved = { frames: batch, lastSeq: Math.max(...batch.map((m) => m.seq)) };
    },
    boot: () => (context.bootFromCache as () => Promise<void>)(),
    /** rendering updates, a frame at a time, with the clock moving between them */
    async frames(n: number): Promise<void> {
      for (let i = 0; i < n; i++) {
        clock += 16;
        for (const [id, timer] of [...timers]) {
          if (timer.at <= clock) {
            timers.delete(id);
            timer.run();
          }
        }
        for (const run of rafs.splice(0)) run();
        await tick();
      }
    },
  };
}

// --- signing in --------------------------------------------------------------

describe("signing in lands the chat at its newest message before it is ever painted", () => {
  it("a visibility edge while the card was up does not hold the new thread at its top", async () => {
    const h = harness();
    h.visible(); // the Mac window brought to the front, the card on it
    const t = h.signIn();
    h.catchUp(frames(1, 40)); // one task: nothing is painted until it returns
    // the browser's first paint of the thread comes after this task, so this is
    // what it paints: the end, with no landing waiting to move it
    expect(t.scrollTop).toBe(t.end);
    expect(t.end).toBeGreaterThan(0);
    expect(h.probe().landingHold).toBe(false);
    // and nothing moves it after: no ride is asked for and the position holds
    await h.frames(30);
    expect(h.glides).toEqual([]);
    expect(t.scrollTop).toBe(t.end);
  });

  it("the catch-up lands still: the cover lifted off the card, not off a thread", () => {
    const h = harness();
    h.visible();
    h.signIn();
    h.catchUp(frames(1, 40));
    expect(h.applied).toHaveLength(40);
    expect(h.applied.filter((a) => a.entered)).toEqual([]);
  });

  it("without the edge it already landed at the end, and now lands still as well", async () => {
    const h = harness();
    const t = h.signIn();
    h.catchUp(frames(1, 40));
    expect(t.scrollTop).toBe(t.end);
    expect(h.applied.filter((a) => a.entered)).toEqual([]);
    await h.frames(30);
    expect(h.glides).toEqual([]);
  });

  it("an edge between the shell and its catch-up arms nothing either", async () => {
    // the Mac window shown once its page has loaded, over a shell whose thread
    // is still on its way down the socket
    const h = harness();
    const t = h.signIn();
    h.visible();
    expect(h.probe().landingHold).toBe(false);
    h.catchUp(frames(1, 40));
    expect(t.scrollTop).toBe(t.end);
    await h.frames(30);
    expect(h.glides).toEqual([]);
    expect(t.scrollTop).toBe(t.end);
  });
});

// --- a chat that has been on screen: the resume is untouched -----------------

describe("a chat that has been on screen still lands the way a resume always has", () => {
  it("away and back with replies waiting: hold where the engine puts it, then ride down", async () => {
    const h = harness();
    const t = h.signIn();
    h.catchUp(frames(1, 40));
    const before = t.scrollTop;
    h.hidden();
    h.visible();
    expect(h.probe().landingHold).toBe(true); // armed on the edge, writing nothing
    h.catchUp(frames(41, 3)); // what arrived while the app was away
    expect(t.scrollTop).toBe(before); // held: the landing owns the scroll
    expect(h.applied.slice(-3).every((a) => a.entered)).toBe(true); // new to the eye
    await h.frames(30);
    expect(h.glides).toEqual(["resume"]); // and rode down once the engine went still
  });

  it("the saved copy painted at launch is a first picture: a later edge lands as before", async () => {
    const h = harness();
    h.save(frames(1, 40));
    h.signIn(); // the token boot builds the shell the same way
    await h.boot();
    h.visible();
    expect(h.probe().landingHold).toBe(true);
  });
});

// --- the wiring the cases above stand on ---------------------------------------

describe("wiring — where the first picture is marked and who asks for it", () => {
  const fnBody = (name: string): string => {
    const start = main.indexOf(`function ${name}(`);
    expect(start, `missing function ${name}`).toBeGreaterThan(-1);
    return main.slice(start, main.indexOf("\n}", start));
  };

  it("a fresh shell starts without one", () => {
    const at = main.indexOf("function renderChat(");
    const body = main.slice(at, main.indexOf("\n}", at));
    expect(body).toContain("threadShown = false;");
  });

  it("the saved copy marks it after its pin, the catch-up after its commit", () => {
    const boot = fnBody("bootFromCache");
    expect(boot.indexOf("threadShown = true;")).toBeGreaterThan(boot.indexOf("scrollToBottom(true);"));
    const settle = fnBody("replaySettle");
    expect(settle.indexOf("threadShown = true;")).toBeGreaterThan(
      settle.indexOf("commitReplayBuffer();"),
    );
  });

  it("the landing and the entrance both ask it", () => {
    expect(fnBody("armResumeRide")).toContain("if (!threadShown) return false;");
    expect(fnBody("applyReplay")).toContain(
      "replayAnimates(isTail, threadShown, loadingScreen.lifted(), pageVisible())",
    );
  });
});
