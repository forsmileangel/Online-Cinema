import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlparse

from backend import hls_proxy, security
from backend.sites import available, gimy
from backend.security import UnsafeURL, assert_hls_url, assert_image_url


FIXTURES = Path(__file__).resolve().parent / "fixtures"


def load(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


class GimyTests(unittest.TestCase):
    def setUp(self):
        validate = patch.object(gimy, "dlna_media_url")
        validate.start(); self.addCleanup(validate.stop)
        for name in ("_extra_media_hosts", "_extra_media_sources", "_public_hosts"):
            state = patch.object(security, name, {})
            state.start(); self.addCleanup(state.stop)
        public = patch.object(security, "_assert_not_private")  # No DNS in tests.
        public.start(); self.addCleanup(public.stop)
        gimy._hot_memo = None
        gimy._search_memo.clear()
        gimy._search_links.clear()
        gimy._search_cooldown = None

    def test_source_is_registered(self):
        ids = {s["id"] for s in available()}
        self.assertIn("gimy", ids)
        self.assertEqual(next(s["label"] for s in available() if s["id"] == "gimy"), "Gimy 劇迷")

    def test_parse_home_sections(self):
        rows = gimy.parse_home_sections(load("gimy_home.html"))
        self.assertEqual([r[0] for r in rows], ["featured", "tv"])
        self.assertEqual(rows[0][2][0].id, "485760")
        self.assertEqual(rows[0][2][0].source, "gimy")
        self.assertEqual(rows[0][2][0].duration, "更新第26集")
        self.assertTrue(rows[0][2][0].cover.startswith("/api/img?u="))
        from urllib.parse import unquote
        self.assertIn("1777cdn.com", unquote(rows[0][2][0].cover))

    def test_browse_pages_from_pager(self):
        with patch.object(gimy, "_get", return_value=load("gimy_list.html")):
            listing = gimy.browse("cn", page=1)
        self.assertEqual([c.id for c in listing.items], ["485760", "430098"])
        self.assertEqual(listing.pages, 20)
        self.assertTrue(listing.has_next)
        self.assertEqual(listing.title, "陸劇")

    def test_category_pages_leave_out_the_recommended_block_every_page_repeats(self):
        def poster(number):
            return f'<a class="poster" href="/detail/{number}.html" title="測試{number}"><img data-src="https://imgs.1777cdn.com/a.jpg"></a>'
        page = ('<main class="container page" id="main"><div class="block"><h2>熱播推薦</h2><div class="grid">' + poster(1) + poster(2)
                + '</div></div><div class="grid">' + poster(3) + poster(4) + '</div></main>')
        with patch.object(gimy, "_get", return_value=page):
            self.assertEqual([card.id for card in gimy.browse("movie", page=2).items], ["3", "4"])
        with patch.object(gimy, "_get", return_value=page.replace('</div><div class="grid">' + poster(3) + poster(4) + '</div>', '</div>')):
            self.assertEqual([card.id for card in gimy.browse("movie", page=2).items], ["1", "2"])  # No list of its own: as before.

    def test_browse_unknown_rejected(self):
        with self.assertRaises(UnsafeURL):
            gimy.browse("nope")

    def test_search_rejection_without_cached_catalog_is_not_an_empty_result(self):
        with patch.object(gimy, "_get", side_effect=gimy.SiteBusy("Gimy 劇迷", 403)) as get:
            for query in ("蘭香", "如故"):  # The second one hits the cooldown without a request.
                with self.assertRaises(gimy.SourceUnavailable) as raised:
                    gimy.search(query)
                self.assertIn("Cloudflare", str(raised.exception))
        self.assertEqual(get.call_count, 1)
        self.assertIsNone(gimy._hot_memo)

    def test_search_rate_limit_stays_retryable(self):
        with patch.object(gimy, "_get", side_effect=gimy.SiteBusy("Gimy 劇迷", 429, 20)):
            with self.assertRaises(gimy.SiteBusy):
                gimy.search("蘭香")

    def test_blocked_search_falls_back_to_loaded_catalog_with_reason(self):
        with patch.object(gimy, "_get", return_value=load("gimy_home.html")):
            gimy.home_rows()
        with patch.object(gimy, "_get", side_effect=gimy.SiteBusy("Gimy 劇迷", 403)):
            listing = gimy.search("蘭香")
        self.assertEqual([c.id for c in listing.items], ["485760"])
        self.assertIn("被站方驗證擋住", listing.notice)
        with patch.object(gimy, "_get", side_effect=gimy.SiteBusy("Gimy 劇迷", 403)):
            with self.assertRaises(gimy.SourceUnavailable):  # Nothing loaded matches: say why, not "no results".
                gimy.search("完全不相干的片名")

    def test_fetch_video_skips_official_line_and_uses_yun_hls(self):
        def fake_get(path: str, **kwargs) -> str:
            if path.startswith("/detail/"):
                return load("gimy_detail.html")
            if path.startswith("/play/485760-7-"):
                return '<script>var player_data={"from":"qq","encrypt":0,"url":"https://v.qq.com/x/cover/a.html"};</script>'
            if path.startswith("/play/"):
                return load("gimy_play.html")
            raise AssertionError(path)

        with patch.object(gimy, "_get", side_effect=fake_get), patch.object(
            gimy, "proxied_media", side_effect=lambda u: "/api/hls?u=" + u
        ):
            detail = gimy.fetch_video("485760", ep="1")
        self.assertEqual(detail.title, "蘭香如故")
        self.assertEqual([e.id for e in detail.episodes], ["1", "2", "3"])
        self.assertIn("jisuzyv.com", detail.playlist)
        self.assertTrue(detail.episodes[0].playlist)
        self.assertEqual(detail.genres[0].name, "陸劇")
        self.assertIn("沈嘉蘭", detail.description or "")

    def test_episode_list_spans_every_line_not_just_the_one_playing(self):
        def route(sid, title, eps):
            links = "".join(f'<a class="ep" href="/play/485591-{sid}-{e}.html">{e}</a>' for e in eps)
            return f'<div class="route-title">{title}</div><div class="eps episodes-route" data-route-sid="{sid}">{links}</div>'

        # The preferred cloud line only lists the newest episodes; another line has them all.
        detail = "<h1>Neutral series</h1>" + route(10, "清晰雲", range(7, 11)) + route(8, "藍光線路", range(1, 11))
        played = []

        def fake_get(path: str, **kwargs) -> str:
            if path.startswith("/detail/"):
                return detail
            played.append(path)
            return load("gimy_play.html")

        with patch.object(gimy, "_get", side_effect=fake_get), patch.object(
            gimy, "proxied_media", side_effect=lambda u: "/api/hls?u=" + u
        ):
            video = gimy.fetch_video("485591", ep="7")
        self.assertEqual([e.id for e in video.episodes], [str(i) for i in range(1, 11)])
        self.assertEqual(played, ["/play/485591-10-7.html"])
        self.assertTrue(next(e for e in video.episodes if e.id == "7").playlist)
        self.assertEqual(video.resolved_episode_id, "7")

    def test_a_line_host_the_play_page_names_is_trusted_as_gimys_for_an_hour(self):
        # The lines' hosts rotate: on 2026-12-05 none of the six a title offered was in the fixed list.
        url = "https://svip.new-line.example/20261121/a/index.m3u8"
        with self.assertRaises(UnsafeURL):
            assert_hls_url(url)
        self.assertEqual(gimy._hls(url.replace("/", "\\/")), hls_proxy.proxied_media(url))
        assert_hls_url(url)
        self.assertEqual(security.media_host_source("svip.new-line.example"), "gimy")
        self.assertEqual(hls_proxy._media_context(url)[0], "https://gimyai.tw/")
        # Its segments on another host are followed like any remembered line's, with Gimy's Referer.
        child = hls_proxy._playlist_media_url("https://cdn.other.example/a/0.ts", "svip.new-line.example")
        self.assertEqual(security.media_host_source(urlparse(child).hostname), "gimy")

    def test_a_line_host_must_be_public_https_and_a_playlist(self):
        with patch.object(security, "_assert_not_private", side_effect=UnsafeURL("address not allowed")):
            self.assertEqual(gimy._hls("https://router.example/a/index.m3u8"), "")
        self.assertEqual(gimy._hls("http://svip.new-line.example/a/index.m3u8"), "")
        self.assertEqual(gimy._hls("https://svip.new-line.example/a/index.mp4"), "")
        self.assertEqual(gimy._hls("https://user:pw@svip.new-line.example/a/index.m3u8"), "")
        self.assertEqual(security._extra_media_hosts, {})

    def test_cdn_and_cover_hosts_are_allowed(self):
        with patch("backend.security._assert_not_private"):
            assert_hls_url("https://vv.jisuzyv.com/play/x/index.m3u8")
            assert_hls_url("https://svip.ryiplay18.com/20260911/a/index.m3u8")
            assert_image_url("https://imgs.1777cdn.com/upload/vod/a.jpg")
        with self.assertRaises(UnsafeURL):
            assert_hls_url("https://evil.com/a.m3u8")


class GimySortTests(unittest.TestCase):
    def test_orders_open_the_explore_pages_and_default_stays_the_genre_page(self):
        with patch.object(gimy, "_get", return_value="") as get:
            gimy.browse("kr", sort="hits")
            gimy.browse("kr", page=3, sort="time_add")
            gimy.browse("kr", page=2, sort="default")
            gimy.browse("update", page=2)
        self.assertEqual([c.args[0] for c in get.call_args_list], [
            "/explore/20--hits---------.html", "/explore/20--time_add------3---.html",
            "/genre/20-2.html", "/explore/2--time------2---.html",
        ])
        self.assertEqual([o.id for o in gimy.sorts("kr")], ["default", "time", "time_add", "hits", "hits_week"])
        self.assertEqual(gimy.sorts("top"), [])
        self.assertEqual(gimy.sorts("update"), [])


if __name__ == "__main__":
    unittest.main()
