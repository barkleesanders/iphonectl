"""Tests for the tap / swipe / type safety gate in bin/controlphone.

The real script runs under bash with a stub `curl` first on PATH and a
temporary HOME, so no phone, WDA or network is needed. The stub answers WDA
GET requests from a per-test table and logs every call, so the tests can
check that a refused command never POSTs tap, drag or keys.
"""
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "bin" / "controlphone"
SID = "SID123"
PORT = "8102"
BASE = f"http://127.0.0.1:{PORT}"
ELEMENT_ID = "EL-42"
SECRET = "hunter2-SECRET-do-not-print"

STUB_CURL = r'''#!PYTHON
import json, os, sys
here = os.path.dirname(os.path.abspath(__file__))
args = sys.argv[1:]
method, url, data = "GET", None, None
i = 0
while i < len(args):
    a = args[i]
    if a == "-X":
        method = args[i + 1]; i += 2; continue
    if a in ("-d", "--data", "-H", "-m"):
        if a == "-d" or a == "--data":
            data = args[i + 1]
        i += 2; continue
    if a.startswith("http://") or a.startswith("https://"):
        url = a
    i += 1
with open(os.path.join(here, "calls.log"), "a") as f:
    f.write(json.dumps({"method": method, "url": url, "data": data}) + "\n")
with open(os.path.join(here, "responses.json")) as f:
    table = json.load(f)
r = table.get(f"{method} {url}")
if r is None:
    if method == "POST":
        r = {"body": '{"value":null}'}
    else:
        sys.stderr.write("curl: (22) The requested URL returned error: 404\n")
        sys.exit(22)
if r.get("exit", 0):
    sys.stderr.write("curl: (7) Failed to connect\n")
    sys.exit(r["exit"])
sys.stdout.write(r.get("body", ""))
'''.replace("#!PYTHON", "#!" + sys.executable)


def ok(value):
    return {"body": json.dumps({"value": value, "sessionId": SID})}


def normal_screen(app="com.example.notes", locked=False, field="XCUIElementTypeTextField"):
    return {
        f"GET {BASE}/wda/locked": ok(locked),
        f"GET {BASE}/wda/activeAppInfo": ok({"bundleId": app, "name": "x", "pid": 1}),
        f"GET {BASE}/session/{SID}/element/active": ok(
            {"ELEMENT": ELEMENT_ID, "element-6066-11e4-a52e-4f735466cecf": ELEMENT_ID}
        ),
        f"GET {BASE}/session/{SID}/element/{ELEMENT_ID}/attribute/type": ok(field),
    }


class Phone:
    def __init__(self, tmp_path):
        self.home = tmp_path / "home"
        cfg = self.home / ".config" / "iphonectl"
        cfg.mkdir(parents=True)
        (cfg / "session-id").write_text(SID)
        (cfg / "port").write_text(PORT)
        self.stub = tmp_path / "stubbin"
        self.stub.mkdir()
        curl = self.stub / "curl"
        curl.write_text(STUB_CURL)
        curl.chmod(curl.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        self.set_screen(normal_screen())

    def set_screen(self, table):
        (self.stub / "responses.json").write_text(json.dumps(table))

    def calls(self):
        log = self.stub / "calls.log"
        if not log.exists():
            return []
        return [json.loads(line) for line in log.read_text().splitlines()]

    def posts(self):
        return [c for c in self.calls() if c["method"] == "POST"]

    def run(self, *args, extra_env=None):
        env = {
            "PATH": f"{self.stub}{os.pathsep}{os.environ.get('PATH', '/usr/bin:/bin')}",
            "HOME": str(self.home),
            "LANG": "C.UTF-8",
        }
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            ["bash", str(SCRIPT), *args],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )


@pytest.fixture
def phone(tmp_path):
    return Phone(tmp_path)


def typed_text(post):
    return "".join(json.loads(post["data"])["value"])


def assert_no_action_post(phone):
    assert phone.posts() == [], phone.posts()


# --- rule 5: ordinary apps work as before -----------------------------------

def test_tap_ordinary_app_goes_through(phone):
    r = phone.run("tap", "100", "200")
    assert r.returncode == 0, r.stderr
    assert "tapped 100,200" in r.stdout
    posts = phone.posts()
    assert len(posts) == 1
    assert posts[0]["url"] == f"{BASE}/session/{SID}/wda/tap"
    assert json.loads(posts[0]["data"]) == {"x": 100, "y": 200}


def test_swipe_ordinary_app_goes_through(phone):
    r = phone.run("swipe", "10", "20", "30", "40")
    assert r.returncode == 0, r.stderr
    posts = phone.posts()
    assert [p["url"] for p in posts] == [f"{BASE}/session/{SID}/wda/dragfromtoforduration"]
    assert json.loads(posts[0]["data"]) == {
        "fromX": 10, "fromY": 20, "toX": 30, "toY": 40, "duration": 0.3}


def test_type_ordinary_field_goes_through(phone):
    r = phone.run("type", "hello", "world")
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == "typed"
    posts = phone.posts()
    assert [p["url"] for p in posts] == [f"{BASE}/session/{SID}/wda/keys"]
    assert typed_text(posts[0]) == "hello world"


def test_gate_reads_lock_app_and_focused_field(phone):
    phone.run("type", "hi")
    gets = [c["url"] for c in phone.calls() if c["method"] == "GET"]
    assert f"{BASE}/wda/locked" in gets
    assert f"{BASE}/wda/activeAppInfo" in gets
    assert f"{BASE}/session/{SID}/element/active" in gets
    assert f"{BASE}/session/{SID}/element/{ELEMENT_ID}/attribute/type" in gets


def test_tap_on_locked_phone_is_not_blocked(phone):
    # Only type is gated on the lock; tap/swipe keep working (e.g. to wake the phone).
    phone.set_screen(normal_screen(locked=True))
    r = phone.run("tap", "1", "2")
    assert r.returncode == 0, r.stderr
    assert len(phone.posts()) == 1


# --- rule 1: type on a locked phone is always refused -----------------------

@pytest.mark.parametrize("confirm", [False, True])
def test_type_on_locked_phone_refused_without_override(phone, confirm):
    phone.set_screen(normal_screen(locked=True))
    args = ["type"] + (["--confirm"] if confirm else []) + [SECRET]
    r = phone.run(*args)
    assert r.returncode == 4
    assert "locked" in r.stderr
    assert_no_action_post(phone)
    assert SECRET not in r.stdout + r.stderr


# --- rule 2: secure field and protected apps need --confirm -----------------

def test_type_into_secure_field_needs_confirm(phone):
    phone.set_screen(normal_screen(field="XCUIElementTypeSecureTextField"))
    r = phone.run("type", SECRET)
    assert r.returncode == 3
    assert "secure" in r.stderr
    assert "--confirm" in r.stderr
    assert_no_action_post(phone)
    assert SECRET not in r.stdout + r.stderr


def test_type_into_secure_field_with_confirm_is_sent(phone):
    phone.set_screen(normal_screen(field="XCUIElementTypeSecureTextField"))
    r = phone.run("type", "--confirm", SECRET)
    assert r.returncode == 0, r.stderr
    posts = phone.posts()
    assert len(posts) == 1
    assert typed_text(posts[0]) == SECRET
    assert SECRET not in r.stdout + r.stderr


@pytest.mark.parametrize("app", [
    "com.apple.Passbook",
    "com.apple.PassbookUIService",
    "COM.APPLE.PASSBOOK",
])
@pytest.mark.parametrize("cmd", [
    ["tap", "5", "6"],
    ["swipe", "1", "2", "3", "4"],
    ["type", SECRET],
])
def test_protected_app_in_front_needs_confirm(phone, app, cmd):
    phone.set_screen(normal_screen(app=app))
    r = phone.run(*cmd)
    assert r.returncode == 3
    assert app in r.stderr
    assert "--confirm" in r.stderr
    assert_no_action_post(phone)
    assert SECRET not in r.stdout + r.stderr


@pytest.mark.parametrize("cmd,endpoint", [
    (["tap", "--confirm", "5", "6"], "/wda/tap"),
    (["swipe", "1", "2", "3", "4", "--confirm"], "/wda/dragfromtoforduration"),
    (["type", "--confirm", "pay now"], "/wda/keys"),
])
def test_protected_app_with_confirm_is_sent(phone, cmd, endpoint):
    phone.set_screen(normal_screen(app="com.apple.PassbookUIService"))
    r = phone.run(*cmd)
    assert r.returncode == 0, r.stderr
    assert [p["url"] for p in phone.posts()] == [f"{BASE}/session/{SID}{endpoint}"]


def test_protected_apps_env_extends_list(phone):
    phone.set_screen(normal_screen(app="com.example.mybank"))
    r = phone.run("tap", "1", "2", extra_env={
        "CONTROLPHONE_PROTECTED_APPS": "com.other.app, com.example.mybank"})
    assert r.returncode == 3
    assert "com.example.mybank" in r.stderr
    assert_no_action_post(phone)


def test_protected_apps_env_keeps_builtin_list(phone):
    phone.set_screen(normal_screen(app="com.apple.Passbook"))
    r = phone.run("tap", "1", "2", extra_env={"CONTROLPHONE_PROTECTED_APPS": "com.example.mybank"})
    assert r.returncode == 3
    assert_no_action_post(phone)


# --- rule 3: fail closed when a check cannot be read ------------------------

def broken(table, key, how):
    if how == "missing":
        table.pop(key)
    elif how == "garbage":
        table[key] = {"body": "<html>not json</html>"}
    elif how == "down":
        table[key] = {"exit": 7}
    elif how == "wrong-shape":
        table[key] = ok({"unexpected": True})
    return table


@pytest.mark.parametrize("how", ["missing", "garbage", "down", "wrong-shape"])
@pytest.mark.parametrize("cmd", [["tap", "1", "2"], ["swipe", "1", "2", "3", "4"]])
def test_unreadable_lock_state_refuses_tap_and_swipe(phone, how, cmd):
    phone.set_screen(broken(normal_screen(), f"GET {BASE}/wda/locked", how))
    r = phone.run(*cmd)
    assert r.returncode == 3
    assert "lock state" in r.stderr
    assert_no_action_post(phone)


@pytest.mark.parametrize("confirm", [False, True])
def test_unreadable_lock_state_refuses_type_without_override(phone, confirm):
    phone.set_screen(broken(normal_screen(), f"GET {BASE}/wda/locked", "down"))
    r = phone.run("type", *(["--confirm"] if confirm else []), SECRET)
    assert r.returncode == 4
    assert "lock state" in r.stderr
    assert_no_action_post(phone)
    assert SECRET not in r.stdout + r.stderr


def test_unreadable_lock_state_tap_with_confirm_is_sent(phone):
    phone.set_screen(broken(normal_screen(), f"GET {BASE}/wda/locked", "down"))
    r = phone.run("tap", "--confirm", "1", "2")
    assert r.returncode == 0, r.stderr
    assert len(phone.posts()) == 1


@pytest.mark.parametrize("how", ["missing", "garbage", "down", "wrong-shape"])
@pytest.mark.parametrize("cmd", [["tap", "1", "2"], ["swipe", "1", "2", "3", "4"], ["type", SECRET]])
def test_unreadable_foreground_app_refuses(phone, how, cmd):
    phone.set_screen(broken(normal_screen(), f"GET {BASE}/wda/activeAppInfo", how))
    r = phone.run(*cmd)
    assert r.returncode == 3
    assert "foreground app" in r.stderr
    assert_no_action_post(phone)
    assert SECRET not in r.stdout + r.stderr


def test_empty_bundle_id_counts_as_unreadable(phone):
    table = normal_screen()
    table[f"GET {BASE}/wda/activeAppInfo"] = ok({"bundleId": ""})
    phone.set_screen(table)
    r = phone.run("tap", "1", "2")
    assert r.returncode == 3
    assert "foreground app" in r.stderr
    assert_no_action_post(phone)


@pytest.mark.parametrize("key", [
    f"GET {BASE}/session/{SID}/element/active",
    f"GET {BASE}/session/{SID}/element/{ELEMENT_ID}/attribute/type",
])
@pytest.mark.parametrize("how", ["missing", "garbage", "down", "wrong-shape"])
def test_unreadable_focused_field_refuses_type(phone, key, how):
    phone.set_screen(broken(normal_screen(), key, how))
    r = phone.run("type", SECRET)
    assert r.returncode == 3
    assert "focused field" in r.stderr
    assert_no_action_post(phone)
    assert SECRET not in r.stdout + r.stderr


def test_unreadable_focused_field_type_with_confirm_is_sent(phone):
    phone.set_screen(broken(normal_screen(), f"GET {BASE}/session/{SID}/element/active", "down"))
    r = phone.run("type", "--confirm", "abc")
    assert r.returncode == 0, r.stderr
    assert typed_text(phone.posts()[0]) == "abc"


def test_w3c_only_element_reply_is_read(phone):
    # A WDA that answers with only the W3C WebDriver element key (no legacy ELEMENT).
    table = normal_screen()
    table[f"GET {BASE}/session/{SID}/element/active"] = ok(
        {"element-6066-11e4-a52e-4f735466cecf": ELEMENT_ID})
    phone.set_screen(table)
    r = phone.run("type", "abc")
    assert r.returncode == 0, r.stderr
    assert typed_text(phone.posts()[0]) == "abc"


def test_unsafe_element_id_is_not_used_in_url(phone):
    table = normal_screen()
    table[f"GET {BASE}/session/{SID}/element/active"] = ok({"ELEMENT": "../../wda/tap"})
    phone.set_screen(table)
    r = phone.run("type", "abc")
    assert r.returncode == 3
    assert not any("../" in (c["url"] or "") for c in phone.calls())
    assert_no_action_post(phone)


def test_no_session_still_dies_before_any_call(phone):
    (phone.home / ".config" / "iphonectl" / "session-id").unlink()
    r = phone.run("tap", "1", "2")
    assert r.returncode == 1
    assert "needs Path B" in r.stderr
    assert phone.calls() == []


# --- rule 4: --confirm is per call, never typed, never from env ---------------

@pytest.mark.parametrize("env", [
    {"CONFIRM": "1"},
    {"CONTROLPHONE_CONFIRM": "1"},
    {"CONTROLPHONE_CONFIRM": "--confirm"},
    {"CONTROLPHONE_ARGS": "--confirm"},
    {"GATE_ARGS": "--confirm"},
])
def test_confirm_cannot_be_set_by_env(phone, env):
    phone.set_screen(normal_screen(app="com.apple.Passbook"))
    r = phone.run("tap", "1", "2", extra_env=env)
    assert r.returncode == 3
    assert_no_action_post(phone)


def test_confirm_does_not_persist_between_calls(phone):
    phone.set_screen(normal_screen(app="com.apple.Passbook"))
    before = sorted(p.relative_to(phone.home) for p in phone.home.rglob("*"))
    r1 = phone.run("tap", "--confirm", "1", "2")
    assert r1.returncode == 0, r1.stderr
    after = sorted(p.relative_to(phone.home) for p in phone.home.rglob("*"))
    assert before == after  # nothing written that could carry the confirmation over
    r2 = phone.run("tap", "1", "2")
    assert r2.returncode == 3
    assert len(phone.posts()) == 1  # only the confirmed call was sent


@pytest.mark.parametrize("args", [
    ["--confirm", "hello"],
    ["hello", "--confirm"],
    ["hel", "--confirm", "lo"],
])
def test_confirm_is_never_typed(phone, args):
    phone.set_screen(normal_screen(field="XCUIElementTypeSecureTextField"))
    r = phone.run("type", *args)
    assert r.returncode == 0, r.stderr
    text = typed_text(phone.posts()[0])
    assert "--confirm" not in text
    assert "confirm" not in text


def test_double_dash_types_literal_text_without_confirming(phone):
    r = phone.run("type", "--", "--confirm")
    assert r.returncode == 0, r.stderr
    assert typed_text(phone.posts()[0]) == "--confirm"

    phone.set_screen(normal_screen(field="XCUIElementTypeSecureTextField"))
    r = phone.run("type", "--", "--confirm")
    assert r.returncode == 3  # a literal "--confirm" after "--" confirms nothing
    assert len(phone.posts()) == 1


def test_secret_never_printed_on_success_either(phone):
    r = phone.run("type", SECRET)
    assert r.returncode == 0
    assert SECRET not in r.stdout + r.stderr


# --- usage -------------------------------------------------------------------

def test_usage_documents_the_gate(phone):
    r = phone.run("help")
    assert r.returncode == 0
    for needle in ("--confirm", "CONTROLPHONE_PROTECTED_APPS", "exit 3", "exit 4", "swipe"):
        assert needle in r.stdout
