# LINE Print Receiver

LINEで画像を受信すると「カラー印刷 → 保存先フォルダへ保存 → 定型文自動返信」を
自動で行うWindowsアプリ。送信者（LINEアカウント）毎に保存先・印刷部数・プリンター・返信文を
振り分けできます。タスクトレイ常駐で、ウィンドウを閉じても受信は継続します。

## 処理フロー（1画像あたり / v1.3.0）

```
画像受信 → カラー印刷（部数・プリンターはアカウント毎）
→ 保存先フォルダへ保存（登録アカウント→個別 / 未登録→デフォルト設定）
→ 定型文返信（設定時のみ。営業時間外・祝日は翌営業日にまとめて送信）
```

- **印刷に失敗しても保存は必ず実行**されます（画像消失防止が最優先）
- テキスト・スタンプ・動画など画像以外の受信では、印刷も返信も一切行いません
- 印刷失敗・返信失敗は個別にログへ記録され、他の工程は止まりません

## 受信のしくみ

Cloudflare Worker 中継方式（ngrok等の追加ソフト不要）。中継サーバーはイベント情報
（送信者ID・メッセージID等のJSON）のみを最大24時間保持し、**画像本体は一切通過・保存しません**
（PCがLINEサーバーから直接ダウンロード）。二重印刷防止（処理済みID永続化）付き。

## 薬局PC向けセットアップ

1. `LinePrintReceiver.zip` を展開し `LinePrintReceiver.exe` を起動
2. 「LINE API設定」タブに **Channel Secret** と **Channel Access Token** を貼り付け
3. 「全体設定」タブで保存先フォルダ・プリンターを設定
4. 「起動」ボタンを押す — 以上で完了（Webhook URLは自動設定されます）

- ×ボタンで閉じてもタスクトレイに常駐し、受信・印刷は継続します
  （トレイアイコンのダブルクリックで再表示、メニュー「終了」で完全終了）
- 下部の「Windows起動時に自動起動」にチェックすると、PC起動時にトレイ常駐で
  自動起動し、受信も自動開始します
- 多重起動は自動でブロックされます（2つ目を起動すると案内が表示されます）

### LINE Developers 側の準備（初回のみ・管理者作業）

1. https://developers.line.biz/ でMessaging APIチャネル作成
2. 「チャネル基本設定」→ Channel Secret を控える
3. 「Messaging API設定」→ Channel Access Token（長期）を発行
4. 「Webhookの利用」を **ON**、「応答メッセージ」は OFF 推奨
5. **中継サーバーへ Channel Secret を投入**（1コマンド・初回のみ）:
   ```
   cd /d D:\temp\line-print-relay
   npx wrangler secret put LINE_CHANNEL_SECRET
   （プロンプトに Channel Secret を貼り付けて Enter）
   ```
   ※ 未投入の間はアプリのログに「中継サーバーの初期設定が未完了です」と表示されます

## アカウント（送信者）毎の振り分け登録

1. 相手から一度画像/メッセージを受信するか、友だち追加してもらう → 「受信履歴」に自動記録
   （LINE認証済みアカウントなら「友だち一覧から取得」ボタンでも読み込めます）
2. 「アカウント設定」タブ → 「追加（受信履歴から）...」
3. 履歴から相手を選択し、保存先・部数・返信文・プリンター・印刷ON/OFFを設定して OK
   （userId 手入力不要）

未登録のまま受信した場合は「全体設定」タブのデフォルト設定
（保存先・部数・返信文・プリンター）で処理されます。

### 保存ファイルの1日後自動削除（v1.3.2〜）

アカウント毎に「保存から1日後にファイルを自動削除する」を設定できます（デフォルトOFF）。

- 保存日時ベースで判定し、アプリ再起動をまたいでも確実に削除されます（1時間毎にチェック）
- **チェックをONにすると、過去に保存済みで24時間を超えたファイルも
  次回チェック時（最大1時間以内）に削除されます**
- 削除されるのは本アプリが保存したファイルのみ（フォルダは削除されません）。
  未登録アカウントの保存分は対象外です

### 自動既読（v1.3.2〜）

受信したメッセージ（画像・テキストとも）に自動で既読を付けます
（「全体設定」の「受信メッセージに自動で既読を付ける」、デフォルトON）。
LINE Official Account Manager の応答設定で「チャット」がONの場合に有効です。

## 営業時間外・祝日の返信繰り延べ

「営業時間」タブで曜日毎の営業ON/OFFと開始/終了時刻を設定できます
（デフォルト: 月〜土 9:00〜18:00、日曜休み）。

- 営業時間外に届いた画像: **印刷・保存は即実行**、定型文返信だけを保留し、
  翌営業日（営業時間開始後）にまとめて送信します
- 「祝日も対応（応答）する」チェック: OFF（デフォルト）なら日本の祝日は休業扱い
  （祝日判定はオフライン内蔵データ。振替休日にも対応）
- 同じ相手への同一文面は **1通に集約**。保留から7日超は破棄（ログに記録）
- 返信文が空欄のアカウント（職員など）は返信もキュー投入も行いません

### 返信クールダウン（v1.3.1〜）

患者が複数枚の画像をまとめて送っても、返信は1通だけになります。

- 「全体設定」タブの「同じ相手への返信間隔」（デフォルト **10分**、0〜120分。0 = 毎回返信）
- 同一相手へ一度返信（Reply/Pushとも）したら、設定した時間内の受信には返信しません
  （**保存・印刷は全枚数実行**されます）
- クールダウンはアプリ再起動後も維持されます。返信の送信に失敗した場合は
  クールダウンを開始しません（次の受信で再度返信を試みます）

**メッセージ枠のご注意**: 営業時間内の即時返信（Reply API）は無料・無制限ですが、
保留分の送信（Push API）は **無料プランの月200通枠を消費** します。

## 必要環境

- Windows 10/11（EXE版は Python 不要）
- ソース実行時: Python 3.10+ と `pip install certifi pywin32 pillow pystray jpholiday`

## 別PCへの配布

1. `build.bat` を実行（または `python build_exe.py`）→ `dist\LinePrintReceiver.zip`
2. 配布先PCで zip を展開し `LinePrintReceiver.exe` を起動
3. Channel Secret / Access Token を入力して「起動」

## 自動更新（GitHub Releases）

- 起動時に最新リリースを自動確認。下部の「更新を確認」ボタンでも手動確認できます
- `config.json` / `tokens.json` は更新時に上書きされません
- 更新の適用に失敗した場合は再起動後にログへ案内が表示されます（`update_log.txt` に診断記録）
- 公開手順: `publish_patch.bat`（VERSION自動インクリメント → ビルド → リリース）

## 中継サーバー（relay/）の運用

- Worker名 `line-print-relay` / ストレージ: Durable Object（SQLite、単一インスタンス）
  イベント24時間・診断1時間で自動掃除。強整合（受信直後のポーリングで即時取得）
- 中継対象イベント: message（画像・テキスト等）/ follow / unfollow
- デプロイ: `relay\deploy.bat`（wranglerが日本語パスでクラッシュするため
  `D:\temp\line-print-relay` へコピーしてから `npx wrangler deploy` を実行）
- 認証: `/poll`・`/ack`・`/diag` は `Bearer <channel_secret>`。認証なしで到達できるのは
  LINE署名必須の `/webhook` のみ。秘密はコード・リポジトリに一切置かない
  （`wrangler secret put LINE_CHANNEL_SECRET` のみ）
- 診断: `GET /diag` で /webhook への到達記録（署名成否・イベント種別・宛先Bot等。
  PIIなし・TTL 1時間）を新しい順に最大20件確認できる（障害切り分け用）
- 中継URLの変更: `config.json` の `relay_url` で上書き可能

## 開発者向け

| ファイル | 役割 |
|---|---|
| `app.pyw` | メインアプリ（Tkinter GUI + 中継ポーリング受信 + トレイ常駐 + 自動更新） |
| `routing.py` | 振り分け・営業時間・祝日・保留キューの純粋関数（unit test 対象） |
| `relay_client.py` | 中継サーバークライアント（パース/dedup/ACK選定は純粋関数） |
| `printing.py` | カラー印刷モジュール（pywin32 / DEVMODE dmColor=DMCOLOR_COLOR / 部数指定） |
| `relay/` | Cloudflare Worker 中継（src/index.js, wrangler.toml, deploy.bat） |
| `tests/` | unit test（routing / relay_client / app起動ガード・フロー順序） |
| `build_exe.py` / `build.bat` | PyInstaller ビルド |
| `publish_patch.bat` | GitHub Releases へのパッチ公開 |

テスト実行:

```
python -m pytest tests/ -v
# pytest が無い場合
python -m unittest discover tests -v
```
