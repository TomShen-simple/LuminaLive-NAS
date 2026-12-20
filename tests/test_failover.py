import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from app import admin, resolver, scheduler, settings


CONFIG = {
    "playlist_name": "Test",
    "source_playlists": ["https://lists.test/a.m3u"],
    "groups": [{"title": "卫视", "channels": [
        {"id": "DRAGON", "name": "东方卫视"},
        {"id": "HUNAN", "name": "湖南卫视"},
    ]}],
}


def ok(url: str, elapsed: int = 300, mbps: float = 10.0) -> resolver.Validated:
    return resolver.Validated(url, elapsed, url, f"{url}/seg.ts", throughput_mbps=mbps)


class TempDataMixin:
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        (root / "config").mkdir()
        (root / "data").mkdir()
        (root / "config" / "channels.json").write_text(json.dumps(CONFIG, ensure_ascii=False), encoding="utf-8")
        patches = {
            "CHANNELS_PATH": root / "config" / "channels.json",
            "LOCAL_M3U_PATH": root / "config" / "local.m3u",
            "PLAYLIST_PATH": root / "data" / "yangshi.m3u",
            "STATUS_PATH": root / "data" / "status.json",
            "SELECTION_PATH": root / "data" / "selection.json",
            "SOURCE_CACHE_DIR": root / "data" / "sources",
            "BACKUP_DIR": root / "data" / "backups",
            "REFRESH_REQUEST_PATH": root / "data" / "refresh.request",
            "EXTRA_M3U_URLS": (),
            "BACKUP_SOURCES": 2,
        }
        self.patchers = [mock.patch.object(settings, key, value) for key, value in patches.items()]
        self.patchers.append(mock.patch.object(resolver, "host_allowed", return_value=True))
        # load_config's default argument was bound at import time.
        self.patchers.append(mock.patch.object(
            resolver, "load_config",
            side_effect=lambda path=None: json.loads(patches["CHANNELS_PATH"].read_text(encoding="utf-8")),
        ))
        for patcher in self.patchers:
            patcher.start()

    def tearDown(self) -> None:
        for patcher in reversed(self.patchers):
            patcher.stop()
        self.tmp.cleanup()


class SourceCacheTest(TempDataMixin, unittest.TestCase):
    URL = "https://lists.test/a.m3u"
    TEXT = "#EXTM3U\n#EXTINF:-1,东方卫视\nhttps://cdn.test/dragon.m3u8\n"

    def test_successful_download_is_cached_and_used_when_source_fails(self) -> None:
        with mock.patch.object(resolver, "fetch", return_value=(self.TEXT.encode(), self.URL)):
            text, info = resolver.load_source(self.URL)
        self.assertEqual("fresh", info["state"])
        self.assertEqual(1, info["entries"])

        with mock.patch.object(resolver, "fetch", side_effect=OSError("timed out")):
            text, info = resolver.load_source(self.URL)
        self.assertEqual("cached", info["state"])
        self.assertEqual(self.TEXT, text)
        self.assertIn("timed out", info["error"])

    def test_dns_failure_still_uses_cache(self) -> None:
        with mock.patch.object(resolver, "fetch", return_value=(self.TEXT.encode(), self.URL)):
            resolver.load_source(self.URL)
        with mock.patch.object(resolver, "host_allowed", return_value=False), \
                mock.patch.object(resolver, "fetch", side_effect=AssertionError("must not fetch")):
            text, info = resolver.load_source(self.URL)
        self.assertEqual("cached", info["state"])
        self.assertEqual(self.TEXT, text)

    def test_expired_or_missing_cache_reports_failure(self) -> None:
        with mock.patch.object(resolver, "fetch", side_effect=OSError("refused")):
            text, info = resolver.load_source(self.URL)
        self.assertIsNone(text)
        self.assertEqual("failed", info["state"])

        with mock.patch.object(resolver, "fetch", return_value=(self.TEXT.encode(), self.URL)):
            resolver.load_source(self.URL)
        cache = resolver._source_cache_path(self.URL)
        old = time.time() - settings.SOURCE_CACHE_MAX_AGE - 60
        os.utime(cache, (old, old))
        with mock.patch.object(resolver, "fetch", side_effect=OSError("refused")):
            text, info = resolver.load_source(self.URL)
        self.assertIsNone(text)
        self.assertEqual("failed", info["state"])

    def test_empty_download_does_not_overwrite_cache(self) -> None:
        with mock.patch.object(resolver, "fetch", return_value=(self.TEXT.encode(), self.URL)):
            resolver.load_source(self.URL)
        with mock.patch.object(resolver, "fetch", return_value=(b"<html>blocked</html>", self.URL)):
            text, info = resolver.load_source(self.URL)
        self.assertEqual("cached", info["state"])
        self.assertEqual(self.TEXT, text)


class StickyAndBackupTest(TempDataMixin, unittest.TestCase):
    def test_previous_selection_survives_candidate_cut_and_is_checked_first(self) -> None:
        lines = ["#EXTM3U"]
        for index in range(12):
            lines += ["#EXTINF:-1,东方卫视", f"https://h{index}.test/dragon.m3u8"]
        text = "\n".join(lines) + "\n"
        with mock.patch.object(settings, "MAX_CANDIDATES", 4), mock.patch.object(
            resolver, "fetch", return_value=(text.encode(), "https://lists.test/a.m3u")
        ):
            pool, report = resolver.gather_candidates(CONFIG, {"DRAGON": ["https://h11.test/dragon.m3u8"]})
        urls = [item.url for item in pool["DRAGON"]]
        self.assertEqual("https://h11.test/dragon.m3u8", urls[0])
        self.assertEqual(4, len(urls))
        self.assertEqual("fresh", report[0]["state"])

    def test_returns_primary_and_backups_preferring_other_hosts(self) -> None:
        candidates = [
            resolver.Candidate("东方卫视", "https://a.test/1.m3u8", 0),
            resolver.Candidate("东方卫视", "https://a.test/2.m3u8", 0),
            resolver.Candidate("东方卫视", "https://b.test/1.m3u8", 0),
            resolver.Candidate("东方卫视", "https://c.test/1.m3u8", 0),
        ]
        speeds = {"https://a.test/1.m3u8": 19, "https://a.test/2.m3u8": 18, "https://b.test/1.m3u8": 9, "https://c.test/1.m3u8": 8}
        with mock.patch.object(resolver, "validate", side_effect=lambda u: ok(u, mbps=speeds[u])):
            _, ranked = resolver.resolve_channel_ranked("DRAGON", candidates)
        self.assertEqual(
            ["https://a.test/1.m3u8", "https://b.test/1.m3u8", "https://c.test/1.m3u8"],
            [checked.url for _, checked in ranked],
        )

    def test_healthy_previous_primary_is_kept_over_slightly_faster_source(self) -> None:
        old = resolver.Candidate("东方卫视", "https://old.test/live.m3u8", 0)
        new = resolver.Candidate("东方卫视", "https://new.test/live.m3u8", 0)
        speeds = {old.url: 6.0, new.url: 12.0}
        with mock.patch.object(settings, "BACKUP_SOURCES", 1), mock.patch.object(
            resolver, "validate", side_effect=lambda u: ok(u, mbps=speeds[u])
        ):
            _, ranked = resolver.resolve_channel_ranked("DRAGON", [new, old], previous_primary=old.url)
            _, fresh = resolver.resolve_channel_ranked("DRAGON", [new, old])
        self.assertEqual(old.url, ranked[0][1].url)
        self.assertEqual(new.url, fresh[0][1].url)

    def test_refresh_writes_selection_with_backups_and_source_report(self) -> None:
        text = (
            "#EXTM3U\n"
            "#EXTINF:-1,东方卫视\nhttps://a.test/dragon.m3u8\n"
            "#EXTINF:-1,东方卫视\nhttps://b.test/dragon.m3u8\n"
            "#EXTINF:-1,湖南卫视\nhttps://a.test/hunan.m3u8\n"
        )
        with mock.patch.object(resolver, "fetch", return_value=(text.encode(), "https://lists.test/a.m3u")), \
                mock.patch.object(resolver, "validate", side_effect=lambda u: ok(u)):
            status = resolver.refresh()
        selection = resolver.load_selection()
        self.assertEqual(2, len(selection["DRAGON"]))
        self.assertEqual(1, status["channels"]["DRAGON"]["backups"])
        self.assertEqual(1, status["backupSources"])
        self.assertEqual("fresh", status["sources"][0]["state"])
        self.assertIn("https://a.test/dragon.m3u8", settings.PLAYLIST_PATH.read_text(encoding="utf-8"))


class WatchdogTest(TempDataMixin, unittest.TestCase):
    def seed(self) -> None:
        selection = {
            "DRAGON": [
                {"url": "https://dead.test/dragon.m3u8", "validationMs": 200, "throughputMbps": 9.0, "local": False},
                {"url": "https://dead2.test/dragon.m3u8", "validationMs": 300, "throughputMbps": 8.0, "local": False},
                {"url": "https://alive.test/dragon.m3u8", "validationMs": 400, "throughputMbps": 7.0, "local": False},
            ],
            "HUNAN": [
                {"url": "https://ok.test/hunan.m3u8", "validationMs": 250, "throughputMbps": 9.0, "local": False},
            ],
        }
        resolver.save_selection(selection)
        resolver.atomic_write(settings.PLAYLIST_PATH, resolver.render(
            CONFIG, {key: resolver._entry_validated(value[0]) for key, value in selection.items()}
        ))
        resolver.atomic_write(settings.STATUS_PATH, json.dumps({
            "ok": True,
            "channels": {key: resolver.channel_status(value) for key, value in selection.items()},
        }))

    def test_dead_primary_is_replaced_by_first_working_backup(self) -> None:
        self.seed()
        calls = []

        def alive(url, **kwargs):
            calls.append(url)
            self.assertEqual(0.0, kwargs["min_mbps"])
            return None if "dead" in url else ok(url)

        with mock.patch.object(resolver, "validate", side_effect=alive):
            report = resolver.watchdog()
        self.assertEqual(["DRAGON"], report["switched"])
        self.assertEqual([], report["down"])
        self.assertEqual(2, calls.count("https://dead.test/dragon.m3u8"), "primary is retried once")
        playlist = settings.PLAYLIST_PATH.read_text(encoding="utf-8")
        self.assertIn("https://alive.test/dragon.m3u8", playlist)
        self.assertNotIn("https://dead.test/dragon.m3u8", playlist)
        selection = resolver.load_selection()
        self.assertEqual(
            ["https://alive.test/dragon.m3u8", "https://dead2.test/dragon.m3u8"],
            [entry["url"] for entry in selection["DRAGON"]],
        )
        status = json.loads(settings.STATUS_PATH.read_text(encoding="utf-8"))
        self.assertEqual("alive.test", status["channels"]["DRAGON"]["upstreamHost"])
        self.assertIn("switchedAt", status["channels"]["DRAGON"])
        self.assertEqual(["DRAGON"], status["watchdog"]["switched"])

    def test_transient_failure_does_not_switch(self) -> None:
        self.seed()
        attempts = {"n": 0}

        def flaky(url, **kwargs):
            if url == "https://dead.test/dragon.m3u8":
                attempts["n"] += 1
                return None if attempts["n"] == 1 else ok(url)
            return ok(url)

        before = settings.PLAYLIST_PATH.read_text(encoding="utf-8")
        with mock.patch.object(resolver, "validate", side_effect=flaky):
            report = resolver.watchdog()
        self.assertEqual([], report["switched"])
        self.assertEqual(before, settings.PLAYLIST_PATH.read_text(encoding="utf-8"))

    def test_channel_without_working_source_is_reported_down(self) -> None:
        self.seed()
        with mock.patch.object(resolver, "validate", side_effect=lambda url, **_: None if "hunan" in url else ok(url)):
            report = resolver.watchdog()
        self.assertEqual(["HUNAN"], report["down"])
        status = json.loads(settings.STATUS_PATH.read_text(encoding="utf-8"))
        self.assertTrue(status["channels"]["HUNAN"]["down"])
        dashboard = admin.dashboard()
        hunan = next(item for item in dashboard["channels"] if item["id"] == "HUNAN")
        dragon = next(item for item in dashboard["channels"] if item["id"] == "DRAGON")
        self.assertFalse(hunan["online"])
        self.assertTrue(hunan["down"])
        self.assertTrue(dragon["online"])
        self.assertEqual(2, dragon["backups"])

    def test_scheduler_starts_early_full_scan_when_channels_are_down(self) -> None:
        with mock.patch.object(settings, "WATCHDOG_INTERVAL", 1), \
                mock.patch.object(settings, "WATCHDOG_REFRESH_COOLDOWN", 0), \
                mock.patch.object(scheduler, "watchdog", return_value={"switched": [], "down": ["HUNAN"]}) as watch:
            started = time.monotonic()
            scheduler.wait_for_next_refresh(started, started + 30)
        self.assertLess(time.monotonic() - started, 10)
        watch.assert_called_once()

    def test_scheduler_survives_watchdog_errors(self) -> None:
        with mock.patch.object(scheduler, "watchdog", side_effect=RuntimeError("boom")):
            self.assertEqual({}, scheduler.run_watchdog())


if __name__ == "__main__":
    unittest.main()
