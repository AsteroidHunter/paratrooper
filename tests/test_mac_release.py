"""Tests for the two scripts the Mac release workflow runs
(``.github/scripts/mac_staging.py`` and ``.github/scripts/mac_updates.py``).

Nothing here can reach GitHub or the network. An autouse fixture points the ``GH``
variable at a stand-in ``gh`` in the test's own folder (it fails loudly and says so,
so a test that reached for the real one is seen at once), makes the scripts' download
function and ``urllib`` refuse, and clears the workflow's event variables. The tests
that exercise the staging draft and the swap of the ``mac-updates`` files use small
in-memory stand-ins for GitHub that behave as it does where it matters: an upload
under a name that is taken replaces it (the old file goes first), a name that is not
there answers 404, and every call is written down in order.
"""

import contextlib
import datetime
import hashlib
import importlib.util
import io
import json
import os
import stat
import urllib.error
import urllib.request
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / ".github" / "scripts"


def _load(filename, name):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ms = _load("mac_staging.py", "mac_staging_under_test")
mu = _load("mac_updates.py", "mac_updates_under_test")

REPO = "someone/paratrooper"
TAG_REF = "refs/tags/mac-v1.1.0"
ARCHIVE = "Paratrooper.app.tar.gz"
SIG = "Paratrooper.app.tar.gz.sig"
DMG = "Paratrooper.dmg"
FEED = "latest.json"
SWAPPED = [ARCHIVE, DMG, FEED]


@pytest.fixture(autouse=True)
def no_github(tmp_path, monkeypatch):
    """Every test runs with a stand-in gh, no network and no workflow variables."""
    fake = tmp_path / "fake-bin" / "gh"
    fake.parent.mkdir()
    fake.write_text("#!/bin/sh\necho 'the test reached the real gh' >&2\nexit 97\n")
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("GH", str(fake))
    monkeypatch.delenv("GITHUB_EVENT_NAME", raising=False)
    monkeypatch.delenv("GITHUB_REF", raising=False)

    def refuse(*args, **kwargs):
        raise AssertionError("a test reached the network")

    monkeypatch.setattr(mu.Hub, "fetch", refuse)
    monkeypatch.setattr(urllib.request, "urlopen", refuse)
    monkeypatch.setattr(mu.time, "sleep", refuse)


# ---- the staging draft ------------------------------------------------------------------


class FakeStagingGh:
    """GitHub's release API as the staging script uses it, kept in memory."""

    def __init__(self, makes_draft=True):
        self.releases = {
            7: {
                "id": 7,
                "draft": False,
                "name": "mac-v1.0.0",
                "assets": [],
                "created_at": "2026-01-01T00:00:00Z",
            }
        }
        self.next = 100
        self.makes_draft = makes_draft
        self.calls = []

    def __call__(self, *args):
        self.calls.append(args)
        words = list(args)
        route = next(w for w in words if w.startswith(("repos/", "https://")))
        posting = "-X" in words and words[words.index("-X") + 1] == "POST"
        if posting and route.endswith("/releases"):
            fields = {
                w.split("=", 1)[0]: w.split("=", 1)[1]
                for w in words
                if "=" in w and not w.startswith(("repos", "http"))
            }
            self.next += 1
            made = {"id": self.next, "draft": self.makes_draft, "name": fields["name"]}
            self.releases[self.next] = {**made, "assets": []}
            return json.dumps(made).encode()
        if "uploads.github.com" in route:
            rid = int(route.split("/releases/")[1].split("/")[0])
            name = route.split("name=")[1]
            given = words[words.index("--input") + 1]
            # a path, so gh sends the length; GitHub refuses a chunked upload
            assert given != "-", "an upload read from standard input goes chunked"
            self.next += 1
            asset = {"id": self.next, "name": name, "data": Path(given).read_bytes()}
            self.releases[rid]["assets"].append(asset)
            return b"{}"
        if "-X" in words and words[words.index("-X") + 1] == "DELETE":
            del self.releases[int(route.rsplit("/", 1)[1])]
            return b""
        if "/releases/assets/" in route:
            aid = int(route.rsplit("/", 1)[1])
            return next(
                a["data"] for r in self.releases.values() for a in r["assets"] if a["id"] == aid
            )
        if route.endswith("releases?per_page=100"):
            return json.dumps(list(self.releases.values())).encode()
        shown = self.releases[int(route.rsplit("/", 1)[1])]
        listed = [{"id": a["id"], "name": a["name"]} for a in shown["assets"]]
        return json.dumps({**shown, "assets": listed}).encode()


def test_staging_files_go_through_a_draft_and_back_unchanged_and_the_draft_is_deleted(tmp_path):
    """A file uploaded to a staging draft comes back byte for byte, and the draft can go."""
    gh = FakeStagingGh()
    rid = ms.create("o/r", "mac-staging-42", gh=gh)
    assert gh.releases[rid]["draft"] is True
    (tmp_path / "a.tar.gz").write_bytes(b"\x00zip\xff" * 1000)
    (tmp_path / "b.json").write_text("{}")
    ms.upload("o/r", rid, [tmp_path / "a.tar.gz", tmp_path / "b.json"], gh=gh)
    ms.download("o/r", rid, tmp_path / "back", gh=gh)
    assert (tmp_path / "back" / "a.tar.gz").read_bytes() == (tmp_path / "a.tar.gz").read_bytes()
    assert (tmp_path / "back" / "b.json").read_text() == "{}"
    ms.delete("o/r", rid, gh=gh)
    assert rid not in gh.releases


def test_staging_names_no_commit_for_the_draft():
    """The draft is made without a target commit, which GitHub would refuse the job's token."""
    gh = FakeStagingGh()
    ms.create("o/r", "mac-staging-42", gh=gh)
    assert "target_commitish" not in " ".join(" ".join(call) for call in gh.calls)


def test_staging_refuses_a_name_that_is_not_mac_staging():
    """Only drafts named mac-staging-... are ever made, so a real release name is refused."""
    for name in ("mac-v1.0.0", "staging-1", "mac-updates", ""):
        gh = FakeStagingGh()
        with pytest.raises(ms.Stop):
            ms.create("o/r", name, gh=gh)
        assert gh.calls == []


def test_staging_refuses_an_answer_that_is_not_a_draft():
    """If GitHub answers a create with a published release, the script stops."""
    with pytest.raises(ms.Stop):
        ms.create("o/r", "mac-staging-1", gh=FakeStagingGh(makes_draft=False))


def test_staging_never_touches_a_published_or_other_release(tmp_path):
    """Upload, download and delete refuse a published release and a draft not named so."""
    gh = FakeStagingGh()
    (tmp_path / "a.tar.gz").write_bytes(b"x")
    for act in (
        lambda: ms.upload("o/r", 7, [tmp_path / "a.tar.gz"], gh=gh),
        lambda: ms.download("o/r", 7, tmp_path / "d", gh=gh),
        lambda: ms.delete("o/r", 7, gh=gh),
    ):
        with pytest.raises(ms.Stop):
            act()
    assert 7 in gh.releases
    assert gh.releases[7]["assets"] == []
    gh.releases[8] = {"id": 8, "draft": True, "name": "mac-practice-1-run1", "assets": []}
    with pytest.raises(ms.Stop):
        ms.delete("o/r", 8, gh=gh)
    gh.releases[9] = {"id": 9, "draft": True, "name": "staging-5", "assets": []}  # another app's
    with pytest.raises(ms.Stop):
        ms.delete("o/r", 9, gh=gh)
    assert 8 in gh.releases and 9 in gh.releases


def test_staging_sweep_deletes_only_old_mac_staging_drafts():
    """The sweep removes old drafts named mac-staging-..., and nothing else."""
    gh = FakeStagingGh()
    now = datetime.datetime(2026, 11, 30, tzinfo=datetime.UTC)

    def draft(rid, name, made, is_draft=True):
        return {"id": rid, "draft": is_draft, "name": name, "assets": [], "created_at": made}

    gh.releases.update(
        {
            20: draft(20, "mac-staging-1", "2026-11-01T00:00:00Z"),  # old
            21: draft(21, "mac-staging-2", "2026-11-28T00:00:00Z"),  # recent
            22: draft(22, "mac-practice-1.0.0-run3", "2026-01-01T00:00:00Z"),
            23: draft(23, "mac-staging-3", "2026-01-01T00:00:00Z", is_draft=False),
            24: draft(24, "mac-staging-4", "2026-01-01T00:00:00Z"),  # old but kept by id
            25: draft(25, "staging-9", "2026-01-01T00:00:00Z"),  # another app's staging draft
        }
    )
    gone = ms.sweep("o/r", 14, keep=24, gh=gh, now=now)
    assert gone == [20]
    assert sorted(gh.releases) == [7, 21, 22, 23, 24, 25]


def test_staging_talks_through_the_program_gh_names_and_prints_no_token(
    tmp_path, monkeypatch, capsys
):
    """GH names the program that is run; the token in the environment is never printed."""
    log = tmp_path / "calls.log"
    fake = tmp_path / "fake-bin" / "gh2"
    fake.write_text(
        "#!/bin/sh\n"
        f'echo "$@" >> {log}\n'
        'echo \'{"id": 5, "draft": true, "name": "mac-staging-3", "assets": []}\'\n'
    )
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("GH", str(fake))
    monkeypatch.setenv("GH_TOKEN", "never-print-this-token")
    assert ms.main(["create", "--repo", "o/r", "--name", "mac-staging-3", "--sha", "abc"]) == 0
    out = capsys.readouterr()
    assert out.out.strip() == "5"
    assert "never-print-this-token" not in out.out + out.err
    assert "repos/o/r/releases" in log.read_text()


def test_staging_reports_a_failed_gh_as_an_error_line_and_exit_one(capsys):
    """When gh fails the script prints one ::error:: line and exits 1."""
    assert ms.main(["delete", "--repo", "o/r", "--id", "5"]) == 1
    assert "::error::gh api failed" in capsys.readouterr().err


# ---- the swap of the mac-updates files ----------------------------------------------------


def good_feed(version, repo=REPO, signature="SIGNATURE-TEXT"):
    entry = {"signature": signature, "url": mu.address(repo, ARCHIVE)}
    return {
        "version": version,
        "notes": f"Paratrooper for Mac {version}",
        "pub_date": "2026-12-15T00:00:00.000Z",
        "platforms": {"darwin-aarch64": dict(entry), "darwin-x86_64": dict(entry)},
    }


class FakeGitHub:
    """The mac-updates release, in memory, with every call written down in order."""

    def __init__(self, exists=True, prerelease=True, draft=False):
        self.assets = {}  # id -> [name, bytes]
        self.next = 1
        self.log = []
        self.exists = exists
        self.flags = {"prerelease": prerelease, "draft": draft}
        self.created = False
        self.corrupt = set()  # names whose bytes arrive changed

    def by_name(self, name):
        return next((i for i, a in self.assets.items() if a[0] == name), None)

    def content(self, name):
        return self.assets[self.by_name(name)][1]

    def names(self):
        return sorted(a[0] for a in self.assets.values())

    def seed(self, name, data):
        self.assets[self.next] = [name, data]
        self.next += 1

    def release(self):
        self.log.append("release")
        if not self.exists:
            return None
        listed = [{"id": i, "name": a[0]} for i, a in self.assets.items()]
        return {**self.flags, "assets": listed}

    def create(self):
        self.log.append("create")
        self.created = True
        self.exists = True

    def upload(self, path):
        name = Path(path).name
        self.log.append(f"upload {name}")
        old = self.by_name(name)
        if old is not None:  # --clobber: the old file goes first
            self.log.append(f"clobber-delete {name}")
            del self.assets[old]
        data = Path(path).read_bytes()
        if name in self.corrupt:
            data = data + b"x"
        self.seed(name, data)

    def delete(self, asset_id):
        self.log.append(f"delete {self.assets[asset_id][0]}")
        del self.assets[asset_id]

    def rename(self, asset_id, name):
        self.log.append(f"rename {self.assets[asset_id][0]} -> {name}")
        if self.by_name(name) is not None:
            raise mu.Stop("422: name taken")
        self.assets[asset_id][0] = name

    def fetch(self, url):
        name = url.rsplit("/", 1)[1]
        self.log.append(f"fetch {name}")
        found = self.by_name(name)
        if found is None:
            raise OSError("404")
        return self.assets[found][1]


class CachingGitHub(FakeGitHub):
    """GitHub as a release job meets it: the answer a download address gives, a 404 too, is
    given again to every ask for a while, whatever happens to the file meanwhile. A fake clock
    moves only by the script's own waits, so a kept answer lasts as long as it can."""

    KEPT = 130

    def __init__(self, **flags):
        super().__init__(**flags)
        self.now = 0
        self.kept = {}  # name -> (when first asked, bytes or None for a 404)

    def sleep(self, seconds):
        self.now += seconds

    def fetch(self, url):
        name = url.rsplit("/", 1)[1]
        self.log.append(f"fetch {name}")
        answer = self.kept.get(name)
        if answer is None or self.now - answer[0] >= self.KEPT:
            found = self.by_name(name)
            answer = self.kept[name] = (self.now, None if found is None else self.assets[found][1])
        if answer[1] is None:
            missing = urllib.error.HTTPError(url, 404, "Not Found", {}, None)
            missing.close()  # its body is never read
            raise missing
        return answer[1]


def build(tmp_path, version, feed=None, signature="SIGNATURE-TEXT", label=None):
    """The files of a build in a folder, with the build's own list of hashes (five lines, as
    the workflow writes it: the versioned disk image is listed too)."""
    folder = tmp_path / f"build-{label or version}"
    folder.mkdir()
    (folder / ARCHIVE).write_bytes(f"archive {version}".encode())
    (folder / SIG).write_text(signature + "\n")
    (folder / DMG).write_bytes(f"disk image {version}".encode())
    (folder / f"Paratrooper-{version}.dmg").write_bytes(f"disk image {version}".encode())
    body = feed if feed is not None else good_feed(version, signature=signature)
    (folder / FEED).write_text(body if isinstance(body, str) else json.dumps(body))
    names = [ARCHIVE, SIG, DMG, f"Paratrooper-{version}.dmg", FEED]
    lines = [f"{hashlib.sha256((folder / n).read_bytes()).hexdigest()}  {n}" for n in names]
    (folder / "SHA256SUMS").write_text("\n".join(lines) + "\n")
    return folder


def go(hub, folder, version="1.1.0", event="push", ref=TAG_REF, sleep=lambda seconds: None):
    with contextlib.redirect_stdout(io.StringIO()):
        mu.run(
            REPO, str(folder), str(folder / "SHA256SUMS"), version,
            hub=hub, event=event, ref=ref, sleep=sleep,
        )  # fmt: skip


def installed(hub, tmp_path, version, label=None):
    """A release already holding the three files of a version."""
    folder = build(tmp_path, version, label=label or f"installed-{version}")
    for name in SWAPPED:
        hub.seed(name, (folder / name).read_bytes())
    return folder


def feed_uploads(hub):
    return [line for line in hub.log if line.startswith("upload") and FEED.split(".")[0] in line]


def assert_holds(hub, folder):
    for name in SWAPPED:
        assert hub.content(name) == (folder / name).read_bytes(), name
    assert hub.names() == sorted(SWAPPED)


def test_updates_replaces_the_archive_and_the_disk_image_before_latest_json(tmp_path):
    """Each file is uploaded under a temporary name, checked, then swapped in; the feed is last."""
    hub = FakeGitHub()
    installed(hub, tmp_path, "1.0.0")
    new = build(tmp_path, "1.1.0")
    go(hub, new)
    assert_holds(hub, new)
    log = hub.log
    for name in SWAPPED:
        tmp = mu.temporary(name)
        assert log.index(f"upload {tmp}") < log.index(f"fetch {tmp}")
        at = log.index(f"delete {name}")
        assert log.index(f"fetch {tmp}") < at
        assert log[at + 1] == f"rename {tmp} -> {name}"  # nothing between the two
        assert f"fetch {name}" in log[at + 2 :]
    last_before_feed = max(
        i for i, line in enumerate(log) if line in (f"fetch {ARCHIVE}", f"fetch {DMG}")
    )
    first_feed = log.index(f"upload {mu.temporary(FEED)}")
    assert last_before_feed < first_feed
    assert log.index(f"rename {mu.temporary(ARCHIVE)} -> {ARCHIVE}") < log.index(
        f"rename {mu.temporary(DMG)} -> {DMG}"
    )


def test_updates_temporary_names_keep_their_extension():
    """The temporary name keeps .tar.gz, .dmg and .json so each is served as its name says."""
    assert mu.temporary(ARCHIVE) == "Paratrooper.app.new.tar.gz"
    assert mu.temporary(DMG) == "Paratrooper.new.dmg"
    assert mu.temporary(FEED) == "latest.new.json"


def test_updates_first_run_makes_the_pre_release_once_with_its_title(tmp_path):
    """With no mac-updates release yet, one pre-release is made, titled for the app."""
    sent = []

    class Recording(mu.Hub):
        def _run(self, *args, check=True):
            sent.append(args)

    Recording(REPO).create()
    assert len(sent) == 1
    flat = " ".join(sent[0])
    assert "target_commitish" not in flat
    assert "tag_name=mac-updates" in sent[0]
    assert "name=Paratrooper for Mac: updates" in sent[0]
    assert "prerelease=true" in flat and "draft=false" in flat and "make_latest=false" in flat
    hub = FakeGitHub(exists=False)
    new = build(tmp_path, "1.0.0")
    go(hub, new, version="1.0.0")
    assert hub.created
    assert hub.log.count("create") == 1
    assert_holds(hub, new)


def test_updates_do_nothing_on_a_practice_run_or_a_tag_that_is_not_mac_v(tmp_path):
    """Only a push of a mac-v tag reaches mac-updates; nothing at all is asked of GitHub."""
    cases = [
        ("workflow_dispatch", "refs/heads/build-v0"),
        ("workflow_dispatch", TAG_REF),
        ("push", "refs/tags/v1.1.0"),
        ("push", "refs/heads/build-v0"),
        ("push", "refs/tags/mac-staging-1"),
        ("pull_request", TAG_REF),
        ("", ""),
    ]
    for number, (event, ref) in enumerate(cases):
        hub = FakeGitHub()
        installed(hub, tmp_path, "1.0.0", label=f"old-{number}")
        folder = build(tmp_path, "1.1.0", label=f"new-{number}")
        with pytest.raises(mu.Stop):
            go(hub, folder, event=event, ref=ref)
        assert hub.log == [], (event, ref)


def test_updates_read_the_event_and_the_tag_from_the_environment(tmp_path, monkeypatch):
    """With no event given, the script reads GITHUB_EVENT_NAME and GITHUB_REF."""
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")
    monkeypatch.setenv("GITHUB_REF", "refs/heads/build-v0")
    folder = build(tmp_path, "1.1.0")
    code = mu.main(["--repo", REPO, "--dir", str(folder), "--sums",
                    str(folder / "SHA256SUMS"), "--version", "1.1.0"])  # fmt: skip
    assert code == 1


def test_updates_refuse_a_latest_json_that_does_not_match_the_build(tmp_path):
    """A wrong version, address, signature or shape stops the run before anything is sent."""
    wrong_version = good_feed("1.0.9")
    wrong_url = good_feed("1.1.0")
    wrong_url["platforms"]["darwin-aarch64"]["url"] = mu.address(REPO, "Paratrooper.dmg")
    other_repo = good_feed("1.1.0", repo="someone/other")
    other_release = good_feed("1.1.0")
    other_release["platforms"]["darwin-x86_64"]["url"] = other_release["platforms"][
        "darwin-x86_64"
    ]["url"].replace("mac-updates", "mac-v1.1.0")
    wrong_signature = good_feed("1.1.0")
    wrong_signature["platforms"]["darwin-x86_64"]["signature"] = "SOMEONE-ELSES"
    missing_platform = good_feed("1.1.0")
    del missing_platform["platforms"]["darwin-x86_64"]
    cases = {
        "a version that is not the build's": wrong_version,
        "a url for the wrong file": wrong_url,
        "a url on another repository": other_repo,
        "a url on another release": other_release,
        "a signature that is not the .sig file's": wrong_signature,
        "a missing platform": missing_platform,
        "text that is not json": "not json",
        "json that is not a feed": "[]",
    }
    for number, (label, feed) in enumerate(cases.items()):
        hub = FakeGitHub()
        installed(hub, tmp_path, "1.0.0", label=f"old-{number}")
        folder = build(tmp_path, "1.1.0", feed=feed, label=f"bad-{number}")
        with pytest.raises(mu.Stop):
            go(hub, folder)
        assert not [line for line in hub.log if line.split()[0] in
                    ("upload", "delete", "rename", "create")], label  # fmt: skip


def test_updates_compare_the_repository_without_case(tmp_path):
    """GitHub does not tell Paratrooper/paratrooper from paratrooper/Paratrooper."""
    hub = FakeGitHub()
    installed(hub, tmp_path, "1.0.0")
    folder = build(tmp_path, "1.1.0", feed=good_feed("1.1.0", repo="SomeOne/Paratrooper"))
    go(hub, folder)
    assert hub.content(FEED) == (folder / FEED).read_bytes()


def test_updates_refuse_a_file_that_is_not_the_builds(tmp_path):
    """A file whose hash is not the list's, or that is not listed or not there, is refused."""
    for changed in (ARCHIVE, DMG, FEED, SIG):
        hub = FakeGitHub()
        installed(hub, tmp_path, "1.0.0", label=f"old-{changed}")
        folder = build(tmp_path, "1.1.0", label=f"changed-{changed}")
        (folder / changed).write_bytes((folder / changed).read_bytes() + b" changed")
        with pytest.raises(mu.Stop):
            go(hub, folder)
        assert not [line for line in hub.log if line.split()[0] in
                    ("upload", "delete", "rename", "create")], changed  # fmt: skip
    hub = FakeGitHub()
    folder = build(tmp_path, "1.1.0", label="unlisted")
    lines = (folder / "SHA256SUMS").read_text().splitlines()
    (folder / "SHA256SUMS").write_text("\n".join(x for x in lines if DMG not in x) + "\n")
    with pytest.raises(mu.Stop, match="not in the build's list"):
        go(hub, folder)
    (folder / ARCHIVE).unlink()
    with pytest.raises(mu.Stop, match="is not in"):
        go(hub, folder)
    assert hub.log == []


def test_updates_refuse_a_draft_or_a_full_release(tmp_path):
    """mac-updates must be a published pre-release; a draft or a full release is refused."""
    for flags in ({"draft": True}, {"prerelease": False}):
        hub = FakeGitHub(**flags)
        installed(hub, tmp_path, "1.0.0", label=f"old-{sorted(flags)[0]}")
        with pytest.raises(mu.Stop):
            go(hub, build(tmp_path, "1.1.0", label=f"new-{sorted(flags)[0]}"))
        assert not [line for line in hub.log if line.startswith(("upload", "delete", "rename"))]


def test_updates_an_archive_that_arrives_wrong_never_replaces_the_good_one(tmp_path):
    """A failure before the first swap leaves every file as it was and takes the bad upload away."""
    hub = FakeGitHub()
    old = installed(hub, tmp_path, "1.0.0")
    hub.corrupt.add(mu.temporary(ARCHIVE))
    with pytest.raises(mu.Stop):
        go(hub, build(tmp_path, "1.1.0"))
    for name in SWAPPED:
        assert hub.content(name) == (old / name).read_bytes(), name
    assert hub.by_name(mu.temporary(ARCHIVE)) is None
    assert f"delete {ARCHIVE}" not in hub.log
    assert hub.names() == sorted(SWAPPED)


def test_updates_a_failure_on_the_disk_image_leaves_latest_json_as_it_was(tmp_path):
    """If the disk image fails, the feed is never uploaded, so installed copies see no change."""
    hub = FakeGitHub()
    old = installed(hub, tmp_path, "1.0.0")
    hub.corrupt.add(mu.temporary(DMG))
    with pytest.raises(mu.Stop):
        go(hub, build(tmp_path, "1.1.0"))
    assert hub.content(FEED) == (old / FEED).read_bytes()
    assert not feed_uploads(hub)


def test_updates_an_archive_wrong_after_the_rename_stops_before_the_feed(tmp_path):
    """If the renamed archive does not serve the build's bytes, nothing after it is touched."""
    hub = FakeGitHub()
    installed(hub, tmp_path, "1.0.0")
    new = build(tmp_path, "1.1.0")
    real = hub.rename

    def spoil(asset_id, name):
        real(asset_id, name)
        if name == ARCHIVE:
            hub.assets[asset_id][1] = b"other"

    hub.rename = spoil
    with pytest.raises(mu.Stop):
        go(hub, new)
    assert not feed_uploads(hub)
    assert f"upload {mu.temporary(DMG)}" not in hub.log


def rename_fails(hub, times, upload_fails=0):
    real, left = hub.rename, [times]
    up, uleft = hub.upload, [upload_fails]

    def flaky(asset_id, name):
        if name == ARCHIVE and left[0] > 0:
            left[0] -= 1
            raise mu.Stop("500")
        real(asset_id, name)

    def upload(path):
        if Path(path).name == ARCHIVE and uleft[0] > 0:
            uleft[0] -= 1
            raise mu.Stop("500")
        up(path)

    hub.rename, hub.upload = flaky, upload


def test_updates_a_rename_that_fails_twice_is_retried(tmp_path):
    """Two failed renames are retried and the third works."""
    hub = FakeGitHub()
    installed(hub, tmp_path, "1.0.0")
    rename_fails(hub, 2)
    new = build(tmp_path, "1.1.0")
    go(hub, new)
    assert_holds(hub, new)


def test_updates_a_rename_that_never_works_puts_the_new_file_under_its_name(tmp_path):
    """When no rename works the new file is uploaded under the name directly and the run goes on."""
    hub = FakeGitHub()
    installed(hub, tmp_path, "1.0.0")
    rename_fails(hub, 99)
    new = build(tmp_path, "1.1.0")
    go(hub, new)
    assert_holds(hub, new)


def test_updates_when_only_the_old_file_can_be_put_back_it_is_the_old_file(tmp_path):
    """If the new file cannot be put under the name but the old one can, the run fails loudly."""
    hub = FakeGitHub()
    old = installed(hub, tmp_path, "1.0.0")
    rename_fails(hub, 99, upload_fails=1)
    with pytest.raises(mu.Stop):
        go(hub, build(tmp_path, "1.1.0"))
    for name in SWAPPED:
        assert hub.content(name) == (old / name).read_bytes(), name
    assert hub.by_name(mu.temporary(ARCHIVE)) is None


def test_updates_when_nothing_can_be_put_back_the_run_fails_before_the_feed(tmp_path):
    """If nothing can be uploaded under the archive's name, the run stops and the feed is kept."""
    hub = FakeGitHub()
    old = installed(hub, tmp_path, "1.0.0")
    rename_fails(hub, 99, upload_fails=99)
    with pytest.raises(mu.Stop):
        go(hub, build(tmp_path, "1.1.0"))
    assert not feed_uploads(hub)
    assert hub.content(FEED) == (old / FEED).read_bytes()


def test_updates_a_second_run_after_a_stop_midway_skips_what_is_served_and_finishes(tmp_path):
    """After a stop on the disk image, the same files again finish the swap and skip the archive."""
    hub = FakeGitHub()
    old = installed(hub, tmp_path, "1.0.0")
    new = build(tmp_path, "1.1.0")
    hub.corrupt.add(mu.temporary(DMG))  # the disk image arrives wrong: the first run stops there
    with pytest.raises(mu.Stop):
        go(hub, new)
    assert hub.content(ARCHIVE) == (new / ARCHIVE).read_bytes()  # done
    assert hub.content(FEED) == (old / FEED).read_bytes()  # untouched
    hub.corrupt.clear()
    hub.log.clear()
    go(hub, new)  # "Re-run failed jobs": the same files
    assert f"upload {mu.temporary(ARCHIVE)}" not in hub.log  # the archive was not sent again
    assert_holds(hub, new)


def test_updates_a_run_again_after_everything_is_done_changes_nothing(tmp_path):
    """A third run with the same files uploads, deletes, renames and creates nothing."""
    hub = FakeGitHub()
    installed(hub, tmp_path, "1.0.0")
    new = build(tmp_path, "1.1.0")
    go(hub, new)
    hub.log.clear()
    go(hub, new)
    assert [x for x in hub.log if x.split()[0] in ("upload", "delete", "rename", "create")] == []


def test_updates_a_run_again_after_a_stop_between_the_delete_and_the_rename(tmp_path):
    """If the archive's name is gone when a run stops, the next run puts it back."""
    hub = FakeGitHub()
    installed(hub, tmp_path, "1.0.0")
    new = build(tmp_path, "1.1.0")
    rename_fails(hub, 99, upload_fails=99)  # nothing can be put back: the name is gone
    with pytest.raises(mu.Stop):
        go(hub, new)
    assert hub.by_name(ARCHIVE) is None
    hub.rename, hub.upload = type(hub).rename.__get__(hub), type(hub).upload.__get__(hub)
    go(hub, new)
    assert_holds(hub, new)


def test_updates_a_late_address_is_waited_for(tmp_path):
    """A public address that answers 404 for a few asks is asked again until it serves the file."""
    hub = FakeGitHub()
    installed(hub, tmp_path, "1.0.0")
    real, misses = hub.fetch, [0]

    def slow(url):
        if url.endswith(ARCHIVE) and misses[0] < 3:
            misses[0] += 1
            raise OSError("404")
        return real(url)

    hub.fetch = slow
    go(hub, build(tmp_path, "1.1.0"))
    assert misses[0] == 3


def test_updates_a_404_kept_from_before_the_file_existed_is_waited_out(tmp_path):
    """On a first run each final address was asked (404) before its file existed; wait it out."""
    hub = CachingGitHub(exists=False)
    new = build(tmp_path, "1.0.0")
    go(hub, new, version="1.0.0", sleep=hub.sleep)
    assert_holds(hub, new)
    assert hub.now >= hub.KEPT


def test_updates_an_address_still_giving_the_replaced_file_is_waited_out(tmp_path):
    """A replaced file's address may keep serving the old file for a while; the check waits."""
    hub = CachingGitHub()
    installed(hub, tmp_path, "1.0.0")
    new = build(tmp_path, "1.1.0")
    go(hub, new, sleep=hub.sleep)
    assert_holds(hub, new)


def test_updates_an_address_that_never_gives_the_file_stops_the_run_and_names_the_status(
    tmp_path,
):
    """After five minutes of asking the run stops, names the status, and sends no feed."""
    hub = CachingGitHub(exists=False)
    hub.KEPT = 10**6  # the 404 never goes
    with pytest.raises(mu.Stop) as stopped:
        go(hub, build(tmp_path, "1.0.0"), version="1.0.0", sleep=hub.sleep)
    assert f"{ARCHIVE} on the release is not what the build made" in str(stopped.value)
    assert "(HTTPError 404)" in str(stopped.value)
    assert hub.now >= 5 * 60
    assert not feed_uploads(hub)


def test_updates_a_leftover_temporary_file_from_a_stopped_run_is_cleared(tmp_path):
    """A temporary file a stopped run left behind is deleted before the new upload."""
    hub = FakeGitHub()
    installed(hub, tmp_path, "1.0.0")
    hub.seed(mu.temporary(ARCHIVE), b"left behind")
    go(hub, build(tmp_path, "1.1.0"))
    assert hub.names() == sorted(SWAPPED)


def test_updates_main_reports_a_refusal_as_an_error_line_and_exit_one(tmp_path, capsys):
    """Run as a command outside a tag push, the script prints one ::error:: line and exits 1."""
    folder = build(tmp_path, "1.1.0")
    args = ["--repo", REPO, "--dir", str(folder), "--sums", str(folder / "SHA256SUMS"),
            "--version", "1.1.0"]  # fmt: skip
    assert mu.main(args) == 1
    assert "::error::refusing to touch the release tagged mac-updates" in capsys.readouterr().err
    assert os.environ.get("GITHUB_EVENT_NAME") is None
