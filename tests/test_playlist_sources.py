import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock
from urllib.error import URLError

from app import admin, resolver, scheduler


RAW = "https://raw.githubusercontent.com/owner/repo/main/dir/list.m3u8"
GCORE = "https://gcore.jsdelivr.net/gh/owner/repo@main/dir/list.m3u8"
M3U = "#EXTM3U\n#EXTINF:-1,CCTV-1\nhttps://cdn.test/live/cctv1.m3u8\n"
RESET = URLError(ConnectionResetError(10054, "reset"))


class PlaylistMirrorTest(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        for patcher in (
            mock.patch.object(resolver, "host_allowed", return_value=True),
            mock.patch.object(resolver.settings, "SOURCE_CACHE_DIR", Path(directory.name) / "sources"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_github_urls_get_mirrors_in_both_directions(self) -> None:
        self.assertEqual([RAW, GCORE], resolver.playlist_urls(RAW)[:2])
        from_mirror = resolver.playlist_urls(GCORE)
        self.assertEqual(GCORE, from_mirror[0])
        self.assertIn(RAW, from_mirror)
        self.assertEqual(len(from_mirror), len(set(from_mirror)))
        self.assertIn(GCORE, resolver.playlist_urls(RAW.replace("/main/", "/refs/heads/main/")))

    def test_other_and_tokenized_urls_are_never_sent_to_mirrors(self) -> None:
        for url in ("https://example.test/list.m3u", f"{RAW}?token=secret"):
            self.assertEqual([url], resolver.playlist_urls(url))

    def test_falls_back_to_mirror_when_github_is_reset(self) -> None:
        def fetch(url, *args, **kwargs):
            if "githubusercontent" in url:
                raise RESET
            return M3U.encode("utf-8"), url

        with mock.patch.object(resolver, "fetch", side_effect=fetch), self.assertLogs("lumina.resolver") as logs:
            text, info = resolver.load_source(RAW)
        self.assertEqual(M3U, text)
        self.assertEqual(("fresh", "gcore.jsdelivr.net", True, 1), (
            info["state"], info["servedBy"], info["mirror"], info["entries"]
        ))
        self.assertNotIn("error", info)
        self.assertIn("连接被重置", "\n".join(logs.output))

        # The mirror's copy is cached under the configured URL for the next outage.
        with mock.patch.object(resolver, "fetch", side_effect=RESET), self.assertLogs("lumina.resolver"):
            text, info = resolver.load_source(RAW)
        self.assertEqual((M3U, "cached", "连接被重置"), (text, info["state"], info["error"]))

    def test_unchanged_playlist_keeps_its_cache_fresh(self) -> None:
        with mock.patch.object(resolver, "fetch", return_value=(M3U.encode("utf-8"), RAW)):
            resolver.load_source(RAW)
            cache = resolver._source_cache_path(RAW)
            old = time.time() - resolver.settings.SOURCE_CACHE_MAX_AGE - 60
            os.utime(cache, (old, old))
            resolver.load_source(RAW)
        self.assertGreater(cache.stat().st_mtime, time.time() - 60)

    def test_reports_failure_without_leaking_query(self) -> None:
        with mock.patch.object(resolver, "fetch", side_effect=RESET), self.assertLogs("lumina.resolver") as logs:
            text, report = resolver.load_source("https://example.test/list.m3u?token=secret")
        self.assertIsNone(text)
        self.assertEqual("failed", report["state"])
        self.assertEqual("example.test/list.m3u", report["source"])
        self.assertEqual("连接被重置", report["error"])
        self.assertNotIn("secret", json.dumps(report) + "\n".join(logs.output))

    def test_block_page_with_http_200_counts_as_failure(self) -> None:
        with mock.patch.object(
            resolver, "fetch", return_value=(b"<html>blocked</html>", "https://example.test/list.m3u")
        ), self.assertLogs("lumina.resolver"):
            _, info = resolver.load_source("https://example.test/list.m3u")
        self.assertEqual("failed", info["state"])
        self.assertIn("M3U", info["error"])


class WatchdogDeadlineTest(unittest.TestCase):
    def test_all_steps_of_a_probe_share_one_deadline(self) -> None:
        playlist = b"#EXTM3U\n#EXTINF:4.0,\nseg1.ts\n#EXTINF:4.0,\nseg2.ts\n"
        segment = (b"\x47" + b"\x00" * 187) * 100
        with mock.patch.object(resolver, "host_allowed", return_value=True), mock.patch.object(
            resolver, "fetch", return_value=(playlist, "https://cdn.test/live.m3u8")
        ) as fetch, mock.patch.object(
            resolver, "fetch_sample", return_value=(segment, "https://cdn.test/seg1.ts", 50)
        ) as sample:
            started = time.monotonic()
            self.assertTrue(resolver._alive("https://cdn.test/live.m3u8"))
        deadline = fetch.call_args.kwargs["deadline"]
        self.assertEqual(deadline, sample.call_args.kwargs["deadline"])
        self.assertLessEqual(deadline - started, resolver.settings.PROBE_TIMEOUT + 1)


class PlaylistReportTest(unittest.TestCase):
    config = {
        "source_playlists": ["https://example.test/list.m3u"],
        "groups": [{"title": "央视", "channels": [{"id": "CCTV1", "name": "CCTV-1"}]}],
    }

    def test_failed_scan_still_shows_playlist_errors_on_dashboard(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "channels.json").write_text(json.dumps(self.config), encoding="utf-8")
            with mock.patch.multiple(
                resolver.settings,
                CHANNELS_PATH=root / "channels.json",
                STATUS_PATH=root / "status.json",
                PLAYLIST_PATH=root / "yangshi.m3u",
                LOCAL_M3U_PATH=root / "local.m3u",
                SELECTION_PATH=root / "selection.json",
                SOURCE_CACHE_DIR=root / "sources",
                EXTRA_M3U_URLS=(),
            ), mock.patch.object(resolver, "load_config", return_value=self.config), mock.patch.object(
                resolver, "host_allowed", return_value=True
            ), mock.patch.object(resolver, "fetch", side_effect=RESET), self.assertLogs():
                scheduler.run_once()
                result = admin.dashboard()
        self.assertFalse(result["ok"])
        self.assertEqual(
            [("https://example.test/list.m3u", "failed", "连接被重置")],
            [(item["url"], item["state"], item["error"]) for item in result["sources"]["status"]],
        )

    def test_dashboard_drops_reports_of_removed_sources(self) -> None:
        kept = "https://example.test/list.m3u"
        status = {"sources": [
            {"id": resolver.source_id(kept), "state": "fresh"},
            {"id": resolver.source_id("https://removed.test/list.m3u"), "state": "failed"},
        ]}
        self.assertEqual([kept], [item["url"] for item in admin.source_status(status, [kept])])



if __name__ == "__main__":
    unittest.main()
