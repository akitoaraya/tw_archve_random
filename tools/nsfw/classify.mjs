// data/*.json の各項目に NSFW の点数と画像の指紋を付ける。
// GitHub Actions で collect.py のあとに動かす。まだ新しい形式で判定していない項目だけを見る。
//
//   node tools/nsfw/classify.mjs [--minutes 30]
//
// 画像の取り方（どれも Twitter の配信元から。Archive には問い合わせない）
//   写真：pbs.twimg.com/media/{ID}?format=…&name=small
//   GIF ：pbs.twimg.com/tweet_video_thumb/{ID}.jpg、無ければ mp4 の1コマ
//   動画：m3u8 / mp4 の 1秒目・3秒目・6秒目のコマ（ffmpeg）。3コマの真ん中の値を使う
//         （1コマだけの誤判定で Only に入らないように）
// 取れなかったものは -1（判定できない）。画像はメモリの中で使うだけで、保存しない。
//
// 項目の形：[timestamp, URL, 性的, 指紋, セクシー]
//   3番目（性的）  = 100 × (Porn + Hentai)   ※ NSFW.js（InceptionV3）の確率
//   5番目（セクシー）= 100 × Sexy           （水着・露出が多いなど。Only には使わず、Hide で隠すのに使う）
//   長さが5未満の項目は、以前の形式（MobileNetV2、3番目 = 100 × (Porn + Hentai + 0.5 × Sexy)）か未判定
//
// 4番目の要素は画像の指紋（dHash、16桁の16進数）。9×8 に縮めた白黒画像で、となり合う明るさの大小を並べたもの。
// 同じ画像を別の ID で上げ直したものは同じ指紋になりやすいので、サイトは同じ指紋を続けて出さない。
// 画像が取れなかったものは ""。
import * as tf from "@tensorflow/tfjs-node";
import * as nsfw from "nsfwjs";
import sharp from "sharp";
import { spawn } from "node:child_process";
import { readFileSync, writeFileSync, renameSync } from "node:fs";
import { fileURLToPath } from "node:url";
import path from "node:path";

const DATA = path.join(path.dirname(fileURLToPath(import.meta.url)), "..", "..", "data");
const args = process.argv.slice(2);
const minutes = Number(args[args.indexOf("--minutes") + 1]) || 30;
const deadline = Date.now() + minutes * 60000;
const UA = "tw-archive-random-classifier/2.0 (GitHub Actions; daily)";
const MODEL = "InceptionV3", SIZE = 299;
const CONCURRENCY = 4;
const PHOTO_RE = /^media\/([A-Za-z0-9_-]{15})(?:\.(jpe?g|png|webp)(?::[a-z]+)?|\?(?:.*&)?format=(jpe?g|png|webp)(?:&.*)?)$/i;
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
// 動画の判定中に、ネイティブのメモリ破損（"corrupted size vs. prev_size"）で落ちたことがある。
// sharp のキャッシュと並列処理を切り、画像の変換と判定は一度に1つずつにする（通信と ffmpeg は並べたまま）
sharp.cache(false);
sharp.concurrency(1);
let lock = Promise.resolve();
const oneAtATime = (fn) => { const r = lock.then(fn, fn); lock = r.catch(() => {}); return r; };

async function fetchBytes(url) {
  try {
    const r = await fetch(url, { headers: { "User-Agent": UA }, signal: AbortSignal.timeout(20000) });
    if (!r.ok) return null;
    const b = Buffer.from(await r.arrayBuffer());
    return b.length > 100 ? b : null;
  } catch { return null; }
}

// ffmpeg で1コマを取り出し、ffmpeg の中で 299×299 の RGB の生データにする（ファイルには書かない）。
// 以前は PNG にして sharp で読んでいたが、動画の判定中にネイティブのメモリ破損
// （"corrupted size vs. prev_size"）で何度も落ちたので、動画のコマは sharp を通さない。
// ffmpeg が正常に終わり、ちょうどの大きさのデータが来たときだけ使う（途中で切れたものは捨てる）
const RAW_BYTES = SIZE * SIZE * 3;
function frame(url, sec) {
  return new Promise((resolve) => {
    const p = spawn("ffmpeg", ["-loglevel", "error", "-user_agent", UA, "-ss", String(sec), "-i", url,
      "-frames:v", "1", "-vf", `scale=${SIZE}:${SIZE}`, "-pix_fmt", "rgb24", "-f", "rawvideo", "-"], { stdio: ["ignore", "pipe", "ignore"] });
    const chunks = [];
    const t = setTimeout(() => p.kill("SIGKILL"), 40000);
    p.stdout.on("data", (c) => chunks.push(c));
    p.on("close", (code) => {
      clearTimeout(t);
      const b = Buffer.concat(chunks);
      resolve(code === 0 && b.length === RAW_BYTES ? { raw: b } : null);
    });
    p.on("error", () => { clearTimeout(t); resolve(null); });
  });
}

async function imagesOf(kind, it) {
  if (kind === "photo") {
    const m = PHOTO_RE.exec(it[1]);
    if (!m) return [];
    let fmt = (m[2] || m[3] || "jpg").toLowerCase();
    if (fmt === "jpeg") fmt = "jpg";
    const b = await fetchBytes(`https://pbs.twimg.com/media/${m[1]}?format=${fmt}&name=small`);
    return b ? [b] : [];
  }
  if (kind === "gif") {
    const b = await fetchBytes(`https://pbs.twimg.com/tweet_video_thumb/${it[1]}.jpg`)
      || await frame(`https://video.twimg.com/tweet_video/${it[1]}.mp4`, 0);
    return b ? [b] : [];
  }
  const url = `https://video.twimg.com/${it[1]}`;
  const out = [];
  for (const sec of [1, 3, 6]) {
    const b = await frame(url, sec);
    if (b) out.push(b);
  }
  return out;
}

let model;
// 1枚の画像 → [性的, セクシー]（0〜100）。読めなければ null
async function score(img) {
  try {
    let data, h = SIZE, w = SIZE;
    if (img.raw) data = img.raw;
    else {
      const r = await sharp(img, { animated: false }).removeAlpha().toColorspace("srgb")
        .resize(SIZE, SIZE, { fit: "fill" }).raw().toBuffer({ resolveWithObject: true });
      if (r.info.channels !== 3) return null;
      data = r.data; h = r.info.height; w = r.info.width;
    }
    const x = tf.tensor3d(new Uint8Array(data), [h, w, 3]);
    try {
      const p = Object.fromEntries((await model.classify(x, 5)).map(c => [c.className, c.probability]));
      return [Math.round(100 * Math.min(1, (p.Porn || 0) + (p.Hentai || 0))), Math.round(100 * (p.Sexy || 0))];
    } finally { x.dispose(); }
  } catch { return null; }
}
// 何コマかの値をまとめる：3コマ以上なら真ん中の値、2コマなら平均、1コマならそのまま
function middle(values) {
  const v = [...values].sort((a, b) => a - b);
  if (v.length >= 3) return v[Math.floor(v.length / 2)];
  return Math.round(v.reduce((a, b) => a + b, 0) / v.length);
}

// 生データ（299×299 の RGB）から 9×8 の白黒画像を作る（区画ごとの平均）
function grayRaw(raw) {
  const px = new Float64Array(72), n = new Float64Array(72);
  for (let y = 0; y < SIZE; y++) for (let x = 0; x < SIZE; x++) {
    const k = Math.floor(y * 8 / SIZE) * 9 + Math.floor(x * 9 / SIZE), o = (y * SIZE + x) * 3;
    px[k] += 0.299 * raw[o] + 0.587 * raw[o + 1] + 0.114 * raw[o + 2]; n[k]++;
  }
  return px.map((v, k) => v / n[k]);
}

async function dhash(img) {
  try {
    const px = img.raw ? grayRaw(img.raw)
      : await sharp(img, { animated: false }).grayscale().resize(9, 8, { fit: "fill" }).raw().toBuffer();
    let h = "";
    for (let y = 0; y < 8; y++) {
      let v = 0;
      for (let x = 0; x < 8; x++) v = (v << 1) | (px[y * 9 + x] > px[y * 9 + x + 1] ? 1 : 0);
      h += v.toString(16).padStart(2, "0");
    }
    return h;
  } catch { return ""; }
}

async function classifyKind(kind, kindDeadline) {
  const file = path.join(DATA, `${kind}.json`);
  let doc;
  try { doc = JSON.parse(readFileSync(file, "utf8")); } catch { console.log(`${kind}: no list`); return 0; }
  // 以前の判定で画像が取れなかったもの（-1）は、取り直さずに新しい形式の「判定できない」にする
  for (const it of doc.items) if (it.length >= 3 && it.length < 5 && it[2] < 0) { it[2] = -1; it[3] = ""; it[4] = -1; }
  // 未判定のものを先に、以前の形式で判定したものを後に（新しいモデルで判定し直す）
  const todo = [...doc.items.filter(it => it.length < 3), ...doc.items.filter(it => it.length >= 3 && it.length < 5)];
  console.log(`${kind}: ${doc.items.length} items, ${todo.length} to (re)score`);
  let i = 0, done = 0;
  const worker = async () => {
    while (i < todo.length && Date.now() < kindDeadline) {
      const it = todo[i++];
      const imgs = await imagesOf(kind, it);
      const scores = [];
      for (const b of imgs) { const v = await oneAtATime(() => score(b)); if (v) scores.push(v); }
      const fp = it.length >= 4 && it[3] ? it[3] : (imgs.length ? await oneAtATime(() => dhash(imgs[0])) : "");
      // 以前の形式で判定済みのものが今回たまたま取れなかったときは、そのまま残して次回に回す
      if (!scores.length && it.length >= 3) { if (fp && !it[3]) it[3] = fp; continue; }
      it.length = 2;
      if (scores.length) it.push(middle(scores.map(v => v[0])), fp, middle(scores.map(v => v[1])));
      else it.push(-1, fp, -1);
      if (++done % 500 === 0) { console.log(`  ${kind}: ${done}/${todo.length}`); write(file, doc); }  // 途中で落ちても続きからできるように
      await sleep(50);
    }
  };
  // 動画は ffmpeg が通信を待つ時間が長いので、多めに並べる
  await Promise.all(Array.from({ length: kind === "video" ? CONCURRENCY * 2 : CONCURRENCY }, worker));
  // 集計
  const v2 = doc.items.filter(it => it.length >= 5);
  const unknown = v2.filter(it => it[2] < 0).length;
  const hist = [0, 0, 0, 0, 0];
  for (const it of v2) if (it[2] >= 0) hist[Math.min(4, Math.floor(it[2] / 20))]++;
  const fp = doc.items.filter(it => it[3]).map(it => it[3]);
  doc.fingerprints = { count: fp.length, distinct: new Set(fp).size };
  doc.nsfw = { model: `nsfwjs 4.4.0 ${MODEL}`, formula: "[2] = 100*(Porn+Hentai), [4] = 100*Sexy; video: middle of 3 frames",
    scored: v2.length - unknown, unknown, notYet: doc.items.length - v2.length, histogram20: hist };
  console.log(`  ${kind}: this run ${done}, scored ${v2.length - unknown}, unknown ${unknown}, not yet ${doc.items.length - v2.length}, sexual histogram(0-19,20-39,…) ${hist.join(" ")}, fingerprints ${fp.length} (distinct ${new Set(fp).size})`);
  write(file, doc);
  return done;
}

function write(file, doc) {
  writeFileSync(file + ".tmp", JSON.stringify(doc));
  renameSync(file + ".tmp", file);
}

model = await nsfw.load(MODEL, { size: SIZE });
// 時間を種類ごとに割り振る（写真 3・GIF 2・動画 5）。早く終わった分は次の種類に回る
const SHARES = [["photo", 3], ["gif", 2], ["video", 5]];
let left = SHARES.reduce((a, [, w]) => a + w, 0);
for (const [kind, w] of SHARES) {
  if (Date.now() >= deadline) break;
  const kindDeadline = Date.now() + (deadline - Date.now()) * w / left;
  left -= w;
  await classifyKind(kind, kindDeadline);
}
