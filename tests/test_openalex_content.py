"""OpenAlex's paid full-text API and the end-of-run offer. No network."""
import csv
import json

import pytest

from fetchpdf import fetchpdf as fp
from fetchpdf import openalex_content as oac

PDF = b"%PDF-1.7\n" + b"x" * 2000


class Resp:
    def __init__(self, status=200, payload=None, content=b"", headers=None):
        self.status_code = status
        self._payload = payload
        self.content = content
        self.headers = headers or {}

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


class Session:
    """Answers by URL prefix; records every call."""

    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def get(self, url, params=None, headers=None, timeout=None):
        self.calls.append((url, dict(params or {})))
        for prefix, answer in self.routes.items():
            if url.startswith(prefix):
                return answer(url, params or {}) if callable(answer) else answer
        raise AssertionError(f"unexpected GET {url}")


def _works(*entries):
    return Resp(payload={"results": [
        {"id": f"https://openalex.org/{wid}", "doi": f"https://doi.org/{doi}",
         "has_content": {"pdf": pdf, "grobid_xml": pdf},
         "primary_location": {"source": {"display_name": f"Journal {wid}"}}}
        for doi, wid, pdf in entries]})


RATE = {"rate_limit": {"daily_remaining_usd": 0.98, "prepaid_remaining_usd": 0,
                       "resets_in_seconds": 3700,
                       "endpoint_costs_usd": {"content": 0.01, "list": 0.0001}}}


def test_find_available_keeps_only_pdfs_in_asked_order_and_spelling():
    s = Session({oac.API + "/works": _works(
        ("10.1038/nature12373", "W1", True),
        ("10.1126/science.1", "W2", False),
        ("10.1001/jama.2020.1585", "W3", True))})
    got = oac.find_available(
        ["10.1001/JAMA.2020.1585", "10.1126/science.1", "10.1038/nature12373", "12345678"],
        key="k", session=s)
    assert list(got) == ["10.1001/JAMA.2020.1585", "10.1038/nature12373"]
    assert got["10.1038/nature12373"].pdf_url == "https://content.openalex.org/works/W1.pdf"
    assert got["10.1038/nature12373"].journal == "Journal W1"
    (url, params), = s.calls
    assert params["filter"].startswith("doi:") and params["api_key"] == "k"
    assert "primary_location" in params["select"]
    assert "12345678" not in params["filter"]


def _typed_works(*entries):
    return Resp(payload={"results": [
        {"id": f"https://openalex.org/{wid}", "doi": f"https://doi.org/{doi}", "type": kind,
         "has_content": {"pdf": True}, "primary_location": {"source": None}}
        for doi, wid, kind in entries]})


TYPED = _typed_works(
    ("10.1037/xge0001886", "W1", "article"),
    ("10.1037/xge0001886.supp", "W2", "supplementary-materials"),
    ("10.5256/f1000research.30013.r76816", "W3", "peer-review"),
    ("10.31234/osf.io/dfex3", "W4", "preprint"))
TYPED_DOIS = ["10.1037/xge0001886", "10.1037/xge0001886.supp",
              "10.5256/f1000research.30013.r76816", "10.31234/osf.io/dfex3"]


def test_find_available_leaves_out_supplements_and_peer_reviews():
    # Measured: OpenAlex's PDF for a .supp record is the supplement or a
    # disclosure form, and for a peer review the reviewed article -- the
    # identity check discards both, after they were paid for.
    s = Session({oac.API + "/works": TYPED})
    skipped = {}
    got = oac.find_available(TYPED_DOIS, session=s, skipped=skipped)
    assert list(got) == ["10.1037/xge0001886", "10.31234/osf.io/dfex3"]
    assert got["10.1037/xge0001886"].kind == "article"
    assert skipped == {"10.1037/xge0001886.supp": "supplementary-materials",
                       "10.5256/f1000research.30013.r76816": "peer-review"}
    assert "type" in s.calls[0][1]["select"].split(",")


def test_find_available_keeps_supplements_when_asked_but_never_peer_reviews():
    s = Session({oac.API + "/works": TYPED})
    skipped = {}
    got = oac.find_available(TYPED_DOIS, session=s, skipped=skipped, supplements=True)
    assert got["10.1037/xge0001886.supp"].is_supplement
    assert skipped == {"10.5256/f1000research.30013.r76816": "peer-review"}


@pytest.mark.parametrize("kind", ["paratext", "dataset", "reference-entry", "libguides",
                                  "grant", "other"])
def test_find_available_leaves_out_other_non_papers(kind):
    s = Session({oac.API + "/works": _typed_works(("10.1/x", "W1", kind))})
    skipped = {}
    assert oac.find_available(["10.1/x"], session=s, skipped=skipped,
                              supplements=True) == {}
    assert skipped == {"10.1/x": kind}


@pytest.mark.parametrize("kind", ["article", "preprint", "review", "letter", "editorial",
                                  "book-chapter", "erratum", "retraction"])
def test_find_available_offers_papers_and_notices(kind):
    # An erratum or retraction has its own DOI, and OpenAlex's PDF for it is
    # the notice, which prints its own title: a run that lists one wants it.
    s = Session({oac.API + "/works": _typed_works(("10.1/x", "W1", kind))})
    assert list(oac.find_available(["10.1/x"], session=s)) == ["10.1/x"]


def test_find_available_offers_a_doi_listed_as_both_supplement_and_paper():
    s = Session({oac.API + "/works": _typed_works(
        ("10.1/x", "W1", "supplementary-materials"), ("10.1/x", "W2", "article"))})
    skipped = {}
    got = oac.find_available(["10.1/x"], session=s, skipped=skipped)
    assert got["10.1/x"].work_id == "W2" and skipped == {}


def test_supplement_parent():
    assert oac.supplement_parent("10.1037/xge0001886.supp") == "10.1037/xge0001886"
    assert oac.supplement_parent("10.1037/XGE0001886.SUPP") == "10.1037/XGE0001886"
    assert oac.supplement_parent("10.6084/m9.figshare.123") is None
    assert oac.supplement_parent(".supp") is None


def test_find_available_batches_and_survives_a_failed_batch():
    dois = [f"10.1/{i}" for i in range(oac.BATCH + 5)]

    def answer(url, params):
        asked = params["filter"][4:].split("|")
        if "10.1/0" in asked:
            return Resp(status=503)
        return _works(*[(d, f"W{d[5:]}", True) for d in asked])
    s = Session({oac.API + "/works": answer})
    got = oac.find_available(dois, session=s)
    assert len(s.calls) == 2
    assert list(got) == dois[oac.BATCH:]
    assert "api_key" not in s.calls[0][1]


def test_balance_reads_daily_and_prepaid_and_price():
    rate = json.loads(json.dumps(RATE))
    rate["rate_limit"]["prepaid_remaining_usd"] = 5
    bal = oac.balance("k", session=Session({oac.API + "/rate-limit": Resp(payload=rate)}))
    assert bal.available_usd == pytest.approx(5.98)
    assert bal.pdf_price_usd == 0.01 and bal.resets_in_seconds == 3700


def test_balance_is_none_when_unreadable():
    assert oac.balance("k", session=Session({oac.API: Resp(status=503)})) is None


def test_affordable_and_money():
    bal = oac.Balance(1.0, 0, 0.01)
    assert oac.affordable(150, bal) == 100
    assert oac.affordable(3, bal) == 3
    assert oac.affordable(3, oac.Balance(0.005, 0, 0.01)) == 0
    assert oac.affordable(7, None) == 7
    assert oac.money(0.37) == "$0.37" and oac.money(12.5) == "$12.50"
    assert oac.money(0.0001) == "$0.0001"
    assert oac.money(0.9985, floor=True) == "$0.99"
    assert oac.money(1.0, floor=True) == "$1.00"


def test_download_writes_pdf_and_refuses_html(tmp_path):
    item = oac.Available("10.1/x", "W9")
    s = Session({oac.CONTENT: Resp(content=PDF)})
    path = tmp_path / "sub" / "x.pdf"
    assert oac.download_pdf(item, str(path), "k", session=s) is None
    assert path.read_bytes() == PDF
    assert s.calls[0] == ("https://content.openalex.org/works/W9.pdf", {"api_key": "k"})

    bad = tmp_path / "y.pdf"
    s = Session({oac.CONTENT: Resp(content=b"<html>nope</html>")})
    assert "not a PDF" in oac.download_pdf(item, str(bad), "k", session=s)
    assert not bad.exists() and not list(tmp_path.glob("*.part"))


def test_download_raises_when_budget_is_spent(tmp_path):
    s = Session({oac.CONTENT: Resp(status=429, payload={"reason": "daily_budget"})})
    with pytest.raises(oac.BudgetExhausted):
        oac.download_pdf(oac.Available("10.1/x", "W9"), str(tmp_path / "x.pdf"), "k", session=s)


def test_download_many_stops_after_budget_runs_out(tmp_path):
    items = [oac.Available(f"10.1/{i}", f"W{i}") for i in range(4)]

    def answer(url, params):
        if url.endswith("W0.pdf"):
            return Resp(content=PDF)
        return Resp(status=429, payload={"reason": "daily_budget"})
    seen = []
    kept = oac.download_many(
        items, lambda d: str(tmp_path / (d.replace("/", "_") + ".pdf")), "k",
        accept=lambda item, path: True,
        report=lambda i, n, item, reason: seen.append((item.doi, reason)),
        workers=1, session=Session({oac.CONTENT: answer}))
    assert [k.doi for k in kept] == ["10.1/0"]
    assert seen[1][1] == "OpenAlex credit ran out"
    assert all(r.startswith("not attempted") for _, r in seen[2:])


# ---------------------------------------------------------------- the offer

@pytest.fixture
def fake_oac(monkeypatch, tmp_path):
    """OpenAlex has PDFs for every 10.1038 DOI; downloads write a real PDF."""
    state = {"bal": oac.Balance(0.98, 0, 0.01, 3700), "downloads": []}
    monkeypatch.setattr(oac, "api_key", lambda: "secret-key")
    monkeypatch.setattr(oac, "find_available", lambda dois, key=None, **kw: {
        d: oac.Available(d, f"W{i}") for i, d in enumerate(dois) if d.startswith("10.1038")})
    monkeypatch.setattr(oac, "balance", lambda key: state["bal"])

    def download_pdf(item, path, key, session=None):
        state["downloads"].append(item.doi)
        with open(path, "wb") as f:
            f.write(PDF)
    monkeypatch.setattr(oac, "download_pdf", download_pdf)
    monkeypatch.setattr(fp, "_accept_downloaded_pdf", lambda *a, **k: True)
    return state


def _answer(monkeypatch, reply):
    asked = []
    monkeypatch.setattr("builtins.input", lambda p: asked.append(p) or reply)
    return asked


def test_offer_states_count_cost_and_credit_then_downloads(
        fake_oac, monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(fp, "_stdio_is_interactive", lambda: True)
    asked = _answer(monkeypatch, "y")
    failed = ["10.1038/a", "10.1016/b", "10.1038/c"]
    got = fp._offer_openalex_content(failed, lambda d: str(tmp_path / (d.replace("/", "_") + ".pdf")))
    out = capsys.readouterr().out
    assert "2 papers are available through OpenAlex's full-text API" in out
    assert "it will cost $0.02" in out
    assert "Your API key has $0.98 credit available" in out
    assert asked == ["   Would you like to download those papers? [y/N] (or enter a custom number): "]
    assert sorted(got) == ["10.1038/a", "10.1038/c"]
    assert (tmp_path / "10.1038_a.pdf").read_bytes() == PDF
    assert "secret-key" not in out


def test_declining_downloads_nothing(fake_oac, monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(fp, "_stdio_is_interactive", lambda: True)
    _answer(monkeypatch, "n")
    assert fp._offer_openalex_content(["10.1038/a"], lambda d: str(tmp_path / "a.pdf")) == []
    assert fake_oac["downloads"] == []
    assert "Nothing was downloaded from OpenAlex." in capsys.readouterr().out


def test_non_interactive_reports_but_never_buys(fake_oac, monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(fp, "_stdio_is_interactive", lambda: False)
    asked = _answer(monkeypatch, "y")
    assert fp._offer_openalex_content(["10.1038/a"], lambda d: str(tmp_path / "a.pdf")) == []
    out = capsys.readouterr().out
    assert "1 paper is available" in out and "no terminal to ask" in out
    assert not asked and fake_oac["downloads"] == []


def test_short_credit_offers_only_what_it_covers(fake_oac, monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(fp, "_stdio_is_interactive", lambda: True)
    fake_oac["bal"] = oac.Balance(0.02, 0, 0.01)
    asked = _answer(monkeypatch, "y")
    failed = [f"10.1038/{i}" for i in range(5)]
    got = fp._offer_openalex_content(failed, lambda d: str(tmp_path / (d.replace("/", "_") + ".pdf")))
    assert "That covers 2 of the 5." in capsys.readouterr().out
    assert asked == ["   Would you like to download 2 of them, for $0.02? [y/N] (or enter a custom number): "]
    assert got == ["10.1038/0", "10.1038/1"]


def test_nothing_available_says_nothing(fake_oac, monkeypatch, capsys):
    asked = _answer(monkeypatch, "y")
    assert fp._offer_openalex_content(["10.1016/b"], lambda d: "x") == []
    assert capsys.readouterr().out == "" and not asked


def test_without_a_key_explains_how_to_get_one(fake_oac, monkeypatch, capsys):
    monkeypatch.setattr(oac, "api_key", lambda: None)
    asked = _answer(monkeypatch, "y")
    assert fp._offer_openalex_content(["10.1038/a"], lambda d: "x") == []
    out = capsys.readouterr().out
    assert "OPENALEXAPIKEY" in out and not asked


def test_drop_from_failed_csv_removes_only_recovered(tmp_path):
    path = tmp_path / "failed_dois.csv"
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["timestamp", "doi", "category", "detail"])
        w.writerow(["t", "10.1038/A", "all_sources_failed", ""])
        w.writerow(["t", "10.1016/b", "all_sources_failed", ""])
    fp._drop_from_failed_csv(str(tmp_path), ["10.1038/a"])
    rows = list(csv.reader(open(path)))
    assert [r[1] for r in rows[1:]] == ["10.1016/b"]


def test_record_save_path_matches_the_batch_layout(tmp_path):
    flat = fp._record_save_path("10.1038/nature12373", str(tmp_path))
    nested = fp._record_save_path("10.1038/nature12373", str(tmp_path), make_subfolder=True)
    stem = fp.doi_to_safe_filename("10.1038/nature12373")
    assert flat == str(tmp_path / f"{stem}.pdf")
    assert nested == str(tmp_path / stem / f"{stem}.pdf")


def test_ask_yes_drops_keys_typed_before_the_question(monkeypatch):
    """An Enter left over from the cookie sign-in must not answer "N"."""
    import sys
    import termios

    class TTY:
        def isatty(self):
            return True

        def fileno(self):
            return 0

        def readline(self):
            return "y\n"
    flushed = []
    monkeypatch.setattr(sys, "stdin", TTY())
    monkeypatch.setattr(termios, "tcflush", lambda fd, q: flushed.append((fd, q)))
    monkeypatch.setattr("builtins.input", lambda q: "y")
    assert fp._ask_yes("Download? [y/N]: ") is True
    assert flushed == [(0, termios.TCIFLUSH)]


def test_ask_yes_skips_the_flush_off_a_terminal(monkeypatch):
    import termios
    monkeypatch.setattr(termios, "tcflush", lambda *a: pytest.fail("flushed a pipe"))
    _answer(monkeypatch, "n")
    assert fp._ask_yes("Download? [y/N]: ") is False


# ---------------------------------------------------------- --skip-to-openalex

def _no_retrieval(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("retrieval ran")
    monkeypatch.setattr(fp, "batch_fetch_pdfs", boom)
    monkeypatch.setattr(fp, "fetch_pdf", boom)


def test_skip_to_openalex_skips_retrieval_and_pdfs_on_disk(
        fake_oac, monkeypatch, tmp_path, capsys):
    _no_retrieval(monkeypatch)
    monkeypatch.setattr(fp, "_stdio_is_interactive", lambda: True)
    _answer(monkeypatch, "y")
    have = tmp_path / f"{fp.doi_to_safe_filename('10.1038/have')}.pdf"
    have.write_bytes(PDF)
    code = fp._main(["10.1038/have,10.1038/new,10.1016/other",
                     "--skip-to-openalex", "-o", str(tmp_path)])
    out = capsys.readouterr().out
    assert code == 0
    assert "checking OpenAlex for 2 record(s) without a PDF (1 already have a PDF here)" in out
    assert "1 paper is available" in out
    assert fake_oac["downloads"] == ["10.1038/new"]
    assert (tmp_path / f"{fp.doi_to_safe_filename('10.1038/new')}.pdf").exists()


def test_skip_to_openalex_without_a_terminal_only_counts(fake_oac, monkeypatch, tmp_path, capsys):
    _no_retrieval(monkeypatch)
    monkeypatch.setattr(fp, "_stdio_is_interactive", lambda: False)
    csv_path = tmp_path / "in.csv"
    csv_path.write_text("DOI\n10.1038/a\n10.1038/b\n10.1016/c\n")
    assert fp._main([str(csv_path), "--skip-to-openalex", "-o", str(tmp_path / "out")]) == 0
    out = capsys.readouterr().out
    assert "2 papers are available" in out and "no terminal to ask" in out
    assert fake_oac["downloads"] == []


def test_skip_to_openalex_says_when_none_are_available(fake_oac, monkeypatch, tmp_path, capsys):
    _no_retrieval(monkeypatch)
    assert fp._main(["10.1016/c", "--skip-to-openalex", "-o", str(tmp_path)]) == 0
    assert "None of the 1 are available" in capsys.readouterr().out


def test_skip_to_openalex_refuses_non_pdf_modes(capsys):
    with pytest.raises(SystemExit):
        fp._main(["10.1038/a", "--skip-to-openalex", "--abstract-only"])
    assert "cannot be combined with --abstract-only" in capsys.readouterr().err


@pytest.mark.parametrize("reply, expect", [("3", 3), ("0", 0), ("", 0), ("n", 0),
                                           ("y", 5), ("YES", 5), ("9", 5), ("two", 0)])
def test_how_many(reply, expect):
    assert fp._how_many(reply.lower(), 5) == expect


def test_a_custom_number_downloads_only_that_many(fake_oac, monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(fp, "_stdio_is_interactive", lambda: True)
    fake_oac["bal"] = oac.Balance(0.98, 0, 0.01)
    _answer(monkeypatch, "2")
    failed = [f"10.1038/{i}" for i in range(4)]
    got = fp._offer_openalex_content(failed, lambda d: str(tmp_path / (d.replace("/", "_") + ".pdf")))
    assert got == ["10.1038/0", "10.1038/1"]
    assert fake_oac["downloads"] == ["10.1038/0", "10.1038/1"]
    assert "Downloading 2, for $0.02." in capsys.readouterr().out


def test_a_number_above_the_credit_is_capped(fake_oac, monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(fp, "_stdio_is_interactive", lambda: True)
    fake_oac["bal"] = oac.Balance(0.03, 0, 0.01)
    _answer(monkeypatch, "50")
    failed = [f"10.1038/{i}" for i in range(10)]
    got = fp._offer_openalex_content(failed, lambda d: str(tmp_path / (d.replace("/", "_") + ".pdf")))
    assert len(got) == 3
    assert "50 is more than the 3 on offer; downloading 3." in capsys.readouterr().out



# ------------------------------------------------------------ journal picker

def test_by_journal_and_parse_selection():
    items = [oac.Available("a", "W1", "Cell"), oac.Available("b", "W2", "Nature"),
             oac.Available("c", "W3", "Nature"), oac.Available("d", "W4", "")]
    assert oac.by_journal(items) == [("Nature", 2), (oac.NO_JOURNAL, 1), ("Cell", 1)]
    assert oac.parse_selection("1,3,5-7", 7) == [0, 2, 4, 5, 6]
    assert oac.parse_selection("2 1 2", 3) == [1, 0]
    for bad in ("0", "8", "x", "3-1", "1-", ""):
        assert oac.parse_selection(bad, 7) is None


@pytest.fixture
def journals(fake_oac, monkeypatch):
    """10.1038/0-5: Nature x3, Cell x2, Lancet x1 -- in that run order mixed."""
    names = ["Nature", "Cell", "Nature", "Lancet", "Cell", "Nature"]
    monkeypatch.setattr(oac, "find_available", lambda dois, key=None, **kw: {
        d: oac.Available(d, f"W{i}", names[i]) for i, d in enumerate(dois)})
    monkeypatch.setattr(fp, "_stdio_is_interactive", lambda: True)
    return [f"10.1038/{i}" for i in range(6)]


def _replies(monkeypatch, *replies):
    queue, asked = list(replies), []

    def fake(prompt):
        asked.append(prompt)
        reply = queue.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        return reply
    monkeypatch.setattr("builtins.input", fake)
    return asked


def _offer(failed, tmp_path):
    return fp._offer_openalex_content(
        failed, lambda d: str(tmp_path / (d.replace("/", "_") + ".pdf")))


def test_a_number_then_journals_takes_from_those_only(journals, monkeypatch, tmp_path, capsys):
    asked = _replies(monkeypatch, "2", "2,3")      # Cell and Lancet
    got = _offer(journals, tmp_path)
    out = capsys.readouterr().out
    assert "1. Nature  (3)" in out and "2. Cell  (2)" in out and "3. Lancet  (1)" in out
    assert "Take the 2 from which journals?" in asked[1]
    assert got == ["10.1038/1", "10.1038/3"]           # run order, Cell + Lancet


def test_enter_at_the_journal_question_takes_any(journals, monkeypatch, tmp_path):
    _replies(monkeypatch, "3", "")
    assert _offer(journals, tmp_path) == ["10.1038/0", "10.1038/1", "10.1038/2"]


def test_too_few_in_the_chosen_journals_takes_them_all(journals, monkeypatch, tmp_path, capsys):
    _replies(monkeypatch, "4", "3")                 # Lancet has 1
    assert _offer(journals, tmp_path) == ["10.1038/3"]
    assert "fewer than 4; taking all 1" in capsys.readouterr().out


def test_bad_selection_is_asked_again(journals, monkeypatch, tmp_path, capsys):
    asked = _replies(monkeypatch, "1", "9", "1")
    assert _offer(journals, tmp_path) == ["10.1038/0"]
    assert "between 1 and 3" in capsys.readouterr().out and len(asked) == 3


@pytest.mark.parametrize("abort", [KeyboardInterrupt(), EOFError(), "q"])
def test_backing_out_of_the_journal_question_buys_nothing(
        journals, fake_oac, monkeypatch, tmp_path, abort):
    _replies(monkeypatch, "2", abort)
    assert _offer(journals, tmp_path) == []
    assert fake_oac["downloads"] == []


def test_y_skips_the_journal_question(journals, monkeypatch, tmp_path):
    asked = _replies(monkeypatch, "y")
    assert len(_offer(journals, tmp_path)) == 6 and len(asked) == 1


def test_long_journal_lists_are_cut_and_more_shows_the_rest(fake_oac, monkeypatch, tmp_path, capsys):
    n = fp._JOURNALS_SHOWN + 5
    monkeypatch.setattr(oac, "find_available", lambda dois, key=None, **kw: {
        d: oac.Available(d, f"W{i}", f"J{i:03d}") for i, d in enumerate(dois)})
    monkeypatch.setattr(fp, "_stdio_is_interactive", lambda: True)
    _replies(monkeypatch, "1", "more", str(n))
    got = _offer([f"10.1/{i}" for i in range(n)], tmp_path)
    out = capsys.readouterr().out
    assert "... and 5 more journal(s) with 5 paper(s)" in out
    assert f"{n}. J{n - 1:03d}" in out
    assert got == [f"10.1/{n - 1}"]


# ------------------------------------------------------- supplements in the offer

@pytest.fixture
def supp_oac(fake_oac, monkeypatch):
    """A paper, its APA supplement and a peer review, all with OpenAlex PDFs."""
    def find(dois, key=None, skipped=None, supplements=False):
        out = {}
        for i, d in enumerate(dois):
            kind = ("supplementary-materials" if d.endswith(".supp")
                    else "peer-review" if ".r7" in d else "article")
            if kind in oac.NOT_PAPERS and not (supplements and kind == oac.SUPPLEMENT):
                skipped[d] = kind
                continue
            out[d] = oac.Available(d, f"W{i}", kind=kind)
        return out
    monkeypatch.setattr(oac, "find_available", find)
    monkeypatch.setattr(fp, "_stdio_is_interactive", lambda: True)
    judged = []
    monkeypatch.setattr(fp, "_accept_downloaded_pdf",
                        lambda path, doi, *a, **k: judged.append(doi) or True)
    fake_oac["judged"] = judged
    return fake_oac


SUPP_RUN = ["10.1037/xge0001886.supp", "10.5256/f1000research.30013.r76816", "10.1037/a1"]


def test_offer_skips_non_papers_and_says_how_to_get_supplements(
        supp_oac, monkeypatch, tmp_path, capsys):
    _answer(monkeypatch, "y")
    got = _offer(SUPP_RUN, tmp_path)
    out = capsys.readouterr().out
    assert got == ["10.1037/a1"] and supp_oac["downloads"] == ["10.1037/a1"]
    assert "Not offering 2 OpenAlex PDF(s)" in out
    assert "1 supplementary material" in out and "1 peer review" in out
    assert "--pull-supplementary" in out


def test_pull_supplementary_buys_a_supplement_and_judges_it_as_its_paper(
        supp_oac, monkeypatch, tmp_path, capsys):
    _answer(monkeypatch, "y")
    got = fp._offer_openalex_content(
        SUPP_RUN, lambda d: str(tmp_path / (d.replace("/", "_") + ".pdf")), supplements=True)
    assert sorted(got) == ["10.1037/a1", "10.1037/xge0001886.supp"]
    assert "10.5256/f1000research.30013.r76816" not in supp_oac["downloads"]
    # The supplement prints its paper's title, not "Supplemental Material for".
    assert sorted(supp_oac["judged"]) == ["10.1037/a1", "10.1037/xge0001886"]


def test_pull_supplementary_skips_a_supplement_already_pulled_with_its_paper(
        supp_oac, monkeypatch, tmp_path, capsys):
    def where(d):
        return str(tmp_path / (d.replace("/", "_") + ".pdf"))
    from fetchpdf.retrieval.supplementary import MANIFEST_SUFFIX, stem_for
    with open(stem_for(where("10.1037/xge0001886")) + MANIFEST_SUFFIX, "w") as f:
        json.dump({"files": [{"name": "xge0001886_supplementary_info_1.pdf"}]}, f)
    _answer(monkeypatch, "y")
    got = fp._offer_openalex_content(SUPP_RUN, where, supplements=True)
    assert got == ["10.1037/a1"]
    assert "their paper's supplementary files were already downloaded" in capsys.readouterr().out
