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
         "has_content": {"pdf": pdf, "grobid_xml": pdf}}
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
    (url, params), = s.calls
    assert params["filter"].startswith("doi:") and params["api_key"] == "k"
    assert "12345678" not in params["filter"]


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
    monkeypatch.setattr(oac, "find_available", lambda dois, key=None: {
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
    assert asked == ["   Would you like to download those papers? [y/N]: "]
    assert sorted(got) == ["10.1038/a", "10.1038/c"]
    assert (tmp_path / "10.1038_a.pdf").read_bytes() == PDF
    assert "secret-key" not in out


def test_declining_downloads_nothing(fake_oac, monkeypatch, tmp_path):
    monkeypatch.setattr(fp, "_stdio_is_interactive", lambda: True)
    _answer(monkeypatch, "n")
    assert fp._offer_openalex_content(["10.1038/a"], lambda d: str(tmp_path / "a.pdf")) == []
    assert fake_oac["downloads"] == []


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
    assert asked == ["   Would you like to download 2 of them, for $0.02? [y/N]: "]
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
