"""AES-128 transcode decryption and Chromecast tall-stream auto-720p tests."""
import sqlite3
import subprocess
import unittest
from collections import OrderedDict
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, quote, urlparse

from Crypto.Cipher import AES
from Crypto.Util.Padding import pad
from starlette.requests import Request

from backend import (
    cast,
    cast_session,
    db,
    dlna,
    hls_proxy,
    main,
    nesthub,
    next_buffer,
    offline,
    read_ahead,
    security,
    seg_cache,
)
from backend.models import Episode, SettingsIn, VideoDetail

ORIGIN = "http://192.168.1.2:6969"
TV = "192.168.1.13"
BASE = "https://cdn.example/show/"
KEY1 = b"0123456789abcdef"
KEY2 = b"fedcba9876543210"
EXPLICIT_IV = bytes.fromhex("0123456789abcdef0123456789abcdef")


def encrypt_aes128(key: bytes, iv: bytes, plaintext: bytes) -> bytes:
    return AES.new(key, AES.MODE_CBC, iv=iv).encrypt(pad(plaintext, 16))


def fake_chromecast(uuid: str, model: str = "BRAVIA 4K UR3", host: str = TV):
    device = Mock(uuid=uuid, cast_info=SimpleNamespace(host=host, friendly_name="TV", model_name=model))
    device.socket_client.is_stopped = False
    return device


def playing(content: str, position: float = 0.0, **values) -> dict:
    return {"uuid": "cc", "content_id": content, "playing": True, "paused": False, "idle": False, "buffering": False,
            "current_time": position, "duration": 100.0, "idle_reason": "", **values}


def upstream_of(url: str) -> str:
    return parse_qs(urlparse(url).query)["u"][0]


def ffmpeg_stderr(width: int, height: int) -> bytes:
    return (
        f"Input #0, mpegts, from 'pipe:0':\n"
        f"  Stream #0:0[0x100]: Video: h264 (High) ([27][0][0][0] / 0x001B), yuv420p(progressive), "
        f"{width}x{height} [SAR 1:1 DAR 9:16], 30 fps, 30 tbr, 90k tbn\n"
        f"  Stream #0:1[0x101]: Audio: aac, 48000 Hz, stereo\n"
        f"At least one output file must be specified\n"
    ).encode()


class Aes128TranscodeTests(unittest.TestCase):
    def setUp(self):
        for target, name, value in (
            (security, "_assert_not_private", Mock()),
            (security, "_extra_media_hosts", {}),
            (security, "_extra_media_sources", {}),
            (hls_proxy, "_segment_keys", OrderedDict()),
            (hls_proxy, "_height_cache", OrderedDict()),
            (seg_cache, "_cache", OrderedDict()),
            (seg_cache, "_bytes", 0),
            (seg_cache, "_inflight", {}),
            (seg_cache, "_playlists", OrderedDict()),
            (seg_cache, "_durations", {}),
            (seg_cache, "_position", {}),
            (seg_cache, "_cooldown", {}),
            (next_buffer, "cached", Mock(return_value=None)),
            (offline, "cached_part", Mock(return_value=None)),
        ):
            p = patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)
        security.remember_media_host("cdn.example", source="mmov")

    def test_aes128_playlist_passes_validation_strips_key_lines_and_tracks_ivs(self):
        playlist = (
            "#EXTM3U\n"
            "#EXT-X-VERSION:3\n"
            "#EXT-X-TARGETDURATION:6\n"
            "#EXT-X-MEDIA-SEQUENCE:10\n"
            '#EXT-X-KEY:METHOD=AES-128,URI="k1.key"\n'
            "#EXTINF:6,\n0.ts\n"
            "#EXTINF:6,\n1.ts\n"
            '#EXT-X-KEY:METHOD=AES-128,URI="k2.key",IV=0x0123456789abcdef0123456789abcdef\n'
            "#EXTINF:6,\n2.ts\n"
            "#EXT-X-KEY:METHOD=NONE\n"
            "#EXTINF:6,\n3.ts\n"
            "#EXT-X-ENDLIST\n"
        )
        # Stale entry on a segment that turns METHOD=NONE must be cleared.
        hls_proxy._segment_keys[BASE + "3.ts"] = (BASE + "old.key", bytes(16))
        out = hls_proxy.rewrite_playlist(playlist, BASE + "index.m3u8", ORIGIN, nesthub=True, web=True)
        self.assertNotIn("#EXT-X-KEY", out)
        self.assertNotIn("k1.key", out)
        self.assertNotIn("k2.key", out)
        self.assertEqual(out.count("&nesthub=1&web=1"), 4)
        self.assertEqual(hls_proxy._segment_keys[BASE + "0.ts"], (BASE + "k1.key", (10).to_bytes(16, "big")))
        self.assertEqual(hls_proxy._segment_keys[BASE + "1.ts"], (BASE + "k1.key", (11).to_bytes(16, "big")))
        self.assertEqual(hls_proxy._segment_keys[BASE + "2.ts"], (BASE + "k2.key", EXPLICIT_IV))
        self.assertNotIn(BASE + "3.ts", hls_proxy._segment_keys)

    def test_removed_advert_segments_still_count_in_the_media_sequence(self):
        playlist = (
            "#EXTM3U\n#EXT-X-MEDIA-SEQUENCE:5\n"
            '#EXT-X-KEY:METHOD=AES-128,URI="k1.key"\n'
            "#EXTINF:4,\n0.ts\n#EXTINF:4,\n1.ts\n#EXTINF:4,\n2.ts\n#EXT-X-ENDLIST\n"
        )
        cleaned = playlist.replace("#EXTINF:4,\n1.ts\n", "")
        with patch.object(hls_proxy, "_skip_adverts", return_value=cleaned):
            out = hls_proxy.rewrite_playlist(playlist, BASE + "index.m3u8", ORIGIN, nesthub=True)
        self.assertNotIn("#EXT-X-KEY", out)
        self.assertEqual(hls_proxy._segment_keys[BASE + "0.ts"], (BASE + "k1.key", (5).to_bytes(16, "big")))
        self.assertNotIn(BASE + "1.ts", hls_proxy._segment_keys)
        self.assertEqual(hls_proxy._segment_keys[BASE + "2.ts"], (BASE + "k1.key", (7).to_bytes(16, "big")))

    def test_removed_advert_with_unsafe_url_only_takes_a_sequence_number(self):
        playlist = (
            "#EXTM3U\n#EXT-X-MEDIA-SEQUENCE:5\n"
            '#EXT-X-KEY:METHOD=AES-128,URI="k1.key"\n'
            "#EXTINF:4,\nhttp://127.0.0.1/ad.ts\n#EXTINF:4,\n1.ts\n#EXT-X-ENDLIST\n"
        )
        cleaned = playlist.replace("#EXTINF:4,\nhttp://127.0.0.1/ad.ts\n", "")
        with patch.object(hls_proxy, "_skip_adverts", return_value=cleaned):
            hls_proxy.rewrite_playlist(playlist, BASE + "index.m3u8", ORIGIN, nesthub=True)
        self.assertEqual(hls_proxy._segment_keys[BASE + "1.ts"], (BASE + "k1.key", (6).to_bytes(16, "big")))
        # A kept segment must still pass validation.
        with patch.object(hls_proxy, "_skip_adverts", return_value=playlist), self.assertRaises(hls_proxy.UnsafeURL):
            hls_proxy.rewrite_playlist(playlist, BASE + "index.m3u8", ORIGIN, nesthub=True)

    def test_probe_height_uses_the_iv_of_the_real_first_segment_after_advert_removal(self):
        playlist = (
            "#EXTM3U\n#EXT-X-MEDIA-SEQUENCE:5\n"
            '#EXT-X-KEY:METHOD=AES-128,URI="k1.key"\n'
            "#EXTINF:4,\nad.ts\n#EXTINF:4,\n1.ts\n#EXT-X-ENDLIST\n"
        )
        cleaned = playlist.replace("#EXTINF:4,\nad.ts\n", "")
        plaintext = b"\x47" * 188
        blobs = {BASE + "1.ts": encrypt_aes128(KEY1, (6).to_bytes(16, "big"), plaintext), BASE + "k1.key": KEY1}
        fake_proc = Mock(returncode=1, stderr=ffmpeg_stderr(720, 1280))
        with patch.object(hls_proxy, "_read_playlist", return_value=(playlist, BASE + "index.m3u8")), \
                patch.object(hls_proxy, "_skip_adverts", return_value=cleaned), \
                patch.object(hls_proxy, "_fetch_segment", side_effect=lambda u, *_a: blobs[u]), \
                patch("imageio_ffmpeg.get_ffmpeg_exe", return_value="fake-ffmpeg"), \
                patch.object(hls_proxy.subprocess, "run", return_value=fake_proc) as run:
            self.assertEqual(hls_proxy.probe_height(BASE + "index.m3u8", hls_proxy.time.monotonic() + 10), 1280)
        self.assertEqual(hls_proxy._segment_keys[BASE + "1.ts"], (BASE + "k1.key", (6).to_bytes(16, "big")))
        self.assertEqual(run.call_args.kwargs["input"], plaintext)

    def test_clear_segment_decrypts_sequence_and_explicit_ivs_and_caches_keys(self):
        playlist = (
            "#EXTM3U\n"
            "#EXT-X-MEDIA-SEQUENCE:7\n"
            '#EXT-X-KEY:METHOD=AES-128,URI="k1.key"\n'
            "#EXTINF:4,\n0.ts\n"
            "#EXTINF:4,\n1.ts\n"
            '#EXT-X-KEY:METHOD=AES-128,URI="k2.key",IV=0x0123456789abcdef0123456789abcdef\n'
            "#EXTINF:4,\n2.ts\n"
            "#EXT-X-KEY:METHOD=NONE\n"
            "#EXTINF:4,\n3.ts\n"
            "#EXT-X-ENDLIST\n"
        )
        hls_proxy.rewrite_playlist(playlist, BASE + "index.m3u8", ORIGIN, nesthub=True)
        pt0 = b"\x47" * 188
        pt1 = b"exact-16-byte!!!"
        pt2 = b"third-segment-payload-with-explicit-iv"
        ct0 = encrypt_aes128(KEY1, (7).to_bytes(16, "big"), pt0)
        ct1 = encrypt_aes128(KEY1, (8).to_bytes(16, "big"), pt1)
        ct2 = encrypt_aes128(KEY2, EXPLICIT_IV, pt2)
        keys = {BASE + "k1.key": KEY1, BASE + "k2.key": KEY2}
        calls = []

        def fake_fetch(url, referer, imp, deadline):
            calls.append((url, referer, imp))
            return keys[url]

        with patch.object(hls_proxy, "_fetch_segment", side_effect=fake_fetch):
            self.assertEqual(hls_proxy.clear_segment(BASE + "0.ts", ct0), pt0)
            self.assertEqual(hls_proxy.clear_segment(BASE + "1.ts", ct1), pt1)
            self.assertEqual(hls_proxy.clear_segment(BASE + "2.ts", ct2), pt2)
            # Unregistered (METHOD=NONE or never listed) segments pass through unchanged.
            self.assertEqual(hls_proxy.clear_segment(BASE + "3.ts", b"plain-bytes"), b"plain-bytes")
            self.assertEqual(hls_proxy.clear_segment(BASE + "unlisted.ts", b"raw"), b"raw")
        # k1.key was fetched once and served from seg_cache for 1.ts.
        self.assertEqual([c[0] for c in calls], [BASE + "k1.key", BASE + "k2.key"])
        self.assertTrue(all(c[1] == "https://hk.mmov.io/" and c[2] == "chrome131" for c in calls))

    def test_clear_segment_rejects_bad_key_length_and_unsafe_key_urls(self):
        playlist = '#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI="k1.key"\n#EXTINF:4,\n0.ts\n#EXT-X-ENDLIST\n'
        hls_proxy.rewrite_playlist(playlist, BASE + "index.m3u8", ORIGIN, nesthub=True)
        ct = encrypt_aes128(KEY1, bytes(16), b"\x47" * 188)
        for bad_key in (b"", b"short", b"x" * 17):
            seg_cache._cache.clear()
            with self.subTest(key_len=len(bad_key)), patch.object(hls_proxy, "_fetch_segment", return_value=bad_key):
                with self.assertRaises(ValueError):
                    hls_proxy.clear_segment(BASE + "0.ts", ct)
        # Unsafe key URLs are blocked both during playlist rewrite and at key fetch time.
        bad_playlist = '#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI="http://127.0.0.1/k.key"\n#EXTINF:4,\n9.ts\n'
        with self.assertRaises(security.UnsafeURL):
            hls_proxy.rewrite_playlist(bad_playlist, BASE + "index.m3u8", ORIGIN, nesthub=True)
        self.assertNotIn(BASE + "9.ts", hls_proxy._segment_keys)
        hls_proxy._segment_keys[BASE + "0.ts"] = ("https://evil.invalid/k.key", bytes(16))
        with patch.object(hls_proxy, "_fetch_segment") as fetch:
            with self.assertRaises(security.UnsafeURL):
                hls_proxy.clear_segment(BASE + "0.ts", ct)
        fetch.assert_not_called()

    def test_unsupported_encryption_map_and_byterange_remain_rejected(self):
        bad_playlists = [
            '#EXTM3U\n#EXT-X-KEY:METHOD=SAMPLE-AES,URI="k.key"\n#EXTINF:4,\n0.ts\n',
            '#EXTM3U\n#EXT-X-KEY:METHOD=SAMPLE-AES-CTR,URI="k.key"\n#EXTINF:4,\n0.ts\n',
            '#EXTM3U\n#EXT-X-KEY:METHOD=AES-128\n#EXTINF:4,\n0.ts\n',
            '#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI="k.key",KEYFORMAT="com.apple.streamingkeydelivery"\n#EXTINF:4,\n0.ts\n',
            '#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI="k.key",IV=nothex\n#EXTINF:4,\n0.ts\n',
            '#EXTM3U\n#EXT-X-MAP:URI="init.mp4"\n#EXTINF:4,\n0.m4s\n',
            '#EXTM3U\n#EXT-X-BYTERANGE:100@0\n#EXTINF:4,\n0.ts\n',
        ]
        for text in bad_playlists:
            with self.subTest(text=text), self.assertRaises(ValueError):
                hls_proxy.rewrite_playlist(text, BASE + "index.m3u8", ORIGIN, nesthub=True)

    def test_normal_non_transcode_playlist_keeps_rewritten_key_uri_unchanged(self):
        playlist = '#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI="k1.key",IV=0x1\n#EXTINF:4,\n0.ts\n#EXT-X-ENDLIST\n'
        out = hls_proxy.rewrite_playlist(playlist, BASE + "index.m3u8", ORIGIN, nesthub=False)
        expected_key = hls_proxy.proxied_media(BASE + "k1.key", ORIGIN)
        self.assertIn(f'#EXT-X-KEY:METHOD=AES-128,URI="{expected_key}",IV=0x1', out)
        self.assertNotIn("nesthub=1", out)
        self.assertEqual(hls_proxy._segment_keys, {})

    def test_segment_key_map_is_bounded(self):
        playlist = '#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI="k1.key"\n' + "".join(
            f"#EXTINF:4,\n{i}.ts\n" for i in range(6)
        )
        with patch.object(hls_proxy, "_MAX_SEGMENT_KEYS", 4):
            hls_proxy.rewrite_playlist(playlist, BASE + "index.m3u8", ORIGIN, nesthub=True)
        self.assertEqual(list(hls_proxy._segment_keys.keys()), [f"{BASE}{i}.ts" for i in range(2, 6)])

    def test_nesthub_segment_and_read_ahead_decrypt_before_transcode(self):
        playlist = '#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI="k1.key"\n#EXTINF:4,\n0.ts\n#EXTINF:4,\n1.ts\n#EXT-X-ENDLIST\n'
        pt0, pt1 = b"\x47" * 188, b"\x47" * 376
        ct0 = encrypt_aes128(KEY1, (0).to_bytes(16, "big"), pt0)
        ct1 = encrypt_aes128(KEY1, (1).to_bytes(16, "big"), pt1)
        seg_cache.put(BASE + "k1.key", KEY1)
        seg_cache.put(BASE + "0.ts", ct0)
        with patch.object(hls_proxy, "_read_playlist", return_value=(playlist, BASE + "index.m3u8")), \
                patch.object(read_ahead, "_windows", {}), patch.object(read_ahead, "_start"):
            read_ahead.prime(TV, BASE + "index.m3u8", 0.0, convert=True, web=True, wait=0)
            window = read_ahead._windows[TV]
            self.assertIn(BASE + "0.ts", hls_proxy._segment_keys)
            # _nesthub_segment decrypts before calling transcode and leaves raw seg_cache encrypted.
            req = Request({"type": "http", "method": "GET", "path": "/api/hls",
                           "query_string": b"nesthub=1&web=1", "headers": []})
            with patch.object(seg_cache, "start_workers"), patch.object(seg_cache, "enqueue_next"), \
                    patch.object(nesthub, "transcode", return_value=b"720p-0") as convert:
                resp = hls_proxy.serve_media(req, BASE + "0.ts")
            self.assertEqual(resp.body, b"720p-0")
            convert.assert_called_once_with(BASE + "0.ts", pt0, web=True)
            self.assertEqual(seg_cache.get(BASE + "0.ts"), ct0)
            # read_ahead._fetch stores raw encrypted segment and passes decrypted bytes to transcode.
            with patch.object(hls_proxy, "_fetch_segment", return_value=ct1), \
                    patch.object(nesthub, "transcode", return_value=b"720p-1") as convert:
                read_ahead._fetch(window, BASE + "1.ts", 4.0)
            self.assertEqual(seg_cache.get(BASE + "1.ts"), ct1)
            convert.assert_called_once_with(BASE + "1.ts", pt1, web=True)


class CastTall720pTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:", check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        db._init(self.conn)
        self.addCleanup(self.conn.close)
        self.plays = []

        def play(url, mime, title, position, uuid, *, guard=None, marker="", expected=""):
            self.plays.append(dict(url=url, mime=mime, position=position, uuid=uuid, marker=marker, expected=expected))
            return playing(url + f"&cast_session={marker}", position, uuid=uuid)

        self.ep1 = BASE + "ep1/index.m3u8"
        self.ep2 = BASE + "ep2/index.m3u8"
        self.detail = VideoDetail(
            id="123", source="mmov", title="測試直式短劇", cover="", playlist="",
            episodes=[
                Episode(id="1", title="第1集", playlist="/api/hls?u=" + quote(self.ep1, safe="")),
                Episode(id="2", title="第2集", playlist="/api/hls?u=" + quote(self.ep2, safe="")),
            ],
        )
        casts = {
            "cc": fake_chromecast("cc", "BRAVIA 4K UR3"),
            "nest": fake_chromecast("nest", "Google Nest Hub"),
            "dlna:lg": dlna.Renderer("dlna:lg", "LG", "192.168.1.14", "http://192.168.1.14/ctrl"),
        }
        for target, name, value in (
            (db, "connect", Mock(return_value=self.conn)),
            (security, "_assert_not_private", Mock()),
            (security, "_extra_media_hosts", {}),
            (security, "_extra_media_sources", {}),
            (hls_proxy, "_segment_keys", OrderedDict()),
            (hls_proxy, "_height_cache", OrderedDict()),
            (seg_cache, "_cache", OrderedDict()),
            (seg_cache, "_bytes", 0),
            (seg_cache, "_inflight", {}),
            (next_buffer, "cached", Mock(return_value=None)),
            (offline, "cached_part", Mock(return_value=None)),
            (offline, "fetch_detail", Mock(return_value=self.detail)),
            (offline, "local_detail", Mock(return_value=None)),
            (offline, "playback", Mock()),
            (cast, "_casts", casts),
            (cast, "lan_media_origin", Mock(return_value=ORIGIN)),
            (cast, "check_media_origin", Mock()),
            (cast, "play", Mock(side_effect=play)),
            (cast, "session_content", Mock(return_value="")),
            (cast, "device_host", Mock(return_value=TV)),
            (read_ahead, "prime", Mock()),
            (read_ahead, "_receivers", set()),
            (read_ahead, "_windows", {}),
        ):
            p = patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)
        db._settings_changed()
        self.addCleanup(db._settings_changed)
        security.remember_media_host("cdn.example", source="mmov")

    def session(self, uuid="cc", *, autoplay=False, url="", source="mmov", video_id="123"):
        body = dict(uuid=uuid, source=source, video_id=video_id, episode_id="1" if video_id else "",
                    autoplay_next=autoplay, url=url)
        session = cast_session.PlaybackSession(body)
        session.save = Mock()
        session.prefetch = Mock()
        return session

    def test_setting_defaults_off_and_is_exposed_by_settings_api(self):
        self.assertFalse(main.get_settings().cast_tall_720p)
        self.assertEqual(db.get_setting("cast_tall_720p", ""), "")
        saved = main.put_settings(SettingsIn(cast_tall_720p=True))
        self.assertTrue(saved.cast_tall_720p)
        self.assertEqual(db.get_setting("cast_tall_720p", ""), "1")
        self.assertTrue(main.get_settings().cast_tall_720p)
        saved = main.put_settings(SettingsIn(cast_tall_720p=False))
        self.assertFalse(saved.cast_tall_720p)
        self.assertEqual(db.get_setting("cast_tall_720p", ""), "0")

    def test_setting_off_keeps_load_behavior_unchanged(self):
        tall_best = dict(url=BASE + "tall.m3u8", height=1280)
        for val in ("", "0", "true"):
            self.plays.clear()
            db.set_setting("cast_tall_720p", val)
            s = self.session()
            with patch.object(hls_proxy, "renditions", return_value=dict(best=tall_best, lower=None, full_hd=None)), \
                    patch.object(hls_proxy, "probe_height", side_effect=AssertionError("probed while off")), \
                    patch.object(hls_proxy, "nesthub_media_url", side_effect=AssertionError("converted while off")):
                s._load("1")
            self.assertEqual(upstream_of(self.plays[0]["url"]), tall_best["url"])
            self.assertNotIn("nesthub=1", self.plays[0]["url"])
            self.assertEqual(s.get()["quality"], "source")

    def test_setting_off_ignores_restore_quality_and_keeps_governor_running(self):
        tall_best = dict(url=BASE + "tall.m3u8", height=1280)
        s = self.session()
        s.keep_source_episode = "1"
        with patch.object(hls_proxy, "renditions", return_value=dict(best=tall_best, lower=None, full_hd=None)), \
                patch.object(s.governor, "stop") as stop:
            s._load("1")
        stop.assert_not_called()
        self.assertFalse(s.governor.done)
        # Enabled: the same choice is honoured and the governor stops.
        db.set_setting("cast_tall_720p", "1")
        s = self.session()
        s.keep_source_episode = "1"
        with patch.object(hls_proxy, "renditions", return_value=dict(best=tall_best, lower=None, full_hd=None)), \
                patch.object(hls_proxy, "probe_height", side_effect=AssertionError("probed after restore")):
            s._load("1")
        self.assertTrue(s.governor.done)
        self.assertNotIn("nesthub=1", self.plays[-1]["url"])

    def test_failed_auto_720p_play_retries_with_original_quality(self):
        db.set_setting("cast_tall_720p", "1")
        playlist = "#EXTM3U\n#EXTINF:4,\n0.ts\n#EXT-X-ENDLIST\n"
        for error in (RuntimeError("refused"), TimeoutError("slow")):
            self.plays.clear()
            real_play = cast.play.side_effect
            attempts = []

            def play(*args, **kwargs):
                attempts.append(args[0])
                if len(attempts) == 1:
                    raise error
                return real_play(*args, **kwargs)

            s = self.session()
            with patch.object(hls_proxy, "renditions", return_value=None), \
                    patch.object(hls_proxy, "probe_height", return_value=1280), \
                    patch.object(hls_proxy, "_read_playlist", side_effect=lambda u, _d: (playlist, u)), \
                    patch.object(cast, "play", side_effect=play):
                s._load("1")
            self.assertEqual(len(attempts), 2)
            self.assertIn("nesthub=1", attempts[0])
            self.assertEqual(upstream_of(attempts[1]), self.ep1)
            self.assertNotIn("nesthub=1", attempts[1])
            snap = s.get()
            self.assertEqual((snap["quality"], snap["quality_reason"]), ("source", ""))
            self.assertFalse(s.governor.done)

    def test_failed_auto_720p_play_does_not_retry_when_cancelled_and_raises_when_retry_fails(self):
        db.set_setting("cast_tall_720p", "1")
        playlist = "#EXTM3U\n#EXTINF:4,\n0.ts\n#EXT-X-ENDLIST\n"
        play = Mock(side_effect=RuntimeError("refused"))
        s = self.session()
        with patch.object(hls_proxy, "renditions", return_value=None), \
                patch.object(hls_proxy, "probe_height", return_value=1280), \
                patch.object(hls_proxy, "_read_playlist", side_effect=lambda u, _d: (playlist, u)), \
                patch.object(cast, "play", play):
            with self.assertRaises(RuntimeError):
                s._load("1")
        self.assertEqual(play.call_count, 2)
        # Cancelled while the first play was failing: no second attempt.
        play = Mock(side_effect=RuntimeError("refused"))
        s = self.session()
        alive = [True]
        play.side_effect = lambda *a, **k: (alive.__setitem__(0, False), (_ for _ in ()).throw(RuntimeError("refused")))
        with patch.object(hls_proxy, "renditions", return_value=None), \
                patch.object(hls_proxy, "probe_height", return_value=1280), \
                patch.object(hls_proxy, "_read_playlist", side_effect=lambda u, _d: (playlist, u)), \
                patch.object(cast, "play", play), \
                patch.object(s, "valid", side_effect=lambda: alive[0]):
            with self.assertRaises(RuntimeError):
                s._load("1")
        self.assertEqual(play.call_count, 1)

    def test_height_up_to_1080_never_transcodes(self):
        db.set_setting("cast_tall_720p", "1")
        # Master rendition at 1080p stays on source.
        best_1080 = dict(url=BASE + "1080.m3u8", height=1080)
        s = self.session()
        with patch.object(hls_proxy, "renditions", return_value=dict(best=best_1080, lower=None, full_hd=None)), \
                patch.object(hls_proxy, "probe_height", side_effect=AssertionError("should use rendition height")), \
                patch.object(hls_proxy, "nesthub_media_url", side_effect=AssertionError("should not transcode")):
            s._load("1")
        self.assertEqual(upstream_of(self.plays[-1]["url"]), best_1080["url"])
        self.assertNotIn("nesthub=1", self.plays[-1]["url"])
        self.assertEqual((s.get()["quality"], s.get()["quality_label"]), ("source", "1080p"))
        # Single media playlist probed at 1080 or 720 stays on source.
        for height in (720, 1080):
            self.plays.clear()
            s = self.session()
            with patch.object(hls_proxy, "renditions", return_value=None), \
                    patch.object(hls_proxy, "probe_height", return_value=height), \
                    patch.object(hls_proxy, "nesthub_media_url", side_effect=AssertionError("should not transcode")):
                s._load("1")
            self.assertEqual(upstream_of(self.plays[0]["url"]), self.ep1)
            self.assertNotIn("nesthub=1", self.plays[0]["url"])
            self.assertEqual(s.get()["quality"], "source")

    def test_tall_rendition_prefers_native_720p_without_transcoding(self):
        db.set_setting("cast_tall_720p", "1")
        best = dict(url=BASE + "2160.m3u8", height=2160)
        lower = dict(url=BASE + "720.m3u8", height=720)
        s = self.session()
        with patch.object(hls_proxy, "renditions", return_value=dict(best=best, lower=lower, full_hd=None)), \
                patch.object(hls_proxy, "probe_height", side_effect=AssertionError("not needed")), \
                patch.object(hls_proxy, "nesthub_media_url", side_effect=AssertionError("native lower exists")):
            s._load("1")
        played = self.plays[0]["url"]
        self.assertEqual(upstream_of(played), lower["url"])
        self.assertNotIn("nesthub=1", played)
        read_ahead.prime.assert_called_once_with(TV, lower["url"], 0, convert=False, web=False)
        snap = s.get()
        self.assertEqual((snap["quality"], snap["quality_label"], snap["quality_reason"], snap["warning"]),
                         ("720p", "720p", "tall", ""))
        self.assertTrue(s.governor.done)

    def test_tall_encrypted_single_playlist_probes_via_stdin_and_transcodes(self):
        db.set_setting("cast_tall_720p", "1")
        playlist = '#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI="k1.key"\n#EXTINF:4,\n0.ts\n#EXT-X-ENDLIST\n'
        plaintext = b"\x47" * 188
        ciphertext = encrypt_aes128(KEY1, bytes(16), plaintext)
        seg_url = BASE + "ep1/0.ts"
        key_url = BASE + "ep1/k1.key"
        blobs = {seg_url: ciphertext, key_url: KEY1}
        fake_proc = Mock(returncode=1, stderr=ffmpeg_stderr(720, 1280))
        s = self.session()
        with patch.object(hls_proxy, "_read_playlist", return_value=(playlist, self.ep1)), \
                patch.object(hls_proxy, "_fetch_segment", side_effect=lambda u, *_a: blobs[u]), \
                patch("imageio_ffmpeg.get_ffmpeg_exe", return_value="fake-ffmpeg"), \
                patch.object(hls_proxy.subprocess, "run", return_value=fake_proc) as run:
            s._load("1")
        # ffmpeg must only read decrypted bytes from stdin with -protocol_whitelist pipe and a timeout.
        cmd = run.call_args.args[0]
        self.assertEqual(cmd[0], "fake-ffmpeg")
        self.assertIn("-protocol_whitelist", cmd)
        self.assertEqual(cmd[cmd.index("-protocol_whitelist") + 1], "pipe")
        self.assertIn("pipe:0", cmd)
        self.assertFalse(any("https://" in arg for arg in cmd))
        self.assertEqual(run.call_args.kwargs["input"], plaintext)
        self.assertGreater(run.call_args.kwargs["timeout"], 0)
        self.assertLessEqual(run.call_args.kwargs["timeout"], 5.0)
        # Receiver gets the transcoded 720p web URL, primed with convert=True, web=True.
        played = self.plays[0]["url"]
        self.assertEqual(upstream_of(played), self.ep1)
        self.assertIn("&nesthub=1", played)
        self.assertIn("&web=1", played)
        read_ahead.prime.assert_called_once_with(TV, self.ep1, 0, convert=True, web=True)
        snap = s.get()
        self.assertEqual((snap["quality"], snap["quality_label"], snap["quality_reason"], snap["warning"]),
                         ("720p", "720p（電腦轉檔）", "tall", ""))
        self.assertTrue(s.governor.done)

    def test_dlna_nest_hub_mp4_and_offline_do_not_trigger_auto_720p(self):
        db.set_setting("cast_tall_720p", "1")
        # DLNA and Nest Hub
        for uuid in ("dlna:lg", "nest"):
            self.plays.clear()
            s = self.session(uuid=uuid)
            with patch.object(hls_proxy, "renditions", return_value=None), \
                    patch.object(hls_proxy, "probe_height", side_effect=AssertionError(f"probed for {uuid}")):
                s._load("1")
            self.assertNotIn("nesthub=1", self.plays[0]["url"])
            self.assertEqual(s.get()["quality"], "source")
        # Online MP4
        self.plays.clear()
        mp4 = "https://cdn.example/movie.mp4"
        s = self.session(url="/api/hls?u=" + quote(mp4, safe=""), source="", video_id="")
        with patch.object(hls_proxy, "probe_height", side_effect=AssertionError("probed mp4")):
            s._load("")
        self.assertEqual(self.plays[0]["mime"], "video/mp4")
        self.assertEqual(s.get()["quality"], "source")
        # Offline MP4
        self.plays.clear()
        key = "a" * 64
        local_detail = VideoDetail(id="123", source="mmov", title="離線", cover="", playlist="",
                                   episodes=[Episode(id="1", title="第1集", playlist=f"/api/offline/media/{key}.mp4")])
        s = self.session()
        with patch.object(offline, "local_detail", return_value=local_detail), \
                patch.object(offline, "media_key", return_value=key), \
                patch.object(hls_proxy, "probe_height", side_effect=AssertionError("probed offline")):
            s._load("1")
        self.assertTrue(self.plays[0]["url"].endswith(f"/api/offline/media/{key}.mp4"))
        self.assertEqual(s.get()["quality"], "source")

    def test_probe_or_format_failure_falls_back_to_original_quality(self):
        db.set_setting("cast_tall_720p", "1")
        playlist = "#EXTM3U\n#EXTINF:4,\n0.ts\n#EXT-X-ENDLIST\n"
        # Timeout during ffmpeg probe
        s = self.session()
        with patch.object(hls_proxy, "_read_playlist", return_value=(playlist, self.ep1)), \
                patch.object(hls_proxy, "_fetch_segment", return_value=b"\x47" * 188), \
                patch("imageio_ffmpeg.get_ffmpeg_exe", return_value="fake-ffmpeg"), \
                patch.object(hls_proxy.subprocess, "run", side_effect=subprocess.TimeoutExpired("fake-ffmpeg", 5)):
            s._load("1")
        self.assertNotIn("nesthub=1", self.plays[-1]["url"])
        self.assertEqual(s.get()["quality"], "source")
        # Unsupported SAMPLE-AES playlist
        self.plays.clear()
        hls_proxy._height_cache.clear()
        sample_aes = '#EXTM3U\n#EXT-X-KEY:METHOD=SAMPLE-AES,URI="k.key"\n#EXTINF:4,\n0.ts\n#EXT-X-ENDLIST\n'
        s = self.session()
        with patch.object(hls_proxy, "_read_playlist", return_value=(sample_aes, self.ep1)):
            s._load("1")
        self.assertNotIn("nesthub=1", self.plays[0]["url"])
        self.assertEqual(s.get()["quality"], "source")
        # Tall rendition whose transcode format check fails
        self.plays.clear()
        tall = dict(url=BASE + "tall.m3u8", height=1280)
        s = self.session()
        with patch.object(hls_proxy, "renditions", return_value=dict(best=tall, lower=None, full_hd=None)), \
                patch.object(hls_proxy, "nesthub_media_url", side_effect=ValueError("unsupported")):
            s._load("1")
        self.assertEqual(upstream_of(self.plays[0]["url"]), tall["url"])
        self.assertNotIn("nesthub=1", self.plays[0]["url"])
        self.assertEqual(s.get()["quality"], "source")

    def test_probe_height_caches_by_upstream_path_and_expires(self):
        playlist = "#EXTM3U\n#EXTINF:4,\n0.ts\n#EXT-X-ENDLIST\n"
        fake_proc = Mock(returncode=1, stderr=ffmpeg_stderr(720, 1280))
        now = [1000.0]
        with patch.object(hls_proxy.time, "monotonic", side_effect=lambda: now[0]), \
                patch.object(hls_proxy, "_read_playlist", return_value=(playlist, self.ep1)) as read, \
                patch.object(hls_proxy, "_fetch_segment", return_value=b"\x47" * 188) as fetch, \
                patch("imageio_ffmpeg.get_ffmpeg_exe", return_value="fake-ffmpeg"), \
                patch.object(hls_proxy.subprocess, "run", return_value=fake_proc) as run:
            self.assertEqual(hls_proxy.probe_height(self.ep1 + "?token=a", now[0] + 10), 1280)
            # Same host+path with a fresh query token hits cache without re-reading or running ffmpeg.
            self.assertEqual(hls_proxy.probe_height(self.ep1 + "?token=b", now[0] + 10), 1280)
            self.assertEqual((read.call_count, fetch.call_count, run.call_count), (1, 1, 1))
            # Past TTL, the cache entry expires and probes again (segment is in seg_cache).
            now[0] += hls_proxy._HEIGHT_CACHE_TTL + 1
            self.assertEqual(hls_proxy.probe_height(self.ep1 + "?token=c", now[0] + 10), 1280)
            self.assertEqual((read.call_count, run.call_count), (2, 2))

    def test_autoplay_next_applies_tall_check_and_restore_quality_is_respected_for_current_episode(self):
        db.set_setting("cast_tall_720p", "1")
        playlist = "#EXTM3U\n#EXTINF:4,\n0.ts\n#EXT-X-ENDLIST\n"
        s = self.session(autoplay=True)
        with patch.object(hls_proxy, "renditions", return_value=None), \
                patch.object(hls_proxy, "probe_height", return_value=1280), \
                patch.object(hls_proxy, "_read_playlist", side_effect=lambda u, _d: (playlist, u)):
            s._load("1")
            self.assertIn("&nesthub=1&web=1", self.plays[-1]["url"])
            self.assertEqual((s.get()["quality"], s.get()["quality_reason"]), ("720p", "tall"))
            # Viewer restores original quality: stays on original quality and governor stops.
            s.handle("quality", {})
            self.assertEqual(upstream_of(self.plays[-1]["url"]), self.ep1)
            self.assertNotIn("nesthub=1", self.plays[-1]["url"])
            self.assertEqual((s.get()["quality"], s.get()["quality_reason"]), ("source", ""))
            self.assertTrue(s.governor.done)
            # Retrying the same episode keeps the viewer's choice instead of flipping back to 720p.
            s.handle("retry", {})
            self.assertEqual(upstream_of(self.plays[-1]["url"]), self.ep1)
            self.assertNotIn("nesthub=1", self.plays[-1]["url"])
            self.assertEqual(s.get()["quality"], "source")
            # Natural end advances to episode 2, where the tall check applies again.
            content = s.get()["content_id"]
            s.previous = playing(content, 99.0)
            finished = dict(uuid="cc", content_id=content, playing=False, paused=False, idle=True,
                            buffering=False, current_time=0.0, duration=100.0, idle_reason="FINISHED")
            with patch.object(cast, "status", return_value=finished):
                s.tick()
            self.assertEqual(s.get()["episode_id"], "2")
            self.assertEqual(upstream_of(self.plays[-1]["url"]), self.ep2)
            self.assertIn("&nesthub=1&web=1", self.plays[-1]["url"])
            self.assertEqual((s.get()["quality"], s.get()["quality_reason"]), ("720p", "tall"))


if __name__ == "__main__":
    unittest.main()
