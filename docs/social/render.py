#!/usr/bin/env python3
"""Render fetchpdf-social.html to two images.

  fetchpdf-social.png   the whole graphic, 2160x2700, for social media
  fetchpdf-chain.png    the fallback chain alone, for the README

The graphic is the HTML file: edit its text there, and the numbered sources in
the `S` list near the bottom, in the order of _fetch_pdf_chain. Then run

    python docs/social/render.py

Needs `pip install 'fetchpdf[browser]'`, `playwright install chromium`, and a
network connection for the Google Fonts it uses.
"""
from pathlib import Path

from playwright.sync_api import sync_playwright

HTML = Path(__file__).resolve().with_name("fetchpdf-social.html")
PNG = HTML.with_suffix(".png")
CHAIN_PNG = HTML.with_name("fetchpdf-chain.png")
WIDTH, HEIGHT, MARGIN = 1080, 1350, 72
CHAIN_PADDING = 32
FONTS = {"Roboto Slab", "Inter", "IBM Plex Mono"}


def main():
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": WIDTH, "height": HEIGHT},
                                device_scale_factor=2)
        page.goto(HTML.as_uri(), wait_until="networkidle")
        loaded = set(page.evaluate(
            "document.fonts.ready.then(() => [...document.fonts]"
            ".filter(f => f.status === 'loaded').map(f => f.family.replaceAll('\"', '')))"))
        if FONTS - loaded:
            raise SystemExit(f"Fonts did not load: {', '.join(sorted(FONTS - loaded))}")
        too_long = page.evaluate(
            """([left, right]) => [...document.querySelectorAll('.stop')].filter(e => {
                const b = e.getBoundingClientRect();
                return b.right > (b.left < 500 ? left : right);
            }).map(e => e.textContent)""", [520, WIDTH - MARGIN])
        if too_long:
            raise SystemExit(f"Too long for their column: {too_long}")
        page.screenshot(path=str(PNG))
        # From the "these go first" line to the "Still no PDF?" line.
        top, bottom = page.evaluate(
            """() => [document.querySelector('.first').getBoundingClientRect().top,
                      document.querySelector('.last').getBoundingClientRect().bottom]""")
        page.screenshot(path=str(CHAIN_PNG), clip={
            "x": MARGIN - CHAIN_PADDING, "y": top - CHAIN_PADDING,
            "width": WIDTH - 2 * (MARGIN - CHAIN_PADDING),
            "height": bottom - top + 2 * CHAIN_PADDING})
        browser.close()
    print(f"Wrote {PNG}\nWrote {CHAIN_PNG}")


if __name__ == "__main__":
    main()
