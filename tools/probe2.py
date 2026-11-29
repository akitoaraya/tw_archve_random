#!/usr/bin/env python3
"""m3u8 再生リストと GIF の warc/revisit が使えるかを調べる。標準ライブラリのみ。"""
import random, re, time, urllib.request, urllib.error, urllib.parse

UA = "tw-archive-random-probe/0.2"
CDX = "https://web.archive.org/cdx/search/cdx"
ORIGIN = "https://example.github.io"

def req(url, headers=None, maxbytes=None, timeout=40):
    h = {"User-Agent": UA, "Origin": ORIGIN}; h.update(headers or {})
    t0 = time.time()
    try:
        r = urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=timeout)
        b = r.read(maxbytes) if maxbytes else r.read()
        return r.status, b, r.headers.get("Content-Type"), r.headers.get("Access-Control-Allow-Origin"), round(time.time()-t0, 2)
    except urllib.error.HTTPError as e:
        return e.code, b"", None, e.headers.get("Access-Control-Allow-Origin"), round(time.time()-t0, 2)
    except Exception as e:
        return None, repr(e)[:80].encode(), None, None, round(time.time()-t0, 2)

def cdx_page(prefix, n, tries=4):
    for _ in range(tries):
        p = random.randrange(n)
        q = urllib.parse.urlencode({"url": prefix, "matchType": "prefix", "fl": "timestamp,original,statuscode,mimetype", "page": p, "pageSize": 1})
        s, b, *_ , t = req(f"{CDX}?{q}", timeout=90)
        print(f"  cdx {prefix} page={p} status={s} t={t} bytes={len(b)}", flush=True)
        if s == 200 and b: return b.decode("utf-8", "replace").splitlines()
        time.sleep(5)
    return []

def fix(u): return re.sub(r"^https?://([^/:]+)(:\d+)?", r"https://\1", u).split("?")[0]

def test_m3u8(prefix, n):
    print(f"== {prefix}", flush=True)
    for _ in range(3):
        lines = cdx_page(prefix, n)
        pls = {}
        for ln in lines:
            pr = ln.split(" ")
            if len(pr) < 3 or not pr[1].split("?")[0].endswith(".m3u8"): continue
            u = fix(pr[1]); vid = re.search(r"_video/(\d+)/", u)
            if vid: pls.setdefault(vid.group(1), {}).setdefault(u, (pr[0], pr[2]))
        print(f"  videos with m3u8: {len(pls)}; master-like: {sum(1 for v in pls.values() for u in v if not re.search(r'/\d+x\d+/', u))}", flush=True)
        ok_o = ok_a = 0
        for vid, urls in list(pls.items())[:5]:
            ms = [u for u in urls if not re.search(r"/\d+x\d+/", u)]
            u = (ms or sorted(urls))[0]; ts, sc = urls[u]
            date = time.strftime("%Y-%m-%d", time.gmtime(((int(vid) >> 22) + 1288834974657) / 1000))
            for label, url in (("orig", u), ("arch", f"https://web.archive.org/web/{ts}id_/{u}")):
                time.sleep(1)
                s, b, ct, acao, t = req(url)
                txt = b.decode("utf-8", "replace")
                seg = None
                if s == 200 and "#EXTM3U" in txt:
                    ref = [l for l in txt.splitlines() if l and not l.startswith("#")]
                    m = re.search(r'URI="([^"]+)"', txt)
                    first = ref[0] if ref else (m.group(1) if m else None)
                    if first:
                        base = "https://video.twimg.com" if label == "orig" else f"https://web.archive.org/web/{ts}id_/https://video.twimg.com"
                        su = urllib.parse.urljoin(base + urllib.parse.urlparse(u).path, first) if not first.startswith("/") else base + first
                        s2, b2, ct2, acao2, t2 = req(su, headers={"Range": "bytes=0-1023"}, maxbytes=1024)
                        seg = (first[:70], s2, ct2, acao2, t2)
                good = bool(seg and seg[1] in (200, 206))
                if label == "orig": ok_o += good
                else: ok_a += good
                print(f"  {label} {date} {u[23:]} cdxstatus={sc} -> {s} {ct} acao={acao} t={t} lines={txt.count(chr(10))} seg={seg}", flush=True)
                if label == "orig" and s == 200: print("     ", txt[:300].replace("\n", " | "), flush=True)
        print(f"  SUMMARY orig_ok={ok_o} arch_ok={ok_a} of {min(5, len(pls))}", flush=True)
        if pls: break

def test_gif_revisit(n):
    print("== gif revisit", flush=True)
    lines = cdx_page("video.twimg.com/tweet_video/", n)
    rv = {}
    for ln in lines:
        pr = ln.split(" ")
        if len(pr) >= 4 and pr[2] == "-" and pr[1].split("?")[0].endswith(".mp4"): rv.setdefault(fix(pr[1]), pr[0])
    print(f"  revisit unique urls: {len(rv)} (rows {len(lines)})", flush=True)
    ok = 0; items = list(rv.items()); random.shuffle(items)
    for u, ts in items[:10]:
        time.sleep(1)
        s, b, ct, acao, t = req(f"https://web.archive.org/web/{ts}id_/{u}", headers={"Range": "bytes=0-1023"}, maxbytes=1024)
        ok += s in (200, 206) and (ct or "").startswith("video")
        s0, *_ , t0 = req(u, headers={"Range": "bytes=0-1023"}, maxbytes=1024)
        print(f"  {u[23:]} arch={s} {ct} t={t} | orig={s0} t={t0}", flush=True)
    print(f"  SUMMARY revisit arch_ok={ok} of {min(10, len(items))}", flush=True)

test_gif_revisit(3145)
test_m3u8("video.twimg.com/ext_tw_video/", 123509)
test_m3u8("video.twimg.com/amplify_video/", 69491)
