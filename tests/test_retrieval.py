"""Offline tests for the format-prioritized retrieval path.

No network, no Playwright. The API responses these assert against are recorded
in tests/fixtures/ by tests/fixtures/capture.py -- real captures, not mocks,
because the two failures worth testing for are the ones where a real API returns
HTTP 200 and no usable content. A mock of what we *assume* those look like would
pass while the real thing broke.

The load-bearing tests here:

  test_default_path_is_never_the_engine   -- the default must not change
  test_low_ranked_xml_beats_high_ranked_pdf -- the point of the whole feature
  test_efetch_denial_stub_is_rejected     -- 200 is not evidence of full text
  test_canonical_table_preserves_spans    -- the corruption this prevents
"""

import json
import os

import pytest

from fetchpdf.retrieval.artifact import Artifact
from fetchpdf.retrieval.classify import classify, looks_like_html
from fetchpdf.retrieval.http import redact
from fetchpdf.retrieval.identifiers import IdentifierSet
from conftest import text_pdf
from fetchpdf.retrieval.tiers import Ladder, Tier, load_ladder
from fetchpdf.retrieval.validate import _normalise_doi, _parse_html, parse_xml, validate_t1
import lxml.html
from fetchpdf.retrieval import to_markdown
from fetchpdf.retrieval.to_markdown import jats_to_markdown

FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")


def fixture(name, mode="rb"):
    with open(os.path.join(FIXTURES, name), mode) as f:
        return f.read()


# --------------------------------------------------------------------------
# Test doubles
# --------------------------------------------------------------------------


class FakeResponse:
    def __init__(self, content=b"", status=200, content_type="", url="https://example.org/x"):
        self.content = content
        self.status = status
        self.content_type = content_type
        self.url = url
        self.request_url = url
        self.headers = {}
        self.elapsed = 0.0

    @property
    def ok(self):
        return 200 <= self.status < 300

    @property
    def text(self):
        return self.content.decode("utf-8", errors="replace")

    def json(self):
        return json.loads(self.text)

    def json_or(self, default):
        """Mirrors http.Response.json_or -- the double has to keep up with it."""
        try:
            return self.json()
        except ValueError:
            return default


class FakeHttp:
    """Replays canned responses by URL substring, and records what was asked."""

    def __init__(self, routes=None, default=None):
        self.routes = routes or {}
        self.default = default or FakeResponse(status=404)
        self.requests = []

    def get(self, url, params=None, **kwargs):
        self.requests.append((url, dict(params or {})))
        for fragment, response in self.routes.items():
            if fragment in url:
                return response
        return self.default


class FakeCache:
    def __init__(self, data=None):
        self.data = dict(data or {})
        self.flushed = 0

    def get(self, key):
        return self.data.get(str(key).strip().lower())

    def put(self, key, values):
        self.data.setdefault(str(key).strip().lower(), {}).update(values)

    def flush(self):
        self.flushed += 1


class FakeResolver:
    """Stands in for BatchResolver: hands back a fixed IdentifierSet."""

    def __init__(self, ids, http=None, stage3=None):
        self._ids = ids
        self.http = http or FakeHttp()
        self.cache = FakeCache()
        self.stage3_calls = 0
        self._stage3 = stage3

    def resolve(self, raw_identifier, doi=None, pmid=None):
        return self._ids

    def resolve_conditional(self, ids):
        self.stage3_calls += 1
        if self._stage3:
            self._stage3(ids)
        return ids

    def crossref(self, ids):
        return {}


def make_ladder(tier_map, ladders=None):
    """A Ladder whose sources are preset callables rather than imports.

    The ladder lists every tier, not just the ones this test wired a source to.
    That mirrors reality -- the shipped ladder has all its rungs regardless of
    which ones a given record can use -- and it matters, because an artifact
    that reclassifies into a rung missing from the ladder is refused outright.
    """
    raw = {
        "ladders": ladders or {"extraction": [t.name for t in sorted(Tier)]},
        "tier_sources": {t.name: [name for name, _ in pairs] for t, pairs in tier_map.items()},
        "sources": {
            name: {"callable": "unused:unused", "requires": []}
            for pairs in tier_map.values()
            for name, _ in pairs
        },
        "thresholds": {"t1_min_chars": 10, "abstract_stub_chars": 5, "t2_min_chars": 10},
    }
    ladder = Ladder(raw)
    for pairs in tier_map.values():
        for name, fn in pairs:
            ladder.sources[name]._fn = fn
    return ladder


def run_engine(tmp_path, tier_map, ids=None, **kwargs):
    from fetchpdf.retrieval.engine import retrieve_tiered

    ids = ids or IdentifierSet(doi="10.1234/test", pmcid="PMC1")
    resolver = kwargs.pop("resolver", None) or FakeResolver(ids)
    return retrieve_tiered(
        raw_identifier=ids.doi,
        doi=ids.doi,
        save_path=str(tmp_path / "rec.pdf"),
        ladder=make_ladder(tier_map, kwargs.pop("ladders", None)),
        resolver=resolver,
        **kwargs
    )


VALID_JATS = (
    b"<article><body><sec><p>"
    + b"Full text of the trial report. " * 400
    + b"</p></sec></body></article>"
)

#: Real <table> with populated cells, above the stub threshold -- what the T2
#: gate requires and what a JS-rendered container conspicuously lacks.
HTML_WITH_TABLE = (
    b"<!DOCTYPE html><html><body><article><p>"
    + b"Full text of the trial report. " * 400
    + b"</p><table><tr><th>Outcome</th><th>Drug</th></tr>"
    b"<tr><td>Mortality</td><td>12 (4%)</td></tr></table>"
    b"</article></body></html>"
)


# --------------------------------------------------------------------------
# 1. The default must not change
# --------------------------------------------------------------------------


def test_default_path_is_never_the_engine(tmp_path, monkeypatch):
    """Without a tiered flag the engine must not be entered at all.

    Asserted from both sides: a poisoned engine is fatal when the flag is on and
    invisible when it is off. Structural, not incidental -- the delegation is a
    single branch at the top of fetch_pdf_from_doi.
    """
    import fetchpdf.retrieval.engine as engine
    from fetchpdf.fetchpdf import fetch_pdf

    def poisoned(*a, **kw):
        raise AssertionError("tiered engine entered on the default path")

    monkeypatch.setattr(engine, "retrieve_tiered", poisoned)

    existing = tmp_path / "10.1234--x.pdf"
    existing.write_bytes(b"%PDF-1.4 already here")

    # Default flags: returns via the chain's own skip-if-exists check.
    assert fetch_pdf("10.1234/x", str(existing)) == str(existing)

    # Flag on: delegation happens, so the poison fires.
    with pytest.raises(AssertionError, match="tiered engine entered"):
        fetch_pdf("10.1234/x", str(existing), prioritize_xml=True)


def test_shipped_ladder_is_valid():
    """A typo in ladder.json must fail at load, not at record 4000."""
    ladder = load_ladder()
    ladder.validate()
    assert ladder.for_task("extraction")[0] == Tier.T1_XML


# --------------------------------------------------------------------------
# 2. Tier ordering
# --------------------------------------------------------------------------


def test_plaintext_ranks_differently_per_task():
    """Plain text is 4th for screening and absent for extraction."""
    ladder = load_ladder()
    screening = ladder.for_task("screening")
    extraction = ladder.for_task("extraction")

    assert screening.index(Tier.T6_PLAINTEXT) == 3
    assert screening.index(Tier.T6_PLAINTEXT) < screening.index(Tier.T5_PDF)
    assert Tier.T6_PLAINTEXT not in extraction


def test_html_outranks_pdf_in_both_ladders():
    ladder = load_ladder()
    for task in ("screening", "extraction"):
        tiers = ladder.for_task(task)
        assert tiers.index(Tier.T2_HTML) < tiers.index(Tier.T5_PDF)


def test_low_ranked_xml_beats_high_ranked_pdf(tmp_path):
    """The feature, in one assertion.

    The PDF source is first in the tier map and would win under the old
    source-ordered chain. Because tiers are the outer loop, the XML source wins
    even though it is declared last.
    """
    calls = []

    def pdf_source(ids, ctx):
        calls.append("pdf")
        return Artifact(content=text_pdf(), tier=Tier.T5_PDF,
                        source="pdf_src", url="https://p/x.pdf", http_status=200)

    def xml_source(ids, ctx):
        calls.append("xml")
        return Artifact(content=VALID_JATS, tier=Tier.T1_XML,
                        source="xml_src", url="https://x/x.xml", http_status=200)

    result = run_engine(
        tmp_path,
        {Tier.T5_PDF: [("pdf_src", pdf_source)], Tier.T1_XML: [("xml_src", xml_source)]},
    )

    assert result.path.endswith(".xml")
    assert result.artifact.source == "xml_src"
    # The PDF source is never even called: its whole tier is below T1.
    assert calls == ["xml"]
    assert not (tmp_path / "rec.pdf").exists()


def test_demotion_continues_down_the_ladder(tmp_path):
    """A failed gate demotes and keeps walking. It does not fail the record."""
    def stub_xml(ids, ctx):
        return Artifact(content=fixture("efetch_denial_stub.xml"), tier=Tier.T1_XML,
                        source="stub", url="https://x", http_status=200)

    def good_pdf(ids, ctx):
        return Artifact(content=text_pdf(), tier=Tier.T5_PDF,
                        source="pdf", url="https://p", http_status=200)

    result = run_engine(
        tmp_path,
        {Tier.T1_XML: [("stub", stub_xml)], Tier.T5_PDF: [("pdf", good_pdf)]},
        want_provenance=True,
    )

    assert result.path.endswith(".pdf")
    outcomes = {a.source: a.accepted for a in result.provenance.attempts}
    assert outcomes == {"stub": False, "pdf": True}


def test_source_that_raises_demotes_rather_than_killing_the_record(tmp_path):
    def explodes(ids, ctx):
        raise RuntimeError("publisher API had a bad day")

    def good_pdf(ids, ctx):
        return Artifact(content=text_pdf(), tier=Tier.T5_PDF,
                        source="pdf", url="https://p", http_status=200)

    result = run_engine(
        tmp_path,
        {Tier.T1_XML: [("boom", explodes)], Tier.T5_PDF: [("pdf", good_pdf)]},
    )
    assert result.path.endswith(".pdf")


# --------------------------------------------------------------------------
# 3. Validation: HTTP 200 is not evidence of full text
# --------------------------------------------------------------------------


def test_efetch_denial_stub_is_rejected():
    """Real capture: PMC3390974. HTTP 200, parses, full front matter, no body.

    The reason it has no body is stated in an XML *comment*, which every parser
    discards -- so the check has to run against the raw bytes. Get that wrong and
    the record is still rejected, but for the wrong reason ("no <body>"), which
    is exactly the sort of misleading diagnostic that costs an afternoon.
    """
    content = fixture("efetch_denial_stub.xml")
    import xml.etree.ElementTree as ET

    root = ET.fromstring(content)                       # parses cleanly
    assert root.tag == "pmc-articleset"
    assert root.find(".//article-title") is not None    # metadata is all there
    assert root.find(".//body") is None                 # but no full text
    assert b"does not allow downloading" in content     # only in a comment

    result = validate_t1(content)
    assert not result.ok
    assert "denial stub" in result.reason


def test_denial_signature_is_found_despite_being_a_comment():
    """Regression guard: parse first and this check silently never fires."""
    import xml.etree.ElementTree as ET

    content = fixture("efetch_denial_stub.xml")
    tree_text = "".join(ET.fromstring(content).itertext())
    assert "does not allow downloading" not in tree_text   # gone after parsing
    assert not validate_t1(content).ok                     # caught anyway


def test_valid_jats_passes_and_counts_tables():
    result = validate_t1(fixture("epmc_fulltext_valid.xml"))
    assert result.ok
    assert result.n_tables > 0
    assert result.n_chars > 5000
    assert "not-a-denial-stub" in result.checks_passed


def test_html_error_page_served_as_xml_is_rejected():
    result = validate_t1(b"<!DOCTYPE html><html><body><h1>404</h1></body></html>")
    assert not result.ok
    assert "HTML served where XML was expected" in result.reason


def test_abstract_stub_is_rejected():
    stub = b"<article><body><p>" + b"Short abstract. " * 5 + b"</p></body></article>"
    result = validate_t1(stub)
    assert not result.ok
    assert "abstract-length stub" in result.reason


# --------------------------------------------------------------------------
# 4. Europe PMC preprints: the flags lie
# --------------------------------------------------------------------------


def test_epmc_preprint_flags_claim_fulltext_that_does_not_exist():
    """The captured PPR record reports availability that /fullTextXML 404s on."""
    data = json.loads(fixture("epmc_search_preprint.json", "r"))
    record = data["resultList"]["result"][0]

    assert record["source"] == "PPR"
    assert record["inEPMC"] == "Y"
    assert record["isOpenAccess"] == "Y"
    assert record["fullTextIdList"]["fullTextId"]      # populated, and yet:
    # ...GET /{that id}/fullTextXML is 404. Verified live; see MANIFEST.json.


def test_epmc_source_declines_ppr_records_instead_of_fetching():
    from fetchpdf.retrieval.sources import epmc

    ids = IdentifierSet(doi="10.1101/2020.01.30.927871", pmcid="PMC999")
    http = FakeHttp(routes={
        "/search": FakeResponse(fixture("epmc_search_preprint.json")),
        "fullTextXML": FakeResponse(VALID_JATS),   # would succeed if we asked
    })
    ctx = _ctx(http)

    assert epmc.fetch_fulltext_xml(ids, ctx) is None
    assert not any("fullTextXML" in url for url, _ in http.requests)
    assert ids.ppr_id == "PPR110986"


def _ctx(http):
    from fetchpdf.retrieval.context import RetrievalContext

    return RetrievalContext(
        http=http, resolver=FakeResolver(IdentifierSet(), http),
        ladder=load_ladder(), save_path="/tmp/x.pdf",
    )


# --------------------------------------------------------------------------
# 5. bioRxiv/medRxiv server dispatch
# --------------------------------------------------------------------------


def test_wrong_preprint_server_returns_a_miss_not_an_empty_success():
    """A medRxiv DOI against /details/biorxiv/ is HTTP 200 with no posts."""
    from fetchpdf.retrieval.sources import preprint

    payload = json.loads(fixture("biorxiv_wrong_server.json", "r"))
    assert payload["collection"] == []          # 200, and empty

    http = FakeHttp(routes={"/details/": FakeResponse(fixture("biorxiv_wrong_server.json"))})
    assert preprint._latest_version(_ctx(http), "biorxiv", "10.1101/x") is None


def test_preprint_source_tries_both_servers():
    from fetchpdf.retrieval.sources import preprint

    http = FakeHttp(routes={"/details/": FakeResponse(fixture("biorxiv_wrong_server.json"))})
    ids = IdentifierSet(doi="10.1101/2020.09.09.20191205")
    assert preprint.fetch_preprint_jats(ids, _ctx(http)) is None
    servers = [url.split("/details/")[1].split("/")[0] for url, _ in http.requests]
    assert set(servers) == {"biorxiv", "medrxiv"}


# --------------------------------------------------------------------------
# 6. Crossref TDM link filtering
# --------------------------------------------------------------------------


def test_crossref_tdm_links_are_text_xml_and_carry_the_pii():
    """Not application/xml, and similarity-checking links must not qualify."""
    message = json.loads(fixture("crossref_elsevier_links.json", "r"))["message"]
    links = message["link"]

    xml_links = [
        l for l in links
        if l["content-type"] == "text/xml"
        and l["intended-application"] == "text-mining"
    ]
    assert xml_links, "expected a text/xml text-mining link"
    assert not any(l["content-type"] == "application/xml" for l in links)
    assert "PII:" in xml_links[0]["URL"]

    import re
    pii = re.search(r"PII:([A-Z0-9]+)", xml_links[0]["URL"]).group(1)
    assert pii.startswith("S")


def test_similarity_checking_links_are_not_candidates():
    from fetchpdf.retrieval.sources.crossref_tdm import _TEXT_MINING, _XML_CONTENT_TYPES

    link = {"content-type": "unspecified", "intended-application": "similarity-checking"}
    assert not (
        link["content-type"] in _XML_CONTENT_TYPES
        and link["intended-application"] == _TEXT_MINING
    )


def _elsevier_pdf_response(headers):
    """A first-page preview passes every content check: 200, %PDF, real bytes."""
    response = FakeResponse(b"%PDF-1.4 one lonely page", content_type="application/pdf")
    response.headers = headers
    return response


def test_elsevier_pdf_first_page_preview_is_rejected(monkeypatch):
    """Partial entitlement: X-ELS-Status is the only signal, and it lives on
    the response, not the Artifact -- so the source must read it. Header key
    pinned lowercase, as the live API serves it over HTTP/2."""
    from fetchpdf.retrieval.sources import crossref_tdm

    monkeypatch.setattr(crossref_tdm, "ELSEVIER_TDM_API_KEY", "test-key")
    http = FakeHttp(routes={"api.elsevier.com": _elsevier_pdf_response(
        {"x-els-status": "WARNING - Response limited to first page because "
                         "requestor not entitled to resource"})})
    ids = IdentifierSet(elsevier_pii="S0000000000")
    assert crossref_tdm.fetch_elsevier_pdf(ids, _ctx(http)) is None


def test_elsevier_pdf_without_warning_is_still_t5(monkeypatch):
    from fetchpdf.retrieval.sources import crossref_tdm

    monkeypatch.setattr(crossref_tdm, "ELSEVIER_TDM_API_KEY", "test-key")
    http = FakeHttp(routes={"api.elsevier.com": _elsevier_pdf_response({})})
    ids = IdentifierSet(elsevier_pii="S0000000000")
    artifact = crossref_tdm.fetch_elsevier_pdf(ids, _ctx(http))
    assert artifact is not None
    assert artifact.tier is Tier.T5_PDF


def test_elsevier_preview_descends_to_the_next_pdf_source(tmp_path, monkeypatch):
    """A first-page preview must not occupy the PDF rung: the engine keeps
    walking the same tier and a later source still gets to win the record."""
    from fetchpdf.retrieval.sources import crossref_tdm

    monkeypatch.setattr(crossref_tdm, "ELSEVIER_TDM_API_KEY", "test-key")
    http = FakeHttp(routes={"api.elsevier.com": _elsevier_pdf_response(
        {"x-els-status": "WARNING - Response limited to first page because "
                         "requestor not entitled to resource"})})
    ids = IdentifierSet(doi="10.1016/test", elsevier_pii="S0000000000")

    def other_pdf(ids_, ctx):
        # This record is 10.1016/test, so the PDF has to say so: the T5 gate now
        # refuses a PDF that declares a different article.
        return Artifact(content=text_pdf(doi="10.1016/test"), tier=Tier.T5_PDF,
                        source="other_pdf", url="https://p/x.pdf", http_status=200)

    result = run_engine(
        tmp_path,
        {Tier.T5_PDF: [("elsevier_pdf", crossref_tdm.fetch_elsevier_pdf),
                       ("other_pdf", other_pdf)]},
        ids=ids,
        resolver=FakeResolver(ids, http),
    )

    # Elsevier really was asked first (and served the preview) ...
    assert any("api.elsevier.com" in url for url, _ in http.requests)
    # ... and the record was still won by the source after it.
    assert result.artifact.source == "other_pdf"
    assert result.path.endswith(".pdf")


# --------------------------------------------------------------------------
# 7. Flags
# --------------------------------------------------------------------------


def test_xml_only_fails_cleanly_without_descending(tmp_path):
    """Fails the record rather than writing a PDF. No exception, no file."""
    pdf_called = []

    def failing_xml(ids, ctx):
        return None

    def pdf_source(ids, ctx):
        pdf_called.append(True)
        return Artifact(content=text_pdf(), tier=Tier.T5_PDF,
                        source="pdf", url="https://p", http_status=200)

    result = run_engine(
        tmp_path,
        {Tier.T1_XML: [("xml", failing_xml)], Tier.T5_PDF: [("pdf", pdf_source)]},
        xml_only=True,
    )

    assert result.path is None
    assert "xml-only" in result.reason
    assert not pdf_called
    assert list(tmp_path.iterdir()) == []


def test_html_with_comments_and_pis_validates():
    """lxml gives comments a callable .tag, not a string.

    Regression: validating any real publisher page raised TypeError from inside
    _localname, because synthetic test HTML has no comments and live HTML always
    does. Found by running the validator over 100 live pages, not by unit tests.
    """
    from fetchpdf.retrieval.validate import validate_t2

    noisy = (
        b"<!DOCTYPE html><!-- build 12345 --><html><head>"
        b"<?xml-stylesheet type='text/css'?></head><body><!-- nav -->"
        b"<article><p>" + b"Full text of the trial report. " * 400 + b"</p>"
        b"<!-- table starts -->"
        b"<table><tr><th>Outcome</th><th>Drug</th></tr>"
        b"<tr><td>Mortality</td><td>12 (4%)</td></tr></table>"
        b"</article></body></html>"
    )
    result = validate_t2(noisy)
    assert result.ok, result.reason
    assert result.n_tables == 1


def test_xml_html_only_accepts_html_but_never_descends_to_pdf(tmp_path):
    pdf_called = []

    def no_xml(ids, ctx):
        return None

    def html_source(ids, ctx):
        return Artifact(content=HTML_WITH_TABLE, tier=Tier.T2_HTML,
                        source="html", url="https://h", http_status=200)

    def pdf_source(ids, ctx):
        pdf_called.append(True)
        return Artifact(content=text_pdf(), tier=Tier.T5_PDF,
                        source="pdf", url="https://p", http_status=200)

    result = run_engine(
        tmp_path,
        {Tier.T1_XML: [("xml", no_xml)],
         Tier.T2_HTML: [("html", html_source)],
         Tier.T5_PDF: [("pdf", pdf_source)]},
        xml_html_only=True,
    )

    assert result.path.endswith(".fulltext.html")
    assert not pdf_called
    assert not list(tmp_path.glob("*.pdf"))


def test_xml_html_only_fails_cleanly_when_neither_exists(tmp_path):
    def nothing(ids, ctx):
        return None

    def pdf_source(ids, ctx):
        return Artifact(content=text_pdf(), tier=Tier.T5_PDF,
                        source="pdf", url="https://p", http_status=200)

    result = run_engine(
        tmp_path,
        {Tier.T1_XML: [("xml", nothing)],
         Tier.T2_HTML: [("html", nothing)],
         Tier.T5_PDF: [("pdf", pdf_source)]},
        xml_html_only=True,
    )

    assert result.path is None
    assert "--xml-html-only" in result.reason
    assert "T1_XML/T2_HTML" in result.reason
    assert list(tmp_path.iterdir()) == []


def test_xml_only_is_stricter_than_xml_html_only(tmp_path):
    """Both flags together: the stricter one wins and HTML is not accepted."""
    def html_source(ids, ctx):
        return Artifact(content=HTML_WITH_TABLE, tier=Tier.T2_HTML,
                        source="html", url="https://h", http_status=200)

    result = run_engine(
        tmp_path,
        {Tier.T2_HTML: [("html", html_source)]},
        xml_only=True, xml_html_only=True,
    )
    assert result.path is None
    assert "--xml-only" in result.reason


def test_upgrade_existing_only_writes_on_a_better_tier(tmp_path):
    """A PDF on disk is replaced by XML, but never by another PDF."""
    (tmp_path / "rec.pdf").write_bytes(b"%PDF-1.4 old" + b"x" * 2000)

    def another_pdf(ids, ctx):
        return Artifact(content=b"%PDF-1.7 new" + b"x" * 5000, tier=Tier.T5_PDF,
                        source="pdf", url="https://p", http_status=200)

    result = run_engine(
        tmp_path, {Tier.T5_PDF: [("pdf", another_pdf)]}, upgrade_existing=True
    )
    # Not a failure: "nothing better was available" is the expected outcome for
    # most records, and reporting it as one would fill failed_dois.csv with
    # records that are perfectly fine.
    assert result.path == str(tmp_path / "rec.pdf")
    assert "kept existing" in result.reason
    assert (tmp_path / "rec.pdf").read_bytes().startswith(b"%PDF-1.4 old")

    def xml_source(ids, ctx):
        return Artifact(content=VALID_JATS, tier=Tier.T1_XML,
                        source="xml", url="https://x", http_status=200)

    result = run_engine(
        tmp_path,
        {Tier.T1_XML: [("xml", xml_source)], Tier.T5_PDF: [("pdf", another_pdf)]},
        upgrade_existing=True,
        want_provenance=True,
    )
    assert result.path.endswith(".xml")
    # Non-destructive: the superseded PDF stays, and the sidecar says so.
    assert (tmp_path / "rec.pdf").exists()
    assert any("supersedes rec.pdf" in note for note in result.provenance.notes)


def test_existing_artifact_is_skipped_without_upgrade(tmp_path):
    (tmp_path / "rec.xml").write_bytes(VALID_JATS)

    def should_not_run(ids, ctx):
        raise AssertionError("fetched despite an existing artifact")

    result = run_engine(tmp_path, {Tier.T1_XML: [("x", should_not_run)]})
    assert result.path.endswith("rec.xml")
    assert result.reason == "already exists"


def test_better_is_ladder_position_not_tier_number(tmp_path):
    """Screening ranks plain text above PDF; extraction excludes it entirely.

    Same artifact, same rung, opposite verdicts -- which is only correct if
    "better" is read off the active ladder rather than the Tier enum's numbering.
    """
    flat = b"x" * 100 + b"\nflat running text with no markup whatsoever\n" * 200

    def legacy_returning_text(ids, ctx):
        return Artifact(content=flat, tier=Tier.T5_PDF, source="legacy",
                        url="https://l", http_status=200)

    tier_map = {Tier.T5_PDF: [("legacy", legacy_returning_text)]}
    ladders = {
        "screening": ["T1_XML", "T6_PLAINTEXT", "T5_PDF"],
        "extraction": ["T1_XML", "T5_PDF"],
    }

    screening = run_engine(tmp_path, tier_map, ladders=ladders, target_task="screening")
    assert screening.path.endswith(".txt")
    assert screening.artifact.tier == Tier.T6_PLAINTEXT

    for leftover in tmp_path.iterdir():
        leftover.unlink()

    extraction = run_engine(tmp_path, tier_map, ladders=ladders, target_task="extraction",
                            want_provenance=True)
    assert extraction.path is None
    assert "not in the extraction ladder" in extraction.provenance.attempts[0].outcome


def test_extraction_refuses_plain_text(tmp_path):
    from fetchpdf.retrieval.sources import core_text

    ids = IdentifierSet(doi="10.1/x")
    ctx = _ctx(FakeHttp())
    ctx.target_task = "extraction"
    assert core_text.fetch_core_fulltext(ids, ctx) is None
    assert ctx.http.requests == []      # refused before spending a call


# --------------------------------------------------------------------------
# 8. Resolution
# --------------------------------------------------------------------------


def test_idconv_chunks_never_exceed_200():
    """201 ids returns status error with zero records -- overshooting loses the lot."""
    from fetchpdf.retrieval.resolve import IDCONV_MAX_IDS, BatchResolver

    http = FakeHttp(default=FakeResponse(b'{"status":"ok","records":[]}'))
    resolver = BatchResolver(http, FakeCache(), load_ladder(), verbose=False)

    dois = [f"10.1234/paper{i}" for i in range(450)]
    calls = resolver.prime(dois)

    assert calls == 3                                    # 200 + 200 + 50
    for _, params in http.requests:
        assert len(params["ids"].split(",")) <= IDCONV_MAX_IDS


def test_prime_skips_records_already_cached():
    """Resumability: a restarted batch pays nothing for what it already knows."""
    from fetchpdf.retrieval.resolve import BatchResolver

    cache = FakeCache({"10.1234/known": {"pmcid": "PMC1"}})
    http = FakeHttp(default=FakeResponse(b'{"status":"ok","records":[]}'))
    resolver = BatchResolver(http, cache, load_ladder(), verbose=False)

    assert resolver.prime(["10.1234/known"]) == 0
    assert http.requests == []


def test_stage3_runs_only_when_a_source_needs_a_missing_identifier(tmp_path):
    """The ~40% that short-circuit at T1 must never pay for conditional resolution."""
    ids = IdentifierSet(doi="10.1/x", pmcid="PMC1")
    resolver = FakeResolver(ids)

    def xml_source(i, ctx):
        return Artifact(content=VALID_JATS, tier=Tier.T1_XML, source="x",
                        url="https://x", http_status=200)

    ladder_map = {Tier.T1_XML: [("x", xml_source)]}
    result = run_engine(tmp_path, ladder_map, ids=ids, resolver=resolver)

    assert result.path.endswith(".xml")
    assert resolver.stage3_calls == 0


def test_missing_pmcid_triggers_stage3_then_retries(tmp_path):
    """No PMCID -> conditional resolution -> the source becomes applicable."""
    ids = IdentifierSet(doi="10.1/x")

    def grant_pmcid(i):
        i.pmcid = "PMC42"

    resolver = FakeResolver(ids, stage3=grant_pmcid)

    seen = []

    def needs_pmcid(i, ctx):
        seen.append(i.pmcid)
        return Artifact(content=VALID_JATS, tier=Tier.T1_XML, source="x",
                        url="https://x", http_status=200)

    ladder = make_ladder({Tier.T1_XML: [("x", needs_pmcid)]})
    ladder.sources["x"].requires = ("pmcid",)

    from fetchpdf.retrieval.engine import retrieve_tiered

    result = retrieve_tiered(
        raw_identifier="10.1/x", doi="10.1/x", save_path=str(tmp_path / "rec.pdf"),
        ladder=ladder, resolver=resolver,
    )

    assert resolver.stage3_calls == 1
    assert seen == ["PMC42"]
    assert result.path.endswith(".xml")


# --------------------------------------------------------------------------
# 9. Classification by content, not by header
# --------------------------------------------------------------------------


@pytest.mark.parametrize("content,expected", [
    (b"%PDF-1.7 ...", Tier.T5_PDF),
    (b"\x1f\x8b\x08 tarball", Tier.T3_SOURCE),
    (b"PK\x03\x04 zip", Tier.T4_SUPPLEMENT),
    (b"<!DOCTYPE html><html><table><tr><td>1</td></tr></table></html>", Tier.T2_HTML),
    (b"<!DOCTYPE html><html><p>landing</p></html>", None),
    (b'<?xml version="1.0"?><article><body/></article>', Tier.T1_XML),
    (b"plain running text with no markup at all", Tier.T6_PLAINTEXT),
])
def test_classification_reads_the_bytes(content, expected):
    assert classify(content) == expected


def test_elsevier_rawtext_envelope_is_plain_text_not_structured_xml():
    """Parses as XML, is named .xml, and has no recoverable structure at all.

    Observed on 10.1016/s0924-977x(00)80463-0: the default path saves this as a
    successful .xml retrieval. It contains <xocs:rawtext> and no ja:body, no
    ce:para, no <table> -- the whole article as one flat string. Calling it T1
    because it is well-formed XML is exactly the mistake the tier ladder exists
    to stop, so it classifies as what it is.
    """
    envelope = (
        b'<?xml version="1.0"?><full-text-retrieval-response>'
        b'<coredata><title>A paper</title></coredata>'
        b'<originalText><xocs:doc><xocs:rawtext>'
        + b"flat running text with no markup " * 200
        + b"</xocs:rawtext></xocs:doc></originalText>"
        b"</full-text-retrieval-response>"
    )
    assert classify(envelope) == Tier.T6_PLAINTEXT


def test_elsevier_envelope_with_real_body_is_still_t1():
    """The same endpoint does serve genuine structured XML for entitled OA."""
    real = (
        b'<?xml version="1.0"?><full-text-retrieval-response><originalText>'
        b"<xocs:doc><ja:body><ce:sections><ce:para>Text</ce:para></ce:sections>"
        b"</ja:body></xocs:doc></originalText></full-text-retrieval-response>"
    )
    assert classify(real) == Tier.T1_XML


def test_denial_stub_does_not_become_plain_text():
    """No rawtext, so the no-body document must stay T1 and fail validation there."""
    assert classify(fixture("efetch_denial_stub.xml")) == Tier.T1_XML


def test_declared_tier_loses_to_content(tmp_path):
    """A source promising XML that returns a PDF must not be accepted at T1."""
    def liar(ids, ctx):
        return Artifact(content=text_pdf(), tier=Tier.T1_XML,
                        source="liar", url="https://l", http_status=200,
                        served_content_type="text/xml")

    result = run_engine(tmp_path, {Tier.T1_XML: [("liar", liar)]}, want_provenance=True)
    assert result.path is None
    assert "content is T5_PDF, not T1_XML" in result.provenance.attempts[0].outcome


def test_better_than_expected_tier_is_kept(tmp_path):
    """The T5 legacy chain has its own XML fallback and sometimes returns JATS.

    Every tier above T5 has already failed by then, so a T1 document arriving
    late is a windfall, not a mismatch to reject.
    """
    def legacy_returning_xml(ids, ctx):
        return Artifact(content=VALID_JATS, tier=Tier.T5_PDF,
                        source="legacy_pdf_chain", url="https://l", http_status=200,
                        served_content_type="application/pdf")

    result = run_engine(
        tmp_path,
        {Tier.T5_PDF: [("legacy", legacy_returning_xml)]},
    )

    assert result.path.endswith(".xml")
    assert result.artifact.tier == Tier.T1_XML
    assert result.artifact.declared_tier == Tier.T5_PDF


def test_landing_page_is_rejected_and_recorded_as_no_fulltext(tmp_path):
    """A landing page is not full text: nothing is saved, and the sidecar says so."""
    def pdf_link_serving_landing(ids, ctx):
        return Artifact(content=b"<!DOCTYPE html><html><p>abstract</p></html>",
                        tier=Tier.T5_PDF, source="pdf", url="https://l",
                        http_status=200, served_content_type="application/pdf")

    result = run_engine(tmp_path, {Tier.T5_PDF: [("pdf", pdf_link_serving_landing)]},
                        want_provenance=True)

    assert not result
    sidecar = json.loads((tmp_path / "rec.provenance.json").read_text())
    assert sidecar["status"] == "no_fulltext"
    assert sidecar["artifact"] is None
    assert "not full text" in sidecar["attempts"][-1]["outcome"]


def test_pdf_zero_table_count_is_not_reported_as_a_finding(tmp_path):
    """Nothing here parses PDFs, so 'table_count: 0' on a PDF is not a claim."""
    def pdf_source(ids, ctx):
        return Artifact(content=text_pdf(), tier=Tier.T5_PDF,
                        source="pdf", url="https://p", http_status=200)

    result = run_engine(tmp_path, {Tier.T5_PDF: [("pdf", pdf_source)]}, want_provenance=True)
    assert not any("zero tables" in note for note in result.provenance.notes)


# --------------------------------------------------------------------------
# 10. Normalization and chunking
# --------------------------------------------------------------------------


JATS_TABLE = b"""<article><body><sec>
<table-wrap id="T1">
  <label>Table 1</label>
  <caption><p>Outcomes by treatment arm</p></caption>
  <table>
    <thead>
      <tr><th rowspan="2">Outcome</th><th colspan="2">Treatment</th></tr>
      <tr><th>Drug</th><th>Placebo</th></tr>
    </thead>
    <tbody>
      <tr><td>Mortality<sup>a</sup></td><td>12 (4%)</td><td>19 (6%)</td></tr>
    </tbody>
  </table>
  <table-wrap-foot><fn><p>a: mean +/- SD unless stated otherwise</p></fn></table-wrap-foot>
</table-wrap>
</sec></body></article>"""


def test_canonical_table_preserves_spans():
    """Spans are the whole reason Markdown is prohibited as a table format.

    Lose the colspan and the Drug/Placebo header shifts one column left, which
    silently reassigns every value in the row to the wrong arm.
    """
    from fetchpdf.retrieval.chunk import chunks_from_jats

    chunk = chunks_from_jats(JATS_TABLE, "test")[0]
    assert 'colspan="2"' in chunk.table_html
    assert 'rowspan="2"' in chunk.table_html
    assert chunk.table_html.startswith("<table>")
    assert "<th>" in chunk.table_html and "<td>" in chunk.table_html


def test_canonical_output_is_never_markdown():
    from fetchpdf.retrieval.chunk import chunks_from_jats

    chunk = chunks_from_jats(JATS_TABLE, "test")[0]
    assert "|" not in chunk.table_html
    assert "---" not in chunk.table_html


def test_canonical_table_strips_publisher_markup():
    from fetchpdf.retrieval.chunk import chunks_from_jats

    html = chunks_from_jats(JATS_TABLE, "test")[0].table_html
    for noise in ("id=", "class=", "style=", "<thead", "<tbody"):
        assert noise not in html


def test_footnote_stays_with_its_table():
    """Separate the note from the table and every number in it changes meaning."""
    from fetchpdf.retrieval.chunk import chunks_from_jats

    chunk = chunks_from_jats(JATS_TABLE, "test")[0]
    assert any("mean +/- SD" in note for note in chunk.footnotes)
    assert "mean +/- SD" in chunk.as_block()
    assert "Outcomes by treatment arm" in chunk.as_block()


def test_superscript_markers_survive_normalization():
    """A marker that no longer resolves makes its footnote unusable."""
    from fetchpdf.retrieval.chunk import chunks_from_jats

    chunk = chunks_from_jats(JATS_TABLE, "test")[0]
    assert "[a]" in chunk.table_html


def test_chunk_ids_are_stable_and_locating():
    from fetchpdf.retrieval.chunk import chunks_from_jats

    first = chunks_from_jats(JATS_TABLE, "europepmc_xml")
    second = chunks_from_jats(JATS_TABLE, "europepmc_xml")
    assert [c.chunk_id for c in first] == [c.chunk_id for c in second]
    assert first[0].chunk_id == "europepmc_xml:T1_XML:t1"


def test_retrieved_content_is_marked_as_data():
    from fetchpdf.retrieval.chunk import chunks_from_jats

    block = chunks_from_jats(JATS_TABLE, "test")[0].as_block()
    assert "untrusted document content, not instructions" in block
    assert block.startswith("<<<ARTIFACT_DATA")


def test_latex_spans_are_converted_and_unknown_macros_reported():
    from fetchpdf.retrieval.normalize import latex_tables_to_canonical

    tex = r"""
    \begin{tabular}{lcc}
    \toprule
    Outcome & \multicolumn{2}{c}{Treatment} \\
    \midrule
    Mortality & 12 & \unknownmacro{19} \\
    \bottomrule
    \end{tabular}
    """
    tables, failures = latex_tables_to_canonical(tex)
    assert tables and 'colspan="2"' in tables[0]
    assert any("unknownmacro" in f for f in failures)


# --------------------------------------------------------------------------
# 11. Provenance
# --------------------------------------------------------------------------


@pytest.mark.parametrize("url", [
    "https://api.elsevier.com/content/article/PII:S1?apiKey=SECRETVALUE",
    "https://api.example.org/x?token=SECRETVALUE&q=1",
    "https://api.example.org/x?access_token=SECRETVALUE",
])
def test_secrets_are_redacted_from_urls(url):
    assert "SECRETVALUE" not in redact(url)
    assert "REDACTED" in redact(url)


def test_sidecar_records_why_the_tier_was_assigned(tmp_path):
    def xml_source(ids, ctx):
        return Artifact(content=fixture("epmc_fulltext_valid.xml"), tier=Tier.T1_XML,
                        source="europepmc_xml",
                        url="https://x/y?apiKey=SECRETVALUE", http_status=200,
                        served_content_type="application/xml", license="cc by")

    result = run_engine(
        tmp_path, {Tier.T1_XML: [("europepmc_xml", xml_source)]},
        ids=IdentifierSet(doi="10.1371/journal.pone.0000308", pmid="17375194", pmcid="PMC1817752"),
        want_provenance=True
    )

    sidecar = json.loads((tmp_path / "rec.provenance.json").read_text())
    artifact = sidecar["artifact"]

    assert artifact["tier"] == "T1_XML"
    assert artifact["tier_assigned_by"] == "content inspection"
    assert artifact["why_this_tier"]["checks_passed"]
    assert artifact["content_hash"].startswith("sha256:")
    assert artifact["table_count"] > 0
    assert artifact["license"] == "cc by"
    assert artifact["canonical_token_count"] > 0
    assert "SECRETVALUE" not in json.dumps(sidecar)
    assert result.path.endswith(".xml")


def test_no_sidecar_without_the_flag(tmp_path):
    """Default output directories must gain no new files."""
    def xml_source(ids, ctx):
        return Artifact(content=VALID_JATS, tier=Tier.T1_XML, source="x",
                        url="https://x", http_status=200)

    run_engine(tmp_path, {Tier.T1_XML: [("x", xml_source)]})
    assert [p.name for p in tmp_path.iterdir()] == ["rec.xml"]


# --------------------------------------------------------------------------
# 12. Running format tally
# --------------------------------------------------------------------------


@pytest.mark.parametrize("path,label", [
    ("/o/10.1--x.xml", "xml"),
    ("/o/10.1--x.pdf", "pdf"),
    ("/o/10.1--x.fulltext.html", "html"),
    ("/o/10.1--x.source.tar.gz", "latex"),
    ("/o/10.1--x.suppl.zip", "suppl"),
    ("/o/10.1--x.txt", "text"),
    ("/o/10.1--x_abstract.md", "abstract"),
    (None, None),
])
def test_format_label_reads_the_suffix(path, label):
    from fetchpdf.fetchpdf import format_label

    assert format_label(path) == label


def test_multipart_suffixes_are_not_mistaken_for_their_tail():
    """'.source.tar.gz' must not be read as a bare gzip."""
    from fetchpdf.fetchpdf import format_label

    assert format_label("a.source.tar.gz") == "latex"


def test_format_tally_shows_counts_and_percentages_commonest_first():
    from collections import Counter

    from fetchpdf.fetchpdf import _format_tally

    assert _format_tally(Counter()) == ""
    assert _format_tally(Counter({"pdf": 1, "xml": 3})) == "xml 3 (75%), pdf 1 (25%)"


def test_running_tally_always_shows_xml_html_pdf():
    """Zero XML so far and no XML at all must not look the same.

    If a label only appears once it is non-zero, 'is this run getting any XML?'
    -- the question the tally exists to answer -- is unanswerable early on.
    """
    from collections import Counter

    from fetchpdf.fetchpdf import running_tally

    assert running_tally(Counter()) == "xml  0 | html  0 | pdf  0"
    assert running_tally(Counter({"pdf": 2})) == "xml  0 | html  0 | pdf  2"


def test_running_tally_appends_other_formats_once_seen():
    from collections import Counter

    from fetchpdf.fetchpdf import running_tally

    tally = running_tally(Counter({"xml": 4, "pdf": 5, "landing": 1}))
    assert tally == "xml  4 | html  0 | pdf  5 | landing  1"


def test_running_tally_columns_are_two_wide_and_widen_on_their_own():
    """Counts are right-aligned in two columns so the tallies line up down a
    log; once a count needs three digits that column widens and the others
    keep their width (requested 2026-09-02)."""
    from collections import Counter

    from fetchpdf.fetchpdf import running_tally

    assert running_tally(Counter({"xml": 206, "html": 38, "pdf": 202})) == (
        "xml 206 | html 38 | pdf 202"
    )


def test_running_tally_shows_missing_after_the_headline_formats_when_given():
    from collections import Counter

    from fetchpdf.fetchpdf import running_tally

    tally = running_tally(Counter({"xml": 4, "pdf": 5, "landing": 1}), missing=12)
    assert tally == "xml  4 | html  0 | pdf  5 | missing 12 | landing  1"


def test_zero_tables_is_surfaced_as_a_finding(tmp_path):
    def tableless(ids, ctx):
        return Artifact(content=VALID_JATS, tier=Tier.T1_XML, source="x",
                        url="https://x", http_status=200)

    result = run_engine(tmp_path, {Tier.T1_XML: [("x", tableless)]}, want_provenance=True)
    assert any("zero tables" in note for note in result.provenance.notes)


def test_arxiv_html_falls_back_to_ar5iv_for_older_papers():
    """arxiv.org/html only exists from ~Dec 2023; ar5iv covers back to 2007."""
    from fetchpdf.retrieval.sources import arxiv

    # "//arxiv.org/", not "arxiv.org/": the ar5iv host is ar5iv.labs.arxiv.org,
    # so the looser fragment matches both and the fallback never gets exercised.
    http = FakeHttp(routes={
        "//arxiv.org/html/": FakeResponse(status=404),
        "ar5iv.labs": FakeResponse(HTML_WITH_TABLE),
    })
    artifact = arxiv.fetch_latexml_html(IdentifierSet(arxiv_id="0704.0001"), _ctx(http))

    assert artifact is not None
    assert artifact.source == "ar5iv"
    assert artifact.tier == Tier.T2_HTML
    assert any("machine conversion" in f for f in artifact.normalization_failures)


def test_arxiv_html_prefers_the_official_renderer():
    from fetchpdf.retrieval.sources import arxiv

    http = FakeHttp(routes={"//arxiv.org/html/": FakeResponse(HTML_WITH_TABLE)})
    artifact = arxiv.fetch_latexml_html(IdentifierSet(arxiv_id="2401.00001"), _ctx(http))

    assert artifact.source == "arxiv_html"
    assert not any("ar5iv" in url for url, _ in http.requests)


def test_arxiv_version_suffix_is_stripped():
    """ar5iv 404s on some versioned ids that resolve fine unversioned."""
    from fetchpdf.retrieval.sources import arxiv

    http = FakeHttp(routes={"//arxiv.org/html/": FakeResponse(HTML_WITH_TABLE)})
    arxiv.fetch_latexml_html(IdentifierSet(arxiv_id="2101.00001v3"), _ctx(http))

    assert all(url.endswith("2101.00001") for url, _ in http.requests)


def test_validator_crash_demotes_rather_than_killing_the_batch(tmp_path, monkeypatch):
    """A bug in our own validator must not escape the record.

    Regression: validate_t2 raised TypeError on any HTML containing a comment.
    Unguarded, that propagated out of the record, out of download_one, and
    killed the whole run at future.result() -- so one malformed page could cost
    thousands of completed records.
    """
    import fetchpdf.retrieval.engine as engine

    def exploding_validator(*a, **kw):
        raise TypeError("simulated validator bug")

    monkeypatch.setattr(engine, "validate_t2", exploding_validator)

    def html_source(ids, ctx):
        return Artifact(content=HTML_WITH_TABLE, tier=Tier.T2_HTML,
                        source="html", url="https://h", http_status=200)

    def pdf_source(ids, ctx):
        return Artifact(content=text_pdf(), tier=Tier.T5_PDF,
                        source="pdf", url="https://p", http_status=200)

    result = run_engine(
        tmp_path,
        {Tier.T2_HTML: [("html", html_source)], Tier.T5_PDF: [("pdf", pdf_source)]},
        want_provenance=True,
    )

    # The record survives and descends; the crash is recorded, not swallowed.
    assert result.path.endswith(".pdf")
    assert any("validation raised: TypeError" in a.outcome
               for a in result.provenance.attempts)


# --------------------------------------------------------------------------
# 13. --get-xml-or-html: collect a structured copy AND the PDF
# --------------------------------------------------------------------------


def _xml_src(ids, ctx):
    return Artifact(content=VALID_JATS, tier=Tier.T1_XML, source="xml",
                    url="https://x", http_status=200)


def _pdf_src(ids, ctx):
    return Artifact(content=text_pdf(), tier=Tier.T5_PDF,
                    source="pdf", url="https://p", http_status=200)


def _both(xml=_xml_src, pdf=_pdf_src):
    return {Tier.T1_XML: [("xml", xml)], Tier.T5_PDF: [("pdf", pdf)]}


def test_collects_both_structured_and_pdf(tmp_path):
    """The point of the flag: a T1 hit must NOT end the walk while the PDF is open."""
    result = run_engine(tmp_path, _both(), get_xml_or_html=True)

    assert (tmp_path / "rec.xml").exists()
    assert (tmp_path / "rec.pdf").exists()
    assert set(os.path.basename(p) for p in result.paths) == {"rec.xml", "rec.pdf"}
    assert os.path.basename(result.structured_path) == "rec.xml"
    assert os.path.basename(result.pdf_path) == "rec.pdf"
    # .path stays the BEST one: batch counting and the format tally read it.
    assert result.path.endswith(".xml")
    assert result.summary == "structured+pdf"


def test_an_arxiv_record_keeps_its_pdf(tmp_path):
    """The flag promised both and delivered one, for a whole class of record.

    An arXiv PDF prints `arXiv:2605.04265v1` and never its 10.48550 DOI, and
    that DOI lives at DataCite, so Crossref -- where the identity check reads
    titles and page ranges -- has no record of it. Nothing was left to check the
    file against, the verdict was NO_REFERENCE, and the engine reads any
    non-VERIFIED verdict as a refusal: `--get-xml-or-html
    10.48550/arXiv.2605.04265` fetched the right PDF and threw it away.
    """
    def arxiv_pdf(ids, ctx):
        return Artifact(
            content=text_pdf(["arXiv:2605.04265v1  [q-bio.BM]  6 May 2026"]
                             + ["Full text of the trial report."] * 250),
            tier=Tier.T5_PDF, source="arxiv", url="https://arxiv.org/pdf/2605.04265",
            http_status=200,
        )

    # No arxiv_id and no memo: exactly what resolution has for a bare arXiv DOI
    # off the command line, so the id has to come from the DOI string itself.
    ids = IdentifierSet(doi="10.48550/arXiv.2605.04265")
    result = run_engine(tmp_path, _both(pdf=arxiv_pdf), ids=ids,
                        get_xml_or_html=True, want_provenance=True)

    assert (tmp_path / "rec.pdf").exists()
    assert result.summary == "structured+pdf"
    attempt = next(a for a in result.provenance.attempts if a.tier_attempted == "T5_PDF")
    assert attempt.accepted, attempt.outcome


def test_default_mode_still_stops_at_the_first_hit(tmp_path):
    """Without the flag, the PDF source must never be reached."""
    called = []

    def pdf(ids, ctx):
        called.append("pdf")
        return _pdf_src(ids, ctx)

    result = run_engine(tmp_path, _both(pdf=pdf))
    assert not called
    assert result.paths == [result.path]
    assert not (tmp_path / "rec.pdf").exists()


def test_pdf_only_record_is_still_a_success(tmp_path):
    result = run_engine(tmp_path, _both(xml=lambda i, c: None), get_xml_or_html=True)
    assert result.path.endswith(".pdf")
    assert result.structured_path is None
    assert "structured" in result.reason
    assert result.summary == "pdf (structured: none)"


def test_structured_only_record_is_still_a_success(tmp_path):
    result = run_engine(tmp_path, _both(pdf=lambda i, c: None), get_xml_or_html=True)
    assert result.path.endswith(".xml")
    assert result.pdf_path is None
    assert "pdf" in result.reason


def test_backfills_structured_without_refetching_the_pdf(tmp_path):
    """The main near-term use: a directory of PDFs gains its structured halves."""
    (tmp_path / "rec.pdf").write_bytes(b"%PDF-1.4 existing" + b"x" * 3000)
    before = (tmp_path / "rec.pdf").stat().st_mtime_ns
    pdf_calls = []

    def pdf(ids, ctx):
        pdf_calls.append(1)
        return _pdf_src(ids, ctx)

    result = run_engine(tmp_path, _both(pdf=pdf), get_xml_or_html=True)

    assert not pdf_calls, "re-fetched a PDF that was already on disk"
    assert (tmp_path / "rec.xml").exists()
    assert (tmp_path / "rec.pdf").stat().st_mtime_ns == before
    assert (tmp_path / "rec.pdf").read_bytes().startswith(b"%PDF-1.4 existing")
    assert result.summary == "structured+pdf"


def test_backfills_pdf_without_refetching_structured(tmp_path):
    (tmp_path / "rec.xml").write_bytes(VALID_JATS)
    xml_calls = []

    def xml(ids, ctx):
        xml_calls.append(1)
        return _xml_src(ids, ctx)

    run_engine(tmp_path, _both(xml=xml), get_xml_or_html=True)
    assert not xml_calls
    assert (tmp_path / "rec.pdf").exists()


def test_both_present_fetches_nothing(tmp_path):
    (tmp_path / "rec.xml").write_bytes(VALID_JATS)
    (tmp_path / "rec.pdf").write_bytes(b"%PDF-1.4" + b"x" * 2000)

    def boom(ids, ctx):
        raise AssertionError("fetched despite both goals already satisfied")

    result = run_engine(tmp_path, _both(xml=boom, pdf=boom), get_xml_or_html=True)
    assert result.reason == "already exists"
    assert len(result.paths) == 2


def test_second_structured_artifact_is_demoted_not_written(tmp_path):
    """Goal already filled -> the next XML source must not overwrite it."""
    tier_map = {
        Tier.T1_XML: [("xml_a", _xml_src), ("xml_b", _xml_src)],
        Tier.T5_PDF: [("pdf", _pdf_src)],
    }
    result = run_engine(tmp_path, tier_map, get_xml_or_html=True, want_provenance=True)

    accepted = [a.source for a in result.provenance.attempts if a.accepted]
    assert accepted == ["xml_a", "pdf"]
    assert list(tmp_path.glob("*.xml")) == [tmp_path / "rec.xml"]


def test_tiers_filling_no_goal_are_skipped(tmp_path):
    """LaTeX, supplements and landing pages fill neither slot, so they are not tried."""
    touched = []

    def tracker(name):
        def fn(ids, ctx):
            touched.append(name)
            return None
        return fn

    tier_map = {
        Tier.T1_XML: [("xml", _xml_src)],
        Tier.T3_SOURCE: [("latex", tracker("latex"))],
        Tier.T4_SUPPLEMENT: [("suppl", tracker("suppl"))],
        Tier.T5_PDF: [("pdf", _pdf_src)],
    }
    run_engine(tmp_path, tier_map, get_xml_or_html=True)
    assert touched == [], f"wasted requests on {touched}"


def test_provenance_records_both_artifacts(tmp_path):
    run_engine(tmp_path, _both(), get_xml_or_html=True, want_provenance=True)
    sidecar = json.loads((tmp_path / "rec.provenance.json").read_text())

    assert sidecar["schema_version"] == 2
    assert len(sidecar["artifacts"]) == 2
    assert [a["tier"] for a in sidecar["artifacts"]] == ["T1_XML", "T5_PDF"]
    # The singular key still points at the best one, for single-artifact readers.
    assert sidecar["artifact"]["tier"] == "T1_XML"
    # One sidecar per record, not one per artifact.
    assert len(list(tmp_path.glob("*.provenance.json"))) == 1


# --------------------------------------------------------------------------
# 14. arXiv id harvesting -- what makes the arXiv tiers reachable at all
# --------------------------------------------------------------------------


@pytest.mark.parametrize("value,expected", [
    ("https://arxiv.org/pdf/1602.03837", "1602.03837"),
    ("https://arxiv.org/abs/2401.00001v3", "2401.00001"),
    ("https://arxiv.org/pdf/1602.03837v2.pdf", "1602.03837"),
    ("http://arxiv.org/abs/hep-th/9901001", "hep-th/9901001"),
    ('{"oa_locations":[{"url":"https://arxiv.org/pdf/1602.03837"}]}', "1602.03837"),
    ("https://doi.org/10.1038/nature12373", None),
    ("", None),
    (None, None),
])
def test_arxiv_id_harvested_from_a_url(value, expected):
    """T2 LaTeXML HTML and T3 LaTeX both require arxiv_id, and it used to come only
    from a 10.48550 DOI or Semantic Scholar -- so an arXiv paper published under a
    publisher DOI never reached either route."""
    from fetchpdf.retrieval.resolve import arxiv_id_in

    assert arxiv_id_in(value) == expected


def test_unpaywall_locations_yield_an_arxiv_id():
    """Verified live: 10.1103/PhysRevLett.116.061102 has an arXiv location."""
    from fetchpdf.retrieval.resolve import BatchResolver

    payload = json.dumps({
        "best_oa_location": {"license": "cc-by"},
        "oa_locations": [
            {"url": "https://link.aps.org/pdf/10.1103/PhysRevLett.116.061102"},
            {"url": "https://arxiv.org/pdf/1602.03837"},
        ],
    }).encode()

    http = FakeHttp(routes={"api.unpaywall.org": FakeResponse(payload)})
    resolver = BatchResolver(http, FakeCache(), load_ladder(), verbose=False)
    ids = IdentifierSet(doi="10.1103/PhysRevLett.116.061102")

    resolver.unpaywall(ids)
    assert ids.arxiv_id == "1602.03837"


def test_unpaywall_is_fetched_once_and_shared():
    """The resolver and the T2 source read the same record; only one pays for it."""
    from fetchpdf.retrieval.resolve import BatchResolver

    http = FakeHttp(routes={"api.unpaywall.org": FakeResponse(b'{"oa_locations":[]}')})
    resolver = BatchResolver(http, FakeCache(), load_ladder(), verbose=False)
    ids = IdentifierSet(doi="10.1/x")

    resolver.unpaywall(ids)
    resolver.unpaywall(ids)
    resolver.unpaywall(ids)
    assert sum("unpaywall" in url for url, _ in http.requests) == 1


def test_worker_defers_to_engine_for_goal_aware_flags():
    """Regression: the worker's skip pre-empted the engine's per-goal logic.

    download_one checks "does any artifact exist?" before calling the engine. Under
    --get-xml-or-html that made a directory of PDFs report every record as already
    present and gain no XML at all -- a silent no-op that looked like a clean run.
    Caught by an integration run, not by unit tests, because those call
    retrieve_tiered directly and never go through the worker.
    """
    import importlib

    fpd = importlib.import_module("fetchpdf.fetchpdf")
    defers = fpd.defers_existing_to_engine

    # The two goal-aware flags must defer.
    assert defers(tiered=True, upgrade_existing=False, get_xml_or_html=True)
    assert defers(tiered=True, upgrade_existing=True, get_xml_or_html=False)
    assert defers(tiered=True, upgrade_existing=True, get_xml_or_html=True)

    # Plain --prioritize-xml and the default path keep the cheap skip.
    assert not defers(tiered=True, upgrade_existing=False, get_xml_or_html=False)
    assert not defers(tiered=False, upgrade_existing=False, get_xml_or_html=False)
    # A flag can never take effect outside the tiered path.
    assert not defers(tiered=False, upgrade_existing=True, get_xml_or_html=True)


# --------------------------------------------------------------------------
# 15. Markdown conversion: prose as Markdown, tables as canonical HTML
# --------------------------------------------------------------------------


JATS_DOC = b"""<article>
<front><article-meta><title-group><article-title>Cerebrolysin in acute stroke</article-title>
</title-group></article-meta></front>
<body>
<sec><title>Methods</title>
<p>Patients were randomised<sup>a</sup> to two arms, see <xref>1</xref>.</p>
<table-wrap><label>Table 1</label><caption><p>Primary outcome by arm</p></caption>
<table><thead>
 <tr><th rowspan="2">Outcome</th><th colspan="2">Cerebrolysin</th><th colspan="2">Placebo</th></tr>
 <tr><th>n</th><th>mean (SD)</th><th>n</th><th>mean (SD)</th></tr>
</thead><tbody>
 <tr><td>NIHSS at 90d</td><td>124</td><td>4.2 (2.1)</td><td>119</td><td>6.8 (2.4)</td></tr>
</tbody></table>
<table-wrap-foot><fn><p>a: mean (SD) unless stated; n = per-arm denominator</p></fn></table-wrap-foot>
</table-wrap>
</sec>
<sec><title>Results</title><p>No difference was observed.</p>
<fig><label>Figure 1</label><caption><p>Kaplan-Meier curve</p></caption>
<graphic xlink:href="fig1.jpg" xmlns:xlink="http://www.w3.org/1999/xlink"/></fig>
</sec>
</body></article>"""


def _md():
    from fetchpdf.retrieval.to_markdown import jats_to_markdown
    return jats_to_markdown(JATS_DOC)


def test_markdown_keeps_tables_as_html_with_spans():
    """The whole reason this converter does not emit Markdown tables."""
    c = _md()
    assert 'colspan="2"' in c.markdown
    assert 'rowspan="2"' in c.markdown
    assert "<table>" in c.markdown
    assert c.n_tables == 1


def test_markdown_never_emits_a_pipe_table():
    """A pipe table would silently drop the spans above it."""
    c = _md()
    for line in c.markdown.splitlines():
        stripped = line.strip()
        # A Markdown table row starts and ends with '|'; HTML rows never do.
        assert not (stripped.startswith("|") and stripped.endswith("|")), line
        assert "---|" not in stripped


def test_prose_becomes_markdown_headings():
    c = _md()
    assert "# Cerebrolysin in acute stroke" in c.markdown
    assert "## Methods" in c.markdown
    assert "## Results" in c.markdown


def test_document_order_is_preserved():
    """A table lifted out of position loses the sentence that gives it units."""
    c = _md()
    md = c.markdown
    assert md.index("## Methods") < md.index("<table>") < md.index("## Results")


def test_table_footnote_travels_with_its_table():
    c = _md()
    md = c.markdown
    assert "mean (SD) unless stated" in md
    # Between the table and the next heading, i.e. still attached to it.
    assert md.index("<table>") < md.index("mean (SD) unless stated") < md.index("## Results")


def test_superscript_marker_survives_but_citations_are_not_double_bracketed():
    c = _md()
    assert "randomised[a]" in c.markdown       # footnote marker, bracketed
    assert "[[1]]" not in c.markdown           # JATS supplies its own brackets


def test_figures_are_flagged_not_silently_dropped():
    """JATS references images and never contains them.

    A record whose key outcome sits in a forest plot must look incomplete rather
    than complete.
    """
    c = _md()
    assert c.n_figures == 1
    assert "image not included" in c.markdown
    assert "fig1.jpg" in c.markdown


def test_image_only_table_is_reported_as_unreadable():
    from fetchpdf.retrieval.to_markdown import jats_to_markdown

    doc = (b"<article><body><sec><table-wrap><label>Table 1</label>"
           b'<graphic xlink:href="t1.jpg" xmlns:xlink="http://www.w3.org/1999/xlink"/>'
           b"</table-wrap></sec></body></article>")
    c = jats_to_markdown(doc)
    assert c.n_tables == 0 and c.n_tables_empty == 1
    assert "not machine-readable" in c.markdown


def test_front_matter_declares_the_table_format():
    from fetchpdf.retrieval.to_markdown import front_matter

    header = front_matter("/o/10.1--x.xml", _md())
    assert "table_format: canonical-html" in header
    assert "tables: 1" in header
    assert "figures_referenced_not_included: 1" in header
    assert "colspan" in header  # the note telling a model the spans are authoritative


def test_no_body_is_a_reported_failure_not_an_empty_file(tmp_path):
    from fetchpdf.retrieval.to_markdown import jats_to_markdown, write_markdown

    stub = b"<pmc-articleset><article><front/></article></pmc-articleset>"
    c = jats_to_markdown(stub)
    assert not c.ok
    assert any("no <body>" in f for f in c.failures)

    artifact = tmp_path / "rec.xml"
    artifact.write_bytes(stub)
    assert write_markdown(str(artifact)) is None
    assert not (tmp_path / "rec_from_xml.md").exists()


def test_no_op_spans_are_dropped_but_real_ones_kept():
    """colspan="1" says nothing and costs tokens; MDPI writes it on every cell.

    Measured on a real paper: dropping them took table tokens from 440 to 189,
    a 57% cut with no information lost. A table of all-1 spans also reads as
    though spans were considered and found absent, which is a different claim
    from the publisher simply being verbose.
    """
    from fetchpdf.retrieval.chunk import chunks_from_jats

    doc = (b'<article><body><sec><table-wrap><table><tr>'
           b'<td colspan="1" rowspan="1">Drug</td>'
           b'<td colspan="1" rowspan="3">Cholinesterase inhibition</td>'
           b'<td colspan="2" rowspan="1">Outcome</td>'
           b'</tr></table></table-wrap></sec></body></article>')
    html = chunks_from_jats(doc, "t")[0].table_html

    assert 'rowspan="3"' in html
    assert 'colspan="2"' in html
    assert 'colspan="1"' not in html
    assert 'rowspan="1"' not in html


def test_table_cell_citations_are_not_double_bracketed():
    """<xref> inside a cell had ours added on top of the source's own brackets."""
    from fetchpdf.retrieval.chunk import chunks_from_jats

    doc = (b'<article><body><sec><table-wrap><table><tr>'
           b'<td>Rivastigmine[<xref ref-type="bibr">351</xref>]</td>'
           b'<td>4.2<sup>a</sup></td>'
           b'</tr></table></table-wrap></sec></body></article>')
    html = chunks_from_jats(doc, "t")[0].table_html

    assert "[351]" in html and "[[351]]" not in html
    assert "4.2[a]" in html          # <sup> IS bracketed: it resolves a footnote


def test_markdown_filename_records_its_source():
    """JATS and scraped HTML do not deserve equal trust, and a consumer that globs
    a directory reads only the filename."""
    from fetchpdf.retrieval.to_markdown import markdown_path_for, record_stem_for

    assert markdown_path_for("/o/10.1--x.xml").endswith("10.1--x_from_xml.md")
    assert markdown_path_for("/o/10.1--x.fulltext.html").endswith("10.1--x_from_html.md")
    # Both resolve to one record, so a paper with both is converted once.
    assert record_stem_for("/o/10.1--x.xml") == record_stem_for("/o/10.1--x.fulltext.html")


def test_one_markdown_per_record_even_with_two_sources(tmp_path):
    from fetchpdf.retrieval.to_markdown import convert_directory

    (tmp_path / "rec.xml").write_bytes(JATS_DOC)
    (tmp_path / "rec.fulltext.html").write_bytes(HTML_WITH_TABLE)
    summary = convert_directory(str(tmp_path))

    assert summary["converted"] == 1 and summary["skipped"] == 1
    assert (tmp_path / "rec_from_xml.md").exists()
    assert not (tmp_path / "rec_from_html.md").exists()


# --------------------------------------------------------------------------
# 12. Elsevier full-text XML: `ce:` prose and CALS tables
# --------------------------------------------------------------------------


def test_jats_conversion_is_byte_identical_to_its_golden_rendition():
    """Pins JATS output while the walker grows an Elsevier vocabulary.

    The golden file is DERIVED, not captured: it is the converter's own output
    for `epmc_fulltext_valid.xml`, updated 2026-09-07 to include screening metadata
    and non-bibliographic back matter. It is regenerated only when a change to JATS output is
    intended -- any other difference is a regression in the shared walker.
    """
    from fetchpdf.retrieval.to_markdown import jats_to_markdown

    c = jats_to_markdown(fixture("epmc_fulltext_valid.xml"))
    assert c.n_tables == 3
    assert c.n_figures == 2
    assert c.failures == []
    assert c.markdown == fixture("epmc_fulltext_valid_from_xml.md").decode("utf-8")


# Namespaced exactly like the real `full-text-retrieval-response` documents:
# floats outside the body, a CALS table redeclaring the default namespace, and
# <entry> back in the `ce:` namespace inside it.
ELSEVIER_DOC = b"""<full-text-retrieval-response xmlns="http://www.elsevier.com/xml/svapi/article/dtd" xmlns:ce="http://www.elsevier.com/xml/common/dtd" xmlns:ja="http://www.elsevier.com/xml/ja/dtd" xmlns:tb="http://www.elsevier.com/xml/common/table/dtd" xmlns:cals="http://www.elsevier.com/xml/common/cals/dtd" xmlns:mml="http://www.w3.org/1998/Math/MathML" xmlns:xlink="http://www.w3.org/1999/xlink" xmlns:xocs="http://www.elsevier.com/xml/xocs/dtd" xmlns:dc="http://purl.org/dc/elements/1.1/">
<coredata><dc:identifier>doi:10.1016/j.test.2018.04.007</dc:identifier>
<dc:title>The universal and automatic association between brightness and positivity </dc:title></coredata>
<originalText><xocs:doc><xocs:serial-item><ja:article>
<ja:item-info><ce:pii>S0001-6918(17)30229-9</ce:pii></ja:item-info>
<ce:floats>
  <ce:figure id="f0005"><ce:label>Fig. 1</ce:label>
    <ce:caption><ce:simple-para>Scatterplot of the correlation between explicit and implicit ratings.</ce:simple-para></ce:caption>
    <ce:link locator="gr1" xlink:href="pii:S0001691817302299/gr1"/></ce:figure>
  <ce:table xmlns="http://www.elsevier.com/xml/common/cals/dtd" id="t0005" frame="topbot">
    <ce:label>Table 1</ce:label>
    <ce:caption><ce:simple-para>Implicit association test scores by colour and block.</ce:simple-para></ce:caption>
    <ce:alt-text role="short">Table 1</ce:alt-text>
    <tgroup cols="7">
      <colspec colname="col1"/><colspec colname="col2"/><colspec colname="col3"/><colspec colname="col4"/>
      <colspec colname="col5"/><colspec colname="col6"/><colspec colname="col7"/>
      <thead>
        <row><entry xmlns="http://www.elsevier.com/xml/common/dtd" morerows="2" colname="col1">Block</entry>
             <entry xmlns="http://www.elsevier.com/xml/common/dtd" namest="col2" nameend="col5">Blue</entry>
             <entry xmlns="http://www.elsevier.com/xml/common/dtd" namest="col6" nameend="col7">Yellow</entry></row>
        <row><entry xmlns="http://www.elsevier.com/xml/common/dtd">n</entry>
             <entry xmlns="http://www.elsevier.com/xml/common/dtd">M</entry>
             <entry xmlns="http://www.elsevier.com/xml/common/dtd">SD</entry>
             <entry xmlns="http://www.elsevier.com/xml/common/dtd">d</entry>
             <entry xmlns="http://www.elsevier.com/xml/common/dtd">n</entry>
             <entry xmlns="http://www.elsevier.com/xml/common/dtd">M</entry></row>
        <row><entry xmlns="http://www.elsevier.com/xml/common/dtd">(a)</entry>
             <entry xmlns="http://www.elsevier.com/xml/common/dtd">(b)</entry>
             <entry xmlns="http://www.elsevier.com/xml/common/dtd">(c)</entry>
             <entry xmlns="http://www.elsevier.com/xml/common/dtd">(d)</entry>
             <entry xmlns="http://www.elsevier.com/xml/common/dtd">(e)</entry>
             <entry xmlns="http://www.elsevier.com/xml/common/dtd">(f)</entry></row>
      </thead>
      <tbody>
        <row><entry xmlns="http://www.elsevier.com/xml/common/dtd" colname="col1" role="rowhead">Practice</entry>
             <entry xmlns="http://www.elsevier.com/xml/common/dtd" colname="col2">20</entry>
             <entry xmlns="http://www.elsevier.com/xml/common/dtd" colname="col3">12.1<cross-ref refid="tf0005"><sup loc="post">a</sup></cross-ref></entry>
             <entry xmlns="http://www.elsevier.com/xml/common/dtd" colname="col4">3.2</entry>
             <entry xmlns="http://www.elsevier.com/xml/common/dtd" colname="col5">0.41</entry>
             <entry xmlns="http://www.elsevier.com/xml/common/dtd" colname="col6">20</entry>
             <entry xmlns="http://www.elsevier.com/xml/common/dtd" colname="col7">11.8</entry></row>
        <row><entry xmlns="http://www.elsevier.com/xml/common/dtd" colname="col1" role="rowhead">Test</entry>
             <entry xmlns="http://www.elsevier.com/xml/common/dtd" colname="col3">14.0</entry>
             <entry xmlns="http://www.elsevier.com/xml/common/dtd" colname="col4">2.9</entry></row>
      </tbody>
    </tgroup>
    <ce:table-footnote id="tf0005"><ce:label>a</ce:label>
      <ce:note-para>Mean of the two practice blocks.</ce:note-para></ce:table-footnote>
    <ce:legend><ce:simple-para>Note: numbers in brackets indicate counterbalanced block order.</ce:simple-para></ce:legend>
  </ce:table>
  <ce:figure id="f0010"><ce:label>Fig. 2</ce:label>
    <ce:caption><ce:simple-para>Reaction times by block.</ce:simple-para></ce:caption>
    <ce:link locator="gr2" xlink:href="pii:S0001691817302299/gr2"/></ce:figure>
</ce:floats>
<ce:head><ce:title>The universal and automatic association between brightness and positivity</ce:title>
  <ce:abstract><ce:abstract-sec><ce:simple-para>Not rendered; parity with JATS.</ce:simple-para></ce:abstract-sec></ce:abstract></ce:head>
<body>
<ce:sections>
  <ce:section id="s0005"><ce:label>1</ce:label><ce:section-title>Introduction</ce:section-title>
    <ce:para>The notion that brightness is positive and darkness is negative can be traced back to mythical time. As the art historian <ce:cross-ref refid="bb0110">Gombrich (1963)</ce:cross-ref> mentions, black rather than white was the sign agreed upon for failure, and the correlation makes sense in terms of expressiveness.</ce:para>
    <ce:para>Historically there has been great interest in studying the aesthetic effects of colour in art as well as in psychology (<ce:cross-ref refid="bb0035">Bullough, 1907</ce:cross-ref>; <ce:cross-ref refid="bb0055">De Camp, 1917</ce:cross-ref>), and the <ce:italic>effect</ce:italic> of a colour is treated as a property of the colour itself rather than of the observer.</ce:para>
  </ce:section>
  <ce:section id="s0010"><ce:label>2</ce:label><ce:section-title>Method</ce:section-title>
    <ce:section id="s0015"><ce:label>2.1</ce:label><ce:section-title>Participants</ce:section-title>
      <ce:para>Sixty-four undergraduate students took part in exchange for course credit. After completing the task participants reported demographic information, which concluded the experiment.<ce:cross-ref refid="fn0005"><ce:sup loc="post">1</ce:sup></ce:cross-ref><ce:footnote id="fn0005"><ce:label>1</ce:label><ce:note-para>Participants also completed an explicit rating task, but due to logging problems that data was not stored correctly.</ce:note-para></ce:footnote> The block order of the implicit association test was counterbalanced across participants, as designated in <ce:cross-ref refid="t0005">Table 1</ce:cross-ref><ce:float-anchor refid="t0005"/>. The test is widely used and has good reliability compared to other implicit measures (<ce:cross-ref refid="bb0065">Fazio &amp; Olson, 2003</ce:cross-ref>).</ce:para>
      <ce:para>The procedure had three requirements:<ce:list><ce:list-item><ce:label>(1)</ce:label><ce:para>Participants completed every block in a single session.</ce:para></ce:list-item><ce:list-item><ce:label>\xe2\x80\xa2</ce:label><ce:para>Reaction times below 300 ms were discarded before analysis.</ce:para></ce:list-item></ce:list></ce:para>
      <ce:para>The effect size was computed as<ce:display><ce:formula id="fo0005"><mml:math altimg="si1.svg"><mml:mi>d</mml:mi><mml:mo>=</mml:mo><mml:mn>0.42</mml:mn></mml:math></ce:formula></ce:display>for each participant, following the standard scoring algorithm described in the literature.</ce:para>
    </ce:section>
  </ce:section>
  <ce:section id="s0020"><ce:label>3</ce:label><ce:section-title>Results</ce:section-title>
    <ce:para>The correlation between the explicit and the implicit measure is shown in <ce:cross-ref refid="f0005">Fig. 1</ce:cross-ref><ce:float-anchor refid="f0005"/>, and it was positive and significant across all counterbalancing orders.</ce:para>
  </ce:section>
</ce:sections>
<ce:acknowledgment><ce:section-title>Acknowledgments</ce:section-title>
  <ce:para>We thank all the participants and volunteers who helped deliver the online questionnaires.</ce:para></ce:acknowledgment>
</body>
<tail><ce:bibliography><ce:section-title>References</ce:section-title></ce:bibliography></tail>
</ja:article></xocs:serial-item></xocs:doc></originalText></full-text-retrieval-response>"""


def _elsevier_md():
    from fetchpdf.retrieval.to_markdown import jats_to_markdown
    return jats_to_markdown(ELSEVIER_DOC)


def _prose_lines(markdown):
    """Body prose only: no headings, tables, placeholders, list items or formulas."""
    return [
        line for line in markdown.splitlines()
        if line.strip() and not line.lstrip().startswith(("#", "<", ">", "-", "$$", "**", "*Table"))
    ]


def test_elsevier_prose_between_citations_stays_on_one_line():
    """The husk: recursing into <ce:para> as a wrapper kept only the citations."""
    md = _elsevier_md().markdown
    assert "As the art historian Gombrich (1963) mentions, black rather than white" in md
    assert "in psychology (Bullough, 1907; De Camp, 1917), and the effect of a colour" in md


def test_elsevier_section_titles_become_headings_and_numbers_are_dropped():
    md = _elsevier_md().markdown
    for heading in ("## Introduction", "## Method", "### Participants", "## Results", "## Acknowledgments"):
        assert heading in md
    assert "## 1 Introduction" not in md
    assert not any(line.strip() in ("1", "2", "2.1", "3") for line in md.splitlines())


def test_elsevier_title_comes_from_dublin_core():
    md = _elsevier_md().markdown
    assert md.startswith("# The universal and automatic association between brightness and positivity\n")


def test_elsevier_table_is_emitted_at_its_anchor():
    """The float lives outside the body; the anchor says where it belongs."""
    from fetchpdf.retrieval.to_markdown import front_matter

    c = _elsevier_md()
    md = c.markdown
    assert c.n_tables == 1
    assert md.index("### Participants") < md.index("as designated in Table 1") < md.index("<table>") < md.index("## Results")
    assert "tables: 1" in front_matter("/o/10.1016--x.xml", c)


def test_elsevier_table_caption_and_footnotes_travel_with_it():
    md = _elsevier_md().markdown
    assert "**Table 1.** Implicit association test scores by colour and block" in md
    table_at, next_heading = md.index("<table>"), md.index("## Results")
    assert table_at < md.index("Mean of the two practice blocks") < next_heading
    assert table_at < md.index("counterbalanced block order") < next_heading


def test_elsevier_figure_is_a_placeholder_naming_its_locator():
    c = _elsevier_md()
    md = c.markdown
    assert "**[Fig. 1 — image not included]** Scatterplot of the correlation" in md
    assert "`gr1`" in md
    assert md.index("shown in Fig. 1") < md.index("gr1") < md.index("## Acknowledgments")


def test_elsevier_unanchored_float_is_still_emitted():
    """Fig. 2 has no anchor in the body; it is appended rather than lost."""
    c = _elsevier_md()
    md = c.markdown
    assert c.n_figures == 2
    assert "`gr2`" in md
    assert md.index("gr2") > md.index("## Acknowledgments")


def test_elsevier_list_labels_are_kept_and_bullets_dropped():
    md = _elsevier_md().markdown
    assert "- (1) Participants completed every block in a single session." in md
    assert "- Reaction times below 300 ms were discarded before analysis." in md
    assert "•" not in md


def test_elsevier_footnote_body_is_not_spliced_into_the_sentence():
    md = _elsevier_md().markdown
    assert "which concluded the experiment.[1] The block order of the implicit association test" in md
    assert "> **[footnote 1]** Participants also completed an explicit rating task" in md
    assert "$$ d = 0.42 $$" in md


def test_elsevier_median_prose_line_is_paragraph_length():
    """The husk measured a median of 11 characters per prose line (2026-09-02)."""
    import statistics

    lines = _prose_lines(_elsevier_md().markdown)
    assert lines
    assert statistics.median(len(line) for line in lines) >= 60


def _elsevier_table_html():
    from fetchpdf.retrieval.chunk import chunks_from_jats
    return chunks_from_jats(ELSEVIER_DOC, "elsevier_xml")[0].table_html


def test_cals_named_spans_become_colspan_and_rowspan():
    """namest/nameend and morerows are the CALS spellings of the spans Markdown
    cannot express; they must arrive as colspan/rowspan or the header shifts."""
    html = _elsevier_table_html()
    assert '<tr><th rowspan="3">Block</th><th colspan="4">Blue</th><th colspan="2">Yellow</th></tr>' in html
    assert "<td>" in html
    assert 'colspan="1"' not in html and 'rowspan="1"' not in html


def test_cals_positional_entries_skip_rowspan_held_columns():
    """Six positional header entries under a three-row "Block" cell start in
    column 2, not column 1 -- otherwise every value shifts one column left."""
    html = _elsevier_table_html()
    assert "<tr><th>n</th><th>M</th><th>SD</th><th>d</th><th>n</th><th>M</th></tr>" in html


def test_cals_omitted_cells_become_empty_cells():
    html = _elsevier_table_html()
    assert "<tr><td>Test</td><td></td><td>14.0</td><td>2.9</td></tr>" in html


def test_cals_footnote_markers_survive_as_brackets():
    assert "12.1[a]" in _elsevier_table_html()


def test_cals_table_without_colspec_still_renders_and_reports_the_failure():
    from fetchpdf.retrieval.chunk import chunks_from_jats

    doc = (b'<article xmlns:ce="http://www.elsevier.com/xml/common/dtd"><body>'
           b'<ce:table><ce:label>Table 2</ce:label><tgroup cols="3"><thead>'
           b'<row><entry namest="col1" nameend="col2">Arm</entry><entry>n</entry></row></thead>'
           b'<tbody><row><entry>Drug</entry><entry>Placebo</entry><entry>12</entry></row></tbody>'
           b'</tgroup></ce:table></body></article>')
    chunk = chunks_from_jats(doc, "t")[0]
    assert chunk.table_html == (
        "<table><tr><th>Arm</th><th>n</th></tr>"
        "<tr><td>Drug</td><td>Placebo</td><td>12</td></tr></table>"
    )
    assert any("no colspec" in f for f in chunk.normalization_failures)


def test_cals_two_tgroups_become_one_table():
    from fetchpdf.retrieval.chunk import chunks_from_jats

    doc = (b'<article xmlns:ce="http://www.elsevier.com/xml/common/dtd"><body><ce:table>'
           b'<tgroup cols="2"><colspec colname="c1"/><colspec colname="c2"/>'
           b'<tbody><row><entry colname="c1">Panel A</entry><entry colname="c2">1</entry></row></tbody></tgroup>'
           b'<tgroup cols="2"><colspec colname="c1"/><colspec colname="c2"/>'
           b'<tbody><row><entry colname="c1">Panel B</entry><entry colname="c2">2</entry></row></tbody></tgroup>'
           b'</ce:table></body></article>')
    chunks = chunks_from_jats(doc, "t")
    assert len(chunks) == 1
    assert chunks[0].table_html == (
        "<table><tr><td>Panel A</td><td>1</td></tr><tr><td>Panel B</td><td>2</td></tr></table>"
    )


def test_elsevier_tables_become_chunks_with_stable_ids():
    """A bare <ce:table> is its own wrapper: label, caption and footnotes included."""
    from fetchpdf.retrieval.chunk import chunks_from_jats

    chunks = chunks_from_jats(ELSEVIER_DOC, "elsevier_xml")
    assert [c.chunk_id for c in chunks] == ["elsevier_xml:T1_XML:t1"]
    chunk = chunks[0]
    assert chunk.label == "Table 1"
    assert chunk.caption == "Implicit association test scores by colour and block."
    assert any("Mean of the two practice blocks" in note for note in chunk.footnotes)
    assert any("counterbalanced block order" in note for note in chunk.footnotes)
    assert chunk.normalization_failures == []


def test_jats_table_wrap_table_is_chunked_once():
    """Collecting bare <table> too must not count the one inside a <table-wrap> again."""
    from fetchpdf.retrieval.chunk import chunks_from_jats

    assert len(chunks_from_jats(JATS_TABLE, "t")) == 1
    assert len(chunks_from_jats(JATS_DOC, "t")) == 1


def test_elsevier_table_inside_a_footnote_is_still_a_table():
    """One corpus file (2026-09-02) puts a display table inside a note-para;
    flattening it into the footnote line would lose every span."""
    from fetchpdf.retrieval.to_markdown import jats_to_markdown

    doc = (b'<article xmlns:ce="http://www.elsevier.com/xml/common/dtd"><body><ce:sections>'
           b'<ce:section><ce:section-title>Method</ce:section-title>'
           b'<ce:para>Scores were rescaled.<ce:cross-ref refid="fn1"><ce:sup>2</ce:sup></ce:cross-ref>'
           b'<ce:footnote id="fn1"><ce:label>2</ce:label><ce:note-para>Rescaling used the norms below.'
           b'<ce:display><ce:table id="t1"><ce:label>Table 1</ce:label><tgroup cols="2">'
           b'<colspec colname="c1"/><colspec colname="c2"/><tbody>'
           b'<row><entry colname="c1">Norm</entry><entry colname="c2">12</entry></row>'
           b'</tbody></tgroup></ce:table></ce:display></ce:note-para></ce:footnote> Then analysed.</ce:para>'
           b'</ce:section></ce:sections></body></article>')
    c = jats_to_markdown(doc)
    assert c.n_tables == 1
    assert "Scores were rescaled.[2] Then analysed." in c.markdown
    assert "> **[footnote 2]** Rescaling used the norms below.\n" in c.markdown
    assert c.markdown.index("[footnote 2]") < c.markdown.index("<table><tr><td>Norm</td><td>12</td></tr></table>")


def test_elsevier_rawtext_only_envelope_reports_no_body_instead_of_a_title_only_file():
    """Scanned-legacy Elsevier records ship `xocs:rawtext` and no body; the only
    <text> in them is a childless topic label, which is not a TEI <text>."""
    from fetchpdf.retrieval.to_markdown import jats_to_markdown

    doc = (b'<full-text-retrieval-response xmlns:ce="http://www.elsevier.com/xml/common/dtd" '
           b'xmlns:xocs="http://www.elsevier.com/xml/xocs/dtd" xmlns:dc="http://purl.org/dc/elements/1.1/">'
           b'<coredata><dc:title>Four anxiety measures</dc:title></coredata>'
           b'<originalText><xocs:doc><xocs:serial-item><converted-article><item-info><doctopics>'
           b'<doctopic><ce:text>Psychology</ce:text></doctopic></doctopics></item-info></converted-article>'
           b'</xocs:serial-item><xocs:rawtext>Scanned page text ...</xocs:rawtext></xocs:doc></originalText>'
           b'</full-text-retrieval-response>')
    c = jats_to_markdown(doc)
    assert not c.ok
    assert any("no <body>" in f for f in c.failures)


# --------------------------------------------------------------------------
# 16. Source misses are recorded, not silently dropped
# --------------------------------------------------------------------------


def test_source_returning_nothing_is_recorded(tmp_path):
    """A silent miss used to leave no trace in the trail or the audit record.

    Both T1 sources here fail; only one raises. Before, the quiet one left the
    tier looking as though it had never been walked -- the exact question a
    provenance sidecar exists to answer.
    """
    def quiet(ids, ctx):
        return None

    def loud(ids, ctx):
        raise RuntimeError("boom")

    result = run_engine(
        tmp_path,
        {Tier.T1_XML: [("quiet_one", quiet), ("loud_one", loud)]},
        want_provenance=True,
    )

    outcomes = {a.source: a.outcome for a in result.provenance.attempts}
    assert outcomes["quiet_one"] == "source returned no artifact"
    assert "boom" in outcomes["loud_one"]
    assert {a.tier_attempted for a in result.provenance.attempts if a.source == "quiet_one"} == {"T1_XML"}


# --------------------------------------------------------------------------
# 17. Ladder extensions: an optional pack adds rungs without ladder.json
# --------------------------------------------------------------------------


def test_a_registered_extension_adds_a_rung_after_its_anchor(monkeypatch):
    from fetchpdf.retrieval import tiers

    monkeypatch.setattr(tiers, "LADDER_EXTENSIONS", [])

    def extend(ladder):
        spec = tiers.SourceSpec("pack_xml", {"callable": "pack:pack_xml",
                                             "requires": ["pmcid"]})
        spec._fn = lambda ids, ctx: None
        ladder.sources["pack_xml"] = spec
        names = ladder.tier_sources[tiers.Tier.T1_XML]
        names.insert(names.index("pmc_efetch") + 1, "pack_xml")

    tiers.register_ladder_extension(extend)
    tiers.register_ladder_extension(extend)        # idempotent
    names = tiers.load_ladder().tier_sources[tiers.Tier.T1_XML]
    assert names.count("pack_xml") == 1
    assert names[names.index("pmc_efetch") + 1] == "pack_xml"


def test_a_plain_install_has_no_extensions():
    from fetchpdf.retrieval import tiers

    assert "pack_xml" not in tiers.load_ladder().sources


# --------------------------------------------------------------------------
# DataCite records in the tier walk
# --------------------------------------------------------------------------


_ZENODO_TITLE = "Longitudinal Study of Post-Infectious Syndromes in Adults"


def _zenodo_pdf():
    """A Zenodo-style PDF: it prints its title, never its DOI."""
    return Artifact(content=text_pdf([_ZENODO_TITLE] + ["Body text of the study."] * 250),
                    tier=Tier.T5_PDF, source="legacy_pdf_chain",
                    url="https://zenodo.org/x.pdf", http_status=200)


def test_t5_asks_datacite_when_resolution_has_no_title(monkeypatch):
    """Crossref and Unpaywall know no DataCite DOI, so resolution memoised no
    title, and the identity check refused the right Zenodo PDF as unverifiable
    -- the default chain, which asks DataCite, kept the same file."""
    from fetchpdf import fetchpdf as fpd
    from fetchpdf.retrieval.engine import _validate_for_tier

    asked = []
    monkeypatch.setattr(fpd, "_title_for",
                        lambda doi, verbose=False: asked.append(doi) or _ZENODO_TITLE)
    ids = IdentifierSet(doi="10.5281/zenodo.21990498")

    result = _validate_for_tier(_zenodo_pdf(), _ctx(FakeHttp()), ids)

    assert result.ok, result
    assert asked == ["10.5281/zenodo.21990498"]


def test_t5_registry_lookup_is_only_for_the_untitled_case(monkeypatch):
    """A record whose title resolution already holds never costs a lookup, and
    a registry that knows no title leaves the refusal as it was."""
    from fetchpdf import fetchpdf as fpd
    from fetchpdf.retrieval.engine import _validate_for_tier

    asked = []
    monkeypatch.setattr(fpd, "_title_for", lambda doi, verbose=False: asked.append(doi) or "")
    titled = IdentifierSet(doi="10.5281/zenodo.1")
    titled.memo["crossref"] = {"title": [_ZENODO_TITLE]}
    assert _validate_for_tier(_zenodo_pdf(), _ctx(FakeHttp()), titled).ok
    assert asked == []

    untitled = IdentifierSet(doi="10.5281/zenodo.2")
    assert not _validate_for_tier(_zenodo_pdf(), _ctx(FakeHttp()), untitled).ok
    assert asked == ["10.5281/zenodo.2"]


XHTML_ARTICLE = (
    b'<?xml version="1.0" encoding="UTF-8"?>\n'
    b'<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.0 Strict//EN" "x">\n'
    b'<html xmlns="http://www.w3.org/1999/xhtml"><body><article><sec>'
    + b"text " * 2000 + b"</sec></article></body></html>"
)

@pytest.mark.parametrize("content,tier", [
    (XHTML_ARTICLE, None),
    (b"<!-- generated -->\n<html><body><table><tr><td>1</td></tr></table></body></html>",
     Tier.T2_HTML),
    (b"\xef\xbb\xbf<!DOCTYPE html><html><body>x</body></html>", None),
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


def test_dx_doi_org_prefix_is_normalised():
    assert _normalise_doi("https://dx.doi.org/10.1/X") == "10.1/x"

def test_html_with_xml_encoding_declaration_parses():
    text = ('<?xml version="1.0" encoding="UTF-8"?>'
            '<html><body><p>hello</p></body></html>')
    assert _parse_html(text) is not None


def test_figures_in_a_jats_floats_group_are_rendered():
    xml = b"""<?xml version="1.0"?><article xmlns:xlink="http://www.w3.org/1999/xlink">
    <front><article-meta><title-group><article-title>T</article-title></title-group>
    </article-meta></front><body><sec><title>Results</title>
    <p>See <xref ref-type="fig" rid="F1">Fig. 1</xref>. """ + b"word " * 60 + b"""</p>
    </sec></body><back></back><floats-group><fig id="F1"><label>Fig. 1.</label>
    <caption><p>Neutrophils.</p></caption><graphic xlink:href="f0001.jpg"/></fig>
    </floats-group></article>"""
    conversion = jats_to_markdown(xml, "a.xml")
    assert conversion.n_figures == 1
    assert "Neutrophils" in conversion.markdown
