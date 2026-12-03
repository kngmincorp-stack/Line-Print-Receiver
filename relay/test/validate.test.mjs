// node --test relay/test  で実行（依存パッケージなし）
import test from "node:test";
import assert from "node:assert/strict";
import {
  isValidChannelSecret, isValidAccessToken, isValidBotUserId,
  isPlausibleSignature, isValidNonce, classifyBotInfoStatus,
  classifyProbeResult, TtlCache, verifyWithRefresh, parsePublicOrigin,
} from "../src/validate.js";

test("PUBLIC_ORIGIN: 許す（過小マッチ防止）", () => {
  const P = "https://line-print-relay.omotenashi-ph.workers.dev";
  assert.equal(parsePublicOrigin(P), P);
  assert.equal(parsePublicOrigin(P + "/"), P);
  assert.equal(parsePublicOrigin("https://relay.example.com:8443"), "https://relay.example.com:8443");
  assert.equal(parsePublicOrigin("http://127.0.0.1:8787"), "http://127.0.0.1:8787");
  assert.equal(parsePublicOrigin("http://localhost:8787"), "http://localhost:8787");
});

test("PUBLIC_ORIGIN: 拒否（過剰マッチ防止・fail-closed）", () => {
  for (const v of [
    undefined, null, "", 123,
    "line-print-relay.omotenashi-ph.workers.dev",           // スキームなし
    "http://line-print-relay.omotenashi-ph.workers.dev",    // 公開ホストの http
    "https://relay.example.com/webhook",                    // パス付き
    "https://relay.example.com?x=1",                        // クエリ
    "https://relay.example.com#a",                          // 断片
    "https://user:pw@relay.example.com",                    // 認証情報
    " https://relay.example.com",                           // 前空白
    "https://relay.example.com\n",                          // 末尾改行
    "https://RELAY.example.com",                            // 大文字（正規形でない別名）
    "https://relay.example.com:443",                        // 既定ポート表記の別名
    "ftp://relay.example.com",
    "http://127.0.0.1.evil.example:8787",                   // ローカル名の部分一致
    "javascript:alert(1)",
  ]) assert.equal(parsePublicOrigin(v), null, String(v));
});

test("verifyWithRefresh: 別 isolate で再登録 → 古いキャッシュでも新 Secret の webhook を通す", async () => {
  const cache = new TtlCache(10);
  cache.set("D", "OLD", 60_000);                       // この isolate は旧 Secret を覚えている
  const registry = { D: "NEW" };                        // 別 isolate で再登録済み
  let lookups = 0;
  const lookup = async (d) => { lookups++; return registry[d] || null; };
  const signedWithNew = async (s) => s === "NEW";
  assert.equal(await verifyWithRefresh(cache, "D", lookup, signedWithNew, 60_000), true);
  assert.equal(lookups, 1);
  assert.equal(cache.get("D"), "NEW");                   // キャッシュも更新
  // 次からは DO を引かずに通る
  assert.equal(await verifyWithRefresh(cache, "D", lookup, signedWithNew, 60_000), true);
  assert.equal(lookups, 1);
});

test("verifyWithRefresh: 偽署名・未登録は false、キャッシュ無しでも引く", async () => {
  const cache = new TtlCache(10);
  let lookups = 0;
  const lookup = async (d) => { lookups++; return d === "D" ? "S" : null; };
  const never = async () => false;
  assert.equal(await verifyWithRefresh(cache, "D", lookup, never, 1000), false);   // 偽署名
  assert.equal(await verifyWithRefresh(cache, "X", lookup, never, 1000), false);   // 未登録
  assert.equal(cache.get("X"), undefined);                                         // 不明は覚えない
  assert.equal(await verifyWithRefresh(cache, "D", lookup, async (s) => s === "S", 1000), true);
  assert.equal(lookups, 2);                                                        // キャッシュ命中
  // 登録が消えたらキャッシュも消す
  cache.set("Z", "S", 1000);
  assert.equal(await verifyWithRefresh(cache, "Z", lookup, never, 1000), false);
  assert.equal(cache.get("Z"), undefined);
});

const HEX32 = "0123456789abcdef0123456789abcdef";

test("Channel Secret: 許すべきもの（過小マッチ防止）", () => {
  for (const s of [
    HEX32,                       // 実測形式
    HEX32.toUpperCase(),         // 大文字 hex
    "a".repeat(16),              // 下限
    "Z9".repeat(64),             // 上限 128
    "abcDEF0123456789xyz",       // 英数字混在（仕様変更への余裕）
  ]) assert.equal(isValidChannelSecret(s), true, s);
});

test("Channel Secret: 拒否すべきもの（過剰マッチ防止）", () => {
  for (const s of [
    "", "a".repeat(15), "a".repeat(129),
    HEX32 + "\n",                // 末尾改行
    " " + HEX32,                 // 前空白
    HEX32.slice(0, 16) + " " + HEX32.slice(16), // 途中空白
    HEX32.slice(0, 31) + "０",   // 全角数字
    HEX32.slice(0, 16) + "​" + HEX32.slice(16), // ゼロ幅
    HEX32 + "-",                 // 記号
    null, undefined, 12345678901234567890, ["a".repeat(32)],
  ]) assert.equal(isValidChannelSecret(s), false, String(s));
});

test("Access Token: 許す/拒否", () => {
  const longLived = "Abc+/=" + "x".repeat(160);
  const jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjMifQ.abc_def-ghi";
  for (const t of [longLived, jwt, "a".repeat(20), "a".repeat(2048), "tok~en.with_all-chars+/=AAAA"])
    assert.equal(isValidAccessToken(t), true, t);
  for (const t of ["", "a".repeat(19), "a".repeat(2049), "a".repeat(30) + "\n",
    "Bearer " + "a".repeat(30), "a".repeat(30) + "あ", "a".repeat(15) + "​" + "a".repeat(15),
    "a".repeat(30) + "\"", null, 42])
    assert.equal(isValidAccessToken(t), false, String(t));
});

test("Bot User ID: 許す/拒否", () => {
  for (const d of ["U" + HEX32, "U" + "0".repeat(32), "U" + "f".repeat(32),
    "U" + "a1".repeat(16), "U" + "9".repeat(32)])
    assert.equal(isValidBotUserId(d), true, d);
  for (const d of ["", "U" + HEX32.toUpperCase(), "u" + HEX32, "C" + HEX32, "U" + HEX32 + "0",
    "U" + HEX32.slice(1), "U" + HEX32 + "\n", " U" + HEX32, "U" + HEX32.slice(0, 31) + "g",
    "../U" + HEX32, null])
    assert.equal(isValidBotUserId(d), false, String(d));
});

test("署名の形: 許す/拒否", () => {
  const ok = "A".repeat(43) + "=";
  for (const s of [ok, "a+/" + "9".repeat(40) + "=", "/".repeat(43) + "=", "+".repeat(43) + "=",
    "Zz09".repeat(10) + "abc="])
    assert.equal(isPlausibleSignature(s), true, s);
  for (const s of ["", "A".repeat(44), "A".repeat(42) + "==", "A".repeat(43) + "=\n",
    "A".repeat(43) + "-", "A".repeat(42) + "_=", " " + ok, ok + ok, null, "A".repeat(43)])
    assert.equal(isPlausibleSignature(s), false, String(s));
});

test("nonce: 許す/拒否", () => {
  for (const n of [HEX32, "0".repeat(32), "f".repeat(32), "a".repeat(32), "9".repeat(32)])
    assert.equal(isValidNonce(n), true);
  for (const n of ["", HEX32.toUpperCase(), HEX32 + "0", HEX32.slice(1), HEX32 + "\n", "g".repeat(32), null])
    assert.equal(isValidNonce(n), false, String(n));
});

test("bot info ステータス分類", () => {
  assert.equal(classifyBotInfoStatus(200), "ok");
  for (const s of [400, 401, 403, 404]) assert.equal(classifyBotInfoStatus(s), "token_invalid", String(s));
  for (const s of [408, 429, 500, 502, 503, 0, 201, 302]) assert.equal(classifyBotInfoStatus(s), "unavailable", String(s));
});

test("probe 結果分類: verified は success===true の 200 のみ", () => {
  assert.equal(classifyProbeResult(200, { success: true, statusCode: 200 }), "verified");
  assert.equal(classifyProbeResult(200, { success: false, statusCode: 403 }), "mismatch");
  // 判定を確定させないもの
  for (const [st, b] of [
    [200, { success: false, statusCode: 0, reason: "COULD_NOT_CONNECT" }],
    [200, { success: false, statusCode: 404 }],   // probe 不明（DO 不整合など）
    [200, { success: false, statusCode: 500 }],
    [200, { success: false, statusCode: "403" }],  // 型違いは確定しない
    [200, { success: "true" }],
    [200, null], [200, "ok"],
    [429, { success: true }], [500, { success: true }], [401, { success: false, statusCode: 403 }],
  ]) assert.equal(classifyProbeResult(st, b), "inconclusive", JSON.stringify([st, b]));
});

test("TtlCache: 期限・上限・上書き", () => {
  let t = 1000;
  const c = new TtlCache(3, () => t);
  c.set("a", 1, 100);
  assert.equal(c.get("a"), 1);
  t = 1100;
  assert.equal(c.get("a"), undefined);  // 期限ちょうどで失効
  c.set("a", 1, 100); c.set("b", 2, 100); c.set("c", 3, 100); c.set("d", 4, 100);
  assert.equal(c.size, 3);
  assert.equal(c.get("a"), undefined);  // 最古が追い出される
  assert.equal(c.get("d"), 4);
  c.set("b", 22, 100);                  // 上書きで最新扱い
  c.set("e", 5, 100);
  assert.equal(c.get("b"), 22);
  assert.equal(c.get("c"), undefined);
  c.delete("b");
  assert.equal(c.get("b"), undefined);
  c.set("n", null, 50);                 // null（ネガティブ）は値として保持
  assert.equal(c.get("n"), null);
});
