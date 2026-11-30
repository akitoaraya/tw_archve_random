#!/usr/bin/env python3
"""Internet Archive の CDX API から Twitter のメディア URL を集めて data/*.json に書く。

GitHub Actions から週1回動かす前提。標準ライブラリのみ。
Archive に負荷をかけないよう、問い合わせは1本ずつ、間を空けて送る。

  python3 tools/collect.py [--minutes 100] [--kinds photo,gif,video]

data/photo.json  items: [timestamp, "media/ 以降の保存された URL"]
data/gif.json    items: [timestamp, "tweet_video の ID"]
data/video.json  items: [timestamp, "video.twimg.com/ 以降のパス（.m3u8 か .mp4）"]
"""
import argparse, base64, json, os, random, re, sys, time
import urllib.error, urllib.parse, urllib.request

UA = "tw-archive-random-collector/1.0 (GitHub Actions; weekly)"
CDX = "https://web.archive.org/cdx/search/cdx"
DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "data")
CDX_GAP = 4          # CDX への問い合わせの間隔（秒）
CDX_TIMEOUT = 90
MAX_FAILS_IN_A_ROW = 8   # 続けてこれだけ失敗したら、その回の収集をやめる
TW_GAP = 0.3         # video.twimg.com への確認の間隔（秒）

KINDS = {
    #          CDX の prefix                                   今回読むページ数 1ページから取る数 保持する最大数
    "photo": {"prefixes": ["pbs.twimg.com/media/"], "pages": 400, "take": 200, "cap": 60000, "share": 45},
    "gif":   {"prefixes": ["video.twimg.com/tweet_video/"], "pages": 400, "take": 150, "cap": 40000, "share": 10},
    "video": {"prefixes": ["video.twimg.com/ext_tw_video/", "video.twimg.com/amplify_video/"],
              "pages": 500, "take": 200, "cap": 25000, "share": 45},
}

# 2026-11-29 に聞いたページ数（pageSize=1）。ページ数を聞けなかったときの最後の手段
KNOWN_PAGES = {"pbs.twimg.com/media/": 13557721, "video.twimg.com/tweet_video/": 3145,
               "video.twimg.com/ext_tw_video/": 123509, "video.twimg.com/amplify_video/": 69491}

PHOTO_RE = re.compile(r"^media/([A-Za-z0-9_-]{15})(\.(jpe?g|png|webp)(:[a-z]+)?|\?(.*&)?format=(jpe?g|png|webp)(&.*)?)$", re.I)
GIF_RE = re.compile(r"^tweet_video/([A-Za-z0-9_-]{15})\.mp4$")
VID_RE = re.compile(r"^(ext_tw_video|amplify_video)/(\d{15,20})/(?:p[ur]/)?(vid|pl)/(?:avc1/)?(?:(\d+)x(\d+)/)?[A-Za-z0-9_-]+\.(mp4|m3u8)$")

log = lambda *a: print(*a, flush=True)


def get(url, timeout=CDX_TIMEOUT, headers=None, maxbytes=None):
    h = {"User-Agent": UA}
    h.update(headers or {})
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=timeout) as r:
            return r.status, (r.read(maxbytes) if maxbytes else r.read())
    except urllib.error.HTTPError as e:
        return e.code, b""
    except urllib.error.URLError as e:      # 接続できない・途中で切れた など（理由も残す）
        return f"URLError({str(e.reason)[:60]})", b""
    except Exception as e:                  # タイムアウト など
        return type(e).__name__, b""


def snowflake_ms(n):
    return (n >> 22) + 1288834974657


def key_ms(key):
    """メディアキー（15文字）の先頭8バイトは snowflake。"""
    try:
        return snowflake_ms(int.from_bytes(base64.urlsafe_b64decode(key + "=")[:8], "big"))
    except Exception:
        return None


def clean(u):
    """http → https、:80 などのポートを外し、ホスト部を取り除いたパスを返す。"""
    m = re.match(r"^https?://([^/:]+)(?::\d+)?/(.*)$", u)
    return (m.group(1).lower(), m.group(2)) if m else (None, None)


class Cdx:
    def __init__(self, deadline):
        self.deadline = deadline
        self.fails = 0
        self.stop = None      # これが入ったら、その回の収集をやめる（理由）
        self.stats = {"ok": 0, "fail": 0, "sec": 0.0}

    def num_pages(self, prefix, fallback=0):
        """ページ数。聞けなかったときは前回の値（data/*.json に残す）を使う。"""
        for i in range(5):
            q = urllib.parse.urlencode({"url": prefix, "matchType": "prefix", "showNumPages": "true", "pageSize": 1})
            s, b = get(f"{CDX}?{q}", timeout=120)
            if s == 200:
                try:
                    return int(b.decode().strip())
                except ValueError:
                    pass
            log(f"    numPages {prefix}: status={s}")
            time.sleep(20 * (i + 1))
        return fallback

    def page(self, prefix, n):
        q = urllib.parse.urlencode({"url": prefix, "matchType": "prefix", "fl": "timestamp,original,statuscode,mimetype",
                                    "page": n, "pageSize": 1})
        t0 = time.time()
        s, b = get(f"{CDX}?{q}")
        if isinstance(s, str) and s.startswith("URLError"):
            # 接続が切れたとき：少し待って同じページを一度だけ取り直す
            log(f"    page {n}: {s}, retrying once")
            time.sleep(10)
            s, b = get(f"{CDX}?{q}")
        dt = time.time() - t0
        self.stats["sec"] += dt
        if s == 200 and b:
            self.stats["ok"] += 1
            self.fails = 0
            return [ln.split(" ") for ln in b.decode("utf-8", "replace").splitlines()]
        self.stats["fail"] += 1
        self.fails += 1
        log(f"    page {n}: status={s} after {dt:.0f}s")
        # 安全装置：「回数が多すぎる」と言われたら、その回はすぐやめる。失敗が続くときも早めに切り上げる
        if s == 429:
            self.stop = "429 Too Many Requests"
            return None
        if self.fails >= MAX_FAILS_IN_A_ROW:
            self.stop = f"{self.fails} failures in a row"
            return None
        if s in (503, 502, 504) or self.fails >= 3:
            wait = min(300, 30 * self.fails)     # 混んでいる・制限に当たったときは長めに待つ
            log(f"    backing off {wait}s")
            time.sleep(wait)
        return None


def usable(row):
    """200 か、前と同じ中身の保存記録（warc/revisit, statuscode が '-'）。"""
    return len(row) >= 4 and (row[2] == "200" or (row[2] == "-" and row[3] == "warc/revisit"))


def from_photo_page(rows, take):
    by_id = {}
    for r in rows:
        if not usable(r):
            continue
        host, path = clean(r[1])
        if host != "pbs.twimg.com":
            continue
        m = PHOTO_RE.match(path)
        if not m:
            continue
        # 同じ ID は1つだけ。200 の記録を優先する
        if m.group(1) not in by_id or (r[2] == "200" and by_id[m.group(1)][2] != "200"):
            by_id[m.group(1)] = (r[0], path, r[2])
    picks = random.sample(list(by_id.values()), min(take, len(by_id)))
    return [[ts, path] for ts, path, _ in picks], len(by_id)


def from_gif_page(rows, take):
    by_id = {}
    for r in rows:
        if not usable(r):
            continue
        host, path = clean(r[1])
        m = GIF_RE.match(path.split("?")[0]) if host == "video.twimg.com" else None
        if m and (m.group(1) not in by_id or r[2] == "200"):
            by_id[m.group(1)] = r[0]
    picks = random.sample(list(by_id.items()), min(take, len(by_id)))
    return [[ts, gid] for gid, ts in picks], len(by_id)


def check_video(path):
    """video.twimg.com の本物が再生できるかを確かめる（Archive ではなく Twitter の配信元）。"""
    url = "https://video.twimg.com/" + path
    if path.endswith(".mp4"):
        s, _ = get(url, timeout=20, headers={"Range": "bytes=0-1023"}, maxbytes=1024)
        return s in (200, 206)
    s, b = get(url, timeout=20)
    txt = b.decode("utf-8", "replace") if s == 200 else ""
    if "#EXTM3U" not in txt:
        return False
    refs = [l for l in txt.splitlines() if l and not l.startswith("#")]
    m = re.search(r'#EXT-X-MAP:URI="([^"]+)"', txt)
    first = refs[0] if refs else (m.group(1) if m else None)
    if not first:
        return False
    nxt = urllib.parse.urljoin(url, first)
    if nxt.split("?")[0].endswith(".m3u8"):          # マスター → 画質ごとのリスト
        time.sleep(TW_GAP)
        s, b = get(nxt, timeout=20)
        txt = b.decode("utf-8", "replace") if s == 200 else ""
        refs = [l for l in txt.splitlines() if l and not l.startswith("#")]
        m = re.search(r'#EXT-X-MAP:URI="([^"]+)"', txt)
        first = (m.group(1) if m else None) or (refs[0] if refs else None)
        if not first:
            return False
        nxt = urllib.parse.urljoin(nxt, first)
    time.sleep(TW_GAP)
    s, _ = get(nxt, timeout=20, headers={"Range": "bytes=0-1023"}, maxbytes=1024)
    return s in (200, 206)


def from_video_page(rows, take, vstats):
    vids = {}
    for r in rows:
        if not usable(r):
            continue
        host, path = clean(r[1])
        if host != "video.twimg.com":
            continue
        path = path.split("?")[0]
        m = VID_RE.match(path)
        if not m:
            continue
        v = vids.setdefault(m.group(2), {"master": None, "variants": [], "mp4": []})
        area = int(m.group(4) or 0) * int(m.group(5) or 0)
        if m.group(6) == "m3u8":
            if m.group(4) is None:
                v["master"] = (r[0], path)
            else:
                v["variants"].append((area, r[0], path))
        else:
            v["mp4"].append((area, r[0], path))
    ids = list(vids)
    random.shuffle(ids)
    out = []
    for vid in ids:
        if len(out) >= take:
            break
        v = vids[vid]
        # マスター再生リスト → 画質ごとの再生リスト（720p 程度まで）→ mp4 の順に試す
        tries = []
        if v["master"]:
            tries.append(v["master"])
        tries += [(ts, p) for _, ts, p in sorted(v["variants"], key=lambda x: (x[0] > 1280 * 720, -x[0]))][:1]
        tries += [(ts, p) for _, ts, p in sorted(v["mp4"], key=lambda x: (x[0] > 1280 * 720, -x[0]))][:1]
        for ts, p in tries[:2]:
            time.sleep(TW_GAP)
            ok = check_video(p)
            vstats["ok" if ok else "ng"] += 1
            if ok:
                out.append([ts, p])
                break
    return out, len(vids)


def load_doc(kind):
    try:
        with open(os.path.join(DATA, f"{kind}.json")) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def load(kind):
    return load_doc(kind).get("items", [])


def item_key(kind, it):
    if kind == "photo":
        m = PHOTO_RE.match(it[1])
        return m.group(1) if m else it[1]
    if kind == "video":
        return VID_RE.match(it[1]).group(2) if VID_RE.match(it[1]) else it[1]
    return it[1]


def item_year(kind, it):
    if kind == "video":
        ms = snowflake_ms(int(VID_RE.match(it[1]).group(2))) if VID_RE.match(it[1]) else None
    else:
        ms = key_ms(item_key(kind, it))
    return time.gmtime(ms / 1000).tm_year if ms else 0


def merge(kind, old, new, cap):
    """前回の一覧の順番はそのままにして、新しいものを後ろに足す。
    順番を毎回並べ替えないのは、コミットの差分を小さくしてリポジトリが大きくなりすぎないようにするため
    （サイトは一覧から無作為に選ぶので、並び順は関係ない）。"""
    seen, items = set(), []
    for it in old:                          # NSFW の点数もそのまま引き継ぐ
        k = item_key(kind, it)
        if k not in seen:
            seen.add(k)
            items.append(it)
    n_old = len(items)
    for it in new:
        k = item_key(kind, it)
        if k not in seen:
            seen.add(k)
            items.append(it)
    if len(items) > cap:
        # 上限を超えた分は、前回までの分から無作為に減らす（新しい分は残す）。毎回少しずつ入れ替わる
        drop = set(random.sample(range(n_old), min(n_old, len(items) - cap)))
        items = [it for i, it in enumerate(items) if i not in drop]
    return items


def save(kind, items, extra):
    os.makedirs(DATA, exist_ok=True)
    years = {}
    for it in items:
        y = item_year(kind, it)
        years[y] = years.get(y, 0) + 1
    doc = {"v": 1, "kind": kind, "updated": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
           "count": len(items), "years": dict(sorted(years.items())), **extra, "items": items}
    tmp = os.path.join(DATA, f"{kind}.json.tmp")
    with open(tmp, "w") as f:
        json.dump(doc, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, os.path.join(DATA, f"{kind}.json"))
    log(f"  saved {kind}: {len(items)} items, years {doc['years']}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--minutes", type=float, default=100, help="全体の時間の上限")
    ap.add_argument("--kinds", default="photo,gif,video")
    ap.add_argument("--pages", type=int, default=0, help="種類ごとのページ数（0 = 既定値）")
    a = ap.parse_args()
    kinds = [k for k in a.kinds.split(",") if k in KINDS]
    deadline = time.time() + a.minutes * 60
    cdx = Cdx(deadline)

    plan = {}
    for kind in kinds:
        cfg = KINDS[kind]
        known = {**KNOWN_PAGES, **load_doc(kind).get("numPages", {})}
        sizes = [(p, cdx.num_pages(p, known.get(p, 0))) for p in cfg["prefixes"]]
        log(f"{kind}: pages {sizes}")
        time.sleep(CDX_GAP)
        sizes = [(p, n) for p, n in sizes if n > 0]
        if sizes:
            plan[kind] = {"sizes": sizes, "left": a.pages or cfg["pages"], "new": [], "read": 0, "found": 0}

    vstats = {"ok": 0, "ng": 0}
    # 毎回、種類を "share" の割合で選ぶ（写真 45・GIF 10・動画 45）。
    # GIF は1ページから多く取れて数が増えすぎるので、読むページを少なめにする
    while plan and time.time() < deadline and not cdx.stop and any(p["left"] > 0 for p in plan.values()):
        live = [k for k, p in plan.items() if p["left"] > 0]
        for kind in random.choices(live, weights=[KINDS[k]["share"] for k in live]):
            p = plan[kind]
            p["left"] -= 1
            total = sum(n for _, n in p["sizes"])
            r = random.randrange(total)
            for prefix, n in p["sizes"]:          # ページ数に比例して prefix を選ぶ
                if r < n:
                    break
                r -= n
            rows = cdx.page(prefix, r)
            time.sleep(CDX_GAP)
            if rows is None:
                continue
            take = KINDS[kind]["take"]
            if kind == "photo":
                got, n_found = from_photo_page(rows, take)
            elif kind == "gif":
                got, n_found = from_gif_page(rows, take)
            else:
                got, n_found = from_video_page(rows, take, vstats)
            p["new"] += got
            p["read"] += 1
            p["found"] += n_found
            log(f"  {kind} {prefix} page {r}: rows {len(rows)}, distinct {n_found}, kept {len(got)}  (total new {len(p['new'])})")

    if cdx.stop:
        log(f"STOPPED EARLY: {cdx.stop} (what was collected so far is saved)")
    log(f"cdx: {cdx.stats}, video check: {vstats}")
    for kind, p in plan.items():
        if not p["new"]:
            log(f"  {kind}: nothing new, file left as is")
            continue
        items = merge(kind, load(kind), p["new"], KINDS[kind]["cap"])
        save(kind, items, {"numPages": dict(p["sizes"]), "lastRun": {"pagesRead": p["read"], "new": len(p["new"])}})


if __name__ == "__main__":
    sys.exit(main())
