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

## 必要環境

- Windows 10/11
- （ソース実行時）Python 3.10+ と以下のパッケージ:
  ```
  pip install pyngrok certifi pywin32 pillow
  ```
- EXE版（`dist\LinePrintReceiver\LinePrintReceiver.exe`）は Python 不要

## セットアップ手順

### 1. LINE Developers 設定

1. https://developers.line.biz/ にログインし、プロバイダーを作成
2. 「Messaging API」チャネルを作成
3. **チャネル基本設定** → `Channel Secret` をコピー
4. **Messaging API設定** → `Channel Access Token（長期）` を発行してコピー
5. **Messaging API設定** → 「Webhookの利用」を **ON**
6. 「応答メッセージ」（自動応答）は **OFF** 推奨（本アプリの定型文返信と二重になるため）

### 2. ngrok 設定

1. https://ngrok.com/ で無料アカウント作成
2. ダッシュボードから `Authtoken` をコピー

### 3. アプリ設定

1. アプリを起動し「**LINE API設定**」タブに Channel Secret / Access Token / ngrok Auth Token を貼り付け
2. 「**全体設定**」タブで以下を設定
   - 未登録者用の保存先フォルダ・印刷部数・返信文（空欄=返信しない）
   - 薬師丸用フォルダ参照先（空欄=コピーしない）
   - プリンター選択（未選択=OSの通常使うプリンター）・印刷ON/OFF
3. 「起動」ボタン → ngrokトンネルが自動開通し、LINE側の Webhook URL も自動設定されます
   （LINE Developers での URL 手入力は不要）

### 4. アカウント（送信者）毎の振り分け登録

1. まず相手から一度画像（またはメッセージ）を送ってもらう → 「受信履歴」に自動記録されます
2. 「**アカウント設定**」タブ → 「追加（受信履歴から）...」
3. 履歴から相手を選択し、部数・保存先・返信文を設定して OK
   （userId の手入力は不要です）

未登録のまま受信した場合は「全体設定」のデフォルト（保存先・部数・返信文）で処理されます。

## 別PCへの配布

1. `build.bat` を実行（または `python build_exe.py`）→ `dist\LinePrintReceiver.zip` が生成されます
2. 配布先PCで zip を展開し `LinePrintReceiver.exe` を起動
3. 上記セットアップ手順の 3〜4 を配布先PCで実施
   （`config.json` は EXE と同じフォルダに自動生成されます）

## 自動更新（GitHub Releases）

- 起動時に `kngmincorp-stack/Line-Print-Receiver` の最新リリースを自動確認し、
  新バージョンがあれば ZIP をダウンロードして自己更新します
- `config.json` / `tokens.json` は更新時に上書きされません（設定保護）
- 開発側の公開手順: `publish_patch.bat`（VERSION の patch を自動インクリメント →
  ビルド → `gh release create`）

## 開発者向け

| ファイル | 役割 |
|---|---|
| `app.pyw` | メインアプリ（Tkinter GUI + Webhookサーバー + ngrok + 自動更新） |
| `routing.py` | 振り分けコアロジック（純粋関数。unit test 対象） |
| `printing.py` | カラー印刷モジュール（pywin32 / DEVMODE dmColor=DMCOLOR_COLOR / 部数指定） |
| `tests/test_routing.py` | adversarial シナリオ含む unit test |
| `build_exe.py` / `build.bat` | PyInstaller ビルド |
| `publish_patch.bat` | GitHub Releases へのパッチ公開 |

テスト実行:

```
python -m pytest tests/ -v
# pytest が無い場合
python -m unittest discover tests -v
```
