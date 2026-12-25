from __future__ import annotations

import concurrent.futures
import hashlib
import ipaddress
import json
import logging
import os
import re
import shutil
import socket
import ssl
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlparse
from urllib.request import Request

from . import settings
from .http_client import read_chunks, urlopen


ATTR_RE = re.compile(r'([A-Za-z0-9_-]+)="([^"]*)"')
BANDWIDTH_RE = re.compile(r"(?:AVERAGE-)?BANDWIDTH=(\d+)", re.I)
RESOLUTION_TAG_RE = re.compile(r"\s*(?:\[[^\]]+\]|\([^)]*\))")
DRM_PATH_RE = re.compile(r"(?:^|/)(?:cdrm[^/]*|drm|chinadrm|widevine|playready|fairplay)(?:/|$)", re.I)

GITHUB_RAW_RE = re.compile(
    r"https://raw\.githubusercontent\.com/([^/]+)/([^/]+)/(?:refs/heads/)?([^/]+)/(.+)", re.I
)
JSDELIVR_RE = re.compile(r"https://[a-z]+\.jsdelivr\.net/gh/([^/]+)/([^/@]+)@([^/]+)/(.+)", re.I)
# raw.githubusercontent.com is often reset on mainland China networks. These serve
# the same public files; fastly comes late because its copies can lag by a day.
GITHUB_MIRRORS = (
    "https://gcore.jsdelivr.net/gh/{0}/{1}@{2}/{3}",
    "https://testingcf.jsdelivr.net/gh/{0}/{1}@{2}/{3}",
    "https://raw.githubusercontent.com/{0}/{1}/{2}/{3}",
    "https://fastly.jsdelivr.net/gh/{0}/{1}@{2}/{3}",
)
LOG = logging.getLogger("lumina.resolver")


def is_drm_url(url: str) -> bool:
    parsed = urlparse(url)
    target = f"{parsed.path}?{parsed.query}".lower()
    if "cdrm" in target or "chinadrm" in target:
        return True
    return bool(DRM_PATH_RE.search(parsed.path))


@dataclass(frozen=True)
class Candidate:
    name: str
    url: str
    source_order: int


@dataclass(frozen=True)
class Validated:
    url: str
    elapsed_ms: int
    media_url: str
    segment_url: str
    throughput_mbps: float = 0.0


class RefreshError(RuntimeError):
    def __init__(self, message: str, sources: list[dict]) -> None:
        super().__init__(message)
        self.sources = sources


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def canonical_name(value: str) -> str:
    name = RESOLUTION_TAG_RE.sub("", value).strip()
    aliases = {
        "Anhui TV": "安徽卫视",
        "Guangdong Satellite TV": "广东卫视",
        "Hebei TV": "河北卫视",
        "Hunan TV": "湖南卫视",
        "Shenzhen Satellite TV": "深圳卫视",
        "Zhejiang TV International": "浙江卫视",
    }
    if "BRTV 北京卫视" in name:
        return "北京卫视"
    for prefix, result in aliases.items():
        if name.startswith(prefix):
            return result
    cctv = re.search(r"CCTV[- ]?(\d{1,2})(\+)?", name, re.I)
    if cctv:
        return f"CCTV-{cctv.group(1)}{'+' if cctv.group(2) else ''}"
    return name


def channel_url_affinity(channel_id: str, url: str) -> int:
    """Prefer sources whose URL independently identifies the requested channel.

    Public IPTV lists occasionally label an opaque numeric relay incorrectly.
    A URL such as ``/live/cctv10hd.m3u8`` is stronger identity evidence than
    ``/tsfile/live/0011_1.m3u8`` even when the latter responds a little faster.
    """
    channel = channel_id.upper()
    if not channel.startswith("CCTV"):
        return 0
    searchable = re.sub(r"[^a-z0-9+]", "", urlparse(url).path.casefold())
    if channel == "CCTV5PLUS":
        return 2 if any(token in searchable for token in ("cctv5plus", "cctv5+", "cctv5p", "cctv5pul")) else 0
    match = re.fullmatch(r"CCTV(\d{1,2})", channel)
    if not match:
        return 0
    number = match.group(1)
    return 2 if re.search(rf"cctv0*{re.escape(number)}(?!\d)", searchable) else 0


def parse_m3u(text: str, source_order: int = 0) -> list[Candidate]:
    result: list[Candidate] = []
    pending = ""
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if line.startswith("#EXTINF"):
            pending = line
            continue
        if not pending or not line.startswith(("http://", "https://")):
            continue
        attrs = dict(ATTR_RE.findall(pending))
        label = pending.rsplit(",", 1)[-1].strip()
        name = canonical_name(attrs.get("tvg-name") or label)
        if name:
            result.append(Candidate(name=name, url=line, source_order=source_order))
        pending = ""
    return result


def load_config(path: Path = settings.CHANNELS_PATH) -> dict:
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(data.get("groups"), list) or not isinstance(data.get("source_playlists"), list):
        raise ValueError("channels.json must contain source_playlists and groups")
    return data


def host_allowed(url: str) -> bool:
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return False
    if settings.ALLOW_PRIVATE:
        return True
    try:
        addresses = socket.getaddrinfo(parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80))
        return bool(addresses) and all(ipaddress.ip_address(item[4][0]).is_global for item in addresses)
    except (OSError, ValueError):
        return False


def _redirect_host_allowed(original_url: str, final_url: str) -> bool:
    if urlparse(final_url).hostname == urlparse(original_url).hostname:
        return True
    return host_allowed(final_url)


def _deadline(seconds: float) -> float:
    return time.monotonic() + seconds


def fetch(
    url: str,
    limit: int = 1_000_000,
    range_header: str | None = None,
    deadline: float | None = None,
) -> tuple[bytes, str]:
    deadline = _deadline(settings.PROBE_TIMEOUT) if deadline is None else deadline
    headers = {"User-Agent": settings.USER_AGENT, "Accept": "*/*"}
    if range_header:
        headers["Range"] = range_header
    request = Request(url, headers=headers)
    with urlopen(request, timeout=settings.HTTP_TIMEOUT, deadline=deadline) as response:
        final_url = response.geturl()
        if not _redirect_host_allowed(url, final_url):
            raise RuntimeError("redirect target disallowed")
        body = b"".join(read_chunks(response, limit + 1, deadline))
        if len(body) > limit:
            raise RuntimeError("response too large")
        return body, final_url


def fetch_sample(
    url: str,
    sample_bytes: int = settings.PROBE_SAMPLE_BYTES,
    range_header: str | None = None,
    deadline: float | None = None,
) -> tuple[bytes, str, int]:
    """Download up to ``sample_bytes`` and return ``(data, final_url, transfer_ms)``.

    Servers that ignore ``Range`` and return ``200 OK`` with a full segment are
    capped cleanly at ``sample_bytes`` instead of failing as ``response too large``.
    """
    deadline = _deadline(settings.PROBE_TIMEOUT) if deadline is None else deadline
    headers = {"User-Agent": settings.USER_AGENT, "Accept": "*/*"}
    if range_header:
        headers["Range"] = range_header
    request = Request(url, headers=headers)
    started = time.monotonic()
    with urlopen(request, timeout=settings.HTTP_TIMEOUT, deadline=deadline) as response:
        final_url = response.geturl()
        if not _redirect_host_allowed(url, final_url):
            raise RuntimeError("redirect target disallowed")
        data = b"".join(read_chunks(response, sample_bytes, deadline))
        transfer_ms = max(1, round((time.monotonic() - started) * 1000))
        return data, final_url, transfer_ms


def _ts_contains_clear_video(data: bytes, sync_offset: int) -> bool:
    has_video_pes = False
    has_audio_pes = False
    for pos in range(sync_offset, len(data) - 187, 188):
        if data[pos] != 0x47:
            break
        pid = ((data[pos + 1] & 0x1F) << 8) | data[pos + 2]
        if pid == 0x1FFF:
            continue
        tsc = (data[pos + 3] >> 6) & 0x03
        if tsc != 0:
            return False
        afc = (data[pos + 3] >> 4) & 0x03
        if not (afc & 0x01) or not (data[pos + 1] & 0x40):
            continue
        if pid in {0x0000, 0x0001, 0x0010, 0x0011}:
            continue
        payload_start = pos + 4 + (1 + data[pos + 4] if (afc & 0x02) else 0)
        if payload_start + 4 > pos + 188:
            continue
        if data[payload_start:payload_start + 3] == b"\x00\x00\x01":
            stream_id = data[payload_start + 3]
            if 0xE0 <= stream_id <= 0xEF or stream_id == 0xFD:
                has_video_pes = True
            elif 0xC0 <= stream_id <= 0xDF or stream_id == 0xBD:
                has_audio_pes = True
    if has_audio_pes and not has_video_pes:
        return False
    return True


def looks_like_video_payload(data: bytes) -> bool:
    if len(data) < 564:
        return False
    prefix = data[:128].lstrip().lower()
    if prefix.startswith((b"<html", b"<!doctype", b"<xml", b"{", b"[", b"#extm3u")):
        return False
    limit = min(188, len(data) - 376)
    for offset in range(limit):
        if data[offset] == 0x47 and data[offset + 188] == 0x47 and data[offset + 376] == 0x47:
            return _ts_contains_clear_video(data, offset)
    head = data[:4096]
    if not any(box in head for box in (b"ftyp", b"moov", b"moof", b"styp", b"sidx")):
        return False
    if b"hdlr" in data and b"vide" not in data:
        return False
    return True


def decode_manifest(url: str, deadline: float | None = None) -> tuple[str, str]:
    if is_drm_url(url):
        raise RuntimeError("DRM HLS is excluded")
    body, final_url = fetch(url, 500_000, deadline=deadline)
    if is_drm_url(final_url):
        raise RuntimeError("DRM HLS is excluded")
    text = body.decode("utf-8-sig", errors="replace")
    if not text.startswith("#EXTM3U"):
        raise RuntimeError("not HLS")
    upper = text.upper()
    if (
        "#EXT-X-KEY" in upper
        or "#EXT-X-SESSION-KEY" in upper
        or "CHINADRM" in upper
        or "#EXT-QQHLS-DRM" in upper
    ):
        raise RuntimeError("encrypted HLS is excluded")
    return text, final_url


def rank_variants(manifest: str, base_url: str) -> list[tuple[int, str]]:
    lines = [line.strip() for line in manifest.splitlines() if line.strip()]
    choices: list[tuple[int, str]] = []
    for index, line in enumerate(lines[:-1]):
        if not line.startswith("#EXT-X-STREAM-INF") or lines[index + 1].startswith("#"):
            continue
        match = BANDWIDTH_RE.search(line)
        choices.append((int(match.group(1)) if match else 0, urljoin(base_url, lines[index + 1])))
    if not choices:
        return []
    fitting = sorted(
        (item for item in choices if not item[0] or item[0] <= settings.MAX_BANDWIDTH),
        key=lambda item: item[0],
        reverse=True,
    )
    overflow = sorted(
        (item for item in choices if item[0] > settings.MAX_BANDWIDTH),
        key=lambda item: item[0],
    )
    return fitting + overflow


def choose_variant(manifest: str, base_url: str) -> str | None:
    ranked = rank_variants(manifest, base_url)
    return ranked[0][1] if ranked else None


def _probe_segment(
    segment_url: str,
    sample_bytes: int | None = None,
    min_mbps: float | None = None,
    deadline: float | None = None,
) -> tuple[str, float]:
    if not host_allowed(segment_url) or is_drm_url(segment_url):
        raise RuntimeError("segment host disallowed")
    sample_bytes = sample_bytes or settings.PROBE_SAMPLE_BYTES
    min_mbps = settings.MIN_STREAM_MBPS if min_mbps is None else min_mbps
    segment, final_url, transfer_ms = fetch_sample(
        segment_url,
        sample_bytes=sample_bytes,
        range_header=f"bytes=0-{sample_bytes - 1}",
        deadline=deadline,
    )
    if is_drm_url(final_url):
        raise RuntimeError("DRM segment disallowed")
    if len(segment) < 16_384 or not looks_like_video_payload(segment):
        raise RuntimeError("segment is not playable video")
    throughput_mbps = round((len(segment) * 8.0) / (transfer_ms * 1000.0), 2)
    if throughput_mbps < min_mbps:
        raise RuntimeError("segment throughput too low")
    return final_url, throughput_mbps


def validate(
    url: str,
    sample_bytes: int | None = None,
    min_mbps: float | None = None,
) -> Validated | None:
    """Return a validated stream, or None.

    ``sample_bytes``/``min_mbps`` default to the full-scan settings; the
    watchdog passes a smaller sample and no throughput floor so that it only
    answers "does this stream still deliver clear video right now".
    """
    if not host_allowed(url) or is_drm_url(url):
        return None
    started = time.monotonic()
    deadline = started + settings.PROBE_TIMEOUT
    try:
        if urlparse(url).path.lower().endswith(".ts"):
            final_url, throughput_mbps = _probe_segment(url, sample_bytes, min_mbps, deadline)
            return Validated(
                url=url,
                elapsed_ms=round((time.monotonic() - started) * 1000),
                media_url=final_url,
                segment_url=final_url,
                throughput_mbps=throughput_mbps,
            )
        manifest, final_url = decode_manifest(url, deadline)
        variants = rank_variants(manifest, final_url)
        targets = variants[:2] if variants else [(0, final_url)]
        for idx, (variant_bw, target_url) in enumerate(targets):
            try:
                if variants:
                    sub_manifest, media_url = decode_manifest(target_url, deadline)
                else:
                    sub_manifest, media_url = manifest, target_url
                if "#EXT-X-ENDLIST" in sub_manifest or "#EXTINF:" not in sub_manifest:
                    continue
                uris = [
                    line.strip() for line in sub_manifest.splitlines()
                    if line.strip() and not line.startswith("#")
                ]
                if not uris:
                    continue
                chosen_uri = uris[-2] if len(uris) >= 2 else uris[-1]
                segment_url = urljoin(media_url, chosen_uri)
                probed_segment_url, throughput_mbps = _probe_segment(segment_url, sample_bytes, min_mbps, deadline)
                has_fallback = idx + 1 < len(targets)
                if has_fallback and variant_bw > 0 and throughput_mbps < (variant_bw / 1_000_000.0) * 1.1:
                    continue
                return Validated(
                    url=url,
                    elapsed_ms=round((time.monotonic() - started) * 1000),
                    media_url=media_url,
                    segment_url=probed_segment_url,
                    throughput_mbps=throughput_mbps,
                )
            except (OSError, RuntimeError, ValueError, HTTPException):
                continue
        return None
    except (OSError, RuntimeError, ValueError, HTTPException):
        return None


def requested_channels(config: dict) -> tuple[dict[str, dict], list[tuple[str, str]]]:
    lookup: dict[str, dict] = {}
    ordered: list[tuple[str, str]] = []
    for group in config["groups"]:
        group_title = str(group.get("title", "其他")).strip() or "其他"
        for item in group.get("channels", []):
            name = str(item["name"]).strip()
            channel_id = str(item.get("id") or name).strip()
            aliases = {canonical_name(name).casefold()}
            aliases.update(canonical_name(str(value)).casefold() for value in item.get("aliases", []))
            record = {"id": channel_id, "name": name, "group": group_title, "aliases": aliases}
            ordered.append((group_title, channel_id))
            for alias in aliases:
                lookup[alias] = record
    return lookup, ordered


def playlist_urls(url: str) -> list[str]:
    """Return ``url`` followed by equivalent mirrors for public GitHub files."""
    match = GITHUB_RAW_RE.fullmatch(url) or JSDELIVR_RE.fullmatch(url)
    # A query may carry a private-repository token; never derive mirrors from it.
    if not match or urlparse(url).query:
        return [url]
    return list(dict.fromkeys([url, *(mirror.format(*match.groups()) for mirror in GITHUB_MIRRORS)]))


def describe_error(exc: BaseException) -> str:
    if isinstance(exc, HTTPError):
        return f"HTTP {exc.code}"
    reason = exc.reason if isinstance(exc, URLError) and isinstance(exc.reason, BaseException) else exc
    if isinstance(reason, ConnectionResetError):
        return "连接被重置"
    if isinstance(reason, TimeoutError):
        return "连接超时"
    if isinstance(reason, ConnectionRefusedError):
        return "连接被拒绝"
    if isinstance(reason, socket.gaierror):
        return "域名解析失败"
    if isinstance(reason, ssl.SSLError):
        return "HTTPS 握手失败"
    # Other exception types can quote the full URL, including a token.
    if isinstance(reason, (RuntimeError, OSError)) and str(reason):
        return str(reason)[:120]
    return type(reason).__name__


def source_id(url: str) -> str:
    return hashlib.sha256(url.encode("utf-8")).hexdigest()[:20]


def _source_cache_path(url: str) -> Path:
    return settings.SOURCE_CACHE_DIR / f"{source_id(url)}.m3u"


def load_source(source_url: str) -> tuple[str | None, dict]:
    """Download one remote M3U: configured URL, then mirrors, then the cached copy.

    Public lists are mostly hosted on GitHub, which is often unreachable from
    mainland networks. Without a fallback a single failed download would leave
    that round with no candidates at all.
    """
    parsed = urlparse(source_url)
    # The report ends up in status.json and the log, so it names the source
    # without its query, which may hold a token.
    info: dict = {
        "id": source_id(source_url),
        "source": f"{parsed.hostname or ''}{parsed.path}",
        "state": "failed",
        "entries": 0,
    }
    for url in playlist_urls(source_url):
        host, path = urlparse(url).hostname or "", urlparse(url).path
        try:
            # DNS failure or poisoning (e.g. GitHub resolving to 0.0.0.0) lands here.
            if not host_allowed(url):
                raise RuntimeError("DNS 解析失败或解析到内网地址")
            body, _ = fetch(url, 2_000_000, deadline=_deadline(settings.PLAYLIST_TIMEOUT))
            text = body.decode("utf-8-sig", errors="replace")
            entries = len(parse_m3u(text))
            if not entries:
                raise RuntimeError("内容不是有效的 M3U 列表")
        except (OSError, RuntimeError, ValueError, HTTPException) as exc:
            error = describe_error(exc)
            LOG.warning("playlist download failed: host=%s path=%s reason=%s", host, path, error)
            info.setdefault("error", error)
            continue
        if url != source_url:
            LOG.info("playlist served by mirror: host=%s path=%s", host, path)
        info.pop("error", None)
        info.update(state="fresh", entries=entries, servedBy=host, mirror=url != source_url)
        try:
            cache = _source_cache_path(source_url)
            if not atomic_write(cache, text):
                os.utime(cache)  # unchanged content is still a fresh copy
        except OSError:
            pass
        return text, info
    cache = _source_cache_path(source_url)
    try:
        modified = cache.stat().st_mtime
        if time.time() - modified <= settings.SOURCE_CACHE_MAX_AGE:
            text = cache.read_text(encoding="utf-8", errors="replace")
            info.update(
                state="cached",
                entries=len(parse_m3u(text)),
                cachedAt=datetime.fromtimestamp(modified, timezone.utc).isoformat(timespec="seconds"),
            )
            LOG.info("playlist served from cache: source=%s cachedAt=%s", info["source"], info["cachedAt"])
            return text, info
    except OSError:
        pass
    return None, info


def gather_candidates(
    config: dict,
    sticky: dict[str, list[str]] | None = None,
) -> tuple[dict[str, list[Candidate]], list[dict]]:
    """Return per-channel candidates and a per-source download report.

    ``sticky`` maps channel ids to URLs that were selected last round; they are
    validated first and survive the MAX_CANDIDATES cut, which keeps channels on
    a known-good stream instead of hopping between equivalent sources.
    """
    lookup, _ = requested_channels(config)
    sticky = sticky or {}
    result: dict[str, list[Candidate]] = {}
    source_urls = list(dict.fromkeys(
        [str(value) for value in config["source_playlists"]] + list(settings.EXTRA_M3U_URLS)
    ))
    texts: list[str | None] = [None] * len(source_urls)
    report: list[dict] = [{}] * len(source_urls)
    if source_urls:
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(source_urls))) as executor:
            futures = {executor.submit(load_source, url): index for index, url in enumerate(source_urls)}
            for future in concurrent.futures.as_completed(futures):
                index = futures[future]
                texts[index], report[index] = future.result()
    for source_order, text in enumerate(texts):
        if not text:
            continue
        for candidate in parse_m3u(text, source_order):
            record = lookup.get(candidate.name.casefold())
            if record:
                result.setdefault(record["id"], []).append(candidate)
    if settings.LOCAL_M3U_PATH.exists():
        text = settings.LOCAL_M3U_PATH.read_text(encoding="utf-8-sig", errors="replace")
        for candidate in parse_m3u(text, -1):
            record = lookup.get(candidate.name.casefold())
            if record:
                result.setdefault(record["id"], []).insert(0, candidate)
    for channel_id, candidates in result.items():
        unique: list[Candidate] = []
        seen: set[str] = set()
        for candidate in sorted(candidates, key=lambda item: item.source_order):
            if candidate.url not in seen:
                seen.add(candidate.url)
                unique.append(candidate)
        preferred = sticky.get(channel_id, [])
        # Keep local.m3u candidates ahead of remote lists, then last round's
        # selection, then semantically identifiable URLs ahead of opaque relay
        # numbers.
        unique.sort(key=lambda item: (
            item.source_order >= 0,
            preferred.index(item.url) if item.url in preferred else len(preferred),
            -channel_url_affinity(channel_id, item.url),
            item.source_order,
        ))
        result[channel_id] = unique[: max(settings.MAX_CANDIDATES, len(preferred))]
    return result, report


def collect_candidates(config: dict) -> dict[str, list[Candidate]]:
    return gather_candidates(config)[0]


Rank = tuple[int, int, int, float, int]


def _candidate_rank(candidate: Candidate, checked: Validated, affinity: int, sticky: bool = False) -> Rank:
    is_local = 1 if candidate.source_order < 0 else 0
    healthy = checked.elapsed_ms <= 2_500 and (
        checked.throughput_mbps <= 0 or checked.throughput_mbps >= settings.MIN_STREAM_MBPS
    )
    healthy_affinity = affinity if healthy else 0
    keep_previous = 1 if sticky and healthy else 0
    capped_mbps = min(checked.throughput_mbps, 20.0)
    return (is_local, healthy_affinity, keep_previous, capped_mbps, -checked.elapsed_ms)


def _host(url: str) -> str:
    return (urlparse(url).hostname or "").lower()


def _pick_backups(ranked: list[tuple[Rank, Candidate, Validated]], count: int) -> list[tuple[Rank, Candidate, Validated]]:
    """Primary first, then backups preferring hosts not already chosen.

    A backup on the same host as the primary usually dies together with it.
    """
    if not ranked:
        return []
    chosen = [ranked[0]]
    hosts = {_host(ranked[0][2].url)}
    rest = ranked[1:]
    for item in rest:
        if len(chosen) > count:
            break
        if _host(item[2].url) not in hosts:
            chosen.append(item)
            hosts.add(_host(item[2].url))
    for item in rest:
        if len(chosen) > count:
            break
        if item not in chosen:
            chosen.append(item)
    return chosen


def resolve_channel_ranked(
    channel_id: str,
    candidates: list[Candidate],
    previous_primary: str | None = None,
) -> tuple[str, list[tuple[Candidate, Validated]]]:
    """Validate candidates and return the primary plus up to BACKUP_SOURCES backups."""
    want = 1 + settings.BACKUP_SOURCES
    ordered = sorted(candidates, key=lambda item: item.source_order >= 0)
    ranked: list[tuple[Rank, Candidate, Validated]] = []
    for candidate in ordered:
        if ranked and len(ranked) >= want:
            best_rank, best_candidate, best_checked = max(ranked, key=lambda item: item[0])
            good_enough = (
                best_candidate.source_order < 0
                or best_rank[2] == 1
                or (best_rank[1] > 0 and best_checked.elapsed_ms <= 800 and (
                    best_checked.throughput_mbps <= 0 or best_checked.throughput_mbps >= 8.0
                ))
            )
            if good_enough:
                break
        checked = validate(candidate.url)
        if not checked:
            continue
        affinity = channel_url_affinity(channel_id, candidate.url)
        sticky = previous_primary is not None and candidate.url == previous_primary
        ranked.append((_candidate_rank(candidate, checked, affinity, sticky), candidate, checked))
    ranked.sort(key=lambda item: item[0], reverse=True)
    return channel_id, [(candidate, checked) for _, candidate, checked in _pick_backups(ranked, settings.BACKUP_SOURCES)]


def resolve_channel(channel_id: str, candidates: list[Candidate]) -> tuple[str, Validated | None]:
    _, ranked = resolve_channel_ranked(channel_id, candidates)
    return channel_id, (ranked[0][1] if ranked else None)


def _selection_entry(candidate: Candidate | None, checked: Validated, local: bool | None = None) -> dict:
    return {
        "url": checked.url,
        "validationMs": checked.elapsed_ms,
        "throughputMbps": checked.throughput_mbps,
        "local": bool(candidate.source_order < 0) if candidate is not None else bool(local),
    }


def load_selection() -> dict[str, list[dict]]:
    try:
        data = json.loads(settings.SELECTION_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    channels = data.get("channels") if isinstance(data, dict) else None
    if not isinstance(channels, dict):
        return {}
    result: dict[str, list[dict]] = {}
    for channel_id, entries in channels.items():
        if isinstance(entries, list):
            valid = [item for item in entries if isinstance(item, dict) and isinstance(item.get("url"), str)]
            if valid:
                result[str(channel_id)] = valid
    return result


def save_selection(channels: dict[str, list[dict]]) -> None:
    payload = {"version": 1, "updatedAt": utc_now(), "channels": dict(sorted(channels.items()))}
    atomic_write(settings.SELECTION_PATH, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def _entry_validated(entry: dict) -> Validated:
    return Validated(
        url=entry["url"],
        elapsed_ms=int(entry.get("validationMs") or 0),
        media_url=entry["url"],
        segment_url="",
        throughput_mbps=float(entry.get("throughputMbps") or 0.0),
    )


def channel_status(entries: list[dict], switched_at: str | None = None) -> dict:
    primary = entries[0]
    status = {
        "upstreamHost": urlparse(primary["url"]).hostname,
        "validationMs": primary.get("validationMs"),
        "throughputMbps": primary.get("throughputMbps"),
        "backups": len(entries) - 1,
    }
    if switched_at:
        status["switchedAt"] = switched_at
    return status


def atomic_write(path: Path, content: str) -> bool:
    path.parent.mkdir(parents=True, exist_ok=True)
    previous = path.read_text(encoding="utf-8") if path.exists() else None
    if previous == content:
        return False
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)
    return True


def backup_playlist() -> None:
    if not settings.PLAYLIST_PATH.exists():
        return
    settings.BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    shutil.copy2(settings.PLAYLIST_PATH, settings.BACKUP_DIR / f"playlist-{stamp}.m3u")
    for old in sorted(settings.BACKUP_DIR.glob("playlist-*.m3u"), reverse=True)[10:]:
        old.unlink()


def render(config: dict, selected: dict[str, Validated]) -> str:
    _, ordered = requested_channels(config)
    records = {
        str(item.get("id") or item["name"]): (str(item["name"]), str(group.get("title", "其他")))
        for group in config["groups"] for item in group.get("channels", [])
    }
    lines = ["#EXTM3U", f"#PLAYLIST:{config.get('playlist_name', 'LuminaLive NAS')}"]
    for _, channel_id in ordered:
        checked = selected.get(channel_id)
        if not checked:
            continue
        name, group = records[channel_id]
        lines.extend([
            f'#EXTINF:-1 tvg-id="{channel_id}" tvg-name="{name}" group-title="{group}",{name}',
            checked.url,
        ])
    return "\n".join(lines) + "\n"


def refresh() -> dict:
    started = time.monotonic()
    config = load_config()
    previous = load_selection()
    sticky = {channel_id: [entry["url"] for entry in entries] for channel_id, entries in previous.items()}
    pool, sources = gather_candidates(config, sticky)
    selection: dict[str, list[dict]] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=settings.CHANNEL_WORKERS) as executor:
        futures = [
            executor.submit(
                resolve_channel_ranked,
                channel_id,
                values,
                previous.get(channel_id, [{}])[0].get("url"),
            )
            for channel_id, values in pool.items()
        ]
        for future in concurrent.futures.as_completed(futures):
            channel_id, ranked = future.result()
            if ranked:
                selection[channel_id] = [_selection_entry(candidate, checked) for candidate, checked in ranked]
    if not selection:
        raise RefreshError("no playable channels found; previous playlist kept", sources)
    rendered = render(config, {channel_id: _entry_validated(entries[0]) for channel_id, entries in selection.items()})
    backup_playlist()
    changed = atomic_write(settings.PLAYLIST_PATH, rendered)
    save_selection(selection)
    kept = sum(
        1 for channel_id, entries in selection.items()
        if previous.get(channel_id) and previous[channel_id][0]["url"] == entries[0]["url"]
    )
    status = {
        "ok": True,
        "updatedAt": utc_now(),
        "elapsedSeconds": round(time.monotonic() - started, 1),
        "published": len(selection),
        "requested": sum(len(group.get("channels", [])) for group in config["groups"]),
        "changed": changed,
        "keptPrevious": kept,
        "backupSources": sum(len(entries) - 1 for entries in selection.values()),
        "sources": sources,
        "channels": {channel_id: channel_status(entries) for channel_id, entries in sorted(selection.items())},
    }
    atomic_write(settings.STATUS_PATH, json.dumps(status, ensure_ascii=False, indent=2) + "\n")
    return status


def _alive(url: str) -> bool:
    return validate(url, sample_bytes=settings.WATCHDOG_SAMPLE_BYTES, min_mbps=0.0) is not None


def _watch_channel(channel_id: str, entries: list[dict]) -> tuple[str, list[dict], str]:
    """Re-check the primary; promote the first working backup if it is dead.

    The primary gets one immediate retry so a single dropped request does not
    cause a switch. A dead primary is dropped; the next full scan refills the
    backup list.
    """
    if _alive(entries[0]["url"]) or _alive(entries[0]["url"]):
        return channel_id, entries, "ok"
    for index, backup in enumerate(entries[1:], start=1):
        if _alive(backup["url"]):
            remaining = [entry for position, entry in enumerate(entries[1:], start=1) if position != index]
            return channel_id, [backup, *remaining], "switched"
    return channel_id, entries, "down"


def watchdog() -> dict:
    """Quick health pass over the published streams between full scans."""
    started = time.monotonic()
    config = load_config()
    _, ordered = requested_channels(config)
    wanted = {channel_id for _, channel_id in ordered}
    selection = load_selection()
    targets = {channel_id: entries for channel_id, entries in selection.items() if channel_id in wanted}
    report = {"lastRunAt": utc_now(), "checked": len(targets), "switched": [], "down": []}
    if not targets:
        report["elapsedSeconds"] = round(time.monotonic() - started, 1)
        return report
    with concurrent.futures.ThreadPoolExecutor(max_workers=settings.CHANNEL_WORKERS) as executor:
        futures = [executor.submit(_watch_channel, channel_id, entries) for channel_id, entries in targets.items()]
        results = [future.result() for future in concurrent.futures.as_completed(futures)]
    for channel_id, entries, outcome in results:
        if outcome == "switched":
            selection[channel_id] = entries
            report["switched"].append(channel_id)
        elif outcome == "down":
            report["down"].append(channel_id)
    report["switched"].sort()
    report["down"].sort()
    if report["switched"]:
        rendered = render(config, {channel_id: _entry_validated(entries[0]) for channel_id, entries in selection.items()})
        atomic_write(settings.PLAYLIST_PATH, rendered)
        save_selection(selection)
    report["elapsedSeconds"] = round(time.monotonic() - started, 1)
    _record_watchdog(report, selection)
    return report


def _record_watchdog(report: dict, selection: dict[str, list[dict]]) -> None:
    try:
        status = json.loads(settings.STATUS_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return
    if not isinstance(status, dict) or not isinstance(status.get("channels"), dict):
        return
    channels = status["channels"]
    for channel_id in report["switched"]:
        channels[channel_id] = channel_status(selection[channel_id], switched_at=report["lastRunAt"])
    for channel_id, value in channels.items():
        if isinstance(value, dict):
            if channel_id in report["down"]:
                value["down"] = True
            else:
                value.pop("down", None)
    status["watchdog"] = report
    atomic_write(settings.STATUS_PATH, json.dumps(status, ensure_ascii=False, indent=2) + "\n")
