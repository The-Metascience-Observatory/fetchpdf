"""Regression tests for the high-severity fixes from the December 2026 review."""
import threading
import time

import lxml.html
import pytest

import fetchpdf.fetchpdf as fpd
from fetchpdf.retrieval import to_markdown
from fetchpdf.retrieval.classify import classify, looks_like_html
from fetchpdf.retrieval.supplement_index import osf_id_from_doi
from fetchpdf.retrieval.supplementary import _safe_member_name, _unique_name
from fetchpdf.retrieval.tiers import Tier
from fetchpdf.retrieval.validate import parse_xml, validate_t2

LOGIN_WALL = b"<!DOCTYPE html><html><body>Please sign in</body></html>"


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    monkeypatch.setattr(fpd, "_print_yellow_warning", lambda *a, **k: None)
    monkeypatch.setattr(fpd, "_REJECTED_URLS", type(fpd._REJECTED_URLS)(set))


# -- Every chain download is judged ------------------------------------------


def _serve(body):
    def fake_try_download(url, save_path, verbose=False):
        with open(save_path, "wb") as f:
            f.write(body)
        return True
    return fake_try_download


def test_download_and_accept_discards_a_wall_and_remembers_it(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(fpd, "try_download",
                        lambda url, path, verbose=False: calls.append(url) or _serve(LOGIN_WALL)(url, path))
    save = tmp_path / "10.1--x.pdf"

    assert not fpd._download_and_accept("https://p.example/a.pdf", str(save), "10.1/x")
    assert not save.exists()
    # Refused once, not fetched again for the same record.
    assert not fpd._download_and_accept("https://p.example/a.pdf", str(save), "10.1/x")
    assert calls == ["https://p.example/a.pdf"]


def test_pmid_only_record_gets_the_file_check_without_a_crossref_lookup(tmp_path, monkeypatch):
    monkeypatch.setattr(fpd, "_title_for",
                        lambda *a, **k: pytest.fail("no title lookup for a PMID"))
    save = tmp_path / "123.pdf"
    save.write_bytes(b"%PDF-1.7 whatever")
    assert fpd._accept_downloaded_pdf(str(save), "pmid:123", "https://p.example/a")


def test_datacite_route_refuses_a_login_wall(tmp_path, monkeypatch):
    class Response:
        status_code = 200

        def json(self):
            return {"data": {"attributes": {"url": "https://repo.example/item.pdf"}}}

    monkeypatch.setattr(fpd.requests, "get", lambda *a, **k: Response())
    monkeypatch.setattr(fpd, "try_download", _serve(LOGIN_WALL))
    save = tmp_path / "rec.pdf"
    assert not fpd.try_datacite_fallback.__wrapped__("10.5281/zenodo.1", str(save))
    assert not save.exists()


def test_datacite_candidates_skip_other_works():
    urls = fpd._collect_datacite_candidate_urls({"relatedIdentifiers": [
        {"relationType": "IsCitedBy", "relatedIdentifier": "https://other.example/citing"},
        {"relationType": "References", "relatedIdentifier": "https://other.example/cited"},
        {"relationType": "IsSupplementTo", "relatedIdentifier": "https://other.example/parent"},
        {"relationType": "IsVersionOf", "relatedIdentifier": "https://self.example/v1"},
        {"relationType": "IsIdenticalTo", "relatedIdentifier": "https://self.example/copy"},
    ]})
    assert urls == ["https://self.example/v1", "https://self.example/copy"]


class _PdfLanding:
    status_code = 200
    url = "https://p.example/landing"

    def __init__(self, body):
        self.content = body
        self.headers = {"content-type": "application/pdf"}


def test_landing_that_is_a_pdf_is_judged(tmp_path, monkeypatch):
    monkeypatch.setattr(fpd.requests, "get", lambda *a, **k: _PdfLanding(LOGIN_WALL))
    save = tmp_path / "rec.pdf"
    assert not fpd.try_landing_page_pdf_fallback.__wrapped__(
        "10.1/x", "https://p.example/landing", str(save))
    assert not save.exists()
    assert not (tmp_path / "rec.pdf.part").exists()


def test_landing_that_is_this_papers_pdf_is_kept(tmp_path, monkeypatch):
    monkeypatch.setattr(fpd.requests, "get", lambda *a, **k: _PdfLanding(b"%PDF-1.7 body"))
    monkeypatch.setattr(fpd, "_accept_downloaded_pdf", lambda *a, **k: True)
    save = tmp_path / "rec.pdf"
    assert fpd.try_landing_page_pdf_fallback.__wrapped__(
        "10.1/x", "https://p.example/landing", str(save))
    assert save.read_bytes() == b"%PDF-1.7 body"
    assert not (tmp_path / "rec.pdf.part").exists()


# -- Timeouts are enforced ---------------------------------------------------


@pytest.fixture
def wedge(monkeypatch):
    """fetch_pdf that blocks on 10.1/slow until released; returns the release."""
    release = threading.Event()
    seen = []

    def fake_fetch(*a, **k):
        doi = k.get("doi") or a[0]
        seen.append(doi)
        if doi == "10.1/slow":
            release.wait(30)
        return None

    monkeypatch.setattr(fpd, "fetch_pdf", fake_fetch)
    monkeypatch.setattr(fpd, "resolve_identifier_to_doi", lambda d, **k: d)
    monkeypatch.setattr(fpd, "prime_record_metadata", lambda *a, **k: None)
    yield seen
    release.set()


@pytest.mark.parametrize("workers", [1, 2])
def test_record_timeout_abandons_a_wedged_record_and_moves_on(tmp_path, wedge, workers, capsys):
    started = time.monotonic()
    results = fpd.batch_fetch_pdfs(["10.1/a", "10.1/slow", "10.1/b"], str(tmp_path),
                                   workers=workers, record_timeout=1,
                                   create_missing_report=False)
    assert time.monotonic() - started < 10
    # The row after it still ran. With two workers, 10.1/b can start before the
    # thread for 10.1/slow gets to record itself, so only one worker fixes the order.
    if workers == 1:
        assert wedge == ["10.1/a", "10.1/slow", "10.1/b"]
    else:
        assert sorted(wedge) == ["10.1/a", "10.1/b", "10.1/slow"]
    assert [r[0] for r in results] == ["10.1/a", "10.1/slow", "10.1/b"]
    assert "10.1/slow - abandoned after" in capsys.readouterr().out


def test_batch_timeout_stops_even_when_nothing_finishes(tmp_path, wedge, capsys):
    started = time.monotonic()
    results = fpd.batch_fetch_pdfs(["10.1/slow", "10.1/a"], str(tmp_path), workers=1,
                                   record_timeout=0, batch_timeout=1,
                                   create_missing_report=False)
    assert time.monotonic() - started < 10
    assert [r[1] for r in results] == [False, False]
    out = capsys.readouterr().out
    assert "batch timeout" in out and "10.1/a - not started" in out


# -- Supplement and figure names never collide -------------------------------


def test_cleaned_names_that_collide_get_the_index():
    taken = set()
    first = _unique_name("/d", _safe_member_name("a b.csv", ".csv", 1), 1, taken)
    second = _unique_name("/d", _safe_member_name("a_b.csv", ".csv", 2), 2, taken)
    third = _unique_name("/d", "A_B.csv", 3, taken)          # case-insensitive FS
    assert (first, second, third) == ("a_b.csv", "a_b_2.csv", "A_B_3.csv")
    assert _unique_name("/other", "a_b.csv", 4, taken) == "a_b.csv"


# -- OSF GUIDs only from OSF DOIs --------------------------------------------


@pytest.mark.parametrize("doi,expected", [
    ("10.17605/osf.io/abcde", "abcde"),
    ("10.31234/osf.io/8r9p7", "8r9p7"),
    ("10.17605/abcde", "abcde"),
    ("10.2307/40001", None),
    ("10.1037/a0012", None),
    (None, None),
])
def test_osf_id_from_doi(doi, expected):
    assert osf_id_from_doi(doi) == expected


# -- HTML is recognised past its prologue ------------------------------------


XHTML_ARTICLE = (
    b'<?xml version="1.0" encoding="UTF-8"?>\n'
    b'<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.0 Strict//EN" "x">\n'
    b'<html xmlns="http://www.w3.org/1999/xhtml"><body><article><sec>'
    + b"text " * 2000 + b"</sec></article></body></html>"
)


@pytest.mark.parametrize("content,tier", [
    (XHTML_ARTICLE, Tier.T7_LANDING),
    (b"<!-- generated -->\n<html><body><table><tr><td>1</td></tr></table></body></html>",
     Tier.T2_HTML),
    (b"\xef\xbb\xbf<!DOCTYPE html><html><body>x</body></html>", Tier.T7_LANDING),
    (b'\xef\xbb\xbf<?xml version="1.0"?><article><body><sec>x</sec></body></article>',
     Tier.T1_XML),
    (b'<?xml version="1.0"?><!DOCTYPE article PUBLIC "a" "b"><article><body/></article>',
     Tier.T1_XML),
])
def test_classify_sniffs_past_the_prologue(content, tier):
    assert classify(content) == tier


def test_xhtml_is_not_parsed_as_xml():
    assert looks_like_html(XHTML_ARTICLE)
    root, error = parse_xml(XHTML_ARTICLE)
    assert root is None and "HTML served" in error


# -- Script text is not article text -----------------------------------------


def test_js_shell_does_not_pass_as_full_text():
    page = (b"<html><head><script>" + b"var x = 1;" * 1000 + b"</script>"
            b"<style>" + b"p{color:red}" * 200 + b"</style></head>"
            b"<body><p>short</p><table><tr><td>1</td></tr></table></body></html>")
    result = validate_t2(page)
    assert not result.ok
    assert result.n_chars < 50


# -- HTML to markdown keeps mixed-content prose -------------------------------


def test_walk_html_keeps_text_around_inline_elements():
    root = lxml.html.fromstring(
        "<div>Intro sentence. <b>Bold</b> and the rest, p=0.03.<!-- note -->"
        "<p>Para <i>x</i>y.<br>Next</p>tail after<ul><li>one <b>b</b></li></ul>"
        "<script>ignored()</script></div>")
    parts = []
    to_markdown._walk_html(root, parts, to_markdown.Conversion(""))
    text = "\n".join(parts)
    assert "Intro sentence. Bold and the rest, p=0.03." in text
    assert "Para xy. Next" in text
    assert "tail after" in text
    assert "- one b" in text
    assert "note" not in text and "ignored" not in text
