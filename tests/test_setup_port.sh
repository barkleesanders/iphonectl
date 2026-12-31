#!/usr/bin/env bash
# Tests that `iphonectl-setup up` / `forward` record the forwarded local port in
# $STATE_DIR/port (so bin/controlphone talks to the right WDA port) and that
# `iphonectl-setup down` removes it.
#
# No phone, Xcode or go-ios is needed: each test runs with a temporary HOME,
# stub `go-ios` and `xcrun` programs first on PATH, and a small local HTTP
# server standing in for WebDriverAgent on the forwarded port.
#
#   bash tests/test_setup_port.sh
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SETUP="$ROOT/bin/iphonectl-setup"
CONTROLPHONE="$ROOT/bin/controlphone"
PY="$(command -v python3)"

# Local requests must never go through an outside HTTP proxy.
export NO_PROXY="127.0.0.1,localhost${NO_PROXY:+,$NO_PROXY}"
export no_proxy="127.0.0.1,localhost${no_proxy:+,$no_proxy}"

PASS=0 FAIL=0 SKIP=0
WORK="$(mktemp -d "${TMPDIR:-/tmp}/iphonectl-port-test.XXXXXX")"
SERVER_PID=""

cleanup() {
  stop_server
  # Stop any stub runwda/forward processes a test left behind.
  local f
  for f in "$WORK"/*/home/.config/iphonectl/*.pid; do
    [ -f "$f" ] && kill "$(cat "$f")" 2>/dev/null
  done
  rm -rf "$WORK"
}
trap cleanup EXIT

pass() { PASS=$((PASS + 1)); printf 'ok   - %s\n' "$1"; }
fail() { FAIL=$((FAIL + 1)); printf 'FAIL - %s\n' "$1"; [ -n "${2:-}" ] && printf '       %s\n' "$2"; }
skip() { SKIP=$((SKIP + 1)); printf 'skip - %s (%s)\n' "$1" "$2"; }

port_free() { ! (exec 3<>"/dev/tcp/127.0.0.1/$1") 2>/dev/null; }

# A free local port that is not 8102, controlphone's fallback when the port
# file is missing (picking 8102 would let a broken setup pass).
free_port() {
  local p
  while :; do
    p="$("$PY" -I -c 'import socket;s=socket.socket();s.bind(("127.0.0.1",0));print(s.getsockname()[1]);s.close()')"
    [ "$p" != 8102 ] && { printf '%s\n' "$p"; return; }
  done
}

# ---- fixtures --------------------------------------------------------------
# new_case NAME: makes $CASE/{home,bin} with stub go-ios + xcrun and sets HOME,
# GOIOS and PATH for the commands run after it.
new_case() {
  CASE="$WORK/$1"
  mkdir -p "$CASE/home" "$CASE/bin"
  cat >"$CASE/bin/go-ios" <<'EOF'
#!/usr/bin/env bash
# stub go-ios: just enough for iphonectl-setup preflight/run/forward
case "${1:-}" in
  version) echo "go-ios stub 0.0.0" ;;
  list)    echo "00008150-0001234567890ABC" ;;
  runwda|forward) exec sleep 300 ;;
  *) exit 0 ;;
esac
EOF
  cat >"$CASE/bin/xcrun" <<'EOF'
#!/usr/bin/env bash
# stub xcrun
case "${1:-}" in
  --version) echo "xcrun version 70 (stub)" ;;
  *) exit 0 ;;
esac
EOF
  chmod +x "$CASE/bin/go-ios" "$CASE/bin/xcrun"
  export HOME="$CASE/home"
  export GOIOS="$CASE/bin/go-ios"
  export PATH="$CASE/bin:$ORIG_PATH"
  unset IPHONECTL_PORT IPHONECTL_STATE_DIR IPHONECTL_LOG_DIR IPHONECTL_UDID IPHONECTL_HOST
  STATE="$HOME/.config/iphonectl"
}

# start_server PORT: fake WebDriverAgent on 127.0.0.1:PORT. Every request is
# appended to $CASE/requests.log as "METHOD PATH".
start_server() {
  local port="$1"
  "$PY" -I "$WORK/fake_wda.py" "$port" "$CASE/requests.log" >"$CASE/server.log" 2>&1 &
  SERVER_PID=$!
  local i
  for i in $(seq 1 50); do
    curl -fsS -m 1 "http://127.0.0.1:$port/status" >/dev/null 2>&1 && { : >"$CASE/requests.log"; return 0; }
    sleep 0.1
  done
  echo "fake WDA did not start on $port" >&2
  return 1
}
stop_server() {
  if [ -n "$SERVER_PID" ]; then kill "$SERVER_PID" 2>/dev/null; wait "$SERVER_PID" 2>/dev/null; SERVER_PID=""; fi
}

cat >"$WORK/fake_wda.py" <<'EOF'
import json, sys
from http.server import BaseHTTPRequestHandler, HTTPServer

PORT, LOG = int(sys.argv[1]), sys.argv[2]
SID = "SID-TEST"

class H(BaseHTTPRequestHandler):
    def _send(self, value):
        body = json.dumps({"value": value, "sessionId": SID}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _log(self):
        with open(LOG, "a") as f:
            f.write(f"{self.command} {self.path}\n")

    def do_GET(self):
        self._log()
        if self.path == "/status":
            return self._send({"ready": True})
        if self.path == "/wda/locked":
            return self._send(False)
        if self.path == "/wda/activeAppInfo":
            return self._send({"bundleId": "com.apple.springboard"})
        self.send_error(404)

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n:
            self.rfile.read(n)
        self._log()
        if self.path == "/session":
            return self._send({"sessionId": SID, "capabilities": {}})
        if self.path.startswith(f"/session/{SID}/"):
            return self._send(None)
        self.send_error(404)

    def log_message(self, *a):
        pass

HTTPServer(("127.0.0.1", PORT), H).serve_forever()
EOF

ORIG_PATH="$PATH"

# ---- tests -----------------------------------------------------------------

# 1. The documented default: `up` on 8100, then a tap reaches that WDA.
test_up_default_port_then_tap() {
  local name="up with the default port 8100 records it and controlphone tap reaches WDA"
  if ! port_free 8100; then skip "$name" "port 8100 is in use on this machine"; return; fi
  new_case default
  start_server 8100 || { fail "$name" "server did not start"; return; }
  local out
  if ! out="$("$SETUP" up 2>&1)"; then fail "$name" "iphonectl-setup up failed: $out"; stop_server; return; fi
  local rec; rec="$(cat "$STATE/port" 2>/dev/null || echo '<missing>')"
  if [ "$rec" != 8100 ]; then fail "$name" "port file holds '$rec', expected 8100"; stop_server; return; fi
  if ! out="$("$CONTROLPHONE" tap 10 20 2>&1)"; then fail "$name" "controlphone tap failed: $out"; stop_server; return; fi
  if ! grep -q '^POST /session/SID-TEST/wda/tap$' "$CASE/requests.log"; then
    fail "$name" "the fake WDA on 8100 never received the tap"; stop_server; return
  fi
  "$SETUP" down >/dev/null 2>&1
  stop_server
  pass "$name"
}

# 2. IPHONECTL_PORT: the custom local port is what gets recorded and used.
test_up_custom_port_then_tap() {
  local name="up with IPHONECTL_PORT records that port and controlphone tap reaches WDA"
  new_case custom
  local port; port="$(free_port)"
  start_server "$port" || { fail "$name" "server did not start"; return; }
  local out
  if ! out="$(IPHONECTL_PORT="$port" "$SETUP" up 2>&1)"; then fail "$name" "iphonectl-setup up failed: $out"; stop_server; return; fi
  local rec; rec="$(cat "$STATE/port" 2>/dev/null || echo '<missing>')"
  if [ "$rec" != "$port" ]; then fail "$name" "port file holds '$rec', expected $port"; stop_server; return; fi
  if ! out="$("$CONTROLPHONE" tap 10 20 2>&1)"; then fail "$name" "controlphone tap failed: $out"; stop_server; return; fi
  grep -q '^POST /session/SID-TEST/wda/tap$' "$CASE/requests.log" || { fail "$name" "WDA never received the tap"; stop_server; return; }
  IPHONECTL_PORT="$port" "$SETUP" down >/dev/null 2>&1
  stop_server
  pass "$name"
}

# 3. `forward` replaces an old value left in the port file.
test_forward_replaces_stale_port() {
  local name="forward replaces an old value in the port file"
  new_case stale
  mkdir -p "$STATE"
  printf '8117\n' >"$STATE/port"
  local port; port="$(free_port)"
  local out
  if ! out="$(IPHONECTL_PORT="$port" "$SETUP" forward 2>&1)"; then fail "$name" "forward failed: $out"; return; fi
  local rec; rec="$(cat "$STATE/port" 2>/dev/null || echo '<missing>')"
  "$SETUP" down >/dev/null 2>&1
  if [ "$rec" = "$port" ]; then pass "$name"; else fail "$name" "port file holds '$rec', expected $port"; fi
}

# 4. `down` removes the port file, and a later tap does not reach the old WDA.
test_down_removes_port_file() {
  local name="down removes the port file so a later run cannot use a stale port"
  new_case down
  local port; port="$(free_port)"
  start_server "$port" || { fail "$name" "server did not start"; return; }
  local out
  if ! out="$(IPHONECTL_PORT="$port" "$SETUP" up 2>&1)"; then fail "$name" "iphonectl-setup up failed: $out"; stop_server; return; fi
  [ -f "$STATE/port" ] || { fail "$name" "no port file after up"; stop_server; return; }
  "$SETUP" down >/dev/null 2>&1
  if [ -e "$STATE/port" ]; then fail "$name" "port file still there after down: $(cat "$STATE/port")"; stop_server; return; fi
  : >"$CASE/requests.log"
  "$CONTROLPHONE" tap 10 20 >/dev/null 2>&1
  if grep -q 'wda/tap' "$CASE/requests.log"; then fail "$name" "a tap after down still reached the old port $port"; stop_server; return; fi
  stop_server
  pass "$name"
}

# 5. `down` with no port file (nothing was ever brought up) still succeeds.
test_down_without_port_file() {
  local name="down succeeds when there is no port file"
  new_case noport
  if "$SETUP" down >/dev/null 2>&1 && [ ! -e "$STATE/port" ]; then pass "$name"; else fail "$name" "down failed or left a port file"; fi
}

test_up_default_port_then_tap
test_up_custom_port_then_tap
test_forward_replaces_stale_port
test_down_removes_port_file
test_down_without_port_file

printf '\n%d passed, %d failed, %d skipped\n' "$PASS" "$FAIL" "$SKIP"
[ "$FAIL" -eq 0 ]
