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

// ---------------------------------------------------------------------------
// 一時診断機能（障害調査用。原因特定後に撤去予定）
// /webhook 到達を署名検証の成否に関わらず常に記録する。
// 個人情報（userId・メッセージ内容）は記録しない。
// ---------------------------------------------------------------------------
const DIAG_PREFIX = "diag:";
const DIAG_TTL_SECONDS = 3600; // 1時間

async function saveDiag(env, diag) {
  try {
    const key = `${DIAG_PREFIX}${Date.now()}_${Math.random().toString(36).slice(2, 6)}`;
    await env.EVENTS.put(key, JSON.stringify(diag), {
      expirationTtl: DIAG_TTL_SECONDS,
    });
  } catch (e) {
    // 診断記録の失敗で本処理を止めない
  }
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

  // body は署名検証の成否に関わらず（安全に）パースして種別だけ記録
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

  // 署名検証成功時のみ診断を記録する。
  // （不正署名・secret未設定でも書き込むと、第三者の /webhook 連打で
  //   KV 無料枠 1,000 writes/日 を枯渇させられ、正規イベントの保存失敗
  //   = 受信欠落につながるため。診断の主目的「LINEが配送したか」は維持される）
  if (!env.LINE_CHANNEL_SECRET) {
    return jsonResponse(503, { error: "secret not configured" });
  }

  diag.sigValid = await verifyLineSignature(env.LINE_CHANNEL_SECRET, bodyBytes, sig);
  if (!diag.sigValid) {
    return jsonResponse(403, { error: "bad signature" }); // 記録なし
  }

  if (data === null) {
    // 署名は正しいが JSON 不正（通常起きない）→ LINE への再送を防ぐため 200
    await saveDiag(env, diag);
    return jsonResponse(200, { status: "ok", stored: 0 });
  }

  const events = Array.isArray(data.events) ? data.events : [];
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
  diag.storedCount = stored;
  await saveDiag(env, diag);
  return jsonResponse(200, { status: "ok", stored });
}

async function handleDiag(request, env) {
  if (!env.LINE_CHANNEL_SECRET) {
    return jsonResponse(503, { error: "secret not configured" });
  }
  if (!(await checkBearer(request, env.LINE_CHANNEL_SECRET))) {
    return jsonResponse(401, { error: "unauthorized" });
  }
  const list = await env.EVENTS.list({ prefix: DIAG_PREFIX, limit: 100 });
  // キーは diag:<ms>_<rand> → 辞書順 ≒ 時系列。新しい順に最大20件
  const keys = list.keys.map((k) => k.name).sort().reverse().slice(0, 20);
  const diagnostics = [];
  for (const name of keys) {
    const v = await env.EVENTS.get(name);
    if (v === null) continue;
    try {
      diagnostics.push({ key: name, diag: JSON.parse(v) });
    } catch (e) {
      // 壊れたエントリは無視
    }
  }
  return jsonResponse(200, { diagnostics });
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
    if (url.pathname === "/diag" && request.method === "GET") {
      return handleDiag(request, env); // 一時診断（Bearer認証必須）
    }
    // 上記以外は全拒否（認証なしで到達できるのは /webhook のみ）
    return jsonResponse(404, { error: "not found" });
  },
};
