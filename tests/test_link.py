import importlib.machinery
import importlib.util
import io
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from flip import sd
from flip.link import frame, keys, server
from flip.link.client import LinkError, Session
from flip.link.frame import FdTransport, FrameReader, encode
from flip.link.keys import TrustedHost, public_bytes
from flip.link.secure import HandshakeError, Rejected, client_handshake
from flip.link.server import Server


class Phone:
    """A flipd server on one end of a socket pair, in a thread."""

    def __init__(self, tmp_path: Path, trusted: list[bytes]):
        self.identity = Ed25519PrivateKey.generate()
        self.key = public_bytes(self.identity.public_key())
        self.trusted = tmp_path / "trusted-hosts"
        keys.write_trusted(self.trusted, [TrustedHost(k, f"host{i}") for i, k in enumerate(trusted)])
        self.host_sock, self.phone_sock = socket.socketpair()
        self.server = Server(FdTransport(self.phone_sock.fileno()), self.identity,
                             self.trusted, home=str(tmp_path))
        self.thread = None

    def serve(self, sessions: int = 1):
        def loop():
            hello = None
            try:
                for _ in range(sessions):
                    hello = self.server.serve_one(hello)
            except frame.LinkClosed:
                pass  # test finished and closed the socket
        self.thread = threading.Thread(target=loop, daemon=True)
        self.thread.start()

    def connect(self, identity, expect=None) -> Session:
        t = FdTransport(self.host_sock.fileno())
        return Session(client_handshake(t, identity, expect or self.key))

    def join(self):
        self.thread.join(5)
        assert not self.thread.is_alive()


@pytest.fixture
def host():
    return Ed25519PrivateKey.generate()


@pytest.fixture
def phone(tmp_path, host):
    p = Phone(tmp_path, [public_bytes(host.public_key())])
    yield p
    # Close our end first so the server thread sees EOF and exits, and only then
    # its end: closing both at once frees the fd numbers while the thread may
    # still be reading them, and the next test's socketpair reuses them (the
    # stale thread then steals the next client's handshake).
    p.host_sock.close()
    if p.thread:
        p.thread.join(5)
    p.phone_sock.close()


def test_info(phone, host):
    phone.serve()
    info = phone.connect(host).call("info")
    assert info["protocol"] == 1 and "kernel" in info
    phone.join()


def test_untrusted_computer_is_rejected(phone):
    phone.serve()
    stranger = Ed25519PrivateKey.generate()
    with pytest.raises(Rejected, match="not trusted"):
        phone.connect(stranger)
    phone.join()


def test_wrong_phone_is_detected(phone, host):
    phone.serve()
    impostor_key = public_bytes(Ed25519PrivateKey.generate().public_key())
    with pytest.raises(HandshakeError, match="unexpected identity"):
        phone.connect(host, expect=impostor_key)


def test_run_with_stdin_and_exit_code(phone, host):
    phone.serve()
    out, err = io.BytesIO(), io.BytesIO()
    code = phone.connect(host).run(["sh", "-c", "cat; echo oops >&2; exit 3"],
                                   io.BytesIO(b"hello phone\n"), out, err)
    assert (code, out.getvalue(), err.getvalue()) == (3, b"hello phone\n", b"oops\n")
    phone.join()


def test_run_missing_program(phone, host):
    phone.serve()
    with pytest.raises(LinkError, match="cannot run"):
        phone.connect(host).run(["/nonexistent"], None, io.BytesIO(), io.BytesIO())


def test_push_and_pull(phone, host, tmp_path):
    src = tmp_path / "src.bin"
    src.write_bytes(bytes(range(256)) * 1000)  # several chunks
    src.chmod(0o750)
    phone.serve(2)
    remote = tmp_path / "remote.bin"
    phone.connect(host).push(src, str(remote))
    assert remote.read_bytes() == src.read_bytes() and remote.stat().st_mode & 0o777 == 0o750
    back = tmp_path / "back.bin"
    phone.connect(host).pull(str(remote), back)
    assert back.read_bytes() == src.read_bytes()
    phone.join()


def test_pull_missing_file(phone, host, tmp_path):
    phone.serve()
    with pytest.raises(LinkError, match="cannot read"):
        phone.connect(host).pull(str(tmp_path / "nope"), tmp_path / "x")


def test_trust_add_list_remove(phone, host):
    other = Ed25519PrivateKey.generate()
    other_pub = public_bytes(other.public_key())
    phone.serve(5)
    added = phone.connect(host).call("trust-add", key=keys.encode_public(other_pub),
                                     label="desktop")
    assert keys.decode_public(added["phone_key"]) == phone.key
    hosts = phone.connect(other).call("trust-list")["hosts"]  # the new one can connect
    assert [h["label"] for h in hosts] == ["host0", "desktop"]
    assert [h["you"] for h in hosts] == [False, True]
    phone.connect(other).call("trust-remove", fingerprint=hosts[0]["fingerprint"])
    with pytest.raises(LinkError, match="last trusted computer"):
        phone.connect(other).call("trust-remove", fingerprint=hosts[1]["fingerprint"])
    with pytest.raises(Rejected):
        phone.connect(host)  # removed
    phone.join()


def test_tampered_message_ends_session(phone, host):
    phone.serve()
    s = phone.connect(host)
    real_write = s.ch.t.write

    def flip_bit(data):
        data = bytearray(data)
        data[20] ^= 1  # inside the ciphertext
        # fix the frame CRC so only the encryption layer can notice
        body = bytes(data[4:-4])
        real_write(bytes(data[:-4]) + __import__("struct").pack(">I", __import__("zlib").crc32(body)))

    s.ch.t.write = flip_bit
    s._request("info")
    phone.join()  # server gave up on the session instead of answering


def test_new_connection_interrupts_running_command(phone, host):
    phone.serve(2)
    s = phone.connect(host)
    s._request("run", argv=["sleep", "30"])
    s.ch.send(0x02, b"")
    info = phone.connect(host).call("info")  # second connection takes over
    assert info["protocol"] == 1
    phone.join()


# --- framing ---------------------------------------------------------------

def _reader_for(data: bytes) -> FrameReader:
    r, w = socket.socketpair()
    w.sendall(data)
    w.close()
    reader = FrameReader(FdTransport(r.fileno()))
    reader._sock = r  # keep the socket (and its fd) alive
    return reader


def test_frames_survive_junk_and_corruption():
    good = encode(frame.KIND_SECURE, b"payload")
    corrupt = bytearray(encode(frame.KIND_SECURE, b"other"))
    corrupt[-1] ^= 0xFF
    reader = _reader_for(b"AT\r\nATZ\r\n" + bytes(corrupt) + b"\x00junk" + good)
    assert reader.read(1) == (frame.KIND_SECURE, b"payload")


def test_fake_header_does_not_stall(monkeypatch):
    monkeypatch.setattr(FrameReader, "PARTIAL_TIMEOUT", 0.2)
    fake = frame.MAGIC + bytes([frame.KIND_SECURE]) + (500_000).to_bytes(4, "big")
    r, w = socket.socketpair()
    reader = FrameReader(FdTransport(r.fileno()))
    reader._sock = (r, w)
    w.sendall(fake + encode(frame.KIND_HANDSHAKE, b"hi"))  # real frame right after
    assert reader.read(5) == (frame.KIND_HANDSHAKE, b"hi")


def test_key_format_roundtrip(tmp_path):
    k = keys.generate(tmp_path / "id.pem")
    assert (tmp_path / "id.pem").stat().st_mode & 0o077 == 0
    pub = public_bytes(k.public_key())
    assert keys.decode_public(keys.encode_public(pub)) == pub
    with pytest.raises(keys.KeyFileError):
        keys.decode_public("ssh-ed25519 AAAA")
    with pytest.raises(FileExistsError):
        keys.generate(tmp_path / "id.pem")
    (tmp_path / "id.pem").chmod(0o644)
    with pytest.raises(keys.KeyFileError, match="readable"):
        keys.load_private(tmp_path / "id.pem")


@pytest.mark.filterwarnings("ignore:This process.*multi-threaded:DeprecationWarning")
def test_shell_runs_in_a_pty(phone, host):
    phone.serve()
    s = phone.connect(host)
    s._request("shell", term="dumb", rows=30, cols=100)
    s.ch.send(0x02, b"stty size; tty >/dev/null && echo has-tty; exit 7\n")
    out = io.BytesIO()
    assert s._drain(out, io.BytesIO()) == 7
    assert b"30 100" in out.getvalue() and b"has-tty" in out.getvalue()
    phone.join()


def test_works_over_a_raw_tty(tmp_path, host):
    """Serial lines mangle bytes unless in raw mode (CR/LF, ^C, ^S...). Use a real pty."""
    import os
    from flip.link.server import open_serial

    master, slave = os.openpty()
    phone_fd = open_serial(os.ttyname(slave))
    os.close(slave)
    p = Phone(tmp_path, [public_bytes(host.public_key())])
    p.server = Server(FdTransport(phone_fd), p.identity, p.trusted, home=str(tmp_path))
    p.host_sock = socket.socket()  # unused; the fixture-less Phone needs these attrs
    p.phone_sock = socket.socket()
    p.serve(2)
    import termios, tty
    tty.setraw(master)
    t = FdTransport(master)
    payload = bytes(range(256)) * 300  # every byte value, incl. \r \n ^C ^S ^Q ^D
    src = tmp_path / "all-bytes"
    src.write_bytes(payload)
    Session(client_handshake(t, host, p.key)).push(src, str(tmp_path / "copy"))
    assert (tmp_path / "copy").read_bytes() == payload
    out = io.BytesIO()
    code = Session(client_handshake(t, host, p.key)).run(["printf", "a\\r\\nb"], None, out,
                                                          io.BytesIO())
    assert (code, out.getvalue()) == (0, b"a\r\nb")
    p.join()
    os.close(master)
    os.close(phone_fd)


def test_feeds_stdin_from_a_pipe_without_the_buffered_reader():
    """Reading a pipe through sys.stdin.buffer from a daemon thread made Python
    abort at exit now and then; the feeder reads the file descriptor instead."""
    import os
    from flip.link import client as c

    sent = []

    class Ch:
        def send(self, kind, data):
            sent.append(data)

    r, w = os.pipe()
    os.write(w, b"hello")
    os.close(w)
    session = c.Session.__new__(c.Session)
    session.ch = Ch()

    class NoBuffered:
        def fileno(self):
            return r

        def read1(self, n):
            raise AssertionError("used the buffered reader")

    session._feed(NoBuffered())
    os.close(r)
    assert b"".join(sent) == b"hello" and sent[-1] == b""


# --- settings: flipd relays to the broker ---------------------------------------

class FakeBroker:
    """A Unix socket answering each request line with reply(request_bytes)."""

    def __init__(self, path: str, reply):
        self.reply, self.received = reply, []
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.bind(path)
        self.sock.listen()
        self.sock.settimeout(0.05)
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.loop, daemon=True)
        self.thread.start()

    def loop(self):
        while not self.stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except socket.timeout:
                continue
            with conn, conn.makefile("rb") as f:
                line = f.readline()
                self.received.append(line)
                conn.sendall(self.reply(line))

    def close(self):
        self.stop.set()
        self.thread.join(5)
        self.sock.close()


@pytest.fixture
def broker_path(monkeypatch):
    # Unix socket paths are short (108 bytes), so not under tmp_path.
    d = tempfile.mkdtemp(prefix="flip-")
    path = os.path.join(d, "settings.sock")
    monkeypatch.setattr(server, "SETTINGS_SOCKET", path)
    yield path
    shutil.rmtree(d)


@pytest.fixture
def broker(broker_path):
    replies = {
        "list": {"ok": True, "settings": {"clock.format": {
            "value": "24h", "type": "choice", "choices": ["12h", "24h"],
            "confirm": False, "root_only": False}}},
        "get": {"ok": True, "key": "clock.format", "value": "24h"},
        "set": {"ok": True, "changed": {"screen.idle_sleep": 300, "screen.idle_off": 300}},
    }
    b = FakeBroker(broker_path, lambda line: json.dumps(replies[json.loads(line)["op"]])
                   .encode() + b"\n")
    b.replies = replies
    yield b
    b.close()


@pytest.mark.parametrize("request_", [
    {"op": "list"},
    {"op": "get", "key": "clock.format"},
    {"op": "set", "key": "screen.idle_sleep", "value": 300},
])
def test_settings_forwards_request_and_reply_unchanged(phone, host, broker, request_):
    phone.serve()
    reply = phone.connect(host).call("settings", request=request_)
    phone.join()
    assert reply == broker.replies[request_["op"]]
    assert [json.loads(r) for r in broker.received] == [request_]
    assert broker.received[0].endswith(b"\n") and broker.received[0].count(b"\n") == 1


@pytest.mark.parametrize("request_, error", [
    ("list", "must be a JSON object"),
    (["list"], "must be a JSON object"),
    (None, "must be a JSON object"),
    ({"op": "run", "argv": ["sh"]}, "unknown settings operation 'run'"),
    ({"key": "clock.format"}, "unknown settings operation None"),
    ({"op": "set", "key": "clock.format", "value": "x" * 5000}, "longer than 4096"),
])
def test_settings_refuses_bad_requests_without_asking_the_broker(phone, host, broker,
                                                                request_, error):
    phone.serve()
    with pytest.raises(LinkError, match=error):
        phone.connect(host).call("settings", request=request_)
    phone.join()
    assert broker.received == []


def test_settings_without_request_is_refused(phone, host, broker):
    phone.serve()
    with pytest.raises(LinkError, match="must be a JSON object"):
        phone.connect(host).call("settings")
    phone.join()


def test_settings_broker_not_running(phone, host, broker_path):
    phone.serve()
    with pytest.raises(LinkError, match="settings broker isn't running"):
        phone.connect(host).call("settings", request={"op": "list"})
    phone.join()


def test_settings_broker_reply_is_capped(phone, host, broker_path):
    b = FakeBroker(broker_path, lambda line: b'{"ok":true,"x":"' + b"a" * 70000 + b'"}\n')
    try:
        phone.serve()
        with pytest.raises(LinkError, match="longer than 65536"):
            phone.connect(host).call("settings", request={"op": "list"})
        phone.join()
    finally:
        b.close()


@pytest.mark.parametrize("reply, error", [
    (b"", "without a reply"),
    (b'{"ok":true', "without a reply"),
    (b"[1,2]\n", "isn't a JSON object"),
    (b"\xff\xfe\n", "isn't a JSON object"),
])
def test_settings_broker_bad_reply(phone, host, broker_path, reply, error):
    b = FakeBroker(broker_path, lambda line: reply)
    try:
        phone.serve()
        with pytest.raises(LinkError, match=error):
            phone.connect(host).call("settings", request={"op": "list"})
        phone.join()
    finally:
        b.close()


def test_settings_broker_timeout(phone, host, broker_path, monkeypatch):
    monkeypatch.setattr(server, "SETTINGS_TIMEOUT", 0.2)
    silent = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    silent.bind(broker_path)
    silent.listen()  # accepts (in the backlog) but never answers
    try:
        phone.serve()
        with pytest.raises(LinkError, match="didn't answer in time"):
            phone.connect(host).call("settings", request={"op": "list"})
        phone.join()
    finally:
        silent.close()


def test_settings_unreachable_for_untrusted_computer(phone, broker):
    phone.serve()
    with pytest.raises(Rejected):
        phone.connect(Ed25519PrivateKey.generate())
    phone.join()
    assert broker.received == []


def test_settings_through_the_real_broker(phone, host, broker_path, tmp_path):
    loader = importlib.machinery.SourceFileLoader(
        "settingsd_link", str(Path(sd.SD_SRC) / "overlay/usr/lib/flip/settingsd"))
    spec = importlib.util.spec_from_loader("settingsd_link", loader)
    settingsd = importlib.util.module_from_spec(spec)
    sys.dont_write_bytecode = True
    loader.exec_module(settingsd)
    etc = tmp_path / "etc"
    etc.mkdir()
    (etc / "screen.conf").write_text("[screen]\nidle_off = 600\nidle_sleep = 900\n")
    b = settingsd.Broker(etc=str(etc), restart=lambda unit: None)
    lsock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    lsock.bind(broker_path)
    lsock.listen()

    def serve():
        conn, _ = lsock.accept()
        settingsd.serve_conn(conn, b, uid_of=lambda c: 0)

    t = threading.Thread(target=serve, daemon=True)
    t.start()
    phone.serve()
    reply = phone.connect(host).call(
        "settings", request={"op": "set", "key": "screen.idle_sleep", "value": 300})
    phone.join()
    t.join(5)
    lsock.close()
    assert reply == {"ok": True, "changed": {"screen.idle_sleep": 300, "screen.idle_off": 300}}
    assert "idle_sleep = 300" in (etc / "screen.conf").read_text()


# --- model-key: flipd writes the model broker's API key to one fixed file ------

KEY = "tgp_v1_" + "Zq9" * 12  # made up


@pytest.fixture
def credstore(tmp_path, monkeypatch):
    """A fake /etc/credstore and a systemctl that records its calls."""
    path = tmp_path / "etc" / "credstore" / "flip-together.key"
    (tmp_path / "etc").mkdir()
    calls = tmp_path / "restarts"
    monkeypatch.setattr(server, "MODEL_KEY", path)
    monkeypatch.setattr(server, "MODEL_RESTART", ["sh", "-c", f'echo "$0" >> {calls}', "x"])
    return path, lambda: len(calls.read_text().splitlines()) if calls.exists() else 0


def model_key(phone, host, **fields):
    phone.serve()
    try:
        return phone.connect(host).call("model-key", **fields)
    finally:
        phone.join()


def test_model_key_set_writes_a_private_file(phone, host, credstore, capfd):
    path, restarts = credstore
    reply = model_key(phone, host, action="set", key=KEY)
    assert reply["installed"] and reply["length"] == len(KEY) and reply["mtime"] > 0
    assert path.read_text() == KEY
    assert path.stat().st_mode & 0o7777 == 0o600
    assert path.parent.stat().st_mode & 0o7777 == 0o700
    assert os.listdir(path.parent) == [path.name]  # no temp file left behind
    assert restarts() == 1
    out, err = capfd.readouterr()
    assert "model-key set" in err
    assert KEY not in out + err


def test_model_key_set_replaces_atomically_and_tightens_the_directory(phone, host, credstore):
    path, _ = credstore
    path.parent.mkdir()
    path.parent.chmod(0o755)
    path.write_text("old-key-old-key-old-key")
    old_inode = path.stat().st_ino
    model_key(phone, host, action="set", key=KEY)
    assert path.read_text() == KEY
    assert path.stat().st_ino != old_inode  # renamed into place, not rewritten
    assert path.stat().st_mode & 0o7777 == 0o600
    assert path.parent.stat().st_mode & 0o7777 == 0o700
    assert os.listdir(path.parent) == [path.name]


def test_model_key_status_and_clear(phone, host, credstore):
    path, restarts = credstore
    assert model_key(phone, host, action="status") == {"installed": False}
    assert restarts() == 0
    model_key(phone, host, action="set", key=KEY)
    status = model_key(phone, host, action="status")
    assert status["installed"] and status["length"] == len(KEY)
    assert KEY not in json.dumps(status)
    assert model_key(phone, host, action="clear") == {"installed": False, "removed": True}
    assert not path.exists()
    assert model_key(phone, host, action="clear") == {"installed": False, "removed": False}
    assert restarts() == 3  # set, clear, clear


@pytest.mark.parametrize("fields, error", [
    ({"action": "set"}, "no model key given"),
    ({"action": "set", "key": ""}, "no model key given"),
    ({"action": "set", "key": 12345678901234567890}, "no model key given"),
    ({"action": "set", "key": "short-key"}, "16 to 512 characters"),
    ({"action": "set", "key": KEY * 20}, "16 to 512 characters"),
    ({"action": "set", "key": KEY[:10] + " " + KEY[10:]}, "printable ASCII"),
    ({"action": "set", "key": KEY + "\n"}, "printable ASCII"),
    ({"action": "set", "key": KEY + "é"}, "printable ASCII"),
    ({"action": "write", "key": KEY}, "unknown model-key action"),
    ({"key": KEY}, "unknown model-key action"),
])
def test_model_key_refuses_bad_requests(phone, host, credstore, capfd, fields, error):
    path, restarts = credstore
    with pytest.raises(LinkError, match=error) as e:
        model_key(phone, host, **fields)
    assert not path.parent.exists()
    assert restarts() == 0
    out, err = capfd.readouterr()
    assert KEY[:12] not in str(e.value) + out + err


def test_model_key_ignores_a_requested_path(phone, host, credstore, tmp_path):
    path, _ = credstore
    elsewhere = tmp_path / "elsewhere"
    model_key(phone, host, action="set", key=KEY, path=str(elsewhere), mode=0o777)
    assert not elsewhere.exists()
    assert path.read_text() == KEY
    assert path.stat().st_mode & 0o7777 == 0o600


def test_model_key_refuses_a_symlinked_credstore(phone, host, credstore, tmp_path):
    path, restarts = credstore
    target = tmp_path / "public"
    target.mkdir()
    path.parent.symlink_to(target)
    with pytest.raises(LinkError, match="not a directory") as e:
        model_key(phone, host, action="set", key=KEY)
    assert KEY not in str(e.value)
    assert os.listdir(target) == []
    assert restarts() == 0


def test_model_key_works_without_the_broker_unit(phone, host, credstore, monkeypatch):
    monkeypatch.setattr(server, "MODEL_RESTART", ["/nonexistent/systemctl"])
    assert model_key(phone, host, action="set", key=KEY)["installed"]
    monkeypatch.setattr(server, "MODEL_RESTART", ["false"])
    assert model_key(phone, host, action="clear")["removed"]


def test_model_key_unreachable_for_untrusted_computer(phone, credstore):
    path, _ = credstore
    phone.serve()
    with pytest.raises(Rejected):
        phone.connect(Ed25519PrivateKey.generate())
    phone.join()
    assert not path.parent.exists()
