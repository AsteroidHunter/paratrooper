# Paratrooper for the Mac

A small Mac app (a Tauri shell) that opens your own Paratrooper in a window of its own, with
banners and a Dock badge for new replies, Open at Login, and updates that arrive by themselves.
It holds no data: the page, the chat and the token are your hosted Paratrooper's, as in a
browser tab.

It needs your Paratrooper at version 0.3.172 or newer. An older one shows the iPhone's install
steps in the window instead of the sign-in.

The Mac app's version is its own and is not the phone page's `APP_VERSION`. It lives in
`src-tauri/tauri.conf.json`, and `src-tauri/Cargo.toml` and `package.json` are kept equal to it
(a test checks that they are).

## Building on a Mac

You need Rust 1.94 or newer through rustup, Xcode, and node 22.

```
cd mac
npm ci
npx tauri build --debug --bundles app          # the app, in src-tauri/target/debug/bundle/macos/
cd src-tauri
cargo fmt --check && cargo clippy --all-targets --locked -- -D warnings && cargo test --locked
cd ..
node scripts/check-bundle.mjs src-tauri/target/debug/bundle/macos/Paratrooper.app
node scripts/start-check.mjs --app <a copy of that Paratrooper.app>
```

`check-bundle` reads the built app back (name, version, system floor, the local network
exception, the signature) and says in plain words what is wrong. `start-check` opens the app
once and fails if its window never shows or it does not stay running. Builds on a Mac are signed
ad hoc. Releases are made only on GitHub.

## Releasing on GitHub

`.github/workflows/release-mac.yml` makes every release, on GitHub's macOS runners. Nothing in it
has run yet. It runs only when you start it, and merging it starts nothing. A tag deploys
nothing to Render.

### 1. What it does

Two ways to start it: push a tag `mac-v<version>` (a real release), or "Run workflow" (a
practice run).

1. `check` (a real release only enforces it): the tag equals the version in `tauri.conf.json`
   and the tagged commit is on build-v0.
2. `sign` waits for the first approval. It then compiles the universal app (Apple silicon and
   Intel) with no secret in reach, and only after that puts your certificate in a temporary
   keychain and bundles, signs, notarizes and staples the app and the disk image. It removes
   the keychain and the key files, then checks everything (both chips in the binary, the
   signature, Gatekeeper, the disk image's contents) and opens the app once. A real release then
   gets a draft release `mac-v<version>` holding the disk image and `SHA256SUMS`. A practice
   run gets a draft `mac-practice-<version>-run<n>` with the same two files, and the
   `mac-updates` release is never read or changed.
3. `intel-check` opens the signed app on an Intel runner and runs Gatekeeper's checks there.
4. `feed` (real releases only) waits for the second approval, the one that makes installed
   copies update. It replaces three files on the standing pre-release `mac-updates`: the update
   archive, the disk image, then `latest.json` last, each checked at its public address.
5. `cleanup` deletes the staging draft the jobs pass files through. No build output is kept as
   a workflow artifact, because anyone signed in to GitHub can download one from a public
   repository.

Publishing the draft `mac-v<version>` is a separate step you do by hand, after you write its
notes.

### 2. Once: the environment

On GitHub, the repository's Settings, Environments: make an environment `mac-release` with
yourself as required reviewer and "Prevent self-review" left off (you both start and approve
every run). Limit its deployment branches and tags to tags `mac-v*` and the branches a practice
run starts from (build-v0, and main if you run from there).

### 3. Once: the environment's eight secrets

Set each from a terminal with `gh secret set <NAME> --env mac-release`, with the value piped or
read from a file so it never lands in your shell history:

| Secret | What it is, and how to set it |
| --- | --- |
| `PARATROOPER_CERT_P12_BASE64` | the Developer ID Application certificate for team G5L8PW7U7P with its private key, exported from Keychain Access as a `.p12`: `base64 -i <file>.p12 \| gh secret set PARATROOPER_CERT_P12_BASE64 --env mac-release` |
| `PARATROOPER_CERT_PASSWORD` | the password you chose at export |
| `PARATROOPER_KEYCHAIN_PASSWORD` | a new random one: `openssl rand -base64 32 \| gh secret set PARATROOPER_KEYCHAIN_PASSWORD --env mac-release` |
| `PARATROOPER_NOTARY_KEY` | the App Store Connect API key file's text: `gh secret set PARATROOPER_NOTARY_KEY --env mac-release < AuthKey_<id>.p8` |
| `PARATROOPER_NOTARY_KEY_ID` | that key's id |
| `PARATROOPER_NOTARY_ISSUER` | the issuer id shown beside the key |
| `PARATROOPER_UPDATER_KEY` | `gh secret set PARATROOPER_UPDATER_KEY --env mac-release < ~/.tauri/paratrooper-mac-updater.key` |
| `PARATROOPER_UPDATER_KEY_PASSWORD` | `security find-generic-password -s paratrooper-mac-updater -w \| gh secret set PARATROOPER_UPDATER_KEY_PASSWORD --env mac-release` |

GitHub never gives a secret back, so another project's secrets cannot be read and copied over:
the certificate and the notary key come from your own copies, or are made again in your Apple
developer account.

### 4. Back up the updater key

Back up `~/.tauri/paratrooper-mac-updater.key` and its keychain password (service
`paratrooper-mac-updater`) somewhere safe. GitHub never gives a secret back, and losing the key
strands every installed copy: only an update signed with it is accepted by the apps already
installed.

### 5. A practice run first

Actions, release-mac, Run workflow, on build-v0. GitHub offers "Run workflow" only for a
workflow on the repository's default branch, `main`, so this waits until `main` carries the
workflow. Approve it, download the disk image from the draft `mac-practice-...`, open it on a
Mac and check it opens with no warning, then delete the draft.

### 6. A release

1. Put the new version in the three files (`tauri.conf.json`, `src-tauri/Cargo.toml`,
   `package.json`), commit it and push it on build-v0. Every push of build-v0 redeploys the web
   service, since `render.yaml` has no build filter; a commit that changes only `mac/` can carry
   `[skip render]` in its message, as the header bot's commits do.
2. `git tag mac-v<version> <that commit>` and `git push origin mac-v<version>`.
3. Approve `sign`.
4. When the draft `mac-v<version>` exists and `intel-check` has passed, approve `feed`, which
   updates installed copies and the download link's file.
5. Write the notes and publish the draft.

If `feed` fails, "Re-run failed jobs" finishes the swap from the same files.

### 7. The download link

Newcomers get `https://github.com/AsteroidHunter/paratrooper/releases/download/mac-updates/Paratrooper.dmg`.
Each version's `SHA256SUMS` (on its release) lets anyone check the disk image.

### 8. Not provable before the first run

These are assumptions until your practice run shows them true:

- That the runner's `codesign` finds the certificate in the temporary keychain, and that Apple's
  notary service accepts a submission from a runner.
- That the bundler builds the universal app's disk image on a runner (it lays one out through
  the Finder), and that it signs and notarizes the image; where it does not, the workflow signs
  and notarizes the image itself.
- That `tauri bundle` makes the signed app, the disk image and the update archive from the app
  `tauri build --no-bundle` compiled, for the universal build as well. It was proved here for
  Apple silicon only, signed ad hoc.
- That a GitHub macOS runner can open the app and show its window, on Apple silicon and on
  Intel, and that the Intel runner's Gatekeeper accepts the unpacked archive.
- That a draft release accepts uploads and downloads through the API the way the staging script
  makes them, and that a renamed release file keeps its content.
- That the exact words `check-bundle --release` looks for in the tools' output (the Developer ID
  line, the hardened runtime flag, "Notarized Developer ID") are what the runner prints.
