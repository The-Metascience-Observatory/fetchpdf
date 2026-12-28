"""Offline tests for "is this PDF the paper we asked for?".

Every PDF here is built, not shipped -- see `conftest.text_pdf`. The cases are
not invented: each one is a shape that showed up when the verifier was measured
against 500 real main-article PDFs from the corpora on this machine, and the
numbers in the comments are from that run.
"""

import os

import pytest

from conftest import text_pdf
from fetchpdf.retrieval import pdf_identity
from fetchpdf.retrieval._util import strip_title_markup
from fetchpdf.retrieval.pdf_identity import (
    NO_ENGINE,
    NO_REFERENCE,
    TRUNCATED,
    UNREADABLE,
    VERIFIED,
    WRONG,
    verify_pdf_identity,
)
import fetchpdf.fetchpdf as fpd

TITLE = ("The maternal diet index in pregnancy is associated with offspring "
         "allergic diseases: the Healthy Start study")
DOI = "10.1111/all.14949"

#: Enough prose to clear the legibility floor, so these tests exercise the
#: signal they name rather than the "nothing readable here" branch.
PROSE = ["Mothers were enrolled during the second trimester and offspring "
         "outcomes were ascertained at age four by parental report and "
         "physician diagnosis across the full cohort."] * 8


def _pdf(tmp_path, name, lines):
    path = tmp_path / name
    path.write_bytes(text_pdf(lines))
    return str(path)


# --------------------------------------------------------------------------
# Accepting
# --------------------------------------------------------------------------

def test_version_of_record_is_accepted_on_its_printed_doi(tmp_path):
    path = _pdf(tmp_path, "vor.pdf", [TITLE, f"https://doi.org/{DOI}"] + PROSE)
    verdict = verify_pdf_identity(path, DOI, TITLE)
    assert verdict.state == VERIFIED
    assert verdict.signals == ["doi-in-text"]


def test_accepted_manuscript_is_accepted_on_its_title_alone(tmp_path):
    """The false-reject guard, and the most important test in this file.

    NIH author manuscripts (nihms-*.pdf) print the title and NOT the
    publisher's DOI -- that is what an accepted manuscript is. If title
    matching did not carry them, reject-always would delete every one.
    """
    path = _pdf(tmp_path, "nihms.pdf", [TITLE] + PROSE)
    verdict = verify_pdf_identity(path, DOI, TITLE)
    assert verdict.state == VERIFIED
    assert verdict.signals == ["title-on-page"]


def test_title_behind_a_cover_and_a_contents_page_is_accepted(tmp_path):
    """A chapter deposited with its book's front matter prints the title on page 3.

    10.31234/osf.io/2tqep: a cover image, a contents list, then the citation
    line carrying the title. Nothing on it prints the preprint's DOI.
    """
    cover_and_contents = ["Contents"] + ["1 INTRODUCTION 1"] * 103   # pages 1-2
    path = _pdf(tmp_path, "chapter.pdf", cover_and_contents + [TITLE] + PROSE)
    verdict = verify_pdf_identity(path, DOI, TITLE)
    assert verdict.state == VERIFIED
    assert verdict.signals == ["title-on-page"]


def test_doi_broken_across_a_line_still_matches(tmp_path):
    """PDF text extraction wraps lines wherever the typesetter did."""
    path = _pdf(tmp_path, "wrapped.pdf", [TITLE, "https://doi.org/10.1111/", "all.14949"] + PROSE)
    assert verify_pdf_identity(path, DOI, TITLE).state == VERIFIED


def test_title_broken_across_lines_and_hyphenated_still_matches(tmp_path):
    path = _pdf(tmp_path, "hyphen.pdf", [
        "The maternal diet index in preg-",
        "nancy is associated with offspring",
        "allergic diseases: the Healthy Start study",
    ] + PROSE)
    verdict = verify_pdf_identity(path, "10.9999/absent", TITLE)
    assert verdict.state == VERIFIED


def test_greek_letter_typeset_as_latin_still_matches(tmp_path):
    """Measured on a real record: a title carrying "V717F β-Amyloid" is typeset
    "V717F b-Amyloid". That one substitution scores 0.62 by longest run and
    0.99 by matched total, which is why the check sums matching blocks."""
    title = ("Comparison of Neurodegenerative Pathology in Transgenic Mice "
             "Overexpressing V717F β-Amyloid Precursor Protein")
    on_page = title.replace("β", "b")
    path = _pdf(tmp_path, "greek.pdf", [on_page] + PROSE)
    assert verify_pdf_identity(path, "10.1523/jneurosci.16-18", title).state == VERIFIED


def test_html_entity_in_the_crossref_title_still_matches(tmp_path):
    """Crossref hands back "salience &amp; message framing"; the page says "&"."""
    path = _pdf(tmp_path, "entity.pdf", [
        "Moving citizens online: Using salience & message framing to motivate "
        "behavior change"] + PROSE)
    verdict = verify_pdf_identity(
        path, "10.1177/absent",
        "Moving citizens online: Using salience &amp; message framing to "
        "motivate behavior change")
    assert verdict.state == VERIFIED


#: 10.1103/physrevlett.63.16, in the shape Crossref returns it.
MATHML_TITLE = (
    'Observation of <mml:math xmlns:mml="http://www.w3.org/1998/Math/MathML" '
    'display="inline"><mml:mrow><mml:mmultiscripts><mml:mrow><mml:mi mathvariant='
    '"normal">B</mml:mi></mml:mrow><mml:mprescripts/><mml:none/><mml:mrow><mml:mn>8'
    '</mml:mn></mml:mrow></mml:mmultiscripts></mml:mrow></mml:math> solar neutrinos '
    'in the Kamiokande-II detector')


@pytest.mark.parametrize("doi_line", [[], ["doi:10.1103/PhysRevLett.63.16"]])
def test_mathml_in_the_crossref_title_still_matches(tmp_path, doi_line):
    """Both routes the markup broke: title only, and a printed DOI that was
    then discounted because the page "lacked" the title."""
    path = _pdf(tmp_path, "mathml.pdf", [
        "Observation of 8B solar neutrinos in the Kamiokande-II detector"] + doi_line + PROSE)
    verdict = verify_pdf_identity(path, "10.1103/physrevlett.63.16", MATHML_TITLE)
    assert verdict.state == VERIFIED


def test_a_different_paper_is_still_refused_under_a_mathml_title(tmp_path):
    path = _pdf(tmp_path, "other.pdf", [
        "Search for proton decay into charged leptons"] + PROSE)
    verdict = verify_pdf_identity(path, "10.1103/physrevlett.63.16", MATHML_TITLE)
    assert verdict.state == WRONG
    assert "mml" not in verdict.reason


@pytest.mark.parametrize("raw, shown", [
    (MATHML_TITLE, "Observation of B8 solar neutrinos in the Kamiokande-II detector"),
    ("Stable<mml:math><mml:mi>Rb</mml:mi></mml:math>Condensates", "Stable Rb Condensates"),
    ("&lt;math&gt;&lt;mi&gt;x&lt;/mi&gt;&lt;/math&gt; decay", "x decay"),
    ("<math><semantics><mi>x</mi><annotation encoding='TeX'>\\mathit{x}</annotation>"
     "</semantics></math> decay", "x decay"),
    ("H<sub>2</sub>O in <i>E. coli</i>", "H2O in E. coli"),
    ("Effects at p < 0.05 and q > 0.1", "Effects at p < 0.05 and q > 0.1"),
    ("The <T> operator", "The <T> operator"),
    (None, ""),
])
def test_strip_title_markup(raw, shown):
    assert strip_title_markup(raw) == shown


def test_ligature_and_accent_do_not_break_the_match(tmp_path):
    path = _pdf(tmp_path, "lig.pdf", ["Identiﬁcation of the café effect"] + PROSE)
    assert verify_pdf_identity(
        path, "10.1/x", "Identification of the cafe effect").state == VERIFIED


@pytest.mark.parametrize("title", [
    "Материнская диета при беременности",   # Cyrillic
    "母体食事指数と妊娠",                        # CJK
    "Ελληνικός τίτλος μελέτης",             # Greek
])
def test_non_latin_titles_survive_normalisation(title):
    """`[^a-z0-9]` squashed these to the EMPTY STRING, and an empty title
    matches nothing -- so under reject-always every paper with a non-Latin
    title and no printed DOI would have been deleted as somebody else's.

    Asserted on the normaliser rather than through a built PDF because the
    single-font PDF builder in conftest writes WinAnsi and cannot carry these
    scripts at all; the defect was never in the PDF layer.
    """
    from fetchpdf.retrieval._util import squash, titles_match

    assert squash(title), "title squashed away to nothing"
    assert titles_match(title, title)
    assert not titles_match(title, "An unrelated English title about mice")


# --------------------------------------------------------------------------
# Refusing
# --------------------------------------------------------------------------

def test_a_cited_document_is_refused(tmp_path):
    """The reported bug: the USDA report a paper cites, saved as the paper."""
    path = _pdf(tmp_path, "usda.pdf", [
        "Dietary Guidelines for Americans 2020-2025",
        "Make Every Bite Count With the Dietary Guidelines",
    ] + ["Consume a healthy dietary pattern that accounts for all foods and "
         "beverages within an appropriate calorie level at every life stage."] * 8)
    verdict = verify_pdf_identity(path, DOI, TITLE)
    assert verdict.state == WRONG
    assert not verdict.ok


def test_a_publisher_boilerplate_page_is_refused(tmp_path):
    """Seven of seventeen real rejections in the corpus audit were this exact
    document: a permissions page served where the article should be."""
    path = _pdf(tmp_path, "perms.pdf", [
        "Lippincott Journal Portfolio Author Permission Guidelines",
    ] + ["All requests to reuse your Final Published Article must be submitted "
         "in writing through the publisher's rights and permissions portal."] * 8)
    assert verify_pdf_identity(path, DOI, TITLE).state == WRONG


def test_another_doi_on_the_page_is_not_evidence_of_a_different_article(tmp_path):
    """A published paper routinely prints its own preprint's DOI, and that is
    the same work. Measured before this branch was removed: it convicted 0 of
    36 known-bad files and 3 of 706 known-good ones -- all three papers naming
    their own medRxiv/bioRxiv/chemRxiv posting.
    """
    path = _pdf(tmp_path, "preprint.pdf",
                [TITLE, "previously posted at doi:10.1101/2022.01.07.22268854"] + PROSE)
    assert verify_pdf_identity(path, DOI, TITLE).state == VERIFIED


def test_an_unknown_doi_does_not_convict_every_document(tmp_path):
    """With `doi=None` the old guards short-circuited and every DOI printed on
    the page became "foreign" -- so a PMID-only record deleted its own PDF."""
    path = _pdf(tmp_path, "any.pdf", ["Some paper", "doi:10.1234/whatever"] + PROSE)
    verdict = verify_pdf_identity(path, None, "")
    assert verdict.state != WRONG
    assert not verdict.ok


def test_a_doi_truncated_by_a_line_break_does_not_convict(tmp_path):
    """"10.1038/s44160-" is a wrapped DOI, not a different article."""
    path = _pdf(tmp_path, "trunc.pdf", [TITLE, "cited: 10.1038/s44160-"] + PROSE)
    assert verify_pdf_identity(path, DOI, TITLE).state == VERIFIED


# --------------------------------------------------------------------------
# Saying WHY, honestly
# --------------------------------------------------------------------------

def test_a_scan_with_no_text_layer_is_unreadable_not_wrong(tmp_path):
    path = tmp_path / "scan.pdf"
    path.write_bytes(text_pdf([""]))
    verdict = verify_pdf_identity(str(path), DOI, TITLE)
    assert verdict.state == UNREADABLE
    assert "wrong" not in verdict.reason.lower()


def test_a_download_stamp_is_not_evidence_of_another_article(tmp_path):
    """Two correct 1990s JNEN scans in the corpus extracted to nothing but a
    library stamp. That is text, but not text that could have carried a title,
    so it must read as unreadable rather than as a retrieval bug."""
    path = _pdf(tmp_path, "stamp.pdf", [
        "by guest on June 5, 2016 http://jnen.oxfordjournals.org/ Downloaded from"])
    verdict = verify_pdf_identity(path, "10.1097/00005072-199211000-00003", TITLE)
    assert verdict.state == UNREADABLE
    assert not verdict.ok


def test_the_three_refusals_do_not_share_a_sentence(tmp_path):
    """A wrong article, an illegible scan and a broken install are three
    different facts. Collapsing them hides two behind the third."""
    wrong = _pdf(tmp_path, "w.pdf", ["Entirely unrelated document"] + PROSE)
    blank = tmp_path / "b.pdf"
    blank.write_bytes(text_pdf([""]))
    reasons = {
        verify_pdf_identity(wrong, DOI, TITLE).reason,
        verify_pdf_identity(str(blank), DOI, TITLE).reason,
    }
    assert len(reasons) == 2


def test_no_engine_is_reported_as_a_broken_install(tmp_path, monkeypatch):
    monkeypatch.setattr("fetchpdf.retrieval.pdf_text._pymupdf", lambda: None)
    monkeypatch.setattr("fetchpdf.retrieval.pdf_text._pypdf", lambda: None)
    path = _pdf(tmp_path, "any.pdf", [TITLE] + PROSE)
    verdict = verify_pdf_identity(path, DOI, TITLE)
    assert verdict.state == NO_ENGINE
    assert not verdict.ok


def test_the_cli_refuses_to_start_without_an_engine(monkeypatch):
    """The failure mode this guards is a 5,000-DOI run ending with zero PDFs
    and 5,000 individually reasonable warnings -- indistinguishable from
    "nothing was available", which is the confusion this change exists to end.
    """
    import sys

    import fetchpdf.fetchpdf as fpd

    monkeypatch.setattr("fetchpdf.retrieval.pdf_text._pymupdf", lambda: None)
    monkeypatch.setattr("fetchpdf.retrieval.pdf_text._pypdf", lambda: None)
    monkeypatch.setattr(sys, "argv", ["fetchpdf", "10.1111/all.14949"])
    with pytest.raises(SystemExit):
        fpd.main()


# --------------------------------------------------------------------------
# The title the check runs on
# --------------------------------------------------------------------------

def test_title_comes_from_the_memo_rather_than_the_network():
    from fetchpdf.retrieval.identifiers import IdentifierSet

    ids = IdentifierSet(doi=DOI)
    ids.memo["crossref"] = {"title": [TITLE]}
    assert pdf_identity.article_title(ids) == TITLE


def test_unpaywall_supplies_the_title_when_crossref_did_not_run():
    from fetchpdf.retrieval.identifiers import IdentifierSet

    ids = IdentifierSet(doi=DOI)
    ids.memo["unpaywall"] = {"title": TITLE}
    assert pdf_identity.article_title(ids) == TITLE


class TestAnArxivPaperIsCheckedAgainstTheIdItPrints:
    """The class of record that had no signal at all until this existed.

    arXiv mints its DOIs at DataCite, so Crossref -- the only place
    `article_title` and `article_pages` read from -- has no record of one, and
    the PDF arXiv serves is stamped with `arXiv:2605.04265v1` down the margin
    and never with `10.48550/arXiv.2605.04265`. Every signal was therefore
    unavailable, the verdict was NO_REFERENCE, and the engine reads that as a
    refusal: `--get-xml-or-html 10.48550/arXiv.2605.04265` fetched the PDF,
    dropped it, and kept only the HTML.
    """

    ARXIV_DOI = "10.48550/arXiv.2605.04265"
    ARXIV_ID = "2605.04265"
    #: How arXiv stamps a served PDF: id, version, category, date.
    STAMP = "arXiv:2605.04265v1  [q-bio.BM]  6 May 2026"

    def test_the_stamped_id_verifies_the_pdf(self, tmp_path):
        path = _pdf(tmp_path, "arxiv.pdf", [self.STAMP, "Some Preprint"] + PROSE)
        verdict = verify_pdf_identity(path, self.ARXIV_DOI, "",
                                      arxiv_id=self.ARXIV_ID)
        assert verdict.state == VERIFIED
        assert verdict.signals == ["arxiv-id-in-text"]

    def test_a_different_version_of_the_same_paper_still_verifies(self, tmp_path):
        """v1 and v3 are the same paper, so the suffix is not compared."""
        path = _pdf(tmp_path, "v3.pdf", ["arXiv:2605.04265v3  [q-bio.BM]"] + PROSE)
        verdict = verify_pdf_identity(path, self.ARXIV_DOI, "",
                                      arxiv_id=self.ARXIV_ID + "v1")
        assert verdict.state == VERIFIED

    def test_pre_2007_ids_carry_their_archive_name(self, tmp_path):
        path = _pdf(tmp_path, "old.pdf", ["arXiv:hep-th/9901001v2"] + PROSE)
        verdict = verify_pdf_identity(path, "10.48550/arXiv.hep-th/9901001", "",
                                      arxiv_id="hep-th/9901001")
        assert verdict.state == VERIFIED

    def test_somebody_elses_arxiv_paper_is_not_accepted(self, tmp_path):
        path = _pdf(tmp_path, "other.pdf", ["arXiv:2408.01234v1"] + PROSE)
        verdict = verify_pdf_identity(path, self.ARXIV_DOI, "",
                                      arxiv_id=self.ARXIV_ID)
        assert verdict.state != VERIFIED

    def test_the_bare_number_is_not_enough(self, tmp_path):
        """Squashing strips the dot, so the id alone is nine digits -- the shape
        of a grant number, an accession or a phone number. Only the `arXiv:`
        prefix in front of it makes the match mean anything."""
        path = _pdf(tmp_path, "grant.pdf", ["Funded under award 2605.04265"] + PROSE)
        verdict = verify_pdf_identity(path, self.ARXIV_DOI, "",
                                      arxiv_id=self.ARXIV_ID)
        assert verdict.state != VERIFIED

    def test_the_id_is_derived_from_the_doi_without_a_network_call(self):
        from fetchpdf.retrieval.identifiers import IdentifierSet

        assert pdf_identity.article_arxiv_id(
            IdentifierSet(doi=self.ARXIV_DOI)) == self.ARXIV_ID
        assert pdf_identity.article_arxiv_id(IdentifierSet(doi=DOI)) == ""


# --------------------------------------------------------------------------
# Scans, which can only offer structural evidence
# --------------------------------------------------------------------------

class TestPageCountCorroboration:
    """A scanned paper has no text to check, but it still has a shape.

    Deliberately NOT "old papers are probably fine". A publication year is a
    fact about the DOI we asked for, not about the file we got, so believing it
    would wave through exactly the mis-fetch this module exists to catch. A
    page count is a property of the FILE. Measured on the corpus: four scans
    from 1992-1995 match their printed page ranges exactly, while a publisher
    advertisement standing in for a six-page 2023 article is one page long and
    is still refused.
    """

    @pytest.mark.parametrize("page_range,expected", [
        ("107-122", 16), ("585-593", 9), ("314", 1),
        ("1049-58", 10),            # abbreviated second half of the range
        ("S1-S8", 8), ("e12345", 1),
        ("1-500", None),            # implausible; declines to guess
        ("", None), (None, None), ("12, 15, 18", None),
    ])
    def test_page_range_is_read_the_way_crossref_writes_it(self, page_range, expected):
        assert pdf_identity.expected_page_count(page_range) == expected

    def test_a_scan_whose_length_matches_the_record_is_accepted(self, tmp_path):
        path = tmp_path / "scan.pdf"
        path.write_bytes(text_pdf([""] * (52 * 16)))          # 16 pages, no text layer
        verdict = verify_pdf_identity(str(path), DOI, TITLE, pages="107-122")  # 16 pages
        assert verdict.state == VERIFIED
        assert verdict.signals == ["page-count-corroborated"]

    def test_a_scan_whose_length_contradicts_the_record_is_still_refused(self, tmp_path):
        """EXPECTATION MOVED from UNREADABLE to TRUNCATED, deliberately.

        `_truncation_reason` already diagnosed this file -- one page against the
        six the record spans -- but on the no-text path that verdict was
        computed and then discarded, and the generic refusal was returned
        instead. Both refuse, so nothing was let through; what was lost was the
        REASON, which is the distinction this module's docstring keeps for its
        other states. "Only 1 of 6 pages" says re-fetch; "no readable text
        layer" says this is a scan and belongs to OCR.
        """
        path = tmp_path / "scan.pdf"
        path.write_bytes(text_pdf([""]))            # one page ...
        verdict = verify_pdf_identity(str(path), DOI, TITLE, pages="295-300")  # ... of six
        assert verdict.state == TRUNCATED
        assert not verdict.ok
        assert "1 of the 6 pages" in verdict.reason

    def test_a_single_page_record_cannot_corroborate_anything(self, tmp_path):
        """Crossref reports an e-locator ("e12345", "1342") as the page field
        for most modern OA journals, which reads as one page. With the slack
        that let any 1-to-3-page file vouch for itself, so a one-page publisher
        advertisement was accepted as a twenty-page article."""
        path = tmp_path / "ad.pdf"
        path.write_bytes(text_pdf([""]))
        for page_field in ("e12345", "1342", "314"):
            assert not verify_pdf_identity(
                str(path), DOI, TITLE, pages=page_field).ok, page_field

    def test_corroboration_never_rescues_a_readable_wrong_article(self, tmp_path):
        """The dangerous direction. A document that says what it is, and says
        something else, is refused however well its length happens to line up.
        """
        path = _pdf(tmp_path, "usda.pdf", [
            "Dietary Guidelines for Americans 2020-2025",
        ] + ["Consume a healthy dietary pattern that accounts for all foods and "
             "beverages within an appropriate calorie level at every stage."] * 8)
        assert verify_pdf_identity(path, DOI, TITLE, pages="1").state == WRONG

    def test_no_page_range_means_no_corroboration(self, tmp_path):
        path = tmp_path / "scan.pdf"
        path.write_bytes(text_pdf([""]))
        assert verify_pdf_identity(str(path), DOI, TITLE, pages=None).state == UNREADABLE


class TestTwoWeakSignalsTogether:
    """A shredded OCR title plus an exact page count is enough; neither is alone.

    Measured across 47 hand-confirmed wrong files from two corpora: the highest
    partial title match was 0.62, and the highest that ALSO matched on page
    count was 0.47. The margin is why both halves are required.
    """

    OCR = ["Journal of Affectit~e Disorders, 27 ( 1993) 35-38 JAD 00957",
           "eatures associat e attempts in rtial replication l Alec Roy",
           "Summary Clinical and symptomatic features were examined in relation "
           "to suicide atterilpts in a beterogenous group of depressed patients."]
    WANT = "Features associated with suicide attempts in depression: A partial replication"

    def test_shredded_ocr_title_plus_matching_length_is_accepted(self, tmp_path):
        # 4 pages of shredded OCR against a record that spans 4 printed pages
        # (conftest.text_pdf paginates at 52 lines; 3 x 69 = 207 lines = 4 pages).
        path = _pdf(tmp_path, "ocr.pdf", self.OCR * 69)
        verdict = verify_pdf_identity(path, "10.1016/0165-0327(93)90094-z",
                                      self.WANT, pages="35-38")
        assert verdict.state == VERIFIED
        assert verdict.signals == ["title-partial-with-page-count"]

    def test_a_partial_title_alone_is_not_enough(self, tmp_path):
        """A registry entry scored 0.62 across six pages where the article
        spans twenty-six. Without the length agreeing, it stays refused."""
        path = _pdf(tmp_path, "ocr.pdf", self.OCR * 3)
        assert not verify_pdf_identity(
            path, "10.1016/x", self.WANT, pages="35-60").ok

    def test_a_matching_length_alone_is_not_enough(self, tmp_path):
        """A one-page permissions notice standing in for a one-page 1968
        abstract agrees on length exactly, and is still somebody else's."""
        path = _pdf(tmp_path, "perms.pdf", [
            "Lippincott Journal Portfolio Author Permission Guidelines",
        ] + ["All requests to reuse your Final Published Article must be "
             "submitted through the rights and permissions portal."] * 8)
        assert not verify_pdf_identity(
            path, "10.1097/00006199-196811000-00101",
            "599. A replication of rectal thermometer placement studies",
            pages="574").ok


class TestFragmentAgainstStructuredFullText:
    """A first-page preview carries the article's real DOI and real title, so
    every identity signal passes it. Its LENGTH gives it away.

    Measured on records where a PDF and a structured copy were both retrieved:
    complete PDFs scored 0.98, 1.02 and 1.04 against the structured text, while
    a two-page Brill preview of a thirty-two-page article scored 0.07.

    This signal needs no page metadata at all, which is why it is checked
    first: it compares the document with ITSELF in another format, rather than
    with somebody's metadata about it.
    """

    def test_a_preview_is_refused_even_though_it_is_the_right_article(self, tmp_path):
        preview = _pdf(tmp_path, "preview.pdf", [TITLE, f"doi:{DOI}"] + PROSE[:2])
        verdict = verify_pdf_identity(preview, DOI, TITLE, reference_chars=60000)
        assert verdict.state == pdf_identity.TRUNCATED
        assert not verdict.ok
        assert "fragment" in verdict.reason

    def test_a_complete_pdf_passes_the_same_check(self, tmp_path):
        full = tmp_path / "full.pdf"
        full.write_bytes(text_pdf([TITLE, f"doi:{DOI}"] + PROSE * 30))
        verdict = verify_pdf_identity(str(full), DOI, TITLE, reference_chars=8000)
        assert verdict.state == VERIFIED

    def test_no_structured_copy_means_no_comparison(self, tmp_path):
        """Most records never get a structured copy; they must not all be
        refused for failing a comparison that never happened."""
        preview = _pdf(tmp_path, "preview.pdf", [TITLE, f"doi:{DOI}"] + PROSE[:2])
        assert verify_pdf_identity(preview, DOI, TITLE, reference_chars=None).ok

    def test_a_tiny_structured_copy_is_not_used_as_a_yardstick(self, tmp_path):
        """An abstract-only JATS stub is not evidence that a full PDF is short.
        Below the guard, the comparison is skipped rather than inverted."""
        pdf = _pdf(tmp_path, "ok.pdf", [TITLE, f"doi:{DOI}"] + PROSE[:2])
        assert verify_pdf_identity(pdf, DOI, TITLE, reference_chars=900).ok


def test_truncation_is_reported_as_its_own_failure(tmp_path):
    """Not "wrong article": it IS the right article, just not all of it. The
    distinction decides what the caller should do next -- keep walking the
    chain for a complete copy, rather than conclude the source was bad.
    """
    preview = _pdf(tmp_path, "preview.pdf", [TITLE, f"doi:{DOI}"] + PROSE[:2])
    verdict = verify_pdf_identity(preview, DOI, TITLE, reference_chars=60000)
    assert verdict.state == pdf_identity.TRUNCATED
    assert verdict.state != WRONG


class TestEmbeddedTitleCannotConvictOnLength:
    """S4 had zero test coverage and a rigged comparison.

    `matched_fraction` divides by the length of the ARTICLE title, so the best
    score a short `/Title` can reach is `len(embedded)/len(title)`. A
    17-character value against an 80-character title tops out at 0.21 — below
    `TITLE_BLOCK_FOREIGN` no matter what it says. That turned two of the
    commonest `/Title` values in the wild into evidence of a different paper.
    """

    @pytest.mark.parametrize("embedded", [
        "Allergy - Wiley Online Library",   # the journal, not the article
        "untitled document",               # the single commonest junk title
        "Manuscript ID ALL-2020-01234",    # a submission system's leftovers
    ])
    def test_a_short_embedded_title_is_not_evidence(self, tmp_path, monkeypatch, embedded):
        """The file may still be refused by a later branch -- what must not
        happen is S4 convicting it on a value that could never have matched.
        Asserted on the reason, because the state alone cannot tell the two
        branches apart."""
        monkeypatch.setattr(pdf_identity._Reader, "embedded_title", lambda self: embedded)
        path = _pdf(tmp_path, "x.pdf", ["Some running head"] + PROSE)
        verdict = verify_pdf_identity(path, DOI, TITLE)
        assert "calls itself" not in verdict.reason, (
            f"S4 convicted on {embedded!r}, which is too short to have matched")

    def test_a_full_length_disagreeing_title_still_convicts(self, tmp_path, monkeypatch):
        """The signal must survive: a document long enough to have matched, and
        saying something else, is still somebody else's."""
        monkeypatch.setattr(
            pdf_identity._Reader, "embedded_title",
            lambda self: "Dietary Guidelines for Americans 2020-2025, "
                         "Make Every Bite Count With the Dietary Guidelines")
        path = _pdf(tmp_path, "x.pdf", ["Some running head"] + PROSE)
        assert verify_pdf_identity(path, DOI, TITLE).state == WRONG

    def test_an_embedded_title_cannot_convict_an_illegible_scan(self, tmp_path, monkeypatch):
        """A scanner's `/Title` on a page with no readable text is not a
        confession. Before this, it jumped over the page-count rescue below."""
        monkeypatch.setattr(
            pdf_identity._Reader, "embedded_title",
            lambda self: "Scanned document from the departmental copier, batch 7")
        path = tmp_path / "scan.pdf"
        path.write_bytes(text_pdf([""] * (52 * 16)))
        verdict = verify_pdf_identity(str(path), DOI, TITLE, pages="107-122")
        assert verdict.state == VERIFIED
        assert verdict.signals == ["page-count-corroborated"]


# -- access walls -------------------------------------------------------------
# Ported from fetchpdf-grey branch pmc-page-figures-blocked (a7d2c98).

@pytest.mark.parametrize("phrase", [
    "Purchase PDF", "Access through your institution", "Sign in to download"])
def test_an_access_wall_with_the_right_doi_is_refused(tmp_path, phrase):
    """A wall page carries the article's DOI and title; it is still not the article."""
    path = _pdf(tmp_path, "wall.pdf",
                ["ScienceDirect", phrase, TITLE, f"https://doi.org/{DOI}"] + PROSE)
    verdict = verify_pdf_identity(path, DOI, TITLE)
    assert verdict.state == pdf_identity.WALL
    assert not verdict.ok


def test_a_wall_phrase_broken_across_lines_still_matches(tmp_path):
    path = _pdf(tmp_path, "wall.pdf", ["Access through your", "institution", TITLE] + PROSE)
    assert verify_pdf_identity(path, DOI, TITLE).state == pdf_identity.WALL


def test_a_wall_is_discarded_even_when_metadata_is_unreachable(tmp_path, monkeypatch):
    from fetchpdf import fetchpdf as fpd

    path = _pdf(tmp_path, "wall.pdf", ["Purchase PDF", TITLE, f"https://doi.org/{DOI}"] + PROSE)
    monkeypatch.setattr(fpd, "_metadata_was_unavailable", lambda doi: True)
    monkeypatch.setattr(fpd, "_note_identity", lambda *a, **k: None)
    monkeypatch.setattr(fpd, "_note_rejected", lambda *a, **k: None)
    monkeypatch.setattr(fpd, "_title_for", lambda doi, verbose=False: None)   # Crossref down
    assert fpd._accept_downloaded_pdf(str(path), DOI) is False
    assert not os.path.exists(path)


# --------------------------------------------------------------------------
# The requested DOI is printed, but not as this paper's own (issue #5)
# --------------------------------------------------------------------------

IAT_DOI = "10.1037/0022-3514.74.6.1464"
IAT_TITLE = ("Measuring individual differences in implicit cognition: "
             "The implicit association test")
CITING_TITLE = ("Filling the gap between implicit associations and behavior: "
                "A linear mixed-effects Rasch analysis of the Implicit Association Test")
CITING_PROSE = ["Participants completed the task in a single session and responses "
                "were modelled with crossed random effects for items and persons."] * 8


def test_paper_citing_the_doi_is_not_accepted_as_it(tmp_path):
    """10.5964/meth.7155, fetched for the 1998 IAT paper (issue #5).

    Its abstract prints the requested DOI inside a citation. Before the fix the
    DOI alone accepted it.
    """
    path = _pdf(tmp_path, "citing.pdf", [
        CITING_TITLE,
        "The measure obtained from the Implicit Association Test (IAT; Greenwald",
        f"et al., 1998. DOI: {IAT_DOI}) is often used to predict behaviour.",
    ] + CITING_PROSE)
    verdict = verify_pdf_identity(path, IAT_DOI, IAT_TITLE)
    assert verdict.state == WRONG
    assert "only inside a citation" in verdict.reason


def test_paper_citing_the_doi_is_not_accepted_when_no_title_is_known(tmp_path):
    """The citation shape alone is enough to refuse: there is no title to check."""
    path = _pdf(tmp_path, "citing-untitled.pdf", [
        CITING_TITLE,
        f"(Greenwald, McGhee, & Schwartz, 1998, https://doi.org/{IAT_DOI}).",
    ] + CITING_PROSE)
    verdict = verify_pdf_identity(path, IAT_DOI, None)
    assert verdict.state == NO_REFERENCE
    assert "only inside a citation" in verdict.reason


def test_supplement_printing_the_doi_without_the_title_is_not_accepted(tmp_path):
    """The Supplementary Information PDF for 10.1038/nature08833 prints the
    article DOI on page 1 but not its title (0.64 of it, measured)."""
    path = _pdf(tmp_path, "si.pdf", [
        "SUPPLEMENTARY INFORMATION",
        "doi: 10.1038/nature08833",
        "Supplementary Methods, Supplementary Figures S1-S12 and Supplementary Tables S1-S4",
    ] + ["Supplementary Figure legends and additional methods for the cohort "
         "analyses, including sequencing depth and quality filters."] * 8)
    verdict = verify_pdf_identity(path, "10.1038/nature08833", TITLE)
    assert verdict.state == WRONG
    assert "carry only" in verdict.reason


def test_own_suggested_citation_still_counts_as_the_papers_doi(tmp_path):
    """The false-reject guard for the citation rule. Front matter often prints the
    paper's own suggested citation in exactly the cited shape."""
    path = _pdf(tmp_path, "own-cite.pdf", [
        "Cite this article as: Smith et al., 2021.",
        f"https://doi.org/{DOI}",
    ] + PROSE)
    verdict = verify_pdf_identity(path, DOI, None)
    assert verdict.state == VERIFIED
    assert verdict.signals == ["doi-in-text"]


def test_doi_in_masthead_and_in_a_citation_is_the_papers_own(tmp_path):
    """One appearance outside a citation is enough to keep S1."""
    path = _pdf(tmp_path, "masthead.pdf", [
        f"https://doi.org/{DOI}",
        f"As reported earlier (Smith et al., 2021. doi: {DOI}), the index held.",
    ] + PROSE)
    verdict = verify_pdf_identity(path, DOI, None)
    assert verdict.state == VERIFIED
    assert verdict.signals == ["doi-in-text"]


def test_line_numbered_preprint_with_a_partly_legible_title_keeps_the_doi(tmp_path):
    """A line-numbered medRxiv preprint (correct paper) scored 0.76: above the bar."""
    words = TITLE.split()
    half = len(words) // 2
    numbered = [f"1 {' '.join(words[:half])}", "2 3 4 5 6", f"7 {' '.join(words[half:])}"]
    path = _pdf(tmp_path, "medrxiv.pdf", numbered + [f"doi: {DOI}"] + PROSE)
    from fetchpdf.retrieval._util import matched_fraction, squash
    front = squash("\n".join(numbered + [f"doi: {DOI}"] + PROSE))
    assert matched_fraction(squash(TITLE), front) >= pdf_identity.DOI_TITLE_MIN
    verdict = verify_pdf_identity(path, DOI, TITLE)
    assert verdict.state == VERIFIED


def test_garbled_front_page_keeps_the_doi_verdict(tmp_path):
    """Too little text to judge the title: the DOI is still trusted."""
    # Between MIN_FRONT_CHARS (read at all) and LEGIBLE_FRONT_CHARS (judged).
    stamp = ["Downloaded from https://academic.example.org by guest on June 5, 2016"] * 4
    path = _pdf(tmp_path, "scan.pdf", [f"doi:{DOI}"] + stamp)
    from fetchpdf.retrieval._util import squash
    chars = len(squash(chr(10).join([f"doi:{DOI}"] + stamp)))
    assert pdf_identity.MIN_FRONT_CHARS <= chars < pdf_identity.LEGIBLE_FRONT_CHARS, chars
    verdict = verify_pdf_identity(path, DOI, TITLE)
    assert verdict.state == VERIFIED
    assert verdict.signals == ["doi-in-text"]


# --------------------------------------------------------------------------
# A text layer that is long but says nothing
# --------------------------------------------------------------------------

class TestGarbledTextLayer:
    """10.1192/bjp.173.6.475, as two shadow libraries serve it: a 1998 scan
    stored rotated 180 degrees, OCRed upside down. Thousands of characters of
    "snjiA ... sXesse jaqjO", so it cleared the legibility floor, matched
    neither DOI nor title, and the right paper was deleted as a different one.
    Its page 8 is the journal's cover sheet, printing the title and DOI.
    """

    #: Lines lifted from that file's page 1 extraction.
    UPSIDE_DOWN = ["snjiAO|E89UjojX3oj gSj pue y^Sj joj sXesse -ounuiui",
                   "jaqjO JOJ SUOIJE3lJS3AUI |E3|8o|OJ3S sqj 3AE3[oj jnoqE",
                   "uaSijuE pisdeo u.ioijur jE3pnu XpoqijuE |u|doj.ij.iq",
                   "3J3M SJ33|qnS p3pn|3Xg 3U|jnoy sjsaj XpoqijuE ii papnpui",
                   "suoijE8tjs3AU| snjiA jjEgâ€” u|3jsdg pajiuir] SEM poo|q"]

    BJP_DOI = "10.1192/bjp.173.6.475"
    BJP_TITLE = ("Incidence, risk and prognosis of acute and chronic fatigue "
                 "syndromes and psychiatric disorders after glandular fever")

    def _scan(self, tmp_path, pages=7, tail=()):
        body = (self.UPSIDE_DOWN * 11)[:52] * pages        # 52 lines per page
        return _pdf(tmp_path, "upside_down.pdf", body + list(tail))

    def _cover_sheet(self):
        # In the order PyMuPDF reads the real one: the title's second line
        # comes out before its first.
        return ["Access the most recent version at DOI: " + self.BJP_DOI,
                "BJP 1998, 173:475-481.",
                "P D White, J M Thomas, J Amess, D H Crawford, S A Grover",
                "syndromes and psychiatric disorders after glandular fever.",
                "Incidence, risk and prognosis of acute and chronic fatigue",
                "This article cites 0 articles, 0 of which you can access for free"]

    def test_garbled_text_is_unreadable_not_a_different_article(self, tmp_path):
        verdict = verify_pdf_identity(self._scan(tmp_path), self.BJP_DOI, self.BJP_TITLE)
        assert verdict.state == UNREADABLE
        assert "garbled" in verdict.reason

    def test_garbled_text_with_a_matching_page_count_is_accepted(self, tmp_path):
        verdict = verify_pdf_identity(self._scan(tmp_path), self.BJP_DOI,
                                      self.BJP_TITLE, pages="475-481")
        assert verdict.state == VERIFIED
        assert verdict.signals == ["page-count-corroborated"]

    def test_a_trailing_cover_sheet_names_the_article(self, tmp_path):
        """No page range needed, and the title's lines may come out of order."""
        path = self._scan(tmp_path, tail=self._cover_sheet())
        verdict = verify_pdf_identity(path, self.BJP_DOI, self.BJP_TITLE)
        assert verdict.state == VERIFIED
        assert verdict.signals == ["cover-sheet-doi-and-title"]

    def test_a_cover_sheet_does_not_vouch_for_a_much_longer_file(self, tmp_path):
        path = self._scan(tmp_path, pages=7, tail=self._cover_sheet())
        verdict = verify_pdf_identity(path, self.BJP_DOI, self.BJP_TITLE, pages="475-476")
        assert verdict.state == UNREADABLE

    def test_a_cover_sheet_needs_the_title_as_well_as_the_doi(self, tmp_path):
        tail = ["Access the most recent version at DOI: " + self.BJP_DOI]
        path = self._scan(tmp_path, tail=tail)
        assert verify_pdf_identity(path, self.BJP_DOI, self.BJP_TITLE).state == UNREADABLE

    def test_a_legible_paper_citing_the_article_last_is_still_wrong(self, tmp_path):
        """The dangerous direction. A bibliography entry prints the cited
        article's title and DOI together, exactly as a cover sheet does; the
        legible front pages are what keep it from ever being consulted."""
        reference = ["White PD, Thomas JM, Amess J, et al. " + self.BJP_TITLE,
                     "Br J Psychiatry 1998;173:475-81. doi:" + self.BJP_DOI]
        path = _pdf(tmp_path, "citing.pdf", ["Long COVID in a primary care cohort"]
                    + PROSE * 25 + reference)
        assert verify_pdf_identity(path, self.BJP_DOI, self.BJP_TITLE).state == WRONG

    def test_a_garbled_page_printing_the_doi_keeps_the_doi_verdict(self, tmp_path):
        """A garbled page cannot carry the title either, so its absence is
        not evidence against the printed DOI."""
        path = _pdf(tmp_path, "scan.pdf", [f"doi:{self.BJP_DOI}"]
                    + (self.UPSIDE_DOWN * 11)[:52] * 3)
        verdict = verify_pdf_identity(path, self.BJP_DOI, self.BJP_TITLE)
        assert verdict.state == VERIFIED
        assert verdict.signals == ["doi-in-text"]

    def test_dirty_but_legible_ocr_can_still_convict(self, tmp_path):
        """Scored 0.20 on the corpus, the highest of any legible file: a 1997
        conference abstract page. Its words are damaged, not upside down."""
        dirty = ["Departmen: of Gerontological Psychiatry. Institute of Clinical",
                 "M V Kouzakoya S. Mosolov,E. Kostiukova, A. Singin. Depanm~nt",
                 "ofPsychophomuJcology, Stat« Research Cerar«ofPsychiatry and",
                 "Cerebeolysin (EBEWEA was administered to patients with",
                 "P88 Neurosciences, ps}'chopharmacology andbiological psychiatry"]
        path = _pdf(tmp_path, "dirty.pdf", ["ANTICONVULSANTS NORMOTHYMICS"] + dirty * 20)
        assert verify_pdf_identity(path, self.BJP_DOI, self.BJP_TITLE).state == WRONG

    @pytest.mark.parametrize("prose", [
        "Serum IgG and IgM against EBV were measured; mRNA for IL6 and CD4+ "
        "counts in H1N1 and SARS-CoV-2 cohorts were compared at pH 7.4 in NaCl.",
        "Die Patienten wurden nach sechs Monaten erneut untersucht und die "
        "Ergebnisse mit der Kontrollgruppe verglichen.",
        "Пациенты были обследованы через шесть месяцев после начала болезни.",
    ])
    def test_scientific_and_non_english_prose_is_not_garbled(self, prose):
        assert pdf_identity._garbled_fraction(" ".join([prose] * 20)) is None


def test_pdf_text_reads_from_the_end(tmp_path):
    from fetchpdf.retrieval.pdf_text import pdf_text
    path = _pdf(tmp_path, "three.pdf", ["first page"] * 52 + ["middle"] * 52 + ["last page"])
    tail = pdf_text(path, max_pages=1, min_chars=1, from_end=True)
    assert "last page" in tail and "first page" not in tail and "middle" not in tail


LOGIN_WALL = b"<!DOCTYPE html><html><body>Please sign in</body></html>"

def _serve(body):
    def fake_try_download(url, save_path, verbose=False):
        with open(save_path, "wb") as f:
            f.write(body)
        return True
    return fake_try_download

class _PdfLanding:
    status_code = 200
    url = "https://p.example/landing"

    def __init__(self, body):
        self.content = body
        self.headers = {"content-type": "application/pdf"}


class TestEveryChainDownloadIsJudged:
    @pytest.fixture(autouse=True)
    def _quiet(self, monkeypatch):
        monkeypatch.setattr(fpd, "_print_yellow_warning", lambda *a, **k: None)
        monkeypatch.setattr(fpd, "_REJECTED_URLS", type(fpd._REJECTED_URLS)(set))

    def test_download_and_accept_discards_a_wall_and_remembers_it(self, tmp_path, monkeypatch):
        calls = []
        monkeypatch.setattr(fpd, "try_download",
                            lambda url, path, verbose=False: calls.append(url) or _serve(LOGIN_WALL)(url, path))
        save = tmp_path / "10.1--x.pdf"

        assert not fpd._download_and_accept("https://p.example/a.pdf", str(save), "10.1/x")
        assert not save.exists()
        # Refused once, not fetched again for the same record.
        assert not fpd._download_and_accept("https://p.example/a.pdf", str(save), "10.1/x")
        assert calls == ["https://p.example/a.pdf"]

    def test_pmid_only_record_gets_the_file_check_without_a_crossref_lookup(self, tmp_path, monkeypatch):
        monkeypatch.setattr(fpd, "_title_for",
                            lambda *a, **k: pytest.fail("no title lookup for a PMID"))
        save = tmp_path / "123.pdf"
        save.write_bytes(b"%PDF-1.7 whatever")
        assert fpd._accept_downloaded_pdf(str(save), "pmid:123", "https://p.example/a")

    def test_datacite_route_refuses_a_login_wall(self, tmp_path, monkeypatch):
        class Response:
            status_code = 200

            def json(self):
                return {"data": {"attributes": {"url": "https://repo.example/item.pdf"}}}

        monkeypatch.setattr(fpd.requests, "get", lambda *a, **k: Response())
        monkeypatch.setattr(fpd, "try_download", _serve(LOGIN_WALL))
        save = tmp_path / "rec.pdf"
        assert not fpd.try_datacite_fallback.__wrapped__("10.5281/zenodo.1", str(save))
        assert not save.exists()

    def test_datacite_candidates_skip_other_works(self):
        urls = fpd._collect_datacite_candidate_urls({"relatedIdentifiers": [
            {"relationType": "IsCitedBy", "relatedIdentifier": "https://other.example/citing"},
            {"relationType": "References", "relatedIdentifier": "https://other.example/cited"},
            {"relationType": "IsSupplementTo", "relatedIdentifier": "https://other.example/parent"},
            {"relationType": "IsVersionOf", "relatedIdentifier": "https://self.example/v1"},
            {"relationType": "IsIdenticalTo", "relatedIdentifier": "https://self.example/copy"},
        ]})
        assert urls == ["https://self.example/v1", "https://self.example/copy"]

    def test_landing_that_is_a_pdf_is_judged(self, tmp_path, monkeypatch):
        monkeypatch.setattr(fpd.requests, "get", lambda *a, **k: _PdfLanding(LOGIN_WALL))
        save = tmp_path / "rec.pdf"
        assert not fpd.try_landing_page_pdf_fallback.__wrapped__(
            "10.1/x", "https://p.example/landing", str(save))
        assert not save.exists()
        assert not (tmp_path / "rec.pdf.part").exists()

    def test_landing_that_is_this_papers_pdf_is_kept(self, tmp_path, monkeypatch):
        monkeypatch.setattr(fpd.requests, "get", lambda *a, **k: _PdfLanding(b"%PDF-1.7 body"))
        monkeypatch.setattr(fpd, "_accept_downloaded_pdf", lambda *a, **k: True)
        save = tmp_path / "rec.pdf"
        assert fpd.try_landing_page_pdf_fallback.__wrapped__(
            "10.1/x", "https://p.example/landing", str(save))
        assert save.read_bytes() == b"%PDF-1.7 body"
        assert not (tmp_path / "rec.pdf.part").exists()


class _Stream:
    def __init__(self, chunks, fail=False):
        self._chunks, self._fail = chunks, fail

    def iter_content(self, n=8192):
        yield from self._chunks
        if self._fail:
            raise ConnectionError("cut off")

def test_interrupted_stream_leaves_no_partial_pdf(tmp_path):
    save = str(tmp_path / "rec.pdf")
    with pytest.raises(ConnectionError):
        fpd._stream_pdf_to(_Stream([b"%PDF-1.4 ", b"x" * 100], fail=True),
                           save, "https://p.example/a.pdf", require_magic=False)
    assert not os.path.exists(save)
    assert not os.path.exists(save + ".part")

def test_octet_stream_without_magic_writes_nothing(tmp_path):
    save = str(tmp_path / "rec.pdf")
    assert not fpd._stream_pdf_to(_Stream([b"PK\x03\x04zip"]), save,
                                  "https://p.example/a", require_magic=True)
    assert not os.path.exists(save)

def test_html_saved_as_pdf_is_discarded(tmp_path, monkeypatch):
    monkeypatch.setattr(fpd, "_print_yellow_warning", lambda *a, **k: None)
    save = tmp_path / "rec.pdf"
    save.write_bytes(b"<!DOCTYPE html><html>Please sign in</html>")
    assert not fpd._accept_downloaded_pdf(str(save), "10.1/x", "https://p.example/a")
    assert not save.exists()

def test_xml_at_xml_path_is_still_accepted(tmp_path):
    save = tmp_path / "rec.xml"
    save.write_bytes(b"<article/>")
    assert fpd._accept_downloaded_pdf(str(save), "10.1/x")


AGECON_COVER = ["Give to AgEcon Search",
                "This document is discoverable and free to researchers across the",
                "globe due to the work of AgEcon Search.",
                "Papers downloaded from AgEcon Search may be used for non-commercial",
                "purposes and personal study only."]


def _paged_pdf(tmp_path, name, *pages):
    """A PDF with exactly these pages, each a list of lines ([] = a scan)."""
    fitz = pytest.importorskip("fitz")
    document = fitz.open()
    for lines in pages:
        page = document.new_page()
        for n, line in enumerate(lines):
            page.insert_text((40, 60 + 14 * n), line, fontsize=9)
    path = tmp_path / name
    document.save(str(path))
    return str(path)


class TestTextThatSaysNothing:
    """The right papers one OpenAlex batch deleted as different documents."""

    PAPER = "Trade policy and the Third World metropolis"
    PAPER_DOI = "10.1016/0304-3878(95)00055-0"
    #: How NBER w7771 extracts: control codes and symbols, some letters.
    UNDECODABLE = "\x03\x04 !\"#$ \x05\x06%&'( ab \x07\x08)*+ cde \x0e\x0f,-. "

    def test_a_font_that_does_not_decode_is_unreadable_not_wrong(self, monkeypatch):
        monkeypatch.setattr(pdf_identity, "_read_text",
                            lambda *a, **k: self.UNDECODABLE * 80 + "words " * 100)
        monkeypatch.setattr(pdf_identity._Reader, "has_trailer", lambda self: True)
        verdict = verify_pdf_identity(b"%PDF", self.PAPER_DOI, self.PAPER)
        assert verdict.state == UNREADABLE

    @pytest.mark.parametrize("text", [
        PROSE[0] * 5, "\u0394x \u2264 \u03b1\u00b2 \u2211 \u222b f(x)dx = \u221e " * 30,
        "\u042d\u0444\u0444\u0435\u043a\u0442 \u0442\u0435\u0440\u0430\u043f\u0438\u0438 " * 30])
    def test_real_writing_and_mathematics_are_not_undecodable(self, text):
        assert pdf_identity._garbled_fraction(text) is None

    def test_a_scan_behind_a_repository_cover_is_unreadable_not_wrong(self, tmp_path):
        path = _paged_pdf(tmp_path, "scan.pdf", AGECON_COVER, [], [])
        assert verify_pdf_identity(path, self.PAPER_DOI, self.PAPER).state == UNREADABLE

    def test_a_repository_cover_does_not_use_up_a_front_page(self, tmp_path):
        series = ["Working Paper Series"] + [
            "The objective of the Institute is to enhance the foundation for growth."] * 8
        path = _paged_pdf(tmp_path, "p4.pdf", AGECON_COVER, series, series,
                          [self.PAPER, "Paul Krugman"])
        assert verify_pdf_identity(path, self.PAPER_DOI, self.PAPER).state == VERIFIED

    def test_a_different_paper_behind_a_repository_cover_is_still_refused(self, tmp_path):
        path = _paged_pdf(tmp_path, "other.pdf", AGECON_COVER,
                          ["Milk quotas in the dairy sector"] + [p[:90] for p in PROSE])
        assert verify_pdf_identity(path, self.PAPER_DOI, self.PAPER).state == WRONG


class TestTheTitleReadByOcr:
    TITLE = "The size of the proton"
    DOI = "10.1038/nature09250"

    def _recheck(self, monkeypatch, tmp_path, pages, verdict=None):
        monkeypatch.setattr(pdf_identity, "ocr_pages", lambda source, wanted: iter(pages))
        path = _pdf(tmp_path, "o.pdf", [])
        verdict = verdict or pdf_identity.IdentityVerdict(UNREADABLE, "no text")
        return pdf_identity.recheck_by_ocr(verdict, path, self.DOI, self.TITLE)

    def test_a_title_on_the_page_image_verifies(self, monkeypatch, tmp_path):
        verdict = self._recheck(monkeypatch, tmp_path, ["LETTERS\nThe size of\nthe prot0n\nR. Pohl"])
        assert verdict.state == VERIFIED and verdict.signals == ["title-by-ocr"]

    def test_the_titles_words_scattered_over_the_page_do_not(self, monkeypatch, tmp_path):
        """The paper's own supplement, which OCR first took for the paper."""
        page = ("2S-2P splitting in muonic hydrogen. The relation between the transition "
                "energy and the charge radius. " + "Detailed calculation of corrections. " * 5
                + "The size correction. " + "Of these terms some are recalculated. " * 5
                + "As the proton has a magnetic moment.")
        verdict = self._recheck(monkeypatch, tmp_path, [page])
        assert verdict.state == UNREADABLE and "OCR" in verdict.reason

    def test_it_settles_a_printed_doi_whose_title_is_not_text(self, monkeypatch, tmp_path):
        wrong = pdf_identity.IdentityVerdict(WRONG, "x", [pdf_identity.DOI_WITHOUT_TITLE])
        assert self._recheck(monkeypatch, tmp_path, [self.TITLE], wrong).state == VERIFIED

    def test_a_clean_text_layer_that_is_not_what_the_page_shows(self, monkeypatch, tmp_path):
        """10.1101/gad.1.7.672 extracts as "E1ectr0ph0ret1c 5eparat10n"."""
        wrong = pdf_identity.IdentityVerdict(WRONG, "x")
        assert self._recheck(monkeypatch, tmp_path, [self.TITLE], wrong).state == VERIFIED

    def test_a_partial_title_does_not_overturn_a_plain_refusal(self, monkeypatch, tmp_path):
        wrong = pdf_identity.IdentityVerdict(WRONG, "x")
        page = ["Notes on the size of the pion"]
        assert self._recheck(monkeypatch, tmp_path, page, wrong).state == WRONG
        assert self._recheck(monkeypatch, tmp_path, page).state == VERIFIED

    def test_a_bound_scan_is_read_past_its_cover_and_endpapers(self, monkeypatch, tmp_path):
        pages = ["", "", "MIT LIBRARIES", "", "", "", self.TITLE]
        monkeypatch.setattr(pdf_identity, "ocr_pages",
                            lambda source, wanted: (pages[i] for i in wanted))
        path = _pdf(tmp_path, "bound.pdf", [])
        for state, expected in ((UNREADABLE, VERIFIED), (WRONG, WRONG)):
            verdict = pdf_identity.IdentityVerdict(state, "x")
            assert pdf_identity.recheck_by_ocr(
                verdict, path, self.DOI, self.TITLE).state == expected

    def test_a_placeholder_title_is_not_looked_for(self, monkeypatch, tmp_path):
        monkeypatch.setattr(pdf_identity, "ocr_pages", lambda *a: iter(["Review Article"]))
        verdict = pdf_identity.IdentityVerdict(UNREADABLE, "x")
        path = _pdf(tmp_path, "p.pdf", [])
        assert pdf_identity.recheck_by_ocr(verdict, path, self.DOI, "Review Article") is verdict

    def test_without_tesseract_the_verdict_stands(self, monkeypatch, tmp_path):
        monkeypatch.setattr("shutil.which", lambda name: None)
        verdict = pdf_identity.IdentityVerdict(UNREADABLE, "no text")
        path = _pdf(tmp_path, "n.pdf", [])
        assert pdf_identity.recheck_by_ocr(verdict, path, self.DOI, self.TITLE) is verdict


class TestARejectedPurchase:
    """A PDF that was paid for is moved aside, not deleted, when refused."""

    URL = "https://content.openalex.org/works/W1.pdf"

    @pytest.fixture(autouse=True)
    def _run(self, monkeypatch):
        monkeypatch.setattr(fpd, "_title_for", lambda doi, verbose=False: TITLE)
        for name in ("_REJECTIONS", "_UNVERIFIED_KEPT", "_UNVERIFIED_WHY"):
            monkeypatch.setattr(fpd, name, type(getattr(fpd, name))())

    def _wrong(self, tmp_path):
        return _pdf(tmp_path, "paper.pdf", ["Dietary Guidelines"] + PROSE)

    def test_it_moves_to_rejected_with_its_reason(self, tmp_path, capsys):
        import csv
        path = self._wrong(tmp_path)
        assert not fpd._accept_downloaded_pdf(path, DOI, self.URL, keep_rejected=True)
        assert not os.path.exists(path)
        assert (tmp_path / "rejected" / "paper.pdf").exists()
        with open(tmp_path / "rejected" / "rejected.csv", newline="") as f:
            row, = csv.DictReader(f)
        assert row["doi"] == DOI and row["source_url"] == self.URL and TITLE[:20] in row["reason"]
        capsys.readouterr()
        fpd._report_rejections()
        out = capsys.readouterr().out
        assert "1: neither the DOI nor the title" in out and str(tmp_path / "rejected") in out

    def test_a_free_download_is_still_deleted(self, tmp_path):
        assert not fpd._accept_downloaded_pdf(self._wrong(tmp_path), DOI, self.URL)
        assert not (tmp_path / "rejected").exists()

    def _offer(self, monkeypatch, tmp_path):
        asked = []
        monkeypatch.setattr(fpd, "resolve_identifier_to_doi", lambda i, verbose=False: i)
        monkeypatch.setattr(fpd, "_buy_from_openalex",
                            lambda failed, *a, **k: asked.extend(failed) or [])
        got = fpd._offer_openalex_content(
            [DOI, "10.1/new"], lambda doi: str(tmp_path / ("paper.pdf" if doi == DOI else "new.pdf")))
        return got, asked

    def test_it_is_not_offered_for_sale_twice(self, tmp_path, monkeypatch):
        fpd._accept_downloaded_pdf(self._wrong(tmp_path), DOI, self.URL, keep_rejected=True)
        assert self._offer(monkeypatch, tmp_path) == ([], ["10.1/new"])
        assert (tmp_path / "rejected" / "paper.pdf").exists()
        assert not (tmp_path / "paper.pdf").exists()

    def test_it_is_recovered_free_once_the_check_accepts_it(self, tmp_path, monkeypatch):
        (tmp_path / "rejected").mkdir()
        _pdf(tmp_path / "rejected", "paper.pdf", [TITLE] + PROSE)
        assert self._offer(monkeypatch, tmp_path) == ([DOI], ["10.1/new"])
        assert (tmp_path / "paper.pdf").exists()
        assert not (tmp_path / "rejected" / "paper.pdf").exists()

    def test_an_unreadable_pdf_is_not_blamed_on_crossref(self, tmp_path, monkeypatch, capsys):
        monkeypatch.setattr(pdf_identity, "ocr_pages", lambda *a: iter(()))
        path = _pdf(tmp_path, "scan.pdf", [""])
        assert fpd._accept_downloaded_pdf(path, DOI, self.URL, keep_rejected=True)
        capsys.readouterr()
        fpd._report_unverified_keeps()
        out = capsys.readouterr()
        assert "no readable text" in out.out + out.err
        assert "Crossref" not in out.out + out.err


class TestARetitledArxivCopy:
    """10.1038/nature13171: published under a title its arXiv copy never had."""

    NATURE_DOI = "10.1038/nature13171"
    NATURE_TITLE = ("Superconducting quantum circuits at the surface code "
                    "threshold for fault tolerance")
    STAMP = "arXiv:1402.4848v1  [quant-ph]  19 Feb 2014"
    PRINTED = "Logic gates poised for error corrected computing with qubits"

    @staticmethod
    def _arxiv_says(monkeypatch, answer):
        asked = []
        monkeypatch.setattr("fetchpdf.retrieval.resolve.arxiv_declared_dois",
                            lambda arxiv_id: asked.append(arxiv_id) or answer)
        return asked

    @pytest.fixture(autouse=True)
    def _no_journal_ref(self, monkeypatch):
        monkeypatch.setattr("fetchpdf.retrieval.resolve.arxiv_journal_ref", lambda arxiv_id: "")

    def _recheck(self, path):
        first = verify_pdf_identity(path, self.NATURE_DOI, self.NATURE_TITLE)
        assert first.state == WRONG
        return pdf_identity.recheck_by_arxiv_stamp(
            first, path, self.NATURE_DOI, self.NATURE_TITLE)

    def test_it_is_accepted_when_arxiv_names_the_doi(self, tmp_path, monkeypatch):
        asked = self._arxiv_says(monkeypatch, {self.NATURE_DOI})
        path = _pdf(tmp_path, "a.pdf", [self.STAMP, self.PRINTED] + PROSE)
        assert self._recheck(path).state == VERIFIED
        assert asked == ["1402.4848"]

    @pytest.mark.parametrize("declared", [set(), {"10.1038/another"}])
    def test_it_is_refused_when_arxiv_names_no_or_another_doi(
            self, tmp_path, monkeypatch, declared):
        self._arxiv_says(monkeypatch, declared)
        path = _pdf(tmp_path, "b.pdf", [self.STAMP, self.PRINTED] + PROSE)
        assert self._recheck(path).state == WRONG

    NATURE_RECORD = {"journal": "Nature", "volume": "508", "page": "500-503", "year": "2014"}

    @pytest.mark.parametrize("journal_ref, declared, state", [
        ("Nature 508, 500 - 503 (2014)", set(), VERIFIED),
        ("Nature 508, 500 - 503 (2014)", {"10.1038/another"}, WRONG),
        ("Nature 508, 499 (2014)", set(), WRONG),
        ("Phys. Rev. B 508, 500 (2014)", set(), WRONG),
        ("", set(), WRONG),
    ])
    def test_arxivs_journal_citation_stands_in_for_a_doi_it_does_not_list(
            self, tmp_path, monkeypatch, journal_ref, declared, state):
        """10.1038/nature01475, whose arXiv record has a citation and no DOI."""
        self._arxiv_says(monkeypatch, declared)
        monkeypatch.setattr("fetchpdf.retrieval.resolve.arxiv_journal_ref",
                            lambda arxiv_id: journal_ref)
        path = _pdf(tmp_path, "j.pdf", [self.STAMP, self.PRINTED] + PROSE)
        first = verify_pdf_identity(path, self.NATURE_DOI, self.NATURE_TITLE)
        assert pdf_identity.recheck_by_arxiv_stamp(
            first, path, self.NATURE_DOI, self.NATURE_TITLE,
            record=self.NATURE_RECORD).state == state

    @pytest.mark.parametrize("line", [
        "[12] R. Barends et al., arXiv:1402.4848v1 [quant-ph] 19 Feb 2014",
        "arXiv:1402.4848",
        "arXiv:1402.4848v1 [quant-ph], see also",
    ])
    def test_a_citation_of_the_preprint_is_not_a_stamp(self, tmp_path, monkeypatch, line):
        asked = self._arxiv_says(monkeypatch, {self.NATURE_DOI})
        path = _pdf(tmp_path, "c.pdf", [self.PRINTED, line] + PROSE)
        assert self._recheck(path).state == WRONG
        assert asked == []

    def test_a_pre_2007_stamp_is_read(self, tmp_path):
        path = _pdf(tmp_path, "d.pdf", ["arXiv:hep-ex/9503002v2  3 Mar 1995"] + PROSE)
        assert pdf_identity.stamped_arxiv_id(path) == "hep-ex/9503002"

    def test_a_stamp_alone_on_an_artwork_cover_is_read(self, tmp_path):
        """10.1088/1361-6471/abbd48: the stamp is all the text page 1 has."""
        path = _pdf(tmp_path, "g.pdf", ["arXiv:2008.04323v1  [astro-ph.HE]  10 Aug 2020"])
        assert pdf_identity.stamped_arxiv_id(path) == "2008.04323"

    def test_the_file_is_kept_unverified_when_arxiv_is_unreachable(
            self, tmp_path, monkeypatch):
        self._arxiv_says(monkeypatch, None)
        monkeypatch.setattr(fpd, "_title_for", lambda doi, verbose=False: self.NATURE_TITLE)
        path = _pdf(tmp_path, "e.pdf", [self.STAMP, self.PRINTED] + PROSE)
        assert fpd._accept_downloaded_pdf(path, self.NATURE_DOI)
        assert self.NATURE_DOI in fpd.unverified_records()
        assert os.path.exists(path)

    def test_the_download_path_keeps_it(self, tmp_path, monkeypatch):
        self._arxiv_says(monkeypatch, {self.NATURE_DOI})
        monkeypatch.setattr(fpd, "_title_for", lambda doi, verbose=False: self.NATURE_TITLE)
        path = _pdf(tmp_path, "f.pdf", [self.STAMP, self.PRINTED] + PROSE)
        assert fpd._accept_downloaded_pdf(path, self.NATURE_DOI)


def test_arxiv_declared_dois_reads_the_record_and_never_caches_a_failure(monkeypatch):
    from fetchpdf.retrieval import resolve

    monkeypatch.setattr(resolve, "_ARXIV_DOIS_MEMO", {})
    monkeypatch.setattr(resolve, "_ARXIV_JOURNAL_REFS", {})
    monkeypatch.setattr("fetchpdf.retrieval.ratelimit.HostRateLimiter.acquire",
                        lambda self, host: 0.0)
    monkeypatch.setattr("fetchpdf.retrieval.ratelimit.HostRateLimiter.penalize",
                        lambda self, host, seconds: None)

    class Reply:
        def __init__(self, status, body=b""):
            self.status_code, self.content = status, body

    feed = (b'<feed xmlns="http://www.w3.org/2005/Atom"><entry>'
            b'<id>http://arxiv.org/abs/1402.4848v1</id>'
            b'<x:doi xmlns:x="http://arxiv.org/schemas/atom">10.1038/NATURE13171 10.1/erratum'
            b'</x:doi><x:journal_ref xmlns:x="http://arxiv.org/schemas/atom">Nature 508,\n 500'
            b'</x:journal_ref></entry></feed>')
    replies = [Reply(429), Reply(503), Reply(200, feed)]
    monkeypatch.setattr("requests.get", lambda *a, **k: replies.pop(0))
    assert resolve.arxiv_declared_dois("1402.4848") is None
    assert resolve.arxiv_declared_dois("1402.4848v1") == {"10.1038/nature13171", "10.1/erratum"}
    assert resolve.arxiv_declared_dois("1402.4848") == {"10.1038/nature13171", "10.1/erratum"}
    assert resolve.arxiv_journal_ref("1402.4848v1") == "Nature 508, 500"


class TestARetitledPaperByTheSameAuthors:
    """10.1073/pnas.1920039117 was posted as "How neurons move during action
    potentials": no signal but its seven authors."""

    TITLE = ("High-speed interferometric imaging reveals dynamics of neuronal "
             "deformation during the action potential")
    RECORD = {"authors": ["Ling", "Boyle", "Zuckerman", "Palanker"]}
    BYLINE = "Tong Ling1,2, Kevin C. Boyle3, Valentina Zuckerman1 and Daniel Palanker1"

    def _judge(self, tmp_path, lines, record=None, pages=""):
        path = _pdf(tmp_path, "r.pdf", lines + PROSE)
        first = verify_pdf_identity(path, DOI, self.TITLE, pages=pages)
        return pdf_identity.recheck_by_authors(first, path, record or self.RECORD, pages=pages)

    def test_it_is_kept_but_never_verified(self, tmp_path):
        verdict = self._judge(tmp_path, ["How neurons move", self.BYLINE])
        assert verdict.state == pdf_identity.NO_REFERENCE
        assert verdict.signals == [pdf_identity.AUTHORS_ONLY]

    @pytest.mark.parametrize("heading", [
        "Supplementary Information", "Online Appendix for the paper", "SUPPORTING INFORMATION"])
    def test_a_supplement_carries_the_authors_and_is_still_refused(self, tmp_path, heading):
        assert self._judge(tmp_path, [heading, self.BYLINE]).state == WRONG

    def test_a_paper_that_mentions_its_supplement_is_not_one(self, tmp_path):
        body = ["A line of the introduction."] * 14 + [
            "and Y axes (Supplementary Information). We benchmark X and Y axis gates"]
        verdict = self._judge(tmp_path, ["How neurons move", self.BYLINE] + body)
        assert verdict.state == pdf_identity.NO_REFERENCE

    @pytest.mark.parametrize("authors", [
        ["Ling"],                                       # one shared author is no fingerprint
        ["Ling", "Boyle", "Ortiz", "Nakamura"],         # half the team
        ["Ling", "Boyle", "Zuckerman", "Palanker"] * 10,  # a collaboration's list
        []])
    def test_too_few_too_many_or_other_authors_do_not_count(self, tmp_path, authors):
        verdict = self._judge(tmp_path, ["How neurons move", self.BYLINE], {"authors": authors})
        assert verdict.state == WRONG

    def test_a_fragment_is_still_refused(self, tmp_path):
        verdict = self._judge(tmp_path, ["How neurons move", self.BYLINE], pages="100-139")
        assert verdict.state == WRONG

    def test_accented_names_match_however_they_extract(self):
        words = pdf_identity._name_words
        assert words("Barna\u00b4s1,2") == words("Barna\u015b")
        assert set(words("V. Mart\u00b4\u0131n-Mayor")) >= {"mayor"}

    def test_only_a_paid_download_is_kept_on_its_authors(self, tmp_path, monkeypatch, capsys):
        """A free route has more candidates to try, and must go on to them."""
        monkeypatch.setattr(fpd, "_title_for", lambda doi, verbose=False: self.TITLE)
        monkeypatch.setattr(fpd, "_record_for", lambda doi, verbose=False: self.RECORD)
        monkeypatch.setattr(pdf_identity, "ocr_pages", lambda *a: iter(()))
        for name in ("_REJECTIONS", "_UNVERIFIED_KEPT", "_UNVERIFIED_WHY"):
            monkeypatch.setattr(fpd, name, type(getattr(fpd, name))())
        lines = ["How neurons move", self.BYLINE] + PROSE
        assert not fpd._accept_downloaded_pdf(_pdf(tmp_path, "free.pdf", lines), DOI)
        assert fpd._accept_downloaded_pdf(_pdf(tmp_path, "paid.pdf", lines), DOI,
                                          keep_rejected=True)
        capsys.readouterr()
        fpd._report_unverified_keeps()
        assert "the authors match but the title does not" in capsys.readouterr().out


class TestAShortFileThatIsTheWholePaper:
    def test_first_and_last_folios_outweigh_the_page_count(self, tmp_path):
        """10.2144/01303st06: five pages, numbered 544 to 554 around the adverts."""
        path = _paged_pdf(tmp_path, "tev.pdf", [TITLE, *PROSE, "544 BioTechniques"], ["x"], ["x"],
                          ["x"], ["References", "554 BioTechniques Vol. 30, No. 3 (2001)"])
        assert verify_pdf_identity(path, DOI, TITLE, pages="544-554").state == VERIFIED
        assert verify_pdf_identity(path, DOI, TITLE, pages="544-564").state == TRUNCATED

    def test_a_one_page_preview_that_prints_the_range_is_a_fragment(self, tmp_path):
        path = _paged_pdf(tmp_path, "one.pdf", ["Anim. Behav., 1989, 37, 850-859", TITLE, *PROSE])
        assert verify_pdf_identity(path, DOI, TITLE, pages="850-859").state == TRUNCATED

    @pytest.mark.parametrize("stamp, pages, state", [
        (True, "1-10", VERIFIED), (False, "1-10", TRUNCATED), (True, "1-20", TRUNCATED)])
    def test_an_arxiv_manuscript_may_be_shorter_than_print(self, tmp_path, stamp, pages, state):
        top = ["arXiv:cond-mat/9906076v2  23 Nov 1999"] if stamp else []
        path = _paged_pdf(tmp_path, "m.pdf", top + [TITLE, *PROSE], ["x"], ["x"], ["x"])
        assert verify_pdf_identity(path, DOI, TITLE, pages=pages).state == state


@pytest.mark.parametrize("title, placeholder", [
    ("Review Article", True), ("ARTICLE", True), ("Untitled", True),
    ("Review of Particle Physics", False), ("Paper money", False), ("Editorial", False)])
def test_a_title_that_names_a_section_identifies_nothing(tmp_path, title, placeholder):
    path = _pdf(tmp_path, "s.pdf", ["Studies of hadronic event structure"] + PROSE)
    verdict = verify_pdf_identity(path, DOI, title)
    assert (verdict.state == pdf_identity.NO_REFERENCE) is placeholder
