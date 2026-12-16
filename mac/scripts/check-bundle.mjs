// Reads a built Paratrooper.app back and says in plain words what is wrong with it, so a build
// that lost its name, its system floor, the local-network exception or its signature fails here
// and not on the owner's Mac. Node only, no packages; it uses the macOS tools plutil, codesign,
// spctl and xcrun. Run by hand on a debug build, and by the release workflow (with --release)
// on the notarized app and on the app unpacked from the updater's archive.
//
// usage: node scripts/check-bundle.mjs <path to Paratrooper.app> [--release]
//   without --release: the app must be signed ad hoc (what every build on a Mac is).
//   with --release:    the app must carry the Developer ID of team G5L8PW7U7P, the hardened
//                      runtime, a stapled notarization ticket, and Gatekeeper must name a
//                      notarized Developer ID. Only the release workflow can pass this.
import { execFileSync, spawnSync } from "node:child_process";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const TEAM = "G5L8PW7U7P";
const root = join(dirname(fileURLToPath(import.meta.url)), "..");

// What the Info.plist must say, given the one version tauri.conf.json names.
export function expectedPlist(conf) {
  return {
    CFBundleName: "Paratrooper",
    CFBundleExecutable: "Paratrooper",
    CFBundleIdentifier: conf.identifier,
    CFBundleShortVersionString: conf.version,
    LSMinimumSystemVersion: "14.0",
    LSApplicationCategoryType: "public.app-category.productivity",
  };
}

// The Info.plist's problems, one plain sentence each (an empty list means it is right).
export function plistProblems(info, conf) {
  const problems = [];
  for (const [key, want] of Object.entries(expectedPlist(conf))) {
    if (info[key] !== want) {
      problems.push(`Info.plist ${key} is ${JSON.stringify(info[key])}, expected ${JSON.stringify(want)}`);
    }
  }
  const ats = info.NSAppTransportSecurity;
  const keys = ats && typeof ats === "object" ? Object.keys(ats) : [];
  if (keys.length !== 1 || ats.NSAllowsLocalNetworking !== true) {
    problems.push(
      `Info.plist NSAppTransportSecurity is ${JSON.stringify(ats)}, expected only NSAllowsLocalNetworking set to true`,
    );
  }
  return problems;
}

// The signature's problems, from what `codesign -dvv` printed (it writes to stderr).
export function signatureProblems(details, release) {
  const problems = [];
  const adhoc = /^Signature=adhoc$/m.test(details);
  if (!release) {
    if (!adhoc) problems.push("the app is not signed ad hoc, as every build on a Mac should be");
    return problems;
  }
  if (adhoc) problems.push("the app is signed ad hoc, not with a Developer ID");
  const authority = details.match(/^Authority=Developer ID Application: .*\(([A-Z0-9]+)\)$/m);
  if (!authority) {
    problems.push("the app is not signed with a Developer ID Application certificate");
  } else if (authority[1] !== TEAM) {
    problems.push(`the Developer ID belongs to team ${authority[1]}, expected team ${TEAM}`);
  }
  if (!new RegExp(`^TeamIdentifier=${TEAM}$`, "m").test(details)) {
    problems.push(`the signature names no team ${TEAM}`);
  }
  if (!/^CodeDirectory .*flags=0x[0-9a-f]+\([^)]*\bruntime\b[^)]*\)/m.test(details)) {
    problems.push("the hardened runtime is not turned on");
  }
  return problems;
}

// What `spctl -a -vv -t exec` printed must name a notarized Developer ID of our team.
export function gatekeeperProblems(output) {
  const problems = [];
  if (!/^source=Notarized Developer ID$/m.test(output)) {
    problems.push("Gatekeeper does not call the app a notarized Developer ID");
  }
  if (!new RegExp(`^origin=Developer ID Application: .*\\(${TEAM}\\)$`, "m").test(output)) {
    problems.push(`Gatekeeper does not name a Developer ID of team ${TEAM}`);
  }
  return problems;
}

function run(program, args) {
  const done = spawnSync(program, args, { encoding: "utf8" });
  return { ok: done.status === 0, text: `${done.stdout ?? ""}${done.stderr ?? ""}` };
}

function check(app, release) {
  const problems = [];
  const conf = JSON.parse(readFileSync(join(root, "src-tauri", "tauri.conf.json"), "utf8"));
  let info = null;
  try {
    info = JSON.parse(
      execFileSync("plutil", ["-convert", "json", "-o", "-", join(app, "Contents", "Info.plist")], {
        encoding: "utf8",
      }),
    );
  } catch {
    problems.push(`could not read ${join(app, "Contents", "Info.plist")}`);
  }
  if (info) problems.push(...plistProblems(info, conf));

  const verify = run("codesign", ["--verify", "--deep", "--strict", app]);
  if (!verify.ok) {
    problems.push(`the signature does not verify: ${verify.text.trim().split("\n").pop()}`);
  }
  const details = run("codesign", ["-dvv", app]);
  if (details.ok) {
    problems.push(...signatureProblems(details.text, release));
  } else {
    problems.push("could not read the app's signature");
  }

  if (release) {
    if (!run("xcrun", ["stapler", "validate", app]).ok) {
      problems.push("the app has no stapled notarization ticket");
    }
    const gate = run("spctl", ["-a", "-vv", "-t", "exec", app]);
    if (!gate.ok) problems.push("Gatekeeper refuses the app");
    problems.push(...gatekeeperProblems(gate.text));
  }
  return problems;
}

const isMain = process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href;
if (isMain) {
  const args = process.argv.slice(2);
  const release = args.includes("--release");
  const paths = args.filter((a) => a !== "--release");
  if (paths.length !== 1 || paths.some((p) => p.startsWith("--"))) {
    console.error("usage: node scripts/check-bundle.mjs <path to Paratrooper.app> [--release]");
    process.exit(2);
  }
  const problems = check(paths[0], release);
  if (problems.length > 0) {
    for (const problem of problems) console.error(`check-bundle: ${problem}`);
    process.exit(1);
  }
  console.log(`check-bundle: ${paths[0]} is right${release ? " for a release" : ""}`);
}
