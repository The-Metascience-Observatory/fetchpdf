"""Run-level circuit breaker for Europe PMC.

Every record asks Europe PMC by DOI three or more times (the PubMed-ID lookup,
the eScholarship fallback, the main chain, the abstract fetch), each with a
20 s timeout and three tries. Seen 2026-12-14: with the host unresponsive,
one DOI spent over a minute waiting on it, and a batch pays that per record.

One call that exhausts its retries on a timeout or a refused connection is
already three failures in a row, so it takes the host out for a while: later
calls fail at once instead of waiting. After COOLDOWN_S the next call is let
through, so a long batch recovers from a short outage.

Its own module because fetchpdf.py and retrieval/http.py both need it and the
latter cannot import the former.
"""

import threading
import time
from urllib.parse import urlparse

#: How long a down host is skipped before it is tried again.
COOLDOWN_S = 600.0

_lock = threading.Lock()
_down_until = 0.0
_warned = False


def is_epmc(url: str) -> bool:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if host == "www.ebi.ac.uk":
        return parsed.path.startswith("/europepmc")
    return host == "europepmc.org" or host.endswith(".europepmc.org")


def is_down(url: str) -> bool:
    """True while *url* is a Europe PMC address and the host is marked down."""
    if not is_epmc(url):
        return False
    with _lock:
        return time.monotonic() < _down_until


def note_unreachable(url: str) -> None:
    """Record that a call to *url* exhausted its retries without an answer."""
    global _down_until, _warned
    if not is_epmc(url):
        return
    with _lock:
        _down_until = time.monotonic() + COOLDOWN_S
        warn, _warned = not _warned, True
    if warn:
        print(f"\033[93m⚠️  Europe PMC is not answering; skipping it for the next "
              f"{COOLDOWN_S / 60:.0f} minutes.\033[0m")


def reset() -> None:
    global _down_until, _warned
    with _lock:
        _down_until = 0.0
        _warned = False
