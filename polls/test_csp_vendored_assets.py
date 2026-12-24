"""
Regression tests for vendored assets and the tightened CSP.

Tailwind is compiled locally (``static/css/tailwind.min.css``, built from
``static/css/tailwind.src.css`` + ``tailwind.config.js``) and HTMX is vendored
(``static/vendor/htmx.min.js``, byte-for-byte the 1.9.12 build the old CDN
``integrity`` hash pinned). That is what lets ``CSP_SCRIPT_SRC`` keep no
third-party hosts, and — because no template ships an inline style attribute
any more (result-bar widths use the generated ``.pct-N`` utilities in
premium3d.css) — lets ``CSP_STYLE_SRC`` drop ``'unsafe-inline'`` entirely.

These tests pin that state from three angles: the rendered markup, the CSP
header in production mode (``DEBUG=False``), and the header in dev.
"""

import re

from django.test import TestCase, override_settings

from .tests import make_poll


class VendoredAssetCspTests(TestCase):
    """Assets are same-origin; no template ships inline styles or CDN URLs."""

    def setUp(self):
        self.poll = make_poll(title="Vendored assets probe", n_choices=2)

    def _pages(self):
        return ("/", f"/{self.poll.slug}/", f"/{self.poll.slug}/widget/")

    def test_pages_reference_vendored_assets_and_no_cdn(self):
        """Every route depth links the local stylesheet and vendored HTMX."""
        for url in self._pages():
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 200)
            html = resp.content.decode()
            self.assertIn("/static/css/tailwind.min.css", html)
            self.assertIn("/static/vendor/htmx.min.js", html)
            self.assertNotIn("cdn.tailwindcss.com", html)
            self.assertNotIn("unpkg.com", html)

    def test_pages_ship_no_inline_style_attributes(self):
        """No style="..." attribute anywhere: style-src is locked to 'self'.

        A re-introduced inline style attribute would be silently ignored by
        the browser under the tightened CSP — this catches it at test time.
        """
        for url in self._pages():
            html = self.client.get(url).content.decode()
            self.assertIsNone(
                re.search(r"<[^>]*\sstyle=", html),
                f"{url} renders an inline style attribute",
            )

    def test_csp_carries_no_cdn_hosts(self):
        """script-src keeps no third-party host in dev or production."""
        for url in self._pages():
            csp = self.client.get(url)["Content-Security-Policy"]
            self.assertNotIn("cdn.tailwindcss.com", csp)
            self.assertNotIn("unpkg.com", csp)

    def test_csp_style_src_has_no_unsafe_inline_or_cdn(self):
        """style-src is 'self' + the webfont stylesheet host, nothing else."""
        csp = self.client.get("/")["Content-Security-Policy"]
        style_src = csp.split("style-src")[1].split(";")[0]
        self.assertIn("'self'", style_src)
        self.assertIn("fonts.googleapis.com", style_src)
        self.assertNotIn("'unsafe-inline'", style_src)
        self.assertNotIn("cdn.tailwindcss.com", style_src)

    def test_csp_img_src_has_no_blanket_https(self):
        """img-src is 'self' + data: — no catch-all https: source.

        The only rendered <img> is the app's own QR endpoint, and data: covers
        the select-arrow SVG background-image in premium3d.css. A blanket
        https: would silently let any third-party image be embedded anywhere.
        """
        csp = self.client.get("/")["Content-Security-Policy"]
        img_src = csp.split("img-src")[1].split(";")[0]
        self.assertIn("'self'", img_src)
        self.assertIn("data:", img_src)
        self.assertNotIn("https:", img_src)

    def test_csp_font_src_serves_font_files_from_gstatic_only(self):
        """font-src names only the host that serves the .woff2 files.

        Google Fonts' stylesheet (fonts.googleapis.com) is loaded via
        style-src; the font files themselves come from fonts.gstatic.com.
        Listing the stylesheet host under font-src was dead allow-listing.
        """
        csp = self.client.get("/")["Content-Security-Policy"]
        font_src = csp.split("font-src")[1].split(";")[0]
        self.assertIn("'self'", font_src)
        self.assertIn("fonts.gstatic.com", font_src)
        self.assertNotIn("fonts.googleapis.com", font_src)

    @override_settings(DEBUG=False)
    def test_production_script_src_is_self_and_nonce_only(self):
        """DEBUG off: no CDN host and no 'unsafe-inline' reach the header.

        The middleware strips the dev-convenience 'unsafe-inline' from
        script-src when DEBUG is off, so inline scripts are governed by the
        per-request nonce alone.
        """
        resp = self.client.get("/")
        script_src = resp["Content-Security-Policy"].split("script-src")[1].split(";")[0]
        self.assertIn("'self'", script_src)
        self.assertIn("'nonce-", script_src)
        self.assertNotIn("'unsafe-inline'", script_src)
        self.assertNotIn("cdn.tailwindcss.com", script_src)
        self.assertNotIn("unpkg.com", script_src)
