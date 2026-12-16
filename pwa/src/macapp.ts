// The Mac app's side of the page: what the page does differently when it is
// loaded by the Mac app, and nothing else.
//
// The Mac app (mac/, a Tauri shell) opens the owner's own hosted page in a
// window and puts one small object on it before any page script runs: the
// bridge, `window.paratrooperMac`, with a version, `notify(text)` for a banner
// and `setBadge(count)` for the Dock. The page never learns it is in Tauri; it
// asks whether the bridge is there, and that one answer gates every Mac
// behaviour in main.ts. The phone never has a bridge, so none of this runs on
// it and every phone number and rule stays exactly as it was.
//
// Every export is pure, so each decision is tested directly; main.ts boots a
// real shell at import time and cannot load under node, so its wiring is pinned
// by reading its source (macwiring.test.ts).

export interface MacBridge {
  version: string;
  notify(text: string): void;
  setBadge(count: number): void;
}

/**
 * The bridge the shell put on this window, or null when there is none (the
 * phone, a browser tab, a page from before the shell gave it one). Only an
 * object with a version and both calls counts: anything half-made is not the
 * shell's, and calling into it would throw on the first banner.
 */
export function macBridge(win: unknown): MacBridge | null {
  const bridge = (win as { paratrooperMac?: unknown } | null | undefined)?.paratrooperMac;
  if (typeof bridge !== "object" || bridge === null) return null;
  const b = bridge as Record<string, unknown>;
  if (typeof b.version !== "string") return null;
  if (typeof b.notify !== "function" || typeof b.setBadge !== "function") return null;
  return bridge as MacBridge;
}

/**
 * Whether the reader is looking at the chat right now. On the phone that is the
 * page being visible, as it has always been. On the Mac a window behind other
 * windows is still "visible" to WebKit, so looking also needs the window in
 * front: an open but unattended Mac window must not silence the phone.
 */
export function lookingNow(visible: boolean, mac: boolean, focused: boolean): boolean {
  return visible && (!mac || focused);
}

/**
 * What a fresh reading of the window's focus means against the flag the page
 * holds: "gained" or "lost" when they differ, null when they agree. Lets the
 * page catch up when no focus event arrived (a window shown after a hidden
 * launch, an app activated by another process).
 */
export function focusChange(held: boolean, live: boolean): "gained" | "lost" | null {
  if (held === live) return null;
  return live ? "gained" : "lost";
}

/**
 * Whether the keep-alive interval should be running. The phone stops it when
 * the page is hidden (a frozen page cannot tick anyway). The Mac app keeps it
 * ticking with its window closed, because a closed window still holds the
 * socket that carries replies and its banners.
 */
export function keepAliveLive(visible: boolean, mac: boolean): boolean {
  return visible || mac;
}

/**
 * The one byte that keeps a socket honest without saying anything about where
 * the reader is. Pinned against PRESENCE_KEEP in src/paratrooper/web/app.py.
 */
export const KEEP_FRAME = "k";

/**
 * The Mac app's look: "on screen now" without the wake the phone's ping brings.
 * Pinned against PRESENCE_LOOK in src/paratrooper/web/app.py.
 */
export const LOOK_FRAME = "l";

/**
 * "The reader has started typing", which wakes the worker the Mac no longer
 * wakes by looking. Pinned against PRESENCE_TYPING in src/paratrooper/web/app.py.
 */
export const TYPING_FRAME = "w";

/** the Mac sends the typing signal at most once in this window (the server's own wake throttle) */
export const TYPING_WAKE_MS = 60_000;

/** whether typing now should send the signal, given when it last did (null: never) */
export function typingWakeDue(now: number, lastSentAt: number | null): boolean {
  return lastSentAt === null || now - lastSentAt >= TYPING_WAKE_MS;
}

/** the ping while looking, the keep byte otherwise */
export function presenceFrame<T extends string>(looking: boolean, ping: T): T | typeof KEEP_FRAME {
  return looking ? ping : KEEP_FRAME;
}

/**
 * Whether the keep-alive clock has been frozen long enough that the Mac must
 * have slept: more than two intervals since the last tick. The socket is then
 * suspect and the next tick reconnects (catch-up by `since=`) instead of
 * trusting it.
 */
export function slept(gapMs: number, intervalMs: number): boolean {
  return gapMs > 2 * intervalMs;
}

export interface MacAlerts {
  arrived(text: string): void;
  looked(): void;
  reset(): void;
}

/**
 * The banner and the Dock count for replies that arrive while nobody is
 * looking. `arrived` rings and adds one; `looked` (the window came to front)
 * clears the count, and tells the shell only if there was one; `reset` (signed
 * out) clears it unconditionally.
 */
export function createMacAlerts(bridge: MacBridge): MacAlerts {
  let count = 0;
  return {
    arrived(text: string): void {
      bridge.notify(text);
      count += 1;
      bridge.setBadge(count);
    },
    looked(): void {
      if (count === 0) return;
      count = 0;
      bridge.setBadge(0);
    },
    reset(): void {
      count = 0;
      bridge.setBadge(0);
    },
  };
}

// --- the Mac keyboard and what it can hand over ----------------------------------

/**
 * Whether this key press sends the message. A Mac keyboard has no separate send
 * key: Messages on the Mac sends on Return and breaks a line on Option+Return,
 * and so does the Mac app. Shift+Return adds a line too, and nothing sends while
 * an input method or dictation is still composing: it owns that Return (the
 * composition's own key code is 229).
 */
export function returnSends(e: {
  key: string;
  shiftKey: boolean;
  altKey: boolean;
  metaKey: boolean;
  ctrlKey: boolean;
  isComposing: boolean;
  keyCode: number;
}): boolean {
  if (e.key !== "Enter") return false;
  if (e.shiftKey || e.altKey || e.metaKey || e.ctrlKey) return false;
  return !e.isComposing && e.keyCode !== 229;
}

/**
 * Whether this key press is Option+Return, which breaks a line in Messages on
 * the Mac. WebKit's text box does not insert one by itself for that chord, so
 * the page does, the same way a plain line break lands.
 */
export function optionReturnBreaks(e: {
  key: string;
  shiftKey: boolean;
  altKey: boolean;
  metaKey: boolean;
  ctrlKey: boolean;
  isComposing: boolean;
  keyCode: number;
}): boolean {
  if (e.key !== "Enter" || !e.altKey) return false;
  if (e.shiftKey || e.metaKey || e.ctrlKey) return false;
  return !e.isComposing && e.keyCode !== 229;
}

// The kinds the server accepts as photos: jpeg, png, gif, webp and heif
// (src/paratrooper/web/uploads.py). A file with no type is judged by its name.
const PHOTO_NAME = /\.(jpe?g|png|gif|webp|heic|heif)$/i;

/**
 * Only the photos among these files. The Mac's file panel ignores the input's
 * `accept`, and a drop or a paste can carry anything, so everything that goes
 * into the tray passes this first. Anything else is skipped silently; the
 * server's own refusal sentence still covers whatever slips through.
 */
export function photosOnly(files: File[]): File[] {
  return files.filter((f) => (f.type ? f.type.startsWith("image/") : PHOTO_NAME.test(f.name)));
}

/** the files a paste or a drop carries, or none */
export function filesFromTransfer(dt: DataTransfer | null): File[] {
  return Array.from(dt?.files ?? []);
}
