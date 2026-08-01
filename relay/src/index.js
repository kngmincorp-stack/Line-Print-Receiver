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
 *   - 画像本体は一切通さない・保存しない。イベント JSON のみ + 24h で掃除
 *   - 比較は全て SHA-256 ハッシュ後の定数時間比較
 */

import { DurableObject } from "cloudflare:workers";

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
  }

  /** イベント保存: entries = [{key, json}] → 保存件数 */
  storeEvents(entries) {
    this._cleanup();
    const now = Date.now();
    let stored = 0;
    for (const e of entries) {
      if (!e || typeof e.key !== "string" || typeof e.json !== "string") continue;
      this.sql.exec(
        "INSERT OR REPLACE INTO events (key, event_json, created_at) VALUES (?, ?, ?)",
        e.key, e.json, now);
      stored++;
    }
    return stored;
  }

  /** 未処理イベント一覧（古い順・上限付き）→ [{key, event_json}] */
  listEvents(limit = POLL_LIMIT) {
    this._cleanup();
    return this.sql.exec(
      "SELECT key, event_json FROM events ORDER BY key LIMIT ?", limit).toArray();
  }

  /** 処理済みキー削除 → 受理件数（旧KV版と同じ「有効形式キー数」を返す互換仕様） */
  deleteEvents(keys) {
    let deleted = 0;
    for (const key of keys) {
      if (typeof key !== "string" || !key.startsWith(KV_PREFIX)) continue;
      this.sql.exec("DELETE FROM events WHERE key = ?", key);
      deleted++;
    }
    return deleted;
  }

  /** 診断記録の保存（署名検証成功時のみ呼ばれる） */
  storeDiag(diagJson) {
    this._cleanup();
    const key = `${DIAG_PREFIX}${Date.now()}_${Math.random().toString(36).slice(2, 6)}`;
    this.sql.exec(
      "INSERT OR REPLACE INTO diag (key, diag_json, created_at) VALUES (?, ?, ?)",
      key, String(diagJson), Date.now());
  }

  /** 診断記録の一覧（新しい順・最大20件）→ [{key, diag_json}] */
  listDiag(limit = DIAG_LIMIT) {
    this._cleanup(true); // 1時間掃除を確実に反映
    return this.sql.exec(
      "SELECT key, diag_json FROM diag ORDER BY key DESC LIMIT ?", limit).toArray();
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

/** /poll・/ack・/diag 用の Bearer 認証（値は channel_secret 兼用） */
async function checkBearer(request, secret) {
  const auth = request.headers.get("Authorization") || "";
  if (!auth.startsWith("Bearer ")) return false;
  return timingSafeEqualStr(auth.slice(7).trim(), secret);
}

function queueStub(env) {
  return env.RELAY_QUEUE.get(env.RELAY_QUEUE.idFromName("queue"));
}

async function handleWebhook(request, env) {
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

  // 署名検証成功時のみ診断を記録（第三者連打による枠消費・受信欠落の防止）
  if (!env.LINE_CHANNEL_SECRET) {
    return jsonResponse(503, { error: "secret not configured" });
  }
  diag.sigValid = await verifyLineSignature(env.LINE_CHANNEL_SECRET, bodyBytes, sig);
  if (!diag.sigValid) {
    return jsonResponse(403, { error: "bad signature" }); // 記録なし
  }

  const stub = queueStub(env);

  if (data === null) {
    // 署名は正しいが JSON 不正（通常起きない）→ LINE への再送を防ぐため 200
    await stub.storeDiag(JSON.stringify(diag));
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
  const stored = entries.length ? await stub.storeEvents(entries) : 0;
  diag.storedCount = stored;
  await stub.storeDiag(JSON.stringify(diag));
  return jsonResponse(200, { status: "ok", stored });
}

async function handlePoll(request, env) {
  if (!env.LINE_CHANNEL_SECRET) {
    return jsonResponse(503, { error: "secret not configured" });
  }
  if (!(await checkBearer(request, env.LINE_CHANNEL_SECRET))) {
    return jsonResponse(401, { error: "unauthorized" });
  }
  const rows = await queueStub(env).listEvents(POLL_LIMIT);
  const events = [];
  for (const row of rows) {
    try {
      events.push({ key: row.key, event: JSON.parse(row.event_json) });
    } catch (e) {
      // 壊れたエントリは返さない（24h掃除で自然消滅）
    }
  }
  return jsonResponse(200, { events });
}

async function handleAck(request, env) {
  if (!env.LINE_CHANNEL_SECRET) {
    return jsonResponse(503, { error: "secret not configured" });
  }
  if (!(await checkBearer(request, env.LINE_CHANNEL_SECRET))) {
    return jsonResponse(401, { error: "unauthorized" });
  }
  let body;
  try {
    body = await request.json();
  } catch (e) {
    return jsonResponse(400, { error: "invalid json" });
  }
  const keys = Array.isArray(body && body.keys) ? body.keys : [];
  const deleted = keys.length ? await queueStub(env).deleteEvents(keys) : 0;
  return jsonResponse(200, { deleted });
}

async function handleDiag(request, env) {
  if (!env.LINE_CHANNEL_SECRET) {
    return jsonResponse(503, { error: "secret not configured" });
  }
  if (!(await checkBearer(request, env.LINE_CHANNEL_SECRET))) {
    return jsonResponse(401, { error: "unauthorized" });
  }
  const rows = await queueStub(env).listDiag(DIAG_LIMIT);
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
    if (url.pathname === "/poll" && request.method === "GET") {
      return handlePoll(request, env);
    }
    if (url.pathname === "/ack" && request.method === "POST") {
      return handleAck(request, env);
    }
    if (url.pathname === "/diag" && request.method === "GET") {
      return handleDiag(request, env); // 診断（Bearer認証必須）
    }
    // 上記以外は全拒否（認証なしで到達できるのは /webhook のみ）
    return jsonResponse(404, { error: "not found" });
  },
};
