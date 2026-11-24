// Web-push permission and subscription state.
//
// The important boundary in this module is action(): when the popup's Enable
// button calls it, requestPermission is the first browser-facing operation.
// The VAPID public key has already been loaded by check(), so the native prompt
// stays on that tap's user-activation stack (required by iOS).

// Alerts are only offered where they can work. Brave, when it says it is Brave,
// is never offered them: its default build cannot reach a push service until a
// setting is switched on. There is no error card and no Retry: a setup that
// fails after permission was granted leaves the card off and is tried again,
// quietly, on the next open or return to the app.

// The other half of this module is the rotation bookkeeping at the bottom: the
// address a push goes to can change while the app is closed, so every
// registration names the address it replaces, and the service worker is left a
// copy of what it needs to do the same repair on its own.

export type PushPermission = "default" | "denied" | "granted";

export type PushState =
  | { kind: "hidden" }
  | { kind: "checking" }
  | { kind: "enable" }
  | { kind: "requesting" }
  | { kind: "active" }
  | { kind: "denied" };

export interface PushDependencies<Subscription> {
  supported(): boolean;
  /** Brave, by its own check: never offered alerts. False on any doubt. */
  needsExtraSteps(): Promise<boolean>;
  permission(): PushPermission;
  requestPermission(): Promise<PushPermission>;
  loadPublicKey(): Promise<string | null>;
  getSubscription(): Promise<Subscription | null>;
  subscribe(publicKey: string): Promise<Subscription>;
  registerSubscription(subscription: Subscription): Promise<void>;
  render(state: PushState): void;
}

export interface PushSetup {
  /** Check and repair state without ever opening a native permission prompt. */
  check(): Promise<void>;
  /** Run the popup's primary action. Deliberately synchronous for iOS activation. */
  action(): void;
  /** Hide Paratrooper's popup for this controller/page session only. */
  dismiss(): void;
  /** Invalidate pending work when the authenticated session ends. */
  stop(): void;
  state(): PushState;
}

export function createPushSetup<Subscription>(
  deps: PushDependencies<Subscription>,
): PushSetup {
  let current: PushState = { kind: "hidden" };
  let publicKey: string | null = null;
  let generation = 0;
  let stopped = false;
  let dismissed = false;
  // A phone whose notifications were switched off in Settings still answers the
  // permission query with "default", so Enable is offered, the request behind it
  // returns "denied" with no sheet shown, and offering Enable a second time
  // would walk into the same wall. One refused request is therefore remembered
  // for the session: every prompt after it is the Settings explanation, however
  // the phone answers. A relaunch asks from scratch, because Settings is exactly
  // where the user was sent and turning it back on has to be able to land.
  let refused = false;

  const live = (mine: number): boolean => !stopped && mine === generation;

  const show = (next: PushState, mine = generation): void => {
    if (!live(mine)) return;
    // Not Now suppresses only Paratrooper's own prompt states. Checks keep
    // running, and active/granted repair is never suppressed, so changing
    // permission in iPhone Settings during this page session still converges.
    const promptSuppressed = dismissed && ["enable", "denied"].includes(next.kind);
    const visible: PushState = promptSuppressed ? { kind: "hidden" } : next;
    current = visible;
    deps.render(visible);
  };

  const permissionNow = (): PushPermission | null => {
    try {
      return deps.permission();
    } catch {
      return null;
    }
  };

  // Permission withdrawn mid-setup gets the Settings box it always got. Any
  // other failure (no push address from the browser, a refused or failed
  // registration) leaves the card off for the next open to try again, and
  // nothing here shows a card for the failure itself.
  const setupFailed = (mine: number): void => {
    if (!live(mine)) return;
    show(permissionNow() === "denied" ? { kind: "denied" } : { kind: "hidden" }, mine);
  };

  const ensureSubscription = async (mine: number, key: string): Promise<void> => {
    try {
      let subscription = await deps.getSubscription();
      if (!live(mine)) return;
      if (!subscription) subscription = await deps.subscribe(key);
      if (!live(mine)) return;
      await deps.registerSubscription(subscription);
      show({ kind: "active" }, mine);
    } catch {
      setupFailed(mine);
    }
  };

  const needsExtraSteps = async (): Promise<boolean> => {
    try {
      return (await deps.needsExtraSteps()) === true;
    } catch {
      return false; // a check that cannot answer is not a reason to stay quiet
    }
  };

  const handlePermission = async (
    permission: PushPermission,
    mine: number,
    key: string,
    fromNativeRequest = false,
  ): Promise<void> => {
    if (!live(mine)) return;
    if (permission === "denied") {
      // Nothing here can tell a refusal the user typed into Apple's sheet from
      // one the phone returned instantly because the switch is already off in
      // Settings: both arrive as "denied" from the same call. Settings is the
      // right next step for either, so both get the same one box.
      if (fromNativeRequest) refused = true;
      show({ kind: "denied" }, mine);
      return;
    }
    if (permission === "default") {
      // Dismissing the native sheet is not permanent: leave Enable available
      // for another deliberate tap, without prompting again on our own. After a
      // refusal in this session, though, "default" is the off-in-Settings
      // reading of the same phone, and Enable would be a dead end.
      show(refused ? { kind: "denied" } : { kind: "enable" }, mine);
      return;
    }
    await ensureSubscription(mine, key);
  };

  const check = async (): Promise<void> => {
    // The native sheet can make the page visible while its promise is still
    // settling. A resume check must not supersede the user's in-flight choice.
    if (stopped || current.kind === "requesting") return;

    const mine = ++generation;
    publicKey = null;
    if (!deps.supported()) {
      show({ kind: "hidden" }, mine);
      return;
    }
    show({ kind: "checking" }, mine);
    if (await needsExtraSteps()) {
      show({ kind: "hidden" }, mine);
      return;
    }
    if (!live(mine)) return;

    let key: string | null;
    try {
      key = await deps.loadPublicKey();
    } catch {
      // We cannot truthfully offer notification setup until the server has
      // confirmed a key. A later visibility/open check retries this quietly.
      show({ kind: "hidden" }, mine);
      return;
    }
    if (!live(mine)) return;
    if (!key) {
      // A null public key is the server's feature-off signal.
      show({ kind: "hidden" }, mine);
      return;
    }
    publicKey = key;

    const permission = permissionNow();
    if (!permission) {
      show({ kind: "hidden" }, mine);
      return;
    }
    await handlePermission(permission, mine, key);
  };

  const requestFromGesture = (): void => {
    const key = publicKey;
    if (current.kind !== "enable" || !key) return;
    const mine = ++generation;

    // Keep this as the first call. No fetch, await, render, or other async
    // boundary may stand between the Enable tap and the browser permission API.
    let answer: Promise<PushPermission>;
    try {
      answer = deps.requestPermission();
    } catch {
      show({ kind: "enable" }, mine);
      return;
    }
    show({ kind: "requesting" }, mine);
    void answer.then(
      (permission) => handlePermission(permission, mine, key, true),
      () => show({ kind: "enable" }, mine),
    );
  };

  const action = (): void => {
    if (current.kind === "enable") requestFromGesture();
  };

  const dismiss = (): void => {
    if (!["enable", "denied"].includes(current.kind)) return;
    dismissed = true;
    show({ kind: "hidden" });
  };

  const stop = (): void => {
    generation++;
    stopped = true;
    publicKey = null;
    current = { kind: "hidden" };
    deps.render(current);
  };

  return { check, action, dismiss, stop, state: () => current };
}

// --- browsers that need extra steps -----------------------------------------
//
// Brave can say so before anything is asked: its documented check,
// navigator.brave.isBrave(), answers true, and the browser's own permission
// prompt is never opened. Nothing is remembered about the answer; it is asked
// again on every check.

/** Brave, by its own documented check. A check that is missing or throws: no. */
export async function isBraveBrowser(nav: unknown): Promise<boolean> {
  try {
    const brave = (nav as { brave?: { isBrave?: unknown } } | null | undefined)?.brave;
    if (!brave || typeof brave.isBrave !== "function") return false;
    return (await (brave.isBrave as () => unknown).call(brave)) === true;
  } catch {
    return false;
  }
}

// --- endpoint rotation -------------------------------------------------------
//
// A push endpoint is where the server sends; the phone can be handed a NEW one
// at any time, including while the app is closed. Nothing in a subscription
// tells the server that a new address and an old row are the same device, so a
// plain add left both rows standing — and the old one is not visibly dead:
// Apple accepts pushes to a rotated-away address with 201 and displays nothing.
// The result was a whole run of results delivered nowhere, and afterwards every
// result sent twice.
//
// So the client names the address it is replacing. Two callers do it. The page
// (registerBody below) remembers its last registered endpoint in localStorage
// and sends it as `replaces` on the next registration. The service worker does
// the same from its pushsubscriptionchange handler — but a worker cannot read
// localStorage and cannot call the authenticated key route, so the page mirrors
// the VAPID key, the app token and the current endpoint into IndexedDB here,
// at every successful registration, and the worker reads that one record.
//
// Every step is best-effort. A device with no stored record, a browser that
// refuses IndexedDB, a rotation event that never fires: all of them fall back
// to what already worked, which is the next app open re-registering.

const ENDPOINT_KEY = "paratrooper_push_endpoint";

/** Names shared with public/sw.js, which reads this record without importing. */
export const PUSH_LINK_DB = "paratrooper-push";
export const PUSH_LINK_STORE = "link";
export const PUSH_LINK_ID = "current";

/** What the worker needs to re-register on its own, with no page running. */
export interface PushLink {
  key: string; // VAPID public key (applicationServerKey), base64url
  token: string; // the app bearer token, for the authenticated POST
  endpoint: string; // the address currently registered, the next `replaces`
}

/** The endpoint this page last told the server about, if any. */
export function lastRegisteredEndpoint(): string | null {
  try {
    return localStorage.getItem(ENDPOINT_KEY);
  } catch {
    return null; // private mode can refuse storage outright
  }
}

/** Remember an endpoint the server has now accepted. */
export function rememberRegisteredEndpoint(endpoint: string): void {
  try {
    localStorage.setItem(ENDPOINT_KEY, endpoint);
  } catch {
    /* losing the memo only costs the next registration its `replaces` */
  }
}

/** Log out: this device no longer claims to have registered anything. */
export function forgetRegisteredEndpoint(): void {
  try {
    localStorage.removeItem(ENDPOINT_KEY);
  } catch {
    /* private mode can refuse storage outright; there is nothing to forget */
  }
}

/**
 * The JSON body for POST /api/push/subscribe: the subscription itself, plus
 * `replaces` when this registration supersedes a different address.
 *
 * JSON round-trip rather than a spread — a real PushSubscription keeps endpoint
 * and keys on its prototype and only surrenders them through toJSON().
 * Registering an UNCHANGED endpoint sends no `replaces`; it is an upsert of the
 * row that is already there, and naming itself would ask the server to delete
 * the row it just wrote.
 */
export function registerBody(subscription: unknown, replaces: string | null): string {
  const body = JSON.parse(JSON.stringify(subscription)) as Record<string, unknown>;
  if (replaces && replaces !== body.endpoint) body.replaces = replaces;
  return JSON.stringify(body);
}

function openLinkDB(): Promise<IDBDatabase | null> {
  return new Promise((resolve) => {
    if (typeof indexedDB === "undefined") {
      resolve(null);
      return;
    }
    let request: IDBOpenDBRequest;
    try {
      request = indexedDB.open(PUSH_LINK_DB, 1);
    } catch {
      resolve(null); // private mode can throw synchronously on open
      return;
    }
    request.onupgradeneeded = () => {
      const db = request.result;
      if (!db.objectStoreNames.contains(PUSH_LINK_STORE)) {
        db.createObjectStore(PUSH_LINK_STORE, { keyPath: "id" });
      }
    };
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => resolve(null);
    request.onblocked = () => resolve(null);
  });
}

/**
 * Leave the worker what it needs to survive a rotation with no page running.
 *
 * Its own database, in threadcache.ts's mold: a version bump here must never
 * fail another module's open. Resolves when the write commits, and resolves
 * quietly on every failure — the page's registration already succeeded.
 */
export async function savePushLink(link: PushLink): Promise<void> {
  await writeLinkStore((store) => store.put({ id: PUSH_LINK_ID, ...link }));
}

/**
 * Log out: delete the record above.
 *
 * That record is a copy of the app token, left on the device so the service
 * worker can re-register with no page running. Logging out threw the page's
 * copy away and left this one, so the token outlived the session that was
 * ended and the worker could go on registering with it. Resolves quietly on
 * every failure, exactly like the write: a log out must always finish.
 */
export async function clearPushLink(): Promise<void> {
  await writeLinkStore((store) => store.delete(PUSH_LINK_ID));
}

/** One readwrite transaction against the worker's record, failures and all. */
async function writeLinkStore(work: (store: IDBObjectStore) => void): Promise<void> {
  const db = await openLinkDB();
  if (!db) return;
  await new Promise<void>((resolve) => {
    let transaction: IDBTransaction;
    try {
      transaction = db.transaction(PUSH_LINK_STORE, "readwrite");
    } catch {
      resolve();
      return;
    }
    transaction.oncomplete = () => resolve();
    transaction.onerror = () => resolve();
    transaction.onabort = () => resolve();
    try {
      work(transaction.objectStore(PUSH_LINK_STORE));
    } catch {
      resolve();
    }
  });
}
