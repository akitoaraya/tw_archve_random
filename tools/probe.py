#!/usr/bin/env python3
"""Internet Archive CDX API と Twitter メディアの取得可否を調べる調査用スクリプト。
標準ライブラリのみ。結果は標準出力と probe-results.json に書く。"""
import json, random, re, sys, time, urllib.request, urllib.error, urllib.parse

UA = "tw-archive-random-probe/0.1 (+https://github.com)"
CDX = "https://web.archive.org/cdx/search/cdx"
ORIGIN = "https://example.github.io"
PREFIXES = {
    "photo": ("pbs.twimg.com/media/", re.compile(r"^https?://pbs\.twimg\.com/media/[A-Za-z0-9_-]+(\.(jpg|jpeg|png|webp)(:[a-z]+)?)?(\?.*format=(jpg|jpeg|png|webp).*)?$", re.I)),
    "gif": ("video.twimg.com/tweet_video/", re.compile(r"^https?://video\.twimg\.com/tweet_video/[A-Za-z0-9_-]+\.mp4$", re.I)),
    "video": ("video.twimg.com/ext_tw_video/", re.compile(r"^https?://video\.twimg\.com/ext_tw_video/\d+/(pu|pr)/vid/(avc1/)?\d+x\d+/[A-Za-z0-9_-]+\.mp4$", re.I)),
    "amplify": ("video.twimg.com/amplify_video/", re.compile(r"^https?://video\.twimg\.com/amplify_video/\d+/vid/(avc1/)?\d+x\d+/[A-Za-z0-9_-]+\.mp4$", re.I)),
}
random.seed(int(sys.argv[1]) if len(sys.argv) > 1 else None)
out = {"cdx": {}, "media": {}}

def req(url, method="GET", headers=None, maxbytes=None, timeout=60):
    h = {"User-Agent": UA, "Origin": ORIGIN}
    h.update(headers or {})
    t0 = time.time()
    try:
        r = urllib.request.urlopen(urllib.request.Request(url, method=method, headers=h), timeout=timeout)
        ttfb = time.time() - t0
        body = r.read(maxbytes) if maxbytes else r.read()
        return {"status": r.status, "final": r.url, "ttfb": round(ttfb, 2), "total": round(time.time() - t0, 2),
                "bytes": len(body), "ctype": r.headers.get("Content-Type"), "len": r.headers.get("Content-Length"),
                "acao": r.headers.get("Access-Control-Allow-Origin"), "body": body}
    except urllib.error.HTTPError as e:
        return {"status": e.code, "ttfb": round(time.time() - t0, 2), "acao": e.headers.get("Access-Control-Allow-Origin"), "body": b""}
    except Exception as e:
        return {"status": None, "error": repr(e)[:200], "ttfb": round(time.time() - t0, 2), "body": b""}

def strip_port(u):
    return re.sub(r"^(https?://[^/:]+):\d+", r"\1", u).replace("http://", "https://", 1)

def pub(r):
    return {k: v for k, v in r.items() if k != "body"}

for kind, (prefix, pat) in PREFIXES.items():
    info = {}
    q = urllib.parse.urlencode({"url": prefix, "matchType": "prefix", "showNumPages": "true", "pageSize": 1})
    r = req(f"{CDX}?{q}")
    info["numpages"] = pub(r) | {"text": r["body"][:200].decode("utf-8", "replace").strip()}
    print(kind, "numPages", info["numpages"], flush=True)
    try:
        n = int(r["body"].decode().strip())
    except Exception:
        out["cdx"][kind] = info; continue
    pages = []
    cands = []
    for p in random.sample(range(n), min(4, n)):
        time.sleep(2)
        q = urllib.parse.urlencode({"url": prefix, "matchType": "prefix", "fl": "timestamp,original,statuscode,mimetype",
                                    "page": p, "pageSize": 1})
        r = req(f"{CDX}?{q}", timeout=120)
        lines = r["body"].decode("utf-8", "replace").splitlines()
        ok = []
        for ln in lines:
            parts = ln.split(" ")
            if len(parts) < 3 or parts[2] != "200": continue
            u = strip_port(parts[1])
            if kind != "photo": u = u.split("?")[0]
            if pat.match(u) and (kind != "photo" or "." in u.split("/media/")[1].split("?")[0] or "format=" in u):
                ok.append((parts[0], u))
        uniq = sorted(set(re.sub(r"[.?:].*$", "", u.rsplit("/", 1)[1]) for _, u in ok))
        r.setdefault("total", None)
        pg = pub(r) | {"page": p, "lines": len(lines), "matched_200": len(ok), "unique": len(uniq),
                       "first": lines[:2], "sample": uniq[:3]}
        exts = {}
        for ln in lines:
            m = re.search(r"\.([a-z0-9]{2,5})(\?|\s|:|$)", ln.split(" ")[1] if " " in ln else ln)
            if m: exts[m.group(1)] = exts.get(m.group(1), 0) + 1
        pg["exts"] = exts
        pages.append(pg)
        print(kind, "page", {k: pg.get(k) for k in ("page", "status", "ttfb", "total", "bytes", "lines", "matched_200", "unique", "exts", "acao")}, flush=True)
        print("   first:", pg["first"], flush=True)
        seen = {}
        for ts, u in ok: seen.setdefault(u, ts)
        cands += list(seen.items())
    info["pages"] = pages
    out["cdx"][kind] = info
    # メディアの取得テスト
    random.shuffle(cands)
    res = []
    for u, ts in cands[:12]:
        time.sleep(1)
        o = req(u, headers={"Range": "bytes=0-2047"}, maxbytes=2048, timeout=30)
        time.sleep(1)
        a = req(f"https://web.archive.org/web/{ts}id_/{u}", headers={"Range": "bytes=0-2047"}, maxbytes=2048, timeout=60)
        row = {"url": u, "ts": ts, "orig": pub(o), "arch": pub(a)}
        res.append(row)
        print(kind, "media", u, "| orig", o.get("status"), o.get("ctype"), o.get("ttfb"), "acao=", o.get("acao"),
              "| arch", a.get("status"), a.get("ctype"), a.get("ttfb"), "acao=", a.get("acao"), a.get("final", "")[:120], flush=True)
    out["media"][kind] = res
    def okr(x): return x.get("status") in (200, 206) and (x.get("ctype") or "").split("/")[0] in ("image", "video")
    print(kind, "SUMMARY orig_ok", sum(okr(x["orig"]) for x in res), "arch_ok", sum(okr(x["arch"]) for x in res),
          "either", sum(okr(x["orig"]) or okr(x["arch"]) for x in res), "of", len(res), flush=True)

# 保存コピーを丸ごと1本落として速度を見る
for kind in ("gif", "video"):
    for row in out["media"].get(kind, []):
        if row["arch"].get("status") in (200, 206):
            r = req(f"https://web.archive.org/web/{row['ts']}id_/{row['url']}", timeout=120)
            print(kind, "FULL archive download", pub(r), flush=True)
            break

json.dump(out, open("probe-results.json", "w"), ensure_ascii=False, indent=1, default=str)
