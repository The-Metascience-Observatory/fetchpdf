"""The run-level Europe PMC circuit breaker. No network."""
import pytest
import requests

from fetchpdf import _hostdown
from fetchpdf import fetchpdf as fpd
from fetchpdf.retrieval import http as rhttp
from fetchpdf.retrieval.ratelimit import HostRateLimiter

EPMC = "https://www.ebi.ac.uk/europepmc/webservices/rest/search?query=DOI:10.1/x&format=json"


@pytest.mark.parametrize("url,expected", [
    (EPMC, True),
    ("https://europepmc.org/articles/PMC1?pdf=render", True),
    ("https://www.ebi.ac.uk/ena/browser/api/xml/X", False),
    ("https://api.crossref.org/works/10.1/x", False),
])
def test_only_europe_pmc_is_covered(url, expected):
    assert _hostdown.is_epmc(url) is expected


def _counting_timeout(monkeypatch, target):
    calls = []

    def fake_get(url, *a, **kw):
        calls.append(url)
        raise requests.exceptions.ReadTimeout("slow")

    monkeypatch.setattr(target, "get", fake_get)
    return calls


def test_a_timed_out_call_skips_europe_pmc_for_the_rest_of_the_run(monkeypatch, capsys):
    calls = _counting_timeout(monkeypatch, fpd.requests)
    with pytest.raises(requests.exceptions.Timeout):
        fpd._get_with_retries(EPMC, timeout=20)
    assert len(calls) == 3
    assert "Europe PMC is not answering" in capsys.readouterr().out

    with pytest.raises(requests.exceptions.ConnectionError):
        fpd._get_with_retries(EPMC.replace("10.1/x", "10.1/y"), timeout=20)
    assert len(calls) == 3        # failed at once, nothing sent


def test_other_hosts_are_unaffected(monkeypatch):
    _hostdown.note_unreachable(EPMC)
    calls = []
    monkeypatch.setattr(fpd.requests, "get", lambda url, **kw: calls.append(url) or "ok")
    assert fpd._get_with_retries("https://api.crossref.org/works/10.1/x") == "ok"


def test_europe_pmc_is_tried_again_after_the_cooldown(monkeypatch):
    _hostdown.note_unreachable(EPMC)
    assert _hostdown.is_down(EPMC)
    now = _hostdown.time.monotonic()
    monkeypatch.setattr(_hostdown.time, "monotonic", lambda: now + _hostdown.COOLDOWN_S + 1)
    assert not _hostdown.is_down(EPMC)


def test_the_retrieval_client_shares_the_breaker():
    client = rhttp.HttpClient(HostRateLimiter())
    calls = []

    def fake_get(url, *a, **kw):
        calls.append(url)
        raise requests.exceptions.ConnectTimeout("slow")

    client.session.get = fake_get
    assert client.get(EPMC).status == 0
    assert len(calls) == 3
    assert _hostdown.is_down(EPMC)
    assert client.get(EPMC).status == 0
    assert len(calls) == 3
