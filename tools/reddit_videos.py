#!/usr/bin/env python3
"""Reddit に直接リンクされた Twitter の動画（video.twimg.com の mp4 / m3u8）を探して data/video.json に足す。

Reddit の投稿は Arctic Shift（Reddit の投稿を保存している公開の検索サービス）の
/api/posts/search で、URL の先頭一致で探す。保存するのは video.twimg.com の URL だけで、
Reddit の投稿へのリンクやタイトル、投稿者は保存しない。

  python3 tools/reddit_videos.py [--minutes 20]

Twitter の動画 ID は先頭が時刻なので、「…/ext_tw_video/ + 先頭の数字 + 数桁の乱数」で
探すと、ランダムな時期の動画が見つかる。答えが多すぎれば桁を増やし、少なければ減らす。
見つかった動画は collect.py と同じく、video.twimg.com で再生できるかを確かめてから一覧に入れる。
Archive の保存日時は無いので、項目の1番目（timestamp）は ""。
"""
import argparse, json, os, random, re, sys, time
import urllib.error, urllib.parse, urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import collect  # noqa: E402  （check_video・merge・save などを使い回す）

API = "https://arctic-shift.photon-reddit.com/api/posts/search"
UA = "tw-archive-random-collector/1.0 (GitHub Actions; daily)"
GAP = 3            # Arctic Shift への問い合わせの間隔（秒）。1本ずつ
START = 1420070400  # 2015-01-01（Twitter の動画はここから）
SOURCES = ["https://video.twimg.com/ext_tw_video/", "https://video.twimg.com/amplify_video/"]
# 動画 ID の先頭：18桁の ID は 6〜9 で始まり、19桁の ID は 10〜19 で始まる
LEADS = ["6", "7", "8", "9", "10", "11", "12", "13", "14", "15", "16", "17", "18", "19"]
log = collect.log


def search(prefix):
    q = urllib.parse.urlencode({"url": prefix, "after": START, "before": int(time.time()),
                                "limit": 100, "fields": "url,created_utc"})
    req = urllib.request.Request(f"{API}?{q}", headers={"User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=40) as r:
            d = json.load(r)
            remaining = r.headers.get("X-RateLimit-Remaining")
            return 200, (d.get("data") if isinstance(d, dict) else d) or [], remaining, r.headers.get("X-RateLimit-Reset")
    except urllib.error.HTTPError as e:
        return e.code, [], e.headers.get("X-RateLimit-Remaining"), e.headers.get("X-RateLimit-Reset")
    except Exception as e:
        return type(e).__name__, [], None, None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--minutes", type=float, default=20)
    ap.add_argument("--max-new", type=int, default=3000)
    a = ap.parse_args()
    deadline = time.time() + a.minutes * 60

    old = collect.load("video")
    have = {collect.item_key("video", it) for it in old}
    digits = {s: 2 for s in SOURCES}       # 先頭のあとに足す乱数の桁数（答えの数で調整）
    stats = {"queries": 0, "fail": 0, "posts": 0, "candidates": 0, "ok": 0, "ng": 0}
    vstats = {"ok": 0, "ng": 0}
    new, fails = [], 0
    while time.time() < deadline and len(new) < a.max_new:
        src = random.choice(SOURCES)
        prefix = src + random.choice(LEADS) + "".join(random.choice("0123456789") for _ in range(digits[src]))
        s, posts, remaining, reset = search(prefix)
        stats["queries"] += 1
        time.sleep(GAP)
        if s != 200:
            stats["fail"] += 1
            fails += 1
            log(f"  {prefix[23:]}: status={s}")
            if s == 429:                       # 回数制限：言われた時間だけ待つ（長すぎるならやめる）
                wait = int(reset or 60)
                if wait > 600:
                    log("  rate limited for long, stopping"); break
                time.sleep(wait)
            elif s in (408, 422, 500, 502, 503, 504) or isinstance(s, str):
                digits[src] = min(6, digits[src] + 1)   # 重い問い合わせ：狭くする
            if fails >= 8:
                log("  8 failures in a row, stopping"); break
            continue
        fails = 0
        stats["posts"] += len(posts)
        if len(posts) >= 100:
            digits[src] = min(6, digits[src] + 1)
        elif len(posts) < 20:
            digits[src] = max(0, digits[src] - 1)
        # 動画ごとに、いちばん良い mp4（720p まで）を1つ
        vids = {}
        for p in posts:
            host, path = collect.clean(str(p.get("url") or ""))
            if host != "video.twimg.com":
                continue
            path = path.split("?")[0]
            m = collect.VID_RE.match(path)
            if not m or m.group(2) in have:
                continue
            area = int(m.group(4) or 0) * int(m.group(5) or 0)
            best = vids.get(m.group(2))
            rank = (area <= 1280 * 720, area)
            if not best or rank > best[0]:
                vids[m.group(2)] = (rank, path)
        stats["candidates"] += len(vids)
        kept = 0
        for vid, (_, path) in vids.items():
            if len(new) >= a.max_new or time.time() >= deadline:
                break
            time.sleep(collect.TW_GAP)
            if collect.check_video(path):
                new.append(["", path])
                have.add(vid)
                stats["ok"] += 1
                kept += 1
            else:
                stats["ng"] += 1
        log(f"  {prefix[23:]}: posts {len(posts)}, new videos {len(vids)}, playable {kept}  (total {len(new)}; limit left {remaining})")

    log(f"reddit: {stats}")
    if new:
        cfg = collect.KINDS["video"]
        doc = collect.load_doc("video")
        items = collect.merge("video", old, new, cfg["cap"])
        extra = {k: doc[k] for k in ("numPages", "lastRun") if k in doc}
        extra["reddit"] = {"lastRun": {"queries": stats["queries"], "new": len(new),
                                       "playable": stats["ok"], "notPlayable": stats["ng"]}}
        collect.save("video", items, extra)


if __name__ == "__main__":
    main()
