from __future__ import annotations

import posixpath
import re
import subprocess
import threading
import time
from collections import Counter, OrderedDict
import logging
from urllib.parse import parse_qs, quote, urljoin

from fastapi.responses import Response, StreamingResponse
from starlette.background import BackgroundTask
from starlette.requests import Request
from urllib.parse import urlparse

from . import next_buffer, read_ahead
from . import http_client, seg_cache, lan, trials
from .security import (
    UnsafeURL,
    SiteBusy,
    touch_media_host,
    assert_hls_url,
    assert_https_url,
    hls_allowed_hosts,
    is_chinaq_cdn,
    is_dramaq_cdn,
    is_gimy_cdn,
    remember_media_host,
    media_host_source,
)

_URI_ATTR = re.compile(r'URI="([^"]+)"')
_ATTR = re.compile(r'([A-Z0-9-]+)=("[^"]*"|[^,]*)')
_HEX_IV = re.compile(r"0[xX]([0-9a-fA-F]{1,32})")
# Server-side AES-128 decryption info for transcoded segments: segment URL -> (key URL, 16-byte IV).
_MAX_SEGMENT_KEYS = 16384
_segment_keys_lock = threading.Lock()
_segment_keys: OrderedDict[str, tuple[str, bytes]] = OrderedDict()
# Short-lived height probe cache keyed by (host, path) so rotating query tokens reuse the verdict.
_HEIGHT_CACHE_TTL = 600.0
_MAX_HEIGHT_CACHE = 256
_height_cache_lock = threading.Lock()
_height_cache: OrderedDict[tuple[str, str], tuple[float, int]] = OrderedDict()


def proxied_media(url: str, origin: str = "", *, nesthub: bool = False, web: bool = False) -> str:
    assert_hls_url(url)
    path = "/api/hls?u=" + quote(url, safe="")
    if nesthub:
        path += "&nesthub=1"
        if web:
            path += "&web=1"
    if origin:
        return origin.rstrip("/") + path
    return path


def _trial_port(parsed, source: str) -> int | None:
    """Trial "hongguo_hosts": the port a Hongguo playlist names for its own media, when that is not 443."""
    try:
        port = parsed.port
    except ValueError:
        return None
    if port in (None, 443) or source != "hongguo" or not trials.on("hongguo_hosts"):
        return None
    return port


def _playlist_media_url(url: str, parent_host: str) -> str:
    source = media_host_source(parent_host)
    try:
        validated = assert_hls_url(url)
    except UnsafeURL:
        if not (is_chinaq_cdn(parent_host) or is_dramaq_cdn(parent_host)):
            raise
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        path = parsed.path.lower()
        if not host or not path.endswith((".m3u8", ".ts", ".m4s", ".key", ".jpeg", ".jpg", ".mp4")):
            raise
        port = _trial_port(parsed, source)
        assert_https_url(url, {host}, ports={port} if port else frozenset())
        remember_media_host(host, source=source, port=port)
        validated = assert_hls_url(url)
    if source:
        # Carry the source Referer across nested playlists, keys and segments,
        # including hosts that were already allowed by the static policy.
        remember_media_host(urlparse(validated).hostname or "", source=source)
    return validated


_SEGMENT_TAGS = ("#EXTINF:", "#EXT-X-PROGRAM-DATE-TIME:", "#EXT-X-BITRATE:", "#EXT-X-GAP", "#EXT-X-BYTERANGE:")


def without_adverts(text: str, base_url: str) -> str:
    """Trial "skip_adverts": a media playlist without the short clips a CDN splices into an episode.

    After such a clip a TV's sound stays out of step with the picture for the rest of the episode.
    An advert is a block between discontinuities of at most two minutes with no key or map of its own
    (a line switching encryption off is how some begin) that either lies wholly outside the folder
    holding at least 70% of the episode, or is the same clip of at most a minute repeated between
    stretches of at least two minutes. All adverts together are at most 30% of the episode.
    Anything less clear-cut is returned unchanged.
    """
    lines = text.splitlines()
    # Per block: its segments, whether it has a key or map of its own, the lines saying "no key from
    # here on" (how the CDNs open an advert), and whether the episode was encrypted when it began.
    blocks, segments, seconds, tagged, plain, encrypted, began = [], [], 0.0, False, [], False, False
    for index, line in enumerate([line.strip() for line in lines] + ["#EXT-X-DISCONTINUITY"]):
        if line == "#EXT-X-DISCONTINUITY":
            blocks.append((segments, tagged, plain, began))
            segments, tagged, plain, began = [], False, [], encrypted
        elif line.startswith("#EXT-X-KEY:"):
            encrypted = "METHOD=NONE" not in line.upper()
            if encrypted:
                tagged = True
            else:
                plain.append(index)
        elif line.startswith("#EXT-X-MAP:"):
            tagged = True
        elif line.startswith("#EXTINF:"):
            try:
                seconds = float(line[8:].split(",")[0])
            except ValueError:
                return text
        elif line.startswith("#EXT-X-STREAM-INF"):
            return text  # A master playlist has no segments of its own.
        elif line and not line.startswith("#"):
            parsed = urlparse(urljoin(base_url, line))
            segments.append((seconds, ((parsed.hostname or "").lower(), posixpath.dirname(parsed.path)), index))
    totals: Counter = Counter()
    for segments, *_ in blocks:
        for seconds, place, _ in segments:
            totals[place] += seconds
    total = sum(totals.values())
    if not total:
        return text
    length = [sum(seconds for seconds, _, _ in segments) for segments, *_ in blocks]
    # From another folder than the one holding at least 70% of the episode.
    main, main_seconds = totals.most_common(1)[0]
    suspects = set()
    if len(totals) > 1 and main_seconds >= total * .7:
        suspects = {number for number, (segments, *_) in enumerate(blocks)
                    if segments and all(place != main for _, place, _ in segments)}
    # Or the same short clip, segment for segment, more than once between long stretches of the episode.
    shapes = Counter(tuple(seconds for seconds, _, _ in segments) for number, (segments, *_) in enumerate(blocks)
                     if segments and length[number] <= 60)
    repeated = {number for number, (segments, *_) in enumerate(blocks)
                if segments and length[number] <= 60 and shapes[tuple(seconds for seconds, _, _ in segments)] > 1}
    if all(length[number] >= 120 for number, (segments, *_) in enumerate(blocks)
           if segments and number not in repeated and number not in suspects):
        suspects |= repeated
    adverts, drop = [], set()
    for number, (segments, tagged, plain, began) in enumerate(blocks):
        if number not in suspects or tagged or length[number] > 120:
            continue
        # Taking out "no key from here on" must not leave the next block without the key it needs.
        if began and number + 1 < len(blocks) and not blocks[number + 1][1]:
            continue
        adverts.append(segments)
        drop.update(plain)
    if not adverts or sum(seconds for segments in adverts for seconds, _, _ in segments) > total * .3:
        return text
    drop.update(index for segments in adverts for _, _, index in segments)
    for index in sorted(drop):  # Each segment's own tags directly precede its address.
        before = index - 1
        while before >= 0 and lines[before].strip().startswith(_SEGMENT_TAGS):
            drop.add(before)
            before -= 1
    kept, pending, started = [], None, False
    for index, line in enumerate(lines):
        if index in drop:
            continue
        stripped = line.strip()
        if stripped == "#EXT-X-DISCONTINUITY":
            pending = line if started else None  # One marker where the advert was; none before the first segment.
            continue
        if pending and (stripped.startswith("#EXTINF:") or (stripped and not stripped.startswith("#"))):
            kept.append(pending)
            pending = None
        if stripped and not stripped.startswith("#"):
            started = True
        kept.append(line)
    return "\n".join(kept) + "\n"


def _skip_adverts(text: str, base_url: str) -> str:
    if not trials.on("skip_adverts"):
        return text
    try:
        cleaned = without_adverts(text, base_url)
    except Exception:
        trials.count("skip_adverts", fell_back=True)
        return text
    if cleaned != text:
        trials.count("skip_adverts")
    return cleaned


def rewrite_playlist(text: str, base_url: str, origin: str = "", *, nesthub: bool = False, web: bool = False,
                     segments: list[str] | None = None, durations: list[float] | None = None) -> str:
    if len(text) > 2_000_000:
        raise UnsafeURL("playlist too large")
    parent_host = (urlparse(base_url).hostname or "").lower()
    # Decryption info comes from the playlist before adverts are cut: removed segments still count in the sequence.
    original = text
    text = _skip_adverts(text, base_url)
    if nesthub:
        _validate_nesthub_playlist(text)
    # Media playlists report their validated segment order for prefetching.
    collect = segments is not None and "#EXTINF" in text
    track_keys = nesthub and "#EXT-X-STREAM-INF:" not in text
    seconds = 0.0
    decrypt = _segment_decrypt_info(original, base_url, parent_host) if track_keys else {}
    key_entries: list[tuple[str, tuple[str, bytes] | None]] = []
    out: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if nesthub and stripped.startswith("#EXT-X-KEY:"):
            method, uri, _iv = _parse_key_tag(stripped)
            if method != "NONE":
                _playlist_media_url(urljoin(base_url, uri), parent_host)
            continue
        if stripped.startswith("#EXTINF:"):
            try:
                seconds = float(stripped[8:].split(",")[0])
            except ValueError:
                seconds = 0.0
        if stripped and not stripped.startswith("#"):
            abs_url = urljoin(base_url, stripped)
            validated = _playlist_media_url(abs_url, parent_host)
            if track_keys:
                key_entries.append((validated, decrypt.get(validated)))
            if collect:
                segments.append(validated)
                if durations is not None:
                    durations.append(seconds)
            out.append(proxied_media(abs_url, origin, nesthub=nesthub, web=web))
            continue
        if "URI=" in line:

            def _repl(match: re.Match[str]) -> str:
                abs_url = urljoin(base_url, match.group(1))
                _playlist_media_url(abs_url, parent_host)
                return f'URI="{proxied_media(abs_url, origin, nesthub=nesthub, web=web)}"'

            out.append(_URI_ATTR.sub(_repl, line))
            continue
        out.append(line)
    if key_entries:
        _remember_segment_keys(key_entries)
    return "\n".join(out) + "\n"


def _media_context(url: str) -> tuple[str, str | None]:
    host = (urlparse(url).hostname or "").lower()
    if host == "bahamut.akamaized.net":
        return "https://ani.gamer.com.tw/", "chrome131"
    if media_host_source(host) == "mvffm":
        return "https://www.mvffm.net/", "chrome131"
    if media_host_source(host) == "mmov":
        return "https://hk.mmov.io/", "chrome131"
    if media_host_source(host) == "hongguo":
        return "https://www.hongguoapp.cn/", "chrome131"
    if any(part in host for part in ("bfllvip", "fengbao", "baofeng", "ppqrrs", "10cong", "wangwangzyvod", "hongguoapp")):
        return "https://www.hongguoapp.cn/", "chrome131"
    if is_gimy_cdn(host) or media_host_source(host) == "gimy" or "gimyai" in host or host.endswith("gimy.tw"):
        return "https://gimyai.tw/", "chrome131"
    if is_chinaq_cdn(host) or "chinaq" in host:
        return "https://chinaq.fun/", "chrome131"
    if is_dramaq_cdn(host) or host.endswith("dramasq.io"):
        return "https://dramasq.io/", "chrome131"
    return (f"https://{host}/" if host else "https://www.hongguoapp.cn/"), "chrome131"


def _read_playlist(upstream_url: str, deadline: float) -> tuple[str, str]:
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError("播放清單讀取逾時，請重試")
    saved = next_buffer.cached(upstream_url)
    if saved is not None:
        touch_media_host(upstream_url)
        return saved.decode("utf-8", "replace"), upstream_url
    referer, impersonate = _media_context(upstream_url)
    response = http_client.fetch_bytes(upstream_url, referer=referer, allowed_hosts=hls_allowed_hosts(upstream_url),
                                       timeout=min(left, 10), impersonate=impersonate, redirect_validator=_playlist_media_url)
    try:
        raw = response.content
        base_url = str(response.url)
    finally:
        http_client.close_response(response)
    if time.monotonic() >= deadline:
        raise TimeoutError("播放清單讀取逾時，請重試")
    if len(raw) > 2_000_000 or not raw.lstrip().startswith(b"#EXTM3U"):
        raise UnsafeURL("invalid playlist")
    return raw.decode("utf-8", "replace"), base_url


def dlna_media_url(proxy_url: str, deadline: float, *, validate: bool = False) -> str:
    # LG can stall on an early, long-distance seek while its master playlist
    # switches renditions. A muxed media playlist keeps the same encoded media
    # and timeline while avoiding that native ABR/seek interaction.
    parsed = urlparse(proxy_url)
    urls = parse_qs(parsed.query).get("u", [])
    if parsed.path != "/api/hls" or len(urls) != 1:
        return proxy_url
    upstream_url = assert_hls_url(urls[0])
    if not urlparse(upstream_url).path.lower().endswith(".m3u8"):
        return proxy_url
    text, base_url = _read_playlist(upstream_url, deadline)
    if validate:
        rewrite_playlist(text, base_url)
    lines = text.splitlines()
    external_audio = set()
    for line in lines:
        if line.startswith("#EXT-X-MEDIA:"):
            attrs = {key: value.strip('"') for key, value in _ATTR.findall(line)}
            if attrs.get("TYPE") == "AUDIO" and attrs.get("URI"):
                external_audio.add(attrs.get("GROUP-ID"))
    variants = []
    pending = None
    for line in lines:
        line = line.strip()
        if line.startswith("#EXT-X-STREAM-INF:"):
            pending = {key: value.strip('"') for key, value in _ATTR.findall(line)}
        elif line and not line.startswith("#") and pending is not None:
            attrs, pending = pending, None
            codecs = attrs.get("CODECS", "").lower().split(",")
            if attrs.get("AUDIO") in external_audio:
                continue  # Selecting video alone would drop its separate audio.
            if attrs.get("CODECS") and not any(codec.strip().startswith(("avc1.", "avc3.")) for codec in codecs):
                continue
            resolution = re.fullmatch(r"(\d+)x(\d+)", attrs.get("RESOLUTION", ""))
            pixels = int(resolution[1]) * int(resolution[2]) if resolution else 0
            bandwidth = attrs.get("BANDWIDTH", "0")
            variants.append(((pixels, int(bandwidth) if bandwidth.isdigit() else 0), urljoin(base_url, line)))
    if not variants:
        return proxy_url
    chosen = max(variants, key=lambda variant: variant[0])[1]
    _playlist_media_url(chosen, (urlparse(base_url).hostname or "").lower())
    if validate:
        text, child_base = _read_playlist(chosen, deadline)
        rewrite_playlist(text, child_base)
    origin = f"{parsed.scheme}://{parsed.netloc}" if parsed.netloc else ""
    return proxied_media(chosen, origin)


def _variants(text: str, base_url: str) -> list[tuple[int, int, int, str]]:
    """(width, height, bandwidth, url) of H.264 renditions with muxed audio."""
    lines = text.splitlines()
    external_audio = set()
    for line in lines:
        if line.startswith("#EXT-X-MEDIA:"):
            attrs = {key: value.strip('"') for key, value in _ATTR.findall(line)}
            if attrs.get("TYPE") == "AUDIO" and attrs.get("URI"):
                external_audio.add(attrs.get("GROUP-ID"))
    found, pending = [], None
    for line in lines:
        line = line.strip()
        if line.startswith("#EXT-X-STREAM-INF:"):
            pending = {key: value.strip('"') for key, value in _ATTR.findall(line)}
        elif line and not line.startswith("#") and pending is not None:
            attrs, pending = pending, None
            codecs = [codec.strip() for codec in attrs.get("CODECS", "").lower().split(",")]
            if attrs.get("AUDIO") in external_audio:
                continue
            if attrs.get("CODECS") and not any(codec.startswith(("avc1.", "avc3.")) for codec in codecs):
                continue
            size = re.fullmatch(r"(\d+)x(\d+)", attrs.get("RESOLUTION", ""))
            bandwidth = attrs.get("BANDWIDTH", "0")
            found.append((int(size[1]) if size else 0, int(size[2]) if size else 0,
                          int(bandwidth) if bandwidth.isdigit() else 0, urljoin(base_url, line)))
    return found


def renditions(upstream_url: str, deadline: float) -> dict | None:
    """The highest rendition for a receiver, plus a 720p-or-lower one to fall back to.

    None when the playlist lists no usable renditions (a media playlist, or
    only separate-audio / non-H.264 ones): the receiver then gets it as is.
    """
    upstream_url = assert_hls_url(upstream_url)
    if not urlparse(upstream_url).path.lower().endswith(".m3u8"):
        return None
    text, base_url = _read_playlist(upstream_url, deadline)
    found = _variants(text, base_url)
    if not found:
        return None
    host = (urlparse(base_url).hostname or "").lower()
    rank = lambda v: (v[0] * v[1], v[2])  # noqa: E731
    best = max(found, key=rank)
    lower = [v for v in found if 0 < v[1] <= 720 and v is not best]
    full_hd = [v for v in found if 0 < v[1] <= 1080]
    pick = lambda v: dict(url=_playlist_media_url(v[3], host), height=v[1]) if v else None  # noqa: E731
    return dict(best=pick(best), lower=pick(max(lower, key=rank) if lower else None),
                full_hd=pick(max(full_hd, key=rank) if full_hd and best[1] > 1080 else None))


def _parse_media_sequence(line: str) -> int:
    raw = line.split(":", 1)[1].strip() if ":" in line else ""
    if not (raw.isascii() and raw.isdigit()):
        raise ValueError("此來源的分段格式尚不支援 Nest Hub 720p 相容模式，請改選其他來源")
    return int(raw)


def _parse_key_tag(line: str) -> tuple[str, str, bytes | None]:
    raw = line.split(":", 1)[1] if ":" in line else ""
    attrs = {k: v.strip('"') for k, v in _ATTR.findall(raw)}
    method = attrs.get("METHOD", "")
    if method == "NONE":
        return "NONE", "", None
    if method != "AES-128" or not attrs.get("URI") or attrs.get("KEYFORMAT", "identity") != "identity":
        raise ValueError("此來源的分段格式尚不支援 Nest Hub 720p 相容模式，請改選其他來源")
    iv: bytes | None = None
    if "IV" in attrs:
        match = _HEX_IV.fullmatch(attrs["IV"].strip())
        if not match:
            raise ValueError("此來源的分段格式尚不支援 Nest Hub 720p 相容模式，請改選其他來源")
        iv = int(match.group(1), 16).to_bytes(16, "big")
    return method, attrs["URI"], iv


def _segment_decrypt_info(text: str, base_url: str, parent_host: str) -> dict[str, tuple[str, bytes] | None]:
    """Key URL and 16-byte IV of each segment, keyed by its validated URL; every segment advances the sequence."""
    seq = 0
    current_key: tuple[str, bytes | None] | None = None
    key_ok = True
    info: dict[str, tuple[str, bytes] | None] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("#EXT-X-MEDIA-SEQUENCE:"):
            seq = _parse_media_sequence(stripped)
        elif stripped.startswith("#EXT-X-KEY:"):
            current_key, key_ok = None, True
            try:
                method, uri, iv = _parse_key_tag(stripped)
                if method != "NONE":
                    current_key = (_playlist_media_url(urljoin(base_url, uri), parent_host), iv)
            except (ValueError, UnsafeURL):
                key_ok = False  # Only matters if a kept segment uses it; the caller's own pass then rejects it.
        elif stripped and not stripped.startswith("#"):
            try:
                seg_url = _playlist_media_url(urljoin(base_url, stripped), parent_host)
            except UnsafeURL:
                seg_url = ""  # Removed adverts may point anywhere; they only take up a sequence number.
            if seg_url and key_ok:
                if current_key is None:
                    info[seg_url] = None
                else:
                    info[seg_url] = (current_key[0], current_key[1] if current_key[1] is not None else seq.to_bytes(16, "big"))
            seq += 1
    return info


def _remember_segment_keys(entries: list[tuple[str, tuple[str, bytes] | None]]) -> None:
    if not entries:
        return
    with _segment_keys_lock:
        for url, info in entries:
            _segment_keys.pop(url, None)
            if info is not None:
                _segment_keys[url] = info
        while len(_segment_keys) > _MAX_SEGMENT_KEYS:
            _segment_keys.popitem(last=False)


def _segment_key(url: str) -> tuple[str, bytes] | None:
    with _segment_keys_lock:
        info = _segment_keys.get(url)
        if info is not None:
            _segment_keys.move_to_end(url)
        return info


def _fetch_key(key_url: str, deadline: float | None = None) -> bytes:
    key_url = assert_hls_url(key_url)
    key = next_buffer.cached(key_url)
    if key is None:
        wait_for = min(8.0, max(0.0, deadline - time.monotonic())) if deadline is not None else 8.0
        key = seg_cache.get(key_url) or seg_cache.wait(key_url, wait_for)
    if key is None:
        end = deadline if deadline is not None else time.monotonic() + 10
        with seg_cache.fetching(key_url) as owner:
            if owner:
                referer, imp = _media_context(key_url)
                key = _fetch_segment(key_url, referer, imp, end)
                seg_cache.put(key_url, key)
        if key is None:
            wait_for = min(8.0, max(0.0, end - time.monotonic()))
            key = seg_cache.get(key_url) or seg_cache.wait(key_url, wait_for)
    else:
        touch_media_host(key_url)
    if key is None:
        raise RuntimeError("無法取得分段解密金鑰")
    return key


def clear_segment(url: str, raw: bytes, *, deadline: float | None = None) -> bytes:
    """Decrypt an AES-128 segment when its playlist registered a key; otherwise return raw bytes."""
    info = _segment_key(url)
    if info is None:
        return raw
    key_url, iv = info
    key = _fetch_key(key_url, deadline)
    if len(key) != 16:
        raise ValueError("分段解密金鑰長度無效")
    if not raw or len(raw) % 16:
        raise ValueError("加密分段長度無效")
    from Crypto.Cipher import AES
    from Crypto.Util.Padding import unpad
    try:
        return unpad(AES.new(key, AES.MODE_CBC, iv=iv).decrypt(raw), 16, style="pkcs7")
    except ValueError as e:
        raise ValueError("分段解密失敗") from e


def _parse_video_size(text: str) -> tuple[int, int] | None:
    video = re.search(r"Stream #[^\n]*?: Video: [^\n]*", text)
    if not video:
        return None
    size = re.search(r",\s*(\d{2,5})x(\d{2,5})\b", video.group(0))
    if not size:
        return None
    width, height = int(size.group(1)), int(size.group(2))
    return (width, height) if width > 0 and height > 0 else None


def _probe_video_size(data: bytes, timeout: float = 5.0) -> tuple[int, int] | None:
    if not data or timeout <= 0:
        return None
    import imageio_ffmpeg
    command = [imageio_ffmpeg.get_ffmpeg_exe(), "-nostdin", "-hide_banner",
               "-protocol_whitelist", "pipe", "-f", "mpegts", "-i", "pipe:0"]
    try:
        result = subprocess.run(command, input=data[:4_000_000], stdout=subprocess.DEVNULL,
                                stderr=subprocess.PIPE, timeout=timeout,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError):
        return None
    return _parse_video_size(result.stderr.decode("utf-8", "replace"))


def _first_segment_info(text: str, base_url: str, parent_host: str,
                        decrypt: dict[str, tuple[str, bytes] | None]) -> tuple[str, tuple[str, bytes] | None]:
    for line in text.splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            seg_url = _playlist_media_url(urljoin(base_url, stripped), parent_host)
            return seg_url, decrypt.get(seg_url)
    return "", None


def probe_height(upstream_url: str, deadline: float) -> int | None:
    """Return the video height of a media playlist by probing its first segment, or None."""
    upstream_url = assert_hls_url(upstream_url)
    if not urlparse(upstream_url).path.lower().endswith(".m3u8"):
        return None
    parsed = urlparse(upstream_url)
    cache_key = ((parsed.hostname or "").lower(), parsed.path)
    now = time.monotonic()
    with _height_cache_lock:
        hit = _height_cache.get(cache_key)
        if hit is not None:
            if hit[0] > now:
                _height_cache.move_to_end(cache_key)
                return hit[1]
            del _height_cache[cache_key]
    if deadline - time.monotonic() <= 0:
        return None
    text, base_url = _read_playlist(upstream_url, deadline)
    original = text  # Adverts removed below still count in the media sequence.
    text = _skip_adverts(text, base_url)
    if "#EXT-X-STREAM-INF:" in text:
        return None
    _validate_nesthub_playlist(text)
    parent_host = (urlparse(base_url).hostname or "").lower()
    first_seg, first_key = _first_segment_info(text, base_url, parent_host,
                                               _segment_decrypt_info(original, base_url, parent_host))
    if not first_seg:
        return None
    _remember_segment_keys([(first_seg, first_key)])
    raw = next_buffer.cached(first_seg)
    if raw is None:
        wait_for = min(4.0, max(0.0, deadline - time.monotonic()))
        raw = seg_cache.get(first_seg) or seg_cache.wait(first_seg, wait_for)
    if raw is None:
        if deadline - time.monotonic() <= 0:
            return None
        with seg_cache.fetching(first_seg) as owner:
            if owner:
                referer, imp = _media_context(first_seg)
                raw = _fetch_segment(first_seg, referer, imp, deadline)
                seg_cache.put(first_seg, raw)
        if raw is None:
            wait_for = min(4.0, max(0.0, deadline - time.monotonic()))
            raw = seg_cache.get(first_seg) or seg_cache.wait(first_seg, wait_for)
    else:
        touch_media_host(first_seg)
    if not raw:
        return None
    data = clear_segment(first_seg, raw, deadline=deadline)
    left = deadline - time.monotonic()
    if left <= 0:
        return None
    size = _probe_video_size(data, timeout=min(left, 5.0))
    if not size:
        return None
    height = size[1]
    with _height_cache_lock:
        _height_cache.pop(cache_key, None)
        _height_cache[cache_key] = (time.monotonic() + _HEIGHT_CACHE_TTL, height)
        while len(_height_cache) > _MAX_HEIGHT_CACHE:
            _height_cache.popitem(last=False)
    return height


def _validate_nesthub_playlist(text: str, *, aes: bool = True) -> None:
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith(("#EXT-X-MAP:", "#EXT-X-BYTERANGE:")):
            raise ValueError("此來源的分段格式尚不支援 Nest Hub 720p 相容模式，請改選其他來源")
        if stripped.startswith("#EXT-X-KEY:"):
            # Only a caller that asked for it converts encrypted segments; the others keep refusing them.
            if _parse_key_tag(stripped)[0] != "NONE" and not aes:
                raise ValueError("此來源的分段格式尚不支援 Nest Hub 720p 相容模式，請改選其他來源")
        elif stripped.startswith("#EXT-X-MEDIA-SEQUENCE:"):
            _parse_media_sequence(stripped)


def nesthub_media_url(proxy_url: str, deadline: float, *, strict: bool = False, aes: bool = False) -> str:
    parsed = urlparse(proxy_url)
    urls = parse_qs(parsed.query).get("u", [])
    if parsed.path != "/api/hls" or len(urls) != 1:
        return proxy_url
    upstream = assert_hls_url(urls[0])
    if strict and not urlparse(upstream).path.lower().endswith(".m3u8"):
        raise ValueError("此來源暫不支援 720p 轉換，請使用來源畫質")
    text, base = _read_playlist(upstream, deadline)
    variants, pending = [], None
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("#EXT-X-STREAM-INF:"):
            pending = {key: value.strip('"') for key, value in _ATTR.findall(line)}
        elif line and not line.startswith("#") and pending is not None:
            resolution = re.fullmatch(r"(\d+)x(\d+)", pending.get("RESOLUTION", ""))
            codecs = pending.get("CODECS", "").lower()
            if resolution and not pending.get("AUDIO") and (not codecs or "avc1." in codecs or "avc3." in codecs):
                variants.append((int(resolution[1]), int(resolution[2]), urljoin(base, line)))
            pending = None
    compatible = [v for v in variants if v[0] <= 1280 and v[1] <= 720]
    if compatible:
        upstream = max(compatible, key=lambda v: v[0] * v[1])[2]
    elif variants:
        upstream = min(variants, key=lambda v: v[0] * v[1])[2]
    elif "#EXT-X-STREAM-INF:" in text:
        if strict:
            raise ValueError("此來源的影音格式暫不支援 720p 轉換，請使用來源畫質")
        return proxy_url  # Keep separate audio and unsupported codecs intact.
    if variants:
        _playlist_media_url(upstream, (urlparse(base).hostname or "").lower())
        text, base = _read_playlist(upstream, deadline)
    else:
        try:
            _validate_nesthub_playlist(text, aes=aes)
        except ValueError:
            if strict:
                raise ValueError("此來源的分段格式暫不支援 720p 轉換，請使用來源畫質") from None
            return proxy_url  # An unlabelled source may already play natively.
    if strict and "#EXT-X-STREAM-INF:" in text:
        raise ValueError("此來源的多層播放清單暫不支援 720p 轉換，請使用來源畫質")
    if not compatible:
        _validate_nesthub_playlist(text, aes=aes)
    # Validate nested URLs before asking the receiver to load the media.
    rewrite_playlist(text, base, nesthub=not compatible)
    return proxied_media(upstream, f"{parsed.scheme}://{parsed.netloc}" if parsed.netloc else "", nesthub=not compatible)


def _nesthub_segment(request: Request, url: str, raw: bytes) -> Response:
    from .nesthub import transcode
    plain = clear_segment(url, raw)
    data = transcode(url, plain, web=True) if request.query_params.get("web") == "1" else transcode(url, plain)
    headers = {"Cache-Control": "private, max-age=3600", "Accept-Ranges": "bytes"}
    status = 200
    total = len(data)
    value = request.headers.get("range")
    if value:
        start, end = value.removeprefix("bytes=").split("-")
        first = int(start) if start else max(0, total - int(end))
        last = min(total - 1, int(end)) if start and end else total - 1
        if first > last or first >= total:
            return Response(status_code=416, headers={"Content-Range": f"bytes */{total}"})
        data, status = data[first:last + 1], 206
        headers["Content-Range"] = f"bytes {first}-{last}/{total}"
    headers["Content-Length"] = str(len(data))
    return Response(b"" if request.method == "HEAD" else data, status_code=status, media_type="video/mp2t", headers=headers)


def serve_media(request: Request, raw_url: str) -> Response:
    from . import offline
    next_buffer.foreground(True)
    try:
        url = assert_hls_url(raw_url)
        # A cast device's own requests (known by address) get the deeper read-ahead window.
        rx = request.client.host if request.client and read_ahead.is_receiver(request.client.host) else ""
        playlist = urlparse(url).path.lower().endswith(".m3u8")
        if rx and not playlist:
            # Before serving: the segments after this one start downloading now.
            read_ahead.touch(url, rx, convert=request.query_params.get("nesthub") == "1",
                             web=request.query_params.get("web") == "1")
        saved = offline.cached_part(url)
        if saved is None:
            saved = next_buffer.cached(url)
        if saved is None and not playlist and request.headers.get("range"):
            # Ranged segment requests (LG) are answered from the read-ahead copy too.
            saved = seg_cache.get(url)
        if saved is not None:
            touch_media_host(url)
            path = urlparse(url).path.lower()
            if playlist:
                segments: list[str] = []
                seconds: list[float] = []
                text = rewrite_playlist(saved.decode("utf-8", "replace"), url, str(request.base_url).rstrip("/"),
                                        nesthub=request.query_params.get("nesthub") == "1", web=request.query_params.get("web") == "1",
                                        segments=segments, durations=seconds)
                seg_cache.remember(segments, seconds)
                body = text.encode()
                return Response(b"" if request.method == "HEAD" else body, media_type="application/vnd.apple.mpegurl",
                                headers={"Cache-Control": "no-store", "Content-Length": str(len(body))})
            if request.query_params.get("nesthub") == "1":
                return _nesthub_segment(request, url, saved)
            mime = "video/mp4" if path.endswith((".mp4", ".m4s")) else "video/mp2t" if path.endswith((".ts", ".jpeg", ".jpg")) else "application/octet-stream"
            headers = {"Cache-Control": "private, max-age=3600", "Accept-Ranges": "bytes"}
            total, status = len(saved), 200
            raw_range = request.headers.get("range")
            if raw_range:
                match = re.fullmatch(r"bytes=(\d*)-(\d*)", raw_range)
                if not match or not any(match.groups()):
                    return Response(status_code=416, headers={"Content-Range": f"bytes */{total}"})
                start = int(match[1]) if match[1] else max(0, total - int(match[2]))
                end = min(int(match[2]), total - 1) if match[1] and match[2] else total - 1
                if start > end or start >= total:
                    return Response(status_code=416, headers={"Content-Range": f"bytes */{total}"})
                saved, status = saved[start:end + 1], 206
                headers["Content-Range"] = f"bytes {start}-{end}/{total}"
            headers["Content-Length"] = str(len(saved))
            return Response(b"" if request.method == "HEAD" else saved, status_code=status, media_type=mime, headers=headers)
        return _serve_media(request, raw_url)
    finally:
        next_buffer.foreground(False)


def _read_segment(response, deadline: float) -> bytes:
    """Read one whole segment; a short body is a network failure, never cached."""
    headers = {k.lower(): v for k, v in response.headers.items()}
    expected = headers.get("content-length", "")
    want = int(expected) if expected.isdigit() and "content-encoding" not in headers else None
    data = bytearray()
    for chunk in response.iter_content(chunk_size=256 * 1024):
        if len(data) + len(chunk) > 30_000_000:
            raise UnsafeURL("segment too large")
        data.extend(chunk)
        if time.monotonic() > deadline and not (want is not None and len(data) >= want):
            raise TimeoutError("影片分段下載逾時，請重試")
    if want is not None and len(data) != want:
        raise ConnectionError("影片分段不完整")
    return bytes(data)


def _fetch_segment(url: str, referer: str, imp: str | None, deadline: float) -> bytes:
    # Finish segment retries before the browser starts another copy of the same
    # request. Never splice partial bytes from different connections.
    interfaces: list[str | None] = [None]
    for attempt in range(3):
        left = deadline - time.monotonic()
        if left <= 0:
            break
        interface = interfaces[min(attempt, len(interfaces) - 1)]
        try:
            # Streaming turns the limit into connect/stall timeouts: a dead route
            # fails over quickly, while a slow but steady one may use the budget.
            response = http_client.fetch_bytes(url, referer=referer, allowed_hosts=hls_allowed_hosts(url), timeout=min(left, 6),
                                               stream=True, impersonate=imp, redirect_validator=_playlist_media_url, interface=interface)
            try:
                return _read_segment(response, deadline)
            finally:
                http_client.close_response(response)
        except SiteBusy:
            seg_cache.pause(url)
            raise
        except UnsafeURL:
            raise
        except Exception as error:
            if attempt == 2 or not http_client.is_network_failure(error):
                raise
            if attempt == 0:
                ips = lan.download_interfaces()
                if len(ips) > 1:
                    interfaces = [None, ips[1], ips[0]]
            logging.getLogger(__name__).warning("Segment download retry host=%s attempt=%s interface=%s cause=%s",
                urlparse(url).hostname, attempt + 2, interfaces[min(attempt + 1, len(interfaces) - 1)] or "default", type(error).__name__)
    raise TimeoutError("影片分段下載逾時，請重試")


def _serve_media(request: Request, raw_url: str) -> Response:
    url = assert_hls_url(raw_url)
    parsed = urlparse(url)
    referer, imp = _media_context(url)
    path = parsed.path.lower()
    playlist = path.endswith(".m3u8")
    nesthub = request.query_params.get("nesthub") == "1"
    convert_segment = nesthub and not playlist
    if convert_segment and not path.endswith((".ts", ".jpeg", ".jpg")):
        raise ValueError("Nest Hub 相容模式需要 MPEG-TS 影片分段，請改選其他來源")
    range_header = request.headers.get("range")
    if range_header and not re.fullmatch(r"bytes=(?:\d+-\d*|-\d+)", range_header):
        return Response(status_code=416)
    if convert_segment:
        range_header = None  # Ranges refer to the converted representation.
    # MP4 files can be gigabytes. Stream them with Range; only cache HLS segments.
    cacheable = convert_segment or (path.endswith((".ts", ".jpeg", ".m4s", ".aac", ".key")) and not range_header and request.method == "GET")
    mime = ("application/vnd.apple.mpegurl" if playlist else "video/mp4" if path.endswith((".mp4", ".m4s"))
            else "video/mp2t" if path.endswith((".ts", ".jpeg")) else "application/octet-stream")
    if cacheable:
        seg_cache.start_workers()
        deadline = time.monotonic() + 18
        # A prefetch or an earlier browser attempt may already be downloading it.
        cached = seg_cache.get(url) or seg_cache.wait(url, 8)
        if cached is None:
            with seg_cache.fetching(url):
                cached = _fetch_segment(url, referer, imp, deadline)
                seg_cache.put(url, cached)
        else:
            touch_media_host(url)
        if not (request.client and read_ahead.is_receiver(request.client.host)):
            seg_cache.enqueue_next(url)  # Receivers get the deeper read_ahead window instead.
        if convert_segment:
            return _nesthub_segment(request, url, cached)
        return Response(cached, media_type=mime, headers={"Cache-Control": "private, max-age=3600"})

    deadline = time.monotonic() + 30
    for attempt in range(3):
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError("影片分段下載逾時，請重試")
        try:
            response = http_client.fetch_bytes(url, referer=referer, allowed_hosts=hls_allowed_hosts(url), timeout=left,
                                               stream=not playlist, impersonate=imp,
                                               method="GET" if playlist else request.method, range_header=None if playlist else range_header,
                                               redirect_validator=_playlist_media_url)
            break
        except SiteBusy:
            raise
        except UnsafeURL:
            raise
        except Exception:
            if attempt == 2:
                raise
    upstream = {k.lower(): v for k, v in response.headers.items()}
    headers = {k: upstream[k] for k in ("content-length", "content-range", "accept-ranges") if k in upstream}
    headers["Cache-Control"] = "no-store" if playlist else "private, max-age=3600"
    if response.status_code == 416 or (request.method == "HEAD" and not playlist):
        http_client.close_response(response)
        return Response(status_code=response.status_code, media_type=mime, headers=headers)

    if playlist:
        try:
            raw = response.content
        finally:
            http_client.close_response(response)
        text = raw.decode("utf-8", "replace")
        if not text.lstrip().startswith("#EXTM3U"):
            raise UnsafeURL("invalid playlist")
        segments: list[str] = []
        seconds: list[float] = []
        # Absolute nested playlists, AES keys and map URIs work on both receivers.
        rewritten = rewrite_playlist(text, str(response.url), str(request.base_url).rstrip("/"), nesthub=nesthub,
                                     web=request.query_params.get("web") == "1", segments=segments, durations=seconds)
        seg_cache.remember(segments, seconds)
        body = rewritten.encode()
        # HEAD describes the rewritten GET representation. An empty Response
        # otherwise advertises Content-Length: 0 to LG's startup probe.
        return Response(b"" if request.method == "HEAD" else body, media_type=mime,
                        headers={"Cache-Control": "no-store", "Content-Length": str(len(body))})

    def chunks():
        try:
            renewed = time.monotonic()
            for chunk in response.iter_content(chunk_size=256 * 1024):
                if time.monotonic() - renewed >= 60:
                    touch_media_host(url)
                    renewed = time.monotonic()
                yield chunk
        finally:
            http_client.close_response(response)
    return StreamingResponse(chunks(), status_code=response.status_code,
                             media_type=mime if mime != "application/octet-stream" else upstream.get("content-type", mime), headers=headers,
                             background=BackgroundTask(http_client.close_response, response))
