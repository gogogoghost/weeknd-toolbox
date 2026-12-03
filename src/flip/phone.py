"""Talk to the phone running SD-card Linux over the wired flip-link connection."""

from __future__ import annotations

import os
import socket
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Callable, ContextManager, TextIO

from flip import config
from flip.link import client, keys as lkeys
from flip.link.secure import HandshakeError, Rejected, fingerprint
from flip.link.server import MODEL_KEY_MAX, model_key_problem
from flip.util import FlipError, run, say

UDEV_RULE_NAME = "70-flip-link.rules"
# Lets the logged-in user open the phone's port, and keeps ModemManager from
# probing it with AT commands.
UDEV_RULE = (
    f'SUBSYSTEM=="tty", ATTRS{{product}}=="{client.USB_PRODUCT}", '
    'ENV{ID_MM_DEVICE_IGNORE}="1", TAG+="uaccess"\n'
)


def ensure_host_key():
    config.ensure_config_dir()
    path = config.host_key()
    if not path.exists():
        say(f"creating this computer's flip-link key: {path}")
        return lkeys.generate(path)
    try:
        return lkeys.load_private(path)
    except lkeys.KeyFileError as e:
        raise FlipError(str(e)) from e


def host_public() -> str:
    return lkeys.encode_public(lkeys.public_bytes(ensure_host_key().public_key()))


def host_label() -> str:
    return f"{os.environ.get('USER', 'user')}@{socket.gethostname()}"


def phone_public() -> bytes:
    path = config.phone_key()
    try:
        return lkeys.decode_public(path.read_text())
    except FileNotFoundError:
        raise FlipError(
            f"no phone key at {path}. It is written by `flip sd build`; on another computer, "
            "run `flip phone pin <key>` with the key `flip phone trust add` printed.") from None
    except lkeys.KeyFileError as e:
        raise FlipError(f"{path}: {e}") from e


def pin_phone(key_text: str) -> str:
    try:
        raw = lkeys.decode_public(key_text)
    except lkeys.KeyFileError as e:
        raise FlipError(str(e)) from e
    path = config.phone_key()
    if path.exists() and path.read_text().strip() != key_text.strip():
        raise FlipError(f"{path} already holds a different phone key; delete it first if "
                        "you really replaced the phone")
    config.ensure_config_dir()
    path.write_text(lkeys.encode_public(raw) + "\n")
    return fingerprint(raw)


@contextmanager
def session(port: str | None = None):
    identity = ensure_host_key()
    expected = phone_public()
    try:
        s, fd = client.connect(identity, expected, port)
    except Rejected as e:
        raise FlipError(f"the phone refused this computer: {e}\n"
                        f"   This computer's key: {host_public()}\n"
                        "   Add it from a trusted computer with `flip phone trust add`.") from e
    except (HandshakeError, client.LinkError) as e:
        raise FlipError(str(e)) from e
    try:
        yield s
    except client.LinkError as e:
        raise FlipError(str(e)) from e
    except HandshakeError as e:
        raise FlipError(f"connection to the phone failed: {e}") from e
    finally:
        os.close(fd)


def setup_host() -> None:
    """Install the udev rule (needs sudo)."""
    rule = config.OUT / UDEV_RULE_NAME
    rule.parent.mkdir(parents=True, exist_ok=True)
    rule.write_text(UDEV_RULE)
    dest = Path("/etc/udev/rules.d") / UDEV_RULE_NAME
    say(f"installing {dest} (asks for your password)")
    run(["sudo", "install", "-m", "644", rule, dest])
    run(["sudo", "udevadm", "control", "--reload"])
    run(["sudo", "udevadm", "trigger", "--subsystem-match=tty"])
    say("done; replug the phone if it is connected")


def host_ready() -> list[str]:
    """Problems that would stop `flip phone` from working on this computer."""
    problems = []
    if not (Path("/etc/udev/rules.d") / UDEV_RULE_NAME).exists():
        problems.append("udev rule not installed (`flip phone setup-host`)")
    if not config.phone_key().exists():
        problems.append("no phone key yet (`flip sd build` or `flip phone pin`)")
    return problems


# --- protected settings --------------------------------------------------------
# flipd relays each request to the phone's settings broker (settingsd), the
# same path the agent uses, so the broker's limits apply to the computer too.
# These take `open_session`, a callable returning a session() context manager,
# because one flip-link session carries one request.

OpenSession = Callable[[], ContextManager]

FLIPD_TOO_OLD = ("the phone's flipd is too old for settings. Run `flip sd build`, then "
                 "update the card with `flip sd update`.")


def settings_call(open_session: OpenSession, request: dict) -> dict:
    """One broker request through flipd; the broker's reply when it says ok."""
    with open_session() as s:
        try:
            reply = s.call("settings", request=request)
        except client.LinkError as e:
            # A flipd from before the settings op answers this way.
            if str(e) == "unknown operation 'settings'":
                raise FlipError(FLIPD_TOO_OLD) from e
            raise
    if not reply.get("ok"):
        raise FlipError(f"the phone refused: {reply.get('error', 'no reason given')}")
    return reply


def settings_list(open_session: OpenSession) -> dict:
    """{key: {"value", "type", "min"/"max" or "choices", "confirm", "root_only"}}"""
    return settings_call(open_session, {"op": "list"})["settings"]


def settings_get(open_session: OpenSession, key: str):
    return settings_call(open_session, {"op": "get", "key": key})["value"]


def settings_set(open_session: OpenSession, key: str, text: str) -> dict:
    """Set KEY from its command-line text; returns every value that changed."""
    value = setting_value(settings_list(open_session), key, text)
    return settings_call(open_session, {"op": "set", "key": key, "value": value})["changed"]


def setting_limits(info: dict) -> str:
    if info["type"] == "int":
        return f"a whole number from {info['min']} to {info['max']}"
    return "one of " + ", ".join(info["choices"])


def setting_value(settings: dict, key: str, text: str):
    """The value the broker expects for KEY, or a FlipError saying what's allowed."""
    info = settings.get(key)
    if info is None:
        raise FlipError(f"unknown setting {key!r}; known: {', '.join(sorted(settings))}")
    if info["type"] == "int":
        try:
            value = int(text)
        except ValueError:
            value = None
        if value is None or not info["min"] <= value <= info["max"]:
            raise FlipError(f"{key} takes {setting_limits(info)}, not {text!r}")
        return value
    if info["type"] == "choice":
        if text not in info["choices"]:
            raise FlipError(f"{key} takes {setting_limits(info)}, not {text!r}")
        return text
    raise FlipError(f"{key} has a type this flip doesn't know ({info['type']!r}); update flip")


def setting_line(key: str, info: dict) -> str:
    """One line of `flip phone settings list`."""
    if info["type"] == "int":
        notes = [f"{info['min']}..{info['max']}"]
    else:
        notes = ["|".join(info.get("choices", []))]
    if info.get("confirm"):
        notes.append("agent needs confirmation")
    if info.get("root_only"):
        notes.append("admin only")
    return f"{key} = {info['value']}  ({'; '.join(notes)})"


def changed_line(key: str, changed: dict) -> str:
    """E.g. "screen.idle_sleep = 300 (also screen.idle_off = 300)"."""
    also = [f"{k} = {v}" for k, v in changed.items() if k != key]
    line = f"{key} = {changed.get(key)}"
    return f"{line} (also {', '.join(also)})" if also else line


# --- model key -----------------------------------------------------------------
# The Together AI key for the phone's model broker. flipd writes it to one fixed
# root-only file; the key is never echoed, logged, saved here or put in an error.

MODEL_KEY_TOO_OLD = ("the phone's flipd is too old for model-key. Run `flip sd build`, then "
                     "update the card with `flip sd update`.")


def read_model_key(stdin: TextIO, ask: Callable[[str], str]) -> str:
    """The key from a pipe, or typed without echo when stdin is a terminal."""
    if stdin.isatty():
        try:
            text = ask("Together AI API key (not shown): ")
        except EOFError:
            text = ""
    else:
        text = stdin.readline(MODEL_KEY_MAX + 2)  # one line; more is too long anyway
    key = text.strip()
    problem = model_key_problem(key)
    if problem:
        raise FlipError(problem)
    return key


def model_key_call(open_session: OpenSession, action: str, **fields) -> dict:
    with open_session() as s:
        try:
            return s.call("model-key", action=action, **fields)
        except client.LinkError as e:
            if str(e) == "unknown operation 'model-key'":
                raise FlipError(MODEL_KEY_TOO_OLD) from None
            raise


def model_key_set(open_session: OpenSession, key: str) -> dict:
    problem = model_key_problem(key)
    if problem:
        raise FlipError(problem)
    return model_key_call(open_session, "set", key=key)


def model_key_status(open_session: OpenSession) -> dict:
    return model_key_call(open_session, "status")


def model_key_clear(open_session: OpenSession, confirm: Callable[[str], bool]) -> dict:
    if not confirm("Remove the model key from the phone? The agent can't use models "
                   "until you set it again."):
        raise FlipError("aborted, nothing was removed")
    return model_key_call(open_session, "clear")


def model_key_line(status: dict) -> str:
    """What `status` shows: length and install time (local), never any of the key."""
    if not status.get("installed"):
        return "no model key installed"
    when = datetime.fromtimestamp(status["mtime"]).strftime("%Y-%m-%d %H:%M")
    return f"model key installed ({status['length']} characters, set {when})"
