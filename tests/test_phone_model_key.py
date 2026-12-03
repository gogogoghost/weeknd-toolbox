"""`flip phone model-key`: reading, checking and sending the key without ever showing it."""

import io
from contextlib import contextmanager

import pytest
from typer.testing import CliRunner

from flip import cli, phone
from flip.link.client import LinkError
from flip.util import FlipError

KEY = "tgp_v1_" + "Xk7" * 14  # made up
MTIME = 1796300000


class FakeFlipd:
    """Stands in for flipd's model-key op, one call per session."""

    def __init__(self, error=None):
        self.calls, self.sessions, self.error, self.installed = [], 0, error, None

    def call(self, op, **fields):
        assert op == "model-key"
        if self.error:
            raise LinkError(self.error)
        self.calls.append(fields)
        if fields["action"] == "set":
            self.installed = fields["key"]
        elif fields["action"] == "clear":
            removed, self.installed = self.installed is not None, None
            return {"installed": False, "removed": removed}
        if self.installed is None:
            return {"installed": False}
        return {"installed": True, "length": len(self.installed), "mtime": MTIME}

    @contextmanager
    def session(self, port=None):
        self.sessions += 1
        yield self


class Tty(io.StringIO):
    def isatty(self):
        return True


def test_read_key_from_a_pipe_strips_the_newline():
    assert phone.read_model_key(io.StringIO(KEY + "\n"), ask=None) == KEY


def test_read_key_from_a_terminal_uses_the_no_echo_prompt():
    prompts = []

    def ask(prompt):
        prompts.append(prompt)
        return KEY
    assert phone.read_model_key(Tty(), ask) == KEY
    assert prompts and "not shown" in prompts[0]


def test_read_key_eof_at_the_prompt_is_a_plain_error():
    def ask(prompt):
        raise EOFError
    with pytest.raises(FlipError, match="no model key given"):
        phone.read_model_key(Tty(), ask)


@pytest.mark.parametrize("text, message", [
    ("", "no model key given"),
    ("\n", "no model key given"),
    ("too-short", "16 to 512 characters"),
    ("x" * 513, "16 to 512 characters"),
    (KEY[:9] + " " + KEY[9:], "printable ASCII"),
    (KEY[:9] + "\t" + KEY[9:], "printable ASCII"),
    (KEY + "é", "printable ASCII"),
])
def test_read_key_validates_without_quoting_it(text, message):
    with pytest.raises(FlipError, match=message) as e:
        phone.read_model_key(io.StringIO(text), ask=None)
    assert KEY[:12] not in str(e.value)


def test_set_sends_the_key_once():
    f = FakeFlipd()
    status = phone.model_key_set(f.session, KEY)
    assert f.calls == [{"action": "set", "key": KEY}] and f.sessions == 1
    assert status["length"] == len(KEY)


def test_set_refuses_a_bad_key_before_connecting():
    f = FakeFlipd()
    with pytest.raises(FlipError, match="printable ASCII"):
        phone.model_key_set(f.session, KEY + " ")
    assert f.sessions == 0


def test_old_flipd_says_how_to_update():
    f = FakeFlipd(error="unknown operation 'model-key'")
    with pytest.raises(FlipError, match="flipd is too old for model-key.*flip sd build"
                                        ".*flip sd update") as e:
        phone.model_key_set(f.session, KEY)
    assert KEY not in str(e.value)
    assert e.value.__cause__ is None  # the chained LinkError isn't shown either


def test_other_link_errors_pass_through():
    f = FakeFlipd(error="model key set failed on /etc/credstore/flip-together.key: "
                        "No space left on device")
    with pytest.raises(LinkError, match="No space left"):
        phone.model_key_status(f.session)


def test_clear_asks_first():
    f = FakeFlipd()
    f.installed = KEY
    with pytest.raises(FlipError, match="aborted"):
        phone.model_key_clear(f.session, lambda q: False)
    assert f.sessions == 0 and f.installed == KEY
    assert phone.model_key_clear(f.session, lambda q: True) == \
        {"installed": False, "removed": True}


def test_status_line_never_shows_the_key():
    assert phone.model_key_line({"installed": False}) == "no model key installed"
    line = phone.model_key_line({"installed": True, "length": 49, "mtime": MTIME})
    assert line.startswith("model key installed (49 characters, set 20")


# --- the commands ------------------------------------------------------------

@pytest.fixture
def fake(monkeypatch):
    f = FakeFlipd()
    ports = []

    def session(port=None):
        ports.append(port)
        return f.session()

    monkeypatch.setattr(phone, "session", session)
    f.ports = ports
    return f


def run(*args, input=None):
    return CliRunner().invoke(cli.app, ["phone", "model-key", *args], input=input)


def test_cli_set_from_stdin(fake):
    r = run("set", "--port", "/dev/ttyACM9", input=KEY + "\n")
    assert r.exit_code == 0, r.output
    assert fake.installed == KEY and fake.ports == ["/dev/ttyACM9"]
    assert r.output == f">> model key installed on the phone ({len(KEY)} characters)\n"
    assert KEY[:8] not in r.output


def test_cli_set_bad_key_is_an_error_without_the_key(fake):
    bad = KEY[:20] + " " + KEY[20:]
    r = run("set", input=bad)
    assert r.exit_code != 0 and isinstance(r.exception, FlipError)
    assert fake.sessions == 0
    assert KEY[:8] not in r.output + str(r.exception)


def test_cli_status(fake):
    r = run("status")
    assert (r.exit_code, r.output) == (0, ">> no model key installed\n")
    fake.installed = KEY
    r = run("status")
    assert r.exit_code == 0 and f"({len(KEY)} characters, set " in r.output
    assert KEY[:8] not in r.output


def test_cli_clear_confirms_unless_yes(fake):
    fake.installed = KEY
    r = run("clear", input="n\n")
    assert r.exit_code != 0 and fake.installed == KEY
    r = run("clear", input="y\n")
    assert r.exit_code == 0 and r.output.endswith(">> model key removed\n")
    r = run("clear", "--yes")
    assert (r.exit_code, r.output) == (0, ">> no model key was installed\n")


def test_cli_tracebacks_hide_local_variables():
    assert cli.app.pretty_exceptions_show_locals is False
