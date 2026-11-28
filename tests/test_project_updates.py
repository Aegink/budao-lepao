"""Release checks use synthetic HTTP responses only; no external requests."""
import io
import json
import threading
import time
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request

import project_updates as updates


class Clock:
    def __init__(self):
        self.value = 0.0

    def __call__(self):
        return self.value

    def advance(self, seconds):
        self.value += seconds


class Response(io.BytesIO):
    def __init__(self, payload, *, raw=False, url=updates.API_URL, status=200, headers=None):
        super().__init__(payload if raw else json.dumps(payload).encode())
        self.url, self.status = url, status
        self.headers = headers or {}
        self.read_sizes = []

    def getcode(self):
        return self.status

    def geturl(self):
        return self.url

    def read(self, size=-1):
        self.read_sizes.append(size)
        return super().read(size)


class Opener:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []
        self.lock = threading.Lock()

    def open(self, request, *, timeout):
        with self.lock:
            self.calls.append((request, timeout))
            response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


def asset(name="budao-lepao-windows.zip", tag="v3.0.0-rc.2", **changes):
    return {"name": name, "state": "uploaded", "size": 12345,
            "browser_download_url": "https://github.com/" + updates.FORK + "/releases/download/" + tag + "/" + name,
            **changes}


def release(tag="v3.0.0-rc.2", **changes):
    return {"tag_name": tag, "draft": False, "prerelease": "-" in tag,
            "html_url": "https://github.com/" + updates.FORK + "/releases/tag/" + tag,
            "body": "Published release notes", "assets": [asset(tag=tag)], **changes}


class ProjectUpdateTests(unittest.TestCase):
    def checker(self, *payloads, version="3.0.0-rc.1"):
        opener = Opener(*(item if isinstance(item, (Response, Exception)) else Response(item) for item in payloads))
        clock = Clock()
        return updates.ProjectUpdates(version, opener=opener, clock=clock), opener, clock

    def test_read_and_module_status_do_not_open_a_connection(self):
        checker, opener, _ = self.checker()
        with patch.object(updates, "_DEFAULT", checker), patch.object(urllib.request.OpenerDirector, "open", side_effect=AssertionError("network forbidden")):
            self.assertEqual(checker.read()["status"], "current")
            self.assertIsNone(updates.get_update_status()["checked_at"])
            checker.read()["status"] = "changed"
            self.assertEqual(checker.read()["status"], "current")
        self.assertEqual(opener.calls, [])

    def test_fixed_anonymous_request_and_safe_zip_metadata(self):
        digest = "ab" * 32
        checker, opener, _ = self.checker([release(assets=[asset(digest="sha256:" + digest), asset("SHA256SUMS.txt")])])
        result = checker.check()
        self.assertEqual(result["status"], "update_available")
        self.assertEqual(result["current_version"], "3.0.0-rc.1")
        self.assertEqual(result["latest_version"], "3.0.0-rc.2")
        self.assertEqual(result["download_sha256"], digest)
        self.assertTrue(result["download_url"].endswith("/v3.0.0-rc.2/budao-lepao-windows.zip"))
        self.assertTrue(result["checksums_url"].endswith("/v3.0.0-rc.2/SHA256SUMS.txt"))
        self.assertEqual(result["download_size"], 12345)
        self.assertTrue(result["checked_at"].endswith("Z"))
        self.assertEqual(len(opener.calls), 1)
        request, timeout = opener.calls[0]
        self.assertEqual(request.full_url, updates.API_URL)
        self.assertEqual(request.get_method(), "GET")
        self.assertIsNone(request.data)
        self.assertEqual(timeout, 4)
        self.assertNotIn("Authorization", dict(request.header_items()))

    def test_semver_precedence_including_numeric_rc_and_build_metadata(self):
        order = ["1.0.0-alpha", "1.0.0-alpha.1", "1.0.0-alpha.beta", "1.0.0-beta",
                 "1.0.0-beta.2", "1.0.0-beta.11", "1.0.0-rc.1", "1.0.0"]
        versions = [updates._version(value) for value in order]
        self.assertEqual(sorted(reversed(versions)), versions)
        self.assertGreater(updates._version("v3.0.0-rc.10"), updates._version("3.0.0-rc.2"))
        self.assertGreater(updates._version("3.10.0"), updates._version("3.9.99"))
        self.assertEqual(updates._version("v3.0.0+build.1"), updates._version("3.0.0+build.2"))
        for invalid in ("3.0", "03.0.0", "3.0.0-rc.01", "3.0.0-", " 3.0.0", "V3.0.0", "x" * 129):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                updates._version(invalid)

    def test_rc_build_considers_prereleases_and_selects_semver_not_response_order(self):
        checker, _, _ = self.checker([release("v3.0.0-rc.2"), release("v3.0.0-rc.10"), release("v2.9.9"),
                                      release("nightly"), release("v99.0.0", draft=True)])
        self.assertEqual(checker.check()["latest_version"], "3.0.0-rc.10")

    def test_stable_build_filters_both_prerelease_flag_and_prerelease_tags(self):
        checker, _, _ = self.checker([release("v3.1.0-rc.1", prerelease=False),
                                      release("v3.1.0", prerelease=True), release("v3.0.0")], version="3.0.0")
        result = checker.check()
        self.assertEqual((result["status"], result["latest_version"]), ("up_to_date", "3.0.0"))
        checker, _, _ = self.checker([release("v4.0.0-rc.1")], version="3.0.0")
        self.assertEqual(checker.check()["status"], "no_release")

    def test_equal_or_older_release_never_offers_a_downgrade(self):
        for tag in ("v3.0.0-rc.1", "v2.9.0"):
            checker, _, _ = self.checker([release(tag)])
            with self.subTest(tag=tag):
                self.assertEqual(checker.check()["status"], "up_to_date")

    def test_empty_list_and_only_nightly_or_draft_are_no_release(self):
        for releases in ([], [release("nightly")], [release(draft=True)]):
            checker, _, _ = self.checker(releases)
            with self.subTest(releases=releases):
                self.assertEqual(checker.check()["status"], "no_release")

    def test_safe_release_page_remains_when_no_valid_zip_is_published(self):
        bad_assets = [asset("tool.exe"), asset(browser_download_url="https://evil.example/payload.zip"),
                      asset("../evil.zip"), asset(state="new"), asset(size=True), asset(size=0),
                      asset("other.zip", tag="v9.0.0"), asset(browser_download_url="https://github.com/other/repo/releases/download/v3.0.0-rc.2/file.zip")]
        checker, _, _ = self.checker([release(assets=bad_assets)])
        result = checker.check()
        self.assertEqual(result["status"], "update_available")
        self.assertIsNone(result["download_url"])
        self.assertTrue(result["release_url"].startswith("https://github.com/" + updates.FORK + "/releases/tag/"))

    def test_release_urls_must_match_the_fixed_fork_and_exact_tag(self):
        good = release()["html_url"]
        unsafe = [good.replace("https:", "http:"), good.replace("github.com", "github.com.evil.test"),
                  good.replace("github.com", "user:password@github.com"), good + "?token=secret", good + "#x",
                  good.replace("xiyuchengxu", "other"), good.replace("rc.2", "rc.3"), good + "/extra"]
        for value in unsafe:
            checker, _, _ = self.checker([release(html_url=value)])
            with self.subTest(value=value):
                result = checker.check()
                self.assertEqual(result["status"], "unavailable")
                self.assertIsNone(result["release_url"])

    def test_asset_queries_userinfo_encoded_slashes_and_fragments_are_rejected(self):
        good = asset()["browser_download_url"]
        unsafe = [good + "?x=y", good + "#x", good.replace("github.com", "attacker@github.com"),
                  good.replace("github.com", "github.com:443"), good.replace("windows.zip", "windows%2Fpayload.zip")]
        for value in unsafe:
            checker, _, _ = self.checker([release(assets=[asset(browser_download_url=value)])])
            with self.subTest(value=value):
                self.assertIsNone(checker.check()["download_url"])

    def test_notes_are_bounded_plain_text_without_scripts_links_or_controls(self):
        notes = "<h1>版本说明</h1><script>alert(1)</script><style>bad-css</style>\n[下载](https://evil.example)\x1b[31m红色\x1b[0m\u202e\x00" + "改进" * 5000
        checker, _, _ = self.checker([release(body=notes)])
        text = checker.check()["notes"]
        self.assertIn("版本说明", text)
        self.assertIn("下载", text)
        self.assertNotIn("alert", text)
        self.assertNotIn("bad-css", text)
        for forbidden in ("<", ">", "evil.example", "\x1b", "\u202e", "\x00"):
            self.assertNotIn(forbidden, text)
        self.assertLessEqual(len(text), 4000)

    def test_body_limit_applies_with_and_without_content_length(self):
        for headers in ({}, {"Content-Length": str(updates.MAX_RESPONSE_BYTES + 1)}, {"Content-Length": "not-a-number"}):
            response = Response(b"x" * (updates.MAX_RESPONSE_BYTES + 20), raw=True, headers=headers)
            checker, _, _ = self.checker(response)
            with self.subTest(headers=headers):
                self.assertEqual(checker.check()["status"], "unavailable")
                self.assertTrue(all(size == updates.MAX_RESPONSE_BYTES + 1 for size in response.read_sizes))

    def test_malformed_schema_or_json_never_crashes_or_emits_raw_exceptions(self):
        for payload in ({"message": "rate limited"}, [None], [release(draft="false")],
                        [release(body={"bad": True})], [release(assets={})]):
            checker, _, _ = self.checker(payload)
            with self.subTest(payload=payload):
                self.assertEqual(checker.check()["status"], "unavailable")
        checker, _, _ = self.checker(Response(b"{not-json", raw=True))
        self.assertEqual(checker.check()["status"], "unavailable")
        checker, _, _ = self.checker(OSError("SECRET local config path"))
        result = checker.check()
        self.assertEqual(result["status"], "unavailable")
        self.assertNotIn("SECRET", result["notes"])

    def test_http_errors_are_unavailable_and_redirects_are_not_followed(self):
        checker, _, _ = self.checker(urllib.error.HTTPError(updates.API_URL, 403, "rate limit", {}, None))
        self.assertEqual(checker.check()["status"], "unavailable")
        handler = updates._NoRedirect()
        request = urllib.request.Request(updates.API_URL)
        with self.assertRaises(urllib.error.HTTPError):
            handler.redirect_request(request, None, 302, "redirect", {}, "https://evil.example")
        checker, _, _ = self.checker(Response([], url="https://evil.example"))
        self.assertEqual(checker.check()["status"], "unavailable")

    def test_sixty_second_cache_includes_failures_and_returns_copies(self):
        checker, opener, clock = self.checker(OSError("offline"), [release()])
        first = checker.check()
        first["status"] = "changed"
        clock.advance(59.9)
        self.assertEqual(checker.check()["status"], "unavailable")
        self.assertEqual(len(opener.calls), 1)
        clock.advance(.1)
        self.assertEqual(checker.check()["status"], "update_available")
        self.assertEqual(len(opener.calls), 2)

    def test_worker_start_failure_is_unavailable_and_releases_singleflight(self):
        checker, opener, clock = self.checker([release()])
        with patch.object(threading.Thread, "start", side_effect=RuntimeError("cannot start thread")):
            self.assertEqual(checker.check()["status"], "unavailable")
        self.assertIsNone(checker._flight)
        self.assertIsNone(checker._worker)
        self.assertEqual(opener.calls, [])
        clock.advance(61)
        self.assertEqual(checker.check()["status"], "update_available")

    def test_concurrent_checks_share_one_request(self):
        entered, release_network = threading.Event(), threading.Event()
        self.addCleanup(release_network.set)

        class Blocked:
            calls = 0
            def open(self, request, *, timeout):
                self.calls += 1
                entered.set()
                release_network.wait(1)
                return Response([release()])

        opener = Blocked()
        checker = updates.ProjectUpdates(current_version="3.0.0-rc.1", opener=opener)
        results = []
        threads = [threading.Thread(target=lambda: results.append(checker.check())) for _ in range(8)]
        for thread in threads:
            thread.start()
        self.assertTrue(entered.wait(1))
        self.assertEqual(checker.read()["status"], "current")
        release_network.set()
        for thread in threads:
            thread.join(timeout=1)
            self.assertFalse(thread.is_alive())
        self.assertEqual(opener.calls, 1)
        self.assertEqual(len(results), 8)
        self.assertTrue(all(result["status"] == "update_available" for result in results))

    def test_hung_request_cannot_block_checks_or_overwrite_newer_timeout(self):
        entered, unblock = threading.Event(), threading.Event()
        self.addCleanup(unblock.set)

        class BlockedOnce:
            calls = 0
            def open(self, request, *, timeout):
                self.calls += 1
                if self.calls == 1:
                    entered.set()
                    unblock.wait(2)
                    return Response([release()])
                return Response([release("v3.0.0-rc.3")])

        opener = BlockedOnce()
        clock = Clock()
        checker = updates.ProjectUpdates(current_version="3.0.0-rc.1", opener=opener, clock=clock)
        with patch.object(updates, "CHECK_BUDGET_S", .05):
            begun = time.monotonic()
            result = checker.check()
            self.assertLess(time.monotonic() - begun, .3)
        self.assertTrue(entered.is_set())
        self.assertEqual(result["status"], "unavailable")
        worker = checker._worker
        clock.advance(61)
        self.assertEqual(checker.check()["status"], "unavailable")
        self.assertEqual(opener.calls, 1)  # No accumulation of stuck worker threads.
        unblock.set()
        worker.join(timeout=1)
        self.assertFalse(worker.is_alive())
        self.assertEqual(checker.read()["status"], "unavailable")  # Late result discarded.
        clock.advance(61)
        self.assertEqual(checker.check()["latest_version"], "3.0.0-rc.3")
        self.assertEqual(opener.calls, 2)


if __name__ == "__main__":
    unittest.main()
