"""flipd: the phone side of flip-link.

Runs as root on the phone, attached to the USB serial gadget (/dev/ttyGS0).
It is the only way to get a shell or change protected settings, and it only
serves computers listed in the trusted-hosts file. Nothing here listens on
the network.

    python3 -m flip.link.server [--device /dev/ttyGS0]
"""

from __future__ import annotations

import argparse
import errno
import fcntl
import hashlib
import json
import os
import platform
import pty
import signal
import socket
import stat
import struct
import subprocess
import sys
import termios
import threading
import time
import tty
from pathlib import Path

from flip.link import PROTOCOL_VERSION, messages as m
from flip.link.frame import FdTransport, FrameReader, LinkClosed, LinkTimeout
from flip.link.keys import (KeyFileError, TrustedHost, decode_public, encode_public,
                            load_private, public_bytes, read_trusted, write_trusted)
from flip.link.secure import (Channel, HandshakeError, SessionRestart, fingerprint,
                              server_handshake)

DEVICE = "/dev/ttyGS0"
IDENTITY = Path("/etc/flipd/identity.pem")
TRUSTED = Path("/etc/flipd/trusted-hosts")
# The settings broker (sd/overlay/usr/lib/flip/settingsd). flipd only relays
# list/get/set to it; running as root, it is the broker's admin caller.
SETTINGS_SOCKET = "/run/flip/settings.sock"
SETTINGS_OPS = ("list", "get", "set")
SETTINGS_MAX_REQUEST = 4096  # the broker's line limit, newline included
SETTINGS_MAX_REPLY = 64 * 1024
SETTINGS_TIMEOUT = 10  # seconds; a set may restart a unit
# The Together AI key for the model broker (modeld). systemd hands it to the
# broker with LoadCredential=; flipd only writes this one fixed path, so the
# model-key op can't become a general file write.
MODEL_KEY = Path("/etc/credstore/flip-together.key")
MODEL_KEY_MIN = 16
MODEL_KEY_MAX = 512
MODEL_KEY_ACTIONS = ("set", "status", "clear")
# try-restart only touches a running broker; its failure when the unit isn't
# installed is ignored.
MODEL_RESTART = ["systemctl", "try-restart", "flip-model.service"]
MODEL_RESTART_TIMEOUT = 20
SHELL_ENV = {
    "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
    "HOME": "/root", "USER": "root", "LOGNAME": "root", "LANG": "C.UTF-8",
}


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


class Server:
    def __init__(self, transport: FdTransport, identity, trusted_path: Path,
                 home: str = "/root"):
        self.home = home  # working directory for commands and shells
        self.t = transport
        self.reader = FrameReader(transport)
        self.identity = identity
        self.trusted_path = trusted_path

    def is_trusted(self, host: bytes) -> bool:
        return any(h.key == host for h in read_trusted(self.trusted_path))

    def serve_forever(self) -> None:
        hello = None
        while True:
            hello = self.serve_one(hello)

    def serve_one(self, hello: bytes | None = None) -> bytes | None:
        """Handle one session. Returns a new hello if the computer restarted mid-session."""
        try:
            ch = server_handshake(self.t, self.reader, self.identity, self.is_trusted, hello)
        except LinkTimeout:
            log("handshake timed out")
            return None
        except HandshakeError as e:
            log(f"handshake failed: {e}")
            return None
        who = fingerprint(ch.peer)
        try:
            kind, body = ch.recv(30)
            if kind != m.REQUEST:
                raise HandshakeError("expected a request")
            req = m.load(body)
            op = req.get("op")
            log(f"{who}: {op} {req.get('argv', req.get('path', ''))}")
            handler = OPS.get(op)
            if handler is None:
                ch.send(m.ERROR, m.dump({"message": f"unknown operation {op!r}"}))
                return None
            handler(self, ch, req)
        except SessionRestart as e:
            log(f"{who}: session interrupted by a new connection")
            return e.hello
        except (HandshakeError, LinkTimeout, ValueError, KeyError) as e:
            log(f"{who}: session ended: {e}")
            try:
                ch.send(m.ERROR, m.dump({"message": str(e)}))
            except LinkClosed:
                pass
        return None

    # --- operations --------------------------------------------------------

    def op_info(self, ch: Channel, req: dict) -> None:
        with open("/proc/uptime") as f:
            uptime = float(f.read().split()[0])
        ch.send(m.RESULT, m.dump({
            "hostname": socket.gethostname(),
            "kernel": platform.release(),
            "uptime": uptime,
            "phone_key": fingerprint(public_bytes(self.identity.public_key())),
            "you": fingerprint(ch.peer),
            "protocol": PROTOCOL_VERSION,
        }))

    def op_run(self, ch: Channel, req: dict) -> None:
        argv = req["argv"]
        if not argv or not all(isinstance(a, str) for a in argv):
            raise ValueError("argv must be a non-empty list of strings")
        try:
            proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, env=SHELL_ENV,
                                    cwd=self.home,
                                    start_new_session=True)
        except OSError as e:
            ch.send(m.ERROR, m.dump({"message": f"cannot run {argv[0]}: {e.strerror}"}))
            return
        pumps = [threading.Thread(target=_pump, args=(fd, ch, kind), daemon=True)
                 for fd, kind in ((proc.stdout.fileno(), m.STDOUT),
                                  (proc.stderr.fileno(), m.STDERR))]
        for p in pumps:
            p.start()
        stdin_open = True
        while proc.poll() is None or any(p.is_alive() for p in pumps):
            try:
                kind, body = ch.recv(0.2)
            except LinkTimeout:
                continue
            except (SessionRestart, HandshakeError, LinkClosed):
                _kill(proc)
                raise
            if kind == m.STDIN and stdin_open:
                try:
                    if body:
                        proc.stdin.write(body)
                        proc.stdin.flush()
                    else:
                        proc.stdin.close()
                        stdin_open = False
                except BrokenPipeError:
                    stdin_open = False
        for p in pumps:
            p.join()
        ch.send(m.EXIT, m.dump({"code": proc.wait()}))

    def op_shell(self, ch: Channel, req: dict) -> None:
        env = dict(SHELL_ENV, TERM=str(req.get("term", "vt100")))
        pid, master = pty.fork()
        if pid == 0:  # child
            try:
                os.chdir(self.home)
            except OSError:
                os.chdir("/")
            os.execvpe("/bin/bash", ["-bash"], env)
            os._exit(127)
        _set_winsize(master, req.get("rows", 24), req.get("cols", 80))
        pump = threading.Thread(target=_pump, args=(master, ch, m.STDOUT), daemon=True)
        pump.start()
        try:
            while pump.is_alive():
                try:
                    kind, body = ch.recv(0.2)
                except LinkTimeout:
                    continue
                if kind == m.STDIN and body:
                    os.write(master, body)
                elif kind == m.RESIZE:
                    size = m.load(body)
                    _set_winsize(master, size["rows"], size["cols"])
        except (SessionRestart, HandshakeError, LinkClosed):
            os.kill(pid, signal.SIGHUP)
            os.waitpid(pid, 0)
            raise
        _, status = os.waitpid(pid, 0)
        os.close(master)
        ch.send(m.EXIT, m.dump({"code": os.waitstatus_to_exitcode(status)}))

    def op_push(self, ch: Channel, req: dict) -> None:
        dest = Path(req["path"])
        mode = int(req.get("mode", 0o644)) & 0o7777
        partial = dest.with_name(f".{dest.name}.flip-partial")
        try:
            fd = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        except OSError as e:
            ch.send(m.ERROR, m.dump({"message": f"cannot write {dest}: {e.strerror}"}))
            return
        h = hashlib.sha256()
        ok = False
        try:
            ch.send(m.RESULT, m.dump({"ready": True}))
            with os.fdopen(fd, "wb") as f:
                while True:
                    kind, body = ch.recv(30)
                    if kind == m.DATA:
                        f.write(body)
                        h.update(body)
                    elif kind == m.END:
                        break
                    else:
                        raise HandshakeError("unexpected message during upload")
                f.flush()
                os.fsync(f.fileno())
            if m.load(body)["sha256"] != h.hexdigest():
                ch.send(m.ERROR, m.dump({"message": "checksum mismatch; file not written"}))
                return
            os.chmod(partial, mode)
            os.replace(partial, dest)
            ok = True
            ch.send(m.RESULT, m.dump({"written": str(dest), "sha256": h.hexdigest()}))
        finally:
            if not ok:
                partial.unlink(missing_ok=True)

    def op_pull(self, ch: Channel, req: dict) -> None:
        src = Path(req["path"])
        try:
            f = open(src, "rb")
            st = os.fstat(f.fileno())
        except OSError as e:
            ch.send(m.ERROR, m.dump({"message": f"cannot read {src}: {e.strerror}"}))
            return
        with f:
            ch.send(m.RESULT, m.dump({"size": st.st_size, "mode": st.st_mode & 0o7777}))
            h = hashlib.sha256()
            while chunk := f.read(m.CHUNK):
                h.update(chunk)
                ch.send(m.DATA, chunk)
        ch.send(m.END, m.dump({"sha256": h.hexdigest()}))

    def op_trust_list(self, ch: Channel, req: dict) -> None:
        hosts = read_trusted(self.trusted_path)
        ch.send(m.RESULT, m.dump({"hosts": [
            {"key": encode_public(h.key), "label": h.label, "fingerprint": fingerprint(h.key),
             "you": h.key == ch.peer} for h in hosts]}))

    def op_trust_add(self, ch: Channel, req: dict) -> None:
        try:
            key = decode_public(req["key"])
        except KeyFileError as e:
            ch.send(m.ERROR, m.dump({"message": str(e)}))
            return
        label = " ".join(str(req.get("label", "")).split())[:80]
        hosts = [h for h in read_trusted(self.trusted_path) if h.key != key]
        hosts.append(TrustedHost(key, label))
        write_trusted(self.trusted_path, hosts)
        log(f"{fingerprint(ch.peer)}: trusted {fingerprint(key)} ({label})")
        ch.send(m.RESULT, m.dump({
            "added": fingerprint(key),
            "phone_key": encode_public(public_bytes(self.identity.public_key())),
        }))

    def op_trust_remove(self, ch: Channel, req: dict) -> None:
        target = str(req["fingerprint"])
        hosts = read_trusted(self.trusted_path)
        keep = [h for h in hosts if not fingerprint(h.key).startswith(target)]
        removed = len(hosts) - len(keep)
        if removed == 0:
            ch.send(m.ERROR, m.dump({"message": f"no trusted computer matches {target}"}))
        elif removed > 1:
            ch.send(m.ERROR, m.dump({"message": f"{target} matches {removed} computers; "
                                                "give more of the fingerprint"}))
        elif not keep:
            ch.send(m.ERROR, m.dump({"message": "refusing to remove the last trusted computer "
                                                "(you would need a card reader to get back in)"}))
        else:
            write_trusted(self.trusted_path, keep)
            log(f"{fingerprint(ch.peer)}: untrusted {target}")
            ch.send(m.RESULT, m.dump({"removed": target}))

    def op_settings(self, ch: Channel, req: dict) -> None:
        """Relay one request to the settings broker and its reply back, unchanged."""
        inner = req.get("request")
        problem = settings_problem(inner)
        if problem:
            ch.send(m.ERROR, m.dump({"message": problem}))
            return
        log(f"{fingerprint(ch.peer)}: settings {inner['op']} {inner.get('key', '')}")
        try:
            reply = ask_broker(SETTINGS_SOCKET, m.dump(inner), SETTINGS_TIMEOUT)
        except BrokerError as e:
            ch.send(m.ERROR, m.dump({"message": str(e)}))
            return
        ch.send(m.RESULT, reply)

    def op_model_key(self, ch: Channel, req: dict) -> None:
        """Install, check or remove the model broker's API key (never echoed or logged)."""
        action = req.get("action")
        if action not in MODEL_KEY_ACTIONS:
            ch.send(m.ERROR, m.dump({"message": "unknown model-key action"}))
            return
        if action == "set":
            problem = model_key_problem(req.get("key"))
            if problem:
                ch.send(m.ERROR, m.dump({"message": problem}))
                return
        log(f"{fingerprint(ch.peer)}: model-key {action}")
        try:
            if action == "set":
                model_key_write(MODEL_KEY, req["key"])
            elif action == "clear":
                removed = model_key_clear(MODEL_KEY)
        except OSError as e:
            # The path and the OS's reason only: the key is never part of an error.
            ch.send(m.ERROR, m.dump({"message": f"model key {action} failed on {MODEL_KEY}: "
                                                f"{e.strerror or type(e).__name__}"}))
            return
        if action != "status":
            restart_model_broker()
        reply = model_key_status(MODEL_KEY)
        if action == "clear":
            reply["removed"] = removed
        ch.send(m.RESULT, m.dump(reply))


OPS = {
    "info": Server.op_info,
    "run": Server.op_run,
    "shell": Server.op_shell,
    "push": Server.op_push,
    "pull": Server.op_pull,
    "trust-list": Server.op_trust_list,
    "trust-add": Server.op_trust_add,
    "trust-remove": Server.op_trust_remove,
    "settings": Server.op_settings,
    "model-key": Server.op_model_key,
}


class BrokerError(Exception):
    pass


def settings_problem(inner) -> str | None:
    """Why flipd won't forward this settings request, or None if it will."""
    if not isinstance(inner, dict):
        return "a settings request must be a JSON object"
    if inner.get("op") not in SETTINGS_OPS:
        return f"unknown settings operation {inner.get('op')!r}"
    if len(m.dump(inner)) + 1 > SETTINGS_MAX_REQUEST:
        return f"settings request longer than {SETTINGS_MAX_REQUEST} bytes"
    return None


def model_key_problem(key) -> str | None:
    """Why this isn't a plausible API key, or None. Never quotes the key."""
    if not isinstance(key, str) or not key:
        return "no model key given"
    if not MODEL_KEY_MIN <= len(key) <= MODEL_KEY_MAX:
        return (f"the model key must be {MODEL_KEY_MIN} to {MODEL_KEY_MAX} characters "
                f"(got {len(key)})")
    if not all("!" <= c <= "~" for c in key):
        return "the model key must be printable ASCII without spaces"
    return None


def model_key_status(path: Path) -> dict:
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return {"installed": False}
    return {"installed": True, "length": st.st_size, "mtime": int(st.st_mtime)}


def model_key_write(path: Path, key: str) -> None:
    """Replace the key file atomically: 0600 root:root, in a 0700 directory."""
    d = path.parent
    try:
        os.mkdir(d, 0o700)
    except FileExistsError:
        pass
    if not stat.S_ISDIR(os.lstat(d).st_mode):  # lstat: a symlink doesn't count
        raise NotADirectoryError(errno.ENOTDIR, "not a directory", str(d))
    os.chmod(d, 0o700)
    tmp = d / f".{path.name}.{os.getpid()}.{os.urandom(4).hex()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        if os.geteuid() == 0:
            os.fchown(fd, 0, 0)
        os.fchmod(fd, 0o600)
        os.write(fd, key.encode("ascii"))
        os.fsync(fd)
    except BaseException:
        os.close(fd)
        tmp.unlink(missing_ok=True)
        raise
    os.close(fd)
    try:
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    _fsync_dir(d)


def model_key_clear(path: Path) -> bool:
    try:
        os.unlink(path)
    except FileNotFoundError:
        return False
    _fsync_dir(path.parent)
    return True


def _fsync_dir(d: Path) -> None:
    fd = os.open(d, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def restart_model_broker() -> None:
    """Let a running broker pick up the change; a missing unit or systemctl is fine."""
    try:
        subprocess.run(MODEL_RESTART, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, env=SHELL_ENV, timeout=MODEL_RESTART_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as e:
        log(f"model-key: couldn't restart the model broker: {e}")


def ask_broker(path: str, line: bytes, timeout: float) -> bytes:
    """Send one request line to the broker; return its reply line (a JSON object)."""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout)
            sock.connect(path)
            sock.sendall(line + b"\n")
            with sock.makefile("rb") as f:
                reply = f.readline(SETTINGS_MAX_REPLY + 1)
    except (FileNotFoundError, ConnectionRefusedError) as e:
        raise BrokerError(f"the settings broker isn't running: {e.strerror}") from None
    except socket.timeout:
        raise BrokerError("the settings broker didn't answer in time") from None
    except OSError as e:
        raise BrokerError(f"the settings broker isn't reachable: {e.strerror or e}") from None
    if len(reply) > SETTINGS_MAX_REPLY:
        raise BrokerError(f"the settings broker's reply is longer than "
                          f"{SETTINGS_MAX_REPLY} bytes")
    if not reply.endswith(b"\n"):
        raise BrokerError("the settings broker closed the connection without a reply")
    try:
        if not isinstance(json.loads(reply), dict):
            raise ValueError
    except ValueError:  # bad UTF-8 is a ValueError too
        raise BrokerError("the settings broker's reply isn't a JSON object") from None
    return reply.rstrip(b"\n")


def _pump(fd: int, ch: Channel, msg_type: int) -> None:
    """Forward everything read from fd as msg_type until EOF."""
    while True:
        try:
            data = os.read(fd, m.CHUNK)
        except OSError:  # EIO on a pty when the shell exits
            data = b""
        if not data:
            return
        try:
            ch.send(msg_type, data)
        except LinkClosed:
            return


def _kill(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    proc.wait()


def _set_winsize(fd: int, rows: int, cols: int) -> None:
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", int(rows), int(cols), 0, 0))


def open_serial(path: str) -> int:
    fd = os.open(path, os.O_RDWR | os.O_NOCTTY)
    tty.setraw(fd)
    attrs = termios.tcgetattr(fd)
    attrs[2] |= termios.CLOCAL  # ignore modem control lines
    termios.tcsetattr(fd, termios.TCSANOW, attrs)
    return fd


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--device", default=DEVICE)
    ap.add_argument("--identity", type=Path, default=IDENTITY)
    ap.add_argument("--trusted", type=Path, default=TRUSTED)
    args = ap.parse_args()
    identity = load_private(args.identity)
    log(f"flipd: phone key {fingerprint(public_bytes(identity.public_key()))}, "
        f"{len(read_trusted(args.trusted))} trusted computer(s)")
    while True:
        try:
            fd = open_serial(args.device)
        except OSError as e:
            log(f"waiting for {args.device}: {e.strerror}")
            time.sleep(2)
            continue
        log(f"listening on {args.device}")
        try:
            Server(FdTransport(fd), identity, args.trusted).serve_forever()
        except LinkClosed as e:
            log(f"serial line closed ({e}); reopening")
        finally:
            os.close(fd)
        time.sleep(1)


if __name__ == "__main__":
    main()
