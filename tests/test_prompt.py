"""fetchpdf._prompt.ask: a stray Ctrl+Space must not freeze a terminal prompt."""
import io

import pytest

from fetchpdf import _prompt


class _FakeTty(io.StringIO):
    def isatty(self):
        return True


def _boom(_prompt_text):
    raise AssertionError("input() used on a terminal; its C reader stops at NUL")


def test_terminal_answer_after_ctrl_space_is_read(monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", _FakeTty("\x00y\n"))
    monkeypatch.setattr("builtins.input", _boom)
    assert _prompt.ask("Retry? [y/N]: ") == "y"
    assert capsys.readouterr().out == "Retry? [y/N]: "


def test_terminal_closed_raises_eof(monkeypatch):
    monkeypatch.setattr("sys.stdin", _FakeTty(""))
    with pytest.raises(EOFError):
        _prompt.ask("Retry? [y/N]: ")


def test_off_a_terminal_goes_through_input_and_drops_control_chars(monkeypatch):
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    monkeypatch.setattr("builtins.input", lambda _p: " \x00Y\x1b ")
    assert _prompt.ask("Retry? [y/N]: ") == "Y"
