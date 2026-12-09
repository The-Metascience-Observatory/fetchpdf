# Institutional access with `fetchcookies`

Reference for using your institution's journal subscriptions. For setup, see
[Institutional access](../README.md#institutional-access-via-cookies-ie-using-your-librarys-subscriptions)
in the README.

## Living with it

| You want to | Run |
|---|---|
| See which publishers work right now | `fetchpdf cookies check` |
| Fix publishers whose session lapsed | `fetchpdf cookies refresh` (reopens just those tabs; usually no password; `--publishers wiley,sage` to check only some) |
| Skip it for one run | `fetchpdf ... --no-cookies` |
| Retry only through your library, e.g. for DOIs that already failed everywhere else | `fetchpdf failed.csv -o pdfs --cookies-only` |
| Turn it off | `fetchpdf cookies disable` |

Sessions lapse on the publisher's schedule. When a publisher refuses every
request in a run, the run ends by saying so:

```
🔐 Institutional access:
    wiley.com: 0 of 12 PDFs -- the session has probably expired (or was never made). Run `fetchpdf cookies refresh`.
```

You don't have to remember any of this. When a run ends with failures at a
publisher the library route covers, fetchpdf says how many there are and where,
and offers to sign you in to **only those publishers**: one failed Wiley paper
opens one Wiley tab, not six. If access is not set up yet, this is the setup;
if it is, it is a refresh of those publishers' sign-ins. Answer `y` and it
signs you in, then retries just those papers through your library in the same
run. This works the same for a single DOI and for a batch:

```
🔐 3 failed papers (Wiley 2, Taylor & Francis 1) may be available through your library's subscriptions, by importing your browser's cookies.
   Sign in to Wiley and Taylor & Francis through your library and retry them? [y/N]:
```

Runs that cannot be asked (pipes, cron, `--json`) print the command instead
(`fetchpdf fetchcookies --publishers wiley,tandf`, or `refresh --publishers ...`).
`--no-cookies` and `--cookies FILE` turn the offer off. Royal Society papers are
not offered, because there is no test article to sign in on.

Because cookies are read from your browser at the start of each run, keeping
the browser signed in (simply using it) keeps fetchpdf signed in too. Clearing
your browser's cookies signs fetchpdf out as well.

## What it covers, and where it sits in the chain

Publishers whose PDF address follows from the DOI: **Wiley** (`10.1002`,
`10.1111`), **Taylor & Francis** (`10.1080`), **SAGE** (`10.1177`),
**Springer** (`10.1007`, `10.1057`), the **Royal Society** (`10.1098`),
**Hogrefe** (`10.1027`), **INFORMS** (`10.1287`), **PNAS** (`10.1073`),
**Science** (`10.1126`), **ASCO** (`10.1200`), **AHA** (`10.1161`), **APS**
(`10.1152`), **ASM** (`10.1128`), **ATS** (`10.1164`), **ACS** (`10.1021`) and
**FASEB** (`10.1096`).

Publishers whose PDF address is not derivable from the DOI are reached through
the DOI link, and the PDF the landing page declares is fetched: **AACR**
(`10.1158`), **Cold Spring Harbor** (`10.1101`), **Oncotarget** (`10.18632`),
**Oxford** (`10.1093`, `10.1210`, `10.4049`), **JAMA** (`10.1001`), **ASH**
(`10.1182`), **Company of Biologists** (`10.1242`), **ERS** (`10.1183`),
**BMJ** (`10.1136`), **Bioscientifica** (`10.1530`) and **LWW** (`10.1097`).

**IEEE Xplore** (`10.1109`) keys articles by a number the DOI does not
contain, so the route reads it from the DOI link's redirect and fetches
`stampPDF/getPDF.jsp` with your cookies. Sign in once (or just open any IEEE
PDF from a network your library covers) and the session cookies carry over.

Several of these are open access but sit behind a Cloudflare bot check that a
plain download cannot pass. Opening any article on the site once in your
everyday browser earns the clearance cookie, and the next run reuses it.
Other DOIs are untouched and produce no extra output.

It runs right after the fast open-access lookups (repositories, PMC,
Unpaywall), so a paper that is free anywhere is fetched from there and never
spends a subscription download. It runs before the slow long tail (Crossref
landing pages, CORE, DOAJ, DataCite, ...), where a subscription answers in a
second or two. The PDF meets the same identity check as every other source and
is reported as `institutional_cookies` in source tracking and `--json`. It also
fills the PDF half of `--get-xml-or-html-and-pdf` runs.

## Sign-in, the VPN, and Cloudflare

- **Your own browser, not one fetchpdf drives.** Sign-in pages refuse a browser
  they can tell is automated: HarvardKey answers "Unable to sign in". That is
  why setup opens tabs in your everyday browser and reads its cookies (via
  `browser_cookie3`) instead. `fetchpdf cookies window` keeps the automated variant
  for libraries whose sign-in tolerates it.
- **No VPN needed.** A session made through your library's sign-in belongs to
  your account, not your IP address, so it works off the institutional VPN.
  That matters when the VPN blocks other sources. Access you get only from
  being on the campus network or VPN does not carry over.
- **Cloudflare.** Wiley, Taylor & Francis and SAGE refuse a plain HTTP client.
  With your browser's cookies and its User-Agent the request usually gets
  through; when a challenge is served anyway, fetchpdf retries in a headed
  browser on a private Xvfb display. Set `FETCHPDF_INSTITUTIONAL_VISIBLE=1` to
  watch it on your own screen.
- **Known gap:** Springer's "Access through your institution" loops for some
  libraries (Harvard among them), leaving no session to use.

## Privacy and your licence

- Only cookies for the covered publishers' own domains are read from your
  browser, written (owner-only, under `~/.config/fetchpdf/`), or sent. A
  redirect to another host carries none; secure cookies stay on https; expired
  ones are skipped. Nothing but URLs and HTTP statuses is logged. Treat the
  files as passwords and keep them out of synced folders.
- **Stay within your licence.** Most subscription licences allow downloading
  for your own research and forbid systematic or bulk downloading; publishers
  enforce that by blocking the whole institution. fetchpdf stops after 5,000
  library downloads per run (`--cookies-max N` changes it). That is a
  backstop; keeping to your licence is up to you.

## Without setup: a cookie file

`--cookies FILE` uses a cookie file for one run instead of the configured
browser. Make one with `fetchpdf cookies export --browser chrome`, or with a browser
cookie-export extension (a Netscape `cookies.txt`, JSON, or Playwright
`storage_state`).
