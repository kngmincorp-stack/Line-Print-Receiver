# LINE Print Receiver

LINEで画像を受信すると「保存 → カラー印刷 → 薬師丸用フォルダへコピー → 定型文自動返信」を
自動で行うWindowsアプリ。送信者（LINEアカウント）毎に保存先・印刷部数・返信文を振り分けできます。

## 処理フロー（1画像あたり）

```
画像受信 → 保存先決定（登録アカウント→個別 / 未登録→全体設定）→ 保存
→ カラー印刷（部数はアカウント毎）
→ 印刷後（成功/失敗に関わらず）: 薬師丸用フォルダへコピー（設定時のみ）
→ 定型文返信（設定時のみ。画像受信時のみ送信）
```

- テキスト・スタンプ・動画など画像以外の受信では、印刷も返信も一切行いません。
- 印刷失敗・返信失敗は個別にログへ記録され、他の工程は止まりません。

## 営業時間外の返信繰り延べ（v1.2.0〜）

「営業時間」タブで曜日毎の営業ON/OFFと開始/終了時刻を設定できます
（デフォルト: 月〜土 9:00〜18:00、日曜休み）。

- 営業時間外に届いた画像: **保存・印刷・薬師丸コピーは即実行**、定型文返信だけを
  保留キューに入れ、翌営業日（営業時間開始後）にまとめて送信します
- 同じ相手への同一文面は **1通に集約**（夜間に複数枚届いても重複送信しない）
- 保留から7日を超えた返信は送信せず破棄（ログに記録）
- 返信文が空欄のアカウント（職員など）は返信もキュー投入も行いません

**メッセージ枠のご注意**: 営業時間内の即時返信（Reply API）は無料・無制限ですが、
保留分の送信（Push API）は **無料プランの月200通枠を消費** します。

## 友だち一覧からのアカウント登録（v1.2.0〜）

アカウント追加ダイアログの「友だち一覧から取得」ボタンで、友だち登録済みの
アカウントを一覧に読み込んで選択できます（表示名は自動解決）。

- この機能は **LINE認証済みアカウント限定** です（未認証は案内が表示されます。
  その場合は相手に一度メッセージを送ってもらうと受信履歴に自動記録されます）
- 新規の友だち追加（follow）は自動で受信履歴に記録されます（印刷・返信は発火しません）

## 受信方式（v1.1.0〜）

| 方式 | 追加ソフト | 仕組み |
|---|---|---|
| **中継サーバー方式**（推奨・デフォルト） | 不要 | Cloudflare Worker がLINE Webhookを受け、アプリが3秒間隔で取得（at-least-once + 二重印刷防止） |
| ngrok方式（従来） | ngrok Auth Token | PCに直接トンネルを張って受信 |

中継サーバーはイベント情報（送信者ID・メッセージID等のJSON）のみを最大24時間保持し、
**画像本体は一切通過・保存しません**（PCがLINEサーバーから直接ダウンロード）。

## 薬局PC向けセットアップ（中継サーバー方式・ngrok不要）

1. `LinePrintReceiver.zip` を展開し `LinePrintReceiver.exe` を起動
2. 「LINE API設定」タブに **Channel Secret** と **Channel Access Token** を貼り付け
3. 「全体設定」タブで保存先フォルダ・プリンターを設定
4. 「起動」ボタンを押す — 以上で完了（Webhook URLは自動設定されます）

### LINE Developers 側の準備（初回のみ・管理者作業）

1. https://developers.line.biz/ でMessaging APIチャネル作成
2. 「チャネル基本設定」→ Channel Secret を控える
3. 「Messaging API設定」→ Channel Access Token（長期）を発行
4. 「Webhookの利用」を **ON**
   - 「応答メッセージ」（LINEの自動応答）は **応答時間スケジュールで「営業時間外のみ」動作**にするのを推奨:
     LINE Official Account Manager (https://manager.line.biz/) → 設定 → 応答設定 → 「応答時間」をONにして営業時間を設定
   - 営業時間内 = 本アプリが画像に定型文返信 / 営業時間外 = LINEの応答メッセージが案内、と役割分担できる
   - 終日ONのままだと、営業時間内は本アプリの定型文返信と二重に届く点だけ注意
   - 夜間・休日に届いた画像も中継サーバーが24時間保持し、翌営業日のアプリ起動時に自動で保存・印刷される
     （時間が経った受信への定型文返信はLINE仕様上送れないため、時間外の一次案内は応答メッセージが担う）
5. **中継サーバーへ Channel Secret を投入**（1コマンド・初回のみ）:
   ```
   cd /d D:\temp\line-print-relay
   npx wrangler secret put LINE_CHANNEL_SECRET
   （プロンプトに Channel Secret を貼り付けて Enter）
   ```
   ※ 未投入の間はアプリのログに「中継サーバーの初期設定が未完了です」と表示されます

## ngrok方式（従来・任意）

1. https://ngrok.com/ で無料アカウント作成 → Auth Token をコピー
2. 「LINE API設定」タブで受信方式「ngrok方式（従来）」を選択し、Auth Token を貼り付け
3. 「起動」→ ngrokトンネルが自動開通し、Webhook URLも自動設定されます

## アカウント（送信者）毎の振り分け登録

1. まず相手から一度画像（またはメッセージ）を送ってもらう → 「受信履歴」に自動記録
2. 「アカウント設定」タブ → 「追加（受信履歴から）...」
3. 履歴から相手を選択し、部数・保存先・返信文を設定して OK（userId 手入力不要）

未登録のまま受信した場合は「全体設定」のデフォルト（保存先・部数・返信文）で処理されます。

## 必要環境

- Windows 10/11（EXE版は Python 不要）
- ソース実行時: Python 3.10+ と `pip install pyngrok certifi pywin32 pillow`

## 別PCへの配布

1. `build.bat` を実行（または `python build_exe.py`）→ `dist\LinePrintReceiver.zip`
2. 配布先PCで zip を展開し `LinePrintReceiver.exe` を起動
3. Channel Secret / Access Token を入力して「起動」（中継サーバー方式なら以上で完了）

## 自動更新（GitHub Releases）

- 起動時に最新リリースを自動確認し、新バージョンがあれば自己更新（更新がある時のみダイアログ）
- `config.json` / `tokens.json` は更新時に上書きされません
- 公開手順: `publish_patch.bat`（VERSION自動インクリメント → ビルド → リリース）

## 中継サーバー（relay/）の運用

- Worker名 `line-print-relay` / KVネームスペース `EVENTS`（TTL 24h）
- デプロイ: `relay\deploy.bat`（wranglerが日本語パスでクラッシュするため
  `D:\temp\line-print-relay` へコピーしてから `npx wrangler deploy` を実行）
- 認証: `/poll`・`/ack` は `Bearer <channel_secret>`。認証なしで到達できるのは
  LINE署名必須の `/webhook` のみ。秘密はコード・リポジトリに一切置かない
  （`wrangler secret put LINE_CHANNEL_SECRET` のみ）
- 中継URLの変更: `config.json` の `relay_url` で上書き可能

## 開発者向け

| ファイル | 役割 |
|---|---|
| `app.pyw` | メインアプリ（Tkinter GUI + Webhook/ポーリング受信 + 自動更新） |
| `routing.py` | 振り分けコアロジック（純粋関数。unit test 対象） |
| `relay_client.py` | 中継サーバークライアント（パース/dedup/ACK選定は純粋関数） |
| `printing.py` | カラー印刷モジュール（pywin32 / DEVMODE dmColor=DMCOLOR_COLOR / 部数指定） |
| `relay/` | Cloudflare Worker 中継（src/index.js, wrangler.toml, deploy.bat） |
| `tests/` | unit test（routing 38件 + relay_client 15件） |
| `build_exe.py` / `build.bat` | PyInstaller ビルド |
| `publish_patch.bat` | GitHub Releases へのパッチ公開 |

テスト実行:

```
python -m pytest tests/ -v
# pytest が無い場合
python -m unittest discover tests -v
```
