// Writes the updater's static feed file (latest.json) for one release build's updater files.
// The installed app asks this file for the newest version; it names the version, the notes, the
// date, and for each Mac platform the address of the signed .app.tar.gz and the contents of its
// .sig file. Tauri builds one universal app, so both Mac platforms point at the same file.
// Node only, no packages. Used by the local feed test (a throwaway key) and by the release.
//
// usage: node scripts/feed.mjs --version <v> --notes <text> --url <tar.gz address>
//                              --sig <.sig file> --out <latest.json>
import { readFileSync, writeFileSync } from "node:fs";

const REQUIRED = ["version", "notes", "url", "sig", "out"];

// Reads "--name value" pairs; anything else is an error, so a typo never writes a wrong feed.
export function parseArgs(argv) {
  const out = {};
  for (let i = 0; i < argv.length; i += 2) {
    const name = argv[i];
    const value = argv[i + 1];
    if (!name.startsWith("--") || value === undefined) {
      throw new Error(`unexpected argument: ${name}`);
    }
    out[name.slice(2)] = value;
  }
  for (const key of REQUIRED) {
    if (!(key in out)) throw new Error(`missing --${key}`);
  }
  return out;
}

// The feed as an object. `signature` is the .sig file's text, as the updater reads it.
export function feed({ version, notes, url, signature, date }) {
  const platform = { signature, url };
  return {
    version,
    notes,
    pub_date: date.toISOString(),
    platforms: {
      "darwin-aarch64": { ...platform },
      "darwin-x86_64": { ...platform },
    },
  };
}

const isMain = process.argv[1] && import.meta.url === new URL(`file://${process.argv[1]}`).href;
if (isMain) {
  try {
    const args = parseArgs(process.argv.slice(2));
    const signature = readFileSync(args.sig, "utf8").trim();
    const json = feed({
      version: args.version,
      notes: args.notes,
      url: args.url,
      signature,
      date: new Date(),
    });
    writeFileSync(args.out, `${JSON.stringify(json, null, 2)}\n`);
  } catch (error) {
    console.error(`feed.mjs: ${error.message}`);
    process.exit(1);
  }
}
