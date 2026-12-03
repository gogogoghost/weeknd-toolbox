"""Settings broker (sd/overlay/usr/lib/flip/settingsd)."""

import importlib.machinery
import importlib.util
import json
import os
import socket
import stat
import sys
import threading
from pathlib import Path

import pytest

from flip import sd

OVERLAY = Path(sd.SD_SRC) / "overlay"
SCREEN_CONF = "[screen]\nidle_off = 600\nidle_sleep = 900\n"


@pytest.fixture(scope="module")
def settingsd():
    sys.dont_write_bytecode = True  # no __pycache__ in the overlay (it goes on the card)
    loader = importlib.machinery.SourceFileLoader(
        "settingsd", str(OVERLAY / "usr/lib/flip/settingsd"))
    spec = importlib.util.spec_from_loader("settingsd", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


@pytest.fixture
def broker(settingsd, tmp_path):
    (tmp_path / "screen.conf").write_text(SCREEN_CONF)
    restarted = []
    b = settingsd.Broker(etc=str(tmp_path), restart=restarted.append)
    b.restarted = restarted
    return b


def test_list_and_get(broker):
    r = broker.handle({"op": "list"}, admin=False)
    assert r["ok"]
    s = r["settings"]
    assert s["screen.idle_off"] == {"value": 600, "type": "int", "min": 30, "max": 7200,
                                    "confirm": False, "root_only": False}
    assert s["clock.format"]["value"] == "24h"  # clock.conf missing: default
    assert s["clock.format"]["choices"] == ["12h", "24h"]
    assert broker.handle({"op": "get", "key": "screen.idle_sleep"}, False) == \
        {"ok": True, "key": "screen.idle_sleep", "value": 900}


def test_set_writes_and_restarts(broker, tmp_path):
    r = broker.handle({"op": "set", "key": "screen.idle_off", "value": 120}, False)
    assert r == {"ok": True, "changed": {"screen.idle_off": 120}}
    assert "idle_off = 120\n" in (tmp_path / "screen.conf").read_text()
    assert broker.restarted == ["flip-screen.service"]
    assert broker.handle({"op": "get", "key": "screen.idle_off"}, False)["value"] == 120
    assert stat.S_IMODE((tmp_path / "screen.conf").stat().st_mode) == 0o644
    assert sorted(os.listdir(tmp_path)) == ["screen.conf"]  # no temp files left


def test_setting_the_same_value_restarts_nothing(broker):
    r = broker.handle({"op": "set", "key": "screen.idle_off", "value": 600}, False)
    assert r["ok"] and broker.restarted == []


def test_clock_format_has_no_unit(broker, tmp_path):
    r = broker.handle({"op": "set", "key": "clock.format", "value": "12h"}, False)
    assert r == {"ok": True, "changed": {"clock.format": "12h"}}
    assert (tmp_path / "clock.conf").read_text() == "[clock]\nformat = 12h\n"
    assert broker.restarted == []
    bad = broker.handle({"op": "set", "key": "clock.format", "value": "13h"}, False)
    assert not bad["ok"] and "12h, 24h" in bad["error"]


@pytest.mark.parametrize("value", [29, 7201, 0, -5])
def test_out_of_range_is_rejected_not_clamped(broker, tmp_path, value):
    for admin in (False, True):  # the limits hold for root too
        r = broker.handle({"op": "set", "key": "screen.idle_sleep", "value": value}, admin)
        assert r == {"ok": False, "error": "screen.idle_sleep must be between 30 and 7200"}
    assert (tmp_path / "screen.conf").read_text() == SCREEN_CONF


def test_limits_are_inclusive(broker):
    assert broker.handle({"op": "set", "key": "screen.idle_off", "value": 30}, False)["ok"]
    assert broker.handle({"op": "set", "key": "screen.idle_sleep", "value": 7200}, False)["ok"]


def test_sleep_below_screen_off_pulls_screen_off_down(broker, tmp_path):
    r = broker.handle({"op": "set", "key": "screen.idle_sleep", "value": 300}, False)
    assert r["changed"] == {"screen.idle_sleep": 300, "screen.idle_off": 300}
    assert (tmp_path / "screen.conf").read_text() == \
        "[screen]\nidle_off = 300\nidle_sleep = 300\n"
    assert broker.restarted == ["flip-screen.service"]  # once for both


def test_screen_off_above_sleep_pushes_sleep_up(broker, tmp_path):
    r = broker.handle({"op": "set", "key": "screen.idle_off", "value": 1800}, False)
    assert r["changed"] == {"screen.idle_off": 1800, "screen.idle_sleep": 1800}
    vals = broker.values()
    assert vals["screen.idle_off"] == vals["screen.idle_sleep"] == 1800


def test_no_coupling_when_already_consistent(broker):
    r = broker.handle({"op": "set", "key": "screen.idle_sleep", "value": 600}, False)
    assert r["changed"] == {"screen.idle_sleep": 600}


def test_confirm_and_root_only_refused_for_the_agent(settingsd, broker, monkeypatch):
    monkeypatch.setitem(settingsd.SCHEMA["screen.idle_off"], "confirm", True)
    monkeypatch.setitem(settingsd.SCHEMA["clock.format"], "root_only", True)
    r = broker.handle({"op": "set", "key": "screen.idle_off", "value": 60}, admin=False)
    assert not r["ok"] and "confirmation on the phone" in r["error"]
    r = broker.handle({"op": "set", "key": "clock.format", "value": "12h"}, admin=False)
    assert not r["ok"] and "only be changed by admin" in r["error"]
    assert broker.handle({"op": "get", "key": "clock.format"}, False)["ok"]  # still readable
    assert broker.handle({"op": "set", "key": "screen.idle_off", "value": 60}, True)["ok"]
    assert broker.handle({"op": "set", "key": "clock.format", "value": "12h"}, True)["ok"]


def test_comments_and_other_lines_kept(broker, tmp_path):
    conf = OVERLAY / "etc/flip/screen.conf"
    (tmp_path / "screen.conf").write_text(conf.read_text() + "# trailing note\n")
    broker.handle({"op": "set", "key": "screen.idle_off", "value": 45}, False)
    before = conf.read_text().splitlines()
    after = (tmp_path / "screen.conf").read_text().splitlines()
    assert len(after) == len(before) + 1 and after[-1] == "# trailing note"
    changed = [(a, b) for a, b in zip(before, after) if a != b]
    assert len(changed) == 1 and changed[0][1] == "idle_off = 45"


def test_edit_ini_adds_missing_option_and_section(settingsd):
    edit = settingsd.edit_ini
    # option missing: added at the end of its section, before the next one
    text = "# top\n[screen]\nidle_sleep = 900\n\n[other]\nidle_off = 1\n"
    assert edit(text, "screen", "idle_off", 60) == \
        "# top\n[screen]\nidle_sleep = 900\nidle_off = 60\n\n[other]\nidle_off = 1\n"
    # section missing: appended
    assert edit("# only a comment", "clock", "format", "12h") == \
        "# only a comment\n\n[clock]\nformat = 12h\n"
    assert edit("", "clock", "format", "12h") == "[clock]\nformat = 12h\n"
    # an empty section, and a commented-out option that must stay a comment
    assert edit("[clock]\n# format = 24h\n", "clock", "format", "12h") == \
        "[clock]\nformat = 12h\n# format = 24h\n"
    # the other separator and case are recognised
    assert edit("[clock]\nFormat: 24h\n", "clock", "format", "12h") == \
        "[clock]\nformat = 12h\n"


def test_bad_file_values_fall_back(broker, tmp_path):
    (tmp_path / "screen.conf").write_text("[screen]\nidle_off = soon\nidle_sleep = 0\n")
    (tmp_path / "clock.conf").write_text("[clock]\nformat = sundial\n")
    v = broker.values()
    # idle_off falls back to 600, then is lowered to sleep, like `screen` does
    assert v == {"screen.idle_off": 30, "screen.idle_sleep": 30, "clock.format": "24h"}
    (tmp_path / "screen.conf").write_text("not an ini file\n")
    assert broker.values()["screen.idle_off"] == 600
    assert broker.handle({"op": "set", "key": "screen.idle_off", "value": 60}, False)["ok"]


def test_file_values_read_like_screen_reads_them(broker, tmp_path):
    (tmp_path / "screen.conf").write_text("[screen]\nidle_off = 1000\nidle_sleep = 300.7\n")
    v = broker.values()
    assert (v["screen.idle_off"], v["screen.idle_sleep"]) == (300, 300)
    (tmp_path / "screen.conf").write_text("[screen]\nidle_off = nan\nidle_sleep = inf\n")
    v = broker.values()
    assert (v["screen.idle_off"], v["screen.idle_sleep"]) == (600, 900)


@pytest.mark.parametrize("req, error", [
    ([1, 2], "a request must be a JSON object"),
    ({"op": "frob"}, "unknown operation: 'frob'"),
    ({}, "unknown operation: None"),
    ({"op": "get", "key": "screen.brightness"}, "unknown setting: 'screen.brightness'"),
    ({"op": "get", "key": ["x"]}, "unknown setting: ['x']"),
    ({"op": "set", "key": "screen.idle_off"}, "set needs a value"),
    ({"op": "set", "key": "screen.idle_off", "value": "600"},
     "screen.idle_off must be a whole number"),
    ({"op": "set", "key": "screen.idle_off", "value": 600.0},
     "screen.idle_off must be a whole number"),
    ({"op": "set", "key": "screen.idle_off", "value": True},
     "screen.idle_off must be a whole number"),
    ({"op": "set", "key": "clock.format", "value": None}, "clock.format must be one of: 12h, 24h"),
])
def test_bad_requests(broker, req, error):
    assert broker.handle(req, True) == {"ok": False, "error": error}


def test_bad_json(broker):
    assert broker.handle_line(b"{nope", False) == {"ok": False, "error": "not valid JSON"}
    assert broker.handle_line(b"\xff\xfe", False) == {"ok": False, "error": "not valid JSON"}


def test_internal_errors_are_answered(settingsd, tmp_path):
    def boom(unit):
        raise RuntimeError("kaput")
    (tmp_path / "screen.conf").write_text(SCREEN_CONF)
    b = settingsd.Broker(etc=str(tmp_path), restart=boom)
    r = b.handle({"op": "set", "key": "screen.idle_off", "value": 60}, False)
    assert r == {"ok": False, "error": "internal error: kaput"}


def test_defaults_match_the_shipped_conf_files(settingsd, tmp_path):
    shipped = settingsd.Broker(etc=str(OVERLAY / "etc/flip"), restart=None).values()
    assert shipped == settingsd.Broker(etc=str(tmp_path), restart=None).values()
    assert shipped == {k: s["default"] for k, s in settingsd.SCHEMA.items()}


def test_peer_uid(settingsd):
    a, b = socket.socketpair(socket.AF_UNIX)
    with a, b:
        assert settingsd.peer_uid(a) == os.getuid()


@pytest.fixture
def server(settingsd, broker, tmp_path, monkeypatch):
    """settingsd on a temp socket; uids maps a client's local port name to its uid."""
    monkeypatch.setattr(settingsd, "CONN_TIMEOUT", 0.5)
    path = str(tmp_path / "settings.sock")
    lsock = socket.socket(socket.AF_UNIX)
    lsock.bind(path)
    lsock.listen()
    uid = {"value": 1000}
    t = threading.Thread(target=settingsd.serve, args=(lsock, broker, 0.3),
                         kwargs={"uid_of": lambda conn: uid["value"]})
    t.start()

    def connect():
        c = socket.socket(socket.AF_UNIX)
        c.connect(path)
        c.settimeout(5)
        return c

    yield connect, uid, t
    t.join(timeout=5)
    assert not t.is_alive()
    lsock.close()


def ask(conn, *reqs):
    for r in reqs:
        conn.sendall((r if isinstance(r, bytes) else json.dumps(r).encode()) + b"\n")
    f = conn.makefile("rb")
    return [json.loads(f.readline()) for _ in reqs]


def test_server_answers_several_requests_per_connection(server):
    connect, uid, _ = server
    with connect() as c:
        c.sendall(b"\n")  # blank lines get no answer
        r = ask(c, {"op": "get", "key": "screen.idle_off"}, b"garbage",
                {"op": "set", "key": "screen.idle_sleep", "value": 100})
    assert r[0]["value"] == 600
    assert r[1] == {"ok": False, "error": "not valid JSON"}
    assert r[2]["changed"] == {"screen.idle_sleep": 100, "screen.idle_off": 100}


def test_server_identifies_admin_by_uid(settingsd, server, monkeypatch):
    connect, uid, _ = server
    monkeypatch.setitem(settingsd.SCHEMA["clock.format"], "confirm", True)
    req = {"op": "set", "key": "clock.format", "value": "12h"}
    with connect() as c:
        assert not ask(c, req)[0]["ok"]
    uid["value"] = 0
    with connect() as c:
        assert ask(c, req)[0] == {"ok": True, "changed": {"clock.format": "12h"}}


def test_server_caps_line_length(settingsd, server):
    connect, _, _ = server
    with connect() as c:
        c.sendall(b"x" * (settingsd.MAX_LINE + 10))
        f = c.makefile("rb")
        assert "longer than" in json.loads(f.readline())["error"]
        assert f.readline() == b""  # and hangs up


def test_server_drops_silent_connections_then_exits(server):
    connect, _, t = server
    c = connect()
    c.sendall(b'{"op": "li')  # never finished
    t.join(timeout=5)  # CONN_TIMEOUT (0.5 s) closes it, then idle exit
    assert not t.is_alive()
    assert c.recv(10) == b""
    c.close()


def test_listening_socket_needs_systemd(settingsd, monkeypatch):
    monkeypatch.delenv("LISTEN_PID", raising=False)
    assert settingsd.listening_socket() is None
    monkeypatch.setenv("LISTEN_PID", str(os.getpid()))
    monkeypatch.setenv("LISTEN_FDS", "0")
    assert settingsd.listening_socket() is None


def test_program_file(settingsd):
    p = OVERLAY / "usr/lib/flip/settingsd"
    assert p.stat().st_mode & 0o111
    assert p.read_text().startswith("#!/usr/bin/python3 -I\n")


def test_units_and_setup():
    units = OVERLAY / "etc/systemd/system"
    sock = (units / "flip-settings.socket").read_text().splitlines()
    for line in ["ListenStream=/run/flip/settings.sock", "SocketUser=root",
                 "SocketGroup=flip-settings", "SocketMode=0660", "Accept=no",
                 "WantedBy=sockets.target"]:
        assert line in sock
    svc = (units / "flip-settings.service").read_text().splitlines()
    assert "ExecStart=/usr/lib/flip/settingsd" in svc
    assert "ReadWritePaths=/etc/flip" in svc
    assert not any(l.startswith(("User=", "DynamicUser=", "[Install]")) for l in svc)
    setup = (Path(sd.SD_SRC) / "setup.sh").read_text()
    assert "groupadd --system flip-settings" in setup
    useradd = next(l for l in setup.splitlines() if l.startswith("groups="))
    assert "flip-settings" in useradd
    assert "flip-settings.socket" in setup
    assert setup.index("groupadd --system flip-settings") < setup.index("useradd")
