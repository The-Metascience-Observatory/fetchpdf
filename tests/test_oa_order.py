"""PMC's AWS bucket is asked before Europe PMC, and OpenAlex before Unpaywall."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import fetchpdf.fetchpdf as fpd

DOI = "10.1371/journal.pone.0000308"
PMCID = "PMC1817752"
S3 = "https://pmc-oa-opendata.s3.amazonaws.com"
EPMC = f"https://europepmc.org/articles/{PMCID}?pdf=render"


def _reply(status=200, payload=None, text=""):
    return SimpleNamespace(status_code=status, headers={}, text=text, content=text.encode(),
                           url="https://publisher.example/article",
                           json=lambda: payload or {})


def _listing(*versions):
    return "".join(f"<CommonPrefixes><Prefix>{PMCID}.{v}/</Prefix></CommonPrefixes>"
                   for v in versions)


@pytest.fixture
def net(monkeypatch, tmp_path):
    """The chain with every download recorded. `serves` is what succeeds."""
    state = SimpleNamespace(downloads=[], landings=[], serves=set(), listing=_listing(1),
                            pmcid=PMCID, openalex={}, unpaywall={},
                            pdf=str(tmp_path / "paper.pdf"), source=[None])

    def get(url, *a, **kw):
        if "idconv" in url:
            return _reply(payload={"records": [{"pmcid": state.pmcid}] if state.pmcid else []})
        if url.startswith(S3):
            return _reply(text=state.listing)
        if "api.openalex.org" in url:
            return _reply(payload=state.openalex)
        if "api.unpaywall.org" in url:
            return _reply(payload=state.unpaywall)
        return _reply(404)

    def download(url, save_path, doi, verbose=False, **kw):
        state.downloads.append(url)
        return url in state.serves

    monkeypatch.setattr(fpd.requests, "get", Mock(side_effect=get))
    monkeypatch.setattr(fpd, "_get_with_retries", Mock(side_effect=get))
    monkeypatch.setattr(fpd, "_crossref_raw_get", lambda *a, **kw: _reply(404))
    monkeypatch.setattr(fpd, "_download_and_accept", download)
    monkeypatch.setattr(fpd, "try_landing_page_pdf_fallback",
                        lambda doi, url, *a, **kw: state.landings.append(url) or False)
    monkeypatch.setattr(fpd, "doi_to_pmid", lambda *a, **kw: None)
    for name in ("try_escholarship_via_pubmed", "try_ia_scholar_fallback", "try_core_fallback",
                 "try_doaj_fallback", "try_datacite_fallback", "try_apa_supplemental_fallback",
                 "try_serpapi_scholar_fallback", "_try_institutional"):
        monkeypatch.setattr(fpd, name, lambda *a, **kw: False)
    state.run = lambda: fpd._fetch_pdf_chain(
        DOI, state.pdf, email="test@example.org", delay=0, allow_xml_fallback=False,
        _source_out=state.source)
    return state


def _oa(pdf=None, landing=None, version=None):
    return {"is_oa": True, "pdf_url": pdf, "landing_page_url": landing, "version": version,
            "source": {"type": "journal"}}


def test_s3_pdf_ends_the_search_before_europe_pmc(net):
    url = f"{S3}/{PMCID}.1/{PMCID}.1.pdf"
    net.serves = {url, EPMC}
    assert net.run() == net.pdf
    assert net.downloads == [url]
    assert net.source == ["pmc_s3"]


@pytest.mark.parametrize("listing", ["", _listing(1)])
def test_europe_pmc_is_asked_when_s3_has_no_pdf(net, listing):
    net.listing, net.serves = listing, {EPMC}
    assert net.run() == net.pdf
    assert net.source == ["pmc"]


def test_an_unreachable_bucket_does_not_stop_the_pmc_step(net, monkeypatch):
    real = fpd._get_with_retries

    def get(url, *a, **kw):
        if url.startswith(S3):
            raise fpd.requests.exceptions.ConnectionError("down")
        return real(url, *a, **kw)

    monkeypatch.setattr(fpd, "_get_with_retries", get)
    net.serves = {EPMC}
    assert net.run() == net.pdf
    assert net.source == ["pmc"]


def test_s3_tries_the_newest_version_first(net):
    net.listing = _listing(1, 10, 2)
    assert not fpd.try_pmc_s3_pdf(PMCID, net.pdf, DOI)
    assert net.downloads == [f"{S3}/{PMCID}.{v}/{PMCID}.{v}.pdf" for v in (10, 2, 1)]


def test_s3_ignores_a_malformed_pmcid(net):
    assert not fpd.try_pmc_s3_pdf(None, net.pdf, DOI)
    assert not fpd.try_pmc_s3_pdf("PPR123", net.pdf, DOI)
    assert net.downloads == []


def test_the_pmid_route_asks_s3_first(net):
    url = f"{S3}/{PMCID}.1/{PMCID}.1.pdf"
    net.serves = {url}
    assert fpd.try_pmid_direct_pdf_fallback("17375194", net.pdf)
    assert net.downloads == [url]


def test_openalex_wins_when_both_list_the_copy(net):
    net.pmcid, url = None, "https://repo.example/a.pdf"
    net.openalex = {"locations": [_oa(url)]}
    net.unpaywall = {"oa_locations": [{"url_for_pdf": url}]}
    net.serves = {url}
    assert net.run() == net.pdf
    assert net.source == ["openalex"]


def test_unpaywall_tries_only_what_openalex_did_not(net):
    net.pmcid = None
    shared, extra = "https://repo.example/a.pdf", "https://repo.example/b.pdf"
    page = "https://publisher.example/a"
    net.openalex = {"locations": [_oa(shared, page)]}
    net.unpaywall = {"oa_locations": [{"url_for_pdf": shared, "url": page},
                                      {"url_for_pdf": extra}]}
    net.serves = {extra}
    assert net.run() == net.pdf
    assert net.source == ["unpaywall"]
    assert net.downloads == [shared, extra]
    assert net.landings.count(page) == 1


def test_a_skipped_copy_does_not_use_up_the_cap(net):
    failed = [f"https://repo.example/{i}.pdf" for i in range(fpd._OA_DIRECT_MAX)]
    new = "https://repo.example/new.pdf"
    net.serves = {new}
    tried = {("direct", u) for u in failed}
    assert fpd._try_oa_location_urls(
        DOI, [(u, True) for u in failed + [new]], net.pdf, tried=tried)


def test_openalex_prefers_the_published_version():
    urls = fpd._collect_openalex_pdf_urls({"locations": [
        _oa("https://x.example/a-preprint.pdf", version="submittedVersion"),
        _oa("https://x.example/b-accepted.pdf", version="acceptedVersion"),
        _oa("https://x.example/c-published.pdf", version="publishedVersion"),
    ]})
    assert [u for u, _ in urls] == ["https://x.example/c-published.pdf",
                                    "https://x.example/b-accepted.pdf",
                                    "https://x.example/a-preprint.pdf"]


def test_escholarship_waits_until_the_faster_sources_have_failed(net, monkeypatch):
    """It scrapes the PubMed website for one university system's repository."""
    calls = []
    for name in ("try_escholarship_via_pubmed", "_try_institutional", "try_core_fallback",
                 "try_serpapi_scholar_fallback"):
        monkeypatch.setattr(fpd, name, lambda *a, _n=name, **kw: calls.append(_n) or False)
    net.run()
    assert calls == ["_try_institutional", "try_core_fallback",
                     "try_escholarship_via_pubmed", "try_serpapi_scholar_fallback"]
