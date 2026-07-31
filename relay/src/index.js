/**
 * line-print-relay — LINE Webhook 中継 Worker (LINE Print Receiver v1.1.0)
 *
 * 薬局PCに ngrok を入れずに LINE Webhook を受信するための中継。
 *
 *   POST /webhook : LINE Platform からの Webhook。X-Line-Signature を
 *                   HMAC-SHA256 (鍵 = LINE_CHANNEL_SECRET) で検証し、
 *                   message イベントのみ KV へ保存 (TTL 24h) → 即 200。
 *   GET  /poll    : PC アプリのポーリング。Bearer <channel_secret> 認証。
 *                   未処理イベント一覧 (上限100) を返す。
 *   POST /ack     : 同認証。処理済みキーを KV から削除。
 *
 * セキュリティ設計:
 *   - 認証なしで到達できるのは /webhook のみ（LINE 署名必須。不一致 403）
 *   - 秘密はコードに埋め込まない（wrangler secret LINE_CHANNEL_SECRET のみ）
 *   - 画像本体は一切通さない・保存しない。KV にはイベント JSON のみ + TTL 24h
 *   - 比較は全て SHA-256 ハッシュ後の定数時間比較
 */

const KV_PREFIX = "evt:";
const KV_TTL_SECONDS = 86400; // 24h
const POLL_LIMIT = 100;
const RELAY_EVENT_TYPES = new Set(["message", "follow", "unfollow"]);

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

/** /poll・/ack 用の Bearer 認証（値は channel_secret 兼用。新しい鍵は作らない） */
async function checkBearer(request, secret) {
  const auth = request.headers.get("Authorization") || "";
  if (!auth.startsWith("Bearer ")) return false;
  return timingSafeEqualStr(auth.slice(7).trim(), secret);
}

async function handleWebhook(request, env) {
  if (!env.LINE_CHANNEL_SECRET) {
    return jsonResponse(503, { error: "secret not configured" });
  }
  const bodyBytes = new Uint8Array(await request.arrayBuffer());
  const sig = request.headers.get("X-Line-Signature") || "";
  const ok = await verifyLineSignature(env.LINE_CHANNEL_SECRET, bodyBytes, sig);
  if (!ok) {
    return jsonResponse(403, { error: "bad signature" });
  }

  let data;
  try {
    data = JSON.parse(new TextDecoder().decode(bodyBytes));
  } catch (e) {
    // 署名は正しいが JSON 不正（通常起きない）→ LINE への再送を防ぐため 200
    return jsonResponse(200, { status: "ok", stored: 0 });
  }

  const events = Array.isArray(data && data.events) ? data.events : [];
  let stored = 0;
  for (const ev of events) {
    // 中継対象: message（text も含む: PC 側の受信履歴記録に必要）と
    // follow / unfollow（v1.2.0: 友だち追加の自動記録用）。
    // 画像本体は含まれない（messageId のみ。DL は PC が LINE Content API へ直接）
    if (!ev || typeof ev !== "object" || !RELAY_EVENT_TYPES.has(ev.type)) continue;
    const msgId =
      ev.message && ev.message.id
        ? String(ev.message.id)
        : ev.webhookEventId
          ? String(ev.webhookEventId)
          : Math.random().toString(36).slice(2, 10);
    const key = `${KV_PREFIX}${Date.now()}_${msgId}`;
    await env.EVENTS.put(key, JSON.stringify(ev), {
      expirationTtl: KV_TTL_SECONDS,
    });
    stored++;
  }
  return jsonResponse(200, { status: "ok", stored });
}

async function handlePoll(request, env) {
  if (!env.LINE_CHANNEL_SECRET) {
    return jsonResponse(503, { error: "secret not configured" });
  }
  if (!(await checkBearer(request, env.LINE_CHANNEL_SECRET))) {
    return jsonResponse(401, { error: "unauthorized" });
  }
  const list = await env.EVENTS.list({ prefix: KV_PREFIX, limit: POLL_LIMIT });
  const events = [];
  for (const k of list.keys) {
    const v = await env.EVENTS.get(k.name);
    if (v === null) continue;
    try {
      events.push({ key: k.name, event: JSON.parse(v) });
    } catch (e) {
      await env.EVENTS.delete(k.name); // 壊れたエントリは除去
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
  let deleted = 0;
  for (const key of keys) {
    if (typeof key !== "string" || !key.startsWith(KV_PREFIX)) continue;
    await env.EVENTS.delete(key);
    deleted++;
  }
  return jsonResponse(200, { deleted });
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
    // 上記以外は全拒否（認証なしで到達できるのは /webhook のみ）
    return jsonResponse(404, { error: "not found" });
  },
};
