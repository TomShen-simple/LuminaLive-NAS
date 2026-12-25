from __future__ import annotations

import os
from pathlib import Path


CONFIG_DIR = Path(os.environ.get("CONFIG_DIR", "/config"))
DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
CHANNELS_PATH = CONFIG_DIR / "channels.json"
LOCAL_M3U_PATH = CONFIG_DIR / "local.m3u"
PLAYLIST_PATH = DATA_DIR / "yangshi.m3u"
STATUS_PATH = DATA_DIR / "status.json"
REFRESH_REQUEST_PATH = DATA_DIR / "refresh.request"
BACKUP_DIR = DATA_DIR / "backups"
# 每个频道当前使用的地址与备用地址，供快速巡检切换使用。
SELECTION_PATH = DATA_DIR / "selection.json"
# 远程 M3U 的最近一次成功副本；来源下载失败时回退使用。
SOURCE_CACHE_DIR = DATA_DIR / "sources"
HOST = os.environ.get("SERVER_HOST", "0.0.0.0")
PORT = int(os.environ.get("SERVER_PORT", "8780"))
REFRESH_INTERVAL = max(300, int(os.environ.get("REFRESH_INTERVAL", "1800")))
STARTUP_DELAY = max(0, int(os.environ.get("STARTUP_DELAY", "3")))
HTTP_TIMEOUT = max(3, int(os.environ.get("HTTP_TIMEOUT", "10")))
# HTTP_TIMEOUT covers one network operation; these cap everything done for one source.
PROBE_TIMEOUT = max(HTTP_TIMEOUT, int(os.environ.get("PROBE_TIMEOUT", "15")))
PLAYLIST_TIMEOUT = max(30, HTTP_TIMEOUT)
CHANNEL_WORKERS = max(1, min(64, int(os.environ.get("CHANNEL_WORKERS", "24"))))
MAX_CANDIDATES = max(1, min(20, int(os.environ.get("MAX_CANDIDATES_PER_CHANNEL", "8"))))
MAX_BANDWIDTH = max(500_000, int(os.environ.get("MAX_BANDWIDTH", "10000000")))
PROBE_SAMPLE_BYTES = max(65_536, min(2_097_152, int(os.environ.get("PROBE_SAMPLE_BYTES", "262144"))))
MIN_STREAM_MBPS = max(0.0, float(os.environ.get("MIN_STREAM_MBPS", "2.0")))
ALLOW_PRIVATE = os.environ.get("ALLOW_PRIVATE_UPSTREAMS", "false").lower() in {
    "1", "true", "yes", "on"
}
EXTRA_M3U_URLS = tuple(
    value.strip()
    for value in os.environ.get("EXTRA_M3U_URLS", "").split(",")
    if value.strip()
)
USER_AGENT = os.environ.get(
    "UPSTREAM_USER_AGENT",
    "Mozilla/5.0 (Linux; Android 14; TV) AppleWebKit/537.36 Chrome/126.0 Safari/537.36",
)
ADMIN_TOKEN = os.environ.get("ADMIN_TOKEN", "").strip()

# 每个频道除主用地址外额外保留的已验证备用地址数量（0～5）。
BACKUP_SOURCES = max(0, min(5, int(os.environ.get("BACKUP_SOURCES", "2"))))
# 快速巡检间隔（秒）：只检查正在使用的地址，失效时立即切换到备用地址。0 表示关闭。
_watchdog = int(os.environ.get("WATCHDOG_INTERVAL", "300"))
WATCHDOG_INTERVAL = 0 if _watchdog <= 0 else max(60, _watchdog)
# 巡检只确认能取到真实视频分片，用较小的采样以节省流量。
WATCHDOG_SAMPLE_BYTES = 32_768
# 巡检发现频道所有地址都失效时，距上次全量检测至少间隔这么久才提前触发全量检测。
WATCHDOG_REFRESH_COOLDOWN = 600
# 远程 M3U 下载失败时，可回退使用的本地副本最长保留天数。
SOURCE_CACHE_MAX_AGE = max(0, int(float(os.environ.get("SOURCE_CACHE_DAYS", "7")) * 86_400))
