"""The opt-in cookie route (--cookies). No network.

Parsing and publisher-table tests are adapted from PR #3 (Lukas Wallrich).
The rest defend the rules that make a cookie file safe to hand the tool:
cookies go only to the publisher's own domain, never to a redirect target or a
cookie with no domain, secure cookies stay on https, and nothing runs unless
the flag is given.
"""
import json

import pytest
import requests

from fetchpdf import fetchpdf as fpd
from fetchpdf._http import POLITE_USER_AGENT
from fetchpdf.retrieval import institutional as inst

@pytest.fixture(autouse=True)
def _isolated_access(monkeypatch, tmp_path_factory):
    """No test sees the developer's real `fetchpdf fetchcookies`, or another test's choices."""
    cfg_dir = tmp_path_factory.mktemp("fetchpdf_config")
    monkeypatch.setattr(inst, "CONFIG_DIR", cfg_dir)
    monkeypatch.setattr(inst, "ACCESS_CONFIG", cfg_dir / "access.json")
    inst.reset_cookie_source()
    yield
    inst.reset_cookie_source()


#: 2100-01-01. A constant, not now-plus-something: the value lands in the
#: parametrize ids, and xdist workers must all collect identical ids.
FUTURE = 4102444800

NETSCAPE = "\n".join([
    "# Netscape HTTP Cookie File",
    "",
    f".sagepub.com\tTRUE\t/\tTRUE\t{FUTURE}\tsage_session\tsagevalue",
    f"#HttpOnly_.tandfonline.com\tTRUE\t/\tTRUE\t{FUTURE}\ttf_session\ttfvalue",
    "short\tline",
])

JSON_LIST = json.dumps([
    {"name": "sage_session", "value": "sagevalue", "domain": ".sagepub.com", "path": "/"},
    {"name": "tf_session", "value": "tfvalue", "domain": ".tandfonline.com", "path": "/"},
])

STORAGE_STATE = json.dumps({"cookies": [
    {"name": "sage_session", "value": "sagevalue", "domain": ".sagepub.com",
     "path": "/", "expires": -1, "httpOnly": True, "secure": True},
    {"name": "tf_session", "value": "tfvalue", "domain": ".tandfonline.com", "path": "/"},
], "origins": []})


def _cookie_header(url, cookies):
    session = requests.Session()
    session.cookies = inst.cookie_jar(cookies, url)
    return session.prepare_request(requests.Request("GET", url)).headers.get("Cookie", "")


# -- parsing ---------------------------------------------------------------

@pytest.mark.parametrize("body,name", [
    (NETSCAPE, "cookies.txt"), (JSON_LIST, "cookies.json"),
    (STORAGE_STATE, "storage_state.json"),
], ids=["netscape", "json-list", "storage-state"])
def test_every_export_format_gives_the_same_cookies(tmp_path, body, name):
    path = tmp_path / name
    path.write_text(body, encoding="utf-8")
    got = {(c["name"], c["value"], c["domain"]) for c in inst.load_cookies(path)}
    assert got == {("sage_session", "sagevalue", ".sagepub.com"),
                   ("tf_session", "tfvalue", ".tandfonline.com")}


def test_an_httponly_prefixed_line_is_a_cookie_not_a_comment(tmp_path):
    path = tmp_path / "cookies.txt"
    path.write_text(NETSCAPE, encoding="utf-8")
    assert "tf_session" in [c["name"] for c in inst.load_cookies(path)]


def test_a_cookie_without_a_domain_is_dropped(tmp_path):
    """In a requests jar an empty domain matches every host."""
    path = tmp_path / "cookies.json"
    path.write_text(json.dumps([{"name": "orphan", "value": "secret"}]), encoding="utf-8")
    assert inst.load_cookies(path) == []


# -- where cookies go --------------------------------------------------------

def test_only_the_publishers_own_cookies_are_sent():
    cookies = json.loads(JSON_LIST)
    sage = _cookie_header("https://journals.sagepub.com/doi/pdf/10.1177/x", cookies)
    assert "sage_session=sagevalue" in sage and "tf_session" not in sage


def test_a_redirect_to_another_host_carries_no_cookies():
    """The jar is scoped to the publisher's domain, so the redirect target finds
    nothing to send -- even a cookie that would otherwise match it."""
    cookies = json.loads(JSON_LIST) + [
        {"name": "other", "value": "v", "domain": ".evil.example", "path": "/"}]
    session = requests.Session()
    session.cookies = inst.cookie_jar(cookies, "https://journals.sagepub.com/doi/pdf/x")
    prepared = session.prepare_request(requests.Request("GET", "https://evil.example/"))
    assert "Cookie" not in prepared.headers


def test_a_secure_cookie_is_not_sent_over_http():
    cookies = [{"name": "s", "value": "v", "domain": ".sagepub.com", "path": "/",
                "secure": True}]
    assert "s=v" in _cookie_header("https://journals.sagepub.com/x", cookies)
    assert _cookie_header("http://journals.sagepub.com/x", cookies) == ""


def test_an_expired_cookie_is_not_sent():
    cookies = [{"name": "old", "value": "v", "domain": ".sagepub.com", "path": "/",
                "expires": 1000}]
    assert _cookie_header("https://journals.sagepub.com/x", cookies) == ""


# -- publisher table ---------------------------------------------------------

@pytest.mark.parametrize("doi,expected", [
    ("10.1177/0956797613480187",
     "https://journals.sagepub.com/doi/pdf/10.1177/0956797613480187"),
    ("10.1080/00224545.2024.2439953",
     "https://www.tandfonline.com/doi/pdf/10.1080/00224545.2024.2439953?download=true"),
    ("10.1007/s11199-020-01137-x",
     "https://link.springer.com/content/pdf/10.1007/s11199-020-01137-x.pdf"),
    ("10.1111/jasp.12345",
     "https://onlinelibrary.wiley.com/doi/pdfdirect/10.1111/jasp.12345?download=true"),
    ("10.1098/rspb.2020.0001",
     "https://royalsocietypublishing.org/doi/pdf/10.1098/rspb.2020.0001"),
])
def test_the_first_url_for_each_prefix(doi, expected):
    assert inst.publisher_pdf_urls(doi)[0] == expected


def test_an_unknown_prefix_yields_nothing_rather_than_a_guess():
    assert inst.publisher_pdf_urls("10.1037/xge0000001") == []


# -- fetching ------------------------------------------------------------------

class _Response:
    def __init__(self, status, body):
        self.status_code = status
        self._body = body

    def iter_content(self, size):
        yield self._body


def test_springer_is_asked_with_the_polite_user_agent(monkeypatch, tmp_path):
    """Springer answers a Chrome UA on /content/pdf with an HTML interstitial."""
    seen = {}

    def get(self, url, **kw):
        seen["ua"] = self.headers["User-Agent"]
        return _Response(200, b"%PDF-1.4 body")

    monkeypatch.setattr(requests.Session, "get", get)
    url, _ = inst.fetch_with_cookies("10.1007/s1", tmp_path / "a.pdf", [],
                                     user_agent="Mozilla/5.0 Chrome/149")
    assert url and seen["ua"] == POLITE_USER_AGENT


def test_an_html_answer_is_not_saved(monkeypatch, tmp_path):
    monkeypatch.setattr(requests.Session, "get",
                        lambda self, url, **kw: _Response(200, b"<html>login</html>"))
    target = tmp_path / "a.pdf"
    assert inst.fetch_with_cookies("10.1177/x", target, []) == (None, False)
    assert not target.exists()
    assert not (tmp_path / "a.pdf.part").exists()


def test_a_pdf_failing_the_identity_check_is_not_a_result(monkeypatch, tmp_path):
    cookies = tmp_path / "cookies.json"
    cookies.write_text(JSON_LIST, encoding="utf-8")
    monkeypatch.setattr(requests.Session, "get",
                        lambda self, url, **kw: _Response(200, b"%PDF-1.4 body"))
    path, reasons = inst.fetch("10.1177/x", tmp_path / "a.pdf", cookies,
                               accept=lambda p, u: False)
    assert path is None and "identity check" in reasons[0]


# -- opt-in ---------------------------------------------------------------------

def test_nothing_runs_without_the_flag(monkeypatch):
    monkeypatch.setattr(inst, "fetch", lambda *a, **kw: pytest.fail("ran without --cookies"))
    assert fpd._try_institutional("x.pdf", "10.1177/x", None) is None


def test_the_cli_refuses_a_missing_cookie_file(tmp_path):
    code = fpd.main(["10.1177/x", "-o", str(tmp_path), "--cookies",
                     str(tmp_path / "missing.txt")])
    assert code == 2


# -- browser UA, Cloudflare and the browser fallback ----------------------------

class _CfResponse(_Response):
    headers = {"server": "cloudflare"}


def test_the_browsers_user_agent_is_replayed(monkeypatch, tmp_path):
    """Cloudflare binds cf_clearance to the UA that earned it."""
    seen = {}

    def get(self, url, **kw):
        seen["ua"] = self.headers["User-Agent"]
        return _Response(200, b"%PDF-1.4 body")

    monkeypatch.setattr(requests.Session, "get", get)
    url, _ = inst.fetch_with_cookies("10.1111/x", tmp_path / "a.pdf", [],
                                     user_agent="Mozilla/5.0 Chrome/149")
    assert url and seen["ua"] == "Mozilla/5.0 Chrome/149"


def test_the_user_agent_is_read_from_a_get_cookies_file(tmp_path):
    f = tmp_path / "c.json"
    f.write_text(json.dumps({"cookies": [], "user_agent": "UA/1"}), encoding="utf-8")
    assert inst.load_user_agent(f) == "UA/1"
    g = tmp_path / "c.txt"
    g.write_text(NETSCAPE, encoding="utf-8")
    assert inst.load_user_agent(g) is None


def test_a_cloudflare_refusal_hands_over_to_the_browser(monkeypatch, tmp_path):
    cookies = tmp_path / "cookies.json"
    cookies.write_text(JSON_LIST, encoding="utf-8")
    monkeypatch.setattr(requests.Session, "get",
                        lambda self, url, **kw: _CfResponse(403, b"<html>challenge</html>"))

    def browser(doi, save_path, cookies, user_agent=None, verbose=False):
        save_path.write_bytes(b"%PDF-1.4 from the browser")
        return "https://journals.sagepub.com/doi/pdf/" + doi

    monkeypatch.setattr(inst, "fetch_in_browser", browser)
    path, reasons = inst.fetch("10.1177/x", tmp_path / "a.pdf", cookies)
    assert path and not reasons


def test_a_plain_refusal_does_not_launch_a_browser(monkeypatch, tmp_path):
    cookies = tmp_path / "cookies.json"
    cookies.write_text(JSON_LIST, encoding="utf-8")
    monkeypatch.setattr(requests.Session, "get",
                        lambda self, url, **kw: _Response(200, b"<html>no access</html>"))
    monkeypatch.setattr(inst, "fetch_in_browser",
                        lambda *a, **kw: pytest.fail("browser for a non-challenge"))
    path, _ = inst.fetch("10.1177/x", tmp_path / "a.pdf", cookies)
    assert path is None


def test_the_download_cap_stops_the_route(monkeypatch, tmp_path):
    cookies = tmp_path / "cookies.json"
    cookies.write_text(JSON_LIST, encoding="utf-8")
    monkeypatch.setattr(requests.Session, "get",
                        lambda self, url, **kw: _Response(200, b"%PDF-1.4 body"))
    inst.set_max_downloads(1)
    try:
        first, _ = inst.fetch("10.1177/a", tmp_path / "a.pdf", cookies)
        second, reasons = inst.fetch("10.1177/b", tmp_path / "b.pdf", cookies)
        assert first and second is None and "cap" in reasons[0]
    finally:
        inst.set_max_downloads(None)
    assert inst._max_downloads == inst.DEFAULT_MAX_DOWNLOADS


def test_every_pdf_publisher_has_a_landing_page():
    assert set(inst.PUBLISHER_PDF_TEMPLATES) == set(inst.PUBLISHER_ARTICLE_TEMPLATES)


def test_a_publisher_is_covered_by_template_or_by_landing_page_not_both():
    assert not set(inst.PUBLISHER_PDF_TEMPLATES) & set(inst.PUBLISHER_LANDING_SITES)
    assert inst.covers("10.1073/pnas.1") and inst.covers("10.1158/0008-5472.can-1")
    assert not inst.covers("10.1037/xge0000001")


def test_cookies_are_read_for_landing_page_publishers_too():
    sites = inst.cookie_sites()
    assert {"pnas.org", "aacrjournals.org", "cshlp.org", "wiley.com"} <= set(sites)


class _Page:
    def __init__(self, url, text, status=200):
        self.url, self.text, self.status_code, self.headers = url, text, status, {}


def test_a_landing_page_publisher_is_fetched_from_its_declared_pdf(monkeypatch, tmp_path):
    seen = []

    def get(self, url, **kw):
        seen.append({c.name for c in self.cookies})
        if url.startswith("https://doi.org/"):
            return _Page("https://aacrjournals.org/cancerres/article/81/8/1/2",
                         '<meta name="citation_pdf_url" '
                         'content="https://aacrjournals.org/cancerres/article-pdf/81/8/1/3/1.pdf">')
        return _Response(200, b"%PDF-1.4 body")

    monkeypatch.setattr(requests.Session, "get", get)
    cookies = [{"name": "sess", "value": "v", "domain": ".aacrjournals.org"},
               {"name": "other", "value": "x", "domain": ".wiley.com"}]
    url, _ = inst.fetch_with_cookies("10.1158/0008-5472.can-1", tmp_path / "a.pdf", cookies)
    assert url == "https://aacrjournals.org/cancerres/article-pdf/81/8/1/3/1.pdf"
    assert (tmp_path / "a.pdf").read_bytes().startswith(b"%PDF")
    assert seen and all(names <= {"sess"} for names in seen)


def test_a_declared_http_pdf_link_is_upgraded_on_an_https_page():
    html = '<meta content="http://genesdev.cshlp.org/content/1/2/3.full.pdf" name="citation_pdf_url">'
    assert (inst.pdf_url_from_landing(html, "https://genesdev.cshlp.org/content/1/2/3")
            == "https://genesdev.cshlp.org/content/1/2/3.full.pdf")


def test_oncotarget_pdf_is_derived_from_its_landing_url():
    assert (inst.pdf_url_from_landing("<html></html>",
                                      "https://www.oncotarget.com/article/10748/text/",
                                      "10.18632/oncotarget.10748")
            == "https://www.oncotarget.com/article/10748/pdf/")


def test_a_silverchair_crawl_gate_hands_over_to_the_browser(monkeypatch, tmp_path):
    monkeypatch.setattr(requests.Session, "get", lambda self, url, **kw: _Page(
        "https://ashpublications.org/crawlprevention/governor?content=x", "<html></html>"))
    assert inst.fetch_with_cookies("10.1182/blood.1", tmp_path / "a.pdf", []) == (None, True)


# -- off by default; setup turns it on -----------------------------------------

def test_access_is_off_until_setup_has_run():
    assert inst.load_access_config() is None
    assert inst.active_cookies_file() is None


def test_after_setup_cookies_are_read_from_the_browser_once(monkeypatch):
    from fetchpdf import get_cookies
    inst.ACCESS_CONFIG.write_text(json.dumps({
        "key": "harvard", "name": "Harvard Library", "browser": "chrome",
        "cookie_file": str(inst.CONFIG_DIR / "c.json"), "enabled": True}), encoding="utf-8")
    calls = []

    def export(browser, out, label, quiet=False):
        calls.append(browser)
        out.write_text(json.dumps({"cookies": []}), encoding="utf-8")
        return {}

    monkeypatch.setattr(get_cookies, "export_from_browser", export)
    assert inst.active_cookies_file() == str(inst.CONFIG_DIR / "c.json")
    assert inst.active_cookies_file() == str(inst.CONFIG_DIR / "c.json")
    assert calls == ["chrome"]


def test_a_disabled_setup_is_off():
    inst.ACCESS_CONFIG.write_text(json.dumps({"browser": "chrome", "enabled": False}),
                                  encoding="utf-8")
    assert inst.active_cookies_file() is None


def test_no_cookies_beats_an_explicit_file_and_setup(tmp_path):
    inst.use_cookies_file(tmp_path / "c.json")
    assert inst.active_cookies_file() == str(tmp_path / "c.json")
    inst.disable_cookies()
    assert inst.active_cookies_file() is None


def test_an_uncovered_publisher_is_silent_and_untouched(monkeypatch, capsys, tmp_path):
    inst.use_cookies_file(tmp_path / "c.json")
    monkeypatch.setattr(inst, "fetch", lambda *a, **kw: pytest.fail("fetched an APA DOI"))
    assert fpd._try_institutional("x.pdf", "10.1037/abc", verbose=True) is None
    assert capsys.readouterr().out == ""


def test_cookies_only_skips_the_chain(monkeypatch, tmp_path):
    inst.use_cookies_file(tmp_path / "c.json")
    inst.set_cookies_only(True)
    monkeypatch.setattr(fpd, "_fetch_pdf_chain",
                        lambda *a, **kw: pytest.fail("chain ran under --cookies-only"))
    monkeypatch.setattr(fpd, "resolve_identifier_to_doi", lambda d, verbose=False: d)
    seen = {}

    def route(save_path, resolved, cookies_file=None, verbose=False, _source_out=None):
        seen["args"] = (save_path, resolved)
        return save_path

    monkeypatch.setattr(fpd, "_try_institutional", route)
    target = str(tmp_path / "a.pdf")
    assert fpd.fetch_pdf("10.1177/x", target) == target
    assert seen["args"] == (target, "10.1177/x")


def test_a_publisher_that_refuses_everything_is_reported(monkeypatch):
    monkeypatch.setattr(inst, "_probe_still_works", lambda site: False)
    for i in range(5):
        inst._note_attempt(f"10.1111/x{i}", False)
    inst._note_attempt("10.1177/y", False)
    lines = inst.session_report()
    assert len(lines) == 1 and lines[0].startswith("wiley.com") and "fetchpdf cookies refresh" in lines[0]


def test_refusals_with_a_working_session_blame_the_subscription(monkeypatch):
    monkeypatch.setattr(inst, "_probe_still_works", lambda site: True)
    for i in range(5):
        inst._note_attempt(f"10.1177/x{i}", False)
    (line,) = inst.session_report()
    assert "session works" in line and "refresh" not in line


# -- IEEE Xplore ---------------------------------------------------------------
class _Redirect:
    def __init__(self, location):
        self.headers = {"location": location}


def test_ieee_pdf_url_comes_from_the_doi_redirect(monkeypatch):
    seen = []

    def fake_get(url, **kw):
        seen.append((url, kw.get("allow_redirects")))
        return _Redirect("http://ieeexplore.ieee.org/document/5474692/")
    monkeypatch.setattr(inst.requests, "get", fake_get)
    monkeypatch.setattr(inst, "_ieee_arnumbers", {})
    doi = "10.1109/AINA.2010.102"
    assert inst.covers(doi) and inst.publisher_sites(doi) == ["ieee.org"]
    assert inst.publisher_pdf_urls(doi) == [
        "https://ieeexplore.ieee.org/stampPDF/getPDF.jsp?tp=&arnumber=5474692"]
    assert inst.publisher_article_url(doi) == "https://ieeexplore.ieee.org/document/5474692"
    assert seen == [("https://doi.org/10.1109/aina.2010.102", False)]   # looked up once
    assert "ieee.org" in inst.cookie_sites()


def test_an_ieee_doi_that_does_not_resolve_yields_nothing(monkeypatch):
    monkeypatch.setattr(inst.requests, "get", lambda url, **kw: _Redirect(""))
    monkeypatch.setattr(inst, "_ieee_arnumbers", {})
    assert inst.publisher_pdf_urls("10.1109/missing") == []
    assert inst.publisher_article_url("10.1109/missing") is None


def test_an_aws_waf_challenge_counts_as_a_challenge():
    class R:
        status_code = 202
        headers = {"x-amzn-waf-action": "challenge", "server": "CloudFront"}
    assert inst._is_challenge(R())


# --------------------------------------------------------------------------
# Reading the browser's cookie store (get_cookies)
# --------------------------------------------------------------------------
def test_firefox_millisecond_expiry_is_exported_as_seconds():
    from fetchpdf import get_cookies
    assert get_cookies._expiry_seconds(1825881135221) == pytest.approx(1825881135.221)
    assert get_cookies._expiry_seconds(1825881135) == 1825881135.0
    assert get_cookies._expiry_seconds(0) == -1
    assert get_cookies._expiry_seconds(None) == -1


def test_firefox_cookies_still_in_the_wal_are_read(tmp_path, monkeypatch):
    """A running Firefox holds recent cookies in cookies.sqlite-wal."""
    import shutil
    import sqlite3
    import types
    from fetchpdf import get_cookies
    profile = tmp_path / "profile"
    profile.mkdir()
    db = profile / "cookies.sqlite"
    live = sqlite3.connect(db)          # stays open, like Firefox itself
    live.execute("PRAGMA journal_mode=WAL")
    live.execute("PRAGMA wal_autocheckpoint=0")
    live.execute("create table moz_cookies (host, name)")
    live.commit()
    live.execute("insert into moz_cookies values ('.wiley.com', 'fresh')")
    live.commit()
    assert (profile / "cookies.sqlite-wal").stat().st_size > 0

    def firefox(cookie_file):
        # browser_cookie3 copies the main file alone before reading it.
        alone = tmp_path / "alone.sqlite"
        shutil.copyfile(cookie_file, alone)
        con = sqlite3.connect(alone)
        try:
            return [name for (name,) in con.execute("select name from moz_cookies")]
        finally:
            con.close()

    fake = types.SimpleNamespace(
        Firefox=lambda: types.SimpleNamespace(cookie_file=str(db)), firefox=firefox)
    try:
        assert get_cookies._firefox_jar(fake) == ["fresh"]
    finally:
        live.close()


def test_thiemes_script_challenge_is_a_challenge():
    """Thieme answers 200 with a "Please wait" page; the browser clears it."""
    class R:
        def __init__(self, status, headers):
            self.status_code, self.headers = status, headers
    assert inst._is_challenge(R(200, {"set-cookie": "TC_CHALLENGE_TOKEN=1.2; Path=/"}))
    assert not inst._is_challenge(R(200, {"set-cookie": "JSESSIONID=x"}))
    assert "please wait" in inst._CHALLENGE_TITLES


def test_ats_goes_to_oxford_academic_and_thieme_is_covered():
    """atsjournals.org 301s every article to a journal list since the 2026 move."""
    assert not any("atsjournals" in u for u in inst.publisher_pdf_urls("10.1164/rccm.1"))
    assert inst.publisher_sites("10.1164/rccm.1")[0] == "oup.com"
    assert inst.covers("10.1055/s-0042-1747752")
    assert inst.publisher_sites("10.1055/s-0042-1747752") == ["thieme-connect.de"]


def test_lww_pdf_link_is_derived_on_lww_and_on_ovid():
    """Neither host declares citation_pdf_url; "Download PDF" is /fulltext/ -> /pdf/."""
    doi = "10.1097/gme.0000000000002123"
    assert (inst.pdf_url_from_landing(
        "<html></html>",
        "https://journals.lww.com/menopausejournal/fulltext/10.1097/gme.0000000000002123~post-covid",
        doi) == "https://journals.lww.com/menopausejournal/pdf/10.1097/gme.0000000000002123~post-covid")
    assert (inst.pdf_url_from_landing(
        "<html></html>",
        "https://www.ovid.com/jnls/pidj/fulltext/10.1097/inf.0000000000004015~long-covid",
        "10.1097/inf.0000000000004015")
        == "https://www.ovid.com/jnls/pidj/pdf/10.1097/inf.0000000000004015~long-covid")
    assert "ovid.com" in inst.publisher_sites(doi)
    # A journal home page is not an article: no PDF link from it.
    assert inst.pdf_url_from_landing("<html></html>", "https://www.ovid.com/jnls/pain", doi) is None


def test_ovid_journal_home_is_retried_as_the_article():
    doi = "10.1097/j.pain.0000000000002639"
    assert (inst.article_retry_url(doi, "https://www.ovid.com/jnls/pain")
            == "https://www.ovid.com/jnls/pain/fulltext/10.1097/j.pain.0000000000002639")
    assert inst.article_retry_url(doi, "https://www.ovid.com/jnls/pain/") is not None
    assert inst.article_retry_url(
        doi, "https://www.ovid.com/jnls/pain/fulltext/10.1097/j.pain.1~x") is None
    assert inst.article_retry_url(doi, "https://journals.lww.com/pain") is None


class _FakeContextResponse:
    def __init__(self, body, status=200, url="https://watermark02.silverchair.com/a.pdf"):
        self._body, self.status, self.url = body, status, url

    def body(self):
        return self._body


class _FakePage:
    """page.evaluate fails as a cross-origin redirect does; the context request works."""

    def __init__(self, body, error="Page.evaluate: TypeError: Failed to fetch"):
        self.error, self.requested = error, []
        page = self

        class _Request:
            def get(self, url, timeout=None):
                page.requested.append(url)
                return _FakeContextResponse(body)

        class _Context:
            request = _Request()

        self.context = _Context()

    def evaluate(self, *_args):
        raise RuntimeError(self.error)


def test_cross_origin_pdf_redirect_falls_back_to_the_context_request():
    """JAMA's PDF link 302s to watermark*.silverchair.com, which has no CORS."""
    page = _FakePage(b"%PDF-1.7 body")
    data, info = inst.fetch_pdf_in_page(page, "https://jamanetwork.com/x/articlepdf/1/a.pdf")
    assert data == b"%PDF-1.7 body"
    assert info["via"] == "context" and page.requested == ["https://jamanetwork.com/x/articlepdf/1/a.pdf"]
    # Not a PDF -> no data, but the status comes back.
    data, info = inst.fetch_pdf_in_page(_FakePage(b"<html>paywall"), "https://x/a.pdf")
    assert data is None and info["status"] == 200


def test_other_page_errors_still_raise():
    """"Execution context destroyed" means the page was settling: the caller retries."""
    with pytest.raises(RuntimeError):
        inst.fetch_pdf_in_page(_FakePage(b"%PDF", error="Execution context was destroyed"),
                               "https://x/a.pdf")


# -- Captcha gates, pacing and refusal reasons (2026-12-03 batch) ---------------
class _At(_Response):
    """A response that ended up at *url*."""

    def __init__(self, url, status=200, body=b"<html></html>"):
        super().__init__(status, body)
        self.url = url
        self.text = body.decode("utf-8", "replace")


GATE = "https://academic.oup.com/crawlprevention/governor?content=%2fjnci%2farticle"


def test_old_style_lww_dois_get_a_pdf_link_on_ovid():
    """Ovid shows pre-2000s LWW DOIs without their 10.1097/ prefix."""
    assert inst.pdf_url_from_landing(
        "<html></html>",
        "https://www.ovid.com/jnls/ajsp/fulltext/00000478-199701000-00004~histopathological-study",
        "10.1097/00000478-199701000-00004"
    ) == "https://www.ovid.com/jnls/ajsp/pdf/00000478-199701000-00004~histopathological-study"


def test_ovids_bare_doi_page_is_left_to_the_browser(monkeypatch):
    monkeypatch.setattr(requests.Session, "get", lambda self, url, **kw: _At(
        "https://www.ovid.com/10.1097/ALN.0000000000001568"))
    assert inst._landing_pdf_urls("10.1097/aln.0000000000001568", []) == ([], True)


def test_a_captcha_gate_is_named_and_stops_the_site_after_three(monkeypatch, tmp_path):
    cookies = tmp_path / "cookies.json"
    cookies.write_text(JSON_LIST, encoding="utf-8")
    monkeypatch.setenv("FETCHPDF_COOKIE_INTERVAL", "0")
    calls = []

    def get(self, url, **kw):
        calls.append(url)
        return _At(GATE)

    monkeypatch.setattr(requests.Session, "get", get)
    monkeypatch.setattr(inst, "fetch_in_browser", lambda *a, **kw: None)
    for i in range(inst.GATE_STRIKES):
        path, reasons = inst.fetch(f"10.1093/jnci/x{i}", tmp_path / "a.pdf", cookies)
        assert path is None and "bot check" in reasons[0]
    asked = len(calls)
    path, reasons = inst.fetch("10.1093/jnci/y", tmp_path / "a.pdf", cookies)
    assert path is None and reasons[0].startswith("not tried") and len(calls) == asked
    # Another publisher is unaffected.
    assert not inst.gate_is_up("wiley.com")
    (line,) = inst.session_report()
    assert line.startswith("oup.com: 4 of 4") and "captcha" in line


def test_a_gated_pdf_link_hands_over_to_the_browser(monkeypatch, tmp_path):
    """Silverchair gates the PDF link too (ACS): not a paywall, a challenge."""
    monkeypatch.setattr(requests.Session, "get", lambda self, url, **kw: _At(
        "https://pubs.acs.org/crawlprevention/governor?content=%2fx.pdf"))
    assert inst.fetch_with_cookies("10.1021/acs.x", tmp_path / "a.pdf", []) == (None, True)


def test_a_web_page_for_a_pdf_is_reported_as_a_paywall(monkeypatch, tmp_path):
    cookies = tmp_path / "cookies.json"
    cookies.write_text(JSON_LIST, encoding="utf-8")
    monkeypatch.setenv("FETCHPDF_COOKIE_INTERVAL", "0")
    monkeypatch.setattr(requests.Session, "get", lambda self, url, **kw: _At(
        "https://www.science.org/doi/10.1126/science.1"))
    _, reasons = inst.fetch("10.1126/science.1", tmp_path / "a.pdf", cookies)
    assert "article page, not the PDF" in reasons[0]
    assert not inst.gate_is_up("science.org")


def test_attempts_at_one_site_are_spaced(monkeypatch):
    slept = []
    monkeypatch.setattr(inst.time, "sleep", slept.append)
    monkeypatch.setenv("FETCHPDF_COOKIE_INTERVAL", "2")
    inst._pace("oup.com")
    inst._pace("oup.com")
    inst._pace("wiley.com")
    assert len(slept) == 1 and 1.5 < slept[0] <= 2


def test_a_lone_browser_fetch_does_not_wait_to_retry_a_refusal(monkeypatch):
    """The 8 s wait-and-reload is for a burst of parallel browsers. Alone, a 403
    is a paywall and the retry only costs time."""
    monkeypatch.setattr(inst, "_browsers_open", 0)
    monkeypatch.setattr(inst, "_browsers_started", 0)
    start, at_entry = inst._browser_enter()
    assert not inst._browser_overlapped(start, at_entry)
    inst._browser_exit()


@pytest.mark.parametrize("other_starts_first", [True, False])
def test_a_browser_fetch_alongside_another_retries_a_refusal(monkeypatch, other_starts_first):
    monkeypatch.setattr(inst, "_browsers_open", 0)
    monkeypatch.setattr(inst, "_browsers_started", 0)
    if other_starts_first:
        inst._browser_enter()
        start, at_entry = inst._browser_enter()
        inst._browser_exit()           # the other one finished before our 403
    else:
        start, at_entry = inst._browser_enter()
        inst._browser_enter()
        inst._browser_exit()           # one started and finished during ours
    assert inst._browser_overlapped(start, at_entry)
    inst._browser_exit()
