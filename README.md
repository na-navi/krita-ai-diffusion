# Krita AI Diffusion — 実験的 HTTP API Fork

> [Acly/krita-ai-diffusion](https://github.com/Acly/krita-ai-diffusion) の実験的fork。
> オプトインの HTTP API を追加し、外部スクリプトから Krita の画像生成を制御できるようにする。
> **現在の形での本家マージは想定していない。自己責任で使うこと。**

## 追加した機能

Krita プラグインプロセス内で動作する HTTP API サーバー（stdlib `http.server` のみ使用）。
有効にすると、外部の Python スクリプト（または任意の HTTP クライアント）から以下が可能：

- プラグインの状態・スタイル一覧・ジョブ状況の取得
- キャンバス画像の PNG 取得
- 生成結果画像の PNG 取得
- `/api/prepare` でパラメータ（プロンプト・シード・スタイル・強度）を設定
- `/api/trigger` で生成を開始

### デモ

動作証明：[X 投稿 (narrativenavi)](https://x.com/narrativenavi/status/2059350192999350379)

---

## API 仕様

ベース URL: `http://127.0.0.1:8900`

すべてのエンドポイントは JSON を返す（画像系を除く）。CORS ヘッダ付き。

### GET エンドポイント

| エンドポイント | 説明 |
|---------------|------|
| `GET /api/status` | 接続状態・現在のドキュメント情報・スタイル・ワークスペース・強度・シード・ジョブ数 |
| `GET /api/styles` | スタイルプリセット一覧（名前・アーキテクチャ・チェックポイント・サンプラー・CFG） |
| `GET /api/canvas` | 現在のキャンバス画像（`image/png`） |
| `GET /api/result?index=N&job_id=ID` | 生成結果画像（`image/png`）。`index` 省略時は 0 |
| `GET /api/jobs` | ジョブキュー状態（queued/executing 数・進捗・最近の完了ジョブ） |
| `GET /api/capabilities` | API バージョン・許可フィールド一覧・実装済み/計画中/削除済みエンドポイント |
| `GET /api/snapshot` | 外部ストア + Qt モデル状態の統合スナップショット |
| `GET /api/mode` | 現在の API モード（`manual` / `watch` / `auto`） |

### POST エンドポイント

| エンドポイント | 説明 |
|---------------|------|
| `POST /api/prepare` | 生成パラメータを保留リクエストとして設定（下記参照） |
| `POST /api/trigger` | 生成を実行（`mode=auto` + 保留リクエストが必要） |
| `POST /api/mode` | API モードを設定。ボディ: `{"mode": "auto"}` |
| `POST /api/generate` | **削除済み**（410 Gone）。`prepare` + `trigger` を使うこと |

### `POST /api/prepare` — パラメータ設定

```json
{
  "fields": {
    "positive": "窓辺に座る猫",
    "negative": "ぼやけている, 低品質",
    "seed": 42,
    "style": "Anime - High Quality (NoobAI XL)",
    "strength": 0.7
  },
  "replace": false,
  "ttl_seconds": 30
}
```

**許可フィールド**（ホワイトリスト）:

| フィールド | 型 | 備考 |
|-----------|-----|------|
| `positive` | string | ポジティブプロンプト |
| `negative` | string | ネガティブプロンプト |
| `seed` | int | 生成シード |
| `style` | string | `GET /api/styles` で取得できるスタイル名と一致させること |
| `strength` | float | 0.0–1.0 |

**レスポンス**（200）:

```json
{
  "status": "ok",
  "data": {
    "request_id": "abc123...",
    "document_id": "...",
    "fields": { ... },
    "replace": false,
    "expires_at": 0
  }
}
```

保留中のリクエストが既にある場合は **409**（`replace: true` で上書き可）。フィールド不正は **400**。

### `POST /api/trigger` — 生成開始

```json
{}
```

`mode=auto` かつ `/api/prepare` による有効な保留リクエストが必要。

**レスポンス**（202）:

```json
{
  "status": "ok",
  "data": {
    "request_id": "abc123...",
    "state": "scheduled"
  }
}
```

### 基本ワークフロー

```
1. GET  /api/status          → 接続確認・アクティブドキュメントの確認
2. GET  /api/styles          → 利用可能なスタイル名を確認
3. POST /api/mode            → {"mode": "auto"}
4. POST /api/prepare         → {"fields": {"positive": "...", "style": "..."}}
5. POST /api/trigger         → {}  （生成開始）
6. GET  /api/jobs            → finished > 0 になるまでポーリング
7. GET  /api/result          → 生成された画像 PNG を取得
```

---

## API の有効化

API は **デフォルトで無効**。Krita 起動時に環境変数 `KRITA_AI_PI_API=1` が設定されている場合のみ起動する。

設定トグルは意図的に設けていない。API を永続化すると知らぬ間に開きっぱなしになるため。

### 方法 1: 環境変数

```powershell
$env:KRITA_AI_PI_API = "1"
krita
```

### 方法 2: PowerShell ランチャー

```powershell
# scripts/ ディレクトリから:
./krita_runtime.ps1 -Action launch -PiApi
```

このスクリプトはプラグインのデプロイ（変更ファイルを Krita の pykrita ディレクトリにコピー）も `-Action deploy` で行う。

### ランチャーのアクション一覧

```powershell
./krita_runtime.ps1 -Action check         # 前提条件の確認
./krita_runtime.ps1 -Action deploy        # プラグインファイルを pykrita にデプロイ
./krita_runtime.ps1 -Action deploy -PiApi # API 有効でデプロイ
./krita_runtime.ps1 -Action launch        # Krita を新規画像付きで起動
./krita_runtime.ps1 -Action launch -PiApi # API 有効で Krita を起動
./krita_runtime.ps1 -Action restore       # バックアップから元のプラグインを復元
./krita_runtime.ps1 -Action smoke         # API のスモークテスト
./krita_runtime.ps1 -Action collect-logs  # Krita + ComfyUI のログを収集
```

---

## アーキテクチャ

```
外部 HTTP クライアント (krita-tools, curl, etc.)
        │
        ▼
┌─────────────────────────────────┐
│  pi_api.py  (HTTP サーバー)      │  ← デーモンスレッド、stdlib http.server
│  ポート 8900、localhost のみ     │
└──────────────┬──────────────────┘
               │ PyQt シグナル (QueuedConnection)
               ▼
┌─────────────────────────────────┐
│  pi_api_bridge.py               │  ← スレッドセーフなブリッジ
│  snapshot / image / prepare /   │
│  trigger リクエスト             │
└──────────────┬──────────────────┘
               │ Qt メインスレッドで実行
               ▼
┌─────────────────────────────────┐
│  extension.py (コレクター群)    │  ← Krita/Qt の状態を読み取り
│  model.py (generate フック)     │  ← 保留パラメータを注入
└─────────────────────────────────┘
```

### 主要ファイル

| ファイル | 役割 |
|---------|------|
| `ai_diffusion/pi_api.py` | HTTP サーバー・ルートハンドラ・監査ログ |
| `ai_diffusion/pi_api_bridge.py` | Qt シグナルブリッジ（HTTP スレッド ↔ メインスレッド） |
| `ai_diffusion/pi_external.py` | スレッドセーフなデータストア（保留リクエスト・モード・スナップショット） |
| `ai_diffusion/extension.py` | ブリッジ構築・モデル/画像コレクター・prepare/trigger ハンドラ |
| `ai_diffusion/model.py` | `_generate()` 内のフックで保留 API リクエストを消費 |
| `scripts/krita_runtime.ps1` | Windows 用デプロイ・起動スクリプト |

### スレッド安全性

HTTP サーバーはデーモンスレッドで動作。Krita/Qt へのアクセスはすべて `PiApiBridge` を経由し `Qt.QueuedConnection` シグナルで行うため、モデルの読み書きは常にメインスレッド上で実行される。外部ストア（`pi_external.py`）は `threading.RLock` で独自に保護している。

---

## 本家との差分

[Acly/krita-ai-diffusion](https://github.com/Acly/krita-ai-diffusion) の `main` をベースに以下を追加：

- `pi_api.py` / `pi_api_bridge.py` / `pi_external.py`（新規ファイル）
- `extension.py` の変更（API 起動・停止・コレクター）
- `model.py` の変更（保留リクエスト消費の generate フック）
- `scripts/krita_runtime.ps1`（デプロイ・起動ヘルパー）
- `settings.py` の軽微な変更（API ポート設定）

### 既知の制限

- **内部構造への強結合**: ブリッジがモデル内部を読んでおり、バージョンアップで壊れる可能性が高い。本家アップデート毎の追従を想定していない。
- **Windows 専用ランチャー**: `krita_runtime.ps1` は PowerShell。API 自体はプラットフォーム非依存。
- **認証なし**: `127.0.0.1` のみリッスン。ローカル利用を想定。
- **`/api/trigger` は `mode=auto` が必要**: `watch` モードの実装はまだない。`manual` モードでは API 側でパラメータを準備し、ユーザーが手動で生成ボタンを押す使い方。
- **単一ドキュメントのみ**: API はアクティブドキュメントのみ操作対象。

---

## クライアントライブラリ

[na-navi/krita-tools](https://github.com/na-navi/krita-tools) に本 API をラップした Python クライアント（バッチ生成・txt2img パイプライン・AB 比較レポート付き）がある。

## ライセンス

本家と同じ: [MIT License](https://github.com/Acly/krita-ai-diffusion/blob/main/LICENSE)。
