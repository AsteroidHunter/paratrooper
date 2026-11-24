#!/usr/bin/env bash
# End-to-end offline tests for install.sh.
#
# Runs the real installer with uv, the Render CLI and Claude Code mocked on PATH,
# an isolated venv built with the fake uv from the packet's vendored dependencies
# (no network), the real paratrooper from source/src, the Render network mocked
# at the httpx boundary (mock_render_api via the PARATROOPER_PROVISION_MOCK seam),
# and the uv/CLI download boundaries mocked with installer hooks. No socket, no
# account, no real service, no real download.
#
# Flow: step 0 Python (uv), step 1 Render, step 2 Claude Code, step 3 idle
# sleeping, step 4 app password, then the unnumbered "Preparing your deployment"
# and "Provisioning on Render" sections.
#
# Exercised: the interactions and input order; step 0 building with uv present
# and with uv obtained through the hook after consent, declining or reaching EOF
# before uv installation, and a uv obtain failure stopping before any cloud
# creation; step 1 offering to install a missing Render CLI, with y
# (obtained through the hook or a mocked release ZIP) and n (stops before sign
# in, exit 0); step 2 offering to install a
# missing Claude Code, with y (installed, then found) and n (stops before sign
# in, exit 0); optional-key and skipped-key paths; cancellation; EOF at the idle
# choice; a failed Claude sign in and a Claude that hands back no token, both
# stopping with the one sign-in-failure message, setup-token run once, no token
# leaked; a Git-missing start-up stop whose message names no PARATROOPER_INSTALL_*
# variable while those variables still take effect everywhere else; a pre-provision
# validation gate failure stopping the unnumbered section; secret hiding; idempotent
# re-runs; partial-failure resume; create/response-lost password recovery; the
# per-resource and poll-by-poll provisioning progress kept in the install log and
# off the screen; readiness gated on BOTH the web and worker deploys plus the web
# health check, with failed/pending worker cases. Prints PASS/FAIL per scenario and
# exits non-zero if any fail.
set -u

VERIFY="$(cd "$(dirname "$0")" && pwd)"
SRC="$(cd "$VERIFY/../.." && pwd)"
DEPS="${PARATROOPER_INSTALL_TEST_DEPS:?point to an existing offline dependency directory}"
# The tree whose install.sh a run executes. The shared source by default; the
# config and git scenarios at the end run copies of it, so the shared one is
# never touched by them.
INSTALL_DIR="$SRC"

if [ ! -d "$DEPS" ]; then
	echo "MISSING $DEPS (offline dependencies). Cannot run the e2e tests." >&2
	exit 3
fi
chmod +x "$VERIFY"/bin/* 2>/dev/null || true

REAL_PYTHON3="$(python3 -c 'import sys; print(sys._base_executable)')" # before PATH is curated
PROVISION_KEY="rnd_provisioning_key_E2E_AAAA"
IDLE_KEY="rnd_idle_key_E2E_ZZZZ"
# Real tokens are about 108 characters, so the real screen wraps them at 80
# columns. This fake one has the real shape and length.
CLAUDE_TOKEN="sk-ant-oat01-E2EfakeClaudeToken_0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVW-xyzE2EAA"
OTHER_TOKEN="sk-ant-oat01-E2EotherToken_9876543210zyxwvutsrqponmlkjihgfedcbaZYXWVUTSRQPONMLKJIHGFEDCBA-otherAA"
APP_PASSWORD="fake violet lantern orchard comet 7!"
NEW_INPUT="yyn$APP_PASSWORD
$APP_PASSWORD"
WORKSPACE="tea-e2eworkspace000000001"
REPO_URL="https://github.com/example/paratrooper.git"

# One isolated venv, built by the first run from the vendored deps and reused by
# the rest (except the build scenarios below, which get their own fresh venv).
SHARED_VENV="$(mktemp -d -t ptp-venv.XXXXXX)"

# Installer hooks that stand in for the real download/install boundary. uv is the
# runtime boundary now: the uv hook drops the fake uv where install.sh expects
# the obtained binary; the fake uv then builds the venv with the python3 on PATH.
# The claude hook mimics the native installer, which places claude under
# ~/.local/bin. All are offline; none touch the network or a real installer.
HOOKS="$(mktemp -d -t ptp-hooks.XXXXXX)"
cat > "$HOOKS/uv_installer.sh" <<EOF
#!/usr/bin/env bash
: > "\$HOME/uv-installer-called"
cp "$VERIFY/bin/uv" "\$1"
EOF
cat > "$HOOKS/render_installer.sh" <<EOF
#!/usr/bin/env bash
cp "$VERIFY/bin/render" "\$1"
EOF
cat > "$HOOKS/claude_installer.sh" <<EOF
#!/usr/bin/env bash
mkdir -p "\$HOME/.local/bin"
cp "$VERIFY/bin/claude" "\$HOME/.local/bin/claude"
chmod +x "\$HOME/.local/bin/claude"
EOF
cat > "$HOOKS/fail_installer.sh" <<'EOF'
#!/usr/bin/env bash
echo "mock: obtaining the tool failed" >&2
exit 1
EOF
chmod +x "$HOOKS"/*.sh
python3 - "$VERIFY/bin/render" "$HOOKS/render-release.zip" <<'PY'
import sys
import zipfile
with zipfile.ZipFile(sys.argv[2], "w") as archive:
    archive.write(sys.argv[1], "cli_v2.28.0")
PY
printf 'not a ZIP archive\n' > "$HOOKS/invalid-release.zip"

# A curated bin dir with the tools install.sh needs, optionally excluding one
# or all installable tools, so scenarios can test missing-tool discovery.
make_bin() {  # make_bin <dest> <exclude:python3|render|claude|uv|all_installable|none>
	local dest="$1" exclude="$2" t src
	mkdir -p "$dest"
	for t in bash sh env mktemp mkfifo rm mkdir rmdir chmod cat sleep ps awk tar unzip ln cp mv \
	         sed grep dirname basename stty uname date head tail true false tr sort; do
		src="$(command -v "$t" 2>/dev/null)" && [ -n "$src" ] && ln -sf "$src" "$dest/$t"
	done
	[ "$exclude" = python3 ] || ln -sf "$REAL_PYTHON3" "$dest/python3"
	for t in render claude curl uv; do
		if [ "$exclude" != "$t" ] && { [ "$exclude" != all_installable ] || [ "$t" = curl ]; }; then
			ln -sf "$VERIFY/bin/$t" "$dest/$t"
		fi
	done
}
NOREN_BIN="$(mktemp -d -t ptp-noren.XXXXXX)";   make_bin "$NOREN_BIN" render
NOCLAUDE_BIN="$(mktemp -d -t ptp-nocla.XXXXXX)"; make_bin "$NOCLAUDE_BIN" claude
NOUV_BIN="$(mktemp -d -t ptp-nouv.XXXXXX)";      make_bin "$NOUV_BIN" uv
NOINSTALL_BIN="$(mktemp -d -t ptp-noinstall.XXXXXX)"; make_bin "$NOINSTALL_BIN" all_installable
RENDER_RELEASE_BIN="$(mktemp -d -t ptp-render-release.XXXXXX)"; make_bin "$RENDER_RELEASE_BIN" render
rm "$RENDER_RELEASE_BIN/curl" "$RENDER_RELEASE_BIN/uname"
cat > "$RENDER_RELEASE_BIN/uname" <<'EOF'
#!/usr/bin/env bash
case "$1" in
    -s) printf '%s\n' "${MOCK_RELEASE_OS:-Darwin}" ;;
    -m) printf '%s\n' "${MOCK_RELEASE_ARCH:-arm64}" ;;
    *) /usr/bin/uname "$@" ;;
esac
EOF
cat > "$RENDER_RELEASE_BIN/curl" <<EOF
#!/usr/bin/env bash
if [ "\${2:-}" = https://api.github.com/repos/render-oss/cli/releases/latest ]; then
    [ "\${MOCK_RELEASE_FAIL:-}" = api ] && exit 22
    printf '{"tag_name":"%s"}\n' "\${MOCK_RELEASE_TAG:-v2.28.0}"
    exit 0
fi
if [[ "\${2:-}" == https://github.com/render-oss/cli/releases/download/* ]]; then
    printf '%s\n' "\$2" >> "\$MOCK_STATE_DIR/render_release.calls"
    expected="https://github.com/render-oss/cli/releases/download/v2.28.0/cli_2.28.0_\${MOCK_RELEASE_PLATFORM}_\${MOCK_RELEASE_CPU}.zip"
    [ "\$2" = "\$expected" ] || exit 22
    [ "\${MOCK_RELEASE_FAIL:-}" = download ] && exit 22
    cp "\${MOCK_RELEASE_ARCHIVE:-$HOOKS/render-release.zip}" "\$4"
    exit \$?
fi
exec "$VERIFY/bin/curl" "\$@"
EOF
chmod +x "$RENDER_RELEASE_BIN/uname" "$RENDER_RELEASE_BIN/curl"

FAILURES=0

# make_source <dest> - a scratch copy of the pieces install.sh reads (itself, the
# blueprint, pyproject.toml and the source), with no config of its own.
make_source() {
	mkdir -p "$1"
	cp "$SRC/install.sh" "$SRC/render.yaml" "$SRC/pyproject.toml" "$1/"
	(cd "$SRC" && tar -cf - --exclude '__pycache__' src) | (cd "$1" && tar -xf -)
}

# run <reuse:0|1> <name> <input> [ENV=VAL ...]
run() {
	local reuse="$1" input="$3"; shift 3
	if [ -n "${REUSE_HOME:-}" ]; then
		HOMEDIR="$REUSE_HOME"
	else
		HOMEDIR="$(mktemp -d -t ptp-home.XXXXXX)"
	fi
	LOGFILE="$HOMEDIR/.paratrooper-install.log"
	OUT="$(mktemp -t ptp-out.XXXXXX)"
	if [ "$reuse" != 1 ]; then
		STATE="$(mktemp -d -t ptp-state.XXXXXX)"
	fi
	(
		export HOME="$HOMEDIR"
		export PATH="$VERIFY/bin:$PATH"
		export PYTHONPATH="$VERIFY"                       # only the mock transport module
		export PARATROOPER_INSTALL_OFFLINE_DEPS="$DEPS"   # air-gapped: no pip network
		export PARATROOPER_INSTALL_VENV="$SHARED_VENV"
		export MOCK_STATE_DIR="$STATE"
		export PARATROOPER_INSTALL_TEST_PYTHON="$REAL_PYTHON3"
		export PARATROOPER_PROVISION_MOCK=1
		export RENDER_API_KEY="$PROVISION_KEY"
		export RENDER_WORKSPACE="$WORKSPACE"
		export PARATROOPER_INSTALL_REPO_URL="$REPO_URL"
		export PARATROOPER_INSTALL_BRANCH="main"
		export MOCK_CLAUDE_TOKEN="$CLAUDE_TOKEN"
		export PARATROOPER_INSTALL_POLL_TRIES=3
		export PARATROOPER_INSTALL_POLL_INTERVAL=0
		export PARATROOPER_PROVISION_READY_TRIES=3
		export PARATROOPER_PROVISION_READY_INTERVAL=0
		local kv
		for kv in "$@"; do export "${kv?}"; done
		if [ -n "${MOCK_INITIAL_WORKSPACE:-}" ]; then
			mkdir -p "$HOME/.render"
			printf 'version: 1\nworkspace: %s\nworkspace_name: Saved Workspace\napi:\n  key: mock-cli-token\n' \
				"$MOCK_INITIAL_WORKSPACE" > "$HOME/.render/cli.yaml"
		fi
		printf '%s\n' "$input" | bash ${MOCK_BASH_FLAGS:-} "$INSTALL_DIR/install.sh"
	) >"$OUT" 2>&1
	CODE=$?
    assert_absent "$OUT" "$APP_PASSWORD" "non_disclosure" "app password in output"
    [ ! -f "$LOGFILE" ] || assert_absent "$LOGFILE" "$APP_PASSWORD" "non_disclosure" "app password in log"
}

pass() { printf 'PASS %s\n' "$1"; }
fail() { printf 'FAIL %s: %s\n' "$1" "$2"; FAILURES=$((FAILURES+1)); }
assert_contains() { grep -Fq -- "$2" "$1" || fail "$3" "expected to find: $4"; }
assert_absent()   { ! grep -Fq -- "$2" "$1" || fail "$3" "expected NOT to find: $4"; }

# Layout below "✓ Configuration is valid.": never two blank lines in a row, no
# indented line, and every warning, result, error or question starts its own
# block after a blank line.
assert_layout() {  # assert_layout <output-file> <name>
	local problem
	problem="$(python3 - "$1" <<'PY'
import sys
text = open(sys.argv[1], encoding="utf-8", errors="replace").read()
marker = "✓ Configuration is valid."
if marker not in text:
    print("no configuration check line"); raise SystemExit
lines = text[text.index(marker):].splitlines()
for i, line in enumerate(lines[1:], 1):
    before = lines[i - 1]
    if not line.strip() and not before.strip():
        print(f"two blank lines in a row before line {i + 1}"); break
    if line[:1].isspace() and line.strip():
        print(f"indented line: {line!r}"); break
    if line.startswith(("⚠", "✦", "error:", "Status:", "Continue without")) and before.strip():
        print(f"no blank line before: {line!r}"); break
PY
)"
	[ -z "$problem" ] || fail "$2" "layout: $problem"
}

state_env() {
	python3 - "$1/api_state.json" "$2" "$3" <<'PY'
import json, os, sys
path, name, key = sys.argv[1], sys.argv[2], sys.argv[3]
value = ""
if os.path.exists(path):
    svc = json.load(open(path)).get("services", {}).get(name, {})
    value = svc.get("_envVars", {}).get(key, "")
print(value)
PY
}
state_count() {
	python3 - "$1/api_state.json" "$2" <<'PY'
import json, os, sys
try:
    data = json.load(open(sys.argv[1]))
except Exception:
    print(0); raise SystemExit
print(len(data.get(sys.argv[2], {})))
PY
}
# The last create request's field for one service (branch, repo, ...).
post_field() {  # post_field <state> <service-name> <field>
	python3 - "$1/api_calls.jsonl" "$2" "$3" <<'PY'
import json, os, sys
path, name, field = sys.argv[1], sys.argv[2], sys.argv[3]
value = ""
if os.path.exists(path):
    for line in open(path):
        call = json.loads(line)
        body = call.get("body") or {}
        if call["method"] == "POST" and call["path"] == "/services" and body.get("name") == name:
            value = body.get(field, "")
print(value)
PY
}
writes_in_calls() {
	python3 - "$1/api_calls.jsonl" <<'PY'
import json, os, sys
path, n = sys.argv[1], 0
if os.path.exists(path):
    for line in open(path):
        line = line.strip()
        if line and json.loads(line)["method"] in ("POST", "PUT"):
            n += 1
print(n)
PY
}
read_workspaces() {
	python3 - "$1/api_calls.jsonl" <<'PY'
import json, os, sys
path = sys.argv[1]
owners = set()
if os.path.exists(path):
    for line in open(path):
        call = json.loads(line)
        if call["method"] == "GET" and call["path"] in ("/services", "/key-value"):
            owners.add(call.get("params", {}).get("ownerId", ""))
print(",".join(sorted(owners)))
PY
}
claude_calls() {
	python3 - "$1/claude.calls" <<'PY'
import os, sys
path = sys.argv[1]
print(sum(1 for _ in open(path)) if os.path.exists(path) else 0)
PY
}
# How many token checks the fake claude answered (one line each, no token).
check_calls() {
	python3 - "$1/claude_check.calls" <<'PY'
import os, sys
path = sys.argv[1]
print(sum(1 for _ in open(path)) if os.path.exists(path) else 0)
PY
}
# The isolation every token check must have: only the expected token, as
# CLAUDE_CODE_OAUTH_TOKEN; no other ANTHROPIC_* or CLAUDE* variable; a fresh
# empty config folder that is also the working directory; no token in argv;
# stdin closed.
CHECK_ISOLATED="extra=[] config=fresh-empty cwd_is_config=yes token_in_argv=no stdin=empty nonessential=1"

# --- 1. happy path, idle sleeping off, both deploys live -------------------
run 0 happy_off "$NEW_INPUT"; NAME=happy_off; FB=$FAILURES
[ "$CODE" = 0 ] || fail $NAME "exit $CODE (expected 0)"
assert_contains "$OUT" "Local environment ready." $NAME "environment prepared"
assert_contains "$OUT" "Paratrooper is ready" $NAME "ready banner"
assert_layout "$OUT" $NAME
assert_contains "$OUT" "https://paratrooper-web.onrender.com" $NAME "app URL"
assert_absent "$STATE/render.calls" "render workspace set" $NAME "kept the selected workspace"
assert_contains "$OUT" "Render workspace: Test Workspace ($WORKSPACE)" $NAME "showed the active workspace"
assert_contains "$OUT" "Render workspace confirmed." $NAME "required confirmation"
# The per-resource progress no longer prints on screen; it lands in the install log.
assert_absent "$OUT" "created web paratrooper-web" $NAME "progress chatter on screen"
assert_contains "$LOGFILE" "created web paratrooper-web" $NAME "progress kept in log"
[ "$(state_count "$STATE" services)" = 2 ] || fail $NAME "expected 2 services"
[ "$APP_PASSWORD" = "$(state_env "$STATE" paratrooper-web PARATROOPER_APP_TOKEN)" ] || fail $NAME "selected password != provisioned"
assert_absent "$OUT" "$APP_PASSWORD" $NAME "password in output"
assert_absent "$LOGFILE" "$APP_PASSWORD" $NAME "password in log"
[ -n "$(state_env "$STATE" paratrooper-web VAPID_PUBLIC_KEY)" ] || fail $NAME "no VAPID public key"
[ "$(state_env "$STATE" paratrooper-web VAPID_SUBJECT)" = "https://paratrooper-web.onrender.com" ] || fail $NAME "VAPID subject not the app URL"
# Step 4 is one line now, printed unconditionally (no keys-not-configured variant).
assert_contains "$OUT" "Allow notifications when prompted" $NAME "single step 4"
assert_absent "$OUT" "already configured" $NAME "old keys-configured wording"
assert_absent "$OUT" "were not configured this run" $NAME "keys-not-configured variant"
VAPID_PRIV="$(state_env "$STATE" paratrooper-web VAPID_PRIVATE_KEY)"
assert_absent "$OUT" "$CLAUDE_TOKEN" $NAME "claude token on stdout"
assert_absent "$LOGFILE" "$CLAUDE_TOKEN" $NAME "claude token in log"
assert_absent "$OUT" "$PROVISION_KEY" $NAME "provisioning key on stdout"
assert_absent "$OUT" "$VAPID_PRIV" $NAME "VAPID private key on stdout"
assert_absent "$LOGFILE" "$VAPID_PRIV" $NAME "VAPID private key in log"
[ "$FAILURES" = "$FB" ] && pass $NAME

# --- 1b. fresh login requires a user-selected workspace --------------------
run 0 fresh_workspace "y2
yn$APP_PASSWORD
$APP_PASSWORD" MOCK_WORKSPACE_FRESH=1 RENDER_WORKSPACE=; NAME=fresh_workspace; FB=$FAILURES
[ "$CODE" = 0 ] || fail $NAME "exit $CODE (expected 0)"
assert_contains "$OUT" "Choose a Render workspace to continue." $NAME "offered workspace selection"
assert_contains "$OUT" "Select a workspace (1 or 2):" $NAME "ran the CLI picker"
assert_contains "$STATE/render.calls" "render workspace set" $NAME "invoked workspace selector"
assert_contains "$OUT" "Render workspace confirmed." $NAME "confirmed selection"
assert_contains "$HOMEDIR/.render/cli.yaml" "workspace: tea-second00000000000002" $NAME "saved the user's second choice"
assert_contains "$STATE/api_state.json" '"ownerId": "tea-second00000000000002"' $NAME "provisioned in the chosen workspace"
[ "$(read_workspaces "$STATE")" = tea-second00000000000002 ] || fail $NAME "inspected a different workspace"
[ "$(state_count "$STATE" services)" = 2 ] || fail $NAME "did not provision"
[ "$FAILURES" = "$FB" ] && pass $NAME

run 0 saved_workspace "$NEW_INPUT" MOCK_WORKSPACE_FRESH=1 MOCK_INITIAL_WORKSPACE=tea-saved000000000000001 RENDER_WORKSPACE=; NAME=saved_workspace; FB=$FAILURES
[ "$CODE" = 0 ] || fail $NAME "exit $CODE (expected 0)"
assert_absent "$STATE/render.calls" "render workspace set" $NAME "kept the saved workspace"
assert_contains "$OUT" "Render workspace: Saved Workspace (tea-saved000000000000001)" $NAME "showed the saved workspace"
assert_contains "$STATE/api_state.json" '"ownerId": "tea-saved000000000000001"' $NAME "provisioned in the saved workspace"
[ "$(read_workspaces "$STATE")" = tea-saved000000000000001 ] || fail $NAME "inspected a different workspace"
[ "$FAILURES" = "$FB" ] && pass $NAME

for choice in decline eof switch_cancel; do
	case "$choice" in
		decline) input="yn"; extra="MOCK_WORKSPACE_SET=interactive" ;;
		eof) input="y"; extra="MOCK_WORKSPACE_SET=interactive" ;;
		switch_cancel) input="ys"; extra="MOCK_WORKSPACE_SET=cancel" ;;
	esac
	run 0 "saved_workspace_$choice" "$input" MOCK_WORKSPACE_FRESH=1 MOCK_INITIAL_WORKSPACE=tea-saved000000000000001 RENDER_WORKSPACE= "$extra"
	NAME="saved_workspace_$choice"; FB=$FAILURES
	if [ "$choice" = decline ]; then
		[ "$CODE" = 0 ] || fail $NAME "expected a clean exit"
		assert_contains "$OUT" "Installation stopped before deployment." $NAME "declined the saved target"
	else
		[ "$CODE" != 0 ] || fail $NAME "expected cancellation"
	fi
	assert_contains "$OUT" "Render workspace: Saved Workspace (tea-saved000000000000001)" $NAME "showed the stale saved target"
	[ ! -e "$STATE/api_calls.jsonl" ] || fail $NAME "inspected app resources before confirmation"
	assert_absent "$OUT" "Claude Code token captured." $NAME "continued after cancellation"
	[ "$FAILURES" = "$FB" ] && pass $NAME
done

run 0 saved_workspace_switch "ys2
yn$APP_PASSWORD
$APP_PASSWORD" MOCK_WORKSPACE_FRESH=1 MOCK_INITIAL_WORKSPACE=tea-saved000000000000001 RENDER_WORKSPACE=tea-override00000000001; NAME=saved_workspace_switch; FB=$FAILURES
[ "$CODE" = 0 ] || fail $NAME "exit $CODE (expected 0)"
assert_contains "$OUT" "Render workspace: Selected Workspace (tea-override00000000001)" $NAME "showed the environment override"
assert_contains "$OUT" "Render workspace: Selected Workspace (tea-second00000000000002)" $NAME "showed the newly selected workspace"
assert_contains "$STATE/render.calls" "render workspace set" $NAME "opened the CLI picker"
[ "$(read_workspaces "$STATE")" = tea-second00000000000002 ] || fail $NAME "inspect or provision read outside the confirmed workspace"
assert_contains "$STATE/api_state.json" '"ownerId": "tea-second00000000000002"' $NAME "created resources in the confirmed workspace"
[ "$FAILURES" = "$FB" ] && pass $NAME

run 0 saved_workspace_same_switch "ys2
yn$APP_PASSWORD
$APP_PASSWORD" MOCK_WORKSPACE_FRESH=1 MOCK_INITIAL_WORKSPACE=tea-second00000000000002 RENDER_WORKSPACE=tea-override00000000001; NAME=saved_workspace_same_switch; FB=$FAILURES
[ "$CODE" = 0 ] || fail $NAME "exit $CODE (expected 0)"
assert_contains "$OUT" "Render workspace: Selected Workspace (tea-override00000000001)" $NAME "showed the override before switching"
assert_contains "$OUT" "Render workspace: Selected Workspace (tea-second00000000000002)" $NAME "confirmed the already-saved choice"
[ "$(read_workspaces "$STATE")" = tea-second00000000000002 ] || fail $NAME "read outside the confirmed saved workspace"
assert_contains "$STATE/api_state.json" '"ownerId": "tea-second00000000000002"' $NAME "created in the confirmed saved workspace"
[ "$FAILURES" = "$FB" ] && pass $NAME

# A canceled or empty picker must stop even when the CLI exits successfully.
for choice in cancel empty invalid; do
	case "$choice" in
		cancel) extra="MOCK_WORKSPACE_SET=cancel"; input="y" ;;
		empty) extra="MOCK_WORKSPACE_SET=empty"; input="y" ;;
		invalid) extra="MOCK_WORKSPACE_SET=interactive"; input="y0
" ;;
	esac
	run 0 "fresh_workspace_$choice" "$input" MOCK_WORKSPACE_FRESH=1 RENDER_WORKSPACE= "$extra"
	NAME="fresh_workspace_$choice"; FB=$FAILURES
	[ "$CODE" != 0 ] || fail $NAME "expected non-zero exit"
	assert_contains "$OUT" "No Render workspace was selected." $NAME "selection stopped cleanly"
	assert_contains "$STATE/render.calls" "render workspace set" $NAME "attempted workspace selection"
	assert_absent "$OUT" "Claude Code token captured." $NAME "stopped before Claude"
	[ ! -e "$STATE/api_calls.jsonl" ] || fail $NAME "inspected app resources without a workspace"
	[ "$(state_count "$STATE" services)" = 0 ] || fail $NAME "created services without a workspace"
	[ "$FAILURES" = "$FB" ] && pass $NAME
done

run 0 workspace_check_error "y" MOCK_WORKSPACE_CURRENT_ERROR=1; NAME=workspace_check_error; FB=$FAILURES
[ "$CODE" != 0 ] || fail $NAME "expected non-zero exit"
assert_contains "$OUT" "Could not check your Render workspace." $NAME "reported check failure"
assert_absent "$STATE/render.calls" "render workspace set" $NAME "did not change workspace after unrelated error"
[ ! -e "$STATE/api_calls.jsonl" ] || fail $NAME "inspected app resources after workspace check error"
[ "$(state_count "$STATE" services)" = 0 ] || fail $NAME "created services after check failure"
[ "$FAILURES" = "$FB" ] && pass $NAME

# --- 2. idle sleeping on, keys stay distinct -------------------------------
run 0 idle_on "yyy$IDLE_KEY
$APP_PASSWORD
$APP_PASSWORD"; NAME=idle_on; FB=$FAILURES
[ "$CODE" = 0 ] || fail $NAME "exit $CODE (expected 0)"
[ "$(state_env "$STATE" paratrooper-web RENDER_API_KEY)" = "$IDLE_KEY" ] || fail $NAME "web missing idle key"
[ -n "$(state_env "$STATE" paratrooper-web RENDER_WORKER_SERVICE_ID)" ] || fail $NAME "web missing worker id"
assert_absent "$OUT" "$IDLE_KEY" $NAME "idle key on stdout"
assert_absent "$LOGFILE" "$IDLE_KEY" $NAME "idle key in log"
[ "$FAILURES" = "$FB" ] && pass $NAME

# --- 3. cancel at the gate --------------------------------------------------
run 0 cancel "n"; NAME=cancel; FB=$FAILURES
[ "$CODE" = 0 ] || fail $NAME "exit $CODE (expected 0)"
assert_contains "$OUT" "No problem" $NAME "cancel message"
[ "$(state_count "$STATE" services)" = 0 ] || fail $NAME "created services after cancel"
[ "$FAILURES" = "$FB" ] && pass $NAME

# --- 4. EOF at the idle choice cancels before provisioning ------------------
run 0 eof_idle "yy"; NAME=eof_idle; FB=$FAILURES
[ "$CODE" != 0 ] || fail $NAME "expected non-zero exit on EOF"
assert_contains "$OUT" "No answer, so nothing was set up" $NAME "EOF cancel message"
[ "$(state_count "$STATE" services)" = 0 ] || fail $NAME "provisioned despite EOF"
[ "$FAILURES" = "$FB" ] && pass $NAME

# --- 5. failed Claude sign in runs setup-token once, leaks no token ---------
run 0 claude_fail "yy" MOCK_CLAUDE_FAIL=1; NAME=claude_fail; FB=$FAILURES
[ "$CODE" != 0 ] || fail $NAME "expected non-zero exit"
[ "$(claude_calls "$STATE")" = 1 ] || fail $NAME "setup-token ran $(claude_calls "$STATE") times, expected 1"
assert_absent "$OUT" "$CLAUDE_TOKEN" $NAME "token on stdout after failure"
assert_contains "$OUT" "Claude Code sign in did not complete" $NAME "single sign-in failure message"
[ "$(state_count "$STATE" services)" = 0 ] || fail $NAME "provisioned despite auth failure"
[ "$FAILURES" = "$FB" ] && pass $NAME

# --- 5b. Claude hands back no token: the SAME single sign-in failure message -
run 0 claude_notoken "yy" MOCK_CLAUDE_TOKEN=; NAME=claude_notoken; FB=$FAILURES
[ "$CODE" != 0 ] || fail $NAME "expected non-zero exit"
assert_contains "$OUT" "Claude Code sign in did not complete" $NAME "same message on the no-token path"
[ "$(state_count "$STATE" services)" = 0 ] || fail $NAME "provisioned despite missing token"
[ "$FAILURES" = "$FB" ] && pass $NAME

run 0 claude_trailing_blank "$NEW_INPUT" MOCK_CLAUDE_NOISE=1 MOCK_CLAUDE_TRAILING_BLANK=1; NAME=claude_trailing_blank; FB=$FAILURES
[ "$CODE" = 0 ] || fail $NAME "exit $CODE (expected 0)"
assert_contains "$OUT" "Paratrooper is ready" $NAME "kept the last nonblank token line"
assert_absent "$LOGFILE" "$CLAUDE_TOKEN" $NAME "token not logged"
[ "$FAILURES" = "$FB" ] && pass $NAME

# --- 5c. the token is read from setup-token's real screen, then tested ------
# The fake claude prints what the real CLI writes to a pipe: a whole screen, the
# token, lines after it, the "<token>" hint and terminal reset codes as the very
# last output. The worker must get exactly the token. The caller's own Claude and
# Anthropic credentials and settings are exported here as decoys: none of them
# may reach the token check, which must see only the captured token.
run 0 token_realistic "$NEW_INPUT" ANTHROPIC_API_KEY=decoy-api-key ANTHROPIC_AUTH_TOKEN=decoy-auth-token \
	ANTHROPIC_BASE_URL=http://decoy.invalid ANTHROPIC_CUSTOM_HEADERS="Authorization: Bearer decoy" \
	CLAUDE_CONFIG_DIR=/tmp/ptp-decoy-config CLAUDE_SECURESTORAGE_CONFIG_DIR= CLAUDE_CODE_USE_BEDROCK=1 \
	CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR=9 CLAUDE_CODE_OAUTH_TOKEN="$OTHER_TOKEN"; NAME=token_realistic; FB=$FAILURES
[ "$CODE" = 0 ] || fail $NAME "exit $CODE (expected 0)"
[ "$(state_env "$STATE" paratrooper-worker CLAUDE_CODE_OAUTH_TOKEN)" = "$CLAUDE_TOKEN" ] || fail $NAME "worker token is not the token setup-token printed"
assert_contains "$OUT" "Claude Code token captured." $NAME "captured without a paste"
assert_contains "$OUT" "Claude accepted the token." $NAME "token tested before Render"
[ "$(check_calls "$STATE")" = 1 ] || fail $NAME "token check ran $(check_calls "$STATE") times, expected 1"
assert_contains "$STATE/claude_check.calls" "oauth=expected $CHECK_ISOLATED" $NAME "check isolated to the captured token"
assert_contains "$STATE/claude_check.calls" "args=-p Reply with OK --model haiku --max-turns 1 --tools  --no-session-persistence --output-format json" $NAME "one turn, no tools, no session"
assert_absent "$OUT" "Claude Code token (input hidden)" $NAME "asked for a paste it did not need"
assert_absent "$OUT" "$CLAUDE_TOKEN" $NAME "token on screen"
assert_absent "$LOGFILE" "$CLAUDE_TOKEN" $NAME "token in log"
assert_contains "$LOGFILE" "Claude token check: accepted" $NAME "check result in log"
[ "$FAILURES" = "$FB" ] && pass $NAME

run 0 token_wrapped "$NEW_INPUT" MOCK_CLAUDE_WRAP=1; NAME=token_wrapped; FB=$FAILURES
[ "$CODE" = 0 ] || fail $NAME "exit $CODE (expected 0)"
[ "$(state_env "$STATE" paratrooper-worker CLAUDE_CODE_OAUTH_TOKEN)" = "$CLAUDE_TOKEN" ] || fail $NAME "wrapped token not rejoined exactly"
assert_contains "$STATE/claude_check.calls" "oauth=expected $CHECK_ISOLATED" $NAME "check used the rejoined token"
[ "$FAILURES" = "$FB" ] && pass $NAME

FUTURE_TOKEN="sk-ant-oat02-E2EfutureLabel_0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ-futureAA"
run 0 token_future_label "$NEW_INPUT" MOCK_CLAUDE_TOKEN="$FUTURE_TOKEN" MOCK_CLAUDE_WRAP=1; NAME=token_future_label; FB=$FAILURES
[ "$CODE" = 0 ] || fail $NAME "exit $CODE (expected 0)"
[ "$(state_env "$STATE" paratrooper-worker CLAUDE_CODE_OAUTH_TOKEN)" = "$FUTURE_TOKEN" ] || fail $NAME "a new version label was not accepted"
assert_absent "$LOGFILE" "$FUTURE_TOKEN" $NAME "token in log"
[ "$FAILURES" = "$FB" ] && pass $NAME

# No token, or two different ones: a piped run cannot paste, so it stops
# before the check and before any Render API call. (A terminal run asks for a
# paste; check_terminal.py covers that.)
run 0 token_missing "$NEW_INPUT" MOCK_CLAUDE_TOKEN=; NAME=token_missing; FB=$FAILURES
[ "$CODE" != 0 ] || fail $NAME "expected non-zero exit"
assert_contains "$OUT" "its token could not be read from its output." $NAME "said why"
assert_contains "$OUT" "Run ./install.sh in a terminal to paste the token instead." $NAME "pointed to the paste"
assert_absent "$OUT" "Claude Code token (input hidden)" $NAME "piped run asked for a hidden paste"
[ "$(check_calls "$STATE")" = 0 ] || fail $NAME "tested a token it did not have"
[ ! -e "$STATE/api_calls.jsonl" ] || fail $NAME "called the Render API"
[ "$FAILURES" = "$FB" ] && pass $NAME

run 0 token_ambiguous "$NEW_INPUT" MOCK_CLAUDE_EXTRA_TOKEN="$OTHER_TOKEN"; NAME=token_ambiguous; FB=$FAILURES
[ "$CODE" != 0 ] || fail $NAME "expected non-zero exit"
assert_contains "$OUT" "Claude Code printed more than one token, so it is unclear which to use." $NAME "said why"
[ "$(check_calls "$STATE")" = 0 ] || fail $NAME "picked one of two tokens"
[ ! -e "$STATE/api_calls.jsonl" ] || fail $NAME "called the Render API"
assert_absent "$OUT" "$OTHER_TOKEN" $NAME "a token on screen"
[ "$FAILURES" = "$FB" ] && pass $NAME

# The token check fails: nothing is created on Render, not even inspected.
run 0 token_check_refused "$NEW_INPUT" MOCK_CLAUDE_ACCEPT_TOKEN="$OTHER_TOKEN"; NAME=token_check_refused; FB=$FAILURES
[ "$CODE" != 0 ] || fail $NAME "expected non-zero exit"
assert_contains "$OUT" "Claude did not accept this token. Nothing was set up on Render." $NAME "refusal message"
assert_contains "$STATE/claude_check.calls" "oauth=other $CHECK_ISOLATED" $NAME "check sent the captured token only"
[ ! -e "$STATE/api_calls.jsonl" ] || fail $NAME "called the Render API after a refused token"
[ "$(state_count "$STATE" services)" = 0 ] || fail $NAME "created services with a refused token"
assert_absent "$OUT" "Claude accepted the token." $NAME "claimed success"
assert_absent "$LOGFILE" "$CLAUDE_TOKEN" $NAME "token in log"
assert_contains "$LOGFILE" "Claude token check: refused" $NAME "check result in log"
[ "$FAILURES" = "$FB" ] && pass $NAME

run 0 token_check_offline "$NEW_INPUT" MOCK_CLAUDE_CHECK_OFFLINE=1; NAME=token_check_offline; FB=$FAILURES
[ "$CODE" != 0 ] || fail $NAME "expected non-zero exit"
assert_contains "$OUT" "Could not test the token with Claude. Nothing was set up on Render." $NAME "honest could-not-test message"
assert_absent "$OUT" "did not accept this token" $NAME "blamed the token for a network failure"
[ ! -e "$STATE/api_calls.jsonl" ] || fail $NAME "called the Render API"
[ "$FAILURES" = "$FB" ] && pass $NAME

run 0 token_check_timeout "$NEW_INPUT" MOCK_CLAUDE_CHECK_WAIT=1 PARATROOPER_INSTALL_KEY_CHECK_TIMEOUT=2; NAME=token_check_timeout; FB=$FAILURES
[ "$CODE" != 0 ] || fail $NAME "expected non-zero exit"
assert_contains "$OUT" "Claude did not answer the token test in time." $NAME "timeout message"
[ ! -e "$STATE/api_calls.jsonl" ] || fail $NAME "called the Render API"
if [ -f "$STATE/claude_check.pid" ] && kill -0 "$(cat "$STATE/claude_check.pid")" 2>/dev/null; then
	fail $NAME "the timed-out check was left running"
fi
[ "$FAILURES" = "$FB" ] && pass $NAME

# --- 6. failed blueprint gate stops the unnumbered prepare section ----------
run 0 validate_fail "$NEW_INPUT" MOCK_BP_FAIL=1; NAME=validate_fail; FB=$FAILURES
[ "$CODE" != 0 ] || fail $NAME "expected non-zero exit"
assert_contains "$OUT" "Preparing your deployment" $NAME "reached prepare section"
assert_absent "$OUT" "5. Preparing your deployment" $NAME "prepare section still numbered"
assert_contains "$OUT" "Validating blueprint" $NAME "reached blueprint gate"
assert_layout "$OUT" $NAME
[ "$(writes_in_calls "$STATE")" = 0 ] || fail $NAME "provisioned despite validation failure"
[ "$FAILURES" = "$FB" ] && pass $NAME

# A piped run cannot opt in to continuing after a Cloudflare block, even if the
# input stream has extra characters. An ordinary Render 403 remains a hard stop.
run 0 cloudflare_noninteractive "${NEW_INPUT}
y" MOCK_BP_CLOUDFLARE=1; NAME=cloudflare_noninteractive; FB=$FAILURES
[ "$CODE" != 0 ] || fail $NAME "expected non-zero exit"
assert_contains "$OUT" "Run interactively to choose whether to continue" $NAME "noninteractive fail-closed message"
assert_absent "$OUT" "Continue without Render's preflight check?" $NAME "did not read piped opt-in"
assert_layout "$OUT" $NAME
[ "$(writes_in_calls "$STATE")" = 0 ] || fail $NAME "provisioned after a noninteractive block"
[ "$FAILURES" = "$FB" ] && pass $NAME

run 0 forbidden_noninteractive "$NEW_INPUT" MOCK_BP_FORBIDDEN=1; NAME=forbidden_noninteractive; FB=$FAILURES
[ "$CODE" != 0 ] || fail $NAME "expected non-zero exit"
assert_absent "$OUT" "Continue without Render's preflight check?" $NAME "permission error offered bypass"
assert_layout "$OUT" $NAME
[ "$(writes_in_calls "$STATE")" = 0 ] || fail $NAME "provisioned after permission error"
[ "$FAILURES" = "$FB" ] && pass $NAME

# --- 7. step 0: uv missing, obtained through the hook, then builds ----------
FRESHUV1="$(mktemp -d -t ptp-uv1.XXXXXX)"
run 0 no_uv "y$NEW_INPUT" PATH="$NOUV_BIN" PARATROOPER_INSTALL_UV_INSTALLER="$HOOKS/uv_installer.sh" PARATROOPER_INSTALL_VENV="$FRESHUV1"; NAME=no_uv; FB=$FAILURES
[ "$CODE" = 0 ] || fail $NAME "exit $CODE (expected 0)"
assert_contains "$OUT" "Download and install uv now?" $NAME "asked before obtaining uv"
[ -e "$HOMEDIR/uv-installer-called" ] || fail $NAME "did not invoke uv installer after consent"
assert_contains "$OUT" "uv ready." $NAME "obtained uv"
assert_contains "$OUT" "Local environment ready." $NAME "built the environment"
assert_contains "$OUT" "Paratrooper is ready" $NAME "proceeded to ready"
[ "$(state_count "$STATE" services)" = 2 ] || fail $NAME "did not provision"
[ "$FAILURES" = "$FB" ] && pass $NAME

# --- 7b. missing uv, n or EOF never invokes the installer -------------------
FRESHUV_DECLINE="$(mktemp -d -t ptp-uv-decline.XXXXXX)"
run 0 no_uv_no "yn" PATH="$NOUV_BIN" PARATROOPER_INSTALL_UV_INSTALLER="$HOOKS/uv_installer.sh" PARATROOPER_INSTALL_VENV="$FRESHUV_DECLINE"; NAME=no_uv_decline; FB=$FAILURES
[ "$CODE" = 0 ] || fail $NAME "exit $CODE (expected 0 on decline)"
assert_contains "$OUT" "Download and install uv now?" $NAME "offered uv installation"
assert_contains "$OUT" "Install uv from" $NAME "manual installation guidance"
assert_absent "$OUT" "Obtaining uv" $NAME "did not start installation"
[ ! -e "$HOMEDIR/uv-installer-called" ] || fail $NAME "invoked uv installer after decline"
[ ! -e "$FRESHUV_DECLINE/bin/python" ] || fail $NAME "built environment after decline"
[ "$(state_count "$STATE" services)" = 0 ] || fail $NAME "created services after decline"
[ "$FAILURES" = "$FB" ] && pass $NAME

FRESHUV_EOF="$(mktemp -d -t ptp-uv-eof.XXXXXX)"
run 0 no_uv_eof "y" PATH="$NOUV_BIN" PARATROOPER_INSTALL_UV_INSTALLER="$HOOKS/uv_installer.sh" PARATROOPER_INSTALL_VENV="$FRESHUV_EOF"; NAME=no_uv_eof; FB=$FAILURES
[ "$CODE" = 0 ] || fail $NAME "exit $CODE (expected 0 on EOF)"
assert_contains "$OUT" "Download and install uv now?" $NAME "offered uv installation"
assert_contains "$OUT" "Install uv from" $NAME "manual installation guidance"
assert_absent "$OUT" "Obtaining uv" $NAME "did not start installation"
[ ! -e "$HOMEDIR/uv-installer-called" ] || fail $NAME "invoked uv installer after EOF"
[ ! -e "$FRESHUV_EOF/bin/python" ] || fail $NAME "built environment after EOF"
[ "$(state_count "$STATE" services)" = 0 ] || fail $NAME "created services after EOF"
[ "$FAILURES" = "$FB" ] && pass $NAME

# --- 8. step 0: uv present, reused to build the environment -----------------
FRESHUV2="$(mktemp -d -t ptp-uv2.XXXXXX)"
run 0 uv_present "$NEW_INPUT" PARATROOPER_INSTALL_VENV="$FRESHUV2" PARATROOPER_INSTALL_UV_INSTALLER="$HOOKS/fail_installer.sh"; NAME=uv_present; FB=$FAILURES
[ "$CODE" = 0 ] || fail $NAME "exit $CODE (expected 0)"
assert_contains "$OUT" "uv found." $NAME "reused uv on PATH"
assert_absent "$OUT" "uv ready." $NAME "did not obtain uv when present"
assert_absent "$OUT" "Download and install uv now?" $NAME "did not ask when uv is present"
assert_contains "$OUT" "Local environment ready." $NAME "built the environment"
assert_contains "$OUT" "Paratrooper is ready" $NAME "proceeded to ready"
[ "$(state_count "$STATE" services)" = 2 ] || fail $NAME "did not provision"
[ "$FAILURES" = "$FB" ] && pass $NAME

# --- 9. step 0: uv obtain failure stops before any cloud creation ----------
run 0 uv_fail "y$NEW_INPUT" PATH="$NOUV_BIN" PARATROOPER_INSTALL_UV_INSTALLER="$HOOKS/fail_installer.sh" PARATROOPER_INSTALL_VENV="$(mktemp -d -t ptp-uv3.XXXXXX)"; NAME=uv_fail; FB=$FAILURES
[ "$CODE" != 0 ] || fail $NAME "expected non-zero exit on uv obtain failure"
[ "$(state_count "$STATE" services)" = 0 ] || fail $NAME "created resources despite uv failure"
[ "$(state_count "$STATE" key_values)" = 0 ] || fail $NAME "created a store despite uv failure"
[ "$FAILURES" = "$FB" ] && pass $NAME

# --- 9b. a new process reuses cached uv when another venv needs building ---
REUSE_HOME="$(mktemp -d -t ptp-uv-cache-home.XXXXXX)"
FRESHUV_CACHE1="$(mktemp -d -t ptp-uv-cache1.XXXXXX)"
run 0 uv_cache_first "yyn" PATH="$NOUV_BIN" PARATROOPER_INSTALL_UV_INSTALLER="$HOOKS/uv_installer.sh" PARATROOPER_INSTALL_VENV="$FRESHUV_CACHE1"; NAME=uv_cache_first; FB=$FAILURES
[ "$CODE" = 0 ] || fail $NAME "exit $CODE (expected 0)"
[ -x "$HOMEDIR/.cache/paratrooper/bin/uv" ] || fail $NAME "uv was not cached"
assert_contains "$OUT" "uv ready." $NAME "obtained uv on first run"
[ "$FAILURES" = "$FB" ] && pass $NAME
FRESHUV_CACHE2="$(mktemp -d -t ptp-uv-cache2.XXXXXX)"
run 0 uv_cache_second "yn" PATH="$NOUV_BIN" PARATROOPER_INSTALL_UV_INSTALLER="$HOOKS/fail_installer.sh" PARATROOPER_INSTALL_VENV="$FRESHUV_CACHE2"; NAME=uv_cache_second; FB=$FAILURES
[ "$CODE" = 0 ] || fail $NAME "exit $CODE (expected 0)"
assert_contains "$OUT" "uv found." $NAME "found cached uv in the new process"
assert_absent "$OUT" "Download and install uv now?" $NAME "did not offer a second download"
[ -x "$FRESHUV_CACHE2/bin/python" ] || fail $NAME "did not build the second environment"
[ "$FAILURES" = "$FB" ] && pass $NAME
unset REUSE_HOME

# --- 10. step 1: Render CLI missing, y installs it, then signs in -----------
run 0 no_render "yyyn$APP_PASSWORD
$APP_PASSWORD" PATH="$NOREN_BIN" PARATROOPER_INSTALL_RENDER_INSTALLER="$HOOKS/render_installer.sh"; NAME=no_render; FB=$FAILURES
[ "$CODE" = 0 ] || fail $NAME "exit $CODE (expected 0)"
assert_contains "$OUT" "Download and install the Render CLI now?" $NAME "offered render install"
assert_contains "$OUT" "Render CLI ready." $NAME "obtained render"
assert_contains "$OUT" "Signed in to Render." $NAME "signed in after install"
assert_contains "$OUT" "Paratrooper is ready" $NAME "proceeded to ready"
[ "$(state_count "$STATE" services)" = 2 ] || fail $NAME "did not provision"
[ "$FAILURES" = "$FB" ] && pass $NAME

# --- 10a. a new process finds a Render CLI cached by the first run ---------
REUSE_HOME="$(mktemp -d -t ptp-render-cache-home.XXXXXX)"
run 0 render_cache_first "yyn" PATH="$NOREN_BIN" PARATROOPER_INSTALL_RENDER_INSTALLER="$HOOKS/render_installer.sh"; NAME=render_cache_first; FB=$FAILURES
[ "$CODE" = 0 ] || fail $NAME "exit $CODE (expected 0)"
[ -x "$HOMEDIR/.cache/paratrooper/bin/render" ] || fail $NAME "Render CLI was not cached"
assert_contains "$OUT" "Render CLI ready." $NAME "obtained CLI on first run"
[ "$FAILURES" = "$FB" ] && pass $NAME
run 0 render_cache_second "yn" PATH="$NOREN_BIN" PARATROOPER_INSTALL_RENDER_INSTALLER="$HOOKS/fail_installer.sh"; NAME=render_cache_second; FB=$FAILURES
[ "$CODE" = 0 ] || fail $NAME "exit $CODE (expected 0)"
assert_contains "$OUT" "render found." $NAME "found cached CLI in the new process"
assert_absent "$OUT" "Download and install the Render CLI now?" $NAME "did not offer a second download"
[ "$FAILURES" = "$FB" ] && pass $NAME
unset REUSE_HOME

# --- 10b. the real Render download path uses the official release ZIP ------
for spec in Darwin:arm64:darwin:arm64 Darwin:x86_64:darwin:amd64 Linux:aarch64:linux:arm64 Linux:x86_64:linux:amd64; do
	IFS=: read -r release_os release_arch release_platform release_cpu <<< "$spec"
	run 0 "render_release_${release_platform}_${release_cpu}" "yyyn$APP_PASSWORD
$APP_PASSWORD" PATH="$RENDER_RELEASE_BIN" MOCK_RELEASE_OS="$release_os" MOCK_RELEASE_ARCH="$release_arch" MOCK_RELEASE_PLATFORM="$release_platform" MOCK_RELEASE_CPU="$release_cpu"
	NAME="render_release_${release_platform}_${release_cpu}"; FB=$FAILURES
	[ "$CODE" = 0 ] || fail $NAME "exit $CODE (expected 0)"
	assert_contains "$STATE/render_release.calls" "https://github.com/render-oss/cli/releases/download/v2.28.0/cli_2.28.0_${release_platform}_${release_cpu}.zip" $NAME "official release asset URL"
	cmp -s "$HOMEDIR/.cache/paratrooper/bin/render" "$VERIFY/bin/render" || fail $NAME "did not extract the CLI binary"
	assert_contains "$OUT" "Signed in to Render." $NAME "continued after extracting CLI"
	[ "$(state_count "$STATE" services)" = 2 ] || fail $NAME "did not provision"
	[ "$FAILURES" = "$FB" ] && pass $NAME
done

for failure in api bad_tag download invalid_archive unsupported_arch; do
	case "$failure" in
		api) extra="MOCK_RELEASE_FAIL=api" ;;
		bad_tag) extra="MOCK_RELEASE_TAG=unexpected" ;;
		download) extra="MOCK_RELEASE_FAIL=download" ;;
		invalid_archive) extra="MOCK_RELEASE_ARCHIVE=$HOOKS/invalid-release.zip" ;;
		unsupported_arch) extra="MOCK_RELEASE_ARCH=riscv64" ;;
	esac
	run 0 "render_release_$failure" "yy" PATH="$RENDER_RELEASE_BIN" MOCK_RELEASE_PLATFORM=darwin MOCK_RELEASE_CPU=arm64 "$extra"
	NAME="render_release_$failure"; FB=$FAILURES
	[ "$CODE" != 0 ] || fail $NAME "expected non-zero exit"
	assert_contains "$OUT" "Obtaining the Render CLI ... failed" $NAME "reported download failure"
	[ ! -e "$HOMEDIR/.cache/paratrooper/bin/render" ] || fail $NAME "left a CLI binary after failure"
	[ "$(state_count "$STATE" services)" = 0 ] || fail $NAME "created services after failed download"
	[ "$FAILURES" = "$FB" ] && pass $NAME
done

# --- 11. step 1: Render CLI missing, n stops before sign in, exit 0 ---------
run 0 no_render_no "yn" PATH="$NOREN_BIN"; NAME=no_render_decline; FB=$FAILURES
[ "$CODE" = 0 ] || fail $NAME "exit $CODE (expected 0 on decline)"
assert_contains "$OUT" "Download and install the Render CLI now?" $NAME "offered render install"
assert_contains "$OUT" "Install the Render CLI from" $NAME "manual guidance"
assert_contains "$OUT" "https://render.com/docs/cli" $NAME "manual link"
assert_absent "$OUT" "Signed in to Render." $NAME "did not sign in after decline"
[ "$(state_count "$STATE" services)" = 0 ] || fail $NAME "created services after decline"
[ "$FAILURES" = "$FB" ] && pass $NAME

# --- 12. step 2: Claude Code missing, y installs it, then signs in ----------
run 0 no_claude "yyyn$APP_PASSWORD
$APP_PASSWORD" PATH="$NOCLAUDE_BIN" PARATROOPER_INSTALL_CLAUDE_INSTALLER="$HOOKS/claude_installer.sh"; NAME=no_claude; FB=$FAILURES
[ "$CODE" = 0 ] || fail $NAME "exit $CODE (expected 0)"
assert_contains "$OUT" "Download and install Claude Code now?" $NAME "offered claude install"
assert_contains "$OUT" "Claude Code installed." $NAME "installed claude"
assert_contains "$OUT" "Claude Code token captured." $NAME "signed in after install"
assert_contains "$OUT" "Paratrooper is ready" $NAME "proceeded to ready"
[ "$(state_count "$STATE" services)" = 2 ] || fail $NAME "did not provision"
[ "$FAILURES" = "$FB" ] && pass $NAME

# --- 12a. fresh shells reuse all three obtained tools and the local venv ---
REUSE_HOME="$(mktemp -d -t ptp-all-cache-home.XXXXXX)"
ALL_VENV1="$(mktemp -d -t ptp-all-cache-venv1.XXXXXX)"
ALL_VENV2="$(mktemp -d -t ptp-all-cache-venv2.XXXXXX)"
ALL_INPUT="yyyyyn$APP_PASSWORD
$APP_PASSWORD"
run 0 all_cache_first "$ALL_INPUT" PATH="$NOINSTALL_BIN" PARATROOPER_INSTALL_VENV="$ALL_VENV1" PARATROOPER_INSTALL_UV_INSTALLER="$HOOKS/uv_installer.sh" PARATROOPER_INSTALL_RENDER_INSTALLER="$HOOKS/render_installer.sh" PARATROOPER_INSTALL_CLAUDE_INSTALLER="$HOOKS/claude_installer.sh"; NAME=all_cache_first; FB=$FAILURES
[ "$CODE" = 0 ] || fail $NAME "exit $CODE (expected 0)"
for tool in uv render; do [ -x "$REUSE_HOME/.cache/paratrooper/bin/$tool" ] || fail $NAME "$tool was not cached"; done
[ -x "$REUSE_HOME/.local/bin/claude" ] || fail $NAME "Claude was not installed"
assert_contains "$OUT" "uv ready." $NAME "obtained uv"
assert_contains "$OUT" "Render CLI ready." $NAME "obtained Render CLI"
assert_contains "$OUT" "Claude Code installed." $NAME "obtained Claude Code"
[ "$FAILURES" = "$FB" ] && pass $NAME

run 0 all_cache_second "$NEW_INPUT" PATH="$NOINSTALL_BIN" PARATROOPER_INSTALL_VENV="$ALL_VENV1" PARATROOPER_INSTALL_UV_INSTALLER="$HOOKS/fail_installer.sh" PARATROOPER_INSTALL_RENDER_INSTALLER="$HOOKS/fail_installer.sh" PARATROOPER_INSTALL_CLAUDE_INSTALLER="$HOOKS/fail_installer.sh"; NAME=all_cache_second; FB=$FAILURES
[ "$CODE" = 0 ] || fail $NAME "exit $CODE (expected 0)"
assert_contains "$OUT" "Local environment ready." $NAME "reused local Python environment"
assert_contains "$OUT" "render found." $NAME "found cached Render CLI"
assert_contains "$OUT" "Claude found." $NAME "found native Claude Code"
for tool in uv 'the Render CLI' 'Claude Code'; do assert_absent "$OUT" "Download and install $tool now?" $NAME "did not prompt for $tool"; done
[ "$FAILURES" = "$FB" ] && pass $NAME

run 0 all_cache_third "$NEW_INPUT" PATH="$NOINSTALL_BIN" PARATROOPER_INSTALL_VENV="$ALL_VENV2" PARATROOPER_INSTALL_UV_INSTALLER="$HOOKS/fail_installer.sh" PARATROOPER_INSTALL_RENDER_INSTALLER="$HOOKS/fail_installer.sh" PARATROOPER_INSTALL_CLAUDE_INSTALLER="$HOOKS/fail_installer.sh"; NAME=all_cache_third; FB=$FAILURES
[ "$CODE" = 0 ] || fail $NAME "exit $CODE (expected 0)"
assert_contains "$OUT" "uv found." $NAME "found cached uv for a new environment"
assert_contains "$OUT" "render found." $NAME "found cached Render CLI"
assert_contains "$OUT" "Claude found." $NAME "found native Claude Code"
[ -x "$ALL_VENV2/bin/python" ] || fail $NAME "did not build the second environment"
for tool in uv 'the Render CLI' 'Claude Code'; do assert_absent "$OUT" "Download and install $tool now?" $NAME "did not prompt for $tool"; done
[ "$FAILURES" = "$FB" ] && pass $NAME

# An explicit caller PATH tool wins over the installer's saved copy.
CALLER_BIN="$(mktemp -d -t ptp-caller-tools.XXXXXX)"; make_bin "$CALLER_BIN" none
for tool in uv render claude; do
	rm "$CALLER_BIN/$tool"
	cat > "$CALLER_BIN/$tool" <<EOF
#!/usr/bin/env bash
printf '%s\n' '$tool' >> "\$MOCK_STATE_DIR/caller_tools"
exec "$VERIFY/bin/$tool" "\$@"
EOF
	chmod +x "$CALLER_BIN/$tool"
done
ALL_VENV3="$(mktemp -d -t ptp-all-cache-venv3.XXXXXX)"
run 0 caller_tools_win "$NEW_INPUT" PATH="$CALLER_BIN" PARATROOPER_INSTALL_VENV="$ALL_VENV3" PARATROOPER_INSTALL_UV_INSTALLER="$HOOKS/fail_installer.sh" PARATROOPER_INSTALL_RENDER_INSTALLER="$HOOKS/fail_installer.sh" PARATROOPER_INSTALL_CLAUDE_INSTALLER="$HOOKS/fail_installer.sh"; NAME=caller_tools_win; FB=$FAILURES
[ "$CODE" = 0 ] || fail $NAME "exit $CODE (expected 0)"
for tool in uv render claude; do assert_contains "$STATE/caller_tools" "$tool" $NAME "used caller $tool"; done
[ "$FAILURES" = "$FB" ] && pass $NAME

# A stale non-executable native entry is missing, so consent is required.
chmod -x "$REUSE_HOME/.local/bin/claude"
run 0 broken_cached_claude "yyn" PATH="$NOINSTALL_BIN" PARATROOPER_INSTALL_VENV="$ALL_VENV1" PARATROOPER_INSTALL_CLAUDE_INSTALLER="$HOOKS/fail_installer.sh"; NAME=broken_cached_claude; FB=$FAILURES
[ "$CODE" = 0 ] || fail $NAME "exit $CODE (expected 0 on decline)"
assert_contains "$OUT" "Download and install Claude Code now?" $NAME "offered to replace unusable Claude Code"
assert_absent "$OUT" "Claude Code token captured." $NAME "did not sign in after decline"
[ "$(state_count "$STATE" services)" = 0 ] || fail $NAME "created services after decline"
[ "$FAILURES" = "$FB" ] && pass $NAME
unset REUSE_HOME

# --- 13. step 2: Claude Code missing, n stops before sign in, exit 0 --------
run 0 no_claude_no "yyn" PATH="$NOCLAUDE_BIN"; NAME=no_claude_decline; FB=$FAILURES
[ "$CODE" = 0 ] || fail $NAME "exit $CODE (expected 0 on decline)"
assert_contains "$OUT" "Download and install Claude Code now?" $NAME "offered claude install"
assert_contains "$OUT" "Install Claude Code from" $NAME "manual link"
assert_absent "$OUT" "Claude Code token captured." $NAME "did not sign in after decline"
[ "$(state_count "$STATE" services)" = 0 ] || fail $NAME "created services after decline"
[ "$FAILURES" = "$FB" ] && pass $NAME

# --- 14. health never ready: accurate status, non-zero exit, nothing removed
run 0 health_timeout "$NEW_INPUT" MOCK_HEALTH_FAILS=999; NAME=health_timeout; FB=$FAILURES
[ "$CODE" != 0 ] || fail $NAME "expected non-zero exit on health timeout"
assert_contains "$OUT" "Status: Everything is running, but the app has not answered yet." $NAME "accurate timeout status"
assert_contains "$OUT" "not ready yet" $NAME "not-ready heading"
assert_layout "$OUT" $NAME
assert_absent "$OUT" "Paratrooper is ready!" $NAME "no false success"
[ "$(state_count "$STATE" services)" = 2 ] || fail $NAME "resources removed on timeout"
[ "$FAILURES" = "$FB" ] && pass $NAME

# --- 15. worker deploy failed: not ready, named, nothing removed -----------
run 0 worker_failed "$NEW_INPUT" MOCK_DEPLOY_STATUS_WORKER=build_failed; NAME=worker_failed; FB=$FAILURES
[ "$CODE" != 0 ] || fail $NAME "expected non-zero exit on failed worker"
assert_absent "$OUT" "Paratrooper is ready!" $NAME "no false success"
assert_contains "$OUT" "Part of your app did not deploy" $NAME "reworded partial-failure status"
assert_contains "$OUT" "worker" $NAME "names the worker"
assert_contains "$OUT" "build_failed" $NAME "names the failure"
assert_layout "$OUT" $NAME
[ "$(state_count "$STATE" services)" = 2 ] || fail $NAME "resources removed on worker failure"
[ "$FAILURES" = "$FB" ] && pass $NAME

# --- 16. worker deploy pending: unconfirmed, non-zero, nothing removed ------
run 0 worker_pending "$NEW_INPUT" MOCK_DEPLOY_STATUS_WORKER=build_in_progress; NAME=worker_pending; FB=$FAILURES
[ "$CODE" != 0 ] || fail $NAME "expected non-zero exit on pending worker"
assert_absent "$OUT" "Paratrooper is ready!" $NAME "no false success"
assert_contains "$OUT" "not ready yet" $NAME "unconfirmed status heading"
assert_contains "$OUT" "did not come up in time" $NAME "reworded timeout status"
assert_layout "$OUT" $NAME
# The poll-by-poll waiting lines are log-only now, never on screen.
assert_absent "$OUT" "waiting for the deploy to finish" $NAME "no wait chatter on screen"
assert_contains "$LOGFILE" "waiting for the deploy to finish" $NAME "wait chatter kept in log"
[ "$(state_count "$STATE" services)" = 2 ] || fail $NAME "resources removed on pending worker"
[ "$FAILURES" = "$FB" ] && pass $NAME

# --- 17. idempotent re-run recovers the live password ----------------------
run 0 rerun_first "$NEW_INPUT"; NAME=rerun; FB=$FAILURES
[ "$CODE" = 0 ] || fail $NAME "first run exit $CODE"
KEEP="$STATE"
LIVE_PW="$(state_env "$KEEP" paratrooper-web PARATROOPER_APP_TOKEN)"
rm -f "$KEEP/api_calls.jsonl"
run 1 rerun_second "yyny" PATH="$NOUV_BIN" PARATROOPER_INSTALL_UV_INSTALLER="$HOOKS/fail_installer.sh"
[ "$CODE" = 0 ] || fail $NAME "second run exit $CODE"
assert_absent "$OUT" "Download and install uv now?" $NAME "reused environment without uv"
assert_absent "$OUT" "reused web paratrooper-web" $NAME "progress chatter on screen"
assert_contains "$LOGFILE" "reused web paratrooper-web" $NAME "web reused (in log)"
[ "$(state_env "$KEEP" paratrooper-web PARATROOPER_APP_TOKEN)" = "$LIVE_PW" ] || fail $NAME "re-run changed the live password"
assert_absent "$OUT" "$LIVE_PW" $NAME "existing password in output"
assert_absent "$OUT" "App password (input hidden):" $NAME "asked for an unused password"
assert_contains "$OUT" "Continue keeping the existing app password?" $NAME "explicit reuse confirmation"
[ "$(writes_in_calls "$KEEP")" = 0 ] || fail $NAME "second run created or wrote resources"
[ "$FAILURES" = "$FB" ] && pass $NAME

# --- 18. create succeeded, response lost: rerun delivers stored password ----
run 0 lost_first "$NEW_INPUT" MOCK_API_LOSE_RESPONSE=paratrooper-web; NAME=response_lost; FB=$FAILURES
[ "$CODE" != 0 ] || fail $NAME "expected first run to fail on the lost response"
assert_layout "$OUT" $NAME
KEEP="$STATE"
STORED_PW="$(state_env "$KEEP" paratrooper-web PARATROOPER_APP_TOKEN)"
[ -n "$STORED_PW" ] || fail $NAME "web not created on the server before the lost response"
run 1 lost_second "yyny"
[ "$CODE" = 0 ] || fail $NAME "resume run exit $CODE"
assert_absent "$OUT" "reused web paratrooper-web" $NAME "progress chatter on screen"
assert_contains "$LOGFILE" "reused web paratrooper-web" $NAME "web reused on resume (in log)"
[ "$(state_env "$KEEP" paratrooper-web PARATROOPER_APP_TOKEN)" = "$STORED_PW" ] || fail $NAME "resume changed the stored password"
assert_absent "$OUT" "$STORED_PW" $NAME "stored password in output"
[ "$FAILURES" = "$FB" ] && pass $NAME

# --- 19. partial failure then resume ---------------------------------------
run 0 partial_fail "$NEW_INPUT" MOCK_API_FAIL_SERVICE=paratrooper-web; NAME=partial_resume; FB=$FAILURES
[ "$CODE" != 0 ] || fail $NAME "expected first run to fail"
assert_contains "$OUT" "run ./install.sh again" $NAME "resume guidance"
# The provisioner's own "error:" line is held off the spinner but still reaches the
# screen on a failure, above the guidance (it is the "problem above" that is referenced).
assert_contains "$OUT" "error:" $NAME "provisioner error line kept on screen"
assert_layout "$OUT" $NAME
[ "$(state_count "$STATE" services)" = 1 ] || fail $NAME "worker not created before failure"
run 1 partial_resume "$NEW_INPUT"
[ "$CODE" = 0 ] || fail $NAME "resume run exit $CODE"
[ "$(state_count "$STATE" services)" = 2 ] || fail $NAME "web not created on resume"
assert_absent "$OUT" "created web paratrooper-web" $NAME "progress chatter on screen"
assert_contains "$LOGFILE" "created web paratrooper-web" $NAME "web created on resume (in log)"
[ "$FAILURES" = "$FB" ] && pass $NAME

# --- 20. Git missing at start-up: shorter message, no variable names --------
# The repository URL/branch env vars still take effect everywhere else (every
# scenario above relies on them); here they are cleared and Git is off PATH, so
# the start-up resolution needs Git, cannot find it, and stops with the reworded
# message that no longer names the PARATROOPER_INSTALL_* variables.
run 0 git_missing "y" PATH="$NOUV_BIN" PARATROOPER_INSTALL_REPO_URL= PARATROOPER_INSTALL_BRANCH=; NAME=git_missing; FB=$FAILURES
[ "$CODE" != 0 ] || fail $NAME "expected non-zero exit when Git is missing"
assert_contains "$OUT" "Paratrooper needs Git, but it is not installed." $NAME "reworded Git-missing message"
assert_absent "$OUT" "PARATROOPER_INSTALL_REPO_URL" $NAME "no variable name in Git message"
assert_absent "$OUT" "PARATROOPER_INSTALL_BRANCH" $NAME "no variable name in Git message"
[ "$(state_count "$STATE" services)" = 0 ] || fail $NAME "created resources despite missing Git"
[ "$FAILURES" = "$FB" ] && pass $NAME

# --- Password entry and explicit reuse regressions -------------------------
run 0 mismatch "yyn$APP_PASSWORD
different fake confirmation words
$APP_PASSWORD
$APP_PASSWORD"; NAME=mismatch; FB=$FAILURES
[ "$CODE" = 0 ] || fail $NAME "exit $CODE"
assert_contains "$OUT" "did not match" $NAME "mismatch message"
assert_absent "$OUT" "different fake confirmation words" $NAME "confirmation in output"
[ "$(state_env "$STATE" paratrooper-web PARATROOPER_APP_TOKEN)" = "$APP_PASSWORD" ] || fail $NAME "selected password not stored"
[ "$FAILURES" = "$FB" ] && pass $NAME

RULE_VALID="Ab1! cdefgh" # 11 characters; an internal space is preserved
RULE_TRAILING="Ab1!cdefghi "
run 0 password_rules "yynAb1!cdefgh
1234567890!
Abcdefghij!
Abcdefghi12
Ab1 cdefghi
 Ab1!cdefghi
$RULE_TRAILING
Ab1!cdefghié
$RULE_VALID
$RULE_VALID"; NAME=password_rules; FB=$FAILURES
[ "$CODE" = 0 ] || fail $NAME "exit $CODE"
assert_contains "$OUT" "Use at least 11 characters, with a letter, a number and a symbol." $NAME "showed rule before entry"
assert_contains "$OUT" "spaces are not symbols" $NAME "rejected space as symbol"
assert_contains "$OUT" "Leave out spaces at the beginning and end." $NAME "rejected edge spaces"
assert_contains "$OUT" "Use printable ASCII letters, numbers, spaces or symbols only." $NAME "rejected non-ASCII"
[ "$(grep -Fc 'Confirm app password (input hidden): ' "$OUT")" = 1 ] || fail $NAME "invalid candidates reached confirmation"
[ "$(state_env "$STATE" paratrooper-web PARATROOPER_APP_TOKEN)" = "$RULE_VALID" ] || fail $NAME "11-character password with internal space was not preserved"
assert_absent "$OUT" "$RULE_VALID" $NAME "password in output"
assert_absent "$LOGFILE" "$RULE_VALID" $NAME "password in log"
[ "$FAILURES" = "$FB" ] && pass $NAME

run 0 blank_then_valid "yyn
$APP_PASSWORD
$APP_PASSWORD"; NAME=blank_then_valid; FB=$FAILURES
[ "$CODE" = 0 ] || fail $NAME "exit $CODE"
assert_contains "$OUT" "That was empty" $NAME "blank rejected"
[ "$FAILURES" = "$FB" ] && pass $NAME

run 0 eof_password "yyn"; NAME=eof_password; FB=$FAILURES
[ "$CODE" != 0 ] || fail $NAME "expected cancellation"
assert_contains "$OUT" "No password, so nothing was set up" $NAME "EOF canceled"
[ "$(writes_in_calls "$STATE")" = 0 ] || fail $NAME "write before password confirmation"
[ "$FAILURES" = "$FB" ] && pass $NAME

run 0 eof_confirmation "yyn$APP_PASSWORD"; NAME=eof_confirmation; FB=$FAILURES
[ "$CODE" != 0 ] || fail $NAME "expected cancellation"
assert_contains "$OUT" "No password, so nothing was set up" $NAME "EOF at confirmation canceled"
[ "$(writes_in_calls "$STATE")" = 0 ] || fail $NAME "write before password confirmation"
[ "$FAILURES" = "$FB" ] && pass $NAME

run 0 debug_flags "$NEW_INPUT" MOCK_BASH_FLAGS=-xva APP_PASSWORD=caller-export-marker; NAME=debug_flags; FB=$FAILURES
[ "$CODE" = 0 ] || fail $NAME "exit $CODE"
[ "$(state_env "$STATE" paratrooper-web PARATROOPER_APP_TOKEN)" = "$APP_PASSWORD" ] || fail $NAME "selected password not stored"
[ "$FAILURES" = "$FB" ] && pass $NAME

# The previous run provides an existing app. Canceling or EOF at the deliberate
# keep step must write nothing and must not ask for a fresh password.
rm -f "$STATE/api_calls.jsonl"
run 1 cancel_existing "yynn"; NAME=cancel_existing; FB=$FAILURES
[ "$CODE" != 0 ] || fail $NAME "expected cancellation"
assert_contains "$OUT" "No resources or passwords were changed" $NAME "cancellation message"
assert_absent "$OUT" "App password (input hidden):" $NAME "unneeded password prompt"
[ "$(writes_in_calls "$STATE")" = 0 ] || fail $NAME "write after cancel"
[ "$FAILURES" = "$FB" ] && pass $NAME

run 1 eof_existing "yyn"; NAME=eof_existing; FB=$FAILURES
[ "$CODE" != 0 ] || fail $NAME "expected cancellation"
[ "$(writes_in_calls "$STATE")" = 0 ] || fail $NAME "write after EOF"
[ "$FAILURES" = "$FB" ] && pass $NAME

# --- the config is the owner's and is never overwritten ---------------------
# Each of these runs a scratch copy of the source with a venv of its own, so the
# shared source and the shared venv above are untouched.
DEFAULT_CONFIG='# Paratrooper deployment configuration - written by install.sh.
# Plain profile: a phone chat with photos, web search and page reading. No site,
# no repository, no GitHub. Edit it and re-deliver with:
#   python -m paratrooper.deploy push config/paratrooper.toml
schema = 1
model = "claude-sonnet-5"
notifications.reply = "Paratrooper replied."
notifications.error = "Paratrooper hit a problem."
uploads.ttl_hours = 1
profile = "plain"'
CFG_SRC="$(mktemp -d -t ptp-cfg-source.XXXXXX)"; make_source "$CFG_SRC"
CFG_VENV="$(mktemp -d -t ptp-cfg-venv.XXXXXX)"

# Missing: written with the plain profile's defaults, once.
rm -f "$CFG_SRC/config/paratrooper.toml"
INSTALL_DIR="$CFG_SRC" run 0 config_missing "$NEW_INPUT" PARATROOPER_INSTALL_VENV="$CFG_VENV"; NAME=config_missing; FB=$FAILURES
[ "$CODE" = 0 ] || fail $NAME "exit $CODE (expected 0)"
assert_contains "$OUT" "Wrote config/paratrooper.toml with the plain profile's defaults." $NAME "said it wrote the config"
assert_absent "$OUT" "Using your config/paratrooper.toml" $NAME "claimed to keep a config that was not there"
[ "$(cat "$CFG_SRC/config/paratrooper.toml")" = "$DEFAULT_CONFIG" ] || fail $NAME "not the plain profile's defaults"
assert_layout "$OUT" $NAME
[ "$FAILURES" = "$FB" ] && pass $NAME

# Present and valid: kept byte for byte, and said so with what it runs.
printf '%s\n# my own edit, kept as it is\n' "$DEFAULT_CONFIG" | sed 's/^model = .*/model = "claude-opus-5-5"/' > "$CFG_SRC/config/paratrooper.toml"
cp "$CFG_SRC/config/paratrooper.toml" "$CFG_SRC/kept.copy"
INSTALL_DIR="$CFG_SRC" run 0 config_kept "$NEW_INPUT" PARATROOPER_INSTALL_VENV="$CFG_VENV"; NAME=config_kept; FB=$FAILURES
[ "$CODE" = 0 ] || fail $NAME "exit $CODE (expected 0)"
cmp -s "$CFG_SRC/config/paratrooper.toml" "$CFG_SRC/kept.copy" || fail $NAME "config changed on disk"
assert_contains "$OUT" "Using your config/paratrooper.toml as it is (model claude-opus-5-5" $NAME "kept the config"
assert_absent "$OUT" "Wrote config/paratrooper.toml" $NAME "claimed to write it"
assert_layout "$OUT" $NAME
[ "$FAILURES" = "$FB" ] && pass $NAME

# Present and invalid: stops after step 0, before any sign in, token or Render
# call, with the validator's own line, and the file is left untouched.
printf '%s\n' "$DEFAULT_CONFIG" | sed 's/^schema = 1/schema = 1\neffort = "loud"/' > "$CFG_SRC/config/paratrooper.toml"
cp "$CFG_SRC/config/paratrooper.toml" "$CFG_SRC/invalid.copy"
INSTALL_DIR="$CFG_SRC" run 0 config_invalid "y" PARATROOPER_INSTALL_VENV="$CFG_VENV"; NAME=config_invalid; FB=$FAILURES
[ "$CODE" != 0 ] || fail $NAME "expected non-zero exit"
assert_contains "$OUT" "config/paratrooper.toml does not pass the check, so nothing was set up:" $NAME "said why"
assert_contains "$OUT" "error:" $NAME "showed the validator's line"
assert_contains "$OUT" "'effort' must be one of" $NAME "named the bad key"
cmp -s "$CFG_SRC/config/paratrooper.toml" "$CFG_SRC/invalid.copy" || fail $NAME "touched the invalid config"
[ ! -e "$STATE/render.calls" ] || fail $NAME "signed in to Render"
[ "$(claude_calls "$STATE")" = 0 ] || fail $NAME "minted a Claude token"
[ ! -e "$STATE/api_calls.jsonl" ] || fail $NAME "called the Render API"
[ "$FAILURES" = "$FB" ] && pass $NAME

# --- Render builds the clone's own branch from its origin remote ------------
# A real local clone with a fake origin URL and a recorded origin/main, never
# fetched. Git runs with no user or system config, so no signing or hook runs.
GITSRC="$(mktemp -d -t ptp-gitsrc.XXXXXX)"; make_source "$GITSRC"
GIT_VENV="$(mktemp -d -t ptp-git-venv.XXXXXX)"
ORIGIN_URL="https://github.com/example/paratrooper-from-origin.git"
git_fixture() {
	GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 git -C "$GITSRC" \
		-c user.name=Fixture -c user.email=fixture@example.invalid -c commit.gpgsign=false \
		-c core.hooksPath=/dev/null "$@" >/dev/null 2>&1
}
git_fixture init -q && git_fixture checkout -q -b main && git_fixture add -A &&
	git_fixture commit -q -m first && git_fixture remote add origin "$ORIGIN_URL" &&
	git_fixture update-ref refs/remotes/origin/main HEAD ||
	fail git_fixture "could not build the local clone"

INSTALL_DIR="$GITSRC" run 0 git_on_main "$NEW_INPUT" PARATROOPER_INSTALL_REPO_URL= PARATROOPER_INSTALL_BRANCH= PARATROOPER_INSTALL_VENV="$GIT_VENV"; NAME=git_on_main; FB=$FAILURES
[ "$CODE" = 0 ] || fail $NAME "exit $CODE (expected 0)"
assert_absent "$OUT" "Deploy main from GitHub anyway?" $NAME "asked although main has the commit"
[ "$(post_field "$STATE" paratrooper-web repo)" = "$ORIGIN_URL" ] || fail $NAME "web not built from the origin remote"
[ "$(post_field "$STATE" paratrooper-worker repo)" = "$ORIGIN_URL" ] || fail $NAME "worker not built from the origin remote"
[ "$(post_field "$STATE" paratrooper-web branch)" = main ] || fail $NAME "web not built from main"
[ "$FAILURES" = "$FB" ] && pass $NAME

# This copy moves past origin/main: Render would build something else, so ask.
printf 'a local change\n' > "$GITSRC/LOCAL_NOTE.txt"
git_fixture add LOCAL_NOTE.txt && git_fixture commit -q -m second || fail git_fixture "could not commit"
INSTALL_DIR="$GITSRC" run 0 git_ahead_stop "yn" PARATROOPER_INSTALL_REPO_URL= PARATROOPER_INSTALL_BRANCH= PARATROOPER_INSTALL_VENV="$GIT_VENV"; NAME=git_ahead_stop; FB=$FAILURES
[ "$CODE" = 0 ] || fail $NAME "exit $CODE (expected 0 on a deliberate stop)"
assert_contains "$OUT" "Render builds Paratrooper from main on GitHub, and main there does not" $NAME "explained the gap"
assert_contains "$OUT" "Deploy main from GitHub anyway? (y / n)" $NAME "asked"
assert_contains "$OUT" "Nothing was set up." $NAME "stopped cleanly"
[ ! -e "$STATE/render.calls" ] || fail $NAME "signed in to Render"
[ ! -e "$STATE/api_calls.jsonl" ] || fail $NAME "called the Render API"
[ "$FAILURES" = "$FB" ] && pass $NAME

INSTALL_DIR="$GITSRC" run 0 git_ahead_continue "yyyn$APP_PASSWORD
$APP_PASSWORD" PARATROOPER_INSTALL_REPO_URL= PARATROOPER_INSTALL_BRANCH= PARATROOPER_INSTALL_VENV="$GIT_VENV"; NAME=git_ahead_continue; FB=$FAILURES
[ "$CODE" = 0 ] || fail $NAME "exit $CODE (expected 0)"
assert_contains "$OUT" "Deploy main from GitHub anyway? (y / n)" $NAME "asked"
assert_contains "$OUT" "Paratrooper is ready!" $NAME "went on after a yes"
[ "$(post_field "$STATE" paratrooper-worker branch)" = main ] || fail $NAME "worker not built from main"
[ "$FAILURES" = "$FB" ] && pass $NAME

# --- an environment built from another clone is rebuilt ---------------------
# GIT_VENV runs the git clone's code. Used from the shared source, it must not be
# reused as is: that would run another copy's provisioner.
run 0 venv_other_clone "$NEW_INPUT" PARATROOPER_INSTALL_VENV="$GIT_VENV"; NAME=venv_other_clone; FB=$FAILURES
[ "$CODE" = 0 ] || fail $NAME "exit $CODE (expected 0)"
assert_contains "$OUT" "uv found." $NAME "rebuilt the environment"
grep -Fqx "$INSTALL_DIR/src" "$GIT_VENV"/lib/python*/site-packages/paratrooper_install.pth ||
	fail $NAME "the rebuilt environment does not point at this copy"
[ "$FAILURES" = "$FB" ] && pass $NAME

echo
if [ "$FAILURES" = 0 ]; then
	echo "all install.sh scenarios passed"
	exit 0
fi
echo "$FAILURES assertion(s) failed"
exit 1
