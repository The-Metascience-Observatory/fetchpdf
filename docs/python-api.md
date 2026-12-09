# Python API

Using `fetchpdf` as a Python package. For installation, configuration and the
command line, see the [README](../README.md).

- [Quick start](#quick-start)
- [Examples](#examples)
- [Batch processing](#batch-processing)
- [API reference](#api-reference)

## Quick start

```python
import os
from fetchpdf import fetch_pdf

# Download a PDF from a DOI (PMID also supported)
doi = "10.1038/nature12373"
save_path = "./papers/nature_paper.pdf"

os.makedirs("./papers", exist_ok=True)   # fetch_pdf does not create directories

result = fetch_pdf(
    doi=doi,
    save_path=save_path,
    verbose=True,
    delay=0.1  # Polite delay between API calls
)
# -> the saved path, or None. It can be a .xml/.html path when only structured
#    full text was available.
```

`fetch_pdf` has no supplementary option. The extra formats and the supplementary
pass are keyword arguments on the batch entry point, which works for a single DOI
too:

```python
from fetchpdf import batch_fetch_pdfs

results = batch_fetch_pdfs(
    dois=["10.1371/journal.pone.0000308"],
    output_dir="./out",
    get_xml_or_html=True,        # structured copy AND the PDF
    to_markdown=True,            # plus {stem}_from_xml.md
    pull_supplementary=True,     # SI/SM as numbered siblings + manifest
    download_data_artifacts=True,  # and the paper's linked deposits
    max_supplementary_bytes=300 * 1024 * 1024,
    want_provenance=True,
    verbose=True,
)
# -> [(doi, success, save_path), ...]
```

To collect supplements for one record you already have on disk, call
`pull_supplementary_for` directly — see the [API reference](#api-reference).

## Examples

### Download with metadata

```python
from fetchpdf import fetch_pdf, fetch_metadata_from_doi
import os

doi = "10.1038/nature12373"

# Get metadata first (any field can be None if no source had it)
metadata = fetch_metadata_from_doi(doi)
title = metadata['title'] or doi
print(f"Downloading: {title}")

# Use metadata for filename
safe_title = title[:50].replace(" ", "_").replace("/", "_")
os.makedirs("./papers", exist_ok=True)
save_path = f"./papers/{safe_title}.pdf"

# Download PDF
result = fetch_pdf(doi, save_path)

if result:
    print(f"✅ Downloaded: {title}")
    print(f"   Authors: {metadata['authors']}")
    print(f"   Year: {metadata['year']}")
```

### Using the missing PDFs report

Batch runs write `missing_pdfs.html` to the output directory, adding a row as each record fails:

```python
from fetchpdf import batch_fetch_pdfs

results = batch_fetch_pdfs(
    dois="papers.csv",
    output_dir="./papers",
    workers=4
)

# After completion, check ./papers/missing_pdfs.html
```

Each failed record gets a row with its identifier, linked to doi.org or PubMed for
a manual download, and the filename to save it under so a re-run picks it up. At
the end of the run a second table lists
[supplementary material and figures that could not be obtained](supplementary.md#refused-is-not-absent).

To disable the report, pass `create_missing_report=False`.

## Batch processing

`batch_fetch_pdfs` (and the CLI) accepts either a list of DOI/PMID identifiers or
a path to a CSV file. It returns `[(id, success, save_path), ...]`, where `id` is
the resolved DOI (lowercased) or the bare PMID and `save_path` is `None` on
failure; with `track_source=True` each tuple gains a fourth element, the source
that succeeded.

Set `workers=N` for parallel execution; `delay` is the pause between API calls
*per worker*. See [Best Practices](../README.md#best-practices) for how many
workers to use.

```python
from fetchpdf import batch_fetch_pdfs

dois = ["10.1038/nature12373", "10.1126/science.1241224", "10.1016/j.cell.2019.05.031"]

results = batch_fetch_pdfs(
    dois=dois,          # or "papers.csv"
    output_dir="./papers",
    workers=4,          # 1 = sequential (default)
    delay=0.2,
)
# -> [(doi, success, save_path), ...]
```

## API reference

### `fetch_pdf(doi, save_path, email=None, verbose=False, delay=0.1, ...)`

Download a PDF from a DOI (or a PMID) using multiple fallback sources. `fetch_pdf` does not create `save_path`'s directory; create it first.

**Parameters:**
- `doi` (str): DOI or PMID identifier to download
- `save_path` (str): Path where the PDF should be saved
- `email` (str, optional): Email for API calls (default: `EMAIL` from `.env.local`)
- `verbose` (bool, optional): Print detailed progress (default: False)
- `delay` (float, optional): Delay between API calls in seconds (default: 0.1)

Further keyword arguments mirror the format flags of the CLI (`prioritize_xml`,
`xml_only`, `xml_html_only`, `get_xml_or_html`, `to_markdown`, `target_task`,
`upgrade_existing`, `want_provenance`, `allow_xml_fallback`, `use_playwright`) —
see `help(fetch_pdf)`.

**Returns:**
- `str`: Path to the saved file if successful, `None` otherwise. Usually the PDF,
  but it can be a `.xml` or `.html` path when only structured full text was
  available (disable that with `allow_xml_fallback=False`)

### `batch_fetch_pdfs(dois, output_dir, email=None, verbose=False, delay=0.1, workers=1, create_missing_report=True, ...)`

Download PDFs for multiple DOI/PMID identifiers with optional parallel processing.

**Parameters:**
- `dois` (list or str): List of DOI/PMID identifiers or path to CSV file
- `output_dir` (str): Directory to save PDFs
- `email` (str, optional): Email for API calls (default: `EMAIL` from `.env.local`)
- `verbose` (bool, optional): Print detailed progress (default: False)
- `delay` (float, optional): Delay between API calls per worker (default: 0.1)
- `workers` (int, optional): Number of parallel workers; 1 = sequential (default: 1)
- `create_missing_report` (bool, optional): Create HTML report for failed downloads (default: True)

Most retrieval flags of the CLI have a keyword argument of the same name in
snake_case — e.g. `pull_supplementary`, `download_data_artifacts`, `pull_figures`,
`make_subfolder`, `want_provenance` (`--provenance`), and
`max_supplementary_bytes` (bytes, where the CLI's `--max-supplementary-mb` takes
MB). See `help(batch_fetch_pdfs)` for the full list.

**Returns:**
- `list`: List of tuples `(id, success, save_path)` for each identifier processed —
  `id` is the resolved DOI or bare PMID, `save_path` is `None` on failure. With
  `track_source=True`, 4-tuples `(id, success, save_path, source)`.

**Side Effects:**
- Creates `output_dir` if needed
- Writes `missing_pdfs.html` in `output_dir` when downloads fail, or when
  supplementary material or figures could not be obtained (unless
  `create_missing_report=False`)

### `pull_supplementary_for(raw_identifier, doi, save_path, ...)`

Fetch every supplementary file for one record, as flat siblings of `save_path`.

A separate call rather than a keyword on `fetch_pdf`, deliberately: the
tiered engine re-enters that function with a temporary path, so a flag threaded
through it would write supplementary siblings next to a file that is about to be
deleted. Two calls make that impossible rather than merely discouraged.

```python
import os
from fetchpdf import fetch_pdf, pull_supplementary_for

doi = "10.1371/journal.pone.0000308"
os.makedirs("out", exist_ok=True)
path = fetch_pdf(doi, "out/paper.pdf")
summary = pull_supplementary_for(doi, doi=doi, save_path="out/paper.pdf")
print(summary.status, summary.written, summary.manifest_path)
```

**Key parameters:**
- `raw_identifier` (str): the identifier as given (DOI or PMID)
- `doi` (str, optional): the resolved DOI, when known
- `save_path` (str): the main artifact's path; siblings and the manifest derive from its stem
- `max_file_bytes` (int, optional): per-file cap (default 300 MB)
- `refresh` (bool, optional): re-enumerate even when a manifest exists (default: False)
- `resolver` / `http` (optional): reuse a batch's `BatchResolver` / `HttpClient` so the per-host rate budget stays shared

**Returns:**
- `SupplementarySummary`: `.status` (`ok` | `none_found` | `partial` | `incomplete` | `error` | `skipped`), `.written`, `.skipped`, `.bytes_written`, `.manifest_path`, `.paths`, `.missing_declared`, `.blocked_urls` (URLs a publisher refused this client but serves to a person)

Never raises for a network or provider failure, and its result must not be used to
decide whether the record succeeded.

### `fetch_metadata_from_doi(doi, email, delay)`

Fetch metadata for a paper from its DOI.

**Parameters:**
- `doi` (str): The DOI to fetch metadata for
- `email` (str, optional): Email for API calls (default: `EMAIL` from `.env.local`)
- `delay` (float, optional): Delay between API calls in seconds (default: 0.2)

**Returns:**
- `dict`: Metadata dictionary with keys: `authors`, `title`, `journal`, `volume`, `issue`, `pages`, `year`, `url`
