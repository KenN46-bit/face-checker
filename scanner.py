"""ページの巡回・画像の取得・顔の照合を並列に行う。"""
import hashlib
import os
import queue
import threading
from collections import deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

import collect
import faces

# SFace の公式しきい値は 0.363。その上に「高」の帯を設ける。
POSSIBLE, STRONG = 0.363, 0.50
PAGE_WORKERS, IMAGE_WORKERS = 4, 10
MAX_SITES = 8          # 同時に調べるサイト数。超えた分は空きを待つ
MAX_IMAGES = 50_000     # サイトごと
MAX_RELATED = 300       # 「入力したページだけ」のとき、関連リンクで広げるページ数（サイトごと）
SHOWN_PAGES, SHOWN_ERRORS = 10, 200


class Engines:
    """照合エンジンはスレッド間で共有できないので、CPUの数だけ用意して貸し出す。"""

    def __init__(self):
        n = max(1, min(8, os.cpu_count() or 1))
        faces.cv2.setNumThreads(1)  # 画像単位で並列化するため、1枚の中では並列化しない
        self.pool = queue.Queue()
        for _ in range(n):
            self.pool.put(faces.FaceEngine())

    def analyze(self, data):
        """読めない画像は None、それ以外は顔の一覧。"""
        e = self.pool.get()
        try:
            img = faces.decode(data)
            return None if img is None else e.analyze(img)
        finally:
            self.pool.put(e)


class Scan:
    """1サイト分の巡回。処理の枠・上限・結果はサイトごとに独立している。"""

    def __init__(self, name, engines, fetch, refs, urls, uploads, whole, related):
        self.follow_related = related
        self.name = name
        self.engines, self.refs, self.urls, self.uploads = engines, refs, urls, uploads
        self.whole, self.fetch, self.stop = whole, fetch, fetch.stop
        self.lock = threading.Lock()       # 表示用データの保護
        self.status, self.now = "waiting", ""   # waiting / running / done / stopped
        self.pages = self.images = self.faces = self.unreadable = self.error_count = 0
        self.hits, self.errors, self.thumbs = [], [], []
        self.pageq, self.imgq = deque(), deque()
        self.pageq1, self.imgq1 = deque(), deque()   # 関連リンク用の優先レーン
        self.started, self.rushed = set(), set()     # 取得を始めたページ / 優先レーンに入れたページ
        self.stale = 0                     # 優先レーンに移したため通常レーンでは飛ばす件数
        self.related, self.followed, self.via = {}, set(), {}
        self.hosts = {collect.host(u) for u in urls}
        self.queued = {collect.page_key(u) for u in urls}
        self.bodies, self.origins, self.capped = set(), set(), set()
        self.img_groups = {}               # 画像URL -> グループ
        self.groups = {}                   # 画像の中身のハッシュ -> グループ
        self.claimed, self.claim_lock = set(), threading.Lock()

    def snapshot(self):
        with self.lock:
            return {
                "name": self.name, "status": self.status, "now": self.now,
                "pages": self.pages, "images": self.images, "faces": self.faces,
                "unreadable": self.unreadable, "waiting": [len(self.pageq1) + len(self.pageq) - self.stale, len(self.imgq1) + len(self.imgq)],
                "related": len(self.rushed),
                "hits": [{**h, "pages": [{"url": u, "via": self.via.get(u), **(w or {})} for u, w in list(h["pages"].items())[:SHOWN_PAGES]], "total": len(h["pages"])}
                         for h in self.hits],
                "errors": self.errors, "error_count": self.error_count}

    # ---- 作業スレッドで動く部分 ----
    def _page(self, url, given):
        if not given and not self.fetch.allowed(url):
            return None
        body, ctype, final, enc = self.fetch.get(url, page=True)
        parsed = collect.parse(body, final, enc) if "html" in ctype else None
        return body, ctype, final, parsed

    def _image(self, url, data=None):
        if data is None:
            data, ctype, *_ = self.fetch.get(url)
            if "svg" in ctype:
                return None
        digest = hashlib.sha256(data).digest()
        with self.claim_lock:
            if digest in self.claimed:
                return digest, False, None, None
            self.claimed.add(digest)
        found = self.engines.analyze(data)
        best = None
        for vec, crop, width in found or []:
            score = max(float(vec @ r) for r in self.refs)
            if score >= POSSIBLE and (best is None or score > best[0]):
                best = (score, crop, width)
        # 一致しなかった顔（他人）は件数以外を残さない
        if best:
            best = (best[0], faces.thumbnail(best[1]), best[2])
        return digest, True, None if found is None else len(found), best

    # ---- まとめ役のスレッドだけが動かす部分 ----
    def _error(self, url, why):
        self.error_count += 1
        if len(self.errors) < SHOWN_ERRORS:
            self.errors.append({"url": url, "why": why})

    def _add_image(self, src, page, where=None):
        g = self.img_groups.get(src)
        if g is None:
            if len(self.img_groups) >= MAX_IMAGES:
                self._cap("images", f"画像が{MAX_IMAGES:,}枚に達したため、残りは調べていません")
                return
            g = self.img_groups[src] = {"pages": {}, "into": None}
            (self.imgq1 if page in self.via else self.imgq).append(src)
        while g["into"]:
            g = g["into"]
        if g["pages"].get(page) is None:
            g["pages"][page] = where
        if g.get("strong"):
            self._follow(g, page)

    def _follow(self, g, page):
        """よく似た顔が載っていたページから、関連していそうなリンクを優先して調べる。"""
        # 全ページ共通の画像（サイドバーなど）で際限なく広がらないよう、1画像につき5ページまで
        if not self.follow_related or page in self.followed or g.get("follows", 0) >= 5:
            return
        self.followed.add(page)
        g["follows"] = g.get("follows", 0) + 1
        for url in self.related.get(page, []):
            url = collect.clean(url)
            key = collect.page_key(url)
            if key in self.started or key in self.rushed or not collect.in_site(url, self.hosts):
                continue
            if not self.whole and len(self.rushed) >= MAX_RELATED:
                self._cap("related", f"関連ページが{MAX_RELATED}件に達したため、残りは調べていません")
                return
            if key in self.queued:
                self.stale += 1
            self.queued.add(key)
            self.rushed.add(key)
            self.via[url] = page
            self.pageq1.append(("page", url, False))

    def _next_page(self):
        while self.pageq1 or self.pageq:
            kind, url, given = item = (self.pageq1 or self.pageq).popleft()
            if kind == "page":
                key = collect.page_key(url)
                if key in self.started:
                    if key in self.rushed:
                        self.stale -= 1
                    continue
                self.started.add(key)
            return item
        return None

    def _cap(self, key, why):
        if key not in self.capped:
            self.capped.add(key)
            self._error("", why)

    def _add_page(self, url):
        url = collect.clean(url)
        if len(url) > 1000 or not collect.in_site(url, self.hosts):
            return
        key = collect.page_key(url)
        if key in self.queued:
            return
        if len(self.queued) >= collect.MAX_PAGES:
            self._cap("pages", f"ページが{collect.MAX_PAGES:,}件に達したため、残りは調べていません")
            return
        self.queued.add(key)
        self.pageq.append(("page", url, False))

    def _page_done(self, url, given, result):
        if result is None:
            return
        body, ctype, final, parsed = result
        if given:
            self.hosts.add(collect.host(final))
            self.queued.add(collect.page_key(final))
            self.started.add(collect.page_key(final))
        elif not collect.in_site(final, self.hosts):
            return
        if url in self.via:
            self.via[final] = self.via[url]
        if ctype.startswith("image/"):
            self._add_image(final, url)
            return
        if parsed is None:
            if given:
                self._error(url, "Webページでも画像でもありません")
            return
        self.pages += 1
        if self.whole and given:
            origin = final.split("/", 3)[:3]
            if tuple(origin) not in self.origins:
                self.origins.add(tuple(origin))
                self.pageq.append(("sitemap", final, False))
        digest = hashlib.sha256(body).digest()
        if digest in self.bodies:
            return  # URL違いの同一ページ
        self.bodies.add(digest)
        imgs, links, self.related[final] = parsed
        if given and not imgs:
            self._error(url, "画像が見つかりません（ログインが必要、または後から画像を読み込むページの可能性）")
        for src, where in imgs.items():
            self._add_image(src, final, where)
        if self.whole:
            for link in links:
                self._add_page(link)

    def _image_done(self, src, result):
        if result is None:
            return
        digest, fresh, count, best = result
        mine = self.img_groups[src]
        g = self.groups.setdefault(digest, mine)
        if g is not mine:  # 別URLだが中身が同じ画像 -> 掲載ページをまとめる
            for page, where in mine["pages"].items():
                if g["pages"].get(page) is None:
                    g["pages"][page] = where
                if g.get("strong"):
                    self._follow(g, page)
            mine["into"], mine["pages"] = g, {}
        if not fresh:
            return
        if count is None:
            self.unreadable += 1
            return
        self.images += 1
        self.faces += count
        if best:
            score, thumb, width = best
            self.thumbs.append(thumb)
            self.hits.append({
                "id": len(self.thumbs) - 1, "score": round(score, 3), "small": width < 40,
                "level": "strong" if score >= STRONG else "possible", "image": src, "pages": g["pages"]})
            if score >= STRONG:
                g["strong"] = True
                for page in list(g["pages"]):
                    self._follow(g, page)

    @property
    def active(self):
        return self.status in ("waiting", "running")

    def cancel(self):
        with self.lock:
            if self.active:
                self.stop.set()
                if self.status == "waiting":
                    self.status = "stopped"

    def run(self):
        with self.lock:
            if self.stop.is_set():
                return
            self.status = "running"
        page_pool = ThreadPoolExecutor(PAGE_WORKERS)
        image_pool = ThreadPoolExecutor(IMAGE_WORKERS)
        try:
            self._loop(page_pool, image_pool)
        except Exception as e:
            import traceback
            traceback.print_exc()
            with self.lock:
                self._error("", f"途中で停止しました: {e}")
        finally:
            page_pool.shutdown(wait=False, cancel_futures=True)
            image_pool.shutdown(wait=False, cancel_futures=True)
            with self.lock:
                self.status, self.now = "stopped" if self.stop.is_set() else "done", ""
                # 結果の表示に要らないものは手放す（結果を残し続けてもメモリを使い過ぎないように）
                self.uploads = []
                for x in (self.pageq, self.pageq1, self.imgq, self.imgq1, self.queued, self.started,
                          self.bodies, self.related, self.img_groups, self.groups):
                    x.clear()
                self.stale = 0

    def _loop(self, page_pool, image_pool):
        uploads = {}
        with self.lock:
            for i, (name, data) in enumerate(self.uploads):
                key = f"{name}（手元の画像{i + 1}）"
                uploads[key] = data
                self._add_image(key, "手元の画像")
            self.pageq.extend(("page", u, True) for u in self.urls)
        jobs, busy = {}, {"page": 0, "image": 0}
        while not self.stop.is_set():
            with self.lock:
                # 画像が溜まっている間は、新しいページを読みに行かない
                while busy["page"] < PAGE_WORKERS and len(self.imgq1 if self.pageq1 else self.imgq) < 300:
                    item = self._next_page()
                    if item is None:
                        break
                    kind, url, given = item
                    self.now = url
                    fut = page_pool.submit(self._page, url, given) if kind == "page" else \
                        page_pool.submit(self.fetch.sitemap, url)
                    jobs[fut] = (kind, url, given)
                    busy["page"] += 1
                while (self.imgq1 or self.imgq) and busy["image"] < IMAGE_WORKERS:
                    src = (self.imgq1 or self.imgq).popleft()
                    self.now = src
                    jobs[image_pool.submit(self._image, src, uploads.pop(src, None))] = ("image", src, False)
                    busy["image"] += 1
            if not jobs:
                return
            done, _ = wait(jobs, timeout=0.5, return_when=FIRST_COMPLETED)
            with self.lock:
                for fut in done:
                    kind, url, given = jobs.pop(fut)
                    busy["image" if kind == "image" else "page"] -= 1
                    try:
                        result = fut.result()
                    except collect.Stopped:
                        continue
                    except Exception as e:
                        if kind == "image":
                            self.unreadable += 1
                        else:
                            self._error(url, reason(e))
                        continue
                    if kind == "image":
                        self._image_done(url, result)
                    elif kind == "page":
                        self._page_done(url, given, result)
                    else:
                        pages, imgs = result
                        for u in pages:
                            self._add_page(u)
                        for u in imgs:
                            if u.startswith(("http://", "https://")):
                                self._add_image(u, url)


def group_sites(urls):
    """URLをサイトごとにまとめる。example.com と blog.example.com は同じサイト。"""
    groups = []
    for u in urls:
        mine = [u]
        rest = []
        for g in groups:
            same = any(collect.in_site(a, {collect.host(u)}) or collect.in_site(u, {collect.host(a)}) for a in g)
            if same:
                mine = g + mine
            else:
                rest.append(g)
        groups = rest + [mine]
    groups.sort(key=lambda g: min(urls.index(u) for u in g))
    return groups


class Board:
    """調査中と調査済みのサイトをまとめて持つ。検索中でもサイトを追加・中止できる。"""

    def __init__(self, engines):
        self.engines = engines
        self.fetch = collect.Fetcher(threading.Event())
        self.pool = ThreadPoolExecutor(MAX_SITES)
        self.lock = threading.Lock()
        self.scans, self.next_id = {}, 1      # 番号 -> Scan（追加順）

    def _covered(self, url, whole):
        """調査中のサイトに含まれていて、改めて調べる必要がないURLか。"""
        return any(s.active and (s.whole and collect.in_site(url, set(s.hosts)) or not whole and url in s.urls)
                   for s in self.scans.values())

    def add(self, refs, urls, uploads, whole, related=True):
        """追加した件数と、すでに調査中のため省いたURLを返す。"""
        with self.lock:
            skipped = [u for u in urls if self._covered(u, whole)]
            new = [("手元の画像", [], uploads)] if uploads else []
            for g in group_sites([u for u in urls if u not in skipped]):
                new.append((min((collect.host(u) for u in g), key=len), g, []))
            for name, group, files in new:
                scan = Scan(name, self.engines, self.fetch.for_site(threading.Event()), refs, group, files,
                            whole and bool(group), related and bool(group))
                self.scans[self.next_id] = scan
                self.next_id += 1
                self.pool.submit(scan.run)
            return len(new), skipped

    def stop(self, sid=None):
        """指定したサイト（省略時はすべて）を中止する。"""
        with self.lock:
            for s in ([self.scans[sid]] if sid in self.scans else [] if sid else self.scans.values()):
                s.cancel()

    def clear(self):
        """終わったサイトの結果を消す。調査中のものは残す。"""
        with self.lock:
            self.scans = {i: s for i, s in self.scans.items() if s.active}

    def snapshot(self):
        with self.lock:
            sites = [{"id": i, **s.snapshot()} for i, s in self.scans.items()]
        return {"running": any(s["status"] in ("waiting", "running") for s in sites), "sites": sites}


def reason(e):
    r = getattr(e, "response", None)
    if r is not None:
        return {401: "ログインが必要です", 403: "サイトにアクセスを拒否されました",
                404: "ページが見つかりません", 429: "アクセス制限中です。時間をおいてください",
                }.get(r.status_code, f"サイトのエラー ({r.status_code})")
    return str(e) if type(e) is ValueError else "接続できませんでした"
