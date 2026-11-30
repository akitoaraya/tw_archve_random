// data/*.json の各項目に NSFW の点数（0〜100）を3番目の要素として付ける。
// GitHub Actions で collect.py のあとに動かす。点数がまだ無い項目だけを見る。
//
//   node tools/nsfw/classify.mjs [--minutes 30]
//
// 画像の取り方（どれも Twitter の配信元から。Archive には問い合わせない）
//   写真：pbs.twimg.com/media/{ID}?format=…&name=thumb
//   GIF ：pbs.twimg.com/tweet_video_thumb/{ID}.jpg、無ければ mp4 の1コマ
//   動画：m3u8 / mp4 の 1秒目と 4秒目のコマ（ffmpeg）。高い方の点数を使う
// 取れなかったものは -1（判定できない）。画像はメモリの中で使うだけで、保存しない。
//
// 点数 = 100 × (Porn + Hentai + 0.5 × Sexy)   ※ NSFW.js（MobileNetV2）の確率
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
const UA = "tw-archive-random-classifier/1.0 (GitHub Actions; weekly)";
const CONCURRENCY = 4;
const PHOTO_RE = /^media\/([A-Za-z0-9_-]{15})(?:\.(jpe?g|png|webp)(?::[a-z]+)?|\?(?:.*&)?format=(jpe?g|png|webp)(?:&.*)?)$/i;
const sleep = (ms) => new Promise(r => setTimeout(r, ms));

async function fetchBytes(url) {
  try {
    const r = await fetch(url, { headers: { "User-Agent": UA }, signal: AbortSignal.timeout(20000) });
    if (!r.ok) return null;
    const b = Buffer.from(await r.arrayBuffer());
    return b.length > 100 ? b : null;
  } catch { return null; }
}

// ffmpeg で1コマを PNG として取り出す（ファイルには書かない）
function frame(url, sec) {
  return new Promise((resolve) => {
    const p = spawn("ffmpeg", ["-loglevel", "error", "-user_agent", UA, "-ss", String(sec), "-i", url,
      "-frames:v", "1", "-vf", "scale=256:-2", "-f", "image2pipe", "-vcodec", "png", "-"], { stdio: ["ignore", "pipe", "ignore"] });
    const chunks = [];
    const t = setTimeout(() => p.kill("SIGKILL"), 40000);
    p.stdout.on("data", (c) => chunks.push(c));
    p.on("close", () => { clearTimeout(t); const b = Buffer.concat(chunks); resolve(b.length > 100 ? b : null); });
    p.on("error", () => { clearTimeout(t); resolve(null); });
  });
}

async function imagesOf(kind, it, oneFrame = false) {
  if (kind === "photo") {
    const m = PHOTO_RE.exec(it[1]);
    if (!m) return [];
    let fmt = (m[2] || m[3] || "jpg").toLowerCase();
    if (fmt === "jpeg") fmt = "jpg";
    const b = await fetchBytes(`https://pbs.twimg.com/media/${m[1]}?format=${fmt}&name=thumb`);
    return b ? [b] : [];
  }
  if (kind === "gif") {
    const b = await fetchBytes(`https://pbs.twimg.com/tweet_video_thumb/${it[1]}.jpg`)
      || await frame(`https://video.twimg.com/tweet_video/${it[1]}.mp4`, 0);
    return b ? [b] : [];
  }
  const url = `https://video.twimg.com/${it[1]}`;
  const out = [];
  for (const sec of oneFrame ? [1] : [1, 4]) {
    const b = await frame(url, sec);
    if (b) out.push(b);
  }
  return out;
}

let model;
async function score(buf) {
  try {
    const { data, info } = await sharp(buf, { animated: false }).removeAlpha()
      .resize(224, 224, { fit: "fill" }).raw().toBuffer({ resolveWithObject: true });
    const x = tf.tensor3d(new Uint8Array(data), [info.height, info.width, 3]);
    try {
      const p = Object.fromEntries((await model.classify(x, 5)).map(c => [c.className, c.probability]));
      return Math.round(100 * Math.min(1, (p.Porn || 0) + (p.Hentai || 0) + 0.5 * (p.Sexy || 0)));
    } finally { x.dispose(); }
  } catch { return null; }
}

async function dhash(buf) {
  try {
    const px = await sharp(buf, { animated: false }).grayscale().resize(9, 8, { fit: "fill" }).raw().toBuffer();
    let h = "";
    for (let y = 0; y < 8; y++) {
      let v = 0;
      for (let x = 0; x < 8; x++) v = (v << 1) | (px[y * 9 + x] > px[y * 9 + x + 1] ? 1 : 0);
      h += v.toString(16).padStart(2, "0");
    }
    return h;
  } catch { return ""; }
}

async function classifyKind(kind) {
  const file = path.join(DATA, `${kind}.json`);
  let doc;
  try { doc = JSON.parse(readFileSync(file, "utf8")); } catch { console.log(`${kind}: no list`); return; }
  // 画像の取れなかったもの（点数 -1）は指紋も作れない
  for (const it of doc.items) if (it.length === 3 && it[2] < 0) it[3] = "";
  // 点数の無いものを先に、点数はあるが指紋の無いものを後に
  const todo = [...doc.items.filter(it => it.length < 3), ...doc.items.filter(it => it.length === 3)];
  console.log(`${kind}: ${doc.items.length} items, ${todo.length} without a score or a fingerprint`);
  let i = 0, done = 0;
  const worker = async () => {
    while (i < todo.length && Date.now() < deadline) {
      const it = todo[i++];
      // 点数がもうあって指紋だけ足すものは、動画も1コマで済ませる
      const imgs = await imagesOf(kind, it, it.length >= 3 && it[2] >= 0);
      let s = -1;
      for (const b of imgs) {
        const v = await score(b);
        if (v != null) s = Math.max(s, v);
      }
      if (it.length < 3 || it[2] < 0) it[2] = s;   // 点数がもうあれば、そのまま
      it[3] = imgs.length ? await dhash(imgs[0]) : "";
      if (++done % 200 === 0) console.log(`  ${kind}: ${done}/${todo.length}`);
      await sleep(100);
    }
  };
  // 動画は ffmpeg が通信を待つ時間が長いので、多めに並べる
  await Promise.all(Array.from({ length: kind === "video" ? CONCURRENCY * 2 : CONCURRENCY }, worker));
  // 集計（点数の分布）
  const scored = doc.items.filter(it => it.length >= 3);
  const unknown = scored.filter(it => it[2] < 0).length;
  const hist = [0, 0, 0, 0, 0];
  for (const it of scored) if (it[2] >= 0) hist[Math.min(4, Math.floor(it[2] / 20))]++;
  const fp = doc.items.filter(it => it[3]).map(it => it[3]);
  doc.fingerprints = { count: fp.length, distinct: new Set(fp).size };
  console.log(`  ${kind}: fingerprints ${fp.length}, distinct ${new Set(fp).size}`);
  doc.nsfw = { model: "nsfwjs 4.4.0 MobileNetV2", formula: "100*(Porn+Hentai+0.5*Sexy)",
    scored: scored.length - unknown, unknown, notYet: doc.items.length - scored.length,
    histogram20: hist };
  console.log(`  ${kind}: this run ${done}, total scored ${scored.length - unknown}, unknown ${unknown}, not yet ${doc.items.length - scored.length}, histogram(0-19,20-39,…) ${hist.join(" ")}`);
  writeFileSync(file + ".tmp", JSON.stringify(doc));
  renameSync(file + ".tmp", file);
}

model = await nsfw.load("MobileNetV2");
// 速く終わる写真・GIF から（動画は1件に数秒かかる）
for (const kind of ["photo", "gif", "video"]) {
  if (Date.now() >= deadline) break;
  await classifyKind(kind);
}
