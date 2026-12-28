"""Is this PDF the paper we asked for?

T2 has had an identity check since the beginning: `validate._citation_doi_mismatch`
refuses a page that declares a different article. T5 had `%PDF` and a 1 KiB
floor, which is not an identity check -- it is a file-type check wearing one.

10.1111/all.14949 is what that cost. Unpaywall's only OA copy for that record
is a landing page, so the chain scraped it; the article's own PDF was behind a
bot wall, the next candidate 404ed, and the third was a genuine
`application/pdf` -- the USDA's 164-page *Dietary Guidelines for Americans*,
which the paper CITES. It was written out as an 11-page Wiley allergy paper,
alongside the correct XML for that same record, fetched in the same walk,
without either being compared to the other.

The rule this module enforces is one the codebase already states twice, and had
never applied to a PDF:

    ONLY this paper's own material. A dataset the paper CITES belongs to
    somebody else and must not be collected.
        -- llm_agent_retrieval, on datasets

    a later, less trustworthy source cannot quietly redirect retrieval to a
    different paper.
        -- IdentifierSet.learn, on identifiers

Only VERIFIED accepts. The other states all reject, but they are kept distinct
because the *reason* has to be honest: "this is a different paper" is a bug
signal, "this document has no text layer" is a corpus-quality signal, and "no
PDF reader is installed" is a broken install. Collapsing them into one refusal
would hide all three behind whichever is most common.
"""

import os
import re
import unicodedata
from typing import List, Optional

from ._util import matched_fraction, normalise_doi, squash, strip_title_markup
from .pdf_text import (
    engine_status,
    ocr_pages,
    pdf_metadata,
    pdf_page_count,
    pdf_text,
    pdf_text_from_bytes,
)

#: Verdict states. Only the first accepts.
VERIFIED = "verified"          # positive evidence this is the requested paper
WRONG = "wrong_article"        # positive evidence it is a DIFFERENT paper
UNREADABLE = "unreadable"      # engine present, no usable text layer
NO_REFERENCE = "no_reference"  # nothing to compare against -- no DOI hit, no title
NO_ENGINE = "no_engine"        # no PDF reader; the CLI refuses to start in this state
TRUNCATED = "truncated"        # this article, but only a fragment of it
WALL = "access_wall"           # the publisher's access wall or preview page, not the article

#: Phrases that mean the PDF is a publisher's access wall, preview or cover
#: sheet rendered to PDF, not the article. Checked BEFORE identity, because a
#: wall page carries the right DOI and title. Distinct from validate.py's
#: _PAYWALL_SIGNATURES, which are written against HTML.
#:
#: Measured 2026-10-01 on all 19,816 corpus PDFs (first DOI_PAGES pages): one
#: hit, a ScienceDirect "Article preview" page saved as an 11-page PDF
#: (abstract and references only) -- a true positive; no real article matched.
PDF_WALL_SIGNATURES = (
    "purchase pdf",
    "access through your institution",
    "this content is only available via pdf",
    "log in to view the full text",
    "your institution does not have access",
    "to read this article in full you will need to make a payment",
    "sign in to download",
)

#: Pages read from the front of the document. Capped in both directions: enough
#: to clear a cover sheet, few enough that a 164-page report's own bibliography
#: cannot supply the requested DOI and fake a match. (The Dietary Guidelines PDF
#: does not cite this paper, but the general shape -- a long document that
#: happens to contain the DOI somewhere -- is exactly what an uncapped read
#: would fall for.)
#:
#: The title gets the same three pages as the DOI. A book chapter or a
#: publisher's sample deposited as a preprint opens with a cover image and a
#: contents list, and prints its own title only on page 3: 10.31234/osf.io/2tqep
#: is a cover with no text layer, then "Contents", then "This is a sample
#: chapter from <title>". Read to two pages it was refused as a different
#: document; read to three it verifies on the exact title.
DOI_PAGES = 3
TITLE_PAGES = 3

#: How much of the title must survive on the page, summed across matching runs
#: of at least a few characters -- deliberately gap-tolerant, so one substituted
#: character (a Greek letter typeset in a Latin face) cannot halve the score.
#: Measured on the record that motivated this module: the real title, broken
#: across three lines and hyphenated at the break, scores 1.00 against page 1;
#: the USDA report's title scores 0.11. Nothing lands near 0.85 by accident.
TITLE_BLOCK_MIN = 0.85

#: The same, for the title printed on the front pages, which is looser because
#: a preprint's title drifts between versions while the paper stays the same.
#: Three OSF/PsyArXiv PDFs that were the right work were refused at 0.85:
#: 10.31219/osf.io/jnk78 (0.68: Crossref appends "Stage 1 report: In-Principle
#: Acceptance for the Journal Memory." to the printed title),
#: 10.31234/osf.io/dfex3 (0.77: retitled "...mind wandering using tDCS?" to
#: "...mind-wander by transcranial direct current stimulation") and
#: 10.1037/mot0000271's preprint (0.84: "implicit motive development" became
#: "the motivational brain"). The floor sits above the highest front-page score
#: any hand-confirmed wrong file reached across 47 of them from two corpora,
#: 0.62 (see TITLE_BLOCK_PARTIAL) -- a margin of three points, so a wrong file
#: that clears it should be reported, not absorbed by lowering this further.
#: The embedded-title and cover-sheet checks keep TITLE_BLOCK_MIN.
TITLE_ON_PAGE_MIN = 0.65

#: A PDF shorter than this fraction of the pages the record spans is a preview
#: or a supplement, not the article -- even though it carries the article's own
#: DOI and title, which is exactly why the identity signals pass it.
#:
#: Measured over 456 verified-correct inbox PDFs with a usable page range: the
#: ratios run 0.22, 0.31, 0.33, 0.33, 0.42 and then jump to 0.73, so 0.5 sits in
#: open space rather than on a slope. All five below it were genuinely not the
#: article -- two publisher first-page previews cut off mid-sentence, two figure
#: supplements, and an open-practices disclosure form ending in "Signature:".
TRUNCATION_RATIO = 0.5

#: A PDF holding less than this share of the text the SAME record's structured
#: full text holds is a fragment of it. Independent of page metadata entirely,
#: which is what makes it the better of the two truncation signals when both
#: apply. Measured on records where a PDF and a structured copy were both
#: retrieved: complete PDFs scored 0.98, 1.02, 1.04, and a two-page Brill
#: preview of a thirty-two-page article scored 0.07.
FRAGMENT_TEXT_RATIO = 0.5

#: How far back from the end of the file to look for the %%EOF trailer. Every
#: conforming PDF ends with one, and an incremental update leaves several, so
#: this searches a window rather than comparing the final bytes.
#:
#: Measured over 381 real corpus PDFs above the 1 KiB floor (cerebrolysin, the
#: FMT working corpus, the Litvak benchmark): the marker sits 6 bytes from the
#: end at the median, 7 at the 95th percentile, and 7 at the worst case. 4 KiB
#: is roughly 580x that worst case, which is the room a server needs to append
#: junk after the trailer without costing us a correct paper. On the same 381
#: the check has a 0.00% false-positive rate.
TRAILER_TAIL_BYTES = 4096

#: Below this many expected pages the ratio is too noisy to act on: a 3-page
#: record delivered as 1 page may be an abstract-only DOI, a letter, or correct.
TRUNCATION_MIN_PAGES = 4

#: A title match too weak to stand alone, but not nothing. Combined with an
#: independent structural signal -- the page count -- it is enough. Both halves
#: are required precisely because either alone is unsafe: measured across 47
#: hand-confirmed wrong files from two corpora, the highest partial title match
#: was 0.62 and the highest that ALSO matched on page count was 0.47.
TITLE_BLOCK_PARTIAL = 0.55

#: Below this, the document's *embedded* title is not merely unmatched -- it is
#: affirmatively about something else, which is what lets us say WRONG rather
#: than "could not tell".
TITLE_BLOCK_FOREIGN = 0.30

#: A front-matter read is short by nature, so the whole-document floor in
#: pdf_text would misreport a legitimately brief title page as "no text layer".
MIN_FRONT_CHARS = 200

#: Below this much squashed text across the front pages, the document has not
#: said enough for "it does not match" to mean "it is a different paper".
LEGIBLE_FRONT_CHARS = 400

#: A cover sheet, a licence page or a trailing blank can legitimately pad a
#: scan beyond its printed page range. Fewer pages than the range, or many
#: more, is a different document.
PAGE_COUNT_SLACK = 2

#: Corroboration needs a page range long enough to be a fingerprint. See
#: `_page_count_corroborates`.
PAGE_COUNT_MIN_SPAN = 2

#: A text layer can be long and still say nothing. 10.1192/bjp.173.6.475, as
#: served by two shadow libraries, is a 1998 scan stored rotated 180 degrees
#: whose OCR was run on the upside-down image: page 1 extracts as "snjiA ...
#: sXesse jaqjO JOJ SUOIJE3lJS3AUI" ("Virus ... assays" read upside down).
#: Thousands of characters, so it cleared LEGIBLE_FRONT_CHARS, matched neither
#: DOI nor title, and was deleted as a different article -- the right paper.
#:
#: The tell is word SHAPE, which no language produces: case flipping inside a
#: word ("jaqjO", "sXesse") and digits wedged between mixed-case letters
#: ("SUOIJE3lJS3AUI" is all caps and passes; "Su0iJe3lj" does not). It is
#: deliberately not a vocabulary test -- a stopword ratio was tried first and
#: scored legible Russian, Ukrainian and Turkish papers BELOW the garbled scan.
#:
#: Measured 2026-11-19 over the first three pages of 3,964 corpus PDFs: the
#: bulk near zero, then a dirty-but-legible 1997 conference OCR at 0.20 (its
#: words are damaged, not upside down), and the upside-down scan alone at
#: 0.43. 0.30 sits in the open space between the two.
GARBLED_MIN = 0.30

#: Fewer words than this and the shape fraction is noise.
GARBLED_MIN_WORDS = 50

#: The other way a text layer says nothing: a font with no character map, so the
#: page looks perfect and extracts as control codes and symbols. NBER working
#: papers of about 2000 do this (w7771, w8072, w8365), and all three were deleted
#: as different papers. The share of such characters over the front three pages
#: was 0.34-0.40 for them; over 1,185 other PDFs it was 0.007 at the 99th
#: percentile, and 0.17 for the worst that was not itself undecodable.
UNDECODABLE_MIN = 0.20

#: Fewer characters than this and the undecodable share is noise.
UNDECODABLE_MIN_CHARS = 200

#: Phrases on a page a repository puts in FRONT of the paper. It is about the
#: repository, so it is neither read as the paper's text nor counted as one of
#: its front pages. AgEcon Search's used up one of the three, leaving the title
#: on page 4; in front of a scan it was the only text there, and the scan was
#: refused as a different paper on the strength of it. A cover sheet that prints
#: the paper's own title (JSTOR's) must not be listed: it is evidence.
REPOSITORY_COVER_SIGNATURES = (
    "free to researchers across the globe due to the work of agecon search",
)

_WORD_RE = re.compile(r"[^\W_]{3,}")
_DIGIT_INSIDE_WORD_RE = re.compile(r"[^\W\d_]\d+[^\W\d_]")

#: Pages read from the BACK of the document for a cover sheet. HighWire-era
#: journals (BJP via bjp.rcpsych.org among them) append one: the full title,
#: the citation, and "Access the most recent version at DOI: <doi>". Two pages,
#: because a trailing blank sometimes follows it.
COVER_SHEET_PAGES = 2

#: A cover-sheet line shorter than this is too generic ("and", "BJP") to count
#: as a piece of the title. See `_title_fraction_any_order`.
COVER_SHEET_MIN_LINE = 12

_PAGE_RANGE_RE = re.compile(r"^\s*(?:[A-Za-z]*)(\d+)\s*(?:[-–—]\s*(?:[A-Za-z]*)(\d+))?\s*$")

#: S1 on its own is not enough when the front pages are legible and do not carry
#: the title (issue #5). The requested DOI is printed by the paper itself, but
#: also by a paper that CITES it and by the article's own supplementary file:
#: fetch_pdf("10.1037/0022-3514.74.6.1464") wrote 10.5964/meth.7155, whose
#: abstract reads "(IAT; Greenwald et al., 1998. DOI: 10.1037/0022-3514.74.6.1464)",
#: and the Supplementary Information PDF for 10.1038/nature08833 prints
#: "doi: 10.1038/nature08833" on page 1. Measured over 121 cached PDFs whose DOI
#: was found in the text, scoring the Crossref title against the front two pages:
#: the citing paper 0.52, the supplement 0.64, a line-numbered medRxiv preprint
#: (correct) 0.76, the other 118 correct papers >= 0.97. 0.70 sits in the gap; it
#: is narrow, so a page too short to judge (LEGIBLE_FRONT_CHARS) keeps the DOI
#: verdict rather than risk refusing a correct scan.
DOI_TITLE_PAGES = 2
DOI_TITLE_MIN = 0.70

#: The same DOI printed inside an author-year citation -- "Greenwald et al.,
#: 1998. DOI: 10.1037/...", "(Smith & Jones, 2020, https://doi.org/...)" -- is a
#: reference to the paper, not the paper's own masthead. Matched on the text
#: just before the DOI, so it also works when no title is known to compare.
_CITED_BEFORE_DOI_RE = re.compile(
    r"(?:et\s+al\.?|&\s*[a-z][a-z'\-]+|\band\s+[a-z][a-z'\-]+)"   # et al. / & Name / and Name
    r"[\s,]*\(?\s*(?:1[89]|20)\d{2}[a-z]?\s*\)?"                     # , 1998 / (1998) / 2020a
    r"\s*[.,;:]?\s*"
    r"(?:doi\s*[:.]?\s*|(?:https?\s*:\s*//\s*)?(?:dx\s*\.\s*)?doi\s*\.\s*org\s*/\s*)?$",
    re.IGNORECASE,
)
#: How far before the DOI the author-year pattern may end, and how far back a
#: "cite this article" line may start. A paper's own front matter often prints
#: a suggested citation in exactly the cited shape ("Cite this article as: Smith
#: et al., 2021. https://doi.org/..."), and that is the paper's own DOI.
CITED_CONTEXT_CHARS = 80
OWN_CITATION_LINE_CHARS = 400
_OWN_CITATION_RE = re.compile(
    r"cite\s+(?:this|the)\s+(?:article|paper|chapter|work|preprint)|please\s+cite"
    r"|how\s+to\s+cite|citation\s*:|recommended\s+citation|cite\s+as",
    re.IGNORECASE,
)

#: Embedded titles that carry no identity: a converter's leftovers, a filename,
#: a template default. Present in a large minority of real PDFs, and treating
#: them as "declares a different article" would reject correct files.
_GENERIC_TITLE_RE = re.compile(
    r"^(untitled|microsoft word|microsoft powerpoint|document|manuscript"
    r"|paper|article|print|pdf|slide|draft|final|revised|proof|template"
    r"|no title|title)?[\s\-_.]*(document|file|manuscript|copy|version|\d+)?$",
    re.IGNORECASE,
)

#: A scanner or layout tool leaving its output filename in /Title. Says nothing
#: about identity, and reading it as "declares a different article" rejected a
#: correct 1995 scan whose embedded title was "1556.tif".
_FILENAME_TITLE_RE = re.compile(
    r"^[\w \-.]{1,60}\.(tif|tiff|pdf|doc|docx|rtf|qxd|indd|eps|ps|xps|pmd|cdr)$",
    re.IGNORECASE,
)


#: A record title that names a section of the journal, not the paper: Crossref
#: has "Review Article" for 10.1016/s0370-1573(04)00275-3, a 141-page L3 report.
#: It identifies nothing, so it is treated as no title.
_PLACEHOLDER_TITLE_RE = re.compile(
    r"^\W*(?:(?:(?:original|regular|research|review|full|short)\s+)?"
    r"(?:articles?|papers?|communications?)|untitled|no\s+title|title)\W*$",
    re.IGNORECASE,
)

#: Pages OCR reads when the PDF has no usable text at all. More than TITLE_PAGES
#: because a bound library copy opens with its cover, endpapers and stamps: in
#: eleven MIT working papers scanned for the Internet Archive the title came on
#: page 5 or page 7.
OCR_SCAN_PAGES = 7

#: An arXiv copy is a whole manuscript, set tighter than a small-format journal:
#: 10.1023/a:1018607809852 is 48 pages on arXiv and 102 in J. Stat. Phys.
ARXIV_TRUNCATION_RATIO = 1 / 3

#: A file shorter than this cannot show it is complete by its folios: a one-page
#: preview prints the whole range in its header.
FOLIO_MIN_PAGES = 3

#: The authors stand in for a changed title only when there are enough of them
#: to be a fingerprint (two papers cited here share their single author with the
#: wrong file), and few enough to be a team: a collaboration such as L3 prints
#: one list on hundreds of papers.
AUTHORS_MIN = 3
AUTHORS_MAX = 30
AUTHORS_MATCH_MIN = 0.75

#: The signal on a file kept because its authors match and its title does not.
AUTHORS_ONLY = "authors-match-title-differs"
#: The signal when the record's own title is a placeholder.
PLACEHOLDER_TITLE = "placeholder-title"

_SUPPLEMENT_WORDS = (
    r"(?:supplement(?:s|al|ary)?\b|supporting\s+(?:online\s+)?(?:information|material)"
    r"|(?:online|web|internet|technical|data)\s+appendix|reporting\s+(?:summary|checklist))")
_SUPPLEMENT_RE = re.compile(_SUPPLEMENT_WORDS, re.IGNORECASE)
_SUPPLEMENT_HEADING_RE = re.compile(
    r"^[\W\d]*" + _SUPPLEMENT_WORDS + r"[\w \t]{0,20}[\W\d]*$", re.IGNORECASE | re.MULTILINE)
#: Lines at the top of page 1 where any mention of a supplement is its heading.
#: Lower down it is the paper referring to one.
SUPPLEMENT_HEAD_LINES = 12

#: The signal on a WRONG verdict whose PDF prints the DOI as its own but shows no
#: title in its text: a supplement, or a title that is there but not as text.
DOI_WITHOUT_TITLE = "doi-without-title"


class IdentityVerdict:
    """A state, a sentence explaining it, and the signals that fired."""

    def __init__(self, state: str, reason: str, signals: Optional[List[str]] = None):
        self.state = state
        self.reason = reason
        self.signals = signals or []

    @property
    def ok(self) -> bool:
        return self.state == VERIFIED

    def __repr__(self) -> str:
        return "IdentityVerdict({!r}, {!r})".format(self.state, self.reason)


def article_title(ids) -> str:
    """The requested article's title from what resolution already fetched.

    Deliberately not a network call. `BatchResolver.crossref` memoizes the whole
    Crossref message and every DOI record passes through a T1 source that asks
    for it, so by the time a T5 artifact needs judging the title is already in
    hand. Unpaywall's payload carries a second free copy.
    """
    memo = getattr(ids, "memo", None) or {}
    titles = (memo.get("crossref") or {}).get("title") or []
    if titles:
        return str(titles[0])
    return str((memo.get("unpaywall") or {}).get("title") or "")


def article_pages(ids) -> str:
    """The record's printed page range, from the memoised Crossref payload."""
    memo = getattr(ids, "memo", None) or {}
    return str((memo.get("crossref") or {}).get("page") or "")


def record_facts(message) -> dict:
    """What a Crossref work says, beyond its title, that can identify a PDF."""
    message = message or {}
    journal = message.get("container-title") or []
    issued = ((message.get("issued") or {}).get("date-parts") or [[None]])[0]
    return {
        "authors": [str(a["family"]) for a in message.get("author") or [] if a.get("family")],
        "journal": str(journal[0]) if journal else "",
        "volume": str(message.get("volume") or ""),
        "page": str(message.get("page") or message.get("article-number") or ""),
        "year": str(issued[0] or "") if issued else "",
    }


def article_record(ids) -> dict:
    """`record_facts` of the memoised Crossref payload."""
    return record_facts((getattr(ids, "memo", None) or {}).get("crossref"))


def article_arxiv_id(ids) -> str:
    """The record's arXiv id, which resolution derives from the DOI for free."""
    from .resolve import arxiv_id_from_doi

    return str(
        getattr(ids, "arxiv_id", None)
        or arxiv_id_from_doi(getattr(ids, "doi", None))
        or ""
    )


def verify_pdf_identity(source, doi: Optional[str] = None,
                        title: Optional[str] = None,
                        pages: Optional[str] = None,
                        reference_chars: Optional[int] = None,
                        arxiv_id: Optional[str] = None) -> IdentityVerdict:
    """Whether the PDF at `source` (a path, or bytes) is this DOI's paper.

    Signals are checked cheapest-first and the first hit wins. Any one of them
    is enough -- they are alternatives, not a checklist, because the documents
    that legitimately fail one are common: an accepted manuscript carries no
    publisher DOI, and a scanned-then-OCRed page may carry no clean title.
    """
    if engine_status()[0] is None:
        return IdentityVerdict(
            NO_ENGINE,
            "no PDF text engine, so this PDF cannot be checked against the "
            "record it was fetched for",
        )

    title = strip_title_markup(title)
    placeholder = title if _is_placeholder_title(title) else ""
    if placeholder:
        title = ""
    reader = _Reader(source)
    truncated = _truncation_reason(reader, pages, reference_chars)

    text = reader.text(DOI_PAGES)
    if text:
        flat = " ".join(text.lower().split())
        wall = next((phrase for phrase in PDF_WALL_SIGNATURES if phrase in flat), None)
        if wall:
            return IdentityVerdict(
                WALL, "PDF is the publisher's access wall or preview page, not "
                      "the article ({!r} on its first pages)".format(wall))
    if not text:
        corroborated = _page_count_corroborates(reader, pages)
        if corroborated:
            return truncated or IdentityVerdict(
                VERIFIED, corroborated, ["page-count-corroborated"])
        # A file that stops mid-stream is usually one the engine also cannot
        # parse, and both states refuse -- but the REASONS are not equally
        # useful. "The download stopped early" says re-fetch; "no readable text
        # layer" says this is a scan and belongs to OCR. Reporting the second
        # when we can see the first hides the bug signal behind the
        # corpus-quality one, which is the collapse this module's own docstring
        # refuses for the other three states.
        return truncated or IdentityVerdict(
            UNREADABLE,
            "PDF has no readable text layer, so it cannot be checked against "
            "{}".format(doi or "the requested record"),
        )

    squashed_page = squash(text)

    # S1: the requested DOI, printed on the paper. True of essentially every
    # version of record, and squashing means a line break inside it is harmless.
    # Not on its own, though, when the DOI is only cited, or when the front pages
    # are legible and do not carry the title (DOI_TITLE_MIN): then the later
    # signals decide, and a refusal says the DOI was seen and why it did not count.
    doi_discounted = ""
    title_missing = False
    if doi:
        wanted = squash(normalise_doi(doi))
        if wanted and wanted in squashed_page:
            if _doi_only_cited(text, doi):
                doi_discounted = "only inside a citation"
            elif title:
                two_pages_text = reader.text(DOI_TITLE_PAGES) or text
                two_pages = squash(two_pages_text)
                fraction = matched_fraction(squash(title), two_pages)
                # A garbled page cannot carry a title either, so it is "too
                # short to judge" in the sense that matters, and keeps the DOI.
                if (len(two_pages) >= LEGIBLE_FRONT_CHARS
                        and _garbled_fraction(two_pages_text) is None
                        and fraction < DOI_TITLE_MIN):
                    doi_discounted = ("but its front pages carry only {:.0%} of the "
                                      "title".format(fraction))
                    title_missing = True
            if not doi_discounted:
                return truncated or IdentityVerdict(
                    VERIFIED, "requested DOI found in the PDF text", ["doi-in-text"])

    # S1b: the arXiv id, stamped down the margin of every PDF arXiv serves. It
    # is S1 for a class of record that S1 cannot reach and neither can S2-S4:
    # arXiv mints 10.48550/arXiv.* DOIs at DataCite and prints the id, never the
    # DOI, while Crossref -- the only place `article_title` and `article_pages`
    # read from -- has no record of a DataCite DOI at all, so no title and no
    # page range are available either. Every arXiv PDF therefore reached the end
    # of this function with nothing checked and came back NO_REFERENCE, which the
    # engine treats as a refusal: `--get-xml-or-html-and-pdf` on 10.48550/arXiv.2605.04265
    # fetched the PDF, threw it away, and kept only the HTML, contradicting the
    # flag it was asked for.
    #
    # The "arxiv" prefix is required, not decoration. Squashing strips the dot,
    # so the id alone is nine digits ("260504265") and would match a phone
    # number, a grant number or an accession in the front matter; "arXiv:" in
    # front of it is what makes the match mean something. The version suffix is
    # not compared -- v1 and v3 of a paper are the same paper.
    if arxiv_id:
        unversioned = re.sub(r"v\d+$", "", str(arxiv_id).strip())
        stamped = "arxiv" + squash(unversioned)
        if stamped != "arxiv" and stamped in squashed_page:
            return truncated or IdentityVerdict(
                VERIFIED, "arXiv id {} stamped on the PDF".format(unversioned),
                ["arxiv-id-in-text"])

    # S2/S3: the title, on the page. This is what carries accepted manuscripts
    # (nihms-*.pdf), which print the title and not the publisher's DOI.
    if title:
        front = reader.text(TITLE_PAGES) or text
        squashed_front = squash(front)
        wanted_title = squash(title)
        if wanted_title and wanted_title in squashed_front:
            return truncated or IdentityVerdict(
                VERIFIED, "article title found on the front pages", ["title-on-page"])
        fraction = matched_fraction(wanted_title, squashed_front)
        if fraction >= TITLE_ON_PAGE_MIN:
            return truncated or IdentityVerdict(
                VERIFIED,
                "article title matches the front pages ({:.0%} of it)".format(fraction),
                ["title-near-match"],
            )
        # Two weak signals, independent of each other. A badly OCRed scan
        # shreds its own title -- a 1993 Journal of Affective Disorders page
        # extracts as "eatures associat e attempts in rtial replication",
        # scoring 0.62 against a title that is plainly there -- but it cannot
        # also fake being exactly as long as the record it claims to be. Wrong
        # documents fail one or both: a publisher's permissions page is one
        # page like the 1968 abstract it replaced, but scores 0.45, and a
        # registry entry scores 0.62 across six pages where the article spans
        # twenty-six.
        if fraction >= TITLE_BLOCK_PARTIAL and _page_count_corroborates(reader, pages):
            return truncated or IdentityVerdict(
                VERIFIED,
                "article title partly legible ({:.0%}) and the PDF is exactly as "
                "long as this record ({})".format(fraction, pages),
                ["title-partial-with-page-count"],
            )

    # Whether the front pages SAID anything: enough text, and text made of
    # words. Both halves gate a conviction below; see GARBLED_MIN.
    garbled = _garbled_fraction(text) if len(squashed_page) >= LEGIBLE_FRONT_CHARS else None
    legible = len(squashed_page) >= LEGIBLE_FRONT_CHARS and garbled is None

    # S4: the title the document claims for itself, when its text layer did not
    # carry one legibly.
    embedded = reader.embedded_title()
    if title and embedded and not _is_generic_title(embedded):
        wanted_title = squash(title)
        squashed_embedded = squash(embedded)
        embedded_fraction = matched_fraction(wanted_title, squashed_embedded)
        if embedded_fraction >= TITLE_BLOCK_MIN:
            return truncated or IdentityVerdict(
                VERIFIED, "embedded PDF title matches the article title",
                ["title-in-metadata"])
        # A SHORT embedded title cannot disagree with a long one, it can only
        # fail to contain it. `matched_fraction` divides by the length of the
        # article title, so the best score a 17-character `/Title` can reach
        # against an 80-character title is 0.21 -- below the threshold no matter
        # what it says. Convicting on that made "Allergy - Wiley Online Library"
        # and "untitled document", two of the commonest `/Title` values in the
        # wild, into evidence of a different paper. So a title that could never
        # have cleared the bar is treated as saying nothing, and only a title
        # long enough to have matched is allowed to contradict.
        could_have_matched = (
            squashed_embedded
            and len(squashed_embedded) >= len(wanted_title) * TITLE_BLOCK_MIN
        )
        if could_have_matched and embedded_fraction < TITLE_BLOCK_FOREIGN and legible:
            return IdentityVerdict(
                WRONG,
                'PDF is a different document: it calls itself "{}", not "{}"'.format(
                    _clip(embedded), _clip(title)),
            )

    # Nothing matched. There used to be a branch here convicting a PDF that
    # printed some OTHER DOI in its front matter. It is gone, and the
    # measurements are why: across 36 known-bad files it convicted ZERO, and
    # across 706 known-good files it convicted THREE -- every one a published
    # paper printing its own preprint's DOI ("previously posted at medRxiv"),
    # which is the same work. It also convicted every document when `doi` was
    # None, because the guards were written `if wanted and ...` and an empty
    # `wanted` makes every DOI on the page foreign.
    #
    # Nothing was lost by removing it. A legible wrong PDF with a known title
    # still reaches WRONG through the branch below; with no title the honest
    # answer is NO_REFERENCE, because nothing was checked. Removing it also lets
    # a barely-legible scan reach the page-count rescue further down, which the
    # early return used to jump over.
    if title:
        # A page carrying almost no machine-readable text cannot be convicted of
        # being a different article -- it has not said anything. Scanned papers
        # routinely extract to nothing but a library's download stamp ("by guest
        # on June 5, 2016 ... Downloaded from"), which is text, but not text that
        # could ever have carried a title. Measured on this corpus: two JNEN
        # scans from 1992 and 1995, both the correct article, both reported as
        # somebody else's until this branch existed. The file is refused either
        # way; what changes is whether the run reports a retrieval bug or a
        # document that was never machine-readable, and those send whoever reads
        # the report to two very different places.
        #
        # A garbled text layer is the same case wearing more characters: OCR of
        # an upside-down scan says as little about identity as no text at all.
        if not legible:
            cover = _cover_sheet_match(reader, doi, title, pages)
            if cover:
                return truncated or cover
            corroborated = _page_count_corroborates(reader, pages)
            if corroborated:
                return truncated or IdentityVerdict(
                VERIFIED, corroborated, ["page-count-corroborated"])
            if garbled is not None:
                return IdentityVerdict(
                    UNREADABLE,
                    "PDF's text layer is garbled ({:.0%} of it is not writing: a "
                    "font that does not decode, or OCR of a scan stored upside "
                    "down), so it cannot be checked against {}".format(
                        garbled, doi or "the requested record"),
                )
            return IdentityVerdict(
                UNREADABLE,
                "PDF has almost no readable text ({} characters over {} pages), "
                "so it cannot be checked against {}".format(
                    len(squashed_page), DOI_PAGES, doi or "the requested record"),
            )
        if doi_discounted:
            return IdentityVerdict(
                WRONG,
                'PDF prints the requested DOI {}, so it is not taken as "{}" '
                "(likely a paper citing it, or its supplement)".format(
                    doi_discounted, _clip(title)),
                [DOI_WITHOUT_TITLE] if title_missing else [],
            )
        return IdentityVerdict(
            WRONG,
            'PDF does not contain the requested DOI or the title "{}"'.format(_clip(title)),
        )
    if doi_discounted:
        return IdentityVerdict(
            NO_REFERENCE,
            "PDF prints {} {}, and no title is known to check it against".format(
                doi or "the requested DOI", doi_discounted),
        )
    if placeholder:
        return IdentityVerdict(
            NO_REFERENCE,
            'the record\'s title is only "{}" and its DOI is not printed in the PDF, '
            "so there is nothing to check the file against".format(_clip(placeholder)),
            [PLACEHOLDER_TITLE],
        )
    return IdentityVerdict(
        NO_REFERENCE,
        "no title known for {} and its DOI is not printed in the PDF, so there "
        "is nothing to check the file against".format(doi or "this record"),
    )


#: The stamp arXiv prints down the margin of page 1, which extracts as one line:
#: "arXiv:1402.4848v1  [quant-ph]  19 Feb 2014" (no category before 2007). The
#: version, the date and the line to itself are all required: a reference to
#: somebody else's preprint has the id, and must not be read as this file's own.
_ARXIV_STAMP_RE = re.compile(
    r"^[ \t]*arXiv:(\d{4}\.\d{4,5}|[a-z-]+(?:\.[A-Za-z]{2})?/\d{7})v\d+"
    r"[ \t]+(?:\[[\w.-]+\][ \t]+)?\d{1,2}[ \t]+[A-Z][a-z]{2}[ \t]+\d{4}[ \t]*$",
    re.MULTILINE,
)


def stamped_arxiv_id(source) -> str:
    """The arXiv id this PDF was served under, from its own stamp; "" if none.

    No floor on the text: 10.1088/1361-6471/abbd48 opens with a cover drawn as
    artwork, so the stamp is the only text page 1 has.
    """
    ids = set(_ARXIV_STAMP_RE.findall(_read_text(source, 1, min_chars=1) or ""))
    return ids.pop() if len(ids) == 1 else ""


def recheck_by_arxiv_stamp(verdict: IdentityVerdict, source, doi: Optional[str],
                           title: Optional[str] = None, pages: Optional[str] = None,
                           reference_chars: Optional[int] = None,
                           record: Optional[dict] = None) -> IdentityVerdict:
    """Give a PDF refused as WRONG a second look when arXiv served it.

    A paper retitled between preprint and publication prints neither the DOI nor
    the published title, so every signal above calls the right paper wrong:
    10.1038/nature13171 is "Superconducting quantum circuits at the surface code
    threshold..." in Nature and "Logic gates at the surface code threshold..."
    (1402.4848) on arXiv. arXiv's record for the stamped id names the published
    DOI, which settles it whatever the titles say. One request, and only for a
    stamped PDF about to be refused. Some records name no DOI but do cite the
    journal ("Nature 422, 289 - 292 (2003)"); that is compared with `record`.

    When arXiv cannot be asked the answer is NO_REFERENCE, not WRONG: the title
    alone cannot convict a preprint. Any other verdict is returned untouched.
    """
    if verdict.state != WRONG or not doi:
        return verdict
    from .resolve import arxiv_declared_dois, arxiv_journal_ref

    arxiv_id = stamped_arxiv_id(source)
    if not arxiv_id:
        return verdict
    declared = arxiv_declared_dois(arxiv_id)
    if declared is None:
        return IdentityVerdict(
            NO_REFERENCE,
            "PDF is arXiv:{} under another title, and arXiv could not be asked "
            "whether that is {}".format(arxiv_id, doi),
        )
    if normalise_doi(doi) not in declared and (
            declared or not _journal_ref_matches(arxiv_journal_ref(arxiv_id), record)):
        return verdict
    # Through the full check again, so a fragment is still refused as one.
    return verify_pdf_identity(source, doi, title, pages=pages,
                               reference_chars=reference_chars, arxiv_id=arxiv_id)


def _journal_ref_matches(journal_ref: str, record: Optional[dict]) -> bool:
    """Whether arXiv's free-text citation is to this record: its volume, first
    page and year all in it, after a journal name that starts the same way.

    Abbreviations differ too much to compare further ("Phys.Rev.Lett.").
    """
    record = record or {}
    first_page = re.search(r"\d+", record.get("page") or "")
    wanted = [record.get("volume") or "", first_page.group() if first_page else "",
              record.get("year") or ""]
    if not all(w.isdigit() for w in wanted):
        return False
    printed = {int(n) for n in re.findall(r"\d+", journal_ref or "")}
    if not {int(w) for w in wanted} <= printed:
        return False
    cited = re.match(r"\W*(?:the\s+)?([a-z]+)", journal_ref or "", re.IGNORECASE)
    journal = re.match(r"\W*(?:the\s+)?([a-z]+)", record.get("journal") or "", re.IGNORECASE)
    return bool(cited and journal
                and journal.group(1).lower().startswith(cited.group(1).lower()))


def _name_words(text: str) -> List[str]:
    """Lower-case unaccented words. An accent set as its own character, as TeX
    fonts extract ("Barna\u00b4s"), does not split the word."""
    text = re.sub("[\u00b4\u02c6\u02dc\u00a8`\u02c7\u02d8\u00b8\u02da]", "", text or "")
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c)).lower()
    return re.findall(r"[^\W\d_]+", text)


def _is_supplement(reader) -> bool:
    page = _read_text(reader.source, 1, min_chars=1) or ""
    head = [line for line in page.splitlines() if line.strip()][:SUPPLEMENT_HEAD_LINES]
    return bool(_SUPPLEMENT_RE.search(" ".join(head)) or _SUPPLEMENT_HEADING_RE.search(page)
                or _SUPPLEMENT_RE.search(reader.embedded_title()))


def recheck_by_authors(verdict: IdentityVerdict, source, record: Optional[dict],
                       pages: Optional[str] = None) -> IdentityVerdict:
    """Do not call a PDF another paper when the record's own team wrote it.

    A preprint or accepted manuscript is often retitled for publication:
    10.1073/pnas.1920039117 was posted as "How neurons move during action
    potentials". Nothing else in it names the published paper, but all seven
    authors are on page 1.

    The same team also writes other papers, so this never verifies: the answer
    is NO_REFERENCE, a file kept for someone to look at. A supplement or a
    fragment, which carries the authors too, stays refused.
    """
    if verdict.state != WRONG or DOI_WITHOUT_TITLE in verdict.signals:
        return verdict
    authors = [words for words in map(_name_words, (record or {}).get("authors") or []) if words]
    if not AUTHORS_MIN <= len(authors) <= AUTHORS_MAX:
        return verdict
    reader = _Reader(source)
    printed = set(_name_words(reader.text(DOI_TITLE_PAGES) or ""))
    found = sum(printed.issuperset(words) for words in authors)
    if (found < AUTHORS_MATCH_MIN * len(authors) or _is_supplement(reader)
            or _truncation_reason(reader, pages)):
        return verdict
    return IdentityVerdict(
        NO_REFERENCE,
        "PDF has another title but {} of this record's {} authors, so it is probably "
        "an earlier version of the paper".format(found, len(authors)),
        [AUTHORS_ONLY],
    )


def _title_in_one_place(wanted: str, page: str) -> float:
    """`matched_fraction`, counting only the stretch of the page around the
    title's longest run.

    Over a whole page of prose a short title is assembled from scraps: "The size
    of the proton" scored 0.89 on 10.1038/nature09250's supplement, whose title
    is "2S-2P splitting in muonic hydrogen". A printed title is all together.
    """
    import difflib

    if not wanted or not page:
        return 0.0
    run = difflib.SequenceMatcher(None, wanted, page, autojunk=False).find_longest_match(
        0, len(wanted), 0, len(page))
    slack = len(wanted) // 4
    start = max(0, run.b - run.a - slack)
    return matched_fraction(wanted, page[start:run.b - run.a + len(wanted) + slack])


def recheck_by_ocr(verdict: IdentityVerdict, source, doi: Optional[str],
                   title: Optional[str] = None, pages: Optional[str] = None,
                   reference_chars: Optional[int] = None) -> IdentityVerdict:
    """Read the title off the page image when the text layer could not show it.

    For a PDF with no usable text, and for one about to be refused, whose text
    can be long, clean and still not what the page shows: 10.1101/gad.1.7.672
    extracts as "E1ectr0ph0ret1c 5eparat10n", 10.2307/1593723 with every letter
    shifted by three, and 10.1063/1.4923401 as three download stamps. A plain
    refusal needs a full match (TITLE_BLOCK_MIN), since the text did disagree.

    OCR can only verify. A title it does not find is reported and leaves the
    state alone, because a bad scan reads badly.
    """
    title = strip_title_markup(title)
    if (not title or _is_placeholder_title(title)
            or verdict.state not in (UNREADABLE, WRONG)):
        return verdict
    unreadable = verdict.state == UNREADABLE
    needed = (DOI_TITLE_MIN if unreadable or DOI_WITHOUT_TITLE in verdict.signals
              else TITLE_BLOCK_MIN)
    reader = _Reader(source)
    first = 1 if reader.cover_text() else 0
    wanted = squash(title)
    read_any = False
    for text in ocr_pages(source, range(
            first, first + (OCR_SCAN_PAGES if unreadable else TITLE_PAGES))):
        flat = " ".join(text.lower().split())
        if any(phrase in flat for phrase in PDF_WALL_SIGNATURES):
            return verdict
        read_any = read_any or bool(squash(text))
        fraction = _title_in_one_place(wanted, squash(text))
        if fraction >= needed:
            return _truncation_reason(reader, pages, reference_chars) or IdentityVerdict(
                VERIFIED,
                "article title read from the page image ({:.0%} of it)".format(fraction),
                ["title-by-ocr"],
            )
    if read_any:
        return IdentityVerdict(
            verdict.state, verdict.reason + "; OCR did not find the title either",
            verdict.signals)
    return verdict


def expected_page_count(page_range: Optional[str]) -> Optional[int]:
    """How many printed pages "107-122" implies. None when it implies nothing.

    Crossref's `page` is free text: "107-122", "314", "e12345", "S1-S8", and
    occasionally a comma-separated mess. Only the shapes that clearly denote a
    single page or a simple range are used; anything else declines to guess,
    because a wrong expectation here refuses a correct file.
    """
    if not page_range:
        return None
    matched = _PAGE_RANGE_RE.match(str(page_range))
    if not matched:
        return None
    first = int(matched.group(1))
    if matched.group(2) is None:
        return 1
    last = int(matched.group(2))
    # "1049-58" is 1049-1058, not a negative range.
    if last < first:
        digits = len(str(last))
        last = int(str(first)[:-digits] + str(last)) if digits < len(str(first)) else last
    span = last - first + 1
    return span if 1 <= span <= 400 else None


def _truncation_reason(reader, page_range: Optional[str],
                       reference_chars: Optional[int] = None) -> Optional[IdentityVerdict]:
    """A verdict when the file is only a fragment of the record, else None.

    A different failure from a wrong document, and invisible to every identity
    signal: a publisher's first-page preview and an article's own supplementary
    figures both carry the article's real DOI and real title, so they pass. What
    gives them away is length. Two of thirteen replacement PDFs fetched during
    the corpus repair were two-page previews of a seventeen- and a thirty-two-
    page article, each cut off mid-sentence, and both would have been stored as
    the paper.

    Only a SHORTFALL counts. An accepted manuscript is routinely longer than its
    typeset page range -- one here runs 57 double-spaced pages against a printed
    36 -- and that is a complete article, not a defect.
    """
    # Signal 0: the file's own trailer. The only INTRINSIC signal of the three,
    # and the reason it goes first: signals 1 and 2 are both comparative and
    # both return None when their reference is missing -- a record with no
    # structured copy (which this module notes is most of them) and no parseable
    # page range receives no truncation check at all.
    #
    # DEMONSTRATED on 10.1001/jamanetworkopen.2023.37679: cut to 40% of its
    # bytes, with neither reference supplied, it verifies as VERIFIED. The DOI
    # is still in the front matter, so every identity signal passes it, and both
    # truncation signals decline for want of something to compare against. A
    # download that stopped early is exactly the file this module exists to
    # refuse, and it was the one shape nothing looked at.
    #
    # It is also invisible to `fetchpdf-verify`, which confirms the bytes on
    # disk are the bytes that arrived -- and they are. The file is not corrupt
    # in transit; it is short.
    if not reader.has_trailer():
        return IdentityVerdict(
            TRUNCATED,
            "PDF has no %%EOF trailer in its last {} bytes -- the download "
            "stopped before the end of the file".format(TRAILER_TAIL_BYTES),
        )

    # Signal 1: the same record's structured full text, when the walk already
    # has it. The strongest of the two, because it compares the document with
    # ITSELF in another format rather than with metadata about it.
    if reference_chars and reference_chars > 2000:
        body = reader.text(None)
        if body is not None and len(body) < reference_chars * FRAGMENT_TEXT_RATIO:
            return IdentityVerdict(
                TRUNCATED,
                "PDF holds {} characters against {} in this record's structured "
                "full text -- a fragment of the article, not the article".format(
                    len(body), reference_chars),
            )

    # Signal 2: the printed page range. Available far more often, since most
    # records never get a structured copy at all.
    expected = expected_page_count(page_range)
    if not expected or expected < TRUNCATION_MIN_PAGES:
        return None
    actual = reader.page_count()
    if not actual:
        return None
    if actual >= expected * TRUNCATION_RATIO:
        return None
    if _prints_first_and_last_folio(reader, page_range, actual):
        return None
    if actual >= expected * ARXIV_TRUNCATION_RATIO and stamped_arxiv_id(reader.source):
        return None
    return IdentityVerdict(
        TRUNCATED,
        "PDF is only {} of the {} pages this record spans ({}) -- a preview or "
        "a supplement, not the article".format(actual, expected, page_range),
    )


def _prints_first_and_last_folio(reader, page_range: Optional[str], actual: int) -> bool:
    """Whether page 1 carries the record's first page number and the last page
    its last one, as a running head or foot does.

    Then the file is the whole article however few pages it has:
    10.2144/01303st06 is five pages numbered 544 to 554, because the magazine
    ran advertisements between them.
    """
    matched = _PAGE_RANGE_RE.match(str(page_range or ""))
    if not matched or matched.group(2) is None or actual < FOLIO_MIN_PAGES:
        return False
    first, last = matched.groups()
    if len(last) < len(first):
        last = first[:-len(last)] + last

    def folio(number, text):
        return re.search(r"^[ \t]*{0}(?![\d.,\-\u2013])|(?<![\d.,\-\u2013]){0}[ \t]*$".format(number),
                         text or "", re.MULTILINE)

    return bool(folio(first, _read_text(reader.source, 1, min_chars=1))
                and folio(last, reader.tail_text(1)))


def _garbled_fraction(text: Optional[str]) -> Optional[float]:
    """The share of the text that is not writing, when it is high enough to mean
    the text layer says nothing; else None. Either characters that do not decode
    (UNDECODABLE_MIN) or words no language would spell (GARBLED_MIN)."""
    chars = [c for c in text or "" if not c.isspace()]
    if len(chars) >= UNDECODABLE_MIN_CHARS:
        undecodable = sum(c == "\ufffd" or unicodedata.category(c) in ("Cc", "Co", "Cn")
                          for c in chars) / len(chars)
        if undecodable >= UNDECODABLE_MIN:
            return undecodable
    words = _WORD_RE.findall(text or "")
    judged = bad = 0
    for word in words:
        letters = [c for c in word if c.isalpha()]
        if not letters:
            continue
        has_lower = any(c.islower() for c in letters)
        has_upper = any(c.isupper() for c in letters)
        judged += 1
        if has_lower and has_upper:
            # Lower, UPPER and Title case are words; so is a digit glued to
            # one (CD4, H1N1, 10mg). Mixed case otherwise is not, nor is a
            # digit wedged inside a mixed-case run.
            alpha = "".join(letters)
            if _DIGIT_INSIDE_WORD_RE.search(word) or not alpha.istitle():
                bad += 1
    if judged < GARBLED_MIN_WORDS:
        return None
    fraction = bad / judged
    return fraction if fraction >= GARBLED_MIN else None


def _cover_sheet_match(reader, doi: Optional[str], title: Optional[str],
                       page_range: Optional[str]) -> Optional[IdentityVerdict]:
    """VERIFIED when a trailing cover sheet names this article; else None.

    Consulted ONLY when the front pages said nothing legible, which is what
    keeps it safe: a paper whose last page is a bibliography entry for the
    requested article (title and DOI together, exactly as a cover sheet
    prints them) has legible front pages of its own and never gets here. For
    the same reason the DOI must not be one only cited, and when the record's
    length is known the file may not be much longer than it.
    """
    if not doi or not title:
        return None
    expected = expected_page_count(page_range)
    actual = reader.page_count()
    if expected and actual and actual > expected + PAGE_COUNT_SLACK:
        return None
    tail = reader.tail_text(COVER_SHEET_PAGES)
    if not tail:
        return None
    squashed_tail = squash(tail)
    wanted = squash(normalise_doi(doi))
    if not wanted or wanted not in squashed_tail or _doi_only_cited(tail, doi):
        return None
    if _title_fraction_any_order(title, tail) < TITLE_BLOCK_MIN:
        return None
    return IdentityVerdict(
        VERIFIED,
        "front pages are unreadable, but a cover sheet at the end of the PDF "
        "prints the requested DOI and title",
        ["cover-sheet-doi-and-title"],
    )


def _title_fraction_any_order(title: str, text: str) -> float:
    """`matched_fraction`, but forgiving of lines extracted out of order.

    `matched_fraction` only credits runs in the title's own order, and text
    extraction does not always keep it: PyMuPDF reads the BJP cover sheet's
    two title lines bottom-up ("syndromes and psychiatric disorders after
    glandular fever." before "Incidence, risk and prognosis of acute and
    chronic fatigue"), which scores 0.52 for a title printed in full. Here a
    line counts when the whole of it is a run of the title, so the score still
    means "these phrases of the title are printed", just not in sequence.
    """
    wanted = squash(title)
    if not wanted:
        return 0.0
    covered = [False] * len(wanted)
    for line in (text or "").splitlines():
        piece = squash(line)
        if len(piece) < COVER_SHEET_MIN_LINE:
            continue
        at = wanted.find(piece)
        if at >= 0:
            covered[at:at + len(piece)] = [True] * len(piece)
    by_line = sum(covered) / float(len(wanted))
    return max(by_line, matched_fraction(wanted, squash(text or "")))


def _page_count_corroborates(reader, page_range: Optional[str]) -> Optional[str]:
    """A reason string when the PDF's page count matches the record's, else None.

    The only identity evidence an image-only scan can offer, and it is real
    evidence: it is a property of the FILE, not of our metadata about the DOI
    we asked for. That distinction is why this is not "old papers are probably
    fine" -- a wrong file fetched for a 1995 record is still wrong, and this
    still catches it. Measured on the corpus: four scanned papers from 1992-95
    match their printed page ranges exactly, while the publisher advertisement
    standing in for a six-page 2023 article is one page long and is still
    refused.
    """
    expected = expected_page_count(page_range)
    # A single expected page is not evidence. Crossref reports an e-locator
    # ("e12345", "1342") as the page field for most modern OA journals, and
    # `expected_page_count` reads that as one page -- so with PAGE_COUNT_SLACK
    # any 1-to-3-page file would corroborate, and a one-page publisher
    # advertisement would be accepted as a twenty-page article. Corroboration
    # only means something when the record spans a length worth matching.
    if not expected or expected < PAGE_COUNT_MIN_SPAN:
        return None
    actual = reader.page_count()
    if not actual:
        return None
    if expected <= actual <= expected + PAGE_COUNT_SLACK:
        return ("PDF has no readable text, but its {} pages match the {} pages "
                "this record spans ({})".format(actual, expected, page_range))
    return None


class _Reader:
    """One document, read once per question asked of it.

    A single `verify_pdf_identity` used to re-open and re-parse the same file up
    to seven times -- a 3-page read, a 2-page read, a whole-document read, the
    metadata, and the page count from as many as three call sites. On the pypdf
    path each of those slurps the whole file into a fresh BytesIO and re-parses
    the xref, so the cost is real and lands hardest on exactly the documents
    this module exists to catch: the oversized ones.
    """

    def __init__(self, source):
        self.source = source
        self._text = {}
        self._tail = {}
        self._cover = None
        self._pages = _UNSET
        self._metadata = None
        self._trailer = _UNSET

    def text(self, pages: Optional[int]) -> Optional[str]:
        if pages not in self._text:
            cover = self.cover_text() if pages is not None else ""
            if cover:
                text = (_read_text(self.source, pages + 1, min_chars=1) or "")[len(cover):]
                self._text[pages] = text if len(text.strip()) >= MIN_FRONT_CHARS else None
            else:
                self._text[pages] = _read_text(self.source, pages)
        return self._text[pages]

    def cover_text(self) -> str:
        """Page 1's text when a repository put it there, else "".
        See REPOSITORY_COVER_SIGNATURES."""
        if self._cover is None:
            text = _read_text(self.source, 1, min_chars=1) or ""
            flat = " ".join(text.lower().split())
            self._cover = text if any(
                phrase in flat for phrase in REPOSITORY_COVER_SIGNATURES) else ""
        return self._cover

    def tail_text(self, pages: int) -> Optional[str]:
        if pages not in self._tail:
            self._tail[pages] = _read_text(self.source, pages, from_end=True)
        return self._tail[pages]

    def page_count(self) -> Optional[int]:
        if self._pages is _UNSET:
            self._pages = pdf_page_count(self.source)
        return self._pages

    def has_trailer(self) -> bool:
        """Does %%EOF appear in the last `TRAILER_TAIL_BYTES` of the file?

        Reads the tail only, from bytes or from a path, and never through the
        PDF engine: a truncated file is precisely the case where the engine may
        fail to parse, and this question has to be answerable when parsing is
        the thing that broke. Unreadable tail counts as PRESENT -- an I/O error
        is our problem, and it must not be spelled the same way as a short
        download.
        """
        if self._trailer is _UNSET:
            self._trailer = self._read_trailer()
        return self._trailer

    def _read_trailer(self) -> bool:
        try:
            if isinstance(self.source, (bytes, bytearray)):
                tail = bytes(self.source)[-TRAILER_TAIL_BYTES:]
            else:
                size = os.path.getsize(self.source)
                with open(self.source, "rb") as handle:
                    handle.seek(max(0, size - TRAILER_TAIL_BYTES))
                    tail = handle.read()
        except (OSError, TypeError):
            return True          # our failure, not the file's
        return b"%%EOF" in tail

    def metadata(self) -> dict:
        if self._metadata is None:
            self._metadata = pdf_metadata(self.source) or {}
        return self._metadata

    def embedded_title(self) -> str:
        metadata = self.metadata()
        for key in ("title", "Title", "/Title", "dc:title"):
            value = metadata.get(key)
            if value:
                return str(value)
        return ""


_UNSET = object()


def _read_text(source, pages: Optional[int], from_end: bool = False,
               min_chars: Optional[int] = None) -> Optional[str]:
    """Text from the front `pages` (None = the whole document), or the back
    ones with `from_end`. A cover sheet is short, so the back gets no floor."""
    if min_chars is None:
        min_chars = 1 if pages is None or from_end else MIN_FRONT_CHARS
    if isinstance(source, (bytes, bytearray)):
        return pdf_text_from_bytes(bytes(source), max_pages=pages, min_chars=min_chars,
                                   from_end=from_end)
    return pdf_text(source, max_pages=pages, min_chars=min_chars, from_end=from_end)


def _is_placeholder_title(title: str) -> bool:
    return bool(title and _PLACEHOLDER_TITLE_RE.match(title))


def _is_generic_title(embedded: str) -> bool:
    stripped = (embedded or "").strip()
    return bool(_GENERIC_TITLE_RE.match(stripped) or _FILENAME_TITLE_RE.match(stripped))


def _doi_only_cited(text: str, doi: str) -> bool:
    """Whether every place `doi` is printed in `text` is inside a citation.

    True only when the DOI appears at least once and each appearance follows an
    author-year citation ("et al., 1998. DOI:") with no "cite this article" line
    before it. A DOI printed once in a masthead and once in a citation is the
    paper's own, so one non-citation appearance is enough to say False.
    """
    wanted = normalise_doi(doi)
    if not wanted:
        return False
    # Line wraps land anywhere inside a DOI, so allow whitespace between its characters.
    pattern = re.compile(r"\s*".join(re.escape(c) for c in wanted), re.IGNORECASE)
    hits = list(pattern.finditer(text))
    if not hits:
        return False
    for hit in hits:
        before = text[max(0, hit.start() - CITED_CONTEXT_CHARS):hit.start()]
        if not _CITED_BEFORE_DOI_RE.search(before):
            return False
        line_window = text[max(0, hit.start() - OWN_CITATION_LINE_CHARS):hit.start()]
        if _OWN_CITATION_RE.search(line_window):
            return False
    return True


def _clip(text: str, limit: int = 70) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[:limit - 1] + "…"
