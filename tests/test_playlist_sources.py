import json
import tempfile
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
        patcher = mock.patch.object(resolver, "host_allowed", return_value=True)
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
            result = resolver.fetch_playlist(RAW)
        self.assertEqual(("gcore.jsdelivr.net", 1, ""), (result.served_by, result.entries, result.error))
        self.assertIn("连接被重置", "\n".join(logs.output))

    def test_reports_failure_without_leaking_query(self) -> None:
        with mock.patch.object(resolver, "fetch", side_effect=RESET), self.assertLogs("lumina.resolver") as logs:
            result = resolver.fetch_playlist("https://example.test/list.m3u?token=secret")
        report = result.report()
        self.assertFalse(report["ok"])
        self.assertEqual("example.test/list.m3u", report["source"])
        self.assertEqual("连接被重置", report["error"])
        self.assertNotIn("secret", json.dumps(report) + "\n".join(logs.output))

    def test_block_page_with_http_200_counts_as_failure(self) -> None:
        with mock.patch.object(
            resolver, "fetch", return_value=(b"<html>blocked</html>", "https://example.test/list.m3u")
        ), self.assertLogs("lumina.resolver"):
            result = resolver.fetch_playlist("https://example.test/list.m3u")
        self.assertIn("M3U", result.error)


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
                EXTRA_M3U_URLS=(),
            ), mock.patch.object(resolver, "load_config", return_value=self.config), mock.patch.object(
                resolver, "host_allowed", return_value=True
            ), mock.patch.object(resolver, "fetch", side_effect=RESET), self.assertLogs():
                scheduler.run_once()
                result = admin.dashboard()
        self.assertFalse(result["ok"])
        self.assertEqual(
            [{"source": "example.test/list.m3u", "ok": False, "entries": 0, "servedBy": None, "error": "连接被重置"}],
            result["playlists"],
        )


if __name__ == "__main__":
    unittest.main()
