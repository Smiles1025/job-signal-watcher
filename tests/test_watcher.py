import contextlib
import io
import json
import logging
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import watcher

CONFIG = {
    "title_pattern": r"\b(Principal|Staff|Architect)\b",
    "location_pattern": "remote",
    "boards": [{"name": "Acme", "type": "greenhouse", "token": "acme"}],
}


def greenhouse(*jobs):
    payload = {"jobs": [{"id": i, "title": t, "absolute_url": f"https://x/{i}", "location": {"name": loc}}
                        for i, t, loc in jobs]}
    return lambda url, body=None: json.dumps(payload).encode()


class WatcherTests(unittest.TestCase):
    def setUp(self):
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)
        patcher = mock.patch.object(watcher, "toast")
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_quietly(self, **kwargs):
        with contextlib.redirect_stdout(io.StringIO()):
            return watcher.run(CONFIG, self.dir, **kwargs)

    def test_filters_on_whole_words_and_location(self):
        fetch = greenhouse((1, "Principal Engineer", "Remote - US"), (2, "Staffing Lead", "Remote"),
                           (3, "Staff Engineer", "Austin, TX"), (4, "Data Architect", ""))
        found, _ = watcher.collect(CONFIG, set(), fetch)
        self.assertEqual([p["id"] for p in found], ["1", "4"])

    def test_each_location_is_judged_separately(self):
        config = {**CONFIG, "exclude_location_pattern": "Canada|Toronto"}
        self.assertFalse(watcher.location_matches("Austin, TX - Hybrid; Toronto - Remote", config))
        self.assertTrue(watcher.location_matches("Toronto - Remote; Atlanta, GA - Remote", config))

    def test_workday_detail_reveals_hidden_locations(self):
        config = {**CONFIG, "exclude_location_pattern": "New Zealand",
                  "boards": [{"name": "W", "type": "workday", "tenant": "t", "host": "wd5", "site": "s"}]}
        details = {"/job/nz": ("New Zealand, Auckland", "Flex"), "/job/us": ("USA, CA, Pleasanton", "Remote")}

        def fetch(url, body=None):
            if body:
                return json.dumps({"jobPostings": [
                    {"title": "Architect", "externalPath": path, "locationsText": "2 Locations"}
                    for path in details]}).encode()
            location, remote_type = details[url[url.index("/job/"):]]
            return json.dumps({"jobPostingInfo": {"location": location, "remoteType": remote_type}}).encode()

        found, _ = watcher.collect(config, set(), fetch)
        self.assertEqual([p["location"] for p in found], ["USA, CA, Pleasanton (remote)"])

    def test_alerts_once(self):
        alerts = []
        fetch = greenhouse((1, "Principal Engineer", "Remote"))
        for _ in range(2):
            self.run_quietly(fetch=fetch, notifier=lambda found, _: alerts.append(found))
        self.assertEqual(len(alerts), 1)

    def test_failed_alert_is_retried(self):
        fetch = greenhouse((1, "Principal Engineer", "Remote"))

        def broken(found, directory):
            raise OSError("smtp down")

        with self.assertRaises(OSError):
            self.run_quietly(fetch=fetch, notifier=broken)
        self.assertFalse((self.dir / "seen.json").exists())

    def test_dry_run_saves_nothing(self):
        self.run_quietly(fetch=greenhouse((1, "Principal Engineer", "Remote")), dry_run=True)
        self.assertEqual(list(self.dir.iterdir()), [])

    def test_one_broken_board_does_not_block_others(self):
        config = {**CONFIG, "boards": [{"name": "Bad", "type": "lever", "token": "bad"}, *CONFIG["boards"]]}
        good = greenhouse((1, "Principal Engineer", "Remote"))

        def fetch(url, body=None):
            if "lever" in url:
                raise OSError("404")
            return good(url)

        found, failed = watcher.collect(config, set(), fetch)
        self.assertEqual((len(found), failed), (1, ["Bad"]))

    def test_workday_paginates_and_handles_hidden_locations(self):
        def fetch(url, body=None):
            count = 20 if body["offset"] == 0 else 1
            return json.dumps({"jobPostings": [
                {"title": "Architect", "externalPath": f"/job/{body['offset'] + i}",
                 "locationsText": "3 Locations"} for i in range(count)]}).encode()

        board = {"tenant": "t", "host": "wd5", "site": "s"}
        jobs = watcher.fetch_workday(board, fetch)
        self.assertEqual(len(jobs), 21)
        self.assertEqual(jobs[0]["location"], "")

    def test_parses_rss_and_atom(self):
        rss = b"<rss><channel><item><title>A</title><link>https://a</link></item></channel></rss>"
        atom = (b'<feed xmlns="http://www.w3.org/2005/Atom"><entry><id>2</id><title>B</title>'
                b'<link href="https://b"/></entry></feed>')
        for feed, expected in ((rss, ("A", "https://a")), (atom, ("B", "https://b"))):
            [result] = watcher.fetch_rss({"url": "u"}, lambda url, body=None: feed)
            self.assertEqual((result["title"], result["url"]), expected)


if __name__ == "__main__":
    unittest.main()
