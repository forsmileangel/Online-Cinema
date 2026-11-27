"""Hongguo short-drama adapter (hongguoapp.cn). No eval of remote JS."""

from __future__ import annotations

import json
import re
import threading
import time
from concurrent.futures import as_completed
from urllib.parse import quote, urlparse

from bs4 import BeautifulSoup

from .. import http_client, pools, trials, zh
from ..hls_proxy import dlna_media_url, proxied_media
from ..models import Card, Episode, Listing, PickChip, PickGroup, SortOption, Tag, VideoDetail
from ..security import (
    SiteBusy,
    UnsafeURL,
    assert_https_url,
    assert_image_url,
    final_url_still_allowed,
    forget_media_host,
    remember_media_host,
    safe_search_query,
    safe_slug,
    safe_video_id,
)

ORIGIN = "https://www.hongguoapp.cn"
HOSTS = {"hongguoapp.cn", "www.hongguoapp.cn"}
# Cover hosts the site publishes; keep in sync with settings.IMAGE_HOSTS.
COVER_ROOTS = ("hongguoapp.cn", "picbf.com", "bfvp26.com", "bfzypic.com", "bfzy.tv",
               "hongniuzyimage.com", "image.tmdb.org", "wangwangzyimg.com")
DETAIL_RE = re.compile(r"/voddetail/(\d+)\.html")
# /vodplay/{id}-{line}-{episode}.html: some videos play only on a later line (sid).
PLAY_RE = re.compile(r"/vodplay/(\d+)-(\d+)-(\d+)\.html")
# Player pages asked for on lines other than 1 (which is fetched alongside the detail
# page) when a line's player names no stream.
LINE_TRIES = 2
TYPE_ID = "51"
CLASSES = {
    "gudian": ("古装", "古裝"),
    "dushi": ("都市", "都市"),
    "jiating": ("家庭", "家庭"),
    "xiju": ("喜剧", "喜劇"),
    "juqing": ("剧情", "劇情"),
    "qihuan": ("奇幻", "奇幻"),
    "qingchun": ("青春偶像", "青春偶像"),
    "dongzuo": ("动作", "動作"),
    "lishi": ("历史", "歷史"),
    "wangju": ("网剧", "網劇"),
    "zhanzheng": ("战争", "戰爭"),
    "fanzui": ("犯罪", "犯罪"),
    "jingdian": ("经典", "經典"),
    "xiangcun": ("乡村", "鄉村"),
    "qingjing": ("情景", "情景"),
    "shangzhan": ("商战", "商戰"),
    "qita": ("其他", "其他"),
}


def _get(path: str) -> str:
    path = path if path.startswith("/") else "/" + path
    url = ORIGIN + path
    try:
        return http_client.fetch_html_hosts(
            url, HOSTS, impersonate="chrome131", referer=ORIGIN + "/", timeout=25
        )
    except SiteBusy:
        raise
    except UnsafeURL as e:
        if "blocked" in str(e).lower():
            raise SiteBusy("紅果短劇") from e
        raise
    except Exception as e:
        low = str(e).lower()
        if "403" in low or "429" in low or "503" in low:
            raise SiteBusy("紅果短劇") from e
        raise


def is_cover_host(host: str) -> bool:
    return any(host == root or host.endswith("." + root) for root in COVER_ROOTS)


def _cover(url: str) -> str:
    u = (url or "").strip()
    if u.startswith("//"):
        u = "https:" + u
    if u.startswith("/"):
        # Relative /upload/ covers are served by the site itself; img.picbf.com
        # only has the ones the site publishes with an absolute picbf URL.
        u = ORIGIN + u
    if not u.startswith("https://"):
        return ""
    if "placeholder" in u or "load.gif" in u or "qrserver" in u:
        return ""
    if "?" in u and "picbf.com" in u:
        u = u.split("?", 1)[0]
    try:
        assert_image_url(u)
    except UnsafeURL:
        host = (urlparse(u).hostname or "").lower()
        if not is_cover_host(host):
            return ""
    return "/api/img?u=" + quote(u, safe="")


def _hls(url: str) -> str:
    u = (url or "").strip().replace("\\/", "/")
    if not u.startswith("https://"):
        return ""
    try:
        return proxied_media(u)
    except UnsafeURL:
        return _learned_hls(u) if trials.on("hongguo_hosts") else ""


def _learned_hls(u: str) -> str:
    """Trial: a playlist on a host the fixed list lacks, named by the site's own player page."""
    host = ""
    try:
        parsed = urlparse(u)
        if not parsed.path.lower().endswith(".m3u8"):
            raise UnsafeURL("not a playlist")
        assert_https_url(u, {(parsed.hostname or "").lower()})  # Still https, the default port and a public address.
        host = (parsed.hostname or "").lower()
        remember_media_host(host, source="hongguo")
        proxied = proxied_media(u)
        # Accept the host only if what its playlist names can be fetched too; otherwise the
        # video would open and then fail to play, which is worse than the earlier answer.
        dlna_media_url(proxied, time.monotonic() + 12, validate=True)
    except Exception:
        forget_media_host(host)
        trials.count("hongguo_hosts", fell_back=True)
        return ""
    trials.count("hongguo_hosts")
    return proxied


def _card_from_anchor(a, seen: set[str]) -> Card | None:
    href = a.get("href") or ""
    m = DETAIL_RE.search(href)
    if not m:
        return None
    try:
        vid = safe_video_id(m.group(1))
    except UnsafeURL:
        return None
    if vid in seen:
        return None
    title = (a.get("title") or a.get_text(" ", strip=True) or vid).strip()
    img = a.select_one("img")
    src = ""
    if img:
        src = img.get("data-original") or img.get("data-src") or img.get("src") or ""
    if not src:
        src = a.get("data-original") or ""
    parent = a.parent
    rem = ""
    box = parent if parent else a
    rem_el = box.select_one(".hg-episode, .remarks, .hl-pic-text")
    if rem_el:
        rem = rem_el.get_text(" ", strip=True)
    seen.add(vid)
    return Card(id=vid, title=title[:500], cover=_cover(src), duration=rem or None, source="hongguo")


def parse_cards(html: str) -> list[Card]:
    soup = BeautifulSoup(html or "", "html.parser")
    items: list[Card] = []
    seen: set[str] = set()
    nodes = soup.select("a.hg-card[href*='/voddetail/']")
    if not nodes:
        nodes = soup.select("a.hl-item-thumb[href*='/voddetail/']")
    if not nodes:
        nodes = soup.select("a[href*='/voddetail/']")
    for a in nodes:
        card = _card_from_anchor(a, seen)
        if card:
            items.append(card)
        if len(items) >= 48:
            break
    return items


def _pages_from_html(html: str) -> int | None:
    soup = BeautifulSoup(html or "", "html.parser")
    tip = soup.select_one(".hl-page-tips")
    if tip:
        m = re.search(r"(\d+)\s*/\s*(\d+)", tip.get_text(" ", strip=True))
        if m:
            last = int(m.group(2))
            if 1 <= last <= 2000:
                return last
    nums = [int(n) for n in re.findall(r"-----(\d+)---\.html", html or "")]
    nums = [n for n in nums if 1 <= n <= 2000]
    return max(nums) if nums else None


def _player_data(html: str) -> dict:
    i = (html or "").find("var player_aaaa")
    if i < 0:
        return {}
    j = html.find("{", i)
    if j < 0:
        return {}
    try:
        data, _ = json.JSONDecoder().raw_decode(html[j:])
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _play_url(data: dict) -> str:
    raw = (data.get("url") or "").replace("\\/", "/").strip()
    try:
        enc = int(data.get("encrypt") or 0)
    except (TypeError, ValueError):
        enc = 0
    if enc == 1 and raw:
        import base64

        try:
            raw = base64.b64decode(raw).decode("utf-8", "replace").strip()
        except Exception:
            return ""
    if enc >= 2:
        return ""
    return raw if raw.startswith("https://") else ""


def _safe_ep(raw: str | None) -> str | None:
    if not raw:
        return None
    s = str(raw).strip()
    if not re.fullmatch(r"[1-9]\d{0,3}", s):
        raise UnsafeURL("invalid episode")
    return s


# The list pages' own 按最新 / 按最热 / 按评分 links (Apple CMS by=).
ORDERS = {"time": "最新", "hits": "最熱", "score": "評分"}


def _vodshow(cls: str, page: int, by: str = "") -> str:
    # Apple CMS: /vodshow/{type}-{area}-{by}-{class}-{lang}-{letter}-{actor}-{director}-{page}-...
    page = max(1, min(int(page), 1000))
    fields = [TYPE_ID, "", by, quote(cls), "", "", "", "", str(page) if page > 1 else "", "", "", ""]
    return f"/vodshow/{'-'.join(fields)}.html"


def _show_path(kind: str, page: int, by: str = "") -> str:
    return _vodshow(CLASSES[kind][0] if kind in CLASSES else "", page, by)


def sorts(kind: str, slug: str | None = None) -> list[SortOption]:
    if kind == "featured":
        return []
    return [SortOption(id=key, label=label) for key, label in ORDERS.items()]


def home_bundle() -> tuple[list[tuple[str, str, list[Card]]], list[PickGroup]]:
    html = _get("/")
    rows: list[tuple[str, str, list[Card]]] = []
    hot = parse_cards(html)
    if hot:
        rows.append(("featured", "熱門短劇", hot[:24]))
    extra = [
        ("gudian", "古裝", "gudian"),
        ("dushi", "都市", "dushi"),
        ("jiating", "家庭", "jiating"),
        ("xiju", "喜劇", "xiju"),
        ("qihuan", "奇幻", "qihuan"),
        ("all", "全部短劇", "all"),
    ]

    def one(item: tuple[str, str, str]) -> tuple[str, str, list[Card]]:
        kind, title, key = item
        page = _get(_show_path(key if key != "all" else "all", 1))
        return kind, title, parse_cards(page)[:24]

    got: dict[str, tuple[str, str, list[Card]]] = {}
    futs = {pools.io.submit(one, item): item[0] for item in extra}
    for fut in as_completed(futs):
        kind = futs[fut]
        try:
            got[kind] = fut.result()
        except Exception:
            continue
    for kind, title, _key in extra:
        if kind in got and got[kind][2]:
            rows.append(got[kind])
    picks = [
        PickGroup(
            title="分類",
            items=[PickChip(name="全部短劇", kind="all", slug="")]
            + [PickChip(name=tw, kind=key, slug="") for key, (_cn, tw) in CLASSES.items()],
        )
    ]
    return rows, picks


def home_rows() -> list[tuple[str, str, list[Card]]]:
    return home_bundle()[0]


def _listing_from(html: str, page: int, title: str) -> Listing:
    items = parse_cards(html)
    pages = _pages_from_html(html)
    if pages:
        has_next = page < pages
    else:
        has_next = len(items) >= 24
    return Listing(
        items=items[:48],
        page=page,
        has_next=has_next and page < 1000,
        title=title,
        pages=pages if pages and pages > 1 else None,
    )


def browse(kind: str, slug: str | None = None, page: int = 1, sort: str = "") -> Listing:
    page = max(1, min(int(page), 1000))
    kind = (kind or "").strip().lower()
    by = sort if sort in ORDERS else ""
    title = "全部短劇"
    path_kind = "all"
    if kind in ("featured", "hot"):
        path_kind = "all"
        title = "熱門短劇" if kind == "featured" else "全部短劇"
    elif kind in CLASSES:
        path_kind = kind
        title = CLASSES[kind][1]
    elif kind in ("all", "type", "51"):
        path_kind = "all"
        title = "全部短劇"
    elif kind == "class" and slug:
        slug = safe_slug(slug)
        match = next((k for k, v in CLASSES.items() if v[0] == slug or v[1] == slug), None)
        if match:
            path_kind = match
            title = CLASSES[match][1]
        else:
            return _listing_from(_get(_vodshow(slug, page, by)), page, slug)
    else:
        raise UnsafeURL("unknown category")
    html = _get(_show_path(path_kind, page, by))
    return _listing_from(html, page, title)


def _get_json(path: str) -> dict:
    path = path if path.startswith("/") else "/" + path
    url = ORIGIN + path
    headers = http_client._headers(ORIGIN + "/")
    headers["Accept"] = "application/json,text/javascript,*/*"
    headers["X-Requested-With"] = "XMLHttpRequest"
    try:
        r = http_client.media_session("chrome131").get(url, headers=headers, timeout=20, allow_redirects=True)
        final_url_still_allowed(str(r.url), HOSTS)
        if r.status_code == 403:
            raise SiteBusy("紅果短劇")
        r.raise_for_status()
        data = r.json()
    except SiteBusy:
        raise
    except Exception as e:
        low = str(e).lower()
        if "403" in low or "429" in low:
            raise SiteBusy("紅果短劇") from e
        raise UnsafeURL("search failed") from e
    return data if isinstance(data, dict) else {}


SEARCH_PAGE = 48
# The suggest API ignores page= and always answers with its first `limit` results, so one
# request with a large limit is cut into pages here (and the site's search pages sit
# behind a Cloudflare challenge).
SEARCH_LIMIT = 1000
SEARCH_TTL = 600
_search_lock = threading.Lock()
_search_kept: dict[str, tuple[float, list[Card]]] = {}


def _suggest(wd: str) -> list[Card]:
    data = _get_json(f"/index.php/ajax/suggest?mid=1&wd={quote(wd)}&limit={SEARCH_LIMIT}")
    docs = data.get("list") if isinstance(data, dict) else None
    items: list[Card] = []
    seen: set[str] = set()
    for d in docs or []:
        if not isinstance(d, dict):
            continue
        raw_id = str(d.get("id") or "")
        try:
            vid = safe_video_id(raw_id)
        except UnsafeURL:
            continue
        if vid in seen:
            continue
        seen.add(vid)
        title = str(d.get("name") or vid)[:500]
        items.append(Card(id=vid, title=title, cover=_cover(str(d.get("pic") or "")), source="hongguo"))
    return items


def _search_all(q: str) -> list[Card]:
    now = time.monotonic()
    with _search_lock:
        kept = _search_kept.get(q)
        if kept and kept[0] > now:
            return kept[1]
    simplified = zh.to_simplified(q)
    items = _suggest(simplified)
    if not items and simplified != q:
        items = _suggest(q)
    if items:
        with _search_lock:
            for key in [key for key, (until, _) in _search_kept.items() if until <= now]:
                del _search_kept[key]
            while len(_search_kept) >= 50:
                del _search_kept[next(iter(_search_kept))]
            _search_kept[q] = (now + SEARCH_TTL, items)
    return items


def search(query: str, page: int = 1) -> Listing:
    q = safe_search_query(query)
    found = _search_all(q)
    pages = max(1, (len(found) + SEARCH_PAGE - 1) // SEARCH_PAGE)
    page = max(1, int(page))
    items = found[(page - 1) * SEARCH_PAGE:page * SEARCH_PAGE]
    return Listing(items=items, page=page, has_next=page < pages, title=q, pages=pages if pages > 1 else None)


def _lines_from(text: str, video_id: str) -> dict[str, list[str]]:
    found: dict[str, list[str]] = {}
    seen: set[tuple[str, str]] = set()
    for vid, sid, nid in PLAY_RE.findall(text or ""):
        if vid != video_id or (sid, nid) in seen:
            continue
        if sid not in found and len(found) >= 20:
            continue
        seen.add((sid, nid))
        found.setdefault(sid, []).append(nid)
        if len(seen) >= 4000:
            break
    # Sorted before the 200-episode cut, so a page listing late episodes first keeps episode 1.
    return {sid: sorted(nids, key=int)[:200] for sid, nids in sorted(found.items(), key=lambda kv: int(kv[0]))}


def _detail_lines(html: str, video_id: str) -> dict[str, list[str]]:
    """Episodes per play line, in ascending line order, from the page's own links.

    Only links and data-href entries count: the canonical <link> and the JSON-LD name
    line 1 even on videos whose page lists no line 1 at all.
    """
    soup = BeautifulSoup(html or "", "html.parser")
    refs = [el.get("href") or "" for el in soup.find_all("a", href=True)]
    refs += [el.get("data-href") or "" for el in soup.find_all(attrs={"data-href": True})]
    return _lines_from("\n".join(refs), video_id) or _lines_from(html, video_id)


def _line_order(lines: dict[str, list[str]], want: str) -> list[str]:
    """Lines to try: those listing the wanted episode, in ascending line order."""
    having = [sid for sid, nids in lines.items() if want in nids]
    return having or list(lines) or ["1"]


def _pick_line(video_id: str, want: str, order: list[str], first_sid: str, first) -> tuple[str, str]:
    """The first line in `order` whose player names a stream, with its player page.

    `first` is line `first_sid`'s player page, already asked for; every other line costs
    one request, at most LINE_TRIES of them. When no line names a stream the first page
    fetched is kept, so the answer is the same as before lines were tried.
    """
    tried: list[tuple[str, str]] = []
    error: Exception | None = None
    others = 0
    for sid in order:
        if sid != first_sid:
            if others >= LINE_TRIES:
                break
            others += 1
        try:
            html = first.result() if sid == first_sid else _get(f"/vodplay/{video_id}-{sid}-{want}.html")
        except SiteBusy:
            raise
        except Exception as e:
            error = error or e
            continue
        if _play_url(_player_data(html)):
            return sid, html
        tried.append((sid, html))
    if tried:
        return tried[0]
    if error:
        raise error
    raise UnsafeURL("stream not found")


# The line a video last played on, so changing episode stays on the same line (lines
# can carry different cuts). Kept in memory only: after a restart the line is picked again.
LINE_TTL = 6 * 3600
LINE_KEEP = 500
_line_lock = threading.Lock()
_line_kept: dict[str, tuple[float, str]] = {}


def _kept_line(video_id: str) -> str | None:
    with _line_lock:
        kept = _line_kept.get(video_id)
        if kept and kept[0] > time.monotonic():
            return kept[1]
        _line_kept.pop(video_id, None)
        return None


def _keep_line(video_id: str, sid: str) -> None:
    now = time.monotonic()
    with _line_lock:
        _line_kept.pop(video_id, None)  # Re-inserted last: the oldest use goes first.
        for key in [key for key, (until, _) in _line_kept.items() if until <= now]:
            del _line_kept[key]
        while len(_line_kept) >= LINE_KEEP:
            del _line_kept[next(iter(_line_kept))]
        _line_kept[video_id] = (now + LINE_TTL, sid)


def _forget_line(video_id: str) -> None:
    with _line_lock:
        _line_kept.pop(video_id, None)


def _tags_from_class(raw: str) -> list[Tag]:
    out: list[Tag] = []
    seen: set[str] = set()
    for part in str(raw or "").split(","):
        name = part.strip()
        if not name:
            continue
        try:
            slug = safe_slug(name)
        except UnsafeURL:
            continue
        if slug in seen:
            continue
        seen.add(slug)
        out.append(Tag(name=name[:80], slug=slug, kind="class"))
        if len(out) >= 12:
            break
    return out


def fetch_video(video_id: str, ep: str | None = None) -> VideoDetail:
    video_id = safe_video_id(video_id)
    want = _safe_ep(ep) or "1"
    detail_html = ""
    play_html = ""
    kept = _kept_line(video_id)
    # The line this video played on before, else line 1 (where most videos play): its
    # player page is asked for alongside the detail page.
    first_sid = kept or "1"
    f_detail = pools.io.submit(_get, f"/voddetail/{video_id}.html")
    f_play = pools.io.submit(_get, f"/vodplay/{video_id}-{first_sid}-{want}.html")
    try:
        detail_html = f_detail.result()
    except Exception:
        detail_html = ""
    lines = _detail_lines(detail_html, video_id)
    if kept and lines and kept not in lines:
        _forget_line(video_id)  # The page no longer lists that line.
        kept = None
    # A kept line is the only one tried: an episode it lacks fails rather than playing
    # the same number from a line that may carry a different cut.
    order = [kept] if kept else _line_order(lines, want)
    if first_sid not in order:
        f_play.cancel()
    sid, play_html = _pick_line(video_id, want, order, first_sid, f_play)
    if not detail_html:
        lines = _detail_lines(play_html, video_id)
    data = _player_data(play_html)
    src = _play_url(data)
    nxt = (data.get("url_next") or "").replace("\\/", "/").strip()
    if nxt and not nxt.startswith("https://"):
        nxt = ""
    ep_ids = list(lines.get(sid, []))
    if want not in ep_ids:
        ep_ids = sorted(set(ep_ids + [want]), key=lambda x: int(x) if x.isdigit() else 0)
    if not ep_ids:
        ep_ids = [want]
    srcs: dict[str, str] = {}
    if src:
        srcs[want] = src
    try:
        nxt_id = str(int(want) + 1)
    except ValueError:
        nxt_id = ""
    if nxt and nxt_id:
        srcs[nxt_id] = nxt
    episodes = [
        Episode(id=eid, title=f"第{eid}集", playlist=_hls(srcs.get(eid, "")))
        for eid in ep_ids
    ]
    master = _hls(srcs.get(want) or src)
    if not master:
        master = next((e.playlist for e in episodes if e.playlist), "")
    if not master:
        raise UnsafeURL("stream not found")
    if src:
        _keep_line(video_id, sid)
    vod = data.get("vod_data") if isinstance(data.get("vod_data"), dict) else {}
    soup = BeautifulSoup(detail_html or play_html, "html.parser")
    title_el = soup.select_one("h2.hl-dc-title, h1, .hg-title")
    title = str(vod.get("vod_name") or "").strip() or (title_el.get_text(" ", strip=True) if title_el else "") or video_id
    desc_el = soup.select_one(".hl-content-text, .sketch, .hl-full-items, .hg-desc")
    desc = desc_el.get_text(" ", strip=True) if desc_el else None
    cover = ""
    img = soup.select_one(".hl-dc-pic img, .hl-item-thumb, img.hl-lazy")
    if img:
        cover = _cover(img.get("data-original") or img.get("src") or "")
    if not cover:
        og = soup.find("meta", attrs={"property": "og:image"})
        cover = _cover(og.get("content") if og else "")
    related = [c for c in parse_cards(detail_html or play_html) if c.id != video_id][:12]
    return VideoDetail(
        id=video_id,
        source="hongguo",
        title=title[:500],
        cover=cover,
        description=(desc[:2000] if desc else None),
        genres=_tags_from_class(str(vod.get("vod_class") or "")),
        playlist=master,
        episodes=episodes,
        related=related,
    )


def proxied_cover(video_id: str) -> str:
    return ""
