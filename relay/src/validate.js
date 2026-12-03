/**
 * line-print-relay の純粋関数（node --test で単体検査する。cloudflare:workers に依存しない）
 *
 * 形式チェックは「明らかなゴミを LINE API や DO に届く前に落とす」ためのもの。
 * LINE の仕様を断定しすぎない（Channel Secret は実測 32 桁 hex だが、英数字 16〜128 を許す）。
 * JS の正規表現の `$` は m フラグなしなら入力末尾のみに一致する（末尾改行を許さない）。
 */

/** Channel Secret: 英数字のみ 16〜128 文字 */
export function isValidChannelSecret(s) {
  return typeof s === "string" && /^[A-Za-z0-9]{16,128}$/.test(s);
}

/** Channel Access Token: 20〜2048 文字、base64/JWT で使う文字のみ（空白・改行・制御文字は不可） */
export function isValidAccessToken(t) {
  return typeof t === "string" && /^[A-Za-z0-9+/=._~-]{20,2048}$/.test(t);
}

/** Bot User ID（Webhook の destination / bot info の userId）: U + 小文字 hex 32 桁（LINE 仕様） */
export function isValidBotUserId(d) {
  return typeof d === "string" && /^U[0-9a-f]{32}$/.test(d);
}

/** X-Line-Signature の形: base64(HMAC-SHA256) = 43 文字 + "=" */
export function isPlausibleSignature(sig) {
  return typeof sig === "string" && /^[A-Za-z0-9+/]{43}=$/.test(sig);
}

/** 登録確認用 probe の nonce: 小文字 hex 32 桁 */
export function isValidNonce(n) {
  return typeof n === "string" && /^[0-9a-f]{32}$/.test(n);
}

/**
 * PUBLIC_ORIGIN（この Worker の公開 URL の origin。probe の宛先に使う）の検査 → origin 文字列 | null
 * 許すのは「スキーム + ホスト(+ポート)」だけ（末尾 "/" は可）。パス・クエリ・断片・認証情報は不可。
 * http は 127.0.0.1 / localhost のみ（ローカル検査用）。それ以外は https 必須
 */
export function parsePublicOrigin(v) {
  if (typeof v !== "string" || !v || v !== v.trim()) return null;
  let u;
  try {
    u = new URL(v);
  } catch (e) {
    return null;
  }
  if (u.username || u.password || u.search || u.hash) return null;
  if (u.pathname !== "/" || /[?#]/.test(v)) return null;
  if (v.replace(/\/$/, "") !== u.origin) return null;   // 大文字・既定ポート表記などの別名を拒否
  if (u.protocol === "https:") return u.origin;
  if (u.protocol === "http:" && (u.hostname === "127.0.0.1" || u.hostname === "localhost")) return u.origin;
  return null;
}

/**
 * LINE GET /v2/bot/info の HTTP ステータスの分類
 *   ok            : 200
 *   token_invalid : 400/401/403/404 等の 4xx（429 を除く）→ 再試行しても直らない
 *   unavailable   : 429・5xx・その他 → 一時失敗（アプリが間隔を空けて再試行）
 */
export function classifyBotInfoStatus(status) {
  if (status === 200) return "ok";
  if (status >= 400 && status < 500 && status !== 408 && status !== 429) return "token_invalid";
  return "unavailable";
}

/**
 * LINE POST /v2/bot/channel/webhook/test の結果の分類
 *   verified     : HTTP 200 かつ success === true（LINE が今の Secret で署名した要求を、
 *                  登録候補の Secret で検証できた）
 *   mismatch     : HTTP 200 かつ success === false かつ statusCode === 403
 *                  （probe 側が署名不一致で 403 を返した = 候補 Secret が違う）
 *   inconclusive : それ以外（LINE 側の失敗・到達不能・想定外の応答）→ 確定もしない・拒否もしない
 */
export function classifyProbeResult(httpStatus, body) {
  if (httpStatus !== 200 || !body || typeof body !== "object") return "inconclusive";
  if (body.success === true) return "verified";
  if (body.success === false && body.statusCode === 403) return "mismatch";
  return "inconclusive";
}

/**
 * 登録チャネルの webhook 署名検証（キャッシュ付き）。
 * キャッシュの secret で検証に失敗したら、必ずレジストリを引き直して再検証する。
 * （別の isolate で Secret が再登録された直後でも、新 Secret の webhook を 403 で取りこぼさない）
 *   cache   : TtlCache（destination → secret）
 *   lookup  : async (destination) => secret | null   （レジストリ読み取り）
 *   verify  : async (secret) => boolean               （署名検証）
 */
export async function verifyWithRefresh(cache, destination, lookup, verify, ttlMs) {
  const cached = cache.get(destination);
  if (cached && (await verify(cached))) return true;
  const fresh = await lookup(destination);
  if (!fresh) {
    cache.delete(destination);
    return false;
  }
  cache.set(destination, fresh, ttlMs);
  if (fresh === cached) return false;   // 同じ secret で既に失敗済み
  return verify(fresh);
}

/**
 * isolate 内の小さな TTL キャッシュ（Map の挿入順で古いものから捨てる）。
 * now は差し替え可能（テスト用）。値に undefined は入れない。
 */
export class TtlCache {
  constructor(maxEntries, now = () => Date.now()) {
    this.max = maxEntries;
    this.now = now;
    this.map = new Map();
  }

  /** 期限内なら値、期限切れ・無しなら undefined */
  get(key) {
    const e = this.map.get(key);
    if (!e) return undefined;
    if (e.exp <= this.now()) {
      this.map.delete(key);
      return undefined;
    }
    return e.value;
  }

  set(key, value, ttlMs) {
    if (this.map.has(key)) this.map.delete(key);
    while (this.map.size >= this.max) {
      const oldest = this.map.keys().next().value;
      this.map.delete(oldest);
    }
    this.map.set(key, { value, exp: this.now() + ttlMs });
  }

  delete(key) {
    this.map.delete(key);
  }

  get size() {
    return this.map.size;
  }
}
