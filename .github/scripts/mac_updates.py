#!/usr/bin/env python3
"""Replace the three files the Mac app and its newcomers read, on the GitHub release
tagged `mac-updates`, without a moment in which an installed copy reads an update
file (latest.json) that points at an archive that is missing or is the wrong one.

    mac_updates.py --repo ACCOUNT/NAME --dir FOLDER --sums FILE --version V

FOLDER holds Paratrooper.app.tar.gz, its signature file Paratrooper.app.tar.gz.sig,
Paratrooper.dmg and latest.json; FILE is the build's own SHA-256 list ("<hash>  <name>"
per line, what `shasum -a 256` writes). GitHub deletes a same-named file before an
upload and gives its address a 404 until the new one lands, so each file is uploaded
under a temporary name, checked, and only then put in its old one's place:

  1. every file is checked against the list, and latest.json against the build: its
     version is V, and both platforms (darwin-aarch64 and darwin-x86_64) name this
     release's address for Paratrooper.app.tar.gz (the repository compared without
     case) and carry the text of the .sig file as their signature;
  2. Paratrooper.app.tar.gz, then Paratrooper.dmg: uploaded as <name>.new.<ext>,
     downloaded from its public address and compared with the list, then the old file
     is deleted and the new one renamed into its name at once, then downloaded under
     that name and compared again;
  3. only after both are in place and checked, latest.json the same way.

GitHub keeps the answer a download address gave and gives it again for a while,
whatever happens to the file: a 404 for about a minute, a file's link for about
two. An address asked for before its file existed (the look below for a file a
stopped run already put in place) goes on answering 404 for up to a minute
after the file is renamed into it, and a replaced file's address can go on
sending the old file's link for up to two. So each comparison asks the public
address again for up to five minutes, and passes only when the address
installed copies read serves the build's bytes.

Any failure stops there and leaves latest.json as it was. Running it again with the
same files from any halfway state finishes the swap: a file whose public address
already serves the build's bytes is skipped, a temporary file left by a stopped run
is cleared. It does nothing unless it is run by a push of a tag named mac-v...
(GITHUB_EVENT_NAME and GITHUB_REF), so a practice run cannot reach the release the
installed copies read. The gh command does the talking (GH names another one);
nothing is printed but file names. Standard library only.
"""

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

UPDATE_TAG = "mac-updates"
UPDATE_TITLE = "Paratrooper for Mac: updates"
ARCHIVE = "Paratrooper.app.tar.gz"
SIGNATURE = ARCHIVE + ".sig"
DISK_IMAGE = "Paratrooper.dmg"
FEED = "latest.json"
PLATFORMS = ("darwin-aarch64", "darwin-x86_64")
# the swapped files, in the order they are swapped: the feed always last
SWAPPED = (ARCHIVE, DISK_IMAGE, FEED)
TAG_PREFIX = "refs/tags/mac-v"
# GitHub gives a download address's last answer again for up to two minutes (above):
# asked 21 times, 15 seconds apart, an address has five minutes to serve the file
FETCH_TRIES = 21
FETCH_WAIT = 15
RENAME_TRIES = 3
RENAME_WAIT = 3


class Stop(Exception):
    """A reason to stop, said in one line."""


def temporary(name):
    """Paratrooper.dmg becomes Paratrooper.new.dmg and Paratrooper.app.tar.gz becomes
    Paratrooper.app.new.tar.gz (the extension is kept, so the file is served with the
    type its name says)."""
    if name.endswith(".tar.gz"):
        return f"{name[: -len('.tar.gz')]}.new.tar.gz"
    stem, dot, ext = name.rpartition(".")
    return f"{stem}.new.{ext}" if dot else f"{name}.new"


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def read_sums(file):
    sums = {}
    for line in Path(file).read_text().splitlines():
        if line.strip():
            digest, _, name = line.strip().partition(" ")
            sums[name.strip().lstrip("*")] = digest
    return sums


class Hub:
    """What the job does on GitHub, through the gh command."""

    def __init__(self, repo, gh=None):
        self.repo = repo
        self.gh = gh or os.environ.get("GH") or shutil.which("gh") or "gh"

    def _run(self, *args, check=True):
        done = subprocess.run([self.gh, *args], capture_output=True, text=True)
        if check and done.returncode != 0:
            second = args[1] if len(args) > 1 else ""
            raise Stop(f"gh {args[0]} {second} failed: {done.stderr.strip()[-300:]}")
        return done

    def release(self):
        done = self._run("api", f"repos/{self.repo}/releases/tags/{UPDATE_TAG}", check=False)
        if done.returncode == 0:
            return json.loads(done.stdout)
        if "Not Found" in done.stderr or "404" in done.stderr:
            return None
        raise Stop(
            f"the release tagged {UPDATE_TAG} could not be read: {done.stderr.strip()[-300:]}"
        )

    def create(self):
        # No target_commitish on purpose: GitHub refuses the job's own token a release whose named
        # commit changes workflow files against the default branch. With none named it checks the
        # default branch's head. The app reads this release's files by address, so its commit
        # does not matter.
        self._run(
            "api", "-X", "POST", f"repos/{self.repo}/releases",
            "-f", f"tag_name={UPDATE_TAG}", "-f", f"name={UPDATE_TITLE}", "-f", "body=",
            "-F", "draft=false", "-F", "prerelease=true", "-f", "make_latest=false",
        )

    def upload(self, path):
        self._run("release", "upload", UPDATE_TAG, str(path), "--repo", self.repo, "--clobber")

    def delete(self, asset_id):
        self._run("api", "-X", "DELETE", f"repos/{self.repo}/releases/assets/{asset_id}")

    def rename(self, asset_id, name):
        self._run(
            "api", "-X", "PATCH", f"repos/{self.repo}/releases/assets/{asset_id}",
            "-f", f"name={name}",
        )

    def fetch(self, url):
        with urllib.request.urlopen(url, timeout=120) as got:
            return got.read()


def address(repo, name):
    return f"https://github.com/{repo}/releases/download/{UPDATE_TAG}/{name}"


def same_address(url, repo):
    """True when url is this release's address for the archive. The repository is compared
    without case (GitHub's own is not case sensitive); the rest must match exactly."""
    want = address(repo, ARCHIVE)
    head = want[: -len(f"{UPDATE_TAG}/{ARCHIVE}")]
    return isinstance(url, str) and url[: len(head)].lower() == head.lower() and (
        url[len(head):] == f"{UPDATE_TAG}/{ARCHIVE}"
    )


def check_feed(repo, folder, version):
    """latest.json must be the one that pairs with this archive and signature."""
    try:
        body = json.loads((Path(folder) / FEED).read_text())
        platforms = body["platforms"]
        found = body["version"]
    except (ValueError, KeyError, TypeError):
        raise Stop(f"{FEED} is not an update file in the form the app reads") from None
    if found != version:
        raise Stop(f"{FEED} names version {found}, not {version}")
    signature = (Path(folder) / SIGNATURE).read_text().strip()
    for platform in PLATFORMS:
        entry = platforms.get(platform) if isinstance(platforms, dict) else None
        if not isinstance(entry, dict):
            raise Stop(f"{FEED} has no entry for {platform}")
        if not same_address(entry.get("url"), repo):
            raise Stop(f"{FEED} does not point at {address(repo, ARCHIVE)} for {platform}")
        if str(entry.get("signature", "")).strip() != signature:
            raise Stop(f"{FEED} carries a signature for {platform} that is not {SIGNATURE}'s")


def prepare(repo, folder, sums, version):
    """Everything checked before anything is uploaded."""
    for name in (*SWAPPED, SIGNATURE):
        file = Path(folder) / name
        if not file.is_file():
            raise Stop(f"{name} is not in {folder}")
        if name not in sums:
            raise Stop(f"{name} is not in the build's list of hashes")
        if sha256(file.read_bytes()) != sums[name]:
            raise Stop(f"{name} is not the file the build made (its SHA-256 differs from the list)")
    check_feed(repo, folder, version)


def put_in_place(hub, repo, folder, name, sums, sleep):
    """One file: uploaded under a temporary name and checked there, then the old
    one deleted and the new one renamed into its place at once, then checked."""
    temp = temporary(name)
    try:
        if sha256(hub.fetch(address(repo, name))) == sums[name]:
            print(f"already in place: {name}")  # a run that stopped halfway did this one
            return
    except Exception:
        pass
    release = hub.release()
    for asset in release["assets"]:
        if asset["name"] == temp:  # left by a run that stopped
            hub.delete(asset["id"])
    with tempfile.TemporaryDirectory() as scratch:
        staged = Path(scratch) / temp
        shutil.copyfile(Path(folder) / name, staged)
        hub.upload(staged)
    assets = {asset["name"]: asset["id"] for asset in hub.release()["assets"]}
    if temp not in assets:
        raise Stop(f"{temp} did not arrive on the release")
    try:
        check(hub, repo, temp, sums[name], sleep)
    except Stop:
        hub.delete(assets[temp])
        raise
    before = None
    if name in assets:
        try:
            before = hub.fetch(address(repo, name))  # kept, to put back if the swap cannot finish
        except Exception:
            before = None
        hub.delete(assets[name])
    renamed = False
    for attempt in range(RENAME_TRIES):
        try:
            hub.rename(assets[temp], name)
            renamed = True
            break
        except Exception:
            if attempt + 1 < RENAME_TRIES:
                sleep(RENAME_WAIT)
    if not renamed:
        # the address has no file now: put one there at once, so every address
        # still answers. the new file first; the old one if that fails too
        put = put_back(hub, folder, name, before)
        try:
            hub.delete(next(a["id"] for a in hub.release()["assets"] if a["name"] == temp))
        except Exception:
            pass
        if put != "new":
            raise Stop(
                f"{name} could not be renamed into place; "
                + ("the previous file was put back" if put else "nothing could be put back")
            )
    check(hub, repo, name, sums[name], sleep)


def put_back(hub, folder, name, before):
    """Upload a file under its final name when the rename failed: the new one,
    else the one that was there. Returns "new", "previous" or None."""
    for data, which in ((Path(folder) / name).read_bytes(), "new"), (before, "previous"):
        if data is None:
            continue
        try:
            with tempfile.TemporaryDirectory() as scratch:
                (Path(scratch) / name).write_bytes(data)
                hub.upload(Path(scratch) / name)
            return which
        except Exception:
            continue
    return None


def check(hub, repo, name, want, sleep):
    problem = "its bytes differ from the build's"
    for attempt in range(FETCH_TRIES):
        try:
            if sha256(hub.fetch(address(repo, name))) == want:
                return
            problem = "its bytes differ from the build's"
        except Exception as error:  # a 404 while the address settles, or a dropped connection
            code = getattr(error, "code", None)
            problem = (
                f"it could not be downloaded ({type(error).__name__}{f' {code}' if code else ''})"
            )
        if attempt + 1 < FETCH_TRIES:
            sleep(FETCH_WAIT)
    raise Stop(f"{name} on the release is not what the build made: {problem}")


def run(repo, folder, sums_file, version, hub=None, event=None, ref=None, sleep=time.sleep):
    event = os.environ.get("GITHUB_EVENT_NAME", "") if event is None else event
    ref = os.environ.get("GITHUB_REF", "") if ref is None else ref
    if event != "push" or not ref.startswith(TAG_PREFIX):
        raise Stop(
            f"refusing to touch the release tagged {UPDATE_TAG}: this is not a push of a "
            f"tag named mac-v... ({event or 'no event'}, {ref or 'no ref'})"
        )
    hub = hub or Hub(repo)
    sums = read_sums(sums_file)
    prepare(repo, folder, sums, version)
    release = hub.release()
    if release is None:
        hub.create()
        release = hub.release()
    if release is None or release.get("draft") or not release.get("prerelease"):
        raise Stop(f"the release tagged {UPDATE_TAG} must exist as a published pre-release")
    for name in SWAPPED:
        put_in_place(hub, repo, folder, name, sums, sleep)
        print(f"in place: {name}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--repo", required=True)
    parser.add_argument("--dir", required=True)
    parser.add_argument("--sums", required=True)
    parser.add_argument("--version", required=True)
    args = parser.parse_args(argv)
    try:
        run(args.repo, args.dir, args.sums, args.version)
    except Stop as stop:
        print(f"::error::{stop}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
