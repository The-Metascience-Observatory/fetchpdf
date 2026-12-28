"""pypdf's warnings about a PDF's internals stay off the user's terminal."""
import logging

import pytest

from fetchpdf.retrieval import pdf_text


@pytest.fixture
def level():
    logger = logging.getLogger("pypdf")
    before = logger.level
    logger.setLevel(logging.NOTSET)
    yield logger
    logger.setLevel(before)


def test_warnings_are_dropped_and_errors_kept(level):
    assert pdf_text._pypdf() is not None
    child = logging.getLogger("pypdf._cmap")
    assert not child.isEnabledFor(logging.WARNING)
    assert child.isEnabledFor(logging.ERROR)


def test_a_level_the_caller_set_is_left_alone(level):
    level.setLevel(logging.DEBUG)
    pdf_text._pypdf()
    assert level.level == logging.DEBUG
