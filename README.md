# Random Twitter

Internet Archive（Wayback Machine）が保存した Twitter の画像・GIF・動画を、ランダムに1つずつ表示する静的サイト（`index.html` 1ファイル）。

- 一覧は GitHub Actions（`.github/workflows/collect.yml`）が週1回、CDX API から作って `data/*.json` にコミットする。サイトはその JSON を読むだけで、見る人のブラウザから CDX API には問い合わせない。
- 表示はまず Twitter の配信元（`pbs.twimg.com` / `video.twimg.com`）から。読めなければ Archive の保存コピー（`/web/{timestamp}id_/{URL}`）を使う。音ありの動画（m3u8）は配信元だけ。
- 端末（localStorage）に置くのは、設定・音量・最近見た ID だけ。

## ファイル
- `index.html` — サイト
- `tools/collect.py` — 一覧を作るスクリプト（標準ライブラリのみ）。`python3 tools/collect.py --minutes 10 --pages 3` のように試せる
- `data/photo.json` `data/gif.json` `data/video.json` — 一覧
- `tools/probe.py` `tools/probe2.py`、`docs/` — 最初の調査
