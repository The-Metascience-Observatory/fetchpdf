# Supplementary material: manifest, sources and refusals

Deep-dive reference for `--pull-supplementary`. For usage, see
[Supplementary Material](../README.md#supplementary-material) in the README.

## The manifest is not optional reading

Flat numbering discards the original filenames, so
`{stem}_supplementary_info.json` is the only record of what `_4` actually is:

```json
{"index": 4, "filename": "..._supplementary_info_4.xls",
 "original_name": "pone.0000308.s004.xls", "label": "Table S1",
 "provider": "europepmc_supplements", "container": "PMC1817752_SupplementaryFiles.zip",
 "bytes": 42496, "sha256": "9f2c...", "role": "supplement"}
```

It also records what was *not* taken and why — `too-large` with the declared byte
count, `duplicate-of` with the index it duplicates, `not-a-document` for a body
that is not a plausible file, and `blocked` for a refusal or a bot-challenge page
served as HTTP 200 ([below](#refused-is-not-absent)). "This record has no supplementary
material" and "one 4 GB HDF5 was refused" are different facts, and the manifest is
where they stay distinguishable.

The manifest is also the skip signal: a second run over the same output directory
costs zero HTTP requests. Delete a numbered file and the next run restores it *at
its original index*, so removing `_2` never renumbers `_3`. Use
`--refresh-supplementary` to re-enumerate and pick up newly deposited files.

## Where the files come from

Twenty routes, tried in a fixed order so the numbering is reproducible:

| Route | Applies to |
|---|---|
| JATS `<supplementary-material>` | any PMC record — *classifies*, telling supplements from figures |
| Europe PMC `supplementaryFiles` | any PMCID (asked with `includeInlineImage=no`, or it returns every figure too) |
| PMC AWS Open Data | the PMC OA subset; declares size and md5 before transfer |
| Elsevier object API | Elsevier DOIs — the only ScienceDirect route that needs no browser |
| Springer / Nature ESM | `10.1038`, `10.1007`, `10.1186`, … |
| PLOS | `10.1371` |
| bioRxiv / medRxiv | `10.1101` |
| APA supplemental | `10.1037` |
| Figshare / Zenodo / OSF | repository DOIs, and datasets reached through link services |
| DataCite reverse relations | any DOI — finds deposits whose own DataCite record claims the article through a supplement relation (`IsSupplementTo`, `IsPartOf`, `IsDescribedBy`, `IsDocumentedBy`, or the inverse `IsSupplementedBy` / `HasPart`); deposits that cite it, derive from it (`IsDerivedFrom`) or relate to it any other way are dropped unless their title is a "Data from: <article title>"-style match or, for Dryad, Dryad's own API names the article as the dataset's primary article. Reads up to 500 records and routes up to 100 deposits, one per deposit however many versions are registered. Figshare "journal contribution" items (publisher SI documents, typed `JournalArticle` in DataCite) are kept when they say `IsSupplementTo` the article |
| Crossref component DOIs | publishers that register components |
| JATS-declared URLs | absolute URLs the JATS itself declares (e.g. LWW permalinks, publisher Source Data links) — recovery of last resort. Read from the PMC copy or, with no PMCID, from a publisher `{stem}.xml` saved beside the record (e.g. by `--get-xml-and-pdf`); TEI and non-JATS XML are ignored |
| OpenAIRE ScholeXplorer | any DOI — Scholix publication→dataset/software links |
| Europe PMC datalinks | any PMID — text-mined accessions and data citations |
| Full-text scan | deposits the paper names in its own prose — only under `--download-data-artifacts` |
| Atypon publisher SI | PNAS, Science, Annual Reviews, SAGE, T&F — only when Europe PMC withholds the SI or the record has no PMCID; drives a headed browser, so it needs Playwright, Chromium and a display (or Xvfb) |
| Internet Archive (Wayback Machine) | Last-ditch fallback for publisher-hosted SI (Atypon hosts incl. SAGE, INFORMS, AOM, PNAS; Elsevier `ars.els-cdn.com` mmc files; supp.apa.org): asks the Archive's open CDX index for captures under the article's supplement URLs and downloads the archived copy. Runs only when no publisher-supplement provider listed anything; an Archive outage is reported as `blocked`, not as "none found" |
| LLM retrieval agent | only under [`--fetch-everything`](../README.md#--fetch-everything-the-second-layer) or `--llm-agent-retrieval` |
| JCI | `10.1172/jci…` |

Wiley, ACS and MDPI serve HTTP 403 to plain requests and are not yet covered;
arXiv ancillary files are not yet covered either. Dryad (`10.5061`) and Harvard
Dataverse (`10.7910/DVN`) deposits are reached through the link services rather
than as top-level providers.

## Refused is not absent

A 401, 403 or 429, or a bot-challenge page served with a 200, says **nothing**
about whether the file exists. Those are recorded as `"reason": "blocked"` with
the URL that produced them, never as a download failure and never left to fall
through to `none_found` — Atypon returns 403 for
`/doi/suppl/10.1161/STROKEAHA.111.628537` while a browser fetches the file in
seconds, and that record used to come out of a run as "nothing published".

Blocked records appear in `missing_pdfs.html` with the URL to open, because the
fix is a person and not a retry:

```
Missing supplementary material and figures — 2026-09-07 12:00
[CLICK-THROUGH]  10.1161/strokeaha.111.628537  partial  —  fetch by hand
```

429 keeps its retries — transience is read off the status, which is where
"later" is actually written — and 404 stays a plain download failure, because
that one *is* an answer about the file. Old manifests are healed on the next
run: a 403 recorded before this distinction existed is reclassified in place,
with the original reason kept under `"was"`.
