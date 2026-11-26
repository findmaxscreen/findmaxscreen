#!/usr/bin/env python3
"""Tests for the publish-or-not decision.

livecheck.py decides whether the daily job deploys. Wrong one way, it costs a
needless deploy. Wrong the other way, a real change sits unpublished behind a
green tick - so most of what is tested here is that doubt of any kind comes
out as "publish".

No network: the fetch is passed in, and these pass a dictionary.

    python3 test_livecheck.py
"""

import json
import tempfile
import unittest
from pathlib import Path

import livecheck

SITE = "https://example.test/"


def data(generated_at="2026-11-23T16:44:34+00:00", venues=("Lincoln Square",)):
    return json.dumps({"generated_at": generated_at,
                       "venues": [{"name": n} for n in venues]}).encode()


class LiveSite:
    """Stands in for the live site: a dict of path -> bytes or an exception."""

    def __init__(self, files):
        self.files = dict(files)
        self.urls = []

    def __call__(self, url):
        self.urls.append(url)
        name = url[len(SITE):].split("?")[0]
        if name not in self.files:
            raise livecheck.Missing(url)
        answer = self.files[name]
        if isinstance(answer, Exception):
            raise answer
        return answer


class DifferencesCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dist = Path(self.tmp.name) / "dist"
        self.built = {
            "index.html": b"<title>Find Max Screen</title>",
            "app.js": b"render();",
            "robots.txt": b"Sitemap: https://example.test/sitemap.xml\n",
            "fonts/face.woff2": bytes(range(256)),
            "CNAME": b"example.test\n",
            "data/venues.json": data(generated_at="2026-11-24T16:39:40+00:00"),
        }
        for name, body in self.built.items():
            path = self.dist / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(body)
        # Live is yesterday's build of the same thing.
        self.live = dict(self.built)
        self.live["data/venues.json"] = data()

    def differences(self, live=None):
        """The headline reasons. The indented detail under each is left out."""
        self.site = LiveSite(self.live if live is None else live)
        self.reasons = livecheck.differences(self.dist, SITE, "42",
                                             get=self.site)
        return [r for r in self.reasons if not r.startswith("    ")]

    def test_a_rebuild_of_the_same_data_is_not_a_difference(self):
        self.assertEqual(self.differences(), [])

    def test_every_built_file_is_fetched_past_the_edge_cache(self):
        self.differences()
        self.assertEqual(len(self.site.urls), len(self.built))
        for url in self.site.urls:
            self.assertTrue(url.endswith("?ci=42"), url)

    def test_an_edited_venue_is_a_difference(self):
        self.live["data/venues.json"] = data(venues=("Lincoln Sq.",))
        self.assertEqual(self.differences(),
                         ["data/venues.json: differs from the live copy"])

    def test_a_data_difference_names_the_section(self):
        self.live["data/venues.json"] = data(venues=("Lincoln Sq.",))
        self.differences()
        self.assertIn("    sections that differ: venues", self.reasons)

    def test_a_changed_code_file_is_a_difference(self):
        self.live["app.js"] = b"render()"
        self.assertEqual(self.differences(),
                         ["app.js: differs from the live copy"])

    def test_a_text_difference_is_shown_in_the_log(self):
        self.live["index.html"] = (self.built["index.html"]
                                   + b"\n<script src=/cdn-cgi/x.js></script>")
        self.differences()
        shown = "\n".join(self.reasons)
        self.assertIn("-<script src=/cdn-cgi/x.js></script>", shown)
        self.assertIn("bytes", shown)

    def test_a_long_changed_line_is_cut_short(self):
        self.live["app.js"] = b"x" * 5000
        self.differences()
        self.assertLess(max(len(r) for r in self.reasons), 300)

    def test_a_binary_difference_says_where(self):
        self.live["fonts/face.woff2"] = bytes(range(255)) + b"\x00"
        self.differences()
        self.assertIn("first differing byte at offset 255",
                      "\n".join(self.reasons))

    def test_a_changed_binary_file_is_a_difference(self):
        self.live["fonts/face.woff2"] = bytes(range(255))
        self.assertEqual(len(self.differences()), 1)

    def test_a_file_the_live_site_lacks_is_a_difference(self):
        del self.live["app.js"]
        self.assertEqual(self.differences(), ["app.js: not on the live site"])

    def test_an_unserved_cname_is_not_a_difference(self):
        del self.live["CNAME"]
        self.assertEqual(self.differences(), [])

    def test_the_edge_may_write_above_robots_txt(self):
        self.live["robots.txt"] = (b"# BEGIN Cloudflare Managed content\n"
                                   + self.built["robots.txt"])
        self.assertEqual(self.differences(), [])

    def test_a_change_to_our_part_of_robots_txt_is_still_a_difference(self):
        self.live["robots.txt"] = (b"# BEGIN Cloudflare Managed content\n"
                                   b"Sitemap: https://example.test/old.xml\n")
        self.assertEqual(self.differences(),
                         ["robots.txt: differs from the live copy"])

    BEACON = (b'<script defer src="https://static.cloudflareinsights.com/'
              b'beacon.min.js/v1" integrity="sha512-x" data-cf-beacon=\'{"t":1}\''
              b' crossorigin="anonymous"></script>')

    def with_beacon(self, before=b"", after=b"\n"):
        self.built["index.html"] = b"<html>\n<body>\nhello\n</body>\n</html>\n"
        (self.dist / "index.html").write_bytes(self.built["index.html"])
        self.live["index.html"] = self.built["index.html"].replace(
            b"</body>", before + self.BEACON + after + b"</body>")

    def test_the_edge_beacon_is_not_a_difference(self):
        for before, after in ((b"", b"\n"), (b"", b"\r\n"), (b"", b"")):
            with self.subTest(after=after):
                self.with_beacon(before, after)
                self.assertEqual(self.differences(), [])

    def test_the_edge_beacon_is_reported_when_seen(self):
        self.with_beacon()
        notes = []
        livecheck.differences(self.dist, SITE, "42", get=LiveSite(self.live),
                              notes=notes)
        self.assertEqual(len(notes), 1)
        self.assertIn("index.html", notes[0])

    def test_a_real_change_beside_the_beacon_is_still_a_difference(self):
        self.with_beacon()
        self.live["index.html"] = self.live["index.html"].replace(b"hello", b"hi")
        self.assertEqual(self.differences(),
                         ["index.html: differs from the live copy"])

    def test_any_other_injected_script_is_a_difference(self):
        self.with_beacon()
        self.live["index.html"] = self.live["index.html"].replace(
            b"static.cloudflareinsights.com", b"tracker.example")
        self.assertEqual(self.differences(),
                         ["index.html: differs from the live copy"])

    def test_the_beacon_is_only_excused_in_html(self):
        self.live["app.js"] = self.built["app.js"] + b"\n" + self.BEACON
        self.assertEqual(self.differences(),
                         ["app.js: differs from the live copy"])

    def test_the_edge_may_not_write_above_anything_else(self):
        self.live["app.js"] = b"injected();" + self.built["app.js"]
        self.assertEqual(self.differences(),
                         ["app.js: differs from the live copy"])

    def test_a_fetch_that_fails_publishes(self):
        self.live["app.js"] = OSError("HTTP Error 503: Service Unavailable")
        reasons = self.differences()
        self.assertEqual(len(reasons), 1)
        self.assertIn("app.js: could not be fetched", reasons[0])

    def test_live_data_that_will_not_parse_publishes(self):
        self.live["data/venues.json"] = b"<html>502 Bad Gateway</html>"
        reasons = self.differences()
        self.assertEqual(len(reasons), 1)
        self.assertIn("data/venues.json: could not be compared", reasons[0])

    def test_an_empty_dist_publishes_rather_than_matching_vacuously(self):
        empty = Path(self.tmp.name) / "nothing"
        self.assertEqual(len(livecheck.differences(empty, SITE, "42",
                                                   get=LiveSite({}))), 1)


class OutputCase(unittest.TestCase):
    """The verdict reaches the workflow through $GITHUB_OUTPUT."""

    def run_main(self, reasons):
        import contextlib
        import io
        import os
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "out"
            with mock.patch.object(livecheck, "differences",
                                   return_value=reasons), \
                 mock.patch.dict(os.environ, {"GITHUB_OUTPUT": str(out)}), \
                 contextlib.redirect_stdout(io.StringIO()):
                code = livecheck.main(["--dist", tmp, "--url", SITE])
            return code, out.read_text()

    def test_no_differences_says_do_not_publish(self):
        self.assertEqual(self.run_main([]), (0, "publish=false\n"))

    def test_any_difference_says_publish_and_still_exits_zero(self):
        self.assertEqual(self.run_main(["app.js: differs from the live copy"]),
                         (0, "publish=true\n"))


if __name__ == "__main__":
    unittest.main()
