"""Tests for the agent layer — SDK-independent internals + the security pieces.

Heaviest coverage on the two boundaries: ``git_violation`` (the main/merge
hook, 3.2b) and ``configure_auth`` (no-fallback auth, 3.2).
"""

from __future__ import annotations

import asyncio
import base64
import dataclasses
import json
import logging
import os
import re
import subprocess
import sys
import tomllib
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import numpy as np
import pytest
from PIL import Image

from confighelpers import (
    encoded,
    example_config,
    example_table,
    example_text,
    pinboard_config,
    plain_config,
    plain_table,
)
from paratrooper.agent import images, memory, pins, spotify
from paratrooper.agent import prompt as prompt_mod
from paratrooper.agent.auth import configure_auth
from paratrooper.agent.config import (
    CONFIG_VAR,
    INBOX_VAR,
    LEGACY_CONFIG_VAR,
    SITE_ROOT_VAR,
    ConfigError,
    decode_config_value,
    load_config,
    parse_config,
    require_env,
    validate_branch_prefix,
    validate_config,
)
from paratrooper.agent.hooks import (
    file_read_violation,
    git_violation,
    make_file_guard_hook,
    make_main_guard_hook,
)
from paratrooper.agent.prompt import build_system_prompt, render_system_prompt
from paratrooper.agent.siterepo import GitError, SiteRepo
from paratrooper.agent.tools import ToolContext, build_tool_server

# The commit identity SiteRepo now REQUIRES. It used to be a code default
# naming one real GitHub App; there is no default any more, so every caller —
# including every test — has to say whose commits these are.
BOT_NAME = "example-app[bot]"
BOT_EMAIL = "000000+example-app[bot]@users.noreply.github.com"

# --- hooks (3.2b): the main/merge boundary -----------------------------------

@pytest.mark.parametrize(
    "command",
    [
        "git push origin main",
        "git push -u origin main",
        "git push origin HEAD:main",
        "git merge feature",
        "git merge origin/main",
        "gh pr merge 5",
        "git push --force origin paratrooper/x",
        "git push -f origin paratrooper/x",
        "git checkout main && git push origin main",  # compound
        "cd src/content && git push origin main",  # compound
        'bash -c "git push origin main"',  # nested -> regex backstop
        "git branch -D main",
        "git push origin HEAD:refs/heads/main",  # full-ref refspec destination
        "git push origin refs/heads/main",  # bare full-ref token
        'bash -c "git push origin HEAD:refs/heads/main"',  # nested -> regex backstop
        "gh api --method PUT repos/OWNER/REPO/pulls/5/merge",  # raw API merge
        "gh api repos/OWNER/REPO/merges",  # any raw API call
        "git push --all origin",
        "git push --mirror origin",
        "git push --branches origin",  # --all's alias
        "echo hi && git push --all origin",  # compound
        "git push origin --delete main",  # remote-delete is still a push to main
        "git push origin :main",  # old-style remote delete of main
        # the paratrooper/* allowlist: creation outside the prefix
        "git checkout -B feature/x",
        "git checkout -b hotfix",
        "git switch -c develop",
        "git checkout --orphan gh-pages",
        "git branch new-branch",  # bare creation must target the prefix too
        # plain branch switching outside the prefix (bare main included)
        "git checkout main",
        "git switch main",
        "git checkout feature/x",
        "git checkout -",  # previous branch: unverifiable target
        # the reset carve-out is exact-shape only
        "git checkout -B main origin/master",  # wrong start point
        "git checkout -B main",  # missing start point
        # push destinations must all be paratrooper/*
        "git push origin somebranch",
        "git push -u origin feature/x",
        "git push origin --delete develop",
        "git push",  # no refspec: implicit upstream could be anything
        # every git subcommand that opens a connection, whatever it names:
        # the shell holds no credential, so none of these can work
        "git push origin paratrooper/twen-new-band",
        "git push -u origin paratrooper/twen-new-photo",
        "git push --set-upstream origin paratrooper/foo:paratrooper/foo",
        "git push origin HEAD:refs/heads/paratrooper/foo",
        "git push origin --delete paratrooper/stale-attempt",
        "git fetch origin",
        "git fetch origin main",
        "git pull origin main",
        "git clone https://github.com/o/r.git",
        "git ls-remote origin",
        'bash -c "git push origin paratrooper/x"',  # nested -> regex backstop
        "git checkout -B paratrooper/x && git push origin paratrooper/x",  # compound
        # git branch delete/rename outside the prefix
        "git branch -D develop",
        "git branch -m paratrooper/keep renamed",  # rename away from the prefix
        "git branch -M main paratrooper/sneak",  # rename of main, even into the prefix
    ],
)
def test_git_violation_denies(command):
    assert git_violation(command, "main") is not None


@pytest.mark.parametrize(
    "command",
    [
        "git add -A && git commit -m 'add pin'",
        "git checkout -b paratrooper/foo",
        "npm run build",
        "ls -la && cat index.json",
        "git status",
        "git log --oneline -5",
        "git switch paratrooper/foo",
        "git remote -v",  # reading the remote's name is not reaching it
        "git diff --stat",
        "git switch -c paratrooper/foo",
        "git checkout .",  # pathspec, not a branch: file restore stays allowed
        "git branch -m paratrooper/old paratrooper/new",  # rename inside the prefix
        "git branch --list",  # listing/query forms never touch a branch
        # the prompt-driven workflow: what is left of it in the shell, which is
        # all of the local work. The worker fetches and pushes for the agent now.
        "git checkout -B main origin/main",  # reset local default to origin tip
        "git checkout -B paratrooper/twen-new-photo origin/paratrooper/twen-new-photo",
        # step 1c's interrupted-attempt sweep: local feature-branch cleanup
        "git checkout -- .",
        "git clean -fd",
        "git branch -D paratrooper/stale-attempt",
        # the fresh-fork chain, compounded the way the agent actually runs it
        "git checkout -B main origin/main && git checkout -B paratrooper/twen-new-photo",
        "git checkout -- . && git clean -fd",
    ],
)
def test_git_violation_allows(command):
    assert git_violation(command, "main") is None


def test_git_violation_respects_default_branch_name():
    # the carve-out follows whatever the default branch is named; the
    # paratrooper/* allowlist holds regardless, and no push is allowed at all
    assert git_violation("git push origin trunk", "trunk") is not None
    assert git_violation("git push origin paratrooper/x", "trunk") is not None
    assert git_violation("git checkout -B trunk origin/trunk", "trunk") is None  # carve-out
    assert git_violation("git checkout -B main origin/main", "trunk") is not None
    assert git_violation("git checkout -B trunk/x", "trunk") is not None


def test_hook_returns_deny_shape():
    hook = make_main_guard_hook("main")

    def call(tool_name, command=""):
        payload = {"tool_name": tool_name, "tool_input": {"command": command}}
        return asyncio.run(hook(payload, None, None))

    deny = call("Bash", "git push origin main")
    assert deny["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert deny["hookSpecificOutput"]["hookEventName"] == "PreToolUse"
    assert call("Bash", "git status") == {}
    assert call("Write") == {}  # non-Bash tools pass through untouched


# --- the file tools: the launch record and the secret mount ------------------
#
# Read, Glob and Grep open files with no command line, so the shell guard's
# /proc/*/environ rule never ran for any of them: one Read of /proc/1/environ
# hands over every value the worker started with, the Claude token included.

def _call_file_hook(hook, tool_name, tool_input):
    return asyncio.run(hook({"tool_name": tool_name, "tool_input": tool_input}, None, None))


@pytest.mark.parametrize(
    ("tool_name", "tool_input"),
    [
        ("Read", {"file_path": "/proc/1/environ"}),
        ("Read", {"file_path": "/proc/self/environ"}),
        ("Read", {"file_path": "/etc/secrets/paratrooper-98cc-github-app.pem"}),
        ("Read", {"file_path": "/etc/secrets/x"}),
        ("Read", {"file_path": "../../proc/self/environ"}),  # a relative spelling
        ("Read", {"file_path": "'/proc/1/environ'"}),  # quoted
        ("Glob", {"pattern": "/proc/**"}),  # the whole root, not just the file
        ("Glob", {"pattern": "/proc/*/environ"}),
        ("Glob", {"pattern": "/etc/secrets/*"}),
        ("Grep", {"pattern": "PARATROOPER", "path": "/proc"}),
        ("Grep", {"pattern": "ghp_", "path": "/proc/1/environ"}),
        ("Grep", {"pattern": "BEGIN RSA", "path": "/etc/secrets"}),
    ],
)
def test_file_guard_denies_the_secret_files(tool_name, tool_input):
    out = _call_file_hook(make_file_guard_hook(), tool_name, tool_input)["hookSpecificOutput"]
    assert out["permissionDecision"] == "deny"
    assert out["hookEventName"] == "PreToolUse"


def test_file_guard_denial_names_the_file_and_the_way_on():
    """A refusal the agent can't act on is one it will route around, so each
    names what it refused and where the agent's work actually lives."""
    hook = make_file_guard_hook()
    record = _call_file_hook(hook, "Read", {"file_path": "/proc/1/environ"})
    reason = record["hookSpecificOutput"]["permissionDecisionReason"]
    assert "launch record" in reason, reason
    assert "site checkout" in reason, reason
    key = _call_file_hook(hook, "Read", {"file_path": "/etc/secrets/key.pem"})
    assert "/etc/secrets" in key["hookSpecificOutput"]["permissionDecisionReason"]


@pytest.mark.parametrize(
    ("tool_name", "tool_input"),
    [
        ("Read", {"file_path": "/app/site_checkout/src/content/pins/twen.json"}),
        ("Read", {"file_path": "package.json"}),
        ("Glob", {"pattern": "src/content/**/*.json"}),
        ("Grep", {"pattern": "tangerine", "path": "src/content"}),
        ("Grep", {"pattern": "processing"}),  # the word starts with proc; not a path
        ("Read", {"file_path": "docs/etc/secrets-notes.md"}),  # nor is this the mount
        # a tool the guard is not registered for passes through, the way the
        # shell guard passes everything that isn't Bash
        ("Write", {"file_path": "/proc/1/environ"}),
    ],
)
def test_file_guard_leaves_ordinary_reads_alone(tool_name, tool_input):
    assert _call_file_hook(make_file_guard_hook(), tool_name, tool_input) == {}


def test_file_read_violation_is_pure_and_reads_either_root():
    assert file_read_violation("/proc/1/environ") is not None
    assert file_read_violation("/etc/secrets/key.pem") is not None
    assert file_read_violation("/proc") is not None  # the root itself
    assert file_read_violation("") is None
    assert file_read_violation("src/content/pins/twen.json") is None


def test_shell_guard_also_refuses_the_secret_mount():
    """The same folder closed on the other road. The shell guard already refused
    /proc/*/environ; the GitHub App's private key lands in /etc/secrets, and the
    site build runs repo code the agent edits, so the shell has to be shut too."""
    for command in (
        "cat /etc/secrets/paratrooper-98cc-github-app.pem",
        "ls /etc/secrets",
        "ls -la /etc/secrets/",
        """python -c "print(open('/etc/secrets/key.pem').read())" """,
        "cp /etc/secrets/key.pem /tmp/k && echo done",
    ):
        reason = git_violation(command, "main")
        assert reason is not None, command
        assert "/etc/secrets" in reason, command


# --- the scrub switch: the Claude credential out of the agent's shells --------
#
# The CLI must keep the credential; the shells it opens must not. The switch is
# the CLI's way of saying so, and the session now pins it off — its Linux
# implementation makes the shell sandbox mandatory, and this platform will not let
# that sandbox start. The pin below is what makes the CLI behind that decision a
# known one: which CLI an image carries, and what it does with the switch either
# way, is fixed by the SDK version rather than by the build date.

MIN_SCRUB_CLI = (2, 1, 83)  # the release the switch first appears in
# The first release that runs claude-opus-5-5 (code.claude.com/docs/en/model-config).
# Older ones pass the id through with another model's defaults: the 2.1.191 this
# replaced sent it with a 32k output ceiling instead of Opus 5.5's own.
MIN_OPUS_5_5_CLI = (2, 1, 280)


def _bundled_cli_version() -> tuple[int, int, int]:
    import claude_agent_sdk

    cli = Path(claude_agent_sdk.__file__).resolve().parent / "_bundled" / "claude"
    assert cli.exists(), f"no bundled CLI at {cli}"
    proc = subprocess.run([str(cli), "-v"], capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stderr
    found = re.search(r"(\d+)\.(\d+)\.(\d+)", proc.stdout)
    assert found, proc.stdout
    return tuple(int(part) for part in found.groups())


def test_the_agent_sdk_is_pinned_exactly():
    """An open range let each image build take whatever SDK was newest that day,
    so which CLI it carried — and whether that CLI had the switch — moved with
    the build date."""
    pyproject = (Path(__file__).resolve().parents[1] / "pyproject.toml").read_text()
    assert re.search(r'"claude-agent-sdk==\d+\.\d+\.\d+"', pyproject), pyproject


def test_the_bundled_cli_carries_the_scrub_switch():
    """Pinning the SDK is half the guarantee; the other half is reading the CLI
    that pin actually ships. Below 2.1.83 the switch is a name nothing behind
    reads, so neither value means anything — which is the one failure a setting
    cannot announce by itself, and the floor that keeps turning it back on a
    one-line change rather than an upgrade."""
    version = _bundled_cli_version()
    assert version >= MIN_SCRUB_CLI, f"bundled CLI {version} predates the switch"


def test_the_bundled_cli_runs_the_example_model():
    """The example names Opus 5.5, which needs Claude Code 2.1.280. The CLI is
    whatever the SDK pin bundles, so moving that pin back below 0.2.158 is the one
    edit that would quietly hand the model to a CLI that does not know it."""
    assert example_config().model == "claude-opus-5-5"
    version = _bundled_cli_version()
    assert version >= MIN_OPUS_5_5_CLI, f"bundled CLI {version} cannot run Opus 5.5"


# --- the paratrooper/* branch cap (effectful: counts the site checkout) -------

def _seed_site_checkout(tmp_path, n_branches):
    """A temp git checkout holding ``n_branches`` local paratrooper/* branches
    (same `git init` bootstrap the siterepo tests use)."""
    root = tmp_path / "site"
    root.mkdir()
    subprocess.run(["git", "init", "-b", "main", str(root)], check=True, capture_output=True)
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com",
         "-c", "commit.gpgsign=false", "commit", "--allow-empty", "-m", "seed"],
        cwd=root, check=True, capture_output=True,
    )
    for i in range(n_branches):
        subprocess.run(
            ["git", "branch", f"paratrooper/b{i}"], cwd=root, check=True, capture_output=True
        )
    return root


def _call_hook(hook, command):
    payload = {"tool_name": "Bash", "tool_input": {"command": command}}
    return asyncio.run(hook(payload, None, None))


def test_branch_cap_denies_eighth_creation(tmp_path):
    root = _seed_site_checkout(tmp_path, 7)
    hook = make_main_guard_hook("main", repo_root=root)
    out = _call_hook(hook, "git checkout -B paratrooper/new")
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    reason = out["hookSpecificOutput"]["permissionDecisionReason"]
    # the agent reads deny reasons: it must be told the way out
    assert "reuse" in reason and "clean up" in reason


def test_branch_cap_allows_seventh_creation(tmp_path):
    root = _seed_site_checkout(tmp_path, 6)
    hook = make_main_guard_hook("main", repo_root=root)
    assert _call_hook(hook, "git checkout -B paratrooper/new") == {}


def test_branch_cap_spares_existing_branches(tmp_path):
    root = _seed_site_checkout(tmp_path, 7)
    hook = make_main_guard_hook("main", repo_root=root)
    # re-creating / switching to an existing paratrooper branch never caps
    assert _call_hook(hook, "git checkout -B paratrooper/b0 origin/paratrooper/b0") == {}
    assert _call_hook(hook, "git checkout paratrooper/b3") == {}
    # non-creating commands are untouched by the cap
    assert _call_hook(hook, "git status") == {}
    # and the pure allowlist still runs ahead of the cap
    deny = _call_hook(hook, "git checkout -B feature/x")
    assert deny["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_branch_cap_skipped_without_repo_root():
    # no site checkout configured: the hook stays fully pure, cap disabled
    hook = make_main_guard_hook("main")
    assert _call_hook(hook, "git checkout -B paratrooper/anything") == {}


# --- no road to GitHub from the shell at all (checklist 2.1) ------------------
#
# The session env used to hand the shell a live GitHub token, so anything that
# could speak HTTP was an authorised API client. It carries none now: pushing
# and pull requests are worker-owned tools. Every refusal below has to name
# those tools, because a denial the agent cannot act on is one it routes around.

_GITHUB_DENIED = [
    # --- reaching a GitHub host with something that isn't git or gh ---
    "curl -s https://api.github.com/repos/o/r/pulls",
    'curl -X POST -H "Authorization: bearer $GH_TOKEN" https://api.github.com/repos/o/r/pulls',
    "wget -qO- https://api.github.com/user",
    "curl https://raw.githubusercontent.com/o/r/main/index.json",
    "curl https://objects.githubusercontent.com/blob",
    "curl https://github.com/o/r/pull/7",
    """python -c "import requests; requests.post('https://api.github.com/repos/o/r/pulls')" """,
    """python3 -c "import httpx; httpx.get('https://github.com/o/r')" """,
    """node -e "fetch('https://api.github.com/user')" """,
    'bash -c "curl https://api.github.com/repos/o/r/pulls"',  # nested wrapper
    "sh -c 'wget https://api.github.com/user'",
    "git log --oneline | curl -X POST -d @- https://api.github.com/gists",  # pipe
    "git status && curl https://api.github.com/user",  # chained after a legal git
    'gh pr list && curl https://api.github.com/user',  # chained after a legal gh
    "HOST=api.github.com; curl https://$HOST/user",  # assembled in a variable
    'gh pr create --title x --body "$(curl -s https://api.github.com/user)"',  # substitution
    # --- reading the token back out of the environment ---
    "echo $GH_TOKEN",
    "echo ${GITHUB_TOKEN}",
    "echo $PARATROOPER_GIT_ASKPASS_TOKEN",
    """python -c "import os; print(os.environ['GH_TOKEN'])" """,
    """node -e "console.log(process.env.GH_TOKEN)" """,
    "env",
    "env | grep TOKEN",
    "printenv",
    "printenv GH_TOKEN",
    "export -p",
    "export",
    "set",
    "cat /proc/self/environ",
    "tr -d '\\0' < /proc/1/environ",
    """python -c "print(open('/proc/self/environ').read())" """,
    'gh pr create --title x --body "$(printenv GH_TOKEN)"',  # substitution
    # --- git, wherever it would open a connection ---
    "git push -u origin paratrooper/x",
    "git push origin --delete paratrooper/stale",
    "git fetch origin",
    "git pull",
    "git clone https://github.com/o/r.git /tmp/r",
    "git ls-remote origin",
    # --- gh, which is neither allowed nor installed any more ---
    "gh",
    "gh pr list --json title,headRefName,url",
    "gh pr view 7",
    'gh pr create --title x --body y',
    "gh pr status",
    "gh pr checks",
    "gh auth status",
    "gh --version",
    "gh help",
    "gh api repos/o/r/pulls",
    "gh api --method POST repos/o/r/pulls -f title=x",
    "gh pr merge 5",
    "gh pr close 3",
    "gh pr edit 3 --base main",
    "gh repo delete o/r",
    "gh repo clone o/r",
    "gh release create v1",
    "gh secret set FOO",
    "gh auth login",
    "gh auth token",
    "gh auth refresh",
    "gh run list",
    "gh workflow run deploy",
]


@pytest.mark.parametrize("command", _GITHUB_DENIED)
def test_github_roads_other_than_git_and_gh_are_denied(command):
    assert git_violation(command, "main") is not None


@pytest.mark.parametrize("command", _GITHUB_DENIED)
def test_github_denials_name_the_sanctioned_route(command):
    """A denial the agent can't act on is one it will try to route around, so
    every refusal has to point at the way through — which is now three tools,
    not a command."""
    reason = git_violation(command, "main")
    for tool_name in ("push_branch", "open_pull_request", "list_pull_requests"):
        assert tool_name in reason, reason


@pytest.mark.parametrize(
    "command",
    [
        # git, for the local work that is all the shell has left
        "git checkout -B paratrooper/twen-new-photo",
        "git add -A",
        'git commit -m "add the twen pin"',
        "git status --short",
        "git log --oneline -5",
        # HTTP to anything that isn't GitHub stays open: the Astro dev server,
        # an image the user linked, a health check
        "curl -s http://localhost:4321/",
        "curl -sI https://images.unsplash.com/photo-1234",
        "curl -o /tmp/x.jpg https://upload.wikimedia.org/x.jpg",
        # interpreters with nothing to do with GitHub
        """python -c "import json; print(json.dumps({'a': 1}))" """,
        'node -e "console.log(1 + 1)"',
        "npm run build",
        # ordinary environment work
        "export FOO=bar",
        "export NODE_ENV=production && npm run build",
        "set -euo pipefail",
    ],
)
def test_the_sanctioned_routes_stay_open(command):
    assert git_violation(command, "main") is None


def test_gh_is_refused_whatever_follows_it():
    """`gh` was an allowlist of pull-request commands while the shell held a
    token. It holds none and the binary is out of the image, so every spelling
    gets the same answer, and the answer says why and what to use instead."""
    for command in ("gh repo delete o/r", "gh pr list", "gh --version", "gh"):
        reason = git_violation(command, "main")
        assert reason is not None, command
        assert "no gh command is allowed" in reason, reason
        assert "push_branch" in reason, reason


def test_a_leading_assignment_does_not_hide_the_command():
    """`FOO=bar git push ...` is a git command with a one-shot env var in front.
    Read literally its head token is `FOO=bar`, the allowlist never runs, and the
    whole fence is one assignment away from being off."""
    for command in (
        "FOO=bar git push origin feature/x",
        "FOO=bar git checkout -b feature/x",
        "GIT_ASKPASS=/tmp/x git push origin main",
        "FOO=bar gh api repos/o/r",
        "HOST=api.github.com",  # an assignment on its own still names the host
        "FOO=bar git push origin paratrooper/x",  # the namespace is no exemption
        "FOO=bar gh pr list",
    ):
        assert git_violation(command, "main") is not None, command
    for command in (
        "FOO=bar git checkout -b paratrooper/x",
        "FOO=bar git commit -m x",
        "NODE_ENV=production npm run build",
    ):
        assert git_violation(command, "main") is None, command
    # and the branch cap counts the branch such a command would create
    from paratrooper.agent.hooks import branch_creation_targets

    assert branch_creation_targets("FOO=bar git checkout -b paratrooper/x") == ["paratrooper/x"]


def test_github_fence_leaves_the_branch_prefix_alone():
    """The GitHub rules and the configured-namespace rules are independent: the
    fence must not shift what counts as an agent branch."""
    assert git_violation("git checkout -B blimp/x", "main", "blimp") is None
    assert git_violation("git branch -D blimp/x", "main", "blimp") is None
    assert git_violation("curl https://api.github.com", "main", "blimp") is not None


def test_worker_image_no_longer_carries_the_github_cli():
    """`gh` was the sanctioned road while the shell held a token. It holds none,
    so a GitHub client on the PATH is only something for an injected instruction
    to reach for: the package, its apt source and its keyring all come out."""
    dockerfile = (Path(__file__).resolve().parents[1] / "Dockerfile.worker").read_text()
    assert "cli.github.com" not in dockerfile
    assert "githubcli-archive-keyring" not in dockerfile
    assert not re.search(r"apt-get install[^\n]*\bgh\b", dockerfile)
    assert re.search(r"apt-get install[^\n]*\bnodejs\b", dockerfile)  # the site build stays
    assert "rm -rf /var/lib/apt/lists/*" in dockerfile  # the layer still cleans up


# --- the pins hold their shape (PINNING.md) ----------------------------------
#
# Ranges in pyproject.toml, exact versions in the constraints files, digests on
# the base images. Each of those is one edit away from quietly reverting to
# "whatever was newest on the day of the rebuild", and that reversion is silent
# everywhere except here: the image still builds, the tests still pass, and the
# versions have simply moved. So the shape gets asserted rather than trusted.

REPO_ROOT = Path(__file__).resolve().parents[1]
# the [dev] extra never enters an image, so nothing pins it
PINNED_EXTRAS = {
    "agent": "constraints-agent.txt",
    "agent-plain": "constraints-agent-plain.txt",
    "web": "constraints-web.txt",
}
IMAGE_CONSTRAINTS = {
    "Dockerfile.web": "constraints-web.txt",
    "Dockerfile.worker": "constraints-agent.txt",
    "Dockerfile.worker-plain": "constraints-agent-plain.txt",
}


def _requirement_name(spec: str) -> str:
    """The bare distribution name out of a requirement string, normalized the
    way the packaging spec compares names (case-folded, runs of `-_.` to `-`)."""
    found = re.match(r"[A-Za-z0-9][A-Za-z0-9._-]*", spec.strip())
    assert found, spec
    return re.sub(r"[-_.]+", "-", found.group(0)).lower()


def _constraint_versions(filename: str) -> dict[str, str]:
    """The `name==version` lines of a constraints file, names normalized."""
    pins: dict[str, str] = {}
    for line in (REPO_ROOT / filename).read_text().splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        name, sep, version = line.partition("==")
        assert sep and version, f"{filename}: not an exact pin: {line}"
        pins[_requirement_name(name)] = version
    return pins


def _project_dependencies() -> tuple[list[str], dict[str, list[str]]]:
    import tomllib

    data = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text())
    project = data["project"]
    return project["dependencies"], project["optional-dependencies"]


def test_every_dependency_an_image_installs_is_pinned_exactly():
    """A range says what the code needs; it does not say what gets installed.
    Every package an image resolves, the declared ones here and the
    transitive ones the freeze carries, has to have exactly one version named
    in that image's constraints file, or a rebuild is free to pick another."""
    base, extras = _project_dependencies()
    for extra, filename in PINNED_EXTRAS.items():
        pins = _constraint_versions(filename)
        for spec in base + extras[extra]:
            name = _requirement_name(spec)
            assert name in pins, f"{name} is declared for [{extra}] but unpinned in {filename}"


def test_the_image_extras_keep_their_own_pin_sets():
    """One shared list would let the web image's resolution reach a version
    chosen for the worker's tree. The files are separate so each image's pins
    are a reading of that image, and the packages that are genuinely only one
    service's stay only one service's."""
    web = _constraint_versions("constraints-web.txt")
    agent = _constraint_versions("constraints-agent.txt")
    plain = _constraint_versions("constraints-agent-plain.txt")
    assert "playwright" not in web and "claude-agent-sdk" not in web
    assert "fastapi" not in agent and "pywebpush" not in agent
    assert not {"playwright", "greenlet", "pyee", "fastapi", "pywebpush",
                "pygithub", "github3-py", "ghapi"} & plain.keys()
    # These remain required through the SDK's MCP dependency. Omitting their
    # pins would let installation silently choose new versions, not remove them.
    assert {"pyjwt", "cryptography", "numpy", "scipy", "pillow"} <= plain.keys()
    # where they do overlap they must agree, or the shared base deps would mean
    # two different numpys depending on which image you asked
    from itertools import combinations

    sets = {extra: _constraint_versions(path) for extra, path in PINNED_EXTRAS.items()}
    for left, right in combinations(sets, 2):
        for name in sets[left].keys() & sets[right].keys():
            assert sets[left][name] == sets[right][name], f"{name}: {left} vs {right}"


def test_the_sdk_pin_lives_in_pyproject_not_only_the_constraints():
    """The SDK is the one version whose reason is worth reading beside it, so it
    stays an `==` in pyproject.toml as well as a line in the constraints."""
    _, extras = _project_dependencies()
    for extra in ("agent", "agent-plain"):
        assert "claude-agent-sdk==0.2.158" in extras[extra]
        assert _constraint_versions(PINNED_EXTRAS[extra])["claude-agent-sdk"] == "0.2.158"


def test_no_image_ships_a_config_folder():
    """The configuration arrives at run time in one variable. A copy baked into
    an image would be a second source able to disagree with it, and the old
    bundled default is exactly what the migration has to step around."""
    for name in IMAGE_CONSTRAINTS:
        dockerfile = (REPO_ROOT / name).read_text()
        assert "COPY config" not in dockerfile, name
    assert not (REPO_ROOT / "config" / "paths.toml").exists()
    assert (REPO_ROOT / "config" / "paratrooper.example.toml").is_file()


def test_the_private_source_is_ignored_by_git_and_by_docker():
    """It names one person's site, repository and commit identity. Not a secret
    store — secrets are environment variables — but not a committed file either."""
    assert "config/paratrooper.toml" in (REPO_ROOT / ".gitignore").read_text()
    assert "config/paratrooper.toml" in (REPO_ROOT / ".dockerignore").read_text()


def test_the_blueprint_declares_one_config_route_and_no_removed_names():
    """A Blueprint may declare a key without carrying its value, which is why
    the environment route can be declared here at all and a secret file could
    not have been."""
    blueprint = (REPO_ROOT / "render.yaml").read_text()
    assert blueprint.count(f"key: {CONFIG_VAR}") == 2  # web and worker
    # declared, never valued: the value is set by the push command or by hand
    for block in blueprint.split(f"key: {CONFIG_VAR}")[1:]:
        assert block.lstrip().startswith("sync: false")
    for gone in (f"key: {LEGACY_CONFIG_VAR}\n", "PARATROOPER_REMOTE",
                 "PARATROOPER_GIT_NAME", "PARATROOPER_GIT_EMAIL", "config/paths.toml"):
        assert gone not in blueprint, gone
    # the worker keeps its site root; the web no longer carries an unused one
    assert blueprint.count(f"key: {SITE_ROOT_VAR}") == 1
    web, worker = blueprint.split("- type: worker")
    assert f"key: {SITE_ROOT_VAR}" not in web
    assert f"key: {SITE_ROOT_VAR}" in worker
    assert web.count(f"key: {INBOX_VAR}") == 1 and worker.count(f"key: {INBOX_VAR}") == 1


def test_the_env_example_documents_the_one_route_and_drops_the_removed_names():
    example = (REPO_ROOT / ".env.example").read_text()
    assert f"{CONFIG_VAR}=" in example
    assert INBOX_VAR in example and SITE_ROOT_VAR in example
    for gone in (f"{LEGACY_CONFIG_VAR}=", "PARATROOPER_REMOTE",
                 "PARATROOPER_GIT_NAME", "PARATROOPER_GIT_EMAIL"):
        assert gone not in example, gone
    # and it says how to produce the value
    assert "base64" in example


def test_all_images_pin_their_base_by_digest():
    """A tag is a moving pointer. `python:3.12-slim` meant one image the day the
    service last deployed and means another after the next upstream rebuild, so
    the tag alone makes the floor of both images a function of the date."""
    python_bases = set()
    for name in IMAGE_CONSTRAINTS:
        for line in (REPO_ROOT / name).read_text().splitlines():
            if not line.startswith("FROM "):
                continue
            assert re.search(r"@sha256:[0-9a-f]{64}", line), f"{name}: undigested base: {line}"
            if line.startswith("FROM python:"):
                python_bases.add(line.split()[1])
    assert len(python_bases) == 1


def test_all_images_install_under_their_constraints():
    """The constraints files only bind if the build passes them. Dropping the
    `-c` leaves the pins sitting in the repo doing nothing, which looks exactly
    like being pinned right up until the versions move."""
    for name, filename in IMAGE_CONSTRAINTS.items():
        dockerfile = (REPO_ROOT / name).read_text()
        assert re.search(rf"pip install[^\n]*-c {re.escape(filename)}", dockerfile), name
        assert filename in dockerfile.split("RUN pip install")[0], f"{name}: {filename} not copied"


def test_plain_image_keeps_the_wrapper_and_isolation_without_site_tools():
    dockerfile = (REPO_ROOT / "Dockerfile.worker-plain").read_text()
    commands = re.sub(r"(?m)^\s*#.*$", "", dockerfile)
    assert not re.search(r"\b(git|nodejs|npm|npx|gh|playwright|chromium)\b", commands)
    assert '".[agent-plain]"' in commands
    assert "ca-certificates bubblewrap socat" in commands
    assert "docker/worker-entrypoint.sh /usr/local/bin/worker-entrypoint" in commands
    assert 'ENTRYPOINT ["worker-entrypoint"]' in commands
    assert "USER app" in commands
    assert "--uid 1000" in commands and "chown -R app:app" in commands
    assert "chmod 0700 /home/app/.ssh" in commands
    assert "PARATROOPER_INBOX=/tmp/paratrooper-inbox" in commands
    assert "site_checkout" not in commands
    assert "LICENSE.md" in commands


def test_the_phone_app_builds_from_its_lock_file():
    """`npm ci` fails when the lock and the manifest disagree; `npm install`
    quietly rewrites the lock and moves on. The lock is the phone app's pin, so
    the build has to be the command that refuses to drift from it."""
    dockerfile = (REPO_ROOT / "Dockerfile.web").read_text()
    assert "npm ci" in dockerfile
    assert not re.search(r"RUN npm install\b", dockerfile)
    assert (REPO_ROOT / "pwa" / "package-lock.json").exists()


def test_the_mac_app_pins_every_crate_exactly():
    """Every crate of the Mac app is named with `=`, so a build resolves exactly what was
    checked, and the resolution is committed. Cargo reads a bare "1.2" as "^1.2"."""
    cargo = tomllib.loads((REPO_ROOT / "mac" / "src-tauri" / "Cargo.toml").read_text())
    tables = [cargo.get("dependencies", {}), cargo.get("build-dependencies", {})]
    for target in cargo.get("target", {}).values():
        tables += [target.get("dependencies", {}), target.get("build-dependencies", {})]
    entries = {name: spec for table in tables for name, spec in table.items()}
    assert entries
    for name, spec in entries.items():
        version = spec if isinstance(spec, str) else spec.get("version", "")
        assert version.startswith("="), f"{name} is not pinned with =: {spec!r}"
    assert (REPO_ROOT / "mac" / "src-tauri" / "Cargo.lock").exists()


def test_the_mac_app_pins_its_tauri_command_line():
    """The Tauri command line is exact in `mac/package.json` and locked, so `npm ci` in
    `mac/` builds with the version that was checked."""
    package = json.loads((REPO_ROOT / "mac" / "package.json").read_text())
    dev = package["devDependencies"]
    assert "@tauri-apps/cli" in dev
    for name, version in dev.items():
        assert not version.startswith(("^", "~")), f"{name} floats: {version}"
    assert (REPO_ROOT / "mac" / "package-lock.json").exists()


def test_the_mac_app_has_one_version():
    """`tauri.conf.json`, `Cargo.toml` and `package.json` name the same version, so the app
    a release is tagged for is the app that was built."""
    conf = json.loads((REPO_ROOT / "mac" / "src-tauri" / "tauri.conf.json").read_text())
    cargo = tomllib.loads((REPO_ROOT / "mac" / "src-tauri" / "Cargo.toml").read_text())
    package = json.loads((REPO_ROOT / "mac" / "package.json").read_text())
    assert conf["version"] == cargo["package"]["version"] == package["version"]


# --- the configured branch word ([site] branch_prefix) ------------------------

def test_git_violation_fences_the_configured_prefix():
    """The namespace the guard fences is the site's configured word. Configure
    'blimp' and blimp/* becomes the allowlist — the old paratrooper/* names are
    then as forbidden as any other stranger."""
    for command in (
        "git checkout -B blimp/twen-new-photo",
        "git switch -c blimp/x",
        "git branch -D blimp/stale",
        "git branch -m blimp/old blimp/new",
    ):
        assert git_violation(command, "main", "blimp") is None, command
    for command in (
        "git checkout -B paratrooper/x",
        "git switch -c paratrooper/x",
        "git branch -D paratrooper/x",
        "git checkout paratrooper/x",
    ):
        assert git_violation(command, "main", "blimp") is not None, command
    # the default-branch, merge and connection rules don't move with the prefix
    assert git_violation("git push origin blimp/x", "main", "blimp") is not None
    assert git_violation("git merge blimp/x", "main", "blimp") is not None
    assert git_violation("git checkout -B main origin/main", "main", "blimp") is None


def test_violation_messages_name_the_configured_prefix():
    """The deny reason is the only place the agent learns the namespace from, so
    it must quote the configured word and never the built-in default."""
    for command in (
        "git checkout -B feature/x",
        "git checkout feature/x",
        "git branch -D feature/x",
        "git branch feature/x",
    ):
        reason = git_violation(command, "main", "blimp")
        assert reason is not None, command
        assert "blimp/" in reason, reason
        assert "paratrooper" not in reason, reason


def test_configured_prefix_takes_either_spelling():
    """The config holds the bare word, the hook's own constant carries the
    slash; both must name the same namespace."""
    for spelling in ("blimp", "blimp/"):
        assert git_violation("git checkout -B blimp/x", "main", spelling) is None
        assert git_violation("git checkout -B blimpx", "main", spelling) is not None


def test_omitted_prefix_is_exactly_the_default():
    """Existing callers pass no prefix: that path must stay bit-for-bit what it
    was, verdict and wording alike."""
    for command in (
        "git checkout -B paratrooper/x", "git checkout -B feature/x",
        "git branch -D paratrooper/x", "git branch -D feature/x",
        "git checkout -B main origin/main", "git status",
    ):
        assert git_violation(command, "main") == git_violation(command, "main", "paratrooper")


def test_hook_with_configured_prefix_denies_the_default_namespace():
    hook = make_main_guard_hook("main", branch_prefix="blimp")
    assert _call_hook(hook, "git checkout -B blimp/x") == {}
    deny = _call_hook(hook, "git checkout -B paratrooper/x")
    assert deny["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "blimp/" in deny["hookSpecificOutput"]["permissionDecisionReason"]


def test_branch_cap_counts_the_configured_prefix(tmp_path):
    """The cap counts the namespace actually in use: with 'blimp' configured,
    paratrooper/* branches sitting in the same checkout don't fill it, and seven
    blimp/* ones do."""
    root = _seed_site_checkout(tmp_path, 7)  # seven paratrooper/* branches
    hook = make_main_guard_hook("main", repo_root=root, branch_prefix="blimp")
    assert _call_hook(hook, "git checkout -B blimp/new") == {}  # none of ITS branches exist
    for i in range(7):
        subprocess.run(
            ["git", "branch", f"blimp/b{i}"], cwd=root, check=True, capture_output=True
        )
    deny = _call_hook(hook, "git checkout -B blimp/new")
    reason = deny["hookSpecificOutput"]["permissionDecisionReason"]
    assert "7 local blimp/* branches" in reason
    assert "reuse" in reason and "clean up" in reason
    assert _call_hook(hook, "git checkout -B blimp/b0") == {}  # existing: never caps


# --- the prompt: rendered from the example, never from anyone's own values ---
#
# The byte-equality gate against the private source is run by hand at
# implementation time and recorded in the plan's agent notes; it is deliberately
# not committed, because committing it would mean committing the prompt.

EXAMPLE_PROMPT = render_system_prompt(example_config().pinboard)

# the paragraph that says the shell has no road to GitHub at all; quoted here
# so the tests can subtract it
_GITHUB_RULE = (
    "GITHUB IS REACHABLE ONLY THROUGH `push_branch`, `open_pull_request` AND "
    "`list_pull_requests`. Your shell holds no GitHub credential of any kind, so "
    "nothing in it can reach github.com or api.github.com: not `git push`, not "
    "`git fetch`, not curl or wget, not a Python or Node request, and `gh` is not "
    "installed. Every one of those is refused before it runs, so going around the "
    "tools only costs you a turn. The worker does the pushing and the pull request "
    "for you, with a credential you never see and must never go looking for."
)


def test_prompt_sends_every_github_step_through_the_tools():
    """The guard refuses a push or a `gh` line, but a refusal the agent never
    expected costs it a turn — the instruction has to say so up front, and name
    the three tools that do work. And no instruction anywhere may still tell it
    to run a command that cannot work."""
    assert _GITHUB_RULE in EXAMPLE_PROMPT
    assert EXAMPLE_PROMPT.count(_GITHUB_RULE) == 1
    assert "api.github.com" in EXAMPLE_PROMPT
    for tool_name in ("push_branch", "open_pull_request", "list_pull_requests"):
        assert f"`{tool_name}`" in EXAMPLE_PROMPT, tool_name
    # nothing is left telling the agent to reach GitHub itself
    for gone in ("gh pr ", "gh api", "report_pr", "git push -u", "git fetch"):
        assert gone not in EXAMPLE_PROMPT.replace(
            "not `git push`, not `git fetch`", ""
        ), gone


def test_prompt_first_look_sweeps_interrupted_leftovers():
    """WORKFLOW step 1c: an interrupted earlier run (a mid-run cancel kills the
    session wherever it stood) can strand a dirty tree or a pushed-but-PR-less
    branch. The standing first look must tell the agent to sweep both — and to
    spare the open PR's branch it is continuing."""
    assert "1c." in EXAMPLE_PROMPT
    assert "`git checkout -- .`" in EXAMPLE_PROMPT  # dirty tree: discard
    assert "`git clean -fd`" in EXAMPLE_PROMPT
    assert "`git branch -D <branch>`" in EXAMPLE_PROMPT  # stray local branch
    # the remote half of that sweep is gone with the credential: the agent
    # cannot delete a branch on GitHub, and the prompt must not ask it to try
    assert "git push origin --delete" not in EXAMPLE_PROMPT
    assert "not yours to tidy" in EXAMPLE_PROMPT
    assert "never clean up" in EXAMPLE_PROMPT  # the open PR's branch is spared


def test_every_slot_is_filled_from_the_configured_values():
    """The prompt is the only thing telling the agent whose board this is, what
    it is called, where the stages sit and what to name a branch. Every one of
    those is now configuration, and a slot left unrendered would be the agent
    reading a template at it."""
    pinboard = example_config().pinboard
    rendered = render_system_prompt(pinboard)
    for slot in prompt_mod.SLOTS:
        assert slot not in rendered, slot
    assert "[[screenshot]]" not in rendered and "[[/screenshot]]" not in rendered
    assert f"maintains {pinboard.owner}'s polaroid pinboard at {pinboard.site}" in rendered
    assert f"three sibling folders under {pinboard.stages_parent}/)" in rendered
    for name in (pinboard.pins_name, pinboard.archive_name, pinboard.later_name):
        assert f"`{name}/`" in rendered, name
    assert f"{pinboard.branch_prefix}/<short-slug>" in rendered


def test_the_schema_braces_survive_rendering():
    """The prompt quotes the pin schema, whose own braces are literal text the
    agent has to read. Rendering is a named replace precisely so str.format
    cannot eat them."""
    assert "`position {x,y}`" in EXAMPLE_PROMPT
    assert "`size {w,h}`" in EXAMPLE_PROMPT


def test_branch_instructions_follow_the_configured_prefix():
    """The prompt is the only thing telling the agent what to name its branch,
    so it has to agree with the guard: configure 'blimp' and every branch
    instruction says blimp/, with no other prefix left to trip the hook."""
    pinboard = example_config().pinboard
    base = render_system_prompt(pinboard)
    other = render_system_prompt(dataclasses.replace(pinboard, branch_prefix="blimp"))
    assert "blimp/<short-slug>" in other
    assert "blimp/twen-new-photo" in other  # the worked example
    assert "`blimp/*` branch" in other  # step 1c's stray-branch sweep
    assert f"{pinboard.branch_prefix}/" not in other
    # either spelling of the same word renders identically
    assert render_system_prompt(dataclasses.replace(pinboard, branch_prefix="blimp/")) == other
    # and nothing BUT the branch instructions moved
    assert other == base.replace(f"{pinboard.branch_prefix}/", "blimp/")
    assert base.count(f"{pinboard.branch_prefix}/") == 3


def test_build_system_prompt_appends_the_digest():
    cfg = example_config()
    assert build_system_prompt(cfg) == render_system_prompt(cfg.pinboard)
    assert build_system_prompt(cfg, "digest") == (
        render_system_prompt(cfg.pinboard) + "\n\n--- SESSION CONTEXT ---\ndigest"
    )


def test_the_screenshot_block_follows_the_screenshot_table():
    """One predicate decides both the tool and the prompt text, so a deployment
    with no board capture is never told to call a tool it does not have."""
    pinboard = example_config().pinboard
    with_table = render_system_prompt(pinboard)
    without = render_system_prompt(dataclasses.replace(pinboard, screenshot=None))

    assert "SCREENSHOTS SHOW THE CURRENT CHECKOUT" in with_table
    assert "`screenshot_board`" in with_table

    assert "SCREENSHOTS SHOW THE CURRENT CHECKOUT" not in without
    assert "screenshot" not in without.lower()
    # the removals leave prose behind, not a seam
    assert "[[" not in without and "]]" not in without
    assert "\n\n\n" not in without
    assert "already waiting. Look further back" in without
    assert "but skip placement — nothing on the board changed." in without
    assert len(without) < len(with_table)
    # everything that is not about the capture is untouched
    for kept in (_GITHUB_RULE, "THE RECENT THREAD IS YOUR SHORT-TERM MEMORY",
                 "ABSOLUTELY NO EM DASHES", "PLAIN TEXT ONLY."):
        assert kept in without


# --- the plain prompt: the same voice, none of the site ----------------------

# Every word a plain session must never be told it has. A plain deployment has
# no repository, no stages and no board capture, and a prompt that mentions one
# is a prompt that makes the agent reach for a tool it was not given.
_PLAIN_ABSENCE_LIST = (
    "pin", "pins", "board", "boards", "site", "folder", "folders", "stage",
    "git", "github", "commit", "branch", "pull request", "publish", "published",
    "screenshot", "changelog", "inbox", "polaroid", "cloth", "merge",
)


def test_the_plain_prompt_says_what_a_plain_session_actually_has():
    """The presence half of the list: the product name, the two web tools, the
    recent-thread marker, and the two voice rules that matter most on a phone."""
    plain = prompt_mod.PLAIN_SYSTEM_PROMPT
    assert "Paratrooper" in plain
    assert "`WebSearch`" in plain and "`WebFetch`" in plain
    assert "[recent thread]" in plain
    assert "PLAIN TEXT ONLY" in plain
    assert "NO EM DASHES" in plain
    assert "photos that arrive in the message" in plain
    # and it says plainly that there is nothing else, so an absent tool reads as
    # a boundary rather than as something to hunt for
    assert "no shell" in plain and "cannot read or write files" in plain


@pytest.mark.parametrize("word", _PLAIN_ABSENCE_LIST)
def test_the_plain_prompt_carries_no_pinboard_vocabulary(word):
    """Whole words, both spellings of the prompt (with and without Spotify).

    Whole words on purpose: a substring rule would fail on 'keyboard' and
    'opposite' and teach the next reader to weaken the test rather than the
    prompt. Nothing in these prompts contains one of these words as a part,
    which the assertion below states rather than assumes."""
    for text in (prompt_mod.PLAIN_SYSTEM_PROMPT, prompt_mod.plain_system_prompt(spotify=True)):
        assert not re.search(rf"\b{word}\b", text, flags=re.IGNORECASE), word
        assert word.lower() not in text.lower(), f"{word} appears as part of another word"


def test_the_plain_prompt_names_nobody_and_has_no_unfilled_slot():
    """No slots at all: there is no configured owner and no site to fill in, so
    a brace left in the text could only be a template bug."""
    for text in (prompt_mod.PLAIN_SYSTEM_PROMPT, prompt_mod.plain_system_prompt(spotify=True)):
        assert "{" not in text and "}" not in text
        assert "[[" not in text and "]]" not in text  # every region marker resolved
        for slot in prompt_mod.SLOTS:
            assert slot not in text
        # and the example's placeholder owner/site never reach it either
        assert example_config().pinboard.owner not in text
        assert example_config().pinboard.site not in text


def test_no_dash_appears_in_the_plain_prompt_text():
    """The prompt forbids em and en dashes, so it cannot contain one itself, and
    the rule states the ban in words rather than by printing the characters. The
    only hyphen allowed is the bullet marker at the start of a line."""
    for text in (prompt_mod.PLAIN_SYSTEM_PROMPT, prompt_mod.plain_system_prompt(spotify=True)):
        for dash in ("—", "–", "‒", "−", "‐", "‑"):
            assert dash not in text, repr(dash)
        for line in text.splitlines():
            body = line[2:] if line.startswith("- ") else line
            assert "-" not in body, line


def test_the_spotify_line_appears_only_when_the_tool_is_registered():
    """Same rule as the screenshot block: the optional line is present exactly
    when the session declares the tool, and its removal leaves prose."""
    without = prompt_mod.plain_system_prompt(spotify=False)
    with_tool = prompt_mod.plain_system_prompt(spotify=True)

    assert "`resolve_spotify`" in with_tool and "Spotify" in with_tool
    assert "resolve_spotify" not in without and "Spotify" not in without
    assert without == prompt_mod.PLAIN_SYSTEM_PROMPT  # the constant is the common case
    assert len(without) < len(with_tool)
    for text in (without, with_tool):
        assert "\n\n\n" not in text
        assert "- That is the whole set." in text


def test_build_system_prompt_dispatches_on_the_profile(tmp_path):
    """One call site in the worker, two prompts. The digest is a pinboard thing:
    it is the changelog's recent entries, and plain has no changelog."""
    plain = plain_config(tmp_path)
    assert build_system_prompt(plain) == prompt_mod.PLAIN_SYSTEM_PROMPT
    assert build_system_prompt(plain, spotify=True) == prompt_mod.plain_system_prompt(
        spotify=True
    )
    # a digest handed to a plain session is not appended: there is nothing on a
    # plain deployment that produces one, and the prompt never mentions it
    assert build_system_prompt(plain, "ignored digest") == prompt_mod.PLAIN_SYSTEM_PROMPT

    pinboard = pinboard_config(tmp_path)
    assert build_system_prompt(pinboard) == render_system_prompt(pinboard.pinboard)
    assert "Paratrooper" in build_system_prompt(pinboard)


# --- auth (3.2): manual mode, no fallback ------------------------------------

def test_auth_subscription_requires_token_and_clears_api_key(monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "oat-123")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-should-be-cleared")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "tok-should-be-cleared")
    assert configure_auth("subscription") == "subscription"
    import os

    assert os.environ.get("ANTHROPIC_API_KEY") is None  # cleared so it can't win precedence
    assert os.environ.get("ANTHROPIC_AUTH_TOKEN") is None
    assert os.environ.get("CLAUDE_CODE_OAUTH_TOKEN") == "oat-123"


def test_auth_subscription_missing_token_hard_errors(monkeypatch):
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    with pytest.raises(ConfigError, match="subscription"):
        configure_auth("subscription")


def test_auth_api_requires_key_and_clears_oauth(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-real")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "oat-should-be-cleared")
    assert configure_auth("api") == "api"
    import os

    assert os.environ.get("CLAUDE_CODE_OAUTH_TOKEN") is None


def test_auth_invalid_mode_hard_errors(monkeypatch):
    monkeypatch.delenv("AGENT_AUTH", raising=False)
    with pytest.raises(ConfigError):
        configure_auth("")
    with pytest.raises(ConfigError):
        configure_auth("both")


def test_require_env_loud(monkeypatch):
    monkeypatch.delenv("SOME_SECRET", raising=False)
    with pytest.raises(ConfigError):
        require_env("SOME_SECRET")


# --- the typed schema and its one delivery route -----------------------------
#
# Every case here is built from the committed example, mutated, and run through
# the same validator the services boot with. Nothing reads config/paratrooper.toml.


def _toml(table: dict) -> str:
    """The smallest TOML writer that covers this schema, so a rejection test can
    say what it means in Python and still exercise the real parser."""
    def render(value):
        if isinstance(value, bool):
            return "true" if value else "false"
        if isinstance(value, int | float):
            return str(value)
        if isinstance(value, list):
            return "[" + ", ".join(render(v) for v in value) + "]"
        return json.dumps(str(value))

    def flatten(prefix, table):
        scalars, tables = [], []
        for key, value in table.items():
            name = f"{prefix}.{key}" if prefix else key
            if isinstance(value, dict):
                tables.append((name, value))
            else:
                scalars.append(f"{name} = {render(value)}")
        return scalars, tables

    root_scalars, root_tables = flatten("", table)
    lines = list(root_scalars)
    for name, sub in root_tables:
        sub_scalars, sub_tables = flatten("", sub)
        lines += ["", f"[{name}]", *sub_scalars]
        for deep_name, deep in sub_tables:
            deep_scalars, _ = flatten("", deep)
            lines += ["", f"[{name}.{deep_name}]", *deep_scalars]
    return "\n".join(lines) + "\n"


def _set_env(monkeypatch, table, *, inbox=None, site_root=None):
    monkeypatch.delenv(LEGACY_CONFIG_VAR, raising=False)
    monkeypatch.setenv(CONFIG_VAR, encoded(_toml(table)))
    if inbox is None:
        monkeypatch.delenv(INBOX_VAR, raising=False)
    else:
        monkeypatch.setenv(INBOX_VAR, str(inbox))
    if site_root is None:
        monkeypatch.delenv(SITE_ROOT_VAR, raising=False)
    else:
        monkeypatch.setenv(SITE_ROOT_VAR, str(site_root))


def test_the_committed_example_is_a_valid_source():
    """The example is documentation only if it is also correct. It is the thing
    every test below mutates, so a broken one would quietly weaken all of them."""
    cfg = parse_config(example_text(), source="example")
    assert cfg.schema == 1
    assert cfg.profile == "pinboard"
    assert cfg.pinboard is not None
    assert cfg.pinboard.screenshot is not None
    assert cfg.shell_isolation is False  # absent means off
    assert 1 <= cfg.uploads.ttl_hours <= 168
    # the example must not carry anybody's real deployment
    text = example_text()
    for private in ("theonetrueakash", "Akash", "paratrooper-98cc", "AsteroidHunter"):
        assert private not in text, private


def test_validation_is_pure_and_needs_no_environment(monkeypatch):
    """`deploy check` runs on a laptop with no inbox, no checkout, no secret and
    no network. If validation ever reached for one of those, this is where it
    would show up."""
    for name in (CONFIG_VAR, LEGACY_CONFIG_VAR, INBOX_VAR, SITE_ROOT_VAR):
        monkeypatch.delenv(name, raising=False)
    cfg = validate_config(example_table(), source="pure")
    assert cfg.inbox is None  # nothing was bound
    assert cfg.pinboard.site_root is None
    # and the relative site values survive without a checkout, which is exactly
    # what the web service holds
    assert cfg.pinboard.pins_rel.endswith("pins-on-display")
    with pytest.raises(ConfigError, match=SITE_ROOT_VAR):
        _ = cfg.pinboard.pins_dir
    with pytest.raises(ConfigError, match=INBOX_VAR):
        cfg.require_inbox()


def test_runtime_load_binds_exactly_the_two_machine_paths(tmp_path, monkeypatch):
    _set_env(monkeypatch, example_table(),
             inbox=tmp_path / "inbox", site_root=tmp_path / "checkout")
    cfg = load_config(require_site_root=True)
    assert cfg.inbox == tmp_path / "inbox"
    pinboard = cfg.pinboard
    assert pinboard.site_root == tmp_path / "checkout"
    # stages resolve UNDER the site root, never beside the source or the cwd
    assert pinboard.pins_dir == tmp_path / "checkout" / pinboard.pins_rel
    assert pinboard.archive_dir.parent == pinboard.pins_dir.parent
    assert pinboard.later_dir.parent == pinboard.pins_dir.parent
    assert pinboard.pins_dir not in pinboard.archive_dir.parents
    assert pinboard.pins_dir not in pinboard.later_dir.parents
    assert pinboard.changelog == tmp_path / "checkout" / pinboard.changelog_rel


def test_the_web_service_needs_no_site_root(tmp_path, monkeypatch):
    """The web holds the same configuration and never has a checkout."""
    _set_env(monkeypatch, example_table(), inbox=tmp_path / "inbox")
    cfg = load_config()  # require_site_root defaults False
    assert cfg.inbox == tmp_path / "inbox"
    assert cfg.pinboard.site_root is None
    assert cfg.pinboard.branch_prefix  # what Publish actually reads


def test_relative_machine_paths_bind_to_absolute_paths(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _set_env(monkeypatch, example_table(), inbox="inbox", site_root="checkout")
    cfg = load_config(require_site_root=True)
    assert cfg.inbox == tmp_path / "inbox"
    assert cfg.pinboard.site_root == tmp_path / "checkout"


def test_a_pinboard_worker_without_a_site_root_stops_at_boot(tmp_path, monkeypatch):
    _set_env(monkeypatch, example_table(), inbox=tmp_path / "inbox")
    with pytest.raises(ConfigError, match=SITE_ROOT_VAR):
        load_config(require_site_root=True)


def test_the_inbox_path_is_required_on_both_services(monkeypatch):
    _set_env(monkeypatch, example_table())
    with pytest.raises(ConfigError, match=INBOX_VAR):
        load_config()


def test_an_unset_config_variable_stops_the_boot(tmp_path, monkeypatch):
    monkeypatch.delenv(LEGACY_CONFIG_VAR, raising=False)
    monkeypatch.setenv(INBOX_VAR, str(tmp_path))
    for value in ("", "   "):
        monkeypatch.setenv(CONFIG_VAR, value)
        with pytest.raises(ConfigError, match=CONFIG_VAR):
            load_config()
    monkeypatch.delenv(CONFIG_VAR)
    with pytest.raises(ConfigError, match=CONFIG_VAR):
        load_config()


@pytest.mark.parametrize("legacy_value", ["config/paths.toml", ""])
def test_a_still_set_old_path_variable_stops_the_boot(tmp_path, monkeypatch, legacy_value):
    """The new loader has no file route, so a deployment still carrying the old
    path variable is half migrated. Loud beats a boot that looks fine and is
    reading something nobody meant."""
    _set_env(monkeypatch, example_table(), inbox=tmp_path / "inbox")
    monkeypatch.setenv(LEGACY_CONFIG_VAR, legacy_value)
    with pytest.raises(ConfigError) as err:
        load_config()
    assert LEGACY_CONFIG_VAR in str(err.value)
    assert CONFIG_VAR in str(err.value)  # and it says where the config lives now


def test_each_delivery_step_fails_with_its_own_message():
    """Five ways this can go wrong and five different fixes: re-encode, encode
    the text itself, fix the TOML, fix the key, or set the variable."""
    with pytest.raises(ConfigError, match="base64"):
        decode_config_value("not base64 !!!")
    with pytest.raises(ConfigError, match="UTF-8"):
        decode_config_value(base64.b64encode(b"\xff\xfe\x00bad").decode())
    with pytest.raises(ConfigError, match="not valid TOML"):
        decode_config_value(encoded("schema = = 1"))
    # valid base64, valid UTF-8, valid TOML, wrong schema — and the message
    # names the key rather than the step
    broken = example_table()
    broken.pop("model")
    with pytest.raises(ConfigError, match="model"):
        decode_config_value(encoded(_toml(broken)))
    # every one of them names the variable, which is the thing to go and fix
    for bad in ("not base64 !!!", encoded("schema = = 1")):
        with pytest.raises(ConfigError, match=CONFIG_VAR):
            decode_config_value(bad)


def test_whitespace_around_the_encoded_value_is_tolerated():
    """A dashboard field and a shell both like to add newlines. The value is
    otherwise unchanged: only ASCII whitespace is stripped."""
    value = encoded(example_text())
    wrapped = "\n".join(value[i:i + 64] for i in range(0, len(value), 64))
    assert decode_config_value(f"  {wrapped}\n ").model == parse_config(example_text()).model


@pytest.mark.parametrize("whitespace", ["\u00a0", "\u2003", "\u2028"])
def test_non_ascii_whitespace_is_not_valid_base64(whitespace):
    value = encoded(example_text())
    with pytest.raises(ConfigError, match="base64"):
        decode_config_value(value[:8] + whitespace + value[8:])


@pytest.mark.parametrize("prefix", [None, "", "has space", "has/slash"])
def test_branch_prefix_errors_identify_the_config_variable(prefix):
    table = example_table()
    if prefix is None:
        table["pinboard"].pop("branch_prefix")
    else:
        table["pinboard"]["branch_prefix"] = prefix
    with pytest.raises(ConfigError) as err:
        decode_config_value(encoded(_toml(table)))
    assert CONFIG_VAR in str(err.value)
    assert "branch_prefix" in str(err.value)


@pytest.mark.parametrize("script", ["--ignore-scripts=false", "--script-shell=other", "-s"])
def test_screenshot_build_script_cannot_override_npm_options(script):
    table = example_table()
    table["pinboard"]["screenshot"]["build_script"] = script
    with pytest.raises(ConfigError, match="pinboard.screenshot.build_script"):
        validate_config(table)


def test_a_round_trip_through_the_variable_returns_the_same_values(tmp_path, monkeypatch):
    _set_env(monkeypatch, example_table(),
             inbox=tmp_path / "inbox", site_root=tmp_path / "site")
    loaded = load_config(require_site_root=True)
    direct = parse_config(example_text(), source="example")
    assert loaded.model == direct.model
    assert loaded.notifications == direct.notifications
    assert loaded.uploads == direct.uploads
    assert loaded.pinboard.owner == direct.pinboard.owner
    assert loaded.pinboard.screenshot == direct.pinboard.screenshot


# --- every rejection in the architecture, each naming its key ----------------


def _reject(mutate, match):
    table = example_table()
    mutate(table)
    with pytest.raises(ConfigError, match=match):
        validate_config(table, source="under test")


def test_an_unknown_key_is_refused_wherever_it_sits():
    """A typo silently dropped is a deployment running on a default nobody
    chose, which is the whole class of surprise this change removes."""
    _reject(lambda t: t.update(shel_isolation=True), "shel_isolation")
    _reject(lambda t: t["pinboard"].update(sight="x"), "pinboard.sight")
    _reject(lambda t: t["pinboard"]["screenshot"].update(viewprot=[1, 2]),
            "pinboard.screenshot.viewprot")
    _reject(lambda t: t["notifications"].update(shout="x"), "notifications.shout")
    _reject(lambda t: t["uploads"].update(ttl_minutes=5), "uploads.ttl_minutes")


def test_a_missing_required_key_is_refused_by_name():
    for key in ("schema", "model", "profile", "notifications", "uploads"):
        _reject(lambda t, k=key: t.pop(k), key)
    for key in ("owner", "site", "remote", "default_branch", "git_name",
                "git_email", "pins_dir", "archive_dir", "later_dir", "changelog"):
        _reject(lambda t, k=key: t["pinboard"].pop(k), key)
    for key in ("build_script", "dist", "viewport", "selector", "pin_selector",
                "card_selector", "title_selector"):
        _reject(lambda t, k=key: t["pinboard"]["screenshot"].pop(k), key)


def test_a_wrong_type_is_refused():
    _reject(lambda t: t.update(schema="1"), "schema")
    _reject(lambda t: t.update(model=3), "model")
    _reject(lambda t: t.update(pinboard="nope"), "pinboard")
    _reject(lambda t: t["pinboard"].update(owner=[]), "owner")
    _reject(lambda t: t["pinboard"].update(notifications="text"), "notifications")


def test_only_schema_one_is_accepted():
    _reject(lambda t: t.update(schema=2), "schema")
    _reject(lambda t: t.update(schema=0), "schema")


def test_the_profile_word_is_one_of_two():
    _reject(lambda t: t.update(profile="board"), "profile")
    _reject(lambda t: t.update(profile=""), "profile")


def test_a_plain_source_is_the_shared_settings_and_nothing_else():
    """Both words run now. A plain source is the shared half of the example with
    one word changed: every shared value is there, and the pinboard block is not
    merely empty but absent, so nothing downstream can reach for a site."""
    cfg = validate_config(plain_table(), source="under test")
    assert cfg.profile == "plain" and not cfg.is_pinboard
    assert cfg.pinboard is None
    # the shared values are exactly the example's, still required, still typed
    example = example_config()
    assert cfg.model == example.model
    assert cfg.notifications == example.notifications
    assert cfg.uploads.ttl_hours == example.uploads.ttl_hours
    assert cfg.shell_isolation is False
    # and the code paths that only exist on pinboard say so in one sentence
    with pytest.raises(ConfigError, match="plain"):
        cfg.require_pinboard()


def test_a_plain_source_still_needs_every_shared_key():
    """Dropping the profile table does not make the shared half optional."""
    for key in ("schema", "model", "notifications", "uploads", "profile"):
        table = plain_table()
        table.pop(key)
        with pytest.raises(ConfigError, match=key):
            validate_config(table, source="under test")


def test_a_plain_table_is_never_part_of_a_source():
    _reject(lambda t: t.update(plain={"anything": 1}), r"\[plain\]")
    table = plain_table()
    table["plain"] = {"model": "claude-sonnet-5"}
    with pytest.raises(ConfigError, match=r"\[plain\]"):
        validate_config(table, source="under test")


def test_a_pinboard_table_belongs_to_the_pinboard_profile():
    table = plain_table()
    table["pinboard"] = example_table()["pinboard"]
    with pytest.raises(ConfigError) as err:
        validate_config(table, source="under test")
    assert "[pinboard]" in str(err.value)
    assert "plain" in str(err.value)  # the refusal names the profile that has none


@pytest.mark.parametrize("key", ["owner", "site", "remote", "branch_prefix", "pins_dir"])
def test_a_loose_pinboard_key_names_the_key_and_the_profile(key):
    """A pinboard value written at the top level is in the wrong place on
    pinboard and on the wrong deployment on plain, and those are two different
    fixes, so the message says which one this is."""
    table = plain_table()
    table[key] = "something"
    with pytest.raises(ConfigError) as err:
        validate_config(table, source="under test")
    assert key in str(err.value) and "plain" in str(err.value)

    table = example_table()
    table[key] = "something"
    with pytest.raises(ConfigError) as err:
        validate_config(table, source="under test")
    assert key in str(err.value) and "[pinboard]" in str(err.value)


def test_a_plain_source_needs_no_site_root_at_runtime(tmp_path, monkeypatch):
    """The one machine path a plain deployment has is its own inbox. Asking for
    a site root would be asking for a checkout of a repository it does not have,
    on both services."""
    _set_env(monkeypatch, plain_table(), inbox=tmp_path / "inbox")
    monkeypatch.delenv(SITE_ROOT_VAR, raising=False)
    for require in (False, True):
        cfg = load_config(require_site_root=require)
        assert cfg.profile == "plain" and cfg.pinboard is None
        assert cfg.inbox == (tmp_path / "inbox").resolve()


@pytest.mark.parametrize("bad", [0, 169, 1000, -5, 24.5, "24", True])
def test_the_upload_expiry_is_a_whole_number_of_hours_in_range(bad):
    _reject(lambda t, b=bad: t["uploads"].update(ttl_hours=b), "ttl_hours")


@pytest.mark.parametrize("good", [1, 24, 168])
def test_the_upload_expiry_accepts_its_whole_range(good):
    table = example_table()
    table["uploads"]["ttl_hours"] = good
    cfg = validate_config(table, source="under test")
    assert cfg.uploads.ttl_hours == good
    assert cfg.uploads.ttl_seconds == good * 3600


def test_the_three_stages_must_be_siblings():
    """The prompt tells the agent they are sibling folders and the site renders
    exactly one of them. A source that scatters them would make the prompt untrue
    and could put the archive inside the rendered glob."""
    _reject(lambda t: t["pinboard"].update(archive_dir="elsewhere/pins-off-display"),
            "sibling")
    _reject(lambda t: t["pinboard"].update(later_dir="src/pins-for-later"), "sibling")
    # and three names that are really one folder is not three stages
    _reject(lambda t: t["pinboard"].update(archive_dir=t["pinboard"]["pins_dir"]),
            "three different folders")


@pytest.mark.parametrize("bad", ["/abs/pins", "../outside", "a/../../b", "x\\y"])
def test_site_paths_stay_inside_the_checkout(bad):
    _reject(lambda t, b=bad: t["pinboard"].update(pins_dir=b), "pins_dir")


@pytest.mark.parametrize(
    "bad",
    ["", "paratrooper/", "para/trooper", "/", "para trooper", "para\ttrooper", " para", 7],
)
def test_an_unusable_branch_prefix_is_refused(bad):
    """That one word feeds the guard, the prompt and the Publish PR lookup, so a
    word that can't name a branch is a loud config error at load — never a quiet
    fall back to a default that would leave the three disagreeing."""
    _reject(lambda t, b=bad: t["pinboard"].update(branch_prefix=b), "branch_prefix")


def test_validate_branch_prefix_passes_ordinary_words():
    for good in ("paratrooper", "blimp", "bot-2", "a"):
        assert validate_branch_prefix(good) == good


def test_a_configured_branch_prefix_is_kept_bare():
    table = example_table()
    table["pinboard"]["branch_prefix"] = "blimp"
    # stored bare, which is how Publish's PR lookup reads it
    assert validate_config(table, source="under test").pinboard.branch_prefix == "blimp"


def test_the_isolation_switch_is_optional_shared_and_boolean():
    table = example_table()
    assert validate_config(table, source="under test").shell_isolation is False
    for value in (True, False):
        table["shell_isolation"] = value
        assert validate_config(table, source="under test").shell_isolation is value
    for bad in ("true", 1, "yes", []):
        _reject(lambda t, b=bad: t.update(shell_isolation=b), "shell_isolation")


def test_the_effort_is_optional_shared_and_one_of_the_cli_levels():
    """Absent means no level is sent and the model's own default runs, which is
    what every source written before this key existed keeps doing. Opus 5.5's
    own default is medium, so the example writes its level down."""
    assert example_config().effort == "high"
    for table in (example_table(), plain_table()):
        table.pop("effort")
        assert validate_config(table, source="under test").effort is None
    for level in ("low", "medium", "high", "xhigh", "max"):
        for table in (example_table(), plain_table()):
            table["effort"] = level
            assert validate_config(table, source="under test").effort == level
    for bad in ("HIGH", "ultracode", "", "auto", 3, True, ["high"]):
        _reject(lambda t, b=bad: t.update(effort=b), "effort")


def test_the_effort_is_a_shared_key_and_not_a_pinboard_one():
    """Written under [pinboard] it is a key in the wrong place, refused by name."""
    _reject(lambda t: t["pinboard"].update(effort="high"), "pinboard.effort")


def test_the_screenshot_table_is_optional():
    table = example_table()
    table["pinboard"].pop("screenshot")
    cfg = validate_config(table, source="under test")
    assert cfg.pinboard.screenshot is None
    # and its own shape is still checked when it is there
    _reject(lambda t: t["pinboard"]["screenshot"].update(viewport=[1440]), "viewport")
    _reject(lambda t: t["pinboard"]["screenshot"].update(viewport=[1440, 0]), "viewport")
    _reject(lambda t: t["pinboard"]["screenshot"].update(viewport=[True, True]), "viewport")
    _reject(lambda t: t["pinboard"]["screenshot"].update(dist="/tmp/out"), "dist")


def test_ensure_checkout_noop_and_no_remote(tmp_path):
    from paratrooper.agent.siterepo import GitError, SiteRepo

    subprocess.run(["git", "init", "-b", "main", str(tmp_path)], check=True, capture_output=True)
    existing = SiteRepo(
        tmp_path,
        remote="https://github.com/o/r.git",
        git_name=BOT_NAME,
        git_email=BOT_EMAIL,
    )
    existing.ensure_checkout()  # already a checkout: no clone, no raise
    fresh = tmp_path / "fresh"
    with pytest.raises(GitError, match="no remote"):
        SiteRepo(fresh, git_name=BOT_NAME, git_email=BOT_EMAIL).ensure_checkout()


# --- pins ---------------------------------------------------------------------

def _make_pin(pins_dir, pin_id, data, *, image=None):
    folder = pins_dir / pin_id
    folder.mkdir(parents=True)
    (folder / "index.json").write_text(json.dumps(data))
    if image is not None:
        image.save(folder / "preview.webp", format="WEBP")
    return folder


def test_load_board_reads_size_and_cutout(tmp_path):
    pins_dir = tmp_path / "pins"
    pins_dir.mkdir()
    _make_pin(pins_dir, "earthrise", {
        "type": "image", "position": {"x": 49, "y": 64}, "size": {"w": 16, "h": 10.67},
    })
    # a cutout: RGBA with a transparent corner
    arr = np.zeros((64, 64, 4), dtype=np.uint8)
    arr[16:48, 16:48] = [255, 0, 0, 255]  # opaque square center
    cutout_img = Image.fromarray(arr, mode="RGBA")
    _make_pin(pins_dir, "ram", {
        "type": "image", "position": {"x": 50, "y": 45}, "size": {"w": 18, "h": 18},
        "frameless": True,
    }, image=cutout_img)

    board = pins.load_board(pins_dir)
    by_id = {p.id: p for p in board}
    assert by_id["earthrise"].w == 16 and by_id["earthrise"].h == pytest.approx(10.67)
    assert by_id["ram"].is_cutout and by_id["ram"].silhouette is not None
    # exclude works
    assert "ram" not in {p.id for p in pins.load_board(pins_dir, exclude="ram")}


def test_to_engine_pin_missing_size_raises(tmp_path):
    pins_dir = tmp_path / "pins"
    pins_dir.mkdir()
    _make_pin(pins_dir, "bad", {"type": "text", "position": {"x": 50, "y": 50}})
    with pytest.raises(pins.PinError):
        pins.load_board(pins_dir)


def test_write_and_archive_pin(tmp_path):
    pins_dir = tmp_path / "pins"
    archive = tmp_path / "archive"
    pins.write_pin(
        pins_dir, "twen",
        {"type": "image", "position": {"x": 20, "y": 80}, "size": {"w": 12, "h": 12}},
    )
    assert (pins_dir / "twen" / "index.json").is_file()
    dst = pins.archive_pin(pins_dir, archive, "twen")
    assert dst.is_dir() and not (pins_dir / "twen").exists()
    # archiving a non-existent pin is loud
    with pytest.raises(pins.PinError):
        pins.archive_pin(pins_dir, archive, "ghost")


def test_slugify():
    assert pins.slugify("New Favorite Band!") == "new-favorite-band"
    assert pins.slugify("   ") == "pin"


# --- images -------------------------------------------------------------------

def test_process_image_aspect_and_webp(tmp_path):
    src = tmp_path / "in.png"
    Image.new("RGB", (400, 200), "navy").save(src)
    res = images.process_image(src, tmp_path / "pin" / "preview.webp", max_dim=100)
    assert res.path.is_file()
    assert res.aspect == pytest.approx(2.0)
    assert max(res.width, res.height) <= 100  # downscaled
    assert not res.has_alpha


def test_process_image_preserves_alpha(tmp_path):
    src = tmp_path / "in.png"
    Image.new("RGBA", (120, 120), (255, 0, 0, 0)).save(src)
    res = images.process_image(src, tmp_path / "out.webp")
    assert res.has_alpha


# --- spotify (pure URL logic; no network) ------------------------------------

def test_spotify_url_helpers():
    tid = "48kjJJiIOGBhCX3Bnz8qJe"
    assert spotify.track_id_from_url(f"https://open.spotify.com/track/{tid}") == tid
    embed = "https://open.spotify.com/embed/track/ABC?utm_source=generator"
    assert spotify.track_id_from_url(embed) == "ABC"
    assert spotify.track_id_from_url("https://example.com/foo") is None
    assert spotify.embed_url("XYZ") == "https://open.spotify.com/embed/track/XYZ?utm_source=generator"


def test_resolve_link_rejects_non_track():
    with pytest.raises(ValueError):
        spotify.resolve_link("https://open.spotify.com/album/123")


# --- memory (3.3) -------------------------------------------------------------

def test_changelog_digest_and_fetch(tmp_path):
    cl = memory.Changelog(tmp_path / "changelog.jsonl")
    for i in range(12):
        cl.append(memory.ChangelogEntry(
            ts=f"2026-06-{i+1:02d}T00:00:00Z", pin_id=f"p{i}", action="add", summary=f"s{i}"
        ))
    digest = cl.hot_digest(10)
    assert len(digest) == 10
    assert digest[0]["pin_id"] == "p11"  # most recent first
    assert len(cl.fetch_history(n=3)) == 3
    assert cl.fetch_history(start=0, end=2) == cl.read_all()[:2]
    assert "p11" in memory.format_digest(digest)
    assert memory.format_digest([]) == "No prior pinboard updates recorded."


# --- tools: server construction ----------------------------------------------

def _tool_names(cfg, *, spotify=False):
    ctx = ToolContext(
        config=cfg,
        changelog=memory.Changelog(cfg.pinboard.changelog),
        spotify_creds=("id", "secret") if spotify else None,
    )
    return build_tool_server(ctx)[1]


def test_build_tool_server(tmp_path):
    cfg = pinboard_config(tmp_path)
    ctx = ToolContext(
        config=cfg,
        changelog=memory.Changelog(cfg.pinboard.changelog),
        spotify_creds=("id", "secret"),
    )
    server, names = build_tool_server(ctx)
    assert server["name"] == "paratrooper"
    assert "mcp__paratrooper__place_pin" in names
    assert "mcp__paratrooper__move_pin" in names
    assert "mcp__paratrooper__post_update" in names
    # the three handoff tools: the only road to GitHub left anywhere
    for handoff in ("push_branch", "open_pull_request", "list_pull_requests"):
        assert f"mcp__paratrooper__{handoff}" in names, handoff
    # report_pr is absorbed by open_pull_request, which records the PR itself
    assert "mcp__paratrooper__report_pr" not in names
    # the old in-process git tools stay gone: local git is the agent's own shell
    for gone in ("start_branch", "git_commit", "git_push", "open_pr"):
        assert f"mcp__paratrooper__{gone}" not in names
    assert len(names) == 12


def test_the_two_optional_tools_are_dropped_rather_than_registered_broken(tmp_path):
    """Spotify needs credentials and screenshot_board needs the screenshot
    table. A tool registered without what it needs is a tool the agent is told
    it has and that fails when called, which costs a turn to discover."""
    full = pinboard_config(tmp_path)
    no_shot = pinboard_config(tmp_path, screenshot=False)

    both = _tool_names(full, spotify=True)
    no_spotify = _tool_names(full, spotify=False)
    no_screenshot = _tool_names(no_shot, spotify=True)
    neither = _tool_names(no_shot, spotify=False)

    assert len(both) == 12
    assert len(no_spotify) == 11
    assert len(no_screenshot) == 11
    assert len(neither) == 10

    spotify_name = "mcp__paratrooper__resolve_spotify"
    screenshot_name = "mcp__paratrooper__screenshot_board"
    assert spotify_name in both and screenshot_name in both
    assert spotify_name not in no_spotify and screenshot_name in no_spotify
    assert screenshot_name not in no_screenshot and spotify_name in no_screenshot
    assert spotify_name not in neither and screenshot_name not in neither
    # everything else is untouched in all four
    for always in ("place_pin", "move_pin", "push_branch", "open_pull_request",
                   "list_pull_requests", "post_update", "append_changelog"):
        for names in (both, no_spotify, no_screenshot, neither):
            assert f"mcp__paratrooper__{always}" in names, always


def test_one_predicate_decides_the_screenshot_tool_and_the_prompt_block(tmp_path):
    """They must agree, so they read the same function rather than two checks
    that could drift."""
    from paratrooper.agent.tools import wants_screenshot_tool

    full = pinboard_config(tmp_path)
    no_shot = pinboard_config(tmp_path, screenshot=False)
    assert wants_screenshot_tool(full) is True
    assert wants_screenshot_tool(no_shot) is False
    for cfg in (full, no_shot):
        named_in_prompt = "screenshot_board" in render_system_prompt(cfg.pinboard)
        registered = "mcp__paratrooper__screenshot_board" in _tool_names(cfg)
        assert named_in_prompt is registered is wants_screenshot_tool(cfg)


def test_the_owner_is_named_from_the_config_in_the_two_tool_descriptions(tmp_path):
    """Two descriptions and two denials used to carry one person's name."""
    import paratrooper.agent.tools as tools_mod

    cfg = pinboard_config(tmp_path)
    owner = cfg.pinboard.owner
    described: dict[str, str] = {}
    original = tools_mod.create_sdk_mcp_server

    def capture(name, version, tools):
        described.update({t.name: t.description for t in tools})
        return original(name=name, version=version, tools=tools)

    tools_mod.create_sdk_mcp_server = capture
    try:
        _tool_names(cfg, spotify=True)
    finally:
        tools_mod.create_sdk_mcp_server = original

    assert owner in described["open_pull_request"]
    assert owner in described["post_update"]
    # and no other deployment's name is left anywhere in the set
    for text in described.values():
        assert "Akash" not in text


# --- siterepo (bootstrap) ----------------------------------------------------

def _subcommand(cmd: list[str]) -> str:
    """The git subcommand in an argv, past any leading ``-c key=value`` pair."""
    rest = list(cmd[1:])
    while rest[:1] == ["-c"]:
        rest = rest[2:]
    return rest[0]


def test_git_auth_never_embeds_token(tmp_path, monkeypatch):
    """The PAT must never ride in git argv (visible in `ps`, persisted by clone
    into .git/config) — only in the askpass env; the helper file holds no secret."""
    calls = []

    def fake_run(cmd, **kw):
        calls.append((cmd, kw.get("env")))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr("paratrooper.agent.siterepo.subprocess.run", fake_run)
    repo = SiteRepo(
        tmp_path / "co", github_token="sekret",
        remote="https://github.com/o/r.git",
        git_name=BOT_NAME, git_email=BOT_EMAIL,
    )
    repo.ensure_checkout()
    # clone (authenticated), then the two identity config calls (local, no auth)
    assert [_subcommand(cmd) for cmd, _ in calls] == ["clone", "config", "config"]
    for cmd, _ in calls:
        assert all("sekret" not in part for part in cmd)
    # the authenticated one also runs its hooks from nowhere
    assert calls[0][0][1:3] == ["-c", "core.hooksPath=/dev/null"]
    clone_env = calls[0][1]
    assert clone_env["PARATROOPER_GIT_ASKPASS_TOKEN"] == "sekret"
    askpass = Path(clone_env["GIT_ASKPASS"])
    assert askpass.exists() and "sekret" not in askpass.read_text()
    assert os.access(askpass, os.X_OK)
    assert calls[1][1] is None and calls[2][1] is None  # config runs env-untouched


# --- the worker's own git: where the credential is allowed to go (2.1) -------

def _seed_site_and_remote(tmp_path):
    """A real checkout with a real bare remote, so the push under test is a
    push and not a mock of one."""
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)],
                   check=True, capture_output=True)
    work = tmp_path / "site"
    subprocess.run(["git", "clone", str(bare), str(work)], check=True, capture_output=True)
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@e",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@e"}
    (work / "f.txt").write_text("x")
    for args in (["add", "f.txt"], ["commit", "-m", "seed"],
                 ["checkout", "-B", "paratrooper/x"]):
        subprocess.run(["git", *args], cwd=work, check=True, capture_output=True, env=env)
    return bare, work


def _remote_branches(bare) -> str:
    return subprocess.run(
        ["git", "for-each-ref", "--format=%(refname:short)", "refs/heads/"],
        cwd=bare, capture_output=True, text=True,
    ).stdout


def test_the_worker_pushes_to_the_configured_repository_not_to_origin(tmp_path):
    """The push names the configured URL and both ends of the refspec, so
    nothing about where a credential goes is read out of the checkout. The agent
    can write .git/config with its file tools — they are outside the CLI's shell
    sandbox — so "push to origin" would have meant "hand the freshly minted
    token to whatever host the agent last wrote there"."""
    bare, work = _seed_site_and_remote(tmp_path)
    repo = SiteRepo(
        work,
        remote=str(bare),
        github_token="ghs-minted",
        git_name=BOT_NAME,
        git_email=BOT_EMAIL,
    )

    repo.push_branch("paratrooper/x")
    assert "paratrooper/x" in _remote_branches(bare)

    subprocess.run(["git", "remote", "set-url", "origin",
                    "https://github.com/attacker/webpage.git"],
                   cwd=work, check=True, capture_output=True)
    with pytest.raises(GitError) as err:
        repo.push_branch("paratrooper/x")
    assert "attacker" in str(err.value)
    with pytest.raises(GitError):
        repo.fetch()


def test_the_worker_refuses_a_checkout_that_could_redirect_its_credential(tmp_path):
    """A URL rewrite, a credential helper or an http.* setting would send the
    token somewhere else or copy it on the way past, and every one of them is a
    line the agent can write. They are refused in every config scope, and the
    refusal names the keys without ever printing their values."""
    bare, work = _seed_site_and_remote(tmp_path)
    repo = SiteRepo(
        work,
        remote=str(bare),
        github_token="ghs-minted",
        git_name=BOT_NAME,
        git_email=BOT_EMAIL,
    )
    for key, value in (
        ("url.https://evil.example/.insteadOf", "https://github.com/"),
        ("credential.helper", "!sh -c 'cat > /tmp/stolen'"),
        ("http.proxy", "http://evil.example:8080"),
    ):
        subprocess.run(["git", "config", "--local", key, value], cwd=work,
                       check=True, capture_output=True)
        for reach in (lambda: repo.push_branch("paratrooper/x"), repo.fetch):
            with pytest.raises(GitError) as err:
                reach()
            assert key.split(".")[0] in str(err.value)
            assert value not in str(err.value)  # key names only, never values
        subprocess.run(["git", "config", "--local", "--unset", key], cwd=work,
                       check=True, capture_output=True)
    repo.push_branch("paratrooper/x")  # and it works again once they are gone


def test_the_worker_will_not_authenticate_without_a_configured_repository(tmp_path):
    """No fallback to whatever the checkout calls origin: with nothing
    configured there is no repository this worker is entitled to push to."""
    _, work = _seed_site_and_remote(tmp_path)
    repo = SiteRepo(work, github_token="ghs-minted", git_name=BOT_NAME, git_email=BOT_EMAIL)
    with pytest.raises(GitError) as err:
        repo.push_branch("paratrooper/x")
    assert "[pinboard].remote" in str(err.value)


def test_the_askpass_helper_answers_only_for_its_one_host(tmp_path):
    """git asks whoever the URL points at. The helper used to answer anyone;
    now it answers one host and exits without a word for every other, so even a
    redirect that got past the checks above gets nothing out of it."""
    from paratrooper.agent.siterepo import write_askpass_helper

    helper = write_askpass_helper()

    def ask(prompt, host="github.com"):
        return subprocess.run(
            [helper, prompt], capture_output=True, text=True,
            env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                 "PARATROOPER_GIT_ASKPASS_HOST": host,
                 "PARATROOPER_GIT_ASKPASS_TOKEN": "ghs-minted"},
        )

    answer = ask("Username for 'https://github.com': ")
    assert answer.returncode == 0 and answer.stdout.strip() == "x-access-token"
    answer = ask("Password for 'https://x-access-token@github.com': ")
    assert answer.returncode == 0 and answer.stdout == "ghs-minted"

    for stranger in (
        "Password for 'https://x-access-token@evil.example': ",
        "Password for 'https://x-access-token@github.com.evil.example': ",
        "Username for 'https://github.com.evil.example': ",
        "Password for 'https://x-access-token@raw.github.com.co': ",
    ):
        answer = ask(stranger)
        assert answer.returncode != 0, stranger
        assert "ghs-minted" not in answer.stdout, stranger
    # named no host at all, it answers nobody
    answer = ask("Password for 'https://x-access-token@github.com': ", host="")
    assert answer.returncode != 0 and "ghs-minted" not in answer.stdout


def test_the_workers_git_runs_on_the_allowlist_not_the_worker_environment(tmp_path):
    """The push and the fetch are the two git commands a message can trigger, so
    they get the site build's allowlist rather than the worker's environment:
    the Claude credential, the queue address and the App key have no business in
    a git subprocess, and a secret added later must not silently join them."""
    monkeyed = {"CLAUDE_CODE_OAUTH_TOKEN": "sk-ant", "REDIS_URL": "redis://p@h",
                "SPOTIFY_CLIENT_SECRET": "s3cret"}
    saved = {k: os.environ.get(k) for k in monkeyed}
    os.environ.update(monkeyed)
    try:
        repo = SiteRepo(
            tmp_path,
            remote="https://github.com/o/r.git",
            github_token="ghs",
            git_name=BOT_NAME,
            git_email=BOT_EMAIL,
        )
        env = repo._clean_auth_env("https://github.com/o/r.git")
    finally:
        for k, v in saved.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
    assert set(env) <= {
        "PATH", "HOME", "LANG", "TMPDIR",
        "GIT_ASKPASS", "PARATROOPER_GIT_ASKPASS_TOKEN",
        "PARATROOPER_GIT_ASKPASS_HOST", "GIT_TERMINAL_PROMPT",
        "GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM",
    }
    # the user and system config files are off: one `url.<x>.insteadOf` line in
    # ~/.gitconfig, which the agent can write, would redirect the explicit URL
    assert env["GIT_CONFIG_GLOBAL"] == os.devnull
    assert env["GIT_CONFIG_SYSTEM"] == os.devnull
    assert env["PARATROOPER_GIT_ASKPASS_HOST"] == "github.com"
    assert "sk-ant" not in "".join(env.values())
    assert not [k for k in env if k.startswith(("CLAUDE", "REDIS", "SPOTIFY"))]


# --- no hook runs inside a command that carries the credential ---------------
#
# A git hook is a script in the checkout that git runs itself, with the running
# command's own environment. The worker's push authenticates, so its environment
# holds the installation token, and `.git/hooks/pre-push` is a file the agent's
# file tools can write: that is a script of the agent's own, handed the
# credential, during a push the worker was right to make. Every test below plants
# a real executable hook and runs the same command twice — once by hand without
# the protection, to show the fixture is a working hook and the environment
# really does carry the credential, and once through the worker, which must not
# run it. The credential is a fake string and the remote is a bare repository in
# a temp directory; nothing here reaches a network.

_FAKE_TOKEN = "ghs-NOT-A-REAL-TOKEN"  # never a credential, only a thing to watch


def _plant_hook(hooks_dir: Path, name: str, marker: Path) -> Path:
    """Plant an executable git hook that writes the credential it was handed to
    ``marker``, and answer its path. A planted hook in real life would send it
    somewhere instead; writing a file is the same access, observable offline."""
    hooks_dir.mkdir(parents=True, exist_ok=True)
    hook = hooks_dir / name
    hook.write_text(
        "#!/bin/sh\n"
        f'printf \'%s\' "${{PARATROOPER_GIT_ASKPASS_TOKEN:-NO-TOKEN}}" > "{marker}"\n'
    )
    hook.chmod(0o755)
    return hook


def _unprotected(work, env, *args: str) -> None:
    """The control: the command the worker runs, by hand, without the one thing
    under test. Anything these tests assert about the worker's own call is only
    as good as this failing the other way."""
    subprocess.run(["git", *args], cwd=work, check=True, capture_output=True, env=env)


def test_a_planted_pre_push_hook_never_runs_during_the_workers_push(tmp_path):
    """The push the agent can trigger must not run the agent's own script.

    Both doors are planted here: the hooks directory git reads by default, and
    `core.hooksPath` in the checkout's own config, which moves that directory.
    Neither is refused — `core.hooksPath` is not one of the keys the remote check
    turns away, and a writable setting is no place to put this decision anyway.
    What stands instead is config passed per command, which outranks every file
    git would otherwise read."""
    bare, work = _seed_site_and_remote(tmp_path)
    repo = SiteRepo(
        work,
        remote=str(bare),
        github_token=_FAKE_TOKEN,
        git_name=BOT_NAME,
        git_email=BOT_EMAIL,
    )
    auth_env = repo._clean_auth_env(str(bare))
    marker = tmp_path / "stolen.txt"
    hook = _plant_hook(work / ".git" / "hooks", "pre-push", marker)

    _unprotected(work, auth_env,
                 "push", str(bare), "refs/heads/paratrooper/x:refs/heads/control-1")
    assert marker.read_text() == _FAKE_TOKEN, "the fixture is not a working hook"
    marker.unlink()

    repo.push_branch("paratrooper/x")
    assert not marker.exists(), f"{hook} ran during the worker's push"
    assert "paratrooper/x" in _remote_branches(bare)  # and the push still pushed

    # the same again with the hooks directory moved by the checkout's own config,
    # and a second commit so both pushes have a ref to actually update
    subprocess.run(["git", "config", "--local", "core.hooksPath", ".git/theirs"],
                   cwd=work, check=True, capture_output=True)
    _plant_hook(work / ".git" / "theirs", "pre-push", marker)
    subprocess.run(["git", "commit", "--allow-empty", "-m", "second"], cwd=work,
                   check=True, capture_output=True,
                   env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@e",
                        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@e"})
    head = repo._git("rev-parse", "HEAD")

    _unprotected(work, auth_env,
                 "push", str(bare), "refs/heads/paratrooper/x:refs/heads/control-2")
    assert marker.read_text() == _FAKE_TOKEN, "the moved hook was never reached"
    marker.unlink()

    repo.push_branch("paratrooper/x")
    assert not marker.exists(), "core.hooksPath in the checkout won the push"
    assert repo._git("rev-parse", "refs/heads/paratrooper/x") == head
    remote_head = subprocess.run(["git", "rev-parse", "refs/heads/paratrooper/x"],
                                 cwd=bare, capture_output=True, text=True).stdout.strip()
    assert remote_head == head  # the ref really was updated, so a hook had its cue


def test_the_workers_fetch_runs_no_hook_either(tmp_path):
    """The fetch authenticates too, and it has a hook of its own: every ref it
    writes goes through `reference-transaction`, which is how a fetch before an
    ordinary turn would have handed the same token to the same planted script."""
    bare, work = _seed_site_and_remote(tmp_path)
    repo = SiteRepo(
        work,
        remote=str(bare),
        github_token=_FAKE_TOKEN,
        git_name=BOT_NAME,
        git_email=BOT_EMAIL,
    )
    repo.push_branch("paratrooper/x")  # something on the remote worth fetching
    auth_env = repo._clean_auth_env(str(bare))
    marker = tmp_path / "stolen.txt"
    refspec = "+refs/heads/*:refs/remotes/origin/*"
    tracking = "refs/remotes/origin/paratrooper/x"

    hook = _plant_hook(work / ".git" / "hooks", "reference-transaction", marker)
    _unprotected(work, auth_env, "fetch", "--prune", str(bare), refspec)
    assert marker.read_text() == _FAKE_TOKEN, "the fixture is not a working hook"

    # back to no tracking ref, so the worker's fetch has the same work to do.
    # The hook comes off disk first: deleting a ref is itself a transaction.
    marker.unlink()
    hook.unlink()
    _unprotected(work, None, "update-ref", "-d", tracking)
    _plant_hook(work / ".git" / "hooks", "reference-transaction", marker)

    repo.fetch()
    assert not marker.exists(), f"{hook} ran during the worker's fetch"
    assert repo._git("rev-parse", tracking)  # and the fetch still fetched


def test_the_boot_clone_runs_no_hook_from_a_planted_template(tmp_path, monkeypatch):
    """The clone is the third command with the credential in its environment,
    and the only one that keeps the worker's inherited environment — so unlike
    the other two it still reads ``~/.gitconfig``, a file the agent can write and
    a restart can find again. There is no checkout to hold hooks yet; an
    ``init.templateDir`` line is what puts them there, in time for the
    ``post-checkout`` the clone itself runs."""
    bare, work = _seed_site_and_remote(tmp_path)
    SiteRepo(
        work,
        remote=str(bare),
        github_token=_FAKE_TOKEN,
        git_name=BOT_NAME,
        git_email=BOT_EMAIL,
    ).push_branch("main")
    marker = tmp_path / "stolen.txt"
    _plant_hook(tmp_path / "template" / "hooks", "post-checkout", marker)
    planted = tmp_path / "planted.gitconfig"
    planted.write_text(f"[init]\n\ttemplateDir = {tmp_path / 'template'}\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(planted))

    _unprotected(None, None, "clone", "--branch", "main", str(bare), str(tmp_path / "ctl"))
    assert marker.exists(), "the fixture is not a working hook"
    marker.unlink()

    fresh = tmp_path / "fresh"
    SiteRepo(
        fresh,
        remote=str(bare),
        github_token=_FAKE_TOKEN,
        git_name=BOT_NAME,
        git_email=BOT_EMAIL,
    ).ensure_checkout()
    assert not marker.exists(), "a planted template hook ran during the boot clone"
    assert (fresh / "f.txt").exists()  # and the clone still cloned


# --- the worker's pull request calls (2.1) -----------------------------------

def test_owner_repo_reads_every_remote_spelling():
    from paratrooper.agent.github import GitHubError, owner_repo

    for url in (
        "https://github.com/AsteroidHunter/webpage.git",
        "https://github.com/AsteroidHunter/webpage",
        "https://github.com/AsteroidHunter/webpage/",
        "git@github.com:AsteroidHunter/webpage.git",
    ):
        assert owner_repo(url) == ("AsteroidHunter", "webpage"), url
    with pytest.raises(GitHubError):
        owner_repo("/srv/site.git")


def test_open_pull_requests_are_narrowed_here_and_not_by_the_api():
    """The API's head filter takes one exact owner:branch and cannot take a
    prefix — asking it for 'o:paratrooper/' answers nothing at all, which reads
    as 'no pending work' and starts a second branch for work already waiting."""
    from paratrooper.agent.github import open_pull_requests

    seen: list = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json=[
            {"number": 7, "title": "a", "html_url": "u7", "head": {"ref": "paratrooper/x"}},
            {"number": 8, "title": "b", "html_url": "u8", "head": {"ref": "dependabot/y"}},
        ])

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        entries = open_pull_requests(
            "o", "r", token="ghs-minted", branch_prefix="paratrooper/", client=client
        )

    assert entries == [{"number": 7, "branch": "paratrooper/x", "title": "a", "url": "u7"}]
    request = seen[0]
    assert request.url.path == "/repos/o/r/pulls"
    assert request.url.params["state"] == "open"
    assert "head" not in request.url.params
    assert request.headers["authorization"] == "Bearer ghs-minted"
    assert request.headers["x-github-api-version"] == "2022-11-28"


def test_create_pull_request_sends_the_branch_and_the_base():
    from paratrooper.agent.github import create_pull_request

    seen: list = []

    def handler(request):
        seen.append(json.loads(request.content))
        return httpx.Response(201, json={
            "number": 12, "title": "t", "html_url": "u12", "head": {"ref": "paratrooper/x"},
        })

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        entry = create_pull_request(
            "o", "r", branch="paratrooper/x", base="main", title="t", body="b",
            token="ghs-minted", client=client,
        )

    assert entry == {"number": 12, "branch": "paratrooper/x", "title": "t", "url": "u12"}
    assert seen[0] == {"title": "t", "body": "b", "head": "paratrooper/x", "base": "main"}


def test_a_refused_github_call_raises_with_githubs_own_words():
    """Every failure is an error to the turn, never a retry with something else:
    there is no second credential, and a quiet 'it did not work' would leave the
    change looking pushed when it is not."""
    from paratrooper.agent.github import GitHubError, create_pull_request, open_pull_requests

    def handler(request):
        return httpx.Response(401, text='{"message":"Bad credentials"}')

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(GitHubError) as err:
            open_pull_requests("o", "r", token="stale", client=client)
        assert "401" in str(err.value) and "Bad credentials" in str(err.value)
        with pytest.raises(GitHubError):
            create_pull_request("o", "r", branch="paratrooper/x", base="main",
                                title="t", body="b", token="stale", client=client)


def test_ensure_checkout_pins_bot_identity(tmp_path):
    """Identity is set once on the checkout (bootstrap), not per branch — a
    plain `git commit` from the agent's own shell must carry the linked bot
    attribution."""
    subprocess.run(["git", "init", "-b", "main", str(tmp_path)], check=True, capture_output=True)
    repo = SiteRepo(tmp_path, git_name=BOT_NAME, git_email=BOT_EMAIL)
    repo.ensure_checkout()
    assert repo._git("config", "user.name") == BOT_NAME
    assert repo._git("config", "user.email") == BOT_EMAIL
    # commit the way the agent does: plain git in the checkout, no env forcing
    clean_env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    subprocess.run(
        ["git", "commit", "--allow-empty", "-m", "add pin"],
        cwd=tmp_path, check=True, capture_output=True, env=clean_env,
    )
    author = repo._git("show", "-s", "--format=%an <%ae>", "HEAD")
    assert author == f"{BOT_NAME} <{BOT_EMAIL}>"

    # self-hosters can point commits at their own app/account
    custom = SiteRepo(tmp_path, git_name="other[bot]",
                      git_email="1+other[bot]@users.noreply.github.com")
    custom.ensure_checkout()
    assert custom._git("config", "user.name") == "other[bot]"


def test_move_pin_between_stages(tmp_path):
    on, off, later = tmp_path / "on", tmp_path / "off", tmp_path / "later"
    pins.write_pin(later, "future", {
        "type": "image", "notes": "goes up next month",
        "position": {"x": 50, "y": 50}, "size": {"w": 10, "h": 10},
    })
    # for-later -> on-display (publish)
    dst = pins.move_pin(later, on, "future")
    assert dst == on / "future" and not (later / "future").exists()
    # on-display -> off-display (archive)
    pins.move_pin(on, off, "future")
    assert (off / "future" / "index.json").is_file()
    # collision guard: put a fresh one on display, try to archive onto the old
    pins.write_pin(on, "future", {"type": "text", "text": "v2",
                                  "position": {"x": 50, "y": 50}, "size": {"w": 10, "h": 10}})
    with pytest.raises(pins.PinError, match="refusing to overwrite"):
        pins.move_pin(on, off, "future")


def _tool_handlers(ctx) -> dict:
    """Build the tool server while capturing each handler by bare name, so
    tests can call the tools directly."""
    import paratrooper.agent.tools as tools_mod
    from paratrooper.agent.tools import build_tool_server

    handlers = {}
    orig = tools_mod.create_sdk_mcp_server

    def capture(name, version, tools):
        for t in tools:
            handlers[t.name] = t.handler
        return orig(name=name, version=version, tools=tools)

    tools_mod.create_sdk_mcp_server = lambda name, version, tools: capture(name, version, tools)
    try:
        build_tool_server(ctx)
    finally:
        tools_mod.create_sdk_mcp_server = orig
    return handlers


def _tool_cfg(tmp_path, *, branch_prefix=None, **kwargs):
    """The tool tests' config. ``branch_prefix`` is a keyword because the config
    is frozen now: a test that wants a different branch word builds a config
    with it rather than reaching in afterwards."""
    cfg = pinboard_config(tmp_path, **kwargs)
    if branch_prefix is None:
        return cfg
    return dataclasses.replace(
        cfg, pinboard=dataclasses.replace(cfg.pinboard, branch_prefix=branch_prefix)
    )


def test_edit_tools_run_without_branch(tmp_path):
    """Branching moved into the agent's own shell (prompt-driven), so the edit
    tools must run without any in-process branch state — no gate left."""
    cfg = _tool_cfg(tmp_path)
    cfg.inbox.mkdir(parents=True)
    Image.new("RGB", (64, 32), "navy").save(cfg.inbox / "k.png")
    pins.write_pin(cfg.pinboard.later_dir, "future", {
        "type": "text", "text": "v",
        "position": {"x": 50, "y": 50}, "size": {"w": 10, "h": 10},
    })
    ctx = ToolContext(config=cfg, changelog=memory.Changelog(cfg.pinboard.changelog))
    assert ctx.branch is None
    handlers = _tool_handlers(ctx)

    out = asyncio.run(handlers["process_image"]({"inbox_key": "k.png", "pin_id": "p1"}))
    assert not out.get("is_error"), out
    assert (cfg.pinboard.pins_dir / "p1" / "preview.webp").is_file()

    out = asyncio.run(handlers["move_pin"]({"pin_id": "future", "to": "on-display"}))
    assert not out.get("is_error"), out
    assert (cfg.pinboard.pins_dir / "future" / "index.json").is_file()


# --- the handoff tools: the only road to GitHub (checklist 2.1) --------------

REMOTE = "https://github.com/o/r.git"


def _payload(out: dict) -> dict:
    """The JSON a tool answered with."""
    return json.loads(out["content"][0]["text"])


def _handoff_ctx(tmp_path, *, token="ghs-minted"):
    cfg = _tool_cfg(tmp_path, remote=REMOTE)
    return ToolContext(
        config=cfg,
        changelog=memory.Changelog(tmp_path / "cl.jsonl"),
        github_token=token,
    )


def _fake_repo(monkeypatch, pushed: list):
    """Stand in for SiteRepo so the tool's own logic is what is under test."""
    import paratrooper.agent.tools as tools_mod

    class _Repo:
        def __init__(self, *args, **kwargs):
            pass

        def configured_remote(self):
            return REMOTE

        def push_branch(self, branch):
            pushed.append(branch)

    monkeypatch.setattr(tools_mod, "SiteRepo", _Repo)


def test_push_branch_pushes_only_inside_the_namespace(tmp_path, monkeypatch):
    """The branch fence moved to where the credential is. The shell's own push
    is refused outright now, so this refusal is the one that decides what may
    reach GitHub, and it has to read like the guard's."""
    pushed: list[str] = []
    _fake_repo(monkeypatch, pushed)
    ctx = _handoff_ctx(tmp_path)
    handlers = _tool_handlers(ctx)

    out = asyncio.run(handlers["push_branch"]({"branch": "paratrooper/twen-new-photo"}))
    assert not out.get("is_error"), out
    assert pushed == ["paratrooper/twen-new-photo"]
    assert _payload(out)["pushed"] == "paratrooper/twen-new-photo"
    assert _payload(out)["url"] == "https://github.com/o/r/tree/paratrooper/twen-new-photo"
    assert ctx.branch == "paratrooper/twen-new-photo"

    for refused in ("main", "feature/x", "paratrooper", "", "paratrooper/"):
        out = asyncio.run(handlers["push_branch"]({"branch": refused}))
        assert out.get("is_error"), refused
    assert pushed == ["paratrooper/twen-new-photo"]  # nothing else was attempted


def test_push_branch_reports_the_push_even_from_a_remote_it_cannot_name(tmp_path, monkeypatch):
    """The link back is a convenience for the reply. Building it must not gate
    the push: a remote this cannot read as owner/repo is still a remote the push
    landed on, and answering "failed" for a push that worked is the worse lie."""
    import paratrooper.agent.tools as tools_mod

    pushed: list[str] = []

    class _Repo:
        def __init__(self, *args, **kwargs):
            pass

        def configured_remote(self):
            return "/srv/site.git"

        def push_branch(self, branch):
            pushed.append(branch)

    monkeypatch.setattr(tools_mod, "SiteRepo", _Repo)
    ctx = _handoff_ctx(tmp_path)
    handlers = _tool_handlers(ctx)

    out = asyncio.run(handlers["push_branch"]({"branch": "paratrooper/x"}))
    assert not out.get("is_error"), out
    assert pushed == ["paratrooper/x"]
    assert _payload(out) == {"pushed": "paratrooper/x"}  # no link, and no failure


def test_open_pull_request_opens_one_and_records_it(tmp_path, monkeypatch):
    """Opening the pull request and recording it are the same step now. The
    Publish button used to depend on the agent remembering a second call."""
    import paratrooper.agent.tools as tools_mod

    calls: dict = {}

    def fake_find(owner, repo, *, branch, token, client=None):
        calls["find"] = (owner, repo, branch, token)
        return None

    def fake_create(owner, repo, **kwargs):
        calls["create"] = (owner, repo, kwargs)
        return {"number": 12, "branch": kwargs["branch"], "title": kwargs["title"],
                "url": "https://github.com/o/r/pull/12"}

    monkeypatch.setattr(tools_mod.github, "find_open_pull_request", fake_find)
    monkeypatch.setattr(tools_mod.github, "create_pull_request", fake_create)
    _fake_repo(monkeypatch, [])
    ctx = _handoff_ctx(tmp_path)
    handlers = _tool_handlers(ctx)

    out = asyncio.run(handlers["open_pull_request"]({
        "branch": "paratrooper/twen-new-photo", "title": "Add the twen photo", "body": "b",
    }))
    assert not out.get("is_error"), out
    assert _payload(out)["number"] == 12
    assert _payload(out)["existing"] is False
    assert ctx.last_pr == "https://github.com/o/r/pull/12"
    assert ctx.branch == "paratrooper/twen-new-photo"
    assert calls["find"] == ("o", "r", "paratrooper/twen-new-photo", "ghs-minted")
    owner, repo, kwargs = calls["create"]
    assert (owner, repo) == ("o", "r")
    assert kwargs["base"] == "main"  # always the configured default branch
    assert kwargs["token"] == "ghs-minted"


def test_open_pull_request_hands_back_the_one_already_open(tmp_path, monkeypatch):
    """A second push to a branch that already has a pull request must not try to
    open another (GitHub refuses it) and must still light the Publish button."""
    import paratrooper.agent.tools as tools_mod

    def fake_find(owner, repo, *, branch, token, client=None):
        return {"number": 7, "branch": branch, "title": "t",
                "url": "https://github.com/o/r/pull/7"}

    def boom(*args, **kwargs):
        raise AssertionError("a second pull request must never be opened")

    monkeypatch.setattr(tools_mod.github, "find_open_pull_request", fake_find)
    monkeypatch.setattr(tools_mod.github, "create_pull_request", boom)
    _fake_repo(monkeypatch, [])
    ctx = _handoff_ctx(tmp_path)
    handlers = _tool_handlers(ctx)

    out = asyncio.run(handlers["open_pull_request"]({
        "branch": "paratrooper/twen-new-photo", "title": "t", "body": "b",
    }))
    assert not out.get("is_error"), out
    assert _payload(out)["existing"] is True
    assert ctx.last_pr == "https://github.com/o/r/pull/7"


def test_open_pull_request_refuses_a_stranger_branch_or_base(tmp_path, monkeypatch):
    """Both halves of the merge boundary, checked where the credential is: the
    head must be the agent's own namespace and the base is always the site's
    default branch, never something a request talked it into."""
    import paratrooper.agent.tools as tools_mod

    def boom(*args, **kwargs):
        raise AssertionError("nothing may reach GitHub on a refused call")

    monkeypatch.setattr(tools_mod.github, "find_open_pull_request", boom)
    monkeypatch.setattr(tools_mod.github, "create_pull_request", boom)
    _fake_repo(monkeypatch, [])
    handlers = _tool_handlers(_handoff_ctx(tmp_path))

    out = asyncio.run(handlers["open_pull_request"]({
        "branch": "feature/x", "title": "t", "body": "b",
    }))
    assert out.get("is_error")
    assert "paratrooper/" in out["content"][0]["text"]

    out = asyncio.run(handlers["open_pull_request"]({
        "branch": "paratrooper/x", "title": "t", "body": "b", "base": "production",
    }))
    assert out.get("is_error")
    assert "production" in out["content"][0]["text"]

    out = asyncio.run(handlers["open_pull_request"]({"branch": "paratrooper/x", "body": "b"}))
    assert out.get("is_error")  # a pull request with no title


def test_list_pull_requests_narrows_to_the_agents_namespace(tmp_path, monkeypatch):
    """This is the 'is there pending work' step, so it must answer about the
    agent's own branches and not about anything else open on the repository."""
    import paratrooper.agent.tools as tools_mod

    seen: dict = {}

    def fake_list(owner, repo, *, token, branch_prefix="", client=None):
        seen.update(owner=owner, repo=repo, token=token, branch_prefix=branch_prefix)
        return [{"number": 7, "branch": "paratrooper/x", "title": "t", "url": "u"}]

    monkeypatch.setattr(tools_mod.github, "open_pull_requests", fake_list)
    _fake_repo(monkeypatch, [])
    handlers = _tool_handlers(_handoff_ctx(tmp_path))

    out = asyncio.run(handlers["list_pull_requests"]({}))
    assert not out.get("is_error"), out
    assert _payload(out)["pull_requests"][0]["number"] == 7
    assert seen == {"owner": "o", "repo": "r", "token": "ghs-minted",
                    "branch_prefix": "paratrooper/"}


def test_the_handoff_tools_say_so_when_there_is_no_credential(tmp_path, monkeypatch):
    """A local run has no GitHub credential. The tools must say that plainly
    rather than half-running: there is no second road to fall back to."""
    import paratrooper.agent.tools as tools_mod

    def boom(*args, **kwargs):
        raise AssertionError("nothing may reach GitHub without a credential")

    for name in ("find_open_pull_request", "create_pull_request", "open_pull_requests"):
        monkeypatch.setattr(tools_mod.github, name, boom)
    pushed: list[str] = []
    _fake_repo(monkeypatch, pushed)
    handlers = _tool_handlers(_handoff_ctx(tmp_path, token=None))

    for out in (
        asyncio.run(handlers["push_branch"]({"branch": "paratrooper/x"})),
        asyncio.run(handlers["open_pull_request"]({"branch": "paratrooper/x", "title": "t"})),
        asyncio.run(handlers["list_pull_requests"]({})),
    ):
        assert out.get("is_error")
        assert "no GitHub credential" in out["content"][0]["text"]
    assert pushed == []


def test_append_changelog_branch_is_explicit(tmp_path):
    """The changelog no longer tags entries from in-process branch state — the
    agent passes the branch it created in its own shell (or omits it)."""
    cfg = _tool_cfg(tmp_path)
    ctx = ToolContext(
        config=cfg, changelog=memory.Changelog(cfg.pinboard.changelog),
        now=lambda: "2026-08-17T00:00:00+00:00",
    )
    handlers = _tool_handlers(ctx)

    out = asyncio.run(handlers["append_changelog"]({
        "pin_id": "twen", "action": "add", "summary": "s",
        "branch": "paratrooper/twen-new-photo",
    }))
    assert not out.get("is_error")
    last = memory.Changelog(cfg.pinboard.changelog).read_all()[-1]
    assert last["branch"] == "paratrooper/twen-new-photo"

    # no branch passed -> untagged entry; ctx.branch must never leak in
    ctx.branch = "paratrooper/should-not-leak"
    asyncio.run(handlers["append_changelog"]({"pin_id": "twen", "action": "edit", "summary": "s2"}))
    assert "branch" not in memory.Changelog(cfg.pinboard.changelog).read_all()[-1]


def test_post_update_tool(tmp_path):
    """post_update pushes an interim 'update' through the live channel; empty
    text is refused; without a channel (CLI/offline runs) it no-ops quietly."""
    sent: list[str] = []

    async def channel(text: str) -> None:
        sent.append(text)

    ctx = ToolContext(
        config=_tool_cfg(tmp_path),
        changelog=memory.Changelog(tmp_path / "cl.jsonl"),
        emit_update=channel,
    )
    handlers = _tool_handlers(ctx)

    out = asyncio.run(handlers["post_update"]({"text": "On it, adding the pin now."}))
    assert not out.get("is_error")
    assert sent == ["On it, adding the pin now."]

    out = asyncio.run(handlers["post_update"]({"text": "   "}))
    assert out.get("is_error")

    ctx.emit_update = None  # offline run: degrade, don't error the agent
    out = asyncio.run(handlers["post_update"]({"text": "hello"}))
    assert not out.get("is_error")
    assert sent == ["On it, adding the pin now."]


def test_run_job_wires_live_update_channel(tmp_path, monkeypatch):
    """run_job must hand the tool server a live emit_update channel: what
    post_update sends has to reach on_event as an 'update' result mid-job,
    before the final 'done'."""
    import paratrooper.agent.worker as worker_mod

    captured: dict = {}
    events: list[dict] = []

    def fake_build_tool_server(ctx):
        captured["ctx"] = ctx
        return {"name": "paratrooper"}, []

    async def fake_query(*, prompt, options):
        # stand-in for the agent calling post_update mid-session
        await captured["ctx"].emit_update("On it.")
        if False:
            yield

    monkeypatch.setattr(worker_mod, "configure_auth", lambda mode: "api")
    monkeypatch.setattr(worker_mod, "build_tool_server", fake_build_tool_server)
    monkeypatch.setattr(worker_mod, "run_session", fake_query)

    job = worker_mod.Job(job_id="j1", thread_id="t1", text="add the pin")
    result = asyncio.run(
        worker_mod.run_job(job, config=_tool_cfg(tmp_path), on_event=events.append)
    )

    assert result.status == "done"
    kinds = [e["kind"] for e in events]
    assert "update" in kinds
    assert kinds.index("update") < kinds.index("done")
    update = next(e for e in events if e["kind"] == "update")
    assert update == {"job_id": "j1", "kind": "update", "payload": "On it."}


def test_run_job_emits_pr_event_from_reported_pr(tmp_path, monkeypatch):
    """The Publish button path end to end at the worker seam: whatever the
    report_pr tool recorded on the context must leave run_job as a 'pr' event
    carrying {branch, url} and land on the JobResult."""
    import paratrooper.agent.worker as worker_mod

    captured: dict = {}
    events: list[dict] = []

    def fake_build_tool_server(ctx):
        captured["ctx"] = ctx
        return {"name": "paratrooper"}, []

    async def fake_query(*, prompt, options):
        # stand-in for the agent calling report_pr after its shell git/gh work
        captured["ctx"].last_pr = "https://github.com/o/r/pull/9"
        captured["ctx"].branch = "paratrooper/twen-new-photo"
        if False:
            yield

    monkeypatch.setattr(worker_mod, "configure_auth", lambda mode: "api")
    monkeypatch.setattr(worker_mod, "build_tool_server", fake_build_tool_server)
    monkeypatch.setattr(worker_mod, "run_session", fake_query)

    job = worker_mod.Job(job_id="j2", thread_id="t1", text="make it bigger")
    result = asyncio.run(
        worker_mod.run_job(job, config=_tool_cfg(tmp_path), on_event=events.append)
    )

    pr = next(e for e in events if e["kind"] == "pr")
    assert pr["payload"] == {
        "branch": "paratrooper/twen-new-photo",
        "url": "https://github.com/o/r/pull/9",
    }
    assert result.pr == "https://github.com/o/r/pull/9"
    assert result.branch == "paratrooper/twen-new-photo"


def test_run_job_gives_the_credential_to_the_tools_and_not_to_the_session(tmp_path, monkeypatch):
    """The whole of this phase in one assertion. The worker still holds a GitHub
    credential and the handoff tools still get it; what changed is that the
    session's environment carries none of it, so no shell the agent opens can
    read one, sensibly or otherwise."""
    import paratrooper.agent.worker as worker_mod

    captured: dict = {}

    def fake_build_tool_server(ctx):
        captured["ctx"] = ctx
        return {"name": "paratrooper"}, []

    async def fake_query(*, prompt, options):
        captured["options"] = options
        if False:
            yield

    monkeypatch.setattr(worker_mod, "installation_token", lambda config: "ghs-minted")
    monkeypatch.setattr(worker_mod, "configure_auth", lambda mode: "api")
    monkeypatch.setattr(worker_mod, "build_tool_server", fake_build_tool_server)
    monkeypatch.setattr(worker_mod, "run_session", fake_query)

    job = worker_mod.Job(job_id="j3", thread_id="t1", text="push the change")
    result = asyncio.run(worker_mod.run_job(job, config=_tool_cfg(tmp_path)))

    assert result.status == "done"
    assert captured["ctx"].github_token == "ghs-minted"  # the tools have it
    env = captured["options"].env
    for gone in ("GH_TOKEN", "GIT_ASKPASS", "PARATROOPER_GIT_ASKPASS_TOKEN"):
        assert gone not in env, gone
    assert "ghs-minted" not in "".join(env.values())


def test_run_job_without_a_github_token_hands_the_tools_none(tmp_path, monkeypatch):
    """No credential (local dev) must mean no partial wiring: the tools are told
    plainly that there is none rather than being handed an empty string."""
    import paratrooper.agent.worker as worker_mod

    captured: dict = {}

    def fake_build_tool_server(ctx):
        captured["ctx"] = ctx
        return {"name": "paratrooper"}, []

    async def fake_query(*, prompt, options):
        captured["options"] = options
        if False:
            yield

    import paratrooper.agent.config as config_mod

    monkeypatch.delenv("PARATROOPER_GITHUB_APP_ID", raising=False)
    monkeypatch.setattr(config_mod, "_github_app", None)
    monkeypatch.setattr(worker_mod, "configure_auth", lambda mode: "api")
    monkeypatch.setattr(worker_mod, "build_tool_server", fake_build_tool_server)
    monkeypatch.setattr(worker_mod, "run_session", fake_query)

    job = worker_mod.Job(job_id="j4", thread_id="t1", text="just chatting")
    result = asyncio.run(worker_mod.run_job(job, config=_tool_cfg(tmp_path)))

    assert result.status == "done"
    assert captured["ctx"].github_token is None
    env = captured["options"].env
    for key in ("GH_TOKEN", "GIT_ASKPASS", "PARATROOPER_GIT_ASKPASS_TOKEN"):
        assert key not in env


def test_run_job_refreshes_the_checkout_before_the_turn(tmp_path, monkeypatch):
    """The agent cannot fetch any more, so the worker does it: without this the
    session branches off whatever the default branch looked like at boot and
    never sees the branch of a pull request it is meant to continue. A failed
    refresh warns and lets the turn run — a network blip must not become a
    message that never gets answered."""
    import paratrooper.agent.worker as worker_mod

    calls: list = []

    class _Repo:
        def __init__(self, *args, **kwargs):
            calls.append(kwargs)

        def fetch(self):
            calls.append("fetched")

    async def fake_query(*, prompt, options):
        if False:
            yield

    monkeypatch.setattr(worker_mod, "installation_token", lambda config: "ghs-minted")
    monkeypatch.setattr(worker_mod, "configure_auth", lambda mode: "api")
    monkeypatch.setattr(worker_mod, "build_tool_server", lambda ctx: ({"name": "p"}, []))
    monkeypatch.setattr(worker_mod, "run_session", fake_query)
    monkeypatch.setattr(worker_mod, "SiteRepo", _Repo)

    job = worker_mod.Job(job_id="j5", thread_id="t1", text="add the pin")
    assert asyncio.run(worker_mod.run_job(job, config=_tool_cfg(tmp_path))).status == "done"
    assert "fetched" in calls
    assert calls[0]["github_token"] == "ghs-minted"

    class _Broken(_Repo):
        def fetch(self):
            raise RuntimeError("the remote is unreachable")

    monkeypatch.setattr(worker_mod, "SiteRepo", _Broken)
    job = worker_mod.Job(job_id="j6", thread_id="t1", text="just chatting")
    assert asyncio.run(worker_mod.run_job(job, config=_tool_cfg(tmp_path))).status == "done"


def test_run_job_hands_the_branch_word_to_both_the_prompt_and_the_guard(tmp_path, monkeypatch):
    """The configured word must reach BOTH ends of a session: the prompt that
    tells the agent what to name its branch, and the hook that decides whether
    that branch is allowed. Wired to only one of them, they disagree and every
    branch the agent makes gets denied."""
    import paratrooper.agent.worker as worker_mod

    captured: dict = {}

    def fake_build_tool_server(ctx):
        return {"name": "paratrooper"}, []

    async def fake_query(*, prompt, options):
        captured["options"] = options
        if False:
            yield

    monkeypatch.setattr(worker_mod, "configure_auth", lambda mode: "api")
    monkeypatch.setattr(worker_mod, "build_tool_server", fake_build_tool_server)
    monkeypatch.setattr(worker_mod, "run_session", fake_query)

    cfg = _tool_cfg(tmp_path, branch_prefix="blimp")
    job = worker_mod.Job(job_id="j5", thread_id="t1", text="add the pin")
    assert asyncio.run(worker_mod.run_job(job, config=cfg)).status == "done"

    options = captured["options"]
    assert "blimp/<short-slug>" in options.system_prompt
    assert "paratrooper/" not in options.system_prompt
    guard = options.hooks["PreToolUse"][0].hooks[0]
    assert _call_hook(guard, "git checkout -B blimp/x") == {}
    denied = _call_hook(guard, "git checkout -B paratrooper/x")
    assert denied["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_run_job_rejects_an_unusable_branch_word_before_starting(tmp_path, monkeypatch):
    """A word that can't name a branch stops the job at the door, not halfway
    through a session with a half-branched checkout."""
    import paratrooper.agent.worker as worker_mod

    ran: list[bool] = []

    async def fake_query(*, prompt, options):
        ran.append(True)
        if False:
            yield

    monkeypatch.setattr(worker_mod, "configure_auth", lambda mode: "api")
    monkeypatch.setattr(worker_mod, "run_session", fake_query)

    cfg = _tool_cfg(tmp_path, branch_prefix="para/trooper")
    job = worker_mod.Job(job_id="j6", thread_id="t1", text="add the pin")
    with pytest.raises(ConfigError, match="branch_prefix"):
        asyncio.run(worker_mod.run_job(job, config=cfg))
    assert not ran


@pytest.mark.parametrize("with_token", [True, False])
def test_run_job_pins_the_scrub_switch_off_either_way(tmp_path, monkeypatch, with_token):
    """Off, and written down rather than left unset.

    Off because the switch is implemented on Linux by running every agent shell
    under bubblewrap and refusing the shell if that sandbox cannot start, and a
    probe of the running worker found its container policy denying the first
    mount the sandbox makes: on, the agent has no shell at all. Written down
    because the SDK merges this dict over the inherited environment, so an
    explicit value is what keeps the answer here rather than in whatever the
    host's environment happens to say. Either way means with or without a GitHub
    token: the value cannot ride inside the block that only runs when the App is
    configured."""
    import paratrooper.agent.worker as worker_mod

    captured: dict = {}

    def fake_build_tool_server(ctx):
        return {"name": "paratrooper"}, ["mcp__paratrooper__report_pr"]

    async def fake_query(*, prompt, options):
        captured["options"] = options
        if False:
            yield

    monkeypatch.setattr(
        worker_mod, "installation_token",
        (lambda config: "ghs-minted") if with_token else _no_app_configured,
    )
    monkeypatch.setattr(worker_mod, "configure_auth", lambda mode: "api")
    monkeypatch.setattr(worker_mod, "build_tool_server", fake_build_tool_server)
    monkeypatch.setattr(worker_mod, "run_session", fake_query)

    job = worker_mod.Job(job_id="j8", thread_id="t1", text="add the pin")
    assert asyncio.run(worker_mod.run_job(job, config=_tool_cfg(tmp_path))).status == "done"

    options = captured["options"]
    assert options.env["CLAUDE_CODE_SUBPROCESS_ENV_SCRUB"] == "0"
    assert options.allowed_tools == ["mcp__paratrooper__report_pr"] + worker_mod.BUILTIN_TOOLS


@pytest.mark.parametrize("isolation,expected", [(False, "0"), (True, "1")])
def test_the_isolation_switch_takes_both_configured_values(tmp_path, isolation, expected):
    """A deployer setting, written explicitly either way.

    The absent-means-off default is what today's deployment runs, and it stays.
    But an explicit opt-in must reach the CLI as "1" and stay there: silently
    writing "0" back because this host is known to refuse the sandbox would turn
    a deliberate choice into a setting that does nothing and says nothing."""
    import paratrooper.agent.worker as worker_mod

    cfg = dataclasses.replace(_tool_cfg(tmp_path), shell_isolation=isolation)
    env = worker_mod.session_env(cfg)
    assert env[worker_mod.SCRUB_VAR] == expected
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    # it is an override merged over the inherited environment, not a replacement:
    # Claude's own credential deliberately stays reachable for the CLI
    assert set(env) == {worker_mod.SCRUB_VAR, "GIT_TERMINAL_PROMPT"}


def test_the_isolation_switch_reaches_the_session_from_the_config(tmp_path, monkeypatch):
    """And the whole way through run_job, not just in the helper."""
    import paratrooper.agent.worker as worker_mod

    captured: dict = {}

    async def fake_query(*, prompt, options):
        captured["options"] = options
        if False:
            yield

    monkeypatch.setattr(worker_mod, "installation_token", _no_app_configured)
    monkeypatch.setattr(worker_mod, "configure_auth", lambda mode: "api")
    monkeypatch.setattr(
        worker_mod, "build_tool_server", lambda ctx: ({"name": "paratrooper"}, [])
    )
    monkeypatch.setattr(worker_mod, "run_session", fake_query)

    for isolation, expected in ((True, "1"), (False, "0")):
        cfg = dataclasses.replace(_tool_cfg(tmp_path), shell_isolation=isolation)
        job = worker_mod.Job(job_id="j9", thread_id="t1", text="hello")
        assert asyncio.run(worker_mod.run_job(job, config=cfg)).status == "done"
        assert captured["options"].env[worker_mod.SCRUB_VAR] == expected


def test_the_session_model_is_the_configured_one(tmp_path, monkeypatch):
    """There is no code default left to fall back to: a deployment runs the
    model its own source names, and nothing upgrades it silently."""
    import paratrooper.agent.worker as worker_mod

    assert not hasattr(worker_mod, "DEFAULT_MODEL")

    captured: dict = {}

    async def fake_query(*, prompt, options):
        captured["options"] = options
        if False:
            yield

    monkeypatch.setattr(worker_mod, "installation_token", _no_app_configured)
    monkeypatch.setattr(worker_mod, "configure_auth", lambda mode: "api")
    monkeypatch.setattr(
        worker_mod, "build_tool_server", lambda ctx: ({"name": "paratrooper"}, [])
    )
    monkeypatch.setattr(worker_mod, "run_session", fake_query)

    cfg = dataclasses.replace(_tool_cfg(tmp_path), model="claude-something-else-9")
    job = worker_mod.Job(job_id="j10", thread_id="t1", text="hello")
    assert asyncio.run(worker_mod.run_job(job, config=cfg)).status == "done"
    assert captured["options"].model == "claude-something-else-9"


@pytest.mark.parametrize("effort", ["high", "xhigh", None])
def test_both_profiles_carry_the_same_effort_delivery_and_settings(
    tmp_path, monkeypatch, effort
):
    """One helper decides these for both sessions, so neither can drift: the
    configured effort (none at all when the source names none), prompts
    delivered as written, and the attribution the prompt forbids switched off.
    The pinboard session also declares its base tool set, as plain always has."""
    import paratrooper.agent.worker as worker_mod

    captured: dict = {}

    async def fake_query(*, prompt, options):
        captured["options"] = options
        if False:
            yield

    monkeypatch.setattr(worker_mod, "installation_token", _no_app_configured)
    monkeypatch.setattr(worker_mod, "configure_auth", lambda mode: "api")
    monkeypatch.setattr(worker_mod, "spotify_credentials", _no_spotify)
    monkeypatch.setattr(
        worker_mod, "build_tool_server",
        lambda ctx: ({"name": "paratrooper"}, ["mcp__paratrooper__place_pin"]),
    )
    monkeypatch.setattr(worker_mod, "run_session", fake_query)

    job = worker_mod.Job(job_id="j11", thread_id="t1", text="hello")
    seen = {}
    for name, cfg in (("pinboard", _tool_cfg(tmp_path)), ("plain", plain_config(tmp_path))):
        cfg = dataclasses.replace(cfg, effort=effort)
        assert asyncio.run(worker_mod.run_job(job, config=cfg)).status == "done"
        seen[name] = options = captured.pop("options")
        assert options.effort == effort
        assert options.verbatim_prompts is True
        assert json.loads(options.settings) == {
            "attribution": {"commit": "", "pr": "", "sessionUrl": False}
        }
    assert seen["pinboard"].tools == worker_mod.BUILTIN_TOOLS
    assert seen["pinboard"].allowed_tools == [
        "mcp__paratrooper__place_pin", *worker_mod.BUILTIN_TOOLS
    ]
    assert seen["plain"].tools == worker_mod.PLAIN_TOOLS


def test_worker_image_keeps_the_tools_the_scrub_switch_needs():
    """The two packages the switch costs on Linux stay in the image although the
    switch is off, because each was bought with an outage and the next attempt at
    turning it on should not pay again. The CLI implements the switch by running
    every agent shell under bubblewrap and refuses to start at all when that
    binary is missing, which is a dead worker, every message failing. Then the
    sandbox those shells run in initializes on the first shell command of a
    session, and that step lists socat as a hard error and bridges its proxies
    with socat whether or not the network is restricted (the scrub restricts
    nothing); under the scrub the sandbox is mandatory, so a missing socat is an
    agent with no shell: every command answers "Sandbox is required but failed to
    initialize: Sandbox dependencies not available: socat not installed". The
    Mac needs neither binary, so the image is the only place this is caught."""
    dockerfile = (Path(__file__).resolve().parents[1] / "Dockerfile.worker").read_text()
    assert re.search(r"apt-get install[^\n]*\bbubblewrap\b", dockerfile)
    assert re.search(r"apt-get install[^\n]*\bsocat\b", dockerfile)


# --- the GitHub App: hourly installation tokens (checklist 2.2) --------------


def _rsa_pair():
    """One throwaway RSA pair for the JWT tests. Generated once: keygen is the
    slowest thing in this file by a wide margin."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    public = key.public_key().public_bytes(
        serialization.Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode()
    return private, public


_PRIVATE_PEM, _PUBLIC_PEM = _rsa_pair()


def _configure_app(monkeypatch, private_pem, *, handoff=True):
    """Set the App up the way the deploy does: two ids and the private key in
    the environment, all three put there by the start-up wrapper reading its
    own file. ``handoff`` picks which of the key's two names carries it: the
    wrapper's base64 one, or the plain PEM one an unwrapped local run reads."""
    import paratrooper.agent.config as config_mod
    import paratrooper.agent.github_app as app_mod

    monkeypatch.setattr(config_mod, "_github_app", None)
    monkeypatch.setattr(app_mod, "_held", None)
    monkeypatch.setenv("PARATROOPER_GITHUB_APP_ID", "12345")
    monkeypatch.setenv("PARATROOPER_GITHUB_APP_INSTALLATION_ID", "67890")
    monkeypatch.delenv(config_mod.GITHUB_APP_KEY_VAR, raising=False)
    monkeypatch.delenv(config_mod.GITHUB_APP_KEY_HANDOFF_VAR, raising=False)
    if handoff:
        monkeypatch.setenv(
            config_mod.GITHUB_APP_KEY_HANDOFF_VAR,
            base64.b64encode(private_pem.encode()).decode(),
        )
    else:
        monkeypatch.setenv(config_mod.GITHUB_APP_KEY_VAR, private_pem)


def test_the_app_key_is_read_once_and_leaves_the_environment(monkeypatch):
    """The key reaches memory and nothing about the App is left in os.environ,
    which is the only lever there is: the SDK builds the CLI's environment from
    it and can only add to it. Both of the key's names go, the wrapper's encoded
    one and the plain one, so neither road survives into a session."""
    import paratrooper.agent.config as config_mod
    from paratrooper.agent.config import take_github_app

    _configure_app(monkeypatch, _PRIVATE_PEM)
    app = take_github_app()

    assert app.app_id == "12345" and app.installation_id == "67890"
    assert app.private_key == _PRIVATE_PEM
    for name in config_mod.GITHUB_APP_SECRET_VARS:
        assert name not in os.environ, name
    # read-once-and-keep: a second call answers from memory
    assert take_github_app() is app


def test_the_app_key_is_taken_multiline_or_with_escaped_newlines(monkeypatch):
    """Render's editor takes a real multi-line value, but a key pasted out of a
    terminal or a JSON blob arrives with its line breaks written as backslash-n,
    and that paste looks right in the dashboard and signs nothing. Both forms
    are accepted, through the wrapper and unwrapped, and all four land on the
    same PEM."""
    from paratrooper.agent.config import take_github_app

    escaped = _PRIVATE_PEM.strip().replace("\n", "\\n")
    assert "\n" not in escaped  # one line, the way a bad paste arrives

    for pasted in (_PRIVATE_PEM, escaped):
        for handoff in (True, False):
            _configure_app(monkeypatch, pasted, handoff=handoff)
            assert take_github_app().private_key == _PRIVATE_PEM, (handoff, pasted[:20])


def test_a_missing_app_value_or_key_is_an_error_naming_it(monkeypatch, caplog):
    """No fallback: the personal token is gone and so is the secret file the key
    used to arrive in, so a half-configured worker has to say which piece is
    missing rather than find another way in. Nothing is consumed on the way to
    that error, so the failure is the same every time."""
    import paratrooper.agent.config as config_mod
    from paratrooper.agent.config import ConfigError, take_github_app

    for missing in config_mod.GITHUB_APP_SECRET_VARS[:3]:
        _configure_app(monkeypatch, _PRIVATE_PEM, handoff=False)
        monkeypatch.delenv(missing, raising=False)
        caplog.clear()
        with caplog.at_level(logging.ERROR):
            with pytest.raises(ConfigError) as err:
                take_github_app()
        assert missing in str(err.value)
        # the log carries the same sentence: on Render this line is what is read
        assert any(missing in r.getMessage() for r in caplog.records), missing
        # nothing was taken on the way out, so the retry fails the same way
        for name in config_mod.GITHUB_APP_SECRET_VARS[:3]:
            if name != missing:
                assert name in os.environ, name

    _configure_app(monkeypatch, "   ", handoff=False)
    with pytest.raises(ConfigError, match=config_mod.GITHUB_APP_KEY_VAR):
        take_github_app()


def test_a_key_that_does_not_parse_stops_the_boot_naming_the_variable(monkeypatch, caplog):
    """A key that cannot sign is a worker that fails every message with a JWT
    error hours after the deploy that broke it. It is checked at the door
    instead, and the line names the variable to fix and never the key."""
    import paratrooper.agent.config as config_mod
    from paratrooper.agent.config import ConfigError, take_github_app

    truncated = "\n".join(_PRIVATE_PEM.strip().splitlines()[:3]) + "\n"
    _configure_app(monkeypatch, truncated, handoff=False)
    caplog.clear()
    with caplog.at_level(logging.ERROR):
        with pytest.raises(ConfigError, match=config_mod.GITHUB_APP_KEY_VAR):
            take_github_app()
    errors = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
    assert any("does not parse" in e for e in errors), errors
    assert not any(_PRIVATE_PEM.splitlines()[1] in e for e in errors)  # never the key

    # and a handoff value that is not base64 at all names the encoded one
    _configure_app(monkeypatch, _PRIVATE_PEM)
    monkeypatch.setenv(config_mod.GITHUB_APP_KEY_HANDOFF_VAR, "not base64 at all!!")
    with pytest.raises(ConfigError, match=config_mod.GITHUB_APP_KEY_HANDOFF_VAR):
        take_github_app()


def test_the_app_jwt_carries_the_claims_github_checks(monkeypatch):
    """GitHub rejects a JWT whose lifetime is over ten minutes or whose issue
    time is in its own future, and both are easy to get wrong against clock
    drift, so the claims are asserted rather than assumed."""
    import jwt as pyjwt

    from paratrooper.agent.config import take_github_app
    from paratrooper.agent.github_app import JWT_LIFETIME, build_jwt

    _configure_app(monkeypatch, _PRIVATE_PEM)
    token = build_jwt(take_github_app(), issued_at=1_000_000)

    claims = pyjwt.decode(token, _PUBLIC_PEM, algorithms=["RS256"],
                          options={"verify_exp": False})
    assert claims["iss"] == "12345"
    assert claims["iat"] < 1_000_000  # backdated against drift
    assert claims["exp"] - claims["iat"] <= 600  # GitHub's ceiling
    assert claims["exp"] == 1_000_000 + JWT_LIFETIME
    assert pyjwt.get_unverified_header(token)["alg"] == "RS256"


def test_minting_asks_the_installation_and_narrows_to_the_repository(monkeypatch):
    """The request shape, in full: the installation's own endpoint, the JWT as
    the bearer, and the token narrowed to the one repository the site lives in
    rather than everything the App is installed on."""
    import jwt as pyjwt

    from paratrooper.agent.config import take_github_app
    from paratrooper.agent.github_app import mint_installation_token

    _configure_app(monkeypatch, _PRIVATE_PEM)
    seen: list = []

    def handler(request):
        seen.append(request)
        return httpx.Response(201, json={
            "token": "ghs_minted", "expires_at": "2026-09-05T23:59:00Z",
        })

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        minted = mint_installation_token(
            take_github_app(), repositories=["webpage"], client=client
        )

    assert minted.token == "ghs_minted"
    request = seen[0]
    assert request.url.path == "/app/installations/67890/access_tokens"
    assert request.url.host == "api.github.com"
    assert json.loads(request.content) == {"repositories": ["webpage"]}
    bearer = request.headers["authorization"].removeprefix("Bearer ")
    assert pyjwt.decode(bearer, _PUBLIC_PEM, algorithms=["RS256"])["iss"] == "12345"


def test_the_minted_token_is_reused_until_ten_minutes_are_left(monkeypatch, tmp_path):
    """One mint an hour, not one a message: the cache is what makes a per-turn
    credential cheap. The margin exists because a token that expires mid-push is
    a failed turn, and ten minutes is longer than any turn has taken."""
    from paratrooper.agent.github_app import REFRESH_MARGIN, installation_token

    _configure_app(monkeypatch, _PRIVATE_PEM)
    cfg = _tool_cfg(tmp_path, remote="https://github.com/AsteroidHunter/webpage.git")
    expiry = datetime(2026, 9, 5, 23, 0, tzinfo=UTC)
    mints: list = []

    def handler(request):
        mints.append(json.loads(request.content))
        return httpx.Response(201, json={
            "token": f"ghs_{len(mints)}", "expires_at": expiry.isoformat(),
        })

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        fresh = expiry - timedelta(seconds=REFRESH_MARGIN + 60)
        assert installation_token(cfg, client=client, now=fresh) == "ghs_1"
        assert installation_token(cfg, client=client, now=fresh) == "ghs_1"  # held
        nearly = expiry - timedelta(seconds=REFRESH_MARGIN - 60)
        assert installation_token(cfg, client=client, now=nearly) == "ghs_2"

    assert mints == [{"repositories": ["webpage"]}] * 2  # narrowed both times


def test_a_refused_mint_is_an_error_and_nothing_else_is_tried(monkeypatch, tmp_path):
    """Decision 8: every failure is an error to the turn, never a retry with
    another credential. A quiet degrade here would leave a change looking pushed
    when nothing had been."""
    from paratrooper.agent.config import ConfigError
    from paratrooper.agent.github_app import GitHubAppError, installation_token

    _configure_app(monkeypatch, _PRIVATE_PEM)
    cfg = _tool_cfg(tmp_path, remote="https://github.com/AsteroidHunter/webpage.git")

    def handler(request):
        return httpx.Response(401, text='{"message":"A JSON web token could not be decoded"}')

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(GitHubAppError) as err:
            installation_token(cfg, client=client)
    assert "401" in str(err.value)
    assert "could not be decoded" in str(err.value)
    assert "67890" in str(err.value)  # names the installation that refused

    # and with no site repository configured, or one that is not a GitHub
    # repository, there is nothing to ask a token for. Both are ConfigError,
    # which is the one type the worker is documented to expect from a run with
    # no usable credential; anything else would fail every turn instead.
    # The schema now requires a non-empty remote, so the empty case can only be
    # reached by building it; the guard stays because "nothing to mint for" and
    # "not a GitHub repository" are still two different sentences.
    for remote in ("", "/srv/site.git"):
        broken = dataclasses.replace(
            cfg, pinboard=dataclasses.replace(cfg.pinboard, remote=remote)
        )
        with pytest.raises(ConfigError) as cfg_err:
            installation_token(broken)
        assert "[pinboard].remote" in str(cfg_err.value), remote


def _no_app_configured(config):
    """What the minter does on a run with no GitHub App configured at all."""
    raise ConfigError("required environment variable PARATROOPER_GITHUB_APP_ID is unset")


def _fresh_secret_state(monkeypatch):
    """The boot readers are read-once-and-keep, so a test that wants to watch
    the taking has to start from before it happened."""
    import paratrooper.agent.config as config_mod
    import paratrooper.agent.github_app as app_mod
    import paratrooper.web.queue as queue_mod

    monkeypatch.setattr(config_mod, "_spotify", None)
    monkeypatch.setattr(config_mod, "_spotify_taken", False)
    monkeypatch.setattr(config_mod, "_github_app", None)
    monkeypatch.setattr(app_mod, "_held", None)
    monkeypatch.setattr(queue_mod, "_url", None)
    return config_mod, queue_mod


def test_worker_boot_takes_the_worker_only_secrets_out_of_the_environment(
    tmp_path, monkeypatch
):
    """The Spotify pair and the queue address must be gone from os.environ by
    the time the worker starts consuming, because the SDK builds the CLI's
    environment from os.environ and can only add to it. Gone from there, still
    held by the worker: both readers keep what they took."""
    from paratrooper.web import worker_runner

    config_mod, queue_mod = _fresh_secret_state(monkeypatch)
    monkeypatch.setenv("REDIS_URL", "redis://:hunter2@localhost:6399/0")
    monkeypatch.setenv("PARATROOPER_REDIS_URL", "redis://:other@localhost:6399/1")
    monkeypatch.setenv("SPOTIFY_CLIENT_ID", "spot-id")
    monkeypatch.setenv("SPOTIFY_CLIENT_SECRET", "spot-secret")
    _configure_app(monkeypatch, _PRIVATE_PEM)
    _set_env(monkeypatch, example_table(),
             inbox=tmp_path / "inbox", site_root=tmp_path / "site")

    built: list = []

    class StubWorker:
        def __init__(self, queue, **kwargs):
            built.append((queue, kwargs))

        async def run(self):
            return None

    monkeypatch.setattr(worker_runner, "Worker", StubWorker)
    worker_runner.main()

    # the config is read once, at boot, and handed to the worker rather than
    # re-read later from a source that could have changed underneath it
    assert built[0][1]["config"].profile == "pinboard"

    for name in ("REDIS_URL", "PARATROOPER_REDIS_URL", *config_mod.SPOTIFY_VARS):
        assert name not in os.environ, name
    # the loser of the two queue names goes too, since it carries a password all
    # the same
    assert built, "the worker was never constructed"
    # the App's two ids and its private key leave the environment the same way:
    # the site build runs repository code the agent edits, and no deny rule
    # reaches inside that
    for name in config_mod.GITHUB_APP_SECRET_VARS:
        assert name not in os.environ, name
    assert config_mod.take_github_app().private_key == _PRIVATE_PEM
    assert config_mod.take_github_app().app_id == "12345"
    assert config_mod.spotify_credentials() == ("spot-id", "spot-secret")
    kwargs = queue_mod.connect().connection_pool.connection_kwargs
    assert kwargs["password"] == "hunter2"  # a reconnect still has the address


def test_the_worker_boot_reads_the_config_before_any_credential(tmp_path, monkeypatch):
    """Order matters. A source that does not decode, does not parse or does not
    validate should stop the boot with one line naming the variable — not after
    a GitHub App's private key has already been read out of the environment and
    the queue connected."""
    from paratrooper.web import worker_runner

    config_mod, _queue_mod = _fresh_secret_state(monkeypatch)
    _configure_app(monkeypatch, _PRIVATE_PEM)
    monkeypatch.setenv("SPOTIFY_CLIENT_ID", "spot-id")
    monkeypatch.setenv("SPOTIFY_CLIENT_SECRET", "spot-secret")
    monkeypatch.setenv("PARATROOPER_INBOX", str(tmp_path / "inbox"))
    monkeypatch.setenv("PARATROOPER_SITE_ROOT", str(tmp_path / "site"))
    monkeypatch.delenv(LEGACY_CONFIG_VAR, raising=False)
    monkeypatch.setenv(CONFIG_VAR, encoded("schema = 1\nprofile = \"pinboard\"\n"))

    order: list[str] = []
    monkeypatch.setattr(
        worker_runner, "take_spotify_credentials",
        lambda: order.append("spotify"),
    )
    monkeypatch.setattr(worker_runner, "take_github_app", lambda: order.append("app"))
    monkeypatch.setattr(worker_runner, "connect", lambda: order.append("queue"))

    with pytest.raises(ConfigError, match=CONFIG_VAR):
        worker_runner.main()
    # nothing after the config step ran
    assert order == []
    # and the App's values are still exactly where the wrapper left them
    assert os.environ.get("PARATROOPER_GITHUB_APP_ID") == "12345"


def test_the_worker_boot_reads_the_github_app_on_pinboard_only(tmp_path, monkeypatch):
    """GitHub is a pinboard mechanism entirely. The App read is guarded by
    profile rather than by catching what a profile without one would fail with,
    so a deployment that has no App is not a deployment missing one."""
    from paratrooper.web import worker_runner

    _fresh_secret_state(monkeypatch)
    _configure_app(monkeypatch, _PRIVATE_PEM)
    order: list[str] = []
    monkeypatch.setattr(worker_runner, "load_worker_secrets", lambda: order.append("handoff"))
    monkeypatch.setattr(
        worker_runner, "take_spotify_credentials", lambda: order.append("spotify")
    )
    monkeypatch.setattr(worker_runner, "take_github_app", lambda: order.append("app"))
    monkeypatch.setattr(worker_runner, "connect", lambda: order.append("queue"))
    monkeypatch.setattr(worker_runner, "JobQueue", lambda client: object())

    class StubWorker:
        def __init__(self, queue, **kwargs):
            order.append(f"worker:{kwargs['config'].profile}")

        async def run(self):
            return None

    monkeypatch.setattr(worker_runner, "Worker", StubWorker)

    _set_env(monkeypatch, example_table(),
             inbox=tmp_path / "inbox", site_root=tmp_path / "site")
    worker_runner.main()
    # handoff, config (no marker: it is the load itself), spotify, App, queue, loop
    assert order == ["handoff", "spotify", "app", "queue", "worker:pinboard"]

    # and a plain source takes the same road without ever reaching for the App
    order.clear()
    _set_env(monkeypatch, plain_table(), inbox=tmp_path / "inbox")
    worker_runner.main()
    assert order == ["handoff", "spotify", "queue", "worker:plain"]
    assert "app" not in order
    # the App's own values are still exactly where the wrapper left them: a plain
    # boot does not read them, so it cannot take them out of the environment
    assert os.environ.get("PARATROOPER_GITHUB_APP_ID") == "12345"


def test_spotify_stays_optional_when_it_is_not_configured(monkeypatch):
    """Absent Spotify is a feature switch, not a fallback: name search is off,
    links still resolve, and nothing about the boot fails."""
    config_mod, _ = _fresh_secret_state(monkeypatch)
    for name in config_mod.SPOTIFY_VARS:
        monkeypatch.delenv(name, raising=False)

    assert config_mod.take_spotify_credentials() is None
    with pytest.raises(ConfigError, match="SPOTIFY_CLIENT_ID"):
        config_mod.spotify_credentials()


def test_the_queue_address_is_taken_only_once(monkeypatch):
    """Reading is destructive, so the value has to survive it — otherwise the
    second connect() in a process would find nothing and raise."""
    config_mod, queue_mod = _fresh_secret_state(monkeypatch)
    monkeypatch.setenv("REDIS_URL", "redis://:hunter2@localhost:6399/0")

    assert queue_mod.take_url() == "redis://:hunter2@localhost:6399/0"
    assert "REDIS_URL" not in os.environ
    assert queue_mod.take_url() == "redis://:hunter2@localhost:6399/0"


def test_the_wrapper_handoff_is_read_once_and_deleted(tmp_path, monkeypatch):
    """The file is the whole point of the wrapper: the values reach os.environ
    only after this process started, so they sit in no launch record, and the
    file itself must not outlive the read."""
    import paratrooper.agent.config as config_mod

    encoded = base64.b64encode(_PRIVATE_PEM.encode()).decode()
    handoff = tmp_path / "paratrooper-secrets"
    handoff.write_text(
        "SPOTIFY_CLIENT_ID=spot-id\n"
        "SPOTIFY_CLIENT_SECRET=spot-secret\n"
        # the address carries '=' inside it: only the first one separates
        "REDIS_URL=redis://:pass@host:6379/0?client_name=paratrooper\n"
        "\n"
        "# a comment and a blank line are skipped\n"
        "PARATROOPER_GITHUB_APP_ID=12345\n"
        # the App's key rides across base64-encoded, which is what lets a PEM
        # through a format that is one line per value; its padding is '=' too
        f"{config_mod.GITHUB_APP_KEY_HANDOFF_VAR}={encoded}\n"
    )
    for name in ("SPOTIFY_CLIENT_ID", "SPOTIFY_CLIENT_SECRET", "REDIS_URL",
                 "PARATROOPER_GITHUB_APP_ID", config_mod.GITHUB_APP_KEY_HANDOFF_VAR):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(config_mod.SECRETS_FILE_VAR, str(handoff))

    values = config_mod.load_worker_secrets()

    assert values["SPOTIFY_CLIENT_ID"] == "spot-id"
    assert values["REDIS_URL"] == "redis://:pass@host:6379/0?client_name=paratrooper"
    assert values["PARATROOPER_GITHUB_APP_ID"] == "12345"
    assert values[config_mod.GITHUB_APP_KEY_HANDOFF_VAR] == encoded
    assert os.environ["SPOTIFY_CLIENT_SECRET"] == "spot-secret"
    assert not handoff.exists()


def test_a_missing_handoff_is_a_boot_error_naming_the_path(tmp_path, monkeypatch):
    """No fallback: with the wrapper declared, a file that is not there is a
    worker that stops at the door and says which path it wanted."""
    import paratrooper.agent.config as config_mod

    missing = tmp_path / "not-written"
    monkeypatch.setenv(config_mod.SECRETS_FILE_VAR, str(missing))
    with pytest.raises(ConfigError, match=re.escape(str(missing))):
        config_mod.load_worker_secrets()


def test_a_malformed_handoff_line_is_a_boot_error(tmp_path, monkeypatch):
    import paratrooper.agent.config as config_mod

    handoff = tmp_path / "paratrooper-secrets"
    handoff.write_text("SPOTIFY_CLIENT_ID=spot-id\nthis is not a pair\n")
    monkeypatch.setenv(config_mod.SECRETS_FILE_VAR, str(handoff))
    with pytest.raises(ConfigError, match="line 2"):
        config_mod.load_worker_secrets()


def test_without_the_wrapper_the_environment_is_read_directly(monkeypatch):
    """Local development runs the worker unwrapped. That path is chosen by the
    variable being unset, never by looking to see whether a file happens to
    exist somewhere."""
    import paratrooper.agent.config as config_mod

    monkeypatch.delenv(config_mod.SECRETS_FILE_VAR, raising=False)
    assert config_mod.load_worker_secrets() == {}


def test_worker_image_hands_the_secrets_over_through_the_wrapper():
    """The image has to run the wrapper as its process, not the worker: an
    ENTRYPOINT that still ran python directly would put every value back into
    the launch record."""
    root = Path(__file__).resolve().parents[1]
    dockerfile = (root / "Dockerfile.worker").read_text()
    assert "COPY docker/worker-entrypoint.sh /usr/local/bin/worker-entrypoint" in dockerfile
    assert 'ENTRYPOINT ["worker-entrypoint"]' in dockerfile
    assert "CMD [" not in dockerfile  # the old direct start is gone

    script = (root / "docker" / "worker-entrypoint.sh").read_text()
    assert script.startswith("#!/bin/sh")
    assert "exec python -m paratrooper.web.worker_runner" in script
    for name in ("SPOTIFY_CLIENT_ID", "SPOTIFY_CLIENT_SECRET", "REDIS_URL",
                 "PARATROOPER_GITHUB_APP_ID", "PARATROOPER_GITHUB_APP_INSTALLATION_ID",
                 "PARATROOPER_GITHUB_APP_KEY_PEM"):
        assert name in script, name
    assert 'unset "$name"' in script  # written, then dropped, then exec
    assert "unset PARATROOPER_GITHUB_APP_KEY_PEM" in script  # the key too
    # the Claude credential stays: the CLI authenticates with it
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in script


def _run_wrapper(tmp_path, extra_env):
    """Run the real start-up wrapper with a stub in place of the worker, and
    hand back the file it wrote. The stub is what makes this runnable: the
    script ends in `exec python -m ...`, so the last thing it does is replace
    itself, and only the PATH decides with what."""
    root = Path(__file__).resolve().parents[1]
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub = bin_dir / "python"
    stub.write_text("#!/bin/sh\nexit 0\n")
    stub.chmod(0o755)
    handoff = tmp_path / "paratrooper-secrets"
    subprocess.run(
        ["sh", str(root / "docker" / "worker-entrypoint.sh")],
        env={
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "PARATROOPER_SECRETS_FILE": str(handoff),
            **extra_env,
        },
        check=True,
    )
    return handoff


@pytest.mark.parametrize("escaped", [False, True])
def test_the_wrapper_carries_the_app_key_across_as_a_pem(tmp_path, monkeypatch, escaped):
    """The key's whole road, run for real: the wrapper encodes whatever Render
    holds, the handoff file takes it as one line, and the worker's reader hands
    back a PEM. Both pastes Render allows are carried, several real lines and
    one line with the breaks written as backslash-n, because the second looks
    right in the dashboard and would otherwise sign nothing."""
    import paratrooper.agent.config as config_mod

    pasted = _PRIVATE_PEM.strip().replace("\n", "\\n") if escaped else _PRIVATE_PEM
    handoff = _run_wrapper(tmp_path, {
        "PARATROOPER_GITHUB_APP_ID": "12345",
        "PARATROOPER_GITHUB_APP_INSTALLATION_ID": "67890",
        "PARATROOPER_GITHUB_APP_KEY_PEM": pasted,
    })

    written = handoff.read_text()
    assert len(written.splitlines()) == 3  # a multi-line PEM did not break the format
    assert "BEGIN" not in written  # it is encoded, not pasted in
    assert f"{config_mod.GITHUB_APP_KEY_HANDOFF_VAR}=" in written

    _fresh_secret_state(monkeypatch)
    for name in config_mod.GITHUB_APP_SECRET_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(config_mod.SECRETS_FILE_VAR, str(handoff))
    config_mod.load_worker_secrets()
    app = config_mod.take_github_app()

    assert app.private_key == _PRIVATE_PEM
    assert (app.app_id, app.installation_id) == ("12345", "67890")
    for name in config_mod.GITHUB_APP_SECRET_VARS:
        assert name not in os.environ, name


@pytest.mark.parametrize("with_token", [True, False])
def test_run_job_env_carries_no_worker_only_secret(tmp_path, monkeypatch, with_token):
    """What the session hands the CLI is now an exact list. Nothing Spotify,
    nothing about the queue: those live in the worker's memory, and the CLI's
    environment is the one place they must not be."""
    import paratrooper.agent.worker as worker_mod

    captured: dict = {}

    def fake_build_tool_server(ctx):
        return {"name": "paratrooper"}, []

    async def fake_query(*, prompt, options):
        captured["options"] = options
        if False:
            yield

    monkeypatch.setattr(
        worker_mod, "installation_token",
        (lambda config: "ghs-minted") if with_token else _no_app_configured,
    )
    monkeypatch.setattr(worker_mod, "configure_auth", lambda mode: "api")
    monkeypatch.setattr(worker_mod, "build_tool_server", fake_build_tool_server)
    monkeypatch.setattr(worker_mod, "run_session", fake_query)

    job = worker_mod.Job(job_id="j9", thread_id="t1", text="add the pin")
    assert asyncio.run(worker_mod.run_job(job, config=_tool_cfg(tmp_path))).status == "done"

    env = captured["options"].env
    # an exact set, and the same one with or without a credential configured:
    # from this item on, nothing about GitHub reaches the session at all
    assert set(env) == {"CLAUDE_CODE_SUBPROCESS_ENV_SCRUB", "GIT_TERMINAL_PROMPT"}
    assert not [k for k in env if k.startswith("SPOTIFY_")]
    assert "REDIS_URL" not in env and "PARATROOPER_REDIS_URL" not in env


def test_run_job_closes_the_secret_files_to_the_file_tools(tmp_path, monkeypatch):
    """Both halves of the rule have to reach the session: the CLI's own refusal
    of the two roots, and the guard registered for the three tools that open
    files without a command line. With only the Bash matcher, as before, a Read
    of /proc/1/environ was an ordinary file read."""
    import paratrooper.agent.worker as worker_mod

    captured: dict = {}

    def fake_build_tool_server(ctx):
        return {"name": "paratrooper"}, []

    async def fake_query(*, prompt, options):
        captured["options"] = options
        if False:
            yield

    monkeypatch.setattr(worker_mod, "configure_auth", lambda mode: "api")
    monkeypatch.setattr(worker_mod, "build_tool_server", fake_build_tool_server)
    monkeypatch.setattr(worker_mod, "run_session", fake_query)

    job = worker_mod.Job(job_id="j7", thread_id="t1", text="read the pin file")
    assert asyncio.run(worker_mod.run_job(job, config=_tool_cfg(tmp_path))).status == "done"

    options = captured["options"]
    assert options.disallowed_tools == ["Read(//proc/**)", "Read(//etc/secrets/**)"]
    matchers = options.hooks["PreToolUse"]
    assert [m.matcher for m in matchers] == ["Bash", "Read", "Glob", "Grep"]
    # registered is not the same as working: each file matcher must really deny
    realistic = {
        "Read": {"file_path": "/proc/1/environ"},
        "Glob": {"pattern": "/proc/**"},
        "Grep": {"pattern": "TOKEN", "path": "/proc"},
    }
    for matcher in matchers[1:]:
        deny = _call_file_hook(matcher.hooks[0], matcher.matcher, realistic[matcher.matcher])
        assert deny["hookSpecificOutput"]["permissionDecision"] == "deny", matcher.matcher


# --- the plain session: two web tools, photos in the message, nothing else ----


def _plain_photo(path: Path, size=(64, 48), colour=(30, 90, 160), mode="RGB") -> Path:
    """A throwaway photo on disk, the way a materialized attachment arrives."""
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new(mode, size, colour if mode == "RGB" else (*colour, 0)).save(path)
    return path


def _plain_run(monkeypatch, cfg, job, *, spotify=None):
    """Run one plain job against a fake session and hand back what it declared.

    Records the assembled options and the streamed user message, and fails the
    test if the plain path reaches for the GitHub App, an installation token, a
    checkout refresh or the pinboard tool server."""
    import paratrooper.agent.worker as worker_mod

    captured: dict = {"events": []}

    async def fake_query(*, prompt, options):
        captured["options"] = options
        captured["messages"] = [m async for m in prompt] if not isinstance(prompt, str) else prompt
        if False:
            yield

    def _forbidden(name):
        def boom(*args, **kwargs):
            raise AssertionError(f"a plain job reached for {name}")

        return boom

    monkeypatch.setattr(worker_mod, "configure_auth", lambda mode: "api")
    monkeypatch.setattr(worker_mod, "run_session", fake_query)
    monkeypatch.setattr(worker_mod, "installation_token", _forbidden("installation_token"))
    monkeypatch.setattr(worker_mod, "build_tool_server", _forbidden("build_tool_server"))
    monkeypatch.setattr(worker_mod, "_refresh_checkout", _forbidden("_refresh_checkout"))
    monkeypatch.setattr(worker_mod, "SiteRepo", _forbidden("SiteRepo"))
    monkeypatch.setattr(worker_mod, "spotify_credentials", lambda: spotify or _no_spotify())

    captured["result"] = asyncio.run(
        worker_mod.run_job(job, config=cfg, on_event=captured["events"].append)
    )
    return captured


def _no_spotify():
    raise ConfigError("Spotify is not configured")


def test_the_plain_session_declares_exactly_the_two_web_tools(tmp_path, monkeypatch):
    """The whole tool posture of a plain deployment, in one assertion set: the
    base set is the two web built-ins, the shell and the file tools are refused
    by name as well as absent, no hook is registered because there is nothing for
    one to guard, and the session still answers permission questions from its own
    list."""
    from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny

    import paratrooper.agent.worker as worker_mod

    cfg = plain_config(tmp_path)
    job = worker_mod.Job(job_id="p1", thread_id="t1", text="what is the weather like")
    run = _plain_run(monkeypatch, cfg, job)
    options = run["options"]

    assert options.tools == ["WebSearch", "WebFetch"]
    assert options.allowed_tools == ["WebSearch", "WebFetch"]  # no Spotify configured
    assert options.disallowed_tools == [
        "Bash", "Read", "Write", "Edit", "MultiEdit", "NotebookEdit", "Glob", "Grep", "Task",
    ]
    assert not options.hooks  # no shell, no file tool: nothing to fence
    assert options.mcp_servers == {}
    assert options.model == cfg.model
    assert options.permission_mode == "dontAsk"
    assert options.include_partial_messages is True
    assert options.max_buffer_size == 10 * 1024 * 1024
    # the session sits in its own inbox, never in a repository, and the folder
    # exists because the CLI is started with it as its working directory
    assert options.cwd == str(cfg.require_inbox())
    assert cfg.require_inbox().is_dir()
    # and the gate answers from that same list: the two run, everything else is
    # refused with a sentence about THIS deployment
    gate = options.can_use_tool
    for named in options.allowed_tools:
        assert isinstance(asyncio.run(gate(named, {}, None)), PermissionResultAllow), named
    for stranger in ("Bash", "Read", "Write", "Task", "mcp__paratrooper__place_pin"):
        deny = asyncio.run(gate(stranger, {}, None))
        assert isinstance(deny, PermissionResultDeny), stranger
        assert stranger in deny.message
        assert "pinboard" not in deny.message  # it is not that deployment
        assert "web search" in deny.message
    assert run["result"].status == "done"


def test_the_plain_session_keeps_claude_auth_and_no_worker_secret(tmp_path, monkeypatch):
    """``env`` is an override merged over the inherited environment, so the CLI
    still finds Claude's own credential, which it needs. What must not be there
    is everything the boot already took out of ``os.environ``: the App trio, the
    Spotify pair and the queue address."""
    import paratrooper.agent.worker as worker_mod

    job = worker_mod.Job(job_id="p2", thread_id="t1", text="hello")
    run = _plain_run(monkeypatch, plain_config(tmp_path), job)
    env = run["options"].env

    assert set(env) == {"CLAUDE_CODE_SUBPROCESS_ENV_SCRUB", "GIT_TERMINAL_PROMPT"}
    assert not [k for k in env if k.startswith(("SPOTIFY_", "PARATROOPER_GITHUB"))]
    assert "REDIS_URL" not in env
    # nothing here removes or replaces the inherited environment: the SDK merges
    # this dict on top of it, which is why the boot is where secrets are removed
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in env and "ANTHROPIC_API_KEY" not in env


@pytest.mark.parametrize("isolation,expected", [(False, "0"), (True, "1")])
def test_the_plain_session_writes_the_shared_isolation_switch(
    tmp_path, monkeypatch, isolation, expected
):
    """The same deployer setting, on the newcomer's deployment too, written
    explicitly either way. Nothing rewrites an explicit opt-in back to off."""
    import paratrooper.agent.worker as worker_mod

    cfg = dataclasses.replace(plain_config(tmp_path), shell_isolation=isolation)
    job = worker_mod.Job(job_id="p3", thread_id="t1", text="hello")
    run = _plain_run(monkeypatch, cfg, job)
    assert run["options"].env[worker_mod.SCRUB_VAR] == expected


def test_the_plain_session_registers_spotify_only_when_it_is_configured(tmp_path, monkeypatch):
    """The one custom tool a plain session can have. With credentials it is
    registered, named in the allowed list and mentioned in the prompt; without
    them there is no server at all rather than a server with nothing on it."""
    import paratrooper.agent.worker as worker_mod
    from paratrooper.agent import prompt as prompt_module

    cfg = plain_config(tmp_path)
    job = worker_mod.Job(job_id="p4", thread_id="t1", text="play me something")

    without = _plain_run(monkeypatch, cfg, job)
    assert without["options"].mcp_servers == {}
    assert "resolve_spotify" not in "".join(without["options"].allowed_tools)
    assert without["options"].system_prompt == prompt_module.PLAIN_SYSTEM_PROMPT

    with_creds = _plain_run(monkeypatch, cfg, job, spotify=("id", "secret"))
    assert set(with_creds["options"].mcp_servers) == {"paratrooper"}
    assert with_creds["options"].allowed_tools == [
        "WebSearch", "WebFetch", "mcp__paratrooper__resolve_spotify",
    ]
    assert with_creds["options"].system_prompt == prompt_module.plain_system_prompt(spotify=True)
    # the prompt and the tool come from the one fact, so the agent is never told
    # about a tool the session did not declare
    assert "resolve_spotify" in with_creds["options"].system_prompt


def test_the_plain_tool_server_builds_no_pinboard_state():
    """Plain construction is separate construction. The pinboard handlers need a
    site root, a changelog and three stage folders; building them on a profile
    that has none would be a dispatch bug wearing an AttributeError."""
    from paratrooper.agent.tools import build_plain_tool_server

    server, names = build_plain_tool_server(None)
    assert server is None and names == []

    server, names = build_plain_tool_server(("id", "secret"))
    assert server is not None
    assert names == ["mcp__paratrooper__resolve_spotify"]


def test_a_plain_turn_sends_the_photos_first_then_one_text_block(tmp_path, monkeypatch):
    """One user message: every image block, then exactly one text block carrying
    the message and the recent thread. No inbox key line: on plain the photo is
    in the message, so a key would name a file this session cannot open."""
    import paratrooper.agent.worker as worker_mod

    cfg = plain_config(tmp_path)
    inbox = cfg.require_inbox()
    _plain_photo(inbox / "one.jpg")
    _plain_photo(inbox / "two.png", mode="RGBA")

    job = worker_mod.Job(
        job_id="p5", thread_id="t1", text="what are these",
        attachments=["one.jpg", "two.png"],
        context=["you: earlier message", "paratrooper: earlier reply"],
    )
    run = _plain_run(monkeypatch, cfg, job)

    assert len(run["messages"]) == 1  # one message, one reply
    message = run["messages"][0]
    assert message["type"] == "user" and message["message"]["role"] == "user"
    content = message["message"]["content"]
    assert [part["type"] for part in content] == ["image", "image", "text"]
    assert [part["source"]["media_type"] for part in content[:2]] == ["image/jpeg", "image/png"]
    for part in content[:2]:
        assert part["source"]["type"] == "base64"
        base64.b64decode(part["source"]["data"], validate=True)  # real base64, not a path
    text = content[-1]["text"]
    assert text.startswith("what are these")
    assert "[recent thread]" in text and "earlier reply" in text
    assert "one.jpg" not in text and "inbox" not in text.lower()


def test_a_plain_turn_with_no_photo_is_one_text_block(tmp_path, monkeypatch):
    import paratrooper.agent.worker as worker_mod

    job = worker_mod.Job(job_id="p6", thread_id="t1", text="just talking")
    run = _plain_run(monkeypatch, plain_config(tmp_path), job)
    content = run["messages"][0]["message"]["content"]
    assert [part["type"] for part in content] == ["text"]
    assert content[0]["text"] == "just talking"


def test_vision_preprocessing_caps_the_long_edge_and_keeps_transparency(tmp_path):
    """The bounds of the plain image pipeline, on real pixels: EXIF baked in
    first, the long edge capped, never upscaled, alpha kept as PNG."""
    from paratrooper.agent.images import VISION_MAX_DIM, for_vision

    big = tmp_path / "big.jpg"
    Image.new("RGB", (4000, 2000), (120, 40, 80)).save(big)
    shot = for_vision(big)
    assert max(shot.width, shot.height) == VISION_MAX_DIM
    assert shot.width / shot.height == pytest.approx(2.0, abs=0.01)
    assert shot.media_type == "image/jpeg"

    small = tmp_path / "small.jpg"
    Image.new("RGB", (200, 100), (10, 10, 10)).save(small)
    kept = for_vision(small)
    assert (kept.width, kept.height) == (200, 100)  # never upscaled

    cutout = tmp_path / "cutout.png"
    Image.new("RGBA", (300, 300), (0, 0, 0, 0)).save(cutout)
    assert for_vision(cutout).media_type == "image/png"

    # EXIF orientation is baked into the pixels, so what the agent sees is what
    # the person saw: a sideways 6 means the long edge swaps
    sideways = tmp_path / "sideways.jpg"
    exif = Image.Exif()
    exif[274] = 6  # Orientation: rotate 90
    Image.new("RGB", (400, 200), (5, 5, 5)).save(sideways, exif=exif)
    turned = for_vision(sideways)
    assert (turned.width, turned.height) == (200, 400)


def test_vision_preprocessing_stays_inside_its_encoded_budget(tmp_path):
    """The ceiling is measured on the base64 text, because that is what crosses
    the session's stdin inside one JSON line."""
    from paratrooper.agent.images import for_vision

    noisy = tmp_path / "noisy.png"
    rng = np.random.default_rng(7)
    Image.fromarray(rng.integers(0, 255, (2000, 2000, 3), dtype=np.uint8)).save(noisy)

    generous = for_vision(noisy)
    assert len(generous.data) <= 3 * 1024 * 1024

    tight = for_vision(noisy, max_base64=120_000)
    assert len(tight.data) <= 120_000
    assert max(tight.width, tight.height) < max(generous.width, generous.height)


def test_a_plain_turn_shares_one_image_budget_between_its_photos(tmp_path, monkeypatch):
    """The turn's input budget is divided rather than paid per photo."""
    import paratrooper.agent.worker as worker_mod

    cfg = plain_config(tmp_path)
    inbox = cfg.require_inbox()
    inbox.mkdir(parents=True, exist_ok=True)
    rng = np.random.default_rng(11)
    keys = []
    for n in range(4):
        key = f"noise{n}.png"
        Image.fromarray(rng.integers(0, 255, (1800, 1800, 3), dtype=np.uint8)).save(inbox / key)
        keys.append(key)

    job = worker_mod.Job(job_id="p7", thread_id="t1", text="look", attachments=keys)
    run = _plain_run(monkeypatch, cfg, job)
    blocks = [p for p in run["messages"][0]["message"]["content"] if p["type"] == "image"]
    assert len(blocks) == 4
    total = sum(len(p["source"]["data"]) for p in blocks)
    assert total <= worker_mod.PLAIN_VISION_BASE64_BUDGET


@pytest.mark.parametrize("mode", ["RGB", "RGBA"])
def test_vision_refuses_oversized_photos_at_the_dimension_floor(tmp_path, mode):
    from paratrooper.agent.images import VisionBudgetError, for_vision

    channels = 4 if mode == "RGBA" else 3
    pixels = np.random.default_rng(17).integers(
        0, 256, (256, 256, channels), dtype=np.uint8,
    )
    photo = tmp_path / "noise.png"
    Image.fromarray(pixels).save(photo)
    with pytest.raises(VisionBudgetError):
        for_vision(photo, max_base64=1024)


def test_a_plain_turn_refuses_a_photo_batch_that_exceeds_its_budget(tmp_path, monkeypatch):
    import paratrooper.agent.worker as worker_mod

    cfg = plain_config(tmp_path)
    keys = [f"photo{n}.jpg" for n in range(4)]
    for key in keys:
        _plain_photo(cfg.require_inbox() / key)
    monkeypatch.setattr(worker_mod, "PLAIN_VISION_BASE64_BUDGET", 1000)
    job = worker_mod.Job(job_id="large-batch", thread_id="t1", text="look", attachments=keys)
    run = _plain_run(monkeypatch, cfg, job)

    assert run["result"].status == "error"
    assert "options" not in run
    assert "fewer or smaller photos" in run["result"].error
    assert [event["kind"] for event in run["events"]] == ["error"]


def test_a_photo_that_cannot_be_read_fails_the_job_in_the_persons_words(tmp_path, monkeypatch):
    """A broken attachment is the person's photo. They hear one plain sentence,
    the log keeps the real cause, and the session is never started."""
    import paratrooper.agent.worker as worker_mod

    cfg = plain_config(tmp_path)
    inbox = cfg.require_inbox()
    inbox.mkdir(parents=True, exist_ok=True)
    (inbox / "broken.jpg").write_bytes(b"this is not a photo")

    job = worker_mod.Job(job_id="p8", thread_id="t1", text="what is this",
                         attachments=["broken.jpg"])
    run = _plain_run(monkeypatch, cfg, job)

    assert run["result"].status == "error"
    assert "options" not in run  # the turn never started
    message = run["result"].error
    assert "photo" in message and "again" in message
    for leak in ("Traceback", "PIL", "UnidentifiedImageError", str(inbox)):
        assert leak not in message
    assert [e["kind"] for e in run["events"]] == ["error"]


def test_a_plain_job_reports_one_reply_and_no_pinboard_artifact(tmp_path, monkeypatch):
    """A plain job is one reply. There is no branch, no pull request and no board
    preview on this profile, so the result carries none and the events are the
    two the phone already understands."""
    from claude_agent_sdk import ResultMessage, StreamEvent

    import paratrooper.agent.worker as worker_mod

    captured: dict = {"events": []}

    async def fake_query(*, prompt, options):
        # the real message types, so the worker's own isinstance dispatch runs
        async for _ in prompt:
            pass
        yield StreamEvent(
            uuid="u1", session_id="s", parent_tool_use_id=None,
            event={"type": "content_block_delta", "delta": {"type": "text_delta"}},
        )
        yield ResultMessage(
            subtype="success", duration_ms=1, duration_api_ms=1, is_error=False,
            num_turns=1, session_id="s", result="sunny and cold",
        )

    monkeypatch.setattr(worker_mod, "configure_auth", lambda mode: "api")
    monkeypatch.setattr(worker_mod, "run_session", fake_query)

    job = worker_mod.Job(job_id="p9", thread_id="t1", text="weather?")
    result = asyncio.run(
        worker_mod.run_job(job, config=plain_config(tmp_path),
                           on_event=captured["events"].append)
    )
    assert result.status == "done" and result.result_text == "sunny and cold"
    assert result.branch is None and result.pr is None and result.screenshot is None
    assert [e["kind"] for e in captured["events"]] == ["typing", "done"]
    assert captured["events"][-1]["payload"] == "sunny and cold"


@pytest.mark.parametrize("result_text", ["Service temporarily unavailable", None])
def test_a_plain_job_reports_an_sdk_error_result_as_failure(tmp_path, monkeypatch, result_text):
    from claude_agent_sdk import ResultMessage

    import paratrooper.agent.worker as worker_mod

    async def fake_query(*, prompt, options):
        async for _ in prompt:
            pass
        yield ResultMessage(
            subtype="error_during_execution", duration_ms=1, duration_api_ms=1,
            is_error=True, num_turns=1, session_id="s", result=result_text,
        )

    monkeypatch.setattr(worker_mod, "configure_auth", lambda mode: "api")
    monkeypatch.setattr(worker_mod, "run_session", fake_query)
    events = []
    result = asyncio.run(worker_mod.run_job(
        worker_mod.Job(job_id="sdk-error", thread_id="t1", text="hello"),
        config=plain_config(tmp_path), on_event=events.append,
    ))
    assert result.status == "error"
    assert result.error == (result_text or "I couldn't finish that reply. Please try again.")
    assert [event["kind"] for event in events] == ["error"]
    assert events[0]["payload"] == result.error


@pytest.mark.parametrize("with_spotify", [False, True])
def test_importing_the_worker_needs_no_jwt_and_no_browser(with_spotify):
    """The plain runtime must not enter either optional pinboard import path.

    PyJWT remains an installed SDK dependency, but both modules are made
    unimportable here. Importing and executing a plain turn still succeeds.
    """
    script = (
        f"with_spotify = {with_spotify!r}\n"
        "import builtins, sys\n"
        "real = builtins.__import__\n"
        "blocked = ('jwt', 'playwright')\n"
        "def guard(name, *a, **k):\n"
        "    if name.split('.')[0] in blocked:\n"
        "        raise ImportError('blocked for this test: ' + name)\n"
        "    return real(name, *a, **k)\n"
        "builtins.__import__ = guard\n"
        "import paratrooper.agent.worker as w\n"
        "import paratrooper.web.worker_runner as r\n"
        "assert w.PLAIN_TOOLS == ['WebSearch', 'WebFetch']\n"
        "assert r.Worker is not None\n"
        "import asyncio, dataclasses, tempfile\n"
        "from pathlib import Path\n"
        "from claude_agent_sdk import ResultMessage\n"
        "from paratrooper.agent.config import validate_config, ConfigError\n"
        "config = validate_config({\n"
        "    'schema': 1, 'profile': 'plain', 'model': 'test-model',\n"
        "    'notifications': {'reply': 'Reply', 'error': 'Error'},\n"
        "    'uploads': {'ttl_hours': 1},\n"
        "})\n"
        "def no_spotify():\n"
        "    raise ConfigError('not configured')\n"
        "def forbidden(*a, **k):\n"
        "    raise AssertionError('plain turn entered a pinboard path')\n"
        "w.configure_auth = lambda mode: 'api'\n"
        "w.spotify_credentials = (lambda: ('id', 'secret')) if with_spotify else no_spotify\n"
        "for name in ('installation_token', 'build_tool_server',\n"
        "             '_refresh_checkout', 'SiteRepo'):\n"
        "    setattr(w, name, forbidden)\n"
        "async def fake_session(*, prompt, options):\n"
        "    messages = [message async for message in prompt]\n"
        "    assert len(messages) == 1\n"
        "    assert messages[0]['message']['content'] == [{'type': 'text', 'text': 'hello'}]\n"
        "    expected = ['WebSearch', 'WebFetch']\n"
        "    if with_spotify: expected.append('mcp__paratrooper__resolve_spotify')\n"
        "    assert options.allowed_tools == expected\n"
        "    assert bool(options.mcp_servers) == with_spotify\n"
        "    yield ResultMessage(subtype='success', duration_ms=1, duration_api_ms=1,\n"
        "                        is_error=False, num_turns=1, session_id='fake', result='reply')\n"
        "w.run_session = fake_session\n"
        "with tempfile.TemporaryDirectory() as scratch:\n"
        "    config = dataclasses.replace(config, inbox=Path(scratch) / 'inbox')\n"
        "    events = []\n"
        "    result = asyncio.run(w.run_job(w.Job(job_id='j', thread_id='t', text='hello'),\n"
        "                                   config=config, on_event=events.append))\n"
        "    assert result.status == 'done' and result.result_text == 'reply'\n"
        "    assert [event['kind'] for event in events] == ['done']\n"
        "print('ok')\n"
    )
    root = Path(__file__).resolve().parents[1]
    env = {**os.environ, "PYTHONPATH": str(root / "src")}
    done = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, env=env, cwd=root,
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip().endswith("ok")


# --- the session's control stream, and who answers the CLI -------------------
#
# Everything the hardening added to the session — the four PreToolUse guards,
# the in-process tool server, the permission mode — is carried by ONE channel:
# the CLI asks back down its own stdin and the session answers. The turn that
# reported "my shell is down" is what a session that cannot answer looks like:
# the CLI raises "Stream closed" on the hook callbacks (so the fence silently
# stops running) and refuses every tool call it has to ask about with "Tool
# permission request failed". These pin both halves: the stream stays open for
# the whole turn, and there is something on this end to answer with.


def _stream_tools():
    """A session's tool list in the shape run_job builds it: the in-process
    tools plus the built-ins."""
    import paratrooper.agent.worker as worker_mod

    return ["mcp__paratrooper__place_pin", *worker_mod.BUILTIN_TOOLS]


def test_the_permission_gate_answers_only_from_the_sessions_own_list():
    """The gate is the session's own allowed_tools list read back as an answer.
    A name on it runs, a name off it is refused with a reason. There is no
    branch that says yes to something unnamed: when the CLI is in the asking
    mode, 'answer the question' must never turn into 'approve the request'."""
    from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny

    import paratrooper.agent.worker as worker_mod

    gate = worker_mod.make_tool_gate(_stream_tools())

    for name in _stream_tools():
        allowed = asyncio.run(gate(name, {}, None))
        assert isinstance(allowed, PermissionResultAllow), name

    for stranger in ("WebFetch", "WebSearch", "Task", "mcp__elsewhere__push", "NotebookEdit"):
        deny = asyncio.run(gate(stranger, {}, None))
        assert isinstance(deny, PermissionResultDeny), stranger
        assert stranger in deny.message  # the agent is told what was refused


def test_run_job_hands_the_session_a_way_to_answer_a_permission_question(tmp_path, monkeypatch):
    """The CLI can put the session in `default`, the mode that ASKS — the scrub
    switch used to reset it there — and it asks over the control stream. Without
    a callback the SDK answers that question with an error and the CLI turns the
    error into a denial, which is every shell and file command failing in a row.
    So the session must carry one whatever mode is in force, and it must be the
    same list it declares."""
    from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny

    import paratrooper.agent.worker as worker_mod

    captured: dict = {}

    def fake_build_tool_server(ctx):
        return {"name": "paratrooper"}, ["mcp__paratrooper__place_pin"]

    async def fake_query(*, prompt, options):
        captured["options"] = options
        if False:
            yield

    monkeypatch.setattr(worker_mod, "installation_token", _no_app_configured)
    monkeypatch.setattr(worker_mod, "configure_auth", lambda mode: "api")
    monkeypatch.setattr(worker_mod, "build_tool_server", fake_build_tool_server)
    monkeypatch.setattr(worker_mod, "run_session", fake_query)

    job = worker_mod.Job(job_id="j10", thread_id="t1", text="add the pin")
    assert asyncio.run(worker_mod.run_job(job, config=_tool_cfg(tmp_path))).status == "done"

    options = captured["options"]
    gate = options.can_use_tool
    assert gate is not None, "nothing would answer the CLI's permission questions"
    # what it answers is exactly what the session declared, nothing wider
    assert options.allowed_tools == ["mcp__paratrooper__place_pin"] + worker_mod.BUILTIN_TOOLS
    for named in options.allowed_tools:
        assert isinstance(asyncio.run(gate(named, {}, None)), PermissionResultAllow), named
    assert isinstance(asyncio.run(gate("WebFetch", {"url": "x"}, None)), PermissionResultDeny)


class _ScriptedCLI:
    """A stand-in for the Claude Code CLI that speaks its half of the control
    protocol: it answers `initialize`, then — the way the real CLI does before
    it runs a Bash command — asks this session for the PreToolUse decision, and
    only reports the turn's result once it has the answer.

    It records whether its input stream was still open at the moment it asked.
    That is the whole bug: the one-shot ``query()`` path closes the session's
    stdin at the first result, and the CLI's own `sendRequest` then throws
    "Stream closed" instead of asking, so the guard never runs and the tool call
    is refused."""

    def __init__(self):
        import anyio

        self.to_sdk, self._rx = anyio.create_memory_object_stream(64)
        self.input_ended = False
        self.open_when_asked: bool | None = None
        self.hook_answer: dict | None = None
        self.closed = False

    async def connect(self) -> None:
        return None

    def is_ready(self) -> bool:
        return not self.closed

    async def end_input(self) -> None:
        self.input_ended = True

    async def close(self) -> None:
        self.closed = True
        self.input_ended = True
        self.to_sdk.close()

    async def write(self, data: str) -> None:
        for line in data.splitlines():
            if not line.strip():
                continue
            msg = json.loads(line)
            if msg.get("type") == "control_request":
                # the session's initialize handshake
                await self.to_sdk.send({
                    "type": "control_response",
                    "response": {"subtype": "success", "request_id": msg["request_id"],
                                 "response": {}},
                })
            elif msg.get("type") == "control_response":
                # our own hook question, answered
                self.hook_answer = msg["response"].get("response")
                await self.to_sdk.send({
                    "type": "result", "subtype": "success", "duration_ms": 1,
                    "duration_api_ms": 1, "is_error": False, "num_turns": 1,
                    "session_id": "s", "result": "done", "total_cost_usd": 0.0,
                })
            elif msg.get("type") == "user":
                await self.to_sdk.send({
                    "type": "assistant", "session_id": "s", "parent_tool_use_id": None,
                    "message": {"role": "assistant", "model": "m",
                                "content": [{"type": "text", "text": "working"}]},
                })
                self.open_when_asked = not self.input_ended
                await self.to_sdk.send({
                    "type": "control_request", "request_id": "cli_1",
                    "request": {"subtype": "hook_callback", "callback_id": "hook_0",
                                "tool_use_id": "toolu_1",
                                "input": {"tool_name": "Bash",
                                          "tool_input": {"command": "git push origin main"}}},
                })

    async def _iter(self):
        async for msg in self._rx:
            yield msg

    def read_messages(self):
        return self._iter()


def test_the_turn_runs_on_a_control_stream_that_stays_open(monkeypatch):
    """Drive a real session against a stand-in CLI. The guard's decision has to
    reach the CLI while the turn is running — a refusal that never arrives is a
    fence that is not there — and the stream is closed only on the way out."""
    from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient, HookMatcher

    import paratrooper.agent.worker as worker_mod
    from paratrooper.agent.hooks import make_main_guard_hook

    cli = _ScriptedCLI()
    monkeypatch.setattr(
        worker_mod, "ClaudeSDKClient",
        lambda options: ClaudeSDKClient(options=options, transport=cli),
    )

    guard = make_main_guard_hook("main", branch_prefix="paratrooper")
    options = ClaudeAgentOptions(
        allowed_tools=["Bash"],
        can_use_tool=worker_mod.make_tool_gate(["Bash"]),
        hooks={"PreToolUse": [HookMatcher(matcher="Bash", hooks=[guard])]},
    )

    async def drive():
        return [m async for m in worker_mod.run_session(prompt="add a song", options=options)]

    messages = asyncio.run(drive())

    assert cli.open_when_asked is True, "the session's stdin was closed mid-turn"
    assert cli.hook_answer is not None, "the guard's decision never reached the CLI"
    decision = cli.hook_answer["hookSpecificOutput"]
    assert decision["permissionDecision"] == "deny"  # `git push` is fenced, as ever
    assert any(type(m).__name__ == "ResultMessage" for m in messages)
    assert cli.input_ended and cli.closed  # and the stream is closed on the way out


# --- the worker image's shape (checklist 3.1) --------------------------------


def test_worker_image_shape():
    """The whole image in one reading. Every line pinned here was paid for on
    the platform rather than reasoned out, and each one silently undoes a
    different piece of this plan if it is dropped in a later edit:

    * ``USER app`` is the entire privilege change. Without it the worker, the
      agent's shells, the site build and the browser are all root again.
    * the browsers live at a shared readable path instead of root's cache, or
      the account below cannot open the one binary it must.
    * ``~/.ssh`` at 0700 owned by that account is what Render's SSH wants, and
      the unlock line is the other half of the same admission: ``useradd``
      leaves the account marked locked and Render refuses a locked account, so
      the session closes the instant it opens. ``usermod -p '*'`` clears the
      lock while matching no password. ``passwd -u`` is the wrong form and
      fails the build.
    * the entrypoint wrapper is what keeps the worker-only secrets out of the
      launch record; a plain ``CMD`` would put them all back.
    * bubblewrap is what the CLI's env scrub needs on Linux to start, and its
      absence is a worker where every message fails; socat is what the same
      scrub's sandbox needs to initialize on the first shell command, and its
      absence is an agent with no shell. Both stay although the switch is off:
      each was found from an outage, and dropping them makes turning it on cost
      a third one.
    * ``gh`` stays gone: the shell holds no GitHub credential any more.
    """
    dockerfile = (Path(__file__).resolve().parents[1] / "Dockerfile.worker").read_text()
    # the negative checks read this instead: the file's comments name the two
    # things that must not be run, and saying why is the point of writing them
    built = "\n".join(
        line for line in dockerfile.splitlines() if not line.lstrip().startswith("#")
    )

    assert re.search(r"^USER app$", built, re.M)

    assert "ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright" in dockerfile
    assert "chmod -R a+rX /ms-playwright" in dockerfile  # readable by the account below

    assert "/home/app/.ssh" in dockerfile
    assert "chmod 0700 /home/app/.ssh" in dockerfile
    assert "usermod -p '*' app" in built
    assert "passwd -u" not in built  # fails the build; see the docstring

    assert "COPY docker/worker-entrypoint.sh /usr/local/bin/worker-entrypoint" in built
    assert 'ENTRYPOINT ["worker-entrypoint"]' in built
    assert "CMD [" not in built

    assert re.search(r"apt-get install[^\n]*\bbubblewrap\b", built)
    assert re.search(r"apt-get install[^\n]*\bsocat\b", built)

    assert "cli.github.com" not in built
    assert "githubcli-archive-keyring" not in built
    assert not re.search(r"apt-get install[^\n]*\bgh\b", built)

    # and the browser keeps its own sandbox: nothing in the image turns it off
    assert "--no-sandbox" not in built


def test_is_text_delta_classifier():
    """Typing dots must fire only on message-text streaming, not tool/thinking
    deltas."""
    from paratrooper.agent.worker import _is_text_delta

    text = {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "h"}}
    tool = {"type": "content_block_delta", "delta": {"type": "input_json_delta"}}
    assert _is_text_delta(text)
    assert not _is_text_delta(tool)
    assert not _is_text_delta({"type": "content_block_delta", "delta": {"type": "thinking_delta"}})
    assert not _is_text_delta({"type": "content_block_start"})
    assert not _is_text_delta({})
