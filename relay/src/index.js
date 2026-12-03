/**
 * line-print-relay — LINE Webhook 中継 Worker (LINE Print Receiver)
 *
 * v2: ストレージを KV から Durable Object (SQLite) に全面移行。
 *   - 旧KV設計は /poll 毎に KV list を呼ぶため 3秒ポーリングで約28,800 list/日
 *     となり、KV無料枠（list 1,000回/日）を大幅超過して受信停止の危険があった
 *   - 単一 DO インスタンス（idFromName("queue")）+ SQLite で強整合・枠内運用
 *   - 外部APIは完全互換（薬局PCアプリは無変更で動作）:
 *       POST /webhook : LINE署名検証 → message/follow/unfollow を保存 → {status,stored}
 *       GET  /poll    : Bearer channel_secret → {events:[{key,event}]} 上限100
 *       POST /ack     : {keys:[...]} → {deleted:N}
 *       GET  /diag    : 診断記録（署名成功時のみ保存・最大20件・1時間で掃除）
 *     ステータスコード（403/401/503/404）・キー形式 evt:{ms}_{id} も現行と同一
 *
 * セキュリティ設計（従来どおり）:
 *   - 認証なしで到達できるのは /webhook のみ（LINE署名必須。不一致 403）
 *   - 秘密はコードに埋め込まない（wrangler secret LINE_CHANNEL_SECRET のみ）
 *   - 画像本体は一切通さない・保存しない。イベント JSON のみ + 7日で掃除
 *   - 比較は全て SHA-256 ハッシュ後の定数時間比較
 *
 * v3: 複数の LINE 公式アカウント（チャネル）に対応（自己登録方式。管理者作業なし）
 *   - レガシーチャネル = 環境シークレット LINE_CHANNEL_SECRET のチャネル。
 *     キュー DO は従来どおり idFromName("queue") の events / diag テーブル。経路・応答は v2 と同一
 *   - 登録チャネル = POST /register で登録したチャネル。同じ DO の ch_events / ch_diag テーブルに
 *     channel = Bot User ID 列付きで保存し、読み書きは必ず WHERE channel = ?（認証結果の値のみ）
 *     （DO を店舗毎に分けない理由は QUEUE_NAME の注記: 無料枠の稼働時間）
 *   - レジストリ = 同じ DO の channels / probes テーブル（遅延作成）
 *   - POST /register {secret, accessToken}:
 *       1) LINE GET /v2/bot/info（accessToken）→ userId = destination（チャネル所有の証明）
 *       2) LINE POST /v2/bot/channel/webhook/test で、LINE に自分の /webhook?probe=<nonce> へ
 *          署名付きテスト要求を送らせ、登録候補の secret で検証できた時だけ確定する
 *          （古い・誤った Secret を持つ PC が正しい登録を上書きして受信が 403 で消える事故を防ぐ）
 *       3) destination → secret を upsert（同じチャネルの再登録は上書き。登録数上限あり）
 *     accessToken は保存しない・応答やログに出さない
 *   - /poll /ack /diag: Bearer が環境シークレット一致ならレガシー、それ以外は sha256(Bearer) で
 *     レジストリを引いて該当チャネルのキュー。不明は 401
 *   - /webhook: 環境シークレットで検証 → 不一致なら destination の登録 secret で検証
 *   - 未認証の要求で発生するストレージ操作は読み取りのみ（書込みは署名検証成功後か、
 *     有効な Channel Access Token を確認した後だけ）
 *   - レジストリ参照は isolate 内キャッシュでほぼゼロにする（TTL・再登録時の挙動は下記定数の注記）
 */

import { DurableObject } from "cloudflare:workers";
import {
  isValidChannelSecret, isValidAccessToken, isValidBotUserId, isPlausibleSignature,
  isValidNonce, classifyBotInfoStatus, classifyProbeResult, TtlCache, verifyWithRefresh,
  parsePublicOrigin,
} from "./validate.js";

const KV_PREFIX = "evt:";               // キー形式は旧KV版と互換（アプリのACK選定が evt: フィルタ）
const DIAG_PREFIX = "diag:";
// イベント保持 7日（168h）。薬局PCは 8時起動〜21時シャットダウン運用のため、
// 24h だと日曜休業を挟む停止（土21時〜月8時=35時間）で日曜受信分が期限切れになる。
// SQLite数KB/件のため容量影響なし。
// 注意: LINE Content API の画像本体は「一定期間後に自動削除・期間は非保証」
// （公式ドキュメント）。イベントが残っていても画像DLは失敗しうる（アプリ側でログ案内）
const EVENT_TTL_MS = 7 * 24 * 60 * 60 * 1000;
const DIAG_TTL_MS = 60 * 60 * 1000;       // 診断保持 1h
const POLL_LIMIT = 100;
const DIAG_LIMIT = 20;
const CLEANUP_MIN_INTERVAL_MS = 60 * 1000; // 掃除は最短1分間隔（SQLite行操作の節約）
const RELAY_EVENT_TYPES = new Set(["message", "follow", "unfollow"]);

// ---- 複数チャネル（v3）----
// 既存キュー。名前を変えると未処理イベントを失うので変更禁止。
// 登録チャネルのキューとレジストリも同じインスタンスに置く（テーブルを分け、行は channel 列で分離）。
// 理由: 3秒ポーリングを受ける DO は休止できず稼働時間（GB-s）が常時かかる。チャネル毎に
// インスタンスを分けると 1店舗あたり約6,000 GB-s/日（13時間×128MB）が積み上がり、無料枠
// 13,000 GB-s/日を3店舗目で超えて全店舗（既存店舗を含む）の受信が止まる。1インスタンスなら
// 店舗数に関係なく稼働時間は従来と同じ
const QUEUE_NAME = "queue";
const MAX_CHANNELS = 50;                  // 登録チャネル数の上限（既存チャネルの更新は上限に関係なく可）
const REGISTER_BODY_MAX = 4096;           // /register 本文の上限（バイト）
const PROBE_TTL_MS = 10 * 60 * 1000;      // 確認用 probe 行の保持（異常終了で残った分の掃除）
const DEFAULT_LINE_API_BASE = "https://api.line.me";
const LINE_API_TIMEOUT_MS = 15000;
// isolate 内キャッシュ（DO への参照を減らして無料枠を守る）
//  - Bearer(sha256) → destination: 5分。Secret 再登録後も旧 Secret で最大5分 poll できる
//    （旧 Secret を持つのは同じチャネルの PC だけなので実害は小さい）
//  - Bearer の「不明」: 10秒。登録直後の poll がこれに当たると最大10秒 401（イベントは
//    キューに残るので消えない。アプリは登録成功後の 401 を猶予期間として静かに再試行する）
//  - destination → secret: 5分。ただし webhook はキャッシュの secret で検証に失敗したら
//    必ずレジストリを引き直して再検証する（新 Secret 側の webhook を 403 で取りこぼさない）。
//    webhook 側には「不明」キャッシュを置かない（登録直後の取りこぼし防止）
const CACHE_TTL_MS = 5 * 60 * 1000;
const NEG_CACHE_TTL_MS = 10 * 1000;
const CACHE_MAX = 500;
const bearerCache = new TtlCache(CACHE_MAX);   // sha256hex(bearer) → destination | null
const secretCache = new TtlCache(CACHE_MAX);   // destination → secret

// ---------------------------------------------------------------------------
// Durable Object: イベントキュー + 診断記録（SQLite バックエンド）
// ---------------------------------------------------------------------------
export class RelayQueue extends DurableObject {
  constructor(ctx, env) {
    super(ctx, env);
    this.sql = ctx.storage.sql;
    this.sql.exec(`CREATE TABLE IF NOT EXISTS events (
      key TEXT PRIMARY KEY,
      event_json TEXT NOT NULL,
      created_at INTEGER NOT NULL
    )`);
    this.sql.exec(`CREATE TABLE IF NOT EXISTS diag (
      key TEXT PRIMARY KEY,
      diag_json TEXT NOT NULL,
      created_at INTEGER NOT NULL
    )`);
    this._lastCleanup = 0;
  }

  _cleanup(force = false) {
    const now = Date.now();
    if (!force && now - this._lastCleanup < CLEANUP_MIN_INTERVAL_MS) return;
    this._lastCleanup = now;
    this.sql.exec("DELETE FROM events WHERE created_at < ?", now - EVENT_TTL_MS);
    this.sql.exec("DELETE FROM diag WHERE created_at < ?", now - DIAG_TTL_MS);
    // 登録チャネル分の掃除は隔離する: ここで例外が出てもレガシー（既存店舗）の
    // webhook 保存・poll を 500 にしない（LINE は再送しないので画像を失うため）。
    // 掃除できなかった行は次回（最短1分後）に再挑戦される
    try {
      this._ensureRegistry();
      this.sql.exec("DELETE FROM ch_events WHERE created_at < ?", now - EVENT_TTL_MS);
      this.sql.exec("DELETE FROM ch_diag WHERE created_at < ?", now - DIAG_TTL_MS);
    } catch (e) {
      // 登録チャネル側の不具合はレガシー経路へ波及させない（ログには秘密を含めない）
      console.error("channel cleanup failed:", e && e.message ? String(e.message).slice(0, 200) : "unknown");
    }
  }

  // channel: null = レガシーチャネル（v2 と同じ events / diag テーブル・同じ SQL）
  //          文字列 = 登録チャネルの Bot User ID（ch_events / ch_diag を WHERE channel = ? で分離）
  //          値は Worker が認証結果（環境シークレット一致 or レジストリ照合）から決める。
  //          クライアントの入力をそのまま渡す経路はない

  /** イベント保存: entries = [{key, json}] → 保存件数 */
  storeEvents(entries, channel = null) {
    this._cleanup();
    const now = Date.now();
    let stored = 0;
    for (const e of entries) {
      if (!e || typeof e.key !== "string" || typeof e.json !== "string") continue;
      if (channel == null) {
        this.sql.exec(
          "INSERT OR REPLACE INTO events (key, event_json, created_at) VALUES (?, ?, ?)",
          e.key, e.json, now);
      } else {
        this.sql.exec(
          "INSERT OR REPLACE INTO ch_events (channel, key, event_json, created_at) VALUES (?, ?, ?, ?)",
          String(channel), e.key, e.json, now);
      }
      stored++;
    }
    return stored;
  }

  /** 未処理イベント一覧（古い順・上限付き）→ [{key, event_json}] */
  listEvents(limit = POLL_LIMIT, channel = null) {
    this._cleanup();
    if (channel == null) {
      return this.sql.exec(
        "SELECT key, event_json FROM events ORDER BY key LIMIT ?", limit).toArray();
    }
    return this.sql.exec(
      "SELECT key, event_json FROM ch_events WHERE channel = ? ORDER BY key LIMIT ?",
      String(channel), limit).toArray();
  }

  /** 処理済みキー削除 → 受理件数（旧KV版と同じ「有効形式キー数」を返す互換仕様） */
  deleteEvents(keys, channel = null) {
    let deleted = 0;
    for (const key of keys) {
      if (typeof key !== "string" || !key.startsWith(KV_PREFIX)) continue;
      if (channel == null) {
        this.sql.exec("DELETE FROM events WHERE key = ?", key);
      } else {
        this.sql.exec("DELETE FROM ch_events WHERE channel = ? AND key = ?", String(channel), key);
      }
      deleted++;
    }
    return deleted;
  }

  /** 診断記録の保存（署名検証成功時のみ呼ばれる） */
  storeDiag(diagJson, channel = null) {
    this._cleanup();
    const key = `${DIAG_PREFIX}${Date.now()}_${Math.random().toString(36).slice(2, 6)}`;
    if (channel == null) {
      this.sql.exec(
        "INSERT OR REPLACE INTO diag (key, diag_json, created_at) VALUES (?, ?, ?)",
        key, String(diagJson), Date.now());
    } else {
      this.sql.exec(
        "INSERT OR REPLACE INTO ch_diag (channel, key, diag_json, created_at) VALUES (?, ?, ?, ?)",
        String(channel), key, String(diagJson), Date.now());
    }
  }

  /** 診断記録の一覧（新しい順・最大20件）→ [{key, diag_json}] */
  listDiag(limit = DIAG_LIMIT, channel = null) {
    this._cleanup(true); // 1時間掃除を確実に反映
    if (channel == null) {
      return this.sql.exec(
        "SELECT key, diag_json FROM diag ORDER BY key DESC LIMIT ?", limit).toArray();
    }
    return this.sql.exec(
      "SELECT key, diag_json FROM ch_diag WHERE channel = ? ORDER BY key DESC LIMIT ?",
      String(channel), limit).toArray();
  }

  // ---- 登録チャネル用テーブルとレジストリ（同じ "queue" インスタンス内。テーブルは遅延作成）----
  _ensureRegistry() {
    if (this._registryReady) return;
    this.sql.exec(`CREATE TABLE IF NOT EXISTS channels (
      destination TEXT PRIMARY KEY,
      secret TEXT NOT NULL,
      secret_hash TEXT NOT NULL UNIQUE,
      updated_at INTEGER NOT NULL
    )`);
    this.sql.exec(`CREATE TABLE IF NOT EXISTS ch_events (
      channel TEXT NOT NULL,
      key TEXT NOT NULL,
      event_json TEXT NOT NULL,
      created_at INTEGER NOT NULL,
      PRIMARY KEY (channel, key)
    )`);
    this.sql.exec(`CREATE TABLE IF NOT EXISTS ch_diag (
      channel TEXT NOT NULL,
      key TEXT NOT NULL,
      diag_json TEXT NOT NULL,
      created_at INTEGER NOT NULL,
      PRIMARY KEY (channel, key)
    )`);
    this.sql.exec(`CREATE TABLE IF NOT EXISTS probes (
      nonce TEXT PRIMARY KEY,
      destination TEXT NOT NULL,
      secret TEXT NOT NULL,
      created_at INTEGER NOT NULL
    )`);
    this._registryReady = true;
  }

  /** sha256hex(secret) → destination | null（読み取りのみ） */
  lookupByHash(secretHash) {
    this._ensureRegistry();
    const rows = this.sql.exec(
      "SELECT destination FROM channels WHERE secret_hash = ?", String(secretHash)).toArray();
    return rows.length ? rows[0].destination : null;
  }

  /** destination → secret | null（読み取りのみ） */
  lookupSecret(destination) {
    this._ensureRegistry();
    const rows = this.sql.exec(
      "SELECT secret FROM channels WHERE destination = ?", String(destination)).toArray();
    return rows.length ? rows[0].secret : null;
  }

  /** 登録できるか（事前確認。確定時に commitChannel で改めて判定する） */
  canRegister(destination, maxChannels) {
    this._ensureRegistry();
    const exists = this.sql.exec(
      "SELECT 1 FROM channels WHERE destination = ?", String(destination)).toArray().length > 0;
    if (exists) return true;
    const n = this.sql.exec("SELECT COUNT(*) AS n FROM channels").toArray()[0].n;
    return n < maxChannels;
  }

  putProbe(nonce, destination, secret) {
    this._ensureRegistry();
    const now = Date.now();
    this.sql.exec("DELETE FROM probes WHERE created_at < ?", now - PROBE_TTL_MS);
    this.sql.exec(
      "INSERT OR REPLACE INTO probes (nonce, destination, secret, created_at) VALUES (?, ?, ?, ?)",
      String(nonce), String(destination), String(secret), now);
  }

  /** probe の取得（読み取りのみ。未認証の /webhook?probe= から呼ばれる）→ {destination, secret} | null */
  getProbe(nonce) {
    this._ensureRegistry();
    const rows = this.sql.exec(
      "SELECT destination, secret, created_at FROM probes WHERE nonce = ?", String(nonce)).toArray();
    if (!rows.length || rows[0].created_at < Date.now() - PROBE_TTL_MS) return null;
    return { destination: rows[0].destination, secret: rows[0].secret };
  }

  deleteProbe(nonce) {
    this._ensureRegistry();
    this.sql.exec("DELETE FROM probes WHERE nonce = ?", String(nonce));
  }

  /**
   * 登録の確定（上限判定と書込みを 1 回の同期処理で行う。DO は 1 要求ずつ処理するため
   * 2 つの登録が同時に来ても上限を超えない）。
   * → {status: "ok", previousHash} | {status: "full"}
   */
  commitChannel(destination, secret, secretHash, maxChannels) {
    this._ensureRegistry();
    const dest = String(destination);
    const prev = this.sql.exec(
      "SELECT secret_hash FROM channels WHERE destination = ?", dest).toArray();
    if (!prev.length) {
      const n = this.sql.exec("SELECT COUNT(*) AS n FROM channels").toArray()[0].n;
      if (n >= maxChannels) return { status: "full" };
    }
    // 同じ secret が別 destination に残っていれば外す（secret_hash は一意。通常起きない）
    this.sql.exec(
      "DELETE FROM channels WHERE secret_hash = ? AND destination <> ?", String(secretHash), dest);
    this.sql.exec(
      `INSERT INTO channels (destination, secret, secret_hash, updated_at) VALUES (?, ?, ?, ?)
       ON CONFLICT(destination) DO UPDATE SET
         secret = excluded.secret, secret_hash = excluded.secret_hash, updated_at = excluded.updated_at`,
      dest, String(secret), String(secretHash), Date.now());
    return { status: "ok", previousHash: prev.length ? prev[0].secret_hash : null };
  }
}

// ---------------------------------------------------------------------------
// HTTP 層（署名検証・認証は Worker 側。ストレージ操作は DO へ RPC）
// ---------------------------------------------------------------------------
function jsonResponse(status, obj) {
  return new Response(JSON.stringify(obj), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

async function sha256(bytes) {
  return new Uint8Array(await crypto.subtle.digest("SHA-256", bytes));
}

/** 定数時間比較（長さ差の情報も漏らさないよう SHA-256 に落としてから比較） */
async function timingSafeEqualStr(a, b) {
  const enc = new TextEncoder();
  const [ha, hb] = await Promise.all([
    sha256(enc.encode(a)),
    sha256(enc.encode(b)),
  ]);
  let diff = 0;
  for (let i = 0; i < ha.length; i++) diff |= ha[i] ^ hb[i];
  return diff === 0;
}

/** LINE Webhook 署名検証: base64(HMAC-SHA256(secret, body)) === X-Line-Signature */
async function verifyLineSignature(secret, bodyBytes, signature) {
  const key = await crypto.subtle.importKey(
    "raw",
    new TextEncoder().encode(secret),
    { name: "HMAC", hash: "SHA-256" },
    false,
    ["sign"],
  );
  const mac = new Uint8Array(await crypto.subtle.sign("HMAC", key, bodyBytes));
  let bin = "";
  for (const b of mac) bin += String.fromCharCode(b);
  const expected = btoa(bin);
  return timingSafeEqualStr(expected, signature || "");
}

async function sha256Hex(str) {
  const h = await sha256(new TextEncoder().encode(str));
  let out = "";
  for (const b of h) out += b.toString(16).padStart(2, "0");
  return out;
}

function randomHex(nBytes) {
  const a = new Uint8Array(nBytes);
  crypto.getRandomValues(a);
  let out = "";
  for (const b of a) out += b.toString(16).padStart(2, "0");
  return out;
}

function getBearer(request) {
  const auth = request.headers.get("Authorization") || "";
  if (!auth.startsWith("Bearer ")) return "";
  return auth.slice(7).trim();
}

function queueStub(env) {
  return env.RELAY_QUEUE.get(env.RELAY_QUEUE.idFromName(QUEUE_NAME));
}

function lineApiBase(env) {
  // テスト用に上書き可能（既定は本番 LINE API）。値は運用者だけが設定できる環境変数
  return String(env.LINE_API_BASE || DEFAULT_LINE_API_BASE).replace(/\/+$/, "");
}

/**
 * /poll・/ack・/diag の Bearer 認証 → 対象チャネル。
 *   {ok:true, channel:null}   : レガシーチャネル
 *   {ok:true, channel:<dest>} : 登録チャネル
 *   {status}: 401（不明）/ 503（環境シークレット未投入かつ登録にも無い: v2 と同じ応答）
 * 不明な Bearer で起きるのはレジストリの読み取り 1 回だけ（10秒のネガティブキャッシュあり）
 */
async function resolveQueueByBearer(request, env) {
  const bearer = getBearer(request);
  if (env.LINE_CHANNEL_SECRET && (await timingSafeEqualStr(bearer, env.LINE_CHANNEL_SECRET))) {
    return { ok: true, channel: null };
  }
  const unknown = { status: env.LINE_CHANNEL_SECRET ? 401 : 503 };
  if (!isValidChannelSecret(bearer)) return unknown;
  const hash = await sha256Hex(bearer);
  let dest = bearerCache.get(hash);
  if (dest === undefined) {
    dest = await queueStub(env).lookupByHash(hash);
    bearerCache.set(hash, dest || null, dest ? CACHE_TTL_MS : NEG_CACHE_TTL_MS);
  }
  if (!dest) return unknown;
  return { ok: true, channel: dest };
}

/** 登録チャネルの webhook 署名検証。キャッシュの secret で失敗したら必ず引き直して再検証 */
async function verifyRegisteredWebhook(env, destination, bodyBytes, sig) {
  return verifyWithRefresh(
    secretCache, destination,
    (d) => queueStub(env).lookupSecret(d),
    (secret) => verifyLineSignature(secret, bodyBytes, sig),
    CACHE_TTL_MS);
}

async function handleWebhook(request, env) {
  const url = new URL(request.url);
  if (url.searchParams.has("probe")) {
    return handleProbe(request, env, url.searchParams.get("probe"));
  }

  const diag = {
    ts: new Date().toISOString(),
    secretConfigured: !!env.LINE_CHANNEL_SECRET,
    sigPresent: false,
    sigValid: false,
    bodyLen: 0,
    eventCount: 0,
    eventTypes: [],
    storedCount: 0,
    destination: "",   // Bot User ID（宛先チャネルの識別のみ。個人情報ではない）
    ua: request.headers.get("User-Agent") || "",
  };

  const bodyBytes = new Uint8Array(await request.arrayBuffer());
  diag.bodyLen = bodyBytes.length;
  const sig = request.headers.get("X-Line-Signature") || "";
  diag.sigPresent = !!sig;

  let data = null;
  try {
    data = JSON.parse(new TextDecoder().decode(bodyBytes));
  } catch (e) {
    data = null;
  }
  if (data && Array.isArray(data.events)) {
    diag.eventCount = data.events.length;
    diag.eventTypes = data.events.map((ev) =>
      ev && typeof ev === "object" ? String(ev.type || "?") : "?");
    diag.destination = typeof data.destination === "string" ? data.destination : "";
  }

  // 1) レガシーチャネル（環境シークレット）: v2 と同じ経路・同じテーブル
  let verified = false;
  let channel = null;
  if (env.LINE_CHANNEL_SECRET &&
      (await verifyLineSignature(env.LINE_CHANNEL_SECRET, bodyBytes, sig))) {
    verified = true;
  } else {
    // 2) 登録チャネル: destination の登録 secret で検証（形の合わない要求は DO に触れずに 403）
    const dest = data && typeof data === "object" ? data.destination : null;
    if (isValidBotUserId(dest) && isPlausibleSignature(sig) &&
        (await verifyRegisteredWebhook(env, dest, bodyBytes, sig))) {
      verified = true;
      channel = dest;
    }
  }
  // 署名検証成功時のみ診断を記録（第三者連打による枠消費・受信欠落の防止）
  if (!verified) {
    if (!env.LINE_CHANNEL_SECRET) return jsonResponse(503, { error: "secret not configured" });
    return jsonResponse(403, { error: "bad signature" }); // 記録なし
  }
  diag.sigValid = true;
  const stub = queueStub(env);

  if (data === null) {
    // 署名は正しいが JSON 不正（通常起きない）→ LINE への再送を防ぐため 200
    await stub.storeDiag(JSON.stringify(diag), channel);
    return jsonResponse(200, { status: "ok", stored: 0 });
  }

  const events = Array.isArray(data.events) ? data.events : [];
  const entries = [];
  // キーは evt:{ms}_{seq}_{id}。/poll は ORDER BY key（ms→バッチ内seq）のため
  // バックログ一括処理でも 印刷順 = 受信順 が保たれる（同一msでの順序逆転防止）
  const baseTs = Date.now();
  let seq = 0;
  for (const ev of events) {
    // 中継対象: message（text も含む: PC 側の受信履歴記録に必要）と
    // follow / unfollow（友だち追加の自動記録用）。
    // 画像本体は含まれない（messageId のみ。DL は PC が LINE Content API へ直接）
    if (!ev || typeof ev !== "object" || !RELAY_EVENT_TYPES.has(ev.type)) continue;
    const msgId =
      ev.message && ev.message.id
        ? String(ev.message.id)
        : ev.webhookEventId
          ? String(ev.webhookEventId)
          : Math.random().toString(36).slice(2, 10);
    const seqStr = String(seq++).padStart(4, "0");
    entries.push({ key: `${KV_PREFIX}${baseTs}_${seqStr}_${msgId}`, json: JSON.stringify(ev) });
  }
  const stored = entries.length ? await stub.storeEvents(entries, channel) : 0;
  diag.storedCount = stored;
  await stub.storeDiag(JSON.stringify(diag), channel);
  return jsonResponse(200, { status: "ok", stored });
}

/**
 * /webhook?probe=<nonce>: /register が LINE の「Webhook テスト」で送らせる確認要求。
 * 登録候補の secret で署名を検証して 200 / 403 を返すだけ（イベント・診断は保存しない）。
 * 未認証で届くため、形の合わない nonce は DO に触れずに 404。DO は読み取りのみ。
 */
async function handleProbe(request, env, nonce) {
  if (!isValidNonce(nonce)) return jsonResponse(404, { error: "unknown probe" });
  const bodyBytes = new Uint8Array(await request.arrayBuffer());
  const sig = request.headers.get("X-Line-Signature") || "";
  const probe = await queueStub(env).getProbe(nonce);
  if (!probe) return jsonResponse(404, { error: "unknown probe" });
  if (!(await verifyLineSignature(probe.secret, bodyBytes, sig))) {
    return jsonResponse(403, { error: "bad signature" });
  }
  let data = null;
  try {
    data = JSON.parse(new TextDecoder().decode(bodyBytes));
  } catch (e) {
    data = null;
  }
  if (data && typeof data.destination === "string" && data.destination !== probe.destination) {
    return jsonResponse(403, { error: "destination mismatch" });
  }
  return jsonResponse(200, { status: "ok" });
}

async function fetchWithTimeout(url, init) {
  return fetch(url, { ...init, signal: AbortSignal.timeout(LINE_API_TIMEOUT_MS) });
}

/**
 * POST /register {secret, accessToken} → このチャネルを中継に登録（自己登録）
 *   200 {status:"ok", legacy:true}  : 環境シークレットのチャネル（レジストリに書かない）
 *   200 {status:"ok", legacy:false} : 登録（または同じチャネルの Secret 更新）を確定
 *   400 bad_format / 413 too_large  : 本文・形式の誤り
 *   403 token_invalid               : Access Token が LINE に拒否された
 *   403 secret_mismatch             : LINE が実際に署名に使う Secret と違う（登録しない）
 *   502 line_unavailable / probe_inconclusive : 一時失敗（何も確定していない。再試行可）
 *   507 registry_full               : 登録数上限
 * accessToken は保存しない・応答やログに出さない。
 */
async function handleRegister(request, env) {
  const declared = Number(request.headers.get("Content-Length") || "0");
  if (declared > REGISTER_BODY_MAX) return jsonResponse(413, { error: "too_large" });
  const buf = await request.arrayBuffer();
  if (buf.byteLength > REGISTER_BODY_MAX) return jsonResponse(413, { error: "too_large" });
  let body;
  try {
    body = JSON.parse(new TextDecoder().decode(buf));
  } catch (e) {
    return jsonResponse(400, { error: "bad_format" });
  }
  const secret = body && body.secret;
  const accessToken = body && body.accessToken;
  if (!isValidChannelSecret(secret) || !isValidAccessToken(accessToken)) {
    return jsonResponse(400, { error: "bad_format" });
  }

  // レガシーチャネル: 従来キューのまま（レジストリに書かない・LINE も呼ばない）
  if (env.LINE_CHANNEL_SECRET && (await timingSafeEqualStr(secret, env.LINE_CHANNEL_SECRET))) {
    return jsonResponse(200, { status: "ok", legacy: true });
  }

  // probe の宛先は固定値（wrangler.toml [vars] PUBLIC_ORIGIN）から作る。要求の Host 等には依存しない。
  // 未設定・不正なら登録しない（fail-closed）。レガシー経路は上で返しているので影響しない
  const origin = parsePublicOrigin(env.PUBLIC_ORIGIN);
  if (!origin) return jsonResponse(503, { error: "not_configured" });

  const api = lineApiBase(env);
  const authHeader = { Authorization: `Bearer ${accessToken}` };

  // 1) Access Token の所有確認 → Bot User ID
  let destination;
  try {
    const r = await fetchWithTimeout(`${api}/v2/bot/info`, { headers: authHeader });
    const kind = classifyBotInfoStatus(r.status);
    if (kind === "token_invalid") return jsonResponse(403, { error: "token_invalid" });
    if (kind !== "ok") return jsonResponse(502, { error: "line_unavailable" });
    const info = await r.json();
    destination = info && info.userId;
  } catch (e) {
    return jsonResponse(502, { error: "line_unavailable" });
  }
  if (!isValidBotUserId(destination)) return jsonResponse(502, { error: "line_unavailable" });

  const registry = queueStub(env);
  if (!(await registry.canRegister(destination, MAX_CHANNELS))) {
    return jsonResponse(507, { error: "registry_full" });
  }

  // 2) Secret の確認: LINE に自分の /webhook?probe=<nonce> へ署名付きテスト要求を送らせる
  const nonce = randomHex(16);
  const endpoint = `${origin}/webhook?probe=${nonce}`;
  await registry.putProbe(nonce, destination, secret);
  let verdict;
  try {
    const r = await fetchWithTimeout(`${api}/v2/bot/channel/webhook/test`, {
      method: "POST",
      headers: { ...authHeader, "Content-Type": "application/json" },
      body: JSON.stringify({ endpoint }),
    });
    let j = null;
    try {
      j = await r.json();
    } catch (e) {
      j = null;
    }
    verdict = classifyProbeResult(r.status, j);
  } catch (e) {
    verdict = "inconclusive";
  } finally {
    try {
      await registry.deleteProbe(nonce);
    } catch (e) {
      // 残っても PROBE_TTL_MS 後に掃除される
    }
  }
  if (verdict === "mismatch") return jsonResponse(403, { error: "secret_mismatch" });
  if (verdict !== "verified") return jsonResponse(502, { error: "probe_inconclusive" });

  // 3) 確定（probe で検証したのと同じ secret を書く）
  const secretHash = await sha256Hex(secret);
  const res = await registry.commitChannel(destination, secret, secretHash, MAX_CHANNELS);
  if (res.status === "full") return jsonResponse(507, { error: "registry_full" });
  // この isolate のキャッシュを即時更新（他の isolate は TTL 内に追随。webhook は引き直しで追随）
  if (res.previousHash && res.previousHash !== secretHash) bearerCache.delete(res.previousHash);
  bearerCache.set(secretHash, destination, CACHE_TTL_MS);
  secretCache.set(destination, secret, CACHE_TTL_MS);
  return jsonResponse(200, { status: "ok", legacy: false });
}

async function handlePoll(request, env) {
  const auth = await resolveQueueByBearer(request, env);
  if (!auth.ok) {
    return jsonResponse(auth.status, {
      error: auth.status === 503 ? "secret not configured" : "unauthorized",
    });
  }
  const rows = await queueStub(env).listEvents(POLL_LIMIT, auth.channel);
  const events = [];
  for (const row of rows) {
    try {
      events.push({ key: row.key, event: JSON.parse(row.event_json) });
    } catch (e) {
      // 壊れたエントリは返さない（7日掃除で自然消滅）
    }
  }
  return jsonResponse(200, { events });
}

async function handleAck(request, env) {
  const auth = await resolveQueueByBearer(request, env);
  if (!auth.ok) {
    return jsonResponse(auth.status, {
      error: auth.status === 503 ? "secret not configured" : "unauthorized",
    });
  }
  let body;
  try {
    body = await request.json();
  } catch (e) {
    return jsonResponse(400, { error: "invalid json" });
  }
  const keys = Array.isArray(body && body.keys) ? body.keys : [];
  const deleted = keys.length ? await queueStub(env).deleteEvents(keys, auth.channel) : 0;
  return jsonResponse(200, { deleted });
}

async function handleDiag(request, env) {
  const auth = await resolveQueueByBearer(request, env);
  if (!auth.ok) {
    return jsonResponse(auth.status, {
      error: auth.status === 503 ? "secret not configured" : "unauthorized",
    });
  }
  const rows = await queueStub(env).listDiag(DIAG_LIMIT, auth.channel);
  const diagnostics = [];
  for (const row of rows) {
    try {
      diagnostics.push({ key: row.key, diag: JSON.parse(row.diag_json) });
    } catch (e) {
      // 壊れたエントリは無視
    }
  }
  return jsonResponse(200, { diagnostics });
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    if (url.pathname === "/webhook" && request.method === "POST") {
      return handleWebhook(request, env);
    }
    if (url.pathname === "/register" && request.method === "POST") {
      return handleRegister(request, env);
    }
    if (url.pathname === "/poll" && request.method === "GET") {
      return handlePoll(request, env);
    }
    if (url.pathname === "/ack" && request.method === "POST") {
      return handleAck(request, env);
    }
    if (url.pathname === "/diag" && request.method === "GET") {
      return handleDiag(request, env); // 診断（Bearer認証必須）
    }
    // 上記以外は全拒否（認証なしで到達できるのは /webhook と /register のみ）
    return jsonResponse(404, { error: "not found" });
  },
};

