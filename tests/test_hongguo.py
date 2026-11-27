import unittest
from concurrent.futures import Future
from pathlib import Path
from unittest.mock import patch

from backend.sites import available, hongguo


FIXTURES = Path(__file__).resolve().parent / "fixtures"


def load(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


class HongguoTests(unittest.TestCase):
    def setUp(self):
        hongguo._search_kept.clear()
        self.addCleanup(hongguo._search_kept.clear)
        hongguo._line_kept.clear()
        self.addCleanup(hongguo._line_kept.clear)

    def test_source_is_registered(self):
        ids = {s["id"] for s in available()}
        self.assertIn("hongguo", ids)
        self.assertEqual(next(s["label"] for s in available() if s["id"] == "hongguo"), "紅果短劇")

    def test_parse_home_cards(self):
        cards = hongguo.parse_cards(load("hongguo_home.html"))
        self.assertEqual(len(cards), 1)
        self.assertEqual(cards[0].id, "3490")
        self.assertEqual(cards[0].source, "hongguo")
        self.assertEqual(cards[0].duration, "全71集")
        from urllib.parse import unquote
        self.assertIn("img.picbf.com", unquote(cards[0].cover))
        self.assertTrue(cards[0].cover.startswith("/api/img?u="))

    def test_parse_list_cards(self):
        cards = hongguo.parse_cards(load("hongguo_list.html"))
        self.assertEqual(cards[0].id, "55272")
        self.assertEqual(cards[0].title, "篮门女将")

    def test_fetch_video_episodes(self):
        def fake_get(path: str) -> str:
            if path.startswith("/voddetail/"):
                return load("hongguo_detail.html")
            if path.startswith("/vodplay/"):
                return load("hongguo_play.html")
            raise AssertionError(path)

        with patch.object(hongguo, "_get", side_effect=fake_get), patch.object(
            hongguo, "proxied_media", side_effect=lambda u: "/api/hls?u=" + u
        ):
            detail = hongguo.fetch_video("3490")
        self.assertEqual(detail.title, "人前不熟，人后熟透")
        self.assertEqual([e.id for e in detail.episodes], ["1", "2", "3"])
        self.assertTrue(detail.episodes[0].playlist)
        self.assertTrue(detail.episodes[1].playlist)
        self.assertEqual(detail.episodes[2].playlist, "")
        self.assertIn("s2.bfllvip.com", detail.playlist)
        self.assertEqual(detail.genres[0].kind, "class")
        self.assertEqual(detail.related[0].id, "1001")

    def test_fetch_video_ep_path(self):
        seen = []

        def fake_get(path: str) -> str:
            seen.append(path)
            if path.startswith("/voddetail/"):
                return load("hongguo_detail.html")
            return load("hongguo_play.html")

        with patch.object(hongguo, "_get", side_effect=fake_get), patch.object(
            hongguo, "proxied_media", side_effect=lambda u: "/api/hls?u=" + u
        ):
            hongguo.fetch_video("3490", ep="5")
        self.assertIn("/vodplay/3490-1-5.html", seen)

    def _fetch_lines(self, detail: str, players: dict[str, str], ep: str | None = None, seen: list | None = None):
        seen = [] if seen is None else seen

        def fake_get(path: str) -> str:
            seen.append(path)
            if path.startswith("/voddetail/"):
                return detail
            _, line, nid = path.split("-")
            name = players.get(f"{line}-{nid.split('.')[0]}") or players.get(line)
            if not name:
                raise AssertionError(path)
            return load(name)

        with patch.object(hongguo, "_get", side_effect=fake_get), patch.object(
            hongguo, "proxied_media", side_effect=lambda u: "/api/hls?u=" + u
        ):
            return hongguo.fetch_video("4242", ep=ep), seen

    def test_empty_line_one_falls_back_to_the_next_line(self):
        detail, seen = self._fetch_lines(
            load("hongguo_detail_lines.html"), {"1": "hongguo_play_empty.html", "2": "hongguo_play_line2.html"}
        )
        self.assertEqual([e.id for e in detail.episodes], ["1", "2", "3"])
        self.assertIn("v.fengbao8.com/video/a/", detail.playlist)
        self.assertIn("v.fengbao8.com/video/b/", detail.episodes[1].playlist)
        self.assertEqual(detail.episodes[2].playlist, "")
        self.assertEqual(sorted(seen), ["/voddetail/4242.html", "/vodplay/4242-1-1.html", "/vodplay/4242-2-1.html"])

    def test_line_the_page_does_not_list_is_not_played(self):
        # The site's page may name line 1 only in its canonical link; its list is on line 2.
        page = load("hongguo_detail_lines.html").replace('<a href="/vodplay/4242-1-1.html">全集</a>', "")
        page = page.replace('href="/vodplay/4242-1-1.html">立即播放', 'href="/vodplay/4242-2-1.html">立即播放')
        futures = {}

        class Lazy(Future):
            # Runs on result(), so a request that is cancelled first is never made.
            def __init__(self, fn, path):
                super().__init__()
                self.run = lambda: fn(path)

            def result(self, timeout=None):
                if not self.done():
                    try:
                        self.set_result(self.run())
                    except Exception as e:
                        self.set_exception(e)
                return super().result(timeout)

        def submit(fn, path):
            futures[path] = Lazy(fn, path)
            return futures[path]

        with patch.object(hongguo.pools.io, "submit", side_effect=submit):
            detail, seen = self._fetch_lines(page, {"1": "hongguo_play.html", "2": "hongguo_play_line2.html"}, ep="2")
        self.assertEqual([e.id for e in detail.episodes], ["1", "2", "3"])
        self.assertIn("v.fengbao8.com", detail.playlist)
        self.assertIn("/vodplay/4242-2-2.html", seen)
        self.assertTrue(futures["/vodplay/4242-1-2.html"].cancelled())
        self.assertNotIn("/vodplay/4242-1-2.html", seen)

    def test_changing_episode_stays_on_the_line_picked_first(self):
        # Both lines list episodes 1-2; line 1 has no stream for episode 1 only.
        page = "".join(f'<a href="/vodplay/4242-{sid}-{nid}.html">{nid}</a>' for sid in (1, 2) for nid in (1, 2))
        players = {"1-1": "hongguo_play_empty.html", "1-2": "hongguo_play.html", "2": "hongguo_play_line2.html"}
        first, _ = self._fetch_lines(page, players, ep="1")
        self.assertIn("v.fengbao8.com", first.playlist)
        seen = []
        second, _ = self._fetch_lines(page, players, ep="2", seen=seen)
        self.assertIn("v.fengbao8.com", second.playlist)
        self.assertEqual([e.id for e in second.episodes], ["1", "2"])
        # The kept line's player is asked for alongside the detail page; line 1 is not asked.
        self.assertEqual(sorted(seen), ["/voddetail/4242.html", "/vodplay/4242-2-2.html"])

    def test_kept_line_without_a_stream_fails_on_that_line(self):
        page = "".join(f'<a href="/vodplay/4242-{sid}-{nid}.html">{nid}</a>' for sid in (1, 2) for nid in (1, 2))
        players = {"1-1": "hongguo_play_empty.html", "1-2": "hongguo_play.html",
                   "2-1": "hongguo_play_line2.html", "2-2": "hongguo_play_empty.html"}
        self._fetch_lines(page, players, ep="1")
        self.assertEqual(hongguo._kept_line("4242"), "2")
        seen = []
        with self.assertRaisesRegex(hongguo.UnsafeURL, "stream not found"):
            self._fetch_lines(page, players, ep="2", seen=seen)
        self.assertNotIn("/vodplay/4242-1-2.html", seen)
        self.assertEqual(hongguo._kept_line("4242"), "2")

    def test_kept_line_the_page_dropped_is_picked_again(self):
        hongguo._keep_line("4242", "3")
        detail, seen = self._fetch_lines(
            load("hongguo_detail_lines.html"), {"1": "hongguo_play.html", "3": "hongguo_play_line2.html"}
        )
        self.assertIn("s2.bfllvip.com", detail.playlist)
        self.assertEqual(hongguo._kept_line("4242"), "1")
        self.assertLessEqual(len(seen), 2 + hongguo.LINE_TRIES)

    def test_kept_lines_expire_and_are_bounded(self):
        with patch.object(hongguo, "LINE_KEEP", 3):
            for vid in ("1", "2", "3"):
                hongguo._keep_line(vid, "2")
            hongguo._keep_line("1", "2")  # Used again: now the newest.
            hongguo._keep_line("4", "2")
            self.assertEqual(list(hongguo._line_kept), ["3", "1", "4"])
            self.assertEqual(hongguo._kept_line("1"), "2")
            past = hongguo.time.monotonic() - 1
            hongguo._line_kept["1"] = (past, "2")
            hongguo._line_kept["3"] = (past, "2")
            self.assertIsNone(hongguo._kept_line("1"))
            self.assertNotIn("1", hongguo._line_kept)
            hongguo._keep_line("5", "1")  # Expired entries are dropped before the bound applies.
            self.assertEqual(list(hongguo._line_kept), ["4", "5"])

    def test_episode_cut_keeps_the_lowest_episodes(self):
        html = "".join(f'<a href="/vodplay/7-1-{nid}.html">{nid}</a>' for nid in range(300, 0, -1))
        self.assertEqual(hongguo._detail_lines(html, "7")["1"], [str(n) for n in range(1, 201)])

    def test_line_one_that_plays_is_kept(self):
        # Chosen trade-off: a playable line 1 wins even when it lists only one "全集"
        # entry and a later line lists every episode (the behaviour before lines existed).
        detail, seen = self._fetch_lines(
            load("hongguo_detail_lines.html"), {"1": "hongguo_play.html", "2": "hongguo_play_line2.html"}
        )
        self.assertEqual([e.id for e in detail.episodes], ["1"])
        self.assertIn("s2.bfllvip.com", detail.playlist)
        self.assertEqual(sorted(seen), ["/voddetail/4242.html", "/vodplay/4242-1-1.html"])

    def test_no_line_with_a_stream_is_still_refused(self):
        page = "".join(f'<a href="/vodplay/4242-{sid}-1.html">1</a>' for sid in range(1, 6))
        players = {str(sid): "hongguo_play_empty.html" for sid in range(1, 6)}
        seen = []
        with self.assertRaisesRegex(hongguo.UnsafeURL, "stream not found"):
            self._fetch_lines(page, players, seen=seen)
        # Line 1 with the detail page, then at most LINE_TRIES more lines.
        self.assertEqual(len(seen), 2 + hongguo.LINE_TRIES)
        self.assertNotIn("/vodplay/4242-5-1.html", seen)

    def test_site_busy_on_a_later_line_is_not_hidden(self):
        def fake_get(path: str) -> str:
            if path.startswith("/voddetail/"):
                return load("hongguo_detail_lines.html")
            if "-2-" in path:
                raise hongguo.SiteBusy("紅果短劇")
            return load("hongguo_play_empty.html")

        with patch.object(hongguo, "_get", side_effect=fake_get):
            with self.assertRaises(hongguo.SiteBusy):
                hongguo.fetch_video("4242")

    def test_detail_lines_ignore_canonical_and_json_ld(self):
        html = ('<link rel="canonical" href="https://www.hongguoapp.cn/vodplay/7-1-1.html" />'
                '<script>{"contentUrl": "/vodplay/7-1-1.html"}</script>'
                '<li data-href="/vodplay/7-3-1.html"></li><a href="/vodplay/7-2-2.html">2</a>'
                '<a href="/vodplay/7-2-1.html">1</a><a href="/vodplay/8-2-9.html">other</a>')
        self.assertEqual(hongguo._detail_lines(html, "7"), {"2": ["1", "2"], "3": ["1"]})
        # A page with no such links still falls back to any mention of the video.
        self.assertEqual(hongguo._detail_lines('<script>"/vodplay/7-1-4.html"</script>', "7"), {"1": ["4"]})

    def test_pages_from_tips(self):
        html = '<ul class="hl-page-wrap"><li class="hl-page-tips"><a>1 / 907</a></li></ul>'
        self.assertEqual(hongguo._pages_from_html(html), 907)

    def test_search_uses_suggest_json(self):
        payload = {
            "code": 1,
            "total": 2,
            "list": [
                {"id": 15297, "name": "宴律，你的白月光回国了", "pic": "/upload/vod/a.png"},
                {"id": 1, "name": "other", "pic": "https://img.picbf.com/b.jpg"},
            ],
        }
        with patch.object(hongguo, "_get_json", return_value=payload):
            listing = hongguo.search("宴律")
        self.assertEqual([c.id for c in listing.items], ["15297", "1"])
        self.assertEqual(listing.title, "宴律")


    def test_search_simplifies_query_and_preserves_original_title(self):
        from urllib.parse import quote
        with patch.object(hongguo, "_get_json", return_value={"total": 1, "list": [{"id": 1, "name": "Neutral"}]}) as get:
            result = hongguo.search("總裁")
        get.assert_called_once_with(f"/index.php/ajax/suggest?mid=1&wd={quote('总裁')}&limit=1000")
        self.assertEqual(result.title, "總裁")

    def test_search_pages_are_cut_from_one_answer(self):
        # The site answers every page= with the same first results, so pages are made here.
        payload = {"total": 100, "list": [{"id": i, "name": f"Neutral {i}"} for i in range(1, 101)]}
        with patch.object(hongguo, "_get_json", return_value=payload) as get:
            first = hongguo.search("總裁")
            second = hongguo.search("總裁", page=2)
            last = hongguo.search("總裁", page=3)
            past = hongguo.search("總裁", page=4)
        get.assert_called_once()
        self.assertEqual([c.id for c in first.items], [str(i) for i in range(1, 49)])
        self.assertEqual([c.id for c in second.items], [str(i) for i in range(49, 97)])
        self.assertEqual([c.id for c in last.items], ["97", "98", "99", "100"])
        self.assertEqual([(r.pages, r.has_next) for r in (first, second, last)], [(3, True), (3, True), (3, False)])
        self.assertEqual((past.items, past.has_next), ([], False))

    def test_list_orders_follow_the_sites_own_links(self):
        with patch.object(hongguo, "_get", return_value="") as get:
            hongguo.browse("all", sort="hits")
            hongguo.browse("gudian", page=2, sort="score")
            hongguo.browse("class", slug="甜宠", page=3, sort="time")
            hongguo.browse("all", page=2, sort="nonsense")
        self.assertEqual([c.args[0] for c in get.call_args_list], [
            "/vodshow/51--hits---------.html",
            "/vodshow/51--score-%E5%8F%A4%E8%A3%85-----2---.html",
            "/vodshow/51--time-%E7%94%9C%E5%AE%A0-----3---.html",
            "/vodshow/51--------2---.html",
        ])
        self.assertEqual([o.id for o in hongguo.sorts("all")], ["time", "hits", "score"])
        self.assertEqual(hongguo.sorts("featured"), [])

    def test_empty_search_is_asked_again_next_time(self):
        with patch.object(hongguo, "_get_json", return_value={"total": 0, "list": []}) as get:
            hongguo.search("ABC-123")
            hongguo.search("ABC-123")
        self.assertEqual(get.call_count, 2)

    def test_empty_simplified_search_retries_original(self):
        from urllib.parse import parse_qs, urlparse
        for empty in ({"total": 0, "list": []}, {"total": 10, "list": []}):
            hongguo._search_kept.clear()
            with patch.object(hongguo, "_get_json", side_effect=[empty, {"total": 1, "list": [{"id": 1}]}]) as get:
                self.assertEqual(len(hongguo.search("總裁").items), 1)
            self.assertEqual([parse_qs(urlparse(c.args[0]).query)["wd"][0] for c in get.call_args_list], ["总裁", "總裁"])

    def test_covers_follow_the_hosts_the_site_publishes(self):
        from urllib.parse import parse_qs, urlparse
        from backend import security
        with patch.object(security.socket, "getaddrinfo", return_value=[(2, 1, 6, "", ("8.8.8.8", 443))]), \
             patch.object(security, "_public_hosts", {}):
            def upstream(raw):
                proxied = hongguo._cover(raw)
                return parse_qs(urlparse(proxied).query)["u"][0] if proxied else ""
            # Relative uploads live on the site itself, not on img.picbf.com.
            self.assertEqual(upstream("/upload/vod/20260819-1/a.jpg"), hongguo.ORIGIN + "/upload/vod/20260819-1/a.jpg")
            for url in ("https://img.picbf.com/upload/vod/a.jpg", "https://p.bfvp26.com/upload/vod/a.jpg",
                        "https://img.bfzypic.com/upload/vod/a.jpg", "https://pub2.bfzy.tv/upload/vod/a.jpg",
                        "https://hongniuzyimage.com/cover/a.jpg", "https://image.tmdb.org/t/p/w600/a.jpg"):
                with self.subTest(url=url):
                    self.assertEqual(upstream(url), url)
            for url in ("https://evil.test/a.jpg", "https://bfvp26.com.evil.test/a.jpg",
                        "/template/conch/asset/img/load.gif", "http://img.picbf.com/a.jpg"):
                with self.subTest(url=url):
                    self.assertEqual(upstream(url), "")
        self.assertTrue(hongguo.is_cover_host("p.bfvp26.com"))
        self.assertFalse(hongguo.is_cover_host("notbfvp26.com"))

    def test_unchanged_keyword_sends_one_request(self):
        for query in ("总裁", "ABC-123"):
            with patch.object(hongguo, "_get_json", return_value={"total": 0, "list": []}) as get:
                hongguo.search(query)
            get.assert_called_once()


if __name__ == "__main__":
    unittest.main()
