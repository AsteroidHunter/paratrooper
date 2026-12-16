// Opens a built Paratrooper.app once, as a person double-clicking it would, and fails when it
// never shows its window or does not stay running. A build that compiles and checks out can still
// crash at launch (a missing resource, a signature the system refuses to run), and nothing else
// in the release would notice. Node only, no packages.
//
// How it knows: the shell writes one line per event to its log, and "window shown" is written
// when the window appears (on its first page load, or after five seconds whether or not a page
// loads, so a saved but unreachable address still passes). The check notes where the log ends,
// starts the app's own program with no address variable (so it opens the first-launch page or
// the saved address, never a test address), waits for a new "window shown" line, checks the
// process is still running five seconds later, and stops it by its process id on every way out.
//
// usage: node scripts/start-check.mjs --app <path to Paratrooper.app> [--seconds 60]
import { spawn } from "node:child_process";
import { closeSync, existsSync, openSync, readSync, statSync } from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";
import { pathToFileURL } from "node:url";

const LOG = join(homedir(), "Library", "Logs", "com.theonetrueakash.paratrooper", "shell.log");
const SHOWN = "window shown";
const STAY_MS = 5000;

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

// Reads "--app <path> [--seconds <n>]"; anything else is an error.
export function parseArgs(argv) {
  const out = { seconds: 60 };
  for (let i = 0; i < argv.length; i += 2) {
    const name = argv[i];
    const value = argv[i + 1];
    if ((name !== "--app" && name !== "--seconds") || value === undefined) {
      throw new Error(`unexpected argument: ${name}`);
    }
    out[name.slice(2)] = name === "--seconds" ? Number(value) : value;
  }
  if (!out.app) throw new Error("missing --app");
  if (!(out.seconds > 0)) throw new Error("--seconds must be a positive number");
  return out;
}

// The environment the app is started with: ours, minus every variable that points it at a
// test address, test token or test update feed.
export function cleanEnv(env) {
  return Object.fromEntries(Object.entries(env).filter(([key]) => !key.startsWith("PARATROOPER_MAC_")));
}

// True when text holds a line that is the window-shown event (a timestamp, then the event).
export function showsWindow(text) {
  return text.split("\n").some((line) => line.endsWith(` ${SHOWN}`));
}

function logLength() {
  return existsSync(LOG) ? statSync(LOG).size : 0;
}

// What the log gained since `start`. A log moved aside meanwhile is read from its beginning.
function logSince(start) {
  if (!existsSync(LOG)) return "";
  const size = statSync(LOG).size;
  const from = size < start ? 0 : start;
  const buffer = Buffer.alloc(size - from);
  const fd = openSync(LOG, "r");
  try {
    readSync(fd, buffer, 0, buffer.length, from);
  } finally {
    closeSync(fd);
  }
  return buffer.toString("utf8");
}

async function stop(child) {
  if (child.exitCode !== null || child.signalCode !== null) return;
  child.kill("SIGTERM");
  for (let i = 0; i < 40 && child.exitCode === null && child.signalCode === null; i++) {
    await sleep(100);
  }
  if (child.exitCode === null && child.signalCode === null) child.kill("SIGKILL");
}

// Returns a plain sentence and whether the check passed.
async function startCheck({ app, seconds }) {
  const program = join(app, "Contents", "MacOS", "Paratrooper");
  if (!existsSync(program)) return { ok: false, text: `there is no program at ${program}` };
  const start = logLength();
  const child = spawn(program, [], { env: cleanEnv(process.env), stdio: "ignore" });
  const killOnExit = () => child.kill("SIGKILL");
  process.on("exit", killOnExit);
  let spawnError = null;
  child.on("error", (error) => {
    spawnError = error;
  });
  try {
    const deadline = Date.now() + seconds * 1000;
    while (Date.now() < deadline) {
      if (spawnError) return { ok: false, text: `the app could not be started: ${spawnError.message}` };
      if (child.exitCode !== null || child.signalCode !== null) {
        return { ok: false, text: `the app exited before showing its window (${child.exitCode ?? child.signalCode})` };
      }
      if (showsWindow(logSince(start))) break;
      await sleep(250);
    }
    if (!showsWindow(logSince(start))) {
      return { ok: false, text: `the app showed no window within ${seconds} seconds (no "${SHOWN}" line in the shell log)` };
    }
    await sleep(STAY_MS);
    if (child.exitCode !== null || child.signalCode !== null) {
      return { ok: false, text: `the app showed its window and then exited (${child.exitCode ?? child.signalCode})` };
    }
    return { ok: true, text: "the app showed its window and was still running five seconds later" };
  } finally {
    await stop(child);
    process.off("exit", killOnExit);
  }
}

const isMain = process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href;
if (isMain) {
  let args;
  try {
    args = parseArgs(process.argv.slice(2));
  } catch (error) {
    console.error(`start-check: ${error.message}`);
    console.error("usage: node scripts/start-check.mjs --app <path to Paratrooper.app> [--seconds 60]");
    process.exit(2);
  }
  const result = await startCheck(args);
  console.log(`start-check: ${result.ok ? "pass" : "FAIL"}: ${result.text}`);
  process.exit(result.ok ? 0 : 1);
}
