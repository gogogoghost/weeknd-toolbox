"""Model broker (sd/overlay/usr/lib/flip/modeld) and its test client model-ask,
against a fake Together server on localhost (no real network)."""

import http.client
import http.server
import importlib.machinery
import importlib.util
import io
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
KEY = "tgp_v1_FAKEKEYfor-tests-0123456789"  # made up


def load(name):
    sys.dont_write_bytecode = True  # no __pycache__ in the overlay (it goes on the card)
    loader = importlib.machinery.SourceFileLoader(
        name.replace("-", "_"), str(OVERLAY / "usr/lib/flip" / name))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def modeld():
    return load("modeld")


@pytest.fixture(scope="module")
def model_ask():
    return load("model-ask")


# --- the fake Together ----------------------------------------------------

class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        self.server.requests.append(
            {"path": self.path, "headers": dict(self.headers), "body": body})
        self.server.script(self)

    def log_message(self, *args):
        pass

    def stream(self, events):
        """Answer 200 with server-sent events, one HTTP chunk each. An event is
        a dict (sent as JSON), raw bytes, or a callable run in between."""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        for ev in events:
            if callable(ev):
                ev()
                continue
            data = ev if isinstance(ev, bytes) else b"data: " + json.dumps(ev).encode() + b"\n\n"
            self.wfile.write(b"%x\r\n%s\r\n" % (len(data), data))
            self.wfile.flush()
        self.wfile.write(b"0\r\n\r\n")

    def fail(self, status, body):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def chunk(delta=None, finish=None, usage=None, choices=True):
    c = {"id": "x", "object": "chat.completion.chunk",
         "choices": [{"index": 0, "delta": delta or {}, "finish_reason": finish}]
         if choices else []}
    if usage:
        c["usage"] = usage
    return c


USAGE = {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15,
         "prompt_tokens_details": {"cached_tokens": 8}}
HELLO = [chunk({"role": "assistant", "content": ""}), chunk({"content": "Hel"}),
         chunk({"content": "lo"}), chunk(finish="stop"),
         chunk(usage=USAGE, choices=False), b"data: [DONE]\n\n"]


@pytest.fixture
def together():
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    srv.daemon_threads = True
    srv.requests = []
    srv.script = lambda h: h.stream(HELLO)
    t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01})
    t.start()
    yield srv
    srv.shutdown()
    t.join()
    srv.server_close()


@pytest.fixture
def day():
    return {"value": "2026-12-03"}


@pytest.fixture
def broker(modeld, together, tmp_path, day):
    cred = tmp_path / "cred"
    cred.mkdir()
    (cred / "together-key").write_text(KEY + "\n")
    state = tmp_path / "state"
    state.mkdir()
    dialled = []

    def connect(host, port, timeout):
        dialled.append((host, port))
        return http.client.HTTPConnection("127.0.0.1", together.server_address[1],
                                          timeout=timeout)

    b = modeld.Broker(conf=modeld.load_config(str(OVERLAY / "etc/flip/model.conf")),
                      state_dir=str(state), cred_dir=str(cred), connect=connect,
                      today=lambda: day["value"])
    b.dialled = dialled
    return b


def call(broker, req, uid=1000):
    """The replies to one request (a dict, or the raw line as bytes)."""
    out = []
    line = req if isinstance(req, bytes) else json.dumps(req).encode()
    broker.handle_line(line, out.append, uid)
    return out


def chat(**extra):
    return {"op": "chat", "model": "flash",
            "messages": [{"role": "user", "content": "hi"}], **extra}


def sent(together):
    return json.loads(together.requests[-1]["body"])


# --- the protocol ---------------------------------------------------------

def test_models(broker):
    [r] = call(broker, {"op": "models"})
    assert r == {"ok": True,
                 "models": {"flash": "zai-org/GLM-5.3-Flash", "full": "zai-org/GLM-5.3"},
                 "limits": {"max_tokens": 16384, "daily_tokens": 2000000,
                            "max_request_bytes": 2 * 1024 * 1024},
                 "used_today": 0}


def test_chat_streams_and_finishes(broker, together):
    r = call(broker, chat())
    assert r == [{"ok": True, "delta": {"role": "assistant", "content": ""}},
                 {"ok": True, "delta": {"content": "Hel"}},
                 {"ok": True, "delta": {"content": "lo"}},
                 {"ok": True, "done": True, "finish_reason": "stop", "usage": USAGE}]
    req = together.requests[-1]
    assert req["path"] == "/v1/chat/completions"
    assert req["headers"]["Authorization"] == f"Bearer {KEY}"
    assert req["headers"]["Content-Type"] == "application/json"
    assert broker.dialled == [("api.together.xyz", 443)]
    body = sent(together)
    assert body == {"model": "zai-org/GLM-5.3-Flash", "stream": True,
                    "stream_options": {"include_usage": True}, "max_tokens": 16384,
                    "messages": [{"role": "user", "content": "hi"}]}


def test_full_model_and_passthrough_fields(broker, together):
    extra = {"tools": [{"type": "function", "function": {"name": "f", "parameters": {}}}],
             "tool_choice": "auto", "response_format": {"type": "json_object"},
             "temperature": 0.7, "top_p": 1, "max_tokens": 100, "stop": ["\n\n"],
             "reasoning_effort": "low", "reasoning": {"enabled": False},
             "chat_template_kwargs": {"clear_thinking": False},
             "prompt_cache_key": "agent-1"}
    r = call(broker, chat(model="full", **extra))
    assert r[-1]["done"]
    body = sent(together)
    assert body["model"] == "zai-org/GLM-5.3"
    assert {k: body[k] for k in extra} == extra


def test_reasoning_and_tool_call_deltas_pass_through(broker, together):
    deltas = [{"reasoning_content": "Thinking about it."},
              {"reasoning": "more", "content": None},
              {"tool_calls": [{"index": 0, "id": "call_1", "type": "function",
                               "function": {"name": "get_time", "arguments": ""}}]},
              {"tool_calls": [{"index": 0, "function": {"arguments": "{\"tz\": \"UTC\"}"}}]}]
    together.script = lambda h: h.stream(
        [chunk(d) for d in deltas] + [chunk(finish="tool_calls", usage=USAGE)])
    r = call(broker, chat())
    assert [x["delta"] for x in r[:-1]] == deltas
    assert r[-1] == {"ok": True, "done": True, "finish_reason": "tool_calls", "usage": USAGE}


def test_messages_are_forwarded_byte_for_byte(broker, together):
    messages = ('[ {"role":"system","content":"Caf\\u00e9 caf\u00e9 \\ud83d\\ude00 \\/"},\n'
                '  {"content": "x", "role": "assistant", "reasoning_content": "r",'
                ' "tool_calls": [{"id": "c", "type": "function", "function":'
                ' {"name": "f", "arguments": "{\\"a\\": 1.50e0}"}}]},'
                '{"role":"tool","tool_call_id":"c","content":"1.50", "n": 1.50e0} ]')
    line = ('{"op": "chat", "messages":' + messages + ', "model": "flash"}').encode()
    assert call(broker, line)[-1]["done"]
    body = together.requests[-1]["body"]
    assert messages.encode() in body
    assert json.loads(body)["messages"] == json.loads(messages)


def test_parse_object_keeps_raw_values(modeld):
    values, raws = modeld.parse_object(' {"a" : [1, 2.0e0 ] , "b":"\\u00e9"}\n')
    assert values == {"a": [1, 2.0], "b": "\u00e9"}
    assert raws == {"a": "[1, 2.0e0 ]", "b": '"\\u00e9"'}
    assert modeld.parse_object("{}") == ({}, {})
    for bad in ['{"a": 1', '{"a" 1}', '{a: 1}', '{"a": 1,}', '{"a": 1} x', "", "nope"]:
        with pytest.raises(ValueError):
            modeld.parse_object(bad)


@pytest.mark.parametrize("extra, error", [
    ({"stream": False}, "fields not allowed: stream"),
    ({"n": 2, "logprobs": True}, "fields not allowed: logprobs, n"),
    ({"user": "x"}, "fields not allowed: user"),
    ({"temperature": 3}, "bad value for temperature"),
    ({"temperature": "hot"}, "bad value for temperature"),
    ({"max_tokens": 0}, "bad value for max_tokens"),
    ({"max_tokens": True}, "bad value for max_tokens"),
    ({"stop": [1]}, "bad value for stop"),
    ({"tools": {"a": 1}}, "bad value for tools"),
    ({"model": "gpt"}, "unknown model 'gpt'; allowed: flash, full"),
    ({"model": "zai-org/GLM-5.3"}, "unknown model 'zai-org/GLM-5.3'; allowed: flash, full"),
    ({"messages": []}, "messages must be a non-empty list"),
    ({"messages": "hi"}, "messages must be a non-empty list"),
    ({"messages": [{"content": "hi"}]}, "each message must be an object with a role"),
])
def test_bad_chats_are_refused(broker, together, extra, error):
    assert call(broker, chat(**extra)) == [{"ok": False, "error": error}]
    assert together.requests == []


@pytest.mark.parametrize("line, error", [
    (b"{nope", "not valid JSON"),
    (b"\xff\xfe", "not valid JSON"),
    (b"[1, 2]", "a request must be a JSON object"),
    (b'{"op": "frob"}', "unknown operation: 'frob'"),
    (b"{}", "unknown operation: None"),
    (b'{"op": "models", "op": "chat"}', "field given twice: 'op'"),
])
def test_bad_requests(broker, line, error):
    assert call(broker, line) == [{"ok": False, "error": error}]


@pytest.mark.parametrize("asked, sent_", [(None, 16384), (99999, 16384), (500, 500)])
def test_max_tokens_is_capped(broker, together, asked, sent_):
    extra = {} if asked is None else {"max_tokens": asked}
    assert call(broker, chat(**extra))[-1]["done"]
    assert sent(together)["max_tokens"] == sent_


# --- limits ---------------------------------------------------------------

def test_daily_budget(broker, together, tmp_path, day):
    state = tmp_path / "state/usage.json"
    call(broker, chat())
    assert json.loads(state.read_text()) == {"day": "2026-12-03", "used": 15}
    # Near the limit a call fits only if its worst case does.
    state.write_text(json.dumps({"day": "2026-12-03", "used": 1999900}))
    r = call(broker, chat())
    assert not r[0]["ok"] and "could use up to" in r[0]["error"]
    assert "only 100 of today's budget are free" in r[0]["error"]
    assert call(broker, chat(max_tokens=10))[-1]["done"]
    assert call(broker, {"op": "models"})[0]["used_today"] == 1999915
    state.write_text(json.dumps({"day": "2026-12-03", "used": 2000005}))
    r = call(broker, chat())
    assert r == [{"ok": False, "error": "today's token budget is spent (2000005 of 2000000); "
                                        "it resets at 00:00 UTC"}]
    assert len(together.requests) == 2
    day["value"] = "2026-12-04"
    assert call(broker, chat())[-1]["done"]
    assert json.loads(state.read_text()) == {"day": "2026-12-04", "used": 15}


def test_running_calls_reserve_their_worst_case(modeld, tmp_path):
    budget = modeld.Budget(str(tmp_path), 1000, today=lambda: "2026-12-03")
    budget.reserve(600)  # a call still running
    with pytest.raises(modeld.Refused, match="only 400 of today's budget are free"):
        budget.reserve(500)
    budget.reserve(400)
    budget.release(600)
    budget.charge(50)  # the first call's real use
    budget.reserve(550)
    with pytest.raises(modeld.Refused, match="only 0 of"):
        budget.reserve(1)


def test_finished_calls_free_their_reservation(broker):
    for _ in range(3):
        assert call(broker, chat())[-1]["done"]
    assert broker.budget.pending == 0


def test_unreadable_budget_file_counts_as_unused(broker, tmp_path):
    (tmp_path / "state/usage.json").write_text("garbage")
    assert call(broker, chat())[-1]["done"]
    assert json.loads((tmp_path / "state/usage.json").read_text())["used"] == 15


def test_broken_off_reply_is_an_error_and_still_charged(broker, together, tmp_path):
    together.script = lambda h: h.stream([chunk({"content": "Hel" * 40})])
    r = call(broker, chat())
    assert r[0] == {"ok": True, "delta": {"content": "Hel" * 40}}
    assert r[1] == {"ok": False, "error": "the reply from Together broke off"}
    used = json.loads((tmp_path / "state/usage.json").read_text())["used"]
    assert used > 0  # estimated from the bytes sent and streamed


# --- the key --------------------------------------------------------------

def test_missing_key(broker, together, tmp_path):
    os.unlink(tmp_path / "cred/together-key")
    r = call(broker, chat())
    assert r == [{"ok": False, "error": "no Together API key is installed; on the "
                                        "computer run `flip phone model-key set`"}]
    assert together.requests == []
    broker.cred_dir = None  # no credentials at all (no $CREDENTIALS_DIRECTORY)
    assert "model-key set" in call(broker, chat())[0]["error"]
    assert call(broker, {"op": "models"})[0]["ok"]  # the rest still works


def test_key_without_trailing_newline(broker, together, tmp_path):
    """flip phone model-key set writes the key with no newline."""
    (tmp_path / "cred/together-key").write_text(KEY)
    assert call(broker, chat())[-1]["done"]
    assert together.requests[-1]["headers"]["Authorization"] == f"Bearer {KEY}"


def test_malformed_key(broker, together, tmp_path):
    (tmp_path / "cred/together-key").write_text("abc\ndef\n")
    r = call(broker, chat())
    assert not r[0]["ok"] and "malformed" in r[0]["error"]
    assert together.requests == []


@pytest.mark.parametrize("status, body, error", [
    (401, {"error": {"message": f"Invalid API key {KEY}"}},
     "Together rejected the API key; on the computer run `flip phone model-key set`"),
    (429, {"error": {"message": "slow   down"}},
     "Together is rate limiting; try again later: slow down"),
    (503, b"<html>oops</html>", "Together had a server error (HTTP 503); try again later"),
    (400, {"error": {"message": f"bad request, key was {KEY}"}},
     "Together refused the request (HTTP 400): bad request, key was ***"),
    (404, b"", "Together refused the request (HTTP 404)"),
    (403, {"error": {"message": f"key {KEY[:24]} lacks access"}},
     "Together refused the request (HTTP 403)"),
    (400, {"error": {"message": f"bad key prefix {KEY[:22]}"}},
     "Together refused the request (HTTP 400): bad key prefix ***"),
])
def test_upstream_errors(broker, together, status, body, error, capsys):
    together.script = lambda h: h.fail(status, body)
    assert call(broker, chat()) == [{"ok": False, "error": error}]
    out, err = capsys.readouterr()
    assert KEY not in out + err


def test_error_chunk_mid_stream(broker, together):
    together.script = lambda h: h.stream(
        [chunk({"content": "a"}), {"error": {"message": f"overloaded {KEY}"}}])
    r = call(broker, chat())
    assert r[0]["delta"] == {"content": "a"}
    assert r[1] == {"ok": False, "error": "Together failed mid-reply: overloaded ***"}


def test_unreachable(broker, modeld):
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()  # nothing listens there now
    broker.connect = lambda h, p, t: http.client.HTTPConnection("127.0.0.1", port, timeout=t)
    [r] = call(broker, chat())
    assert not r["ok"] and r["error"].startswith("can't reach Together: ")


def test_key_never_in_internal_errors_or_logs(broker, together, capsys):
    def boom(host, port, timeout):
        raise RuntimeError(f"exploded holding {KEY}")
    broker.connect = boom
    [r] = call(broker, chat())
    assert r["ok"] is False and r["error"].startswith("internal error")
    assert KEY not in r["error"] and "***" in r["error"]
    out, err = capsys.readouterr()
    assert KEY not in out + err


def test_usage_log_line_has_counts_not_content(broker, together, capsys):
    call(broker, chat(messages=[{"role": "user", "content": "secret plans"}]), uid=1000)
    out, err = capsys.readouterr()
    assert "chat uid=1000 model=flash prompt=10 cached=8 completion=5 charged=15 " in out
    assert "finish=stop" in out
    assert "secret plans" not in out + err and "Hello" not in out + err
    assert KEY not in out + err


def test_streaming_is_incremental(broker, together):
    """The first delta reaches the caller before Together sends the rest."""
    got_first = threading.Event()
    together.script = lambda h: h.stream(
        [chunk({"content": "one"}), lambda: got_first.wait(5),
         chunk({"content": "two"}, finish="stop", usage=USAGE)])
    seen = []

    def send(reply):
        seen.append((reply, got_first.is_set()))
        got_first.set()

    broker.handle_line(json.dumps(chat()).encode(), send, 1000)
    assert seen[0] == ({"ok": True, "delta": {"content": "one"}}, False)
    assert [r for r, _ in seen][1:] == [{"ok": True, "delta": {"content": "two"}},
                                        {"ok": True, "done": True, "finish_reason": "stop",
                                         "usage": USAGE}]


def test_sse_parsing(modeld):
    raw = (b": comment\r\ndata: {\"a\":\r\ndata: 1}\r\n\r\nevent: x\ndata:2\n\n"
           b"data: [DONE]\n\ndata: tail")
    assert list(modeld.sse_events(io.BytesIO(raw).readline)) == \
        [b'{"a":\n1}', b"2", b"[DONE]", b"tail"]


# --- config ---------------------------------------------------------------

def test_defaults_match_the_shipped_conf(modeld, tmp_path):
    shipped = modeld.load_config(str(OVERLAY / "etc/flip/model.conf"))
    assert shipped == modeld.DEFAULTS
    assert modeld.load_config(str(tmp_path / "missing.conf")) == modeld.DEFAULTS


def test_bad_config_values_fall_back(modeld, tmp_path):
    conf = tmp_path / "model.conf"
    conf.write_text("[api]\nbase_url = http://evil.example/v1\n"
                    "[models]\nBad Name = x\n[limits]\nmax_tokens = lots\ndaily_tokens = 0\n")
    assert modeld.load_config(str(conf)) == modeld.DEFAULTS
    conf.write_text("[api]\nbase_url = https://example.test/v2/\n"
                    "[models]\nsmall = org/small\n[limits]\nmax_tokens = 50\n")
    c = modeld.load_config(str(conf))
    assert c == {"base_url": "https://example.test/v2", "models": {"small": "org/small"},
                 "max_tokens": 50, "daily_tokens": 2000000}
    conf.write_text("not an ini file\n")
    assert modeld.load_config(str(conf)) == modeld.DEFAULTS


# --- the server -----------------------------------------------------------

def test_peer_uid(modeld):
    a, b = socket.socketpair(socket.AF_UNIX)
    with a, b:
        assert modeld.peer_uid(a) == os.getuid()


@pytest.fixture
def server(modeld, broker, tmp_path, monkeypatch):
    monkeypatch.setattr(modeld, "CONN_TIMEOUT", 1)
    path = str(tmp_path / "model.sock")
    lsock = socket.socket(socket.AF_UNIX)
    lsock.bind(path)
    lsock.listen()
    t = threading.Thread(target=modeld.serve, args=(lsock, broker, 0.1),
                         kwargs={"uid_of": lambda conn: 1000})
    t.start()

    def connect():
        c = socket.socket(socket.AF_UNIX)
        c.connect(path)
        c.settimeout(5)
        return c

    yield connect, path
    t.join(timeout=5)
    assert not t.is_alive()
    lsock.close()


def test_server_streams_a_chat_then_takes_more(server):
    connect, _ = server
    with connect() as c:
        c.sendall(b"\n" + json.dumps(chat()).encode() + b'\n{"op": "models"}\n')
        f = c.makefile("rb")
        replies = [json.loads(f.readline()) for _ in range(5)]
    assert "".join(r["delta"]["content"] for r in replies[:3]) == "Hello"
    assert replies[3]["done"] and replies[4]["used_today"] == 15


def test_server_caps_concurrent_connections(modeld, server, monkeypatch):
    connect, _ = server
    monkeypatch.setattr(modeld, "MAX_CONNS", 2)
    held = [connect(), connect()]
    with connect() as c:
        r = json.loads(c.makefile("rb").readline())
    assert r == {"ok": False, "error": "busy: 2 connections already open; try again"}
    for h in held:
        h.close()


def test_server_caps_request_size(modeld, server, monkeypatch):
    connect, _ = server
    monkeypatch.setattr(modeld, "MAX_REQUEST", 100)
    with connect() as c:
        c.sendall(b"x" * 200)
        f = c.makefile("rb")
        assert json.loads(f.readline()) == {"ok": False,
                                            "error": "request longer than 100 bytes"}
        assert f.readline() == b""  # and hangs up


def test_caller_hanging_up_mid_reply_is_still_logged(server, together, capsys):
    connect, _ = server
    together.script = lambda h: h.stream(
        [chunk({"content": "x" * 300000}), chunk({"content": "y" * 300000}),
         chunk(finish="stop", usage=USAGE)])
    with connect() as c:
        c.sendall(json.dumps(chat()).encode() + b"\n")
        c.recv(100)
    for _ in range(50):  # the broker notices when its sends fail
        out = capsys.readouterr().out
        if "chat uid=1000" in out:
            break
        threading.Event().wait(0.1)
    assert "chat uid=1000" in out


def test_listening_socket_needs_systemd(modeld, monkeypatch):
    monkeypatch.delenv("LISTEN_PID", raising=False)
    assert modeld.listening_socket() is None
    monkeypatch.setenv("LISTEN_PID", str(os.getpid()))
    monkeypatch.setenv("LISTEN_FDS", "0")
    assert modeld.listening_socket() is None


# --- the test client --------------------------------------------------------

def test_model_ask_prints_the_stream(model_ask, server):
    _, path = server
    out, err = io.StringIO(), io.StringIO()
    assert model_ask.ask(path, model_ask.request("flash", "hi"), out, err) == 0
    assert out.getvalue() == "Hello"
    assert "[stop] prompt 10 (cached 8), completion 5" in err.getvalue()


def test_model_ask_shows_errors(model_ask, server):
    _, path = server
    out, err = io.StringIO(), io.StringIO()
    assert model_ask.ask(path, model_ask.request("huge", "hi"), out, err) == 1
    assert "unknown model 'huge'" in err.getvalue()
    assert model_ask.main(["--socket", path + ".none", "hi"]) == 1


# --- wiring ---------------------------------------------------------------

@pytest.mark.parametrize("name", ["modeld", "model-ask"])
def test_program_files(name):
    p = OVERLAY / "usr/lib/flip" / name
    assert p.stat().st_mode & 0o111
    assert p.read_text().startswith("#!/usr/bin/python3 -I\n")


def test_units_and_setup():
    units = OVERLAY / "etc/systemd/system"
    sock = (units / "flip-model.socket").read_text().splitlines()
    for line in ["ListenStream=/run/flip/model.sock", "SocketUser=root",
                 "SocketGroup=flip-model", "SocketMode=0660", "Accept=no",
                 "WantedBy=sockets.target"]:
        assert line in sock
    svc = (units / "flip-model.service").read_text().splitlines()
    for line in ["ExecStart=/usr/lib/flip/modeld", "DynamicUser=yes", "User=flip-modeld",
                 "StateDirectory=flip-model", "LoadCredential=together-key:flip-together.key",
                 "NoNewPrivileges=yes", "ProtectSystem=strict", "ProtectHome=yes",
                 "PrivateTmp=yes", "PrivateDevices=yes", "CapabilityBoundingSet=",
                 "RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6"]:
        assert line in svc
    # The dynamic user can't share the socket group's name (systemd refuses).
    assert "User=flip-model" not in svc
    # No ReadWritePaths (only its StateDirectory is writable), no [Install]
    # (socket-activated), no absolute credential path (a missing key would stop
    # it), and no waiting for the network at boot.
    assert not any(l.startswith(("ReadWritePaths=", "LoadCredential=together-key:/",
                                 "[Install]", "Wants=network-online", "After=network"))
                   for l in svc)
    setup = (Path(sd.SD_SRC) / "setup.sh").read_text()
    assert "groupadd --system flip-model" in setup
    groups = next(l for l in setup.splitlines() if l.startswith("groups="))
    assert "flip-model" in groups.split("=", 1)[1].split(",")
    assert "flip-model.socket" in setup
    assert setup.index("groupadd --system flip-model") < setup.index("useradd")


def test_shipped_conf_is_root_only_material():
    conf = OVERLAY / "etc/flip/model.conf"
    assert stat.S_IMODE(conf.stat().st_mode) & 0o022 == 0
    assert "tgp_" not in conf.read_text()  # never a key in the overlay
