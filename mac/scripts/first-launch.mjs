// Build step for the first-launch page: empties mac/first-launch-dist/ and copies the page into
// it, together with the hosted page's logo, so the bundled page and the hosted one share one
// image instead of a second copy kept in step by hand. Node only, no packages; it runs as the
// Tauri build's beforeBuildCommand (and beforeDevCommand), from the mac/ folder.
import { cpSync, mkdirSync, rmSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const root = join(dirname(fileURLToPath(import.meta.url)), "..");
const out = join(root, "first-launch-dist");

rmSync(out, { recursive: true, force: true });
mkdirSync(out, { recursive: true });
cpSync(join(root, "first-launch"), out, { recursive: true });
cpSync(join(root, "..", "pwa", "public", "topbar-logo.png"), join(out, "topbar-logo.png"));
console.log(`first-launch page copied to ${out}`);
