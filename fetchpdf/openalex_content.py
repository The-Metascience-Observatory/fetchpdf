"""OpenAlex's paid full-text (content) API: which failed papers it has, what
they would cost, what the key can spend, and the download itself.

Checked against the live API on 2026-12-05:

* ``GET api.openalex.org/works?filter=doi:a|b|c&select=id,doi,has_content,
  primary_location`` answers up to 100 DOIs in one list call ($0.0001).
  ``has_content.pdf`` says whether OpenAlex holds a PDF copy, and
  ``primary_location.source.display_name`` names the journal.
* ``GET api.openalex.org/rate-limit?api_key=KEY`` is free and reports
  ``daily_remaining_usd`` (the free $1/day allowance, reset at midnight UTC),
  ``prepaid_remaining_usd`` and ``endpoint_costs_usd.content`` -- the price of
  one PDF ($0.01).
* ``GET content.openalex.org/works/{W-id}.pdf?api_key=KEY`` is the download.
  It takes an OpenAlex work id, not a DOI, and the key only as a query
  parameter. A 4xx/5xx costs nothing; a 429 whose reason is ``daily_budget``
  means the key has nothing left to spend today.
* A work's ``type`` matters: records that are not papers (NOT_PAPERS) are not
  offered -- except supplements on a run that asked for supplementary files.

The key never appears in anything this module returns or prints.
"""
from __future__ import annotations

import os
import time
from dataclasses import dataclass
from typing import Callable, Dict, Iterable, List, Optional

import requests

from ._http import POLITE_USER_AGENT

API = "https://api.openalex.org"
CONTENT = "https://content.openalex.org"

#: The documented price of one content download, used only when /rate-limit
#: cannot be read. The live figure wins whenever there is one.
DEFAULT_PDF_PRICE_USD = 0.01

#: DOIs per list call. The doi filter takes 100; 50 keeps the URL well short of
#: what proxies truncate, and the call costs the same either way.
BATCH = 50

#: OpenAlex work types that are not papers, so their PDF is not offered:
#: {type: how the offer names it}. The first two were measured: in a run of 27
#: purchases, 5 APA ``*.supp`` records (the PDF was the supplement or an Open
#: Practices Disclosure Form, never titled "Supplemental Material for ...") and
#: 2 peer-review records (an F1000 report whose PDF was the whole article; a
#: PCI "Author response" whose PDF was the recommendation) were 7 of the 12
#: files the identity check discarded after they were paid for. The rest --
#: covers and contents pages, datasets, encyclopedia entries, library guides,
#: grants, OpenAlex's catch-all -- are not what a paper fetcher is for.
#:
#: ``erratum`` and ``retraction`` are deliberately absent. Both carry their own
#: DOI, and OpenAlex's PDF for them is the notice itself (sampled 2026-12-07:
#: Springer, Nature, Wiley, Hindawi, MDPI, IOP, Emerald), which prints its own
#: title and passes the identity check. A run that lists one wants the notice.
SUPPLEMENT = "supplementary-materials"

NOT_PAPERS = {
    "supplementary-materials": "supplementary material",
    "peer-review": "peer review",
    "paratext": "front matter",
    "dataset": "dataset",
    "reference-entry": "reference entry",
    "libguides": "library guide",
    "grant": "grant",
    "other": "other",
}

_HEADERS = {"User-Agent": POLITE_USER_AGENT, "Accept": "application/json"}


def api_key() -> Optional[str]:
    from . import _env  # noqa: F401 - loads .env.local
    return os.getenv("OPENALEXAPIKEY") or None


@dataclass
class Balance:
    daily_remaining_usd: float
    prepaid_remaining_usd: float
    pdf_price_usd: float
    resets_in_seconds: Optional[int] = None

    @property
    def available_usd(self) -> float:
        return self.daily_remaining_usd + self.prepaid_remaining_usd


@dataclass
class Available:
    doi: str            # as asked, not as OpenAlex spells it
    work_id: str        # "W2159974629"
    journal: str = ""   # the primary location's source name, "" when OpenAlex has none
    kind: str = ""      # OpenAlex's work type, "article", "supplementary-materials", ...

    @property
    def is_supplement(self) -> bool:
        return self.kind == SUPPLEMENT

    @property
    def pdf_url(self) -> str:
        """The download URL without the key: safe to print and to record."""
        return f"{CONTENT}/works/{self.work_id}.pdf"


def _norm(doi: str) -> str:
    doi = (doi or "").strip().lower()
    for prefix in ("https://doi.org/", "http://doi.org/", "doi:"):
        if doi.startswith(prefix):
            doi = doi[len(prefix):]
    return doi


def supplement_parent(doi: str) -> Optional[str]:
    """The paper a supplement's DOI belongs to, when the DOI says so.

    APA mints its supplements as the article's DOI plus ".supp"
    (10.1037/xge0001886.supp). Other publishers' supplement DOIs name no
    parent, and None is returned for them.
    """
    d = (doi or "").strip()
    if d.lower().endswith(".supp") and len(d) > 5:
        return d[:-5]
    return None


def _filterable(doi: str) -> bool:
    # "|" separates values and "," separates filters in OpenAlex's syntax;
    # a DOI holding either cannot be asked for in a list call.
    return doi.startswith("10.") and "|" not in doi and "," not in doi


def find_available(dois: Iterable[str], key: Optional[str] = None,
                   session=None, timeout: float = 30,
                   skipped: Optional[Dict[str, str]] = None,
                   supplements: bool = False) -> Dict[str, Available]:
    """{doi: Available} for each DOI OpenAlex holds a PDF of.

    One list call per BATCH DOIs. A call that fails leaves its DOIs out
    rather than ending the check: the answer is "not known to be available".
    Works whose type is in NOT_PAPERS are left out too -- supplements
    excepted when *supplements* is true, for a run that asked for them; when
    *skipped* is given it is filled with {doi as asked: OpenAlex type} for
    each work left out.
    """
    http = session or requests
    wanted: Dict[str, str] = {}
    for doi in dois:
        n = _norm(doi)
        if _filterable(n) and n not in wanted:
            wanted[n] = doi
    found: Dict[str, Available] = {}
    keys = list(wanted)
    for i in range(0, len(keys), BATCH):
        chunk = keys[i:i + BATCH]
        params = {
            "filter": "doi:" + "|".join(chunk),
            "select": "id,doi,type,has_content,primary_location",
            "per_page": 100,
        }
        if key:
            params["api_key"] = key
        try:
            r = http.get(f"{API}/works", params=params, headers=_HEADERS, timeout=timeout)
            if r.status_code != 200:
                continue
            results = r.json().get("results") or []
        except (requests.RequestException, ValueError):
            continue
        for work in results:
            doi = _norm(work.get("doi") or "")
            if doi not in wanted or doi in found:
                continue
            if not (work.get("has_content") or {}).get("pdf"):
                continue
            kind = (work.get("type") or "").strip().lower()
            if kind in NOT_PAPERS and not (supplements and kind == SUPPLEMENT):
                if skipped is not None:
                    skipped[wanted[doi]] = kind
                continue
            work_id = (work.get("id") or "").rstrip("/").rsplit("/", 1)[-1]
            if work_id.startswith("W"):
                source = (work.get("primary_location") or {}).get("source") or {}
                found[doi] = Available(doi=wanted[doi], work_id=work_id,
                                       journal=(source.get("display_name") or "").strip(),
                                       kind=kind)
    if skipped is not None:
        # A DOI OpenAlex lists twice -- a supplement record and the paper --
        # is offered, not skipped.
        for d in found:
            skipped.pop(wanted[d], None)
    # In the order asked, so the prompt and the downloads follow the run.
    return {wanted[d]: found[d] for d in keys if d in found}


def balance(key: str, session=None, timeout: float = 20) -> Optional[Balance]:
    """What the key can still spend, or None when OpenAlex will not say."""
    http = session or requests
    try:
        r = http.get(f"{API}/rate-limit", params={"api_key": key},
                     headers=_HEADERS, timeout=timeout)
        if r.status_code != 200:
            return None
        limits = (r.json() or {}).get("rate_limit") or {}
    except (requests.RequestException, ValueError, AttributeError):
        return None
    try:
        price = (limits.get("endpoint_costs_usd") or {}).get("content")
        resets = limits.get("resets_in_seconds")
        return Balance(
            daily_remaining_usd=float(limits.get("daily_remaining_usd") or 0),
            prepaid_remaining_usd=float(limits.get("prepaid_remaining_usd") or 0),
            pdf_price_usd=float(price) if price is not None else DEFAULT_PDF_PRICE_USD,
            resets_in_seconds=int(resets) if resets is not None else None,
        )
    except (TypeError, ValueError):
        return None


class BudgetExhausted(Exception):
    """OpenAlex refused with 429 daily_budget: nothing more can be bought today."""


def download_pdf(item: Available, save_path: str, key: str, session=None,
                 timeout: float = 60, retries: int = 2) -> Optional[str]:
    """Write *item*'s PDF to *save_path*. None on success, else the reason.

    Written through a temporary file, so a failed or partial download never
    leaves anything at *save_path*. Raises BudgetExhausted when the key is out
    of credit, so the caller stops instead of paying nothing for N refusals.
    """
    http = session or requests
    for attempt in range(retries + 1):
        try:
            r = http.get(item.pdf_url, params={"api_key": key},
                         headers={"User-Agent": POLITE_USER_AGENT},
                         timeout=timeout)
        except requests.RequestException as exc:
            if attempt < retries:
                time.sleep(1 + attempt)
                continue
            return f"network error ({type(exc).__name__})"
        if r.status_code == 429:
            reason = _reason(r)
            if reason == "daily_budget":
                raise BudgetExhausted()
            if attempt < retries:   # per-second limits: free, wait and retry
                time.sleep(_retry_after(r, 1 + attempt))
                continue
            return f"rate limited ({reason or 'HTTP 429'})"
        if r.status_code in (500, 502, 503, 504) and attempt < retries:
            time.sleep(_retry_after(r, 1 + attempt))
            continue
        if r.status_code != 200:
            return f"HTTP {r.status_code}"
        body = r.content or b""
        if b"%PDF" not in body[:1024]:
            return "the response was not a PDF"
        folder = os.path.dirname(save_path)
        if folder:
            os.makedirs(folder, exist_ok=True)
        tmp = save_path + ".openalex.part"
        try:
            with open(tmp, "wb") as f:
                f.write(body)
            os.replace(tmp, save_path)
        except OSError as exc:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            return f"could not write the file ({exc.strerror or exc})"
        return None
    return "gave up after retries"


def _reason(response) -> str:
    try:
        return str((response.json() or {}).get("reason") or "")
    except (ValueError, AttributeError):
        return ""


def _retry_after(response, default: float) -> float:
    try:
        return min(float(response.headers.get("Retry-After")), 30.0)
    except (TypeError, ValueError, AttributeError):
        return default


def money(usd: float, floor: bool = False) -> str:
    """$0.37 -- and $0.0001 is not shown as $0.00 when it is the whole cost.

    *floor* for a balance: $0.9985 left is "$0.99", since it buys 99 PDFs.
    """
    if floor:
        import math
        return f"${math.floor(usd * 100 + 1e-9) / 100:,.2f}"
    if 0 < usd < 0.005:
        return f"${usd:.4f}".rstrip("0")
    return f"${usd:,.2f}"


def affordable(n: int, bal: Optional[Balance]) -> int:
    """How many of *n* PDFs the balance pays for (all of them when unknown)."""
    if bal is None or bal.pdf_price_usd <= 0:
        return n
    # The epsilon keeps $1.00 / $0.01 from flooring to 99.
    return max(0, min(n, int(bal.available_usd / bal.pdf_price_usd + 1e-9)))


def download_many(items: List[Available], save_path_for: Callable[[str], str],
                  key: str, accept: Callable[[Available, str], bool],
                  report: Callable[[int, int, Available, Optional[str]], None],
                  workers: int = 4, session=None) -> List[Available]:
    """Download *items*; return those whose file was kept.

    *accept(item, path)* is the run's identity check and may delete the file.
    *report(i, n, item, reason)* is told about each paper as it finishes
    (reason None = kept). Stops starting new downloads once the budget runs
    out; the ones not started are reported as such.
    """
    from concurrent.futures import ThreadPoolExecutor
    import threading

    stop = threading.Event()
    kept: List[Available] = []
    lock = threading.Lock()
    done = [0]
    n = len(items)

    def one(item: Available) -> None:
        if stop.is_set():
            reason = "not attempted: OpenAlex credit ran out"
        else:
            path = save_path_for(item.doi)
            try:
                reason = download_pdf(item, path, key, session=session)
            except BudgetExhausted:
                stop.set()
                reason = "OpenAlex credit ran out"
            if reason is None and not accept(item, path):
                reason = "the PDF did not match this paper and was discarded"
        with lock:
            done[0] += 1
            if reason is None:
                kept.append(item)
            report(done[0], n, item, reason)

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        list(pool.map(one, items))
    order = {id(it): i for i, it in enumerate(items)}
    return sorted(kept, key=lambda it: order[id(it)])


NO_JOURNAL = "(no journal listed)"


def by_journal(items: List[Available]) -> List[tuple]:
    """[(journal, count)], most papers first, then by name."""
    counts: Dict[str, int] = {}
    for it in items:
        name = it.journal or NO_JOURNAL
        counts[name] = counts.get(name, 0) + 1
    return sorted(counts.items(), key=lambda kv: (-kv[1], kv[0].lower()))


def parse_selection(text: str, size: int) -> Optional[List[int]]:
    """"1,3,5-7" -> [0, 2, 4, 5, 6] (0-based, in order, no repeats).

    None when any part is not a number or range within 1..*size*.
    """
    chosen: List[int] = []
    for part in text.replace(" ", ",").split(","):
        if not part:
            continue
        lo, sep, hi = part.partition("-")
        if not lo.isdigit() or (sep and not hi.isdigit()):
            return None
        first, last = int(lo), int(hi) if sep else int(lo)
        if not (1 <= first <= last <= size):
            return None
        for i in range(first - 1, last):
            if i not in chosen:
                chosen.append(i)
    return chosen or None
