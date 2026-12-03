"""`flip phone settings`: value conversion, errors and output, with a fake session."""

from contextlib import contextmanager

import pytest
from typer.testing import CliRunner

from flip import cli, phone
from flip.link.client import LinkError
from flip.util import FlipError

SETTINGS = {
    "screen.idle_off": {"value": 600, "type": "int", "min": 30, "max": 7200,
                        "confirm": False, "root_only": False},
    "screen.idle_sleep": {"value": 900, "type": "int", "min": 30, "max": 7200,
                          "confirm": False, "root_only": False},
    "clock.format": {"value": "24h", "type": "choice", "choices": ["12h", "24h"],
                     "confirm": True, "root_only": False},
}


class FakeBroker:
    """Stands in for flipd + settingsd: answers `settings` calls, one per session."""

    def __init__(self, replies=None, error=None):
        self.requests, self.sessions, self.error = [], 0, error
        self.replies = replies or {}

    def call(self, op, **fields):
        assert op == "settings" and set(fields) == {"request"}
        if self.error:
            raise LinkError(self.error)
        req = fields["request"]
        self.requests.append(req)
        if req["op"] in self.replies:
            return self.replies[req["op"]]
        if req["op"] == "list":
            return {"ok": True, "settings": SETTINGS}
        if req["op"] == "get":
            return {"ok": True, "key": req["key"], "value": SETTINGS[req["key"]]["value"]}
        changed = {req["key"]: req["value"]}
        if req["key"] == "screen.idle_sleep" and req["value"] < 600:
            changed["screen.idle_off"] = req["value"]
        return {"ok": True, "changed": changed}

    @contextmanager
    def session(self, port=None):
        self.sessions += 1
        yield self


def test_set_converts_int_and_shows_the_coupled_key():
    b = FakeBroker()
    changed = phone.settings_set(b.session, "screen.idle_sleep", "300")
    assert b.requests[-1] == {"op": "set", "key": "screen.idle_sleep", "value": 300}
    assert b.sessions == 2  # list, then set: one request per session
    assert phone.changed_line("screen.idle_sleep", changed) == \
        "screen.idle_sleep = 300 (also screen.idle_off = 300)"
    assert phone.changed_line("screen.idle_off", {"screen.idle_off": 60}) == \
        "screen.idle_off = 60"


def test_set_choice_is_sent_as_text():
    b = FakeBroker()
    phone.settings_set(b.session, "clock.format", "12h")
    assert b.requests[-1] == {"op": "set", "key": "clock.format", "value": "12h"}


@pytest.mark.parametrize("key, text, message", [
    ("screen.idle_off", "ten", "screen.idle_off takes a whole number from 30 to 7200, not 'ten'"),
    ("screen.idle_off", "29", "from 30 to 7200, not '29'"),
    ("screen.idle_off", "7201", "from 30 to 7200"),
    ("screen.idle_off", "1.5", "a whole number"),
    ("clock.format", "am", "clock.format takes one of 12h, 24h, not 'am'"),
    ("screen.brightness", "5", "unknown setting 'screen.brightness'; known: clock.format, "
                               "screen.idle_off, screen.idle_sleep"),
])
def test_set_refuses_bad_values_before_sending(key, text, message):
    b = FakeBroker()
    with pytest.raises(FlipError) as e:
        phone.settings_set(b.session, key, text)
    assert message in str(e.value)
    assert [r["op"] for r in b.requests] == ["list"]


def test_unknown_type_from_a_newer_broker():
    settings = {"x.y": {"value": 1, "type": "float", "confirm": False, "root_only": False}}
    with pytest.raises(FlipError, match="update flip"):
        phone.setting_value(settings, "x.y", "1")


def test_broker_refusal_becomes_flip_error():
    b = FakeBroker(replies={"get": {"ok": False, "error": "unknown setting: 'nope'"}})
    with pytest.raises(FlipError, match="the phone refused: unknown setting: 'nope'"):
        phone.settings_get(b.session, "nope")


def test_old_flipd_says_how_to_update():
    b = FakeBroker(error="unknown operation 'settings'")
    with pytest.raises(FlipError, match="flipd is too old.*flip sd build.*flip sd update"):
        phone.settings_list(b.session)


def test_other_link_errors_pass_through():
    b = FakeBroker(error="the settings broker isn't running: No such file or directory")
    with pytest.raises(LinkError, match="isn't running"):
        phone.settings_list(b.session)


def test_list_lines():
    assert phone.setting_line("screen.idle_off", SETTINGS["screen.idle_off"]) == \
        "screen.idle_off = 600  (30..7200)"
    assert phone.setting_line("clock.format", SETTINGS["clock.format"]) == \
        "clock.format = 24h  (12h|24h; agent needs confirmation)"
    assert phone.setting_line("a.b", {**SETTINGS["screen.idle_off"], "root_only": True}) \
        .endswith("(30..7200; admin only)")


@pytest.fixture
def fake(monkeypatch):
    b = FakeBroker()
    ports = []

    def session(port=None):
        ports.append(port)
        return b.session()

    monkeypatch.setattr(phone, "session", session)
    b.ports = ports
    return b


def run(*args):
    return CliRunner().invoke(cli.app, ["phone", "settings", *args])


def test_cli_list_is_the_default(fake):
    for args in ([], ["list"]):
        r = run(*args)
        assert r.exit_code == 0, r.output
        assert "screen.idle_sleep = 900  (30..7200)" in r.output
        assert "clock.format = 24h" in r.output


def test_cli_get_and_set(fake):
    r = run("get", "screen.idle_off", "--port", "/dev/ttyACM9")
    assert (r.exit_code, r.output) == (0, "600\n")
    assert fake.ports == ["/dev/ttyACM9"]
    r = run("set", "screen.idle_sleep", "300")
    assert r.exit_code == 0, r.output
    assert r.output == ">> screen.idle_sleep = 300 (also screen.idle_off = 300)\n"


def test_cli_bad_value_is_an_error(fake):
    r = run("set", "screen.idle_off", "5")
    assert r.exit_code != 0
    assert isinstance(r.exception, FlipError)
    assert "from 30 to 7200" in str(r.exception)
