"""指定ページから画像URLを集める。"""
import copy
import re
import threading
import time
import zlib
from html import unescape
from bisect import bisect_left
from urllib.parse import quote, unquote, urldefrag, urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import requests
from bs4 import BeautifulSoup
from bs4.element import NavigableString, Tag

UA = "face-checker/1.0 (personal use)"
IMG_EXT = re.compile(r"\.(jpe?g|png|webp|avif|bmp|gif)$", re.I)
NOT_PAGE = re.compile(r"\.(pdf|zip|mp4|mov|mp3|docx?|xlsx?|pptx?|css|js|xml|svg|ico)$", re.I)
CSS_URL = re.compile(r"url\(\s*['\"]?([^'\")]+)")
LOC = re.compile(r"<(image:)?loc>\s*(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?\s*</", re.S)
TRACKING = re.compile(r"(?<=[?&])(?:utm_\w+|fbclid|gclid)=[^&]*&?")
MAX_BYTES = 20_000_000
MAX_PAGES = 10_000
FASTEST = 0.033       # 1サーバーへの最短間隔（毎秒約30回）
START_CONN, MAX_CONN = 6, 16   # 1サーバーへの同時接続数（最初 / 最大）


class Stopped(Exception):
    pass


class Fetcher:
    """複数スレッドから使う取得係。サーバーごとに間隔を空け、混雑時は待つ。"""

    def __init__(self, stop, interval=0.08):
        self.s = requests.Session()
        self.s.headers["User-Agent"] = UA
        adapter = requests.adapters.HTTPAdapter(pool_connections=64, pool_maxsize=64)
        self.s.mount("http://", adapter)
        self.s.mount("https://", adapter)
        self.stop = stop
        self.interval = interval
        self.intervals, self.next_at = {}, {}
        self.busy, self.limits = {}, {}   # サーバー -> 接続中の数 / 同時接続の上限
        self.speed = {}        # サーバー -> 応答時間の記録
        self.fixed = set()     # 速度を上げてはいけないサーバー（混雑の応答や robots.txt の指定があった）
        self.lock = threading.Lock()
        self.robots, self.robots_lock = {}, threading.Lock()

    def for_site(self, stop):
        """接続とアクセス間隔の管理は共有し、中止の合図だけを別にした取得係。"""
        view = copy.copy(self)
        view.stop = stop
        return view

    def _enter(self, net):
        """アクセスしてよくなるまで待つ。間隔と、同時接続数の両方を守る。"""
        while True:
            with self.lock:
                now = time.monotonic()
                wait = self.next_at.get(net, 0) - now
                if wait <= 0:
                    if self.busy.get(net, 0) < self.limits.get(net, START_CONN):
                        self.next_at[net] = now + self.intervals.get(net, self.interval)
                        self.busy[net] = self.busy.get(net, 0) + 1
                        break
                    wait = 0.03
            if self.stop.wait(min(wait, 1)):
                raise Stopped

    def _leave(self, net):
        with self.lock:
            self.busy[net] -= 1

    def _adjust(self, net, seconds):
        """応答が安定して速ければ速度を上げ、遅くなってきたら（混雑の兆候）下げる。"""
        with self.lock:
            if net in self.fixed:
                return
            rec = self.speed.setdefault(net, {"recent": [], "best": None})
            rec["recent"].append(seconds)
            if len(rec["recent"]) < 6:
                return
            typical = sorted(rec["recent"])[3]
            rec["recent"] = []
            rec["best"] = typical if rec["best"] is None else min(rec["best"], typical)
            gap = self.intervals.get(net, self.interval)
            conn = self.limits.get(net, START_CONN)
            if typical > rec["best"] * 1.8 + 0.05:
                self.intervals[net] = min(0.5, gap * 1.25)
                self.limits[net] = max(2, conn // 2)
            else:
                self.intervals[net] = max(FASTEST, gap * 0.8)
                self.limits[net] = min(MAX_CONN, conn + 1)

    def _slow_down(self, net, retry_after):
        """429/503 を受けたら、そのサーバーへのアクセスを休み、以後の間隔も広げる。"""
        pause = min(int(retry_after), 60) if retry_after.isdigit() else 5
        with self.lock:
            self.fixed.add(net)
            self.limits[net] = 3
            self.intervals[net] = min(2.0, max(0.25, self.intervals.get(net, self.interval) * 2))
            self.next_at[net] = max(self.next_at.get(net, 0), time.monotonic() + pause)

    def get(self, url, page=False):
        """(本文, Content-Type, 最終URL, 文字コード)"""
        net = urlsplit(url).netloc
        for attempt in range(3):
            self._enter(net)
            try:
                result = self._request(url, net, page, attempt)
            except requests.Timeout:
                self._adjust(net, 20)
                raise
            finally:
                self._leave(net)
            if result:
                return result

    def _request(self, url, net, page, attempt):
        with self.s.get(url, timeout=(10, 20), stream=True) as r:
            if r.status_code in (429, 503) and attempt < 2:
                self._slow_down(net, r.headers.get("Retry-After", ""))
                return None
            r.raise_for_status()
            self._adjust(net, r.elapsed.total_seconds())
            ctype = r.headers.get("Content-Type", "").lower()
            enc = r.encoding if "charset" in ctype else None
            if page and "html" not in ctype and not ctype.startswith("image/"):
                return b"", ctype, r.url, enc
            buf = bytearray()
            for chunk in r.iter_content(65536):
                if self.stop.is_set():
                    raise Stopped
                buf += chunk
                if len(buf) > MAX_BYTES:
                    raise ValueError("ファイルが大きすぎます")
            return bytes(buf), ctype, r.url, enc

    def rules(self, url):
        p = urlsplit(url)
        root = f"{p.scheme}://{p.netloc}"
        with self.robots_lock:
            if root not in self.robots:
                rp = RobotFileParser()
                try:
                    r = self.s.get(root + "/robots.txt", timeout=10)
                    rp.parse(r.text.splitlines() if r.ok else [])
                except requests.RequestException:
                    rp.parse([])
                self.robots[root] = rp
                delay = rp.crawl_delay(UA)
                if delay:
                    with self.lock:
                        self.fixed.add(p.netloc)
                        self.intervals[p.netloc] = max(self.interval, min(float(delay), 10))
            return self.robots[root]

    def allowed(self, url):
        """リンクを自動でたどるときは robots.txt に従う。"""
        return self.rules(url).can_fetch(UA, url)

    def sitemap(self, url):
        """サイトマップに載っている (ページURL, 画像URL) を集める。"""
        p = urlsplit(url)
        root = f"{p.scheme}://{p.netloc}"
        todo = list(self.rules(url).site_maps() or []) or [root + "/sitemap.xml"]
        done, pages, imgs = set(), [], []
        while todo and len(done) < 300 and len(pages) < MAX_PAGES:
            u = todo.pop(0)
            if u in done or urlsplit(u).scheme not in ("http", "https"):
                continue
            done.add(u)
            try:
                xml = self.get(u)[0]
                if xml[:2] == b"\x1f\x8b":
                    xml = zlib.decompressobj(31).decompress(xml, 100_000_000)
            except (requests.RequestException, ValueError, zlib.error):
                continue
            text = xml.decode("utf-8", "replace")
            nested = "<sitemapindex" in text
            for kind, loc in LOC.findall(text):
                loc = unescape(loc.strip())
                (imgs if kind else todo if nested else pages).append(loc)
        return pages, imgs


def _largest(srcset):
    best, size = None, -1.0
    for m in re.finditer(r"(\S*[^\s,])(?:\s+([\d.]+)[wx])?\s*(?:,|$)", srcset):
        n = float(m[2] or 1)
        if n > size:
            best, size = m[1], n
    return best


class Locator:
    """画像の近くにある文章やidから、その位置へ飛ぶURLの末尾（#...）を作る。"""
    SKIP = {"script", "style", "noscript", "template", "title", "head", "option", "textarea", "svg"}

    def __init__(self, soup):
        self.order, self.nth = {}, {}
        self.text_at, self.texts, self.id_at, self.ids = [], [], [], []
        for i, el in enumerate(soup.descendants):
            if isinstance(el, Tag):
                self.order[id(el)] = i
                if el.name == "img":
                    self.nth[id(el)] = len(self.nth) + 1
                if el.get("id"):
                    self.id_at.append(i)
                    self.ids.append(el["id"])
            elif type(el) is NavigableString and el.parent.name not in self.SKIP:
                t = " ".join(el.split())
                if t:
                    self.text_at.append(i)
                    self.texts.append(t)
        self.full = " ".join(self.texts).lower()

    @staticmethod
    def _short(t):
        if len(t) <= 80:
            return t
        cut = max(t.rfind(c, 0, 80) for c in "。、 ")
        return t[:cut] if cut > 5 else ""

    def _near_text(self, at):
        """ページ内に1回しか出てこない、いちばん近い文章。"""
        k = bisect_left(self.text_at, at)
        near = sorted(range(max(0, k - 8), min(len(self.texts), k + 8)),
                      key=lambda j: abs(self.text_at[j] - at))
        for j in near:
            t = self._short(self.texts[j])
            if len(t) >= 2 and self.full.count(t.lower()) == 1:
                return t
        return ""

    def find(self, el):
        at = self.order[id(el)]
        k = bisect_left(self.id_at, at + 1) - 1  # 画像自身か、直前にあるid
        frag = quote(self.ids[k], safe="") if k >= 0 else ""
        text = self._near_text(at)
        if text:
            # 文章が見つからなければ、ブラウザは前半のidの位置へ飛ぶ
            frag += ":~:text=" + quote(text, safe="").replace("-", "%2D")
        return {"frag": "#" + frag if frag else "", "nth": self.nth.get(id(el)), "of": len(self.nth)}


GOOD = re.compile(r"album|galler|photo|event|report|activit|news|blog|member|staff|profile|写真|フォト|アルバム|ギャラリー"
                  r"|イベント|活動|報告|レポート|様子|行事|大会|メンバー|スタッフ|紹介", re.I)
PAGER = re.compile(r"^\W*(次|前|続き|もっと見る|関連|next|prev|older|newer|more|related|\d{1,3}\W*$)", re.I)
BAD = re.compile(r"login|signin|signup|register|contact|privacy|terms|policy|cart|sitemap|search|share"
                 r"|ログイン|会員登録|問い合わせ|問合せ|プライバシー|規約|個人情報|カート|検索", re.I)
RELATED_PER_PAGE = 20


def _grams(text):
    t = re.sub(r"\W+", "", text.lower())
    return {t[i:i + 3] for i in range(len(t) - 2)}


def _relatedness(a, url, base, topic):
    """リンク先が今のページとどのくらい関連していそうかの点数。2点以上を「関連あり」とする。"""
    text = " ".join([a.get_text(" ", strip=True), a.get("title") or ""]
                    + [i.get("alt") or "" for i in a.find_all("img")]).strip()
    p, q = urlsplit(url), urlsplit(base)
    where = unquote(p.path + "?" + p.query)
    if BAD.search(where) or BAD.search(text):
        return 0
    score = 0
    rel = a.get("rel") or []
    if "next" in rel or "prev" in rel or PAGER.search(text):
        score += 3
    folder = q.path.rsplit("/", 1)[0]
    if folder and p.path.startswith(folder + "/"):
        score += 2          # 同じフォルダ（同じイベントやアルバム）
    if p.path == q.path and p.query != q.query:
        score += 2          # 同じ一覧の別ページ
    if GOOD.search(where) or GOOD.search(text):
        score += 2
    score += min(3, len(_grams(text) & topic))   # ページの題名と言葉が重なる
    if a.find_parent(["nav", "header", "footer"]):
        score -= 2          # 全ページ共通のメニュー
    return score


def parse(html, base, enc=None):
    """HTML -> ({画像URL: ページ内の位置}, リンク一覧, 関連していそうなリンク（関連が強い順）)"""
    soup = BeautifulSoup(html, "lxml", from_encoding=enc)
    b = soup.find("base", href=True)
    if b:
        base = urljoin(base, b["href"])
    imgs, links, scores = {}, {}, {}
    page = base
    topic = _grams(" ".join(t.get_text(" ") for t in soup.find_all(["title", "h1"])))
    where = Locator(soup)

    def add(dst, u, el=None):
        if not u or u.strip().startswith("data:") or u.split("?")[0].lower().endswith(".svg"):
            return
        try:
            u = urldefrag(urljoin(base, u.strip()))[0]
            ok = urlsplit(u).scheme in ("http", "https")
        except ValueError:
            return
        if ok:
            if u not in dst:
                dst[u] = where.find(el) if el is not None else None

    for t in soup.find_all(["img", "source"]):
        # srcset があれば最大サイズだけを使い、同じ写真の重複取得を避ける
        srcset = t.get("srcset") or t.get("data-srcset")
        big = _largest(srcset) if srcset and not srcset.lstrip().startswith("data:") else None
        if big:
            add(imgs, big, t if t.name == "img" else t.find_next("img") or t)
        elif t.name == "img":
            for a in ("data-original", "data-lazy-src", "data-src", "src"):
                if t.get(a) and not t[a].startswith("data:"):
                    add(imgs, t[a], t)
                    break
    for t in soup.find_all("meta", content=True):
        if (t.get("property") or t.get("name")) in ("og:image", "twitter:image"):
            add(imgs, t["content"])
    for t in soup.find_all("video", poster=True):
        add(imgs, t["poster"], t)
    for t in soup.find_all(style=True):
        for u in CSS_URL.findall(t["style"]):
            add(imgs, u, t)
    for t in soup.find_all("a", href=True):
        path = t["href"].split("?")[0].split("#")[0]
        if IMG_EXT.search(path):
            add(imgs, t["href"], t.find("img") or t)
        elif not NOT_PAGE.search(path):
            one = {}
            add(one, t["href"])
            for u in one:
                links[u] = None
                scores[u] = max(scores.get(u, 0), _relatedness(t, u, page, topic))
    for t in soup.find_all(["iframe", "frame"], src=True):
        add(links, t["src"])
    related = sorted((u for u in scores if scores[u] >= 2), key=lambda u: -scores[u])
    return imgs, list(links), related[:RELATED_PER_PAGE]


def host(url):
    return urlsplit(url).netloc.lower().removeprefix("www.")


def page_key(url):
    """http/https や www の有無、末尾の / だけが違うURLを同じページとみなす。"""
    p = urlsplit(clean(url))
    return host(url) + (p.path.rstrip("/") or "/") + ("?" + p.query if p.query else "")


def clean(url):
    """広告計測用のパラメータを取り除く。"""
    return TRACKING.sub("", urldefrag(url)[0]).rstrip("?&")


def in_site(url, hosts):
    """同じサイトか（指定ドメインのサブドメインも含める）。"""
    try:
        h = host(url)
    except ValueError:
        return False
    return url.startswith(("http://", "https://")) and any(h == x or h.endswith("." + x) for x in hosts)
