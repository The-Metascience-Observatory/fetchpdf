"""A wrong PDF scraped off a landing page is refused quietly unless --verbose.

ashpublications.org links its job-ads PDF (BloodClassifieds.pdf) from every
article page. The identity check refuses it correctly, but the refusal was
printed as a warning on every Blood fetch that reached the page scraper.
"""
import fetchpdf.fetchpdf as fpd
from fetchpdf.retrieval import pdf_identity

LANDING = "https://ashpublications.org/blood/article/107/3/1039/22149/x"
DECLARED = "https://ashpublications.org/blood/article-pdf/107/3/1039/1/own.pdf"
SITE_PDF = "https://ashpublications.org/DocumentLibrary/BloodClassifieds.pdf"
PAGE = (f'<html><head><meta name="citation_pdf_url" content="{DECLARED}"></head>'
        f'<body><a href="{SITE_PDF}">Classifieds</a></body></html>')


def _wrong_article(monkeypatch, warnings):
    monkeypatch.setattr(fpd, "_print_yellow_warning", warnings.append)
    monkeypatch.setattr(fpd, "_REJECTED_URLS", type(fpd._REJECTED_URLS)(set))
    monkeypatch.setattr(fpd, "_title_for", lambda *a, **k: "Increased GILZ expression")
    monkeypatch.setattr(fpd, "_metadata_was_unavailable", lambda *a, **k: False)
    monkeypatch.setattr(pdf_identity, "verify_pdf_identity", lambda *a, **k:
                        pdf_identity.IdentityVerdict(pdf_identity.WRONG, "not this paper"))


def _pdf(tmp_path):
    save = tmp_path / "rec.pdf"
    save.write_bytes(b"%PDF-1.4 somebody else's document")
    return save


def test_quiet_reject_still_deletes_and_records(tmp_path, monkeypatch):
    warnings = []
    _wrong_article(monkeypatch, warnings)
    save = _pdf(tmp_path)
    assert not fpd._accept_downloaded_pdf(str(save), "10.1182/blood-2005-05-2183",
                                          SITE_PDF, quiet_reject=True)
    assert not save.exists()
    assert fpd._already_rejected("10.1182/blood-2005-05-2183", SITE_PDF)
    assert warnings == []


def test_quiet_reject_still_warns_under_verbose(tmp_path, monkeypatch):
    warnings = []
    _wrong_article(monkeypatch, warnings)
    assert not fpd._accept_downloaded_pdf(str(_pdf(tmp_path)), "10.1182/blood-2005-05-2183",
                                          SITE_PDF, verbose=True, quiet_reject=True)
    assert len(warnings) == 1 and "Discarded" in warnings[0]


def test_default_reject_still_warns(tmp_path, monkeypatch):
    warnings = []
    _wrong_article(monkeypatch, warnings)
    assert not fpd._accept_downloaded_pdf(str(_pdf(tmp_path)), "10.1182/blood-2005-05-2183",
                                          SITE_PDF)
    assert len(warnings) == 1


class _Landing:
    status_code = 200
    url = LANDING
    headers = {"content-type": "text/html"}
    text = PAGE
    content = PAGE.encode()


def test_landing_page_quiets_scraped_links_only(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(fpd.requests, "get", lambda *a, **k: _Landing())
    monkeypatch.setattr(fpd, "_download_and_accept",
                        lambda url, *a, quiet_reject=False, **k:
                        calls.append((url, quiet_reject)) or False)
    assert not fpd.try_landing_page_pdf_fallback(
        "10.1182/blood-2005-05-2183", LANDING, str(tmp_path / "rec.pdf"))
    flags = dict(calls)
    assert flags[DECLARED] is False   # the page's own claim: a wrong one is news
    assert flags[SITE_PDF] is True    # a guess by shape: a wrong one is routine
