"""Read one answer from the user without input()'s terminal trap.

On a terminal, input() reads through CPython's C line reader, which measures
the line with strlen(). A NUL byte -- what Ctrl+Space types, easy to hit by
accident -- ends the string early, so the reader never sees the newline and
keeps waiting: the prompt shows "^@y", Enter does nothing, and only Ctrl+C
gets out. A run that took twenty minutes then looks hung at its last question.

sys.stdin.readline() reads the same terminal line without that limit, so on a
terminal it is used instead, and control characters are dropped from the
answer either way. Off a terminal input() is kept: it behaves there, and it is
what the test suite stubs.
"""
import re
import sys

_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def _stdin_is_tty() -> bool:
    try:
        return bool(sys.stdin and sys.stdin.isatty())
    except (AttributeError, ValueError, OSError):
        return False


def ask(prompt: str) -> str:
    """The user's answer, stripped of control characters and outer whitespace.

    Raises EOFError when stdin is closed and KeyboardInterrupt on Ctrl+C,
    the same as input(), so callers keep their existing handlers.
    """
    if _stdin_is_tty():
        sys.stdout.write(prompt)
        sys.stdout.flush()
        line = sys.stdin.readline()
        if not line:
            raise EOFError
    else:
        line = input(prompt)
    return _CONTROL.sub("", line).strip()
