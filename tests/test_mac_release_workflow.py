"""The shape of the Mac release workflow (``.github/workflows/release-mac.yml``).

The workflow is checked on this machine and never run here: these tests read it as data
(PyYAML reads the key ``on`` as ``True``) and as text, and pin what the owner's two
approvals and the secrets' reach depend on: the triggers, an empty top-level token, actions
pinned by commit hash, secrets only in the signing job and only in the step that needs each,
no workflow artifacts, the keychain removed straight after the bundling step, and every
shell step parsing under ``bash -n``. Nothing here runs the workflow, a script of it or
a command of Apple's.
"""

import importlib.util
import json
import re
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github" / "workflows" / "release-mac.yml"
TEXT = WORKFLOW.read_text()
DOC = yaml.safe_load(TEXT)
JOBS = DOC["jobs"]

ENDPOINT = "https://github.com/AsteroidHunter/paratrooper/releases/download/mac-updates/latest.json"
CHECKOUT = "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1"
SETUP_NODE = "actions/setup-node@949feb2413d6458794dcd2491c4babbbce0c15c1"

# which step of `sign` each secret may reach, and no other
SECRET_STEPS = {
    "PARATROOPER_CERT_P12_BASE64": "Put the certificate in a temporary keychain",
    "PARATROOPER_CERT_PASSWORD": "Put the certificate in a temporary keychain",
    "PARATROOPER_KEYCHAIN_PASSWORD": "Put the certificate in a temporary keychain",
    "PARATROOPER_NOTARY_KEY": "Write the notary key to a temporary file",
    "PARATROOPER_NOTARY_KEY_ID": "Bundle, sign, notarize and staple",
    "PARATROOPER_NOTARY_ISSUER": "Bundle, sign, notarize and staple",
    "PARATROOPER_UPDATER_KEY": "Bundle, sign, notarize and staple",
    "PARATROOPER_UPDATER_KEY_PASSWORD": "Bundle, sign, notarize and staple",
}


def steps(job):
    return JOBS[job]["steps"]


def step_named(job, name):
    found = [s for s in steps(job) if s.get("name") == name]
    assert len(found) == 1, f"{job} has {len(found)} steps named {name!r}"
    return found[0]


def step_index(job, name):
    return steps(job).index(step_named(job, name))


def run_blocks():
    for job, body in JOBS.items():
        for step in body["steps"]:
            if "run" in step:
                yield job, step["name"], step["run"]


def test_the_workflow_starts_only_on_a_mac_v_tag_or_by_hand():
    """The triggers are the mac-v tag pattern and workflow_dispatch, and nothing else."""
    assert set(DOC) == {"name", True, "concurrency", "permissions", "env", "jobs"}
    triggers = DOC[True]
    assert set(triggers) == {"push", "workflow_dispatch"}
    assert triggers["push"] == {"tags": ["mac-v[0-9]+.[0-9]+.[0-9]+"]}
    assert not re.search(r"^\s*pull_request(_target)?:", TEXT, re.M)
    assert DOC["name"] == "release-mac"


def test_the_top_level_token_is_empty_and_each_job_names_its_own():
    """permissions is {} at the top; checking is read-only; the jobs that draft can write."""
    assert DOC["permissions"] == {}
    assert JOBS["check"]["permissions"] == {"contents": "read"}
    for job in ("sign", "intel-check", "feed", "cleanup"):
        assert JOBS[job]["permissions"] == {"contents": "write"}, job


def test_one_release_at_a_time_and_never_cancelled():
    """The workflow's group is mac-release, and the feed has its own group; neither cancels."""
    assert DOC["concurrency"] == {"group": "mac-release", "cancel-in-progress": False}
    assert JOBS["feed"]["concurrency"] == {"group": "mac-updates-feed", "cancel-in-progress": False}


def test_the_toolchain_is_pinned_exactly_and_the_branch_is_named():
    """Node and Rust are exact versions in env, as the branch was checked with."""
    env = DOC["env"]
    assert env["NODE_VERSION"] == "22.23.5"
    assert env["RUST_VERSION"] == "1.96.0"
    assert env["RELEASE_BRANCH"] == "build-v0"
    assert env["PRACTICE"] == "${{ github.event_name != 'push' }}"


def test_every_action_is_one_of_two_pinned_by_a_commit_hash_with_a_version_comment():
    """Only checkout and setup-node are used, each by a 40-character hash and a version comment."""
    lines = [ln.strip() for ln in TEXT.splitlines() if re.match(r"\s*(- )?uses:", ln)]
    assert lines
    for line in lines:
        match = re.fullmatch(r"(- )?uses: (\S+)@([0-9a-f]{40}) # v\d+\.\d+\.\d+", line)
        assert match, line
        assert f"{match.group(2)}@{match.group(3)}" in (CHECKOUT, SETUP_NODE), line
    used = [s["uses"] for body in JOBS.values() for s in body["steps"] if "uses" in s]
    assert len(used) == len(lines)
    assert set(used) == {CHECKOUT, SETUP_NODE}


def test_every_checkout_leaves_no_credentials_and_node_does_not_cache():
    """persist-credentials is false on every checkout; setup-node turns the package cache off."""
    for job, body in JOBS.items():
        for step in body["steps"]:
            if step.get("uses") == CHECKOUT:
                assert step["with"]["persist-credentials"] is False, job
            if step.get("uses") == SETUP_NODE:
                assert step["with"]["package-manager-cache"] is False, job
                assert step["with"]["node-version"] == "${{ env.NODE_VERSION }}"


def test_nothing_is_kept_as_a_workflow_artifact():
    """No upload-artifact or download-artifact anywhere: files go through a staging draft."""
    assert "upload-artifact" not in TEXT
    assert "download-artifact" not in TEXT
    assert "actions/cache" not in TEXT


def test_secrets_appear_only_in_sign_and_never_in_the_compile_step():
    """Every reference to secrets. is in job sign, in a step's own env, and not in the compile."""
    top = json.dumps({k: v for k, v in DOC.items() if k != "jobs"}, default=str)
    assert "secrets." not in top
    for job, body in JOBS.items():
        found = "secrets." in json.dumps(body)
        assert found == (job == "sign"), job
    assert "secrets." not in json.dumps({k: v for k, v in JOBS["sign"].items() if k != "steps"})
    compile_step = step_named("sign", "Compile the universal app (no secret in reach)")
    assert "secrets." not in json.dumps(compile_step)
    assert "env" not in compile_step
    for step in steps("sign"):
        if step["name"] == compile_step["name"]:
            break
        assert "secrets." not in json.dumps(step), step["name"]


def test_each_secret_reaches_exactly_the_one_step_the_header_names():
    """The eight secrets are each read by one step, as that step's variable, and by no other."""
    reached = {}
    for step in steps("sign"):
        for value in (step.get("env") or {}).values():
            for name in re.findall(r"secrets\.(\w+)", str(value)):
                reached.setdefault(name, []).append(step["name"])
    assert {k: v for k, v in reached.items()} == {k: [v] for k, v in SECRET_STEPS.items()}
    for name, step_name in SECRET_STEPS.items():
        assert f"{name}" in TEXT.split("name: release-mac", 1)[1].split("\non:", 1)[0], name
        assert step_name in [s["name"] for s in steps("sign")]


def test_each_secret_step_stops_naming_the_secret_when_it_is_empty():
    """A step that reads a secret checks it is not empty and names the secret, never its value."""
    for name, step_name in SECRET_STEPS.items():
        run = step_named("sign", step_name)["run"]
        assert f"the secret {name} is empty or not set" in run, name


def test_sign_and_feed_wait_for_the_environment_and_feed_runs_only_on_a_push():
    """Both approvals use mac-release; no other job names an environment; feed needs a push."""
    assert JOBS["sign"]["environment"] == "mac-release"
    assert JOBS["feed"]["environment"] == "mac-release"
    for job in ("check", "intel-check", "cleanup"):
        assert "environment" not in JOBS[job], job
    assert JOBS["feed"]["if"] == "${{ github.event_name == 'push' }}"
    assert JOBS["feed"]["needs"] == ["check", "sign", "intel-check"]


def test_the_jobs_run_in_the_order_the_release_describes():
    """check, then sign, then intel-check; feed after all three; cleanup last, as Facilitator's."""
    assert list(JOBS) == ["check", "sign", "intel-check", "feed", "cleanup"]
    assert JOBS["sign"]["needs"] == "check"
    assert JOBS["intel-check"]["needs"] == "sign"
    assert JOBS["cleanup"]["needs"] == ["sign", "intel-check", "feed"]
    assert JOBS["cleanup"]["if"] == (
        "${{ always() && needs.sign.outputs.staging != '' && "
        "(needs.feed.result == 'success' || needs.feed.result == 'skipped') }}"
    )
    assert JOBS["sign"]["runs-on"] == "macos-15"
    assert JOBS["intel-check"]["runs-on"] == "macos-15-intel"
    assert JOBS["check"]["runs-on"] == JOBS["feed"]["runs-on"] == "ubuntu-latest"


def test_the_token_is_never_set_at_workflow_or_job_level():
    """GH_TOKEN is only ever a step's own variable, and only github.token."""
    assert "GH_TOKEN" not in DOC["env"]
    for job, body in JOBS.items():
        assert "GH_TOKEN" not in (body.get("env") or {}), job
        for step in body["steps"]:
            token = (step.get("env") or {}).get("GH_TOKEN")
            assert token in (None, "${{ github.token }}"), step["name"]
    for job, name, run in run_blocks():
        if re.search(r"mac_(staging|updates)\.py|gh release", run):
            assert "GH_TOKEN" in step_named(job, name)["env"], name


def test_the_keychain_is_removed_always_and_straight_after_the_bundling_step():
    """The removal step has if: always() and comes directly after the step that bundles."""
    bundle = step_index("sign", "Bundle, sign, notarize and staple")
    removal = steps("sign")[bundle + 1]
    assert removal["name"] == "Remove the keychain and the key files"
    assert removal["if"] == "always()"
    assert "delete-keychain" in removal["run"]
    assert "notary-key.p8" in removal["run"] and "certificate.p12" in removal["run"]
    assert "secrets." not in json.dumps(removal)
    assert step_index("sign", "Put the certificate in a temporary keychain") < bundle


def test_every_check_in_sign_runs_before_the_first_upload():
    """The app and disk image checks come before the staging draft and any release is made."""
    names = [s["name"] for s in steps("sign")]
    checks = names.index("Check the app and the disk image")
    first_upload = names.index("Staging draft for the update files")
    assert names.index("Remove the keychain and the key files") < checks < first_upload
    assert names.index("Gather the files") > checks
    run = step_named("sign", "Check the app and the disk image")["run"]
    for needle in (
        "lipo -archs",
        "check-bundle.mjs \"$app\" --release",
        "check-bundle.mjs \"$RUNNER_TEMP/unpacked/Paratrooper.app\" --release",
        "codesign --verify",
        "xcrun stapler validate \"$dmg\"",
        "spctl -a -t open --context context:primary-signature -vv",
        "hdiutil attach -nobrowse -readonly",
        "start-check.mjs --app \"$app\"",
    ):
        assert needle in run, needle
    for name in names[names.index("Staging draft for the update files") :]:
        step = step_named("sign", name)
        assert "gh release" in step["run"] or "mac_staging.py" in step["run"], name


def test_a_practice_run_can_never_reach_mac_updates():
    """Only the feed job runs the update script, and only on a tag push; practice steps differ."""
    holders = [job for job, _, run in run_blocks() if "mac_updates.py" in run]
    assert holders == ["feed"]
    assert JOBS["feed"]["if"] == "${{ github.event_name == 'push' }}"
    real = step_named("sign", "Draft release for the tag, with the disk image")
    practice = step_named("sign", "Practice run, a draft with the disk image")
    assert real["if"] == "${{ env.PRACTICE == 'false' }}"
    assert practice["if"] == "${{ env.PRACTICE == 'true' }}"
    assert 'mac-practice-$VERSION-run$GITHUB_RUN_NUMBER' in practice["run"]
    assert '--target "$GITHUB_SHA"' in practice["run"]
    gh_lines = [ln for ln in practice["run"].splitlines() if "gh " in ln or "--" in ln]
    assert not [ln for ln in gh_lines if "mac-updates" in ln or "upload" in ln]
    for step in steps("check"):
        if "if" in step:
            assert step["if"] in (
                "${{ env.PRACTICE == 'false' }}",
                "${{ env.PRACTICE == 'true' }}",
            )


def test_the_version_comes_only_from_check():
    """sign's VERSION is check's output; no other job or step reads the version from a file."""
    assert JOBS["sign"]["env"] == {"VERSION": "${{ needs.check.outputs.version }}"}
    assert JOBS["check"]["outputs"] == {"version": "${{ steps.version.outputs.version }}"}
    readers = [
        (job, name)
        for job, name, run in run_blocks()
        if re.search(r'\["version"\]', run) and "endpoints" not in run
    ]
    assert readers == [("check", "Read the version")]
    feed = step_named(
        "feed", "Replace the three update files, the archive first and the update file last"
    )
    assert '--version "${{ needs.check.outputs.version }}"' in feed["run"]


def test_the_files_are_the_names_the_update_script_swaps():
    """The names the workflow gathers and uploads are the ones mac_updates.py swaps and reads."""
    spec = importlib.util.spec_from_file_location(
        "mac_updates_for_workflow", ROOT / ".github" / "scripts" / "mac_updates.py"
    )
    updates = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(updates)
    assert (updates.ARCHIVE, updates.SIGNATURE, updates.DISK_IMAGE, updates.FEED) == (
        "Paratrooper.app.tar.gz",
        "Paratrooper.app.tar.gz.sig",
        "Paratrooper.dmg",
        "latest.json",
    )
    gather = step_named("sign", "Gather the files")["run"]
    staging = step_named("sign", "Staging draft for the update files")["run"]
    for name in (updates.ARCHIVE, updates.SIGNATURE, updates.DISK_IMAGE, updates.FEED):
        assert f"files/{name}" in gather, name
        assert f"files/{name}" in staging, name
    assert 'cp "$dmg" "files/Paratrooper-$VERSION.dmg"' in gather
    assert 'BUNDLE_DIR/macos/Paratrooper.app.tar.gz"' in gather
    assert "target/universal-apple-darwin/release/bundle" in step_named(
        "sign", "Bundle, sign, notarize and staple"
    )["run"]
    assert updates.UPDATE_TAG in ENDPOINT


def test_the_signing_step_names_the_identity_so_the_ad_hoc_one_cannot_win():
    """The overlay sets signingIdentity from APPLE_SIGNING_IDENTITY and turns on updater files."""
    run = step_named("sign", "Bundle, sign, notarize and staple")["run"]
    assert "createUpdaterArtifacts: true" in run
    assert "signingIdentity: process.env.APPLE_SIGNING_IDENTITY" in run
    assert (
        'npx tauri bundle --target universal-apple-darwin --bundles app,dmg '
        '--config "$RUNNER_TEMP/release.json"' in run
    )
    compile_run = step_named("sign", "Compile the universal app (no secret in reach)")["run"]
    assert "npx tauri build --target universal-apple-darwin --no-bundle" in compile_run
    env = step_named("sign", "Bundle, sign, notarize and staple")["env"]
    assert set(env) == {
        "APPLE_API_KEY",
        "APPLE_API_ISSUER",
        "TAURI_SIGNING_PRIVATE_KEY",
        "TAURI_SIGNING_PRIVATE_KEY_PASSWORD",
    }


def test_key_files_live_under_the_runner_temp_folder_and_secrets_are_never_echoed():
    """Every .p12 and .p8 path is under RUNNER_TEMP, nothing sets -x, and no secret is echoed."""
    for _, name, run in run_blocks():
        assert "set -x" not in run, name
        for path in re.findall(r"\S*\.(?:p12|p8)\b", run):
            assert "$RUNNER_TEMP/" in path, (name, path)
    for step in steps("sign"):
        secret_vars = [
            var for var, value in (step.get("env") or {}).items() if "secrets." in str(value)
        ]
        for var in secret_vars:
            for line in step["run"].splitlines():
                assert not (re.match(r"\s*echo\b", line) and f"${var}" in line), (step["name"], var)


def test_every_multi_line_run_starts_with_strict_mode():
    """set -euo pipefail is the first line of every run block that has more than one line."""
    for job, name, run in run_blocks():
        lines = [ln for ln in run.splitlines() if ln.strip()]
        if len(lines) > 1:
            if name == "Remove the keychain and the key files":
                continue  # must never stop early: it removes what it can whatever fails
            assert lines[0].strip() == "set -euo pipefail", (job, name)


def test_every_run_block_passes_bash_n():
    """Each run block, with every ${{ ... }} replaced by a plain word, parses under bash -n."""
    count = 0
    for job, name, run in run_blocks():
        script = re.sub(r"\$\{\{.*?\}\}", "word", run)
        done = subprocess.run(
            ["bash", "-n"], input=script, capture_output=True, text=True, check=False
        )
        assert done.returncode == 0, (job, name, done.stderr)
        count += 1
    assert count >= 20


def test_the_updater_address_the_app_reads_is_the_mac_updates_release():
    """tauri.conf.json's updater endpoint is the fixed address the feed job publishes to."""
    conf = json.loads((ROOT / "mac" / "src-tauri" / "tauri.conf.json").read_text())
    assert conf["plugins"]["updater"]["endpoints"] == [ENDPOINT]


def test_the_workflow_text_uses_plain_punctuation():
    """No em dash anywhere in the workflow's text."""
    assert "\u2014" not in TEXT


@pytest.mark.parametrize("job", ["sign", "intel-check", "feed", "cleanup"])
def test_each_job_has_a_timeout(job):
    """Every job has a timeout, so a hung runner cannot spend the hours."""
    minutes = {"sign": 120, "intel-check": 30, "feed": 60, "cleanup": 10}
    assert JOBS[job]["timeout-minutes"] == minutes[job]
    assert JOBS["check"]["timeout-minutes"] == 10
