import html
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.parse
import urllib.request
from unittest import mock

from build_control import app as build_app
from build_control import demo, workers
from build_control import state as build_state

TOKEN = "render-token"
KEY = b"k" * 32
CHROME_CANDIDATES = (os.environ.get("CHROME_BIN", ""), "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                     "google-chrome", "google-chrome-stable", "chromium", "chromium-browser")
STATES = ("alert", "planned", "deployed", "built")
FIXTURE_ARCH = {
    "zones": [{"id": "z", "name": "Zone"}],
    "components": [
        {"id": "api", "zone": "z", "kind": "Service", "name": "API", "status": "changed"},
        {"id": "db", "zone": "z", "kind": "Store", "name": "Database", "status": "existing"},
        {"id": "page", "zone": "z", "kind": "Page", "name": "Page", "status": "new", "stations": ["make"]},
    ],
    "connections": [],
}


def chrome():
    for candidate in CHROME_CANDIDATES:
        found = candidate and (shutil.which(candidate) or (pathlib.Path(candidate).is_file() and candidate))
        if found:
            return found
    return None


def seed_fixture(directory):
    for argv in (["init", "fixture-unlinked", "--title", "Every station done, parts unlinked"],
                 ["add", "fixture-unlinked", "make", "--phase", "one", "--title", "Make the change"],
                 ["add", "fixture-unlinked", "ship", "--phase", "one", "--title", "Ship it", "--kind", "deploy"],
                 ["add", "fixture-unlinked", "tidy", "--phase", "two", "--title", "Tidy up"]):
        assert build_state.main(argv) == 0
    build_state.set_architecture("fixture-unlinked", FIXTURE_ARCH)
    for task in ("make", "ship", "tidy"):
        assert build_state.main(["set", "fixture-unlinked", task, "done"]) == 0


@unittest.skipUnless(chrome(), "needs Chrome or Chromium for the headless render")
class RenderCountsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        root = pathlib.Path(cls.tmp.name)
        cls.dir = root / "builds"
        cls.dir.mkdir()
        cls.env = mock.patch.dict(os.environ, {workers.HOME_ENV: str(root), "BUILD_STATE_DIR": str(cls.dir),
                                               "BUILD_STATE_BY": "render-test"})
        cls.env.start()
        workers.use(None)
        demo.seed()
        seed_fixture(cls.dir)
        cls.probe = mock.patch.object(build_app, "probe_worker",
                                      lambda name, fresh=False: {"live": False, "state": None, "msg": f"no terminal {name!r}"})
        cls.probe.start()
        cls.server = build_app.make_server(0, TOKEN, KEY)
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        cls.profile = root / "chrome"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.probe.stop()
        cls.env.stop()
        workers.use(None)
        cls.tmp.cleanup()

    def api_view(self, build):
        request = urllib.request.Request(f"http://127.0.0.1:{self.port}/api/build?name={urllib.parse.quote(build)}",
                                         headers={"X-Build-Token": TOKEN})
        with urllib.request.urlopen(request, timeout=20) as response:
            return json.loads(response.read())

    def dom(self, build, view):
        url = f"http://127.0.0.1:{self.port}/#token={TOKEN}&to=/p/{urllib.parse.quote(build)}/{view}"
        proc = subprocess.run([chrome(), "--headless=new", "--disable-gpu", "--no-sandbox", "--no-first-run",
                               f"--user-data-dir={self.profile}", "--window-size=1400,1000",
                               "--virtual-time-budget=8000", "--dump-dom", url],
                              capture_output=True, text=True, timeout=90)
        self.assertIn("</html>", proc.stdout, f"Chrome exited {proc.returncode} without a page: {proc.stderr[-800:]}")
        return proc.stdout

    def chip_counts(self, dom):
        counts = {}
        for state in STATES:
            match = re.search(rf'class="lm-chip c-{state}"[^>]*>.*?<b>(\d+)</b>', dom, re.S) or \
                re.search(rf'<span class="c-{state}">.*?<b>(\d+)</b>', dom, re.S)
            self.assertIsNotNone(match, f"no {state} count on the page")
            counts[state] = int(match.group(1))
        return counts

    def head_text(self, dom):
        match = re.search(r'<span class="head-count">([^<]*)</span>', dom)
        self.assertIsNotNone(match, "no header count on the page")
        return html.unescape(match.group(1))

    def builds(self):
        return sorted(path.stem for path in self.dir.glob("*.json") if build_state.ID_PATTERN.fullmatch(path.stem))

    def test_every_build_shows_the_counts_the_check_computes(self):
        self.assertEqual(self.builds(), ["bluebird-bakery-site", "fixture-unlinked"])
        for build in self.builds():
            with self.subTest(build=build):
                view = self.api_view(build)
                state = build_state.read_state(self.dir / f"{build}.json", build)
                stalled = build_app.stalled_of(view["workers"])
                report = build_state.check_build(state, stalled, view["queued"])
                self.assertEqual(view["checks"], report)
                self.assertEqual([f for f in report["findings"] if f["check"] == "counts"], [])
                process = self.dom(build, "process")
                self.assertEqual(self.head_text(process), report["headers"]["process"]["text"])
                self.assertEqual(self.chip_counts(process), report["headers"]["process"]["counts"])
                if report["findings"]:
                    self.assertIn('id="lmchecks"', process)
                arch = report["headers"]["architecture"]
                if arch is None:
                    continue
                drawn = self.dom(build, "arch")
                self.assertEqual(self.head_text(drawn), arch["text"])
                self.assertEqual(self.chip_counts(drawn), arch["counts"])
                parts = re.findall(r'<button[^>]*class="lm-part ([^"]*)"', drawn)
                self.assertEqual(len(parts), arch["total"])
                marked = {state: sum(1 for c in parts if f"st-{state}" in c.split()) for state in STATES}
                self.assertEqual(marked, arch["counts"])
                self.assertEqual(sum(1 for c in parts if not any(w.startswith("st-") for w in c.split())), arch["unmarked"])

    def test_fixture_with_unlinked_parts_shows_the_gap_and_the_banner(self):
        drawn = self.dom("fixture-unlinked", "arch")
        self.assertEqual(self.head_text(drawn), "1 of 3 parts built or deployed")
        self.assertIn("2 not changed by this build", drawn)
        banner = re.search(r'<details class="lm-checks bad" id="lmchecks"><summary><b>([^<]*)</b>', drawn)
        self.assertIsNotNone(banner)
        self.assertEqual(banner.group(1), "1 problem, 2 warnings")
        self.assertIn("part api is changed but no station builds it", drawn)


if __name__ == "__main__":
    unittest.main()
