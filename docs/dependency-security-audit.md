# 依存関係セキュリティ監査および復旧手順（Issue #34 / PR #33 再検証）

## 1. 背景と目的

PR #33（`[deps]: Update requests requirement from >=2.31.0 to >=2.34.2`、head: `75db2c189504438be3f84e4a8d2b86aa0143f220`、マージコミット: `80dcd34774e3999df12e4e6f8e537a983f9997cf`、マージ日時: `2026-11-04T07:18:59Z`）は `requirements.txt` の `requests` 最低バージョンを `>=2.34.2` に引き上げた。

一方で、以下のリスクが Issue #34 として起票されていた。

1. `requirements.txt` / `requirements-dev.txt` は下限指定（`>=`）のみであり、過去 CI（2026-08-31、run `33362160837`、`requests==2.34.2` / `urllib3==2.7.0`）の成功は現在時点の解決結果を保証しない。
2. CI に依存関係の脆弱性監査ステップがなかった。
3. 既存の HTTP クライアント単体テストは `requests.get` / `requests.post` をモックしており、実際の `requests` + `urllib3` 経由の HTTP 送受信互換性が未検証だった。
4. 下限指定のみの `requirements.txt` では、障害時に PR を単純に `git revert` しても依存パッケージがダウングレードされない。

本文書は、シークレットを持たない隔離環境で現在の依存関係を再解決・脆弱性監査した結果、実 HTTP オフライン結合テストの検証結果、および既知の正常バージョンへの確実なロールバック手順を記録する。

---

## 2. 検証メタデータ

| 項目 | 値 |
| --- | --- |
| 検証日時（UTC） | `2026-12-27T13:24:17Z` |
| 検証日時（JST） | `2026-12-27T22:24:17+09:00` |
| 監査対象ベース ref（`origin/main`） | `5a24ac323f736620629dc15dcda5f60e4f8cf3e1` |
| 関連 PR #33 head / merge | `75db2c189504438be3f84e4a8d2b86aa0143f220` / `80dcd34774e3999df12e4e6f8e537a983f9997cf` |
| `requirements.txt` SHA-256 | `40cba2b6e868dc8a3dcd6bdb2e7d07296eeacfd0d1f178eb9e2fe6ea8957d841` |
| `requirements-dev.txt` SHA-256 | `8e97cf0530f3248f5215537044b25355cfc48352547fbbd0a60f7cdbdc6571e7` |
| 検証 Python バージョン | `Python 3.11.15`, `Python 3.12.16`（CI マトリクス `3.11` / `3.12` に準拠） |
| 隔離環境条件 | `mktemp -d` 上の一時 venv + `env -i PATH="$PATH" HOME="$TMPDIR/home"`（環境変数シークレット 0、`.env`・Keychain 非参照、検証後に `trap` で削除） |
| 解決ツール | `uv 0.13.8` |
| 脆弱性監査ツール | `pip-audit 2.10.1`（PyPI / OSV アドバイザリ DB） |
| 外部サービス実通信 | なし（Oura API・Discord Webhook への実通信・実トークン参照・本番通知はゼロ） |

---

## 3. 隔離環境での解決バージョン一覧

### 3.1 実行時依存（`requirements.txt`）

| パッケージ | 種別 | Python 3.11.15 | Python 3.12.16 | 主な用途・依存元 |
| --- | --- | --- | --- | --- |
| `requests` | 直接 (`>=2.34.2`) | `2.34.2` | `2.34.2` | Oura API / Discord Webhook HTTP クライアント |
| `keyring` | 直接 (`>=25.0.0`) | `25.7.0` | `25.7.0` | macOS Keychain によるトークン保存 |
| `python-dotenv` | 直接 (`>=1.2.3`) | `1.2.5` | `1.2.5` | `.env` 読み込み |
| `discord.py` | 直接 (`>=2.3.0`) | `2.7.1` | `2.7.1` | Discord Bot |
| `matplotlib` | 直接 (`>=3.11.1`) | `3.11.2` | `3.11.2` | グラフ PNG 生成 |
| `urllib3` | 推移 (`requests`) | `2.8.1` | `2.8.1` | `requests` HTTP トランスポート |
| `certifi` | 推移 (`requests`) | `2026.11.20` | `2026.11.20` | TLS ルート証明書バンドル |
| `charset-normalizer` | 推移 (`requests`) | `3.5.3` | `3.5.3` | 文字コード判定 |
| `idna` | 推移 (`requests`, `yarl`) | `3.22` | `3.22` | 国際化ドメイン名処理 |
| `aiohappyeyeballs` | 推移 (`aiohttp`) | `2.7.1` | `2.7.1` | 非同期接続 |
| `aiohttp` | 推移 (`discord.py`) | `3.14.5` | `3.14.5` | Discord Bot 非同期 HTTP |
| `aiosignal` | 推移 (`aiohttp`) | `1.4.0` | `1.4.0` | `aiohttp` シグナル |
| `attrs` | 推移 (`aiohttp`) | `26.1.0` | `26.1.0` | データクラス補助 |
| `backports.tarfile` | 推移 (`jaraco.context`, Py3.11) | `1.2.0` | — | Python 3.11 互換バックポート |
| `contourpy` | 推移 (`matplotlib`) | `1.3.3` | `1.4.0` | 等高線計算 |
| `cycler` | 推移 (`matplotlib`) | `0.12.1` | `0.12.1` | プロットスタイル循環 |
| `fonttools` | 推移 (`matplotlib`) | `4.69.1` | `4.69.1` | フォント処理 |
| `frozenlist` | 推移 (`aiohttp`, `aiosignal`) | `1.8.0` | `1.8.0` | イミュータブルリスト |
| `importlib_metadata` | 推移 (`keyring`, Py3.11) | `10.2.0` | — | Python 3.11 メタデータ互換 |
| `jaraco.classes` | 推移 (`keyring`) | `3.4.0` | `3.4.0` | `keyring` 補助 |
| `jaraco.context` | 推移 (`keyring`) | `6.1.2` | `6.1.2` | `keyring` 補助 |
| `jaraco.functools` | 推移 (`keyring`) | `4.6.0` | `4.6.0` | `keyring` 補助 |
| `kiwisolver` | 推移 (`matplotlib`) | `1.5.1` | `1.5.1` | レイアウト制約ソルバ |
| `lazy-importer` | 推移 (`matplotlib`, Py3.11) | `0.1.0` | — | Python 3.11 遅延インポート補助 |
| `more-itertools` | 推移 (`jaraco.*`) | `11.2.1` | `11.2.1` | イテレータ補助 |
| `multidict` | 推移 (`aiohttp`, `yarl`) | `7.3.0` | `7.3.0` | HTTP ヘッダ辞書 |
| `numpy` | 推移 (`matplotlib`, `contourpy`) | `2.4.6` | `2.5.5` | 数値計算 |
| `packaging` | 推移 (`matplotlib`) | `26.4` | `26.4` | バージョン解析 |
| `pillow` | 推移 (`matplotlib`) | `13.0.0` | `13.0.0` | PNG 画像出力（※未解消 CVE あり、第 4 節参照） |
| `propcache` | 推移 (`aiohttp`, `yarl`) | `0.5.4` | `0.5.4` | プロパティキャッシュ |
| `pyparsing` | 推移 (`matplotlib`) | `3.3.4` | `3.3.4` | 数式・文字列パーサ |
| `python-dateutil` | 推移 (`matplotlib`) | `4.0.0` | `4.0.0` | 日付計算 |
| `typing_extensions` | 推移 (`aiohttp`, `discord.py`) | `4.16.0` | `4.16.0` | 型ヒント拡張 |
| `tzdata` | 推移 (`matplotlib`) | `2026.6` | `2026.6` | タイムゾーンデータ |
| `yarl` | 推移 (`aiohttp`) | `1.25.1` | `1.25.1` | URL 解析 |
| `zipp` | 推移 (`importlib_metadata`, Py3.11) | `4.1.2` | — | Python 3.11 zip 補助 |

### 3.2 開発・テスト追加依存（`requirements-dev.txt` の差分）

| パッケージ | 種別 | Python 3.11.15 | Python 3.12.16 |
| --- | --- | --- | --- |
| `ruff` | 直接 (`>=0.17.3`) | `0.17.8` | `0.17.8` |
| `pytest` | 直接 (`>=9.2.0`) | `9.2.0` | `9.2.0` |
| `pytest-asyncio` | 直接 (`>=1.4.1`) | `1.5.0` | `1.5.0` |
| `pytest-cov` | 直接 (`>=7.1.0`) | `7.1.0` | `7.1.0` |
| `PyYAML` | 直接 (`>=6.0.3`) | `6.0.5` | `6.0.5` |
| `coverage` | 推移 (`pytest-cov`) | `7.18.1` | `7.18.1` |
| `iniconfig` | 推移 (`pytest`) | `2.3.1` | `2.3.1` |
| `pluggy` | 推移 (`pytest`) | `1.7.0` | `1.7.0` |
| `Pygments` | 推移 (`pytest`) | `2.21.1` | `2.21.1` |

---

## 4. 脆弱性監査結果

### 4.1 実行コマンド

```bash
TMPDIR_AUDIT=$(mktemp -d)
trap 'rm -rf "$TMPDIR_AUDIT"' EXIT
mkdir -p "$TMPDIR_AUDIT/home"

for PY in 3.11 3.12; do
  env -i PATH="$PATH" HOME="$TMPDIR_AUDIT/home" uv venv --python "$PY" --seed "$TMPDIR_AUDIT/venv-rt-$PY" -q
  env -i PATH="$PATH" HOME="$TMPDIR_AUDIT/home" uv pip install --python "$TMPDIR_AUDIT/venv-rt-$PY/bin/python" -r requirements.txt -q
  env -i PATH="$PATH" HOME="$TMPDIR_AUDIT/home" "$TMPDIR_AUDIT/venv-rt-$PY/bin/python" -m pip freeze > "$TMPDIR_AUDIT/freeze-rt-$PY.txt"
  env -i PATH="$PATH" HOME="$TMPDIR_AUDIT/home" uvx pip-audit -r "$TMPDIR_AUDIT/freeze-rt-$PY.txt" --no-deps --disable-pip -f columns
done
```

`requirements-dev.txt` についても同様に Python 3.11 / 3.12 で独立実行した。

### 4.2 監査サマリー

- **`requests` 系（PR #33 の変更対象）**: **既知の脆弱性 0 件**
  - `requests==2.34.2`、`urllib3==2.8.1`、`certifi==2026.11.20`、`charset-normalizer==3.5.3`、`idna==3.22` いずれも脆弱性なし。
- **その他すべての直接・推移・開発依存パッケージ（`pillow` 除く）**: **既知の脆弱性 0 件**
- **未解消事項（1 件・上流修正版未公開）**:

| パッケージ | 解決版 | 脆弱性 ID | エイリアス | 修正版（Fix Versions） | 本リポジトリへの影響と対応方針 |
| --- | --- | --- | --- | --- | --- |
| `pillow` | `13.0.0`（PyPI 最新版） | `CVE-2026-137940` | `GHSA-rr9w-vmjp-9cg9` | なし（未公開） | `PIL.ImageMath` で非信頼の mode-`I` TIFF 画像に対し `INT32_MIN / -1` または `% -1` を実行した際の SIGFPE（CWE-190）。本リポジトリは `matplotlib` 経由の PNG 出力のみ利用し、`PIL.ImageMath` および外部 TIFF 読み込みを行わないため実影響なし。上流修正版公開後に下限指定を引き上げ、`.github/workflows/ci.yml` の `--ignore-vuln CVE-2026-137940` を削除する。 |

---

## 5. 実 HTTP オフライン互換性検証

`tests/test_http_client_real_requests.py` を追加し、`requests.get` / `requests.post` を一切モックせず、127.0.0.1 のエフェメラルポートにバインドしたローカル `ThreadingHTTPServer` と合成データのみで以下を検証した。

- **`OuraClient`（実 `requests.get` + `urllib3`）**:
  - `Authorization: Bearer <synthetic_token>`・`User-Agent`・`start_date`/`end_date` クエリ送信と 200 JSON デコード
  - `get_sleep_details` における `start_date` 1 日前オフセットと `long_sleep` 優先選択
  - 401 Unauthorized 時の `requests.HTTPError` 送出、および OAuth `TokenResolver` 連携時の実フォーム `POST /oauth/token`（`application/x-www-form-urlencoded`）によるトークン更新と再送成功
  - 429 / 500 時のリトライ回復およびリトライ上限到達時の `requests.HTTPError` 送出
  - 実ソケット読み取りタイムアウト（`requests.ReadTimeout`）と不正 JSON レスポンス（`requests.exceptions.JSONDecodeError`）
  - `get_daily_stress` 失敗時の安全な診断ログ（トークン・レスポンス本文の非漏洩）
- **`DiscordClient`（実 `requests.post` + `urllib3`）**:
  - UTF-8 日本語を含む JSON ペイロード送信（`Content-Type: application/json`）と `204 No Content` 成功（単発メッセージ、Embed、11 セクションのチャンク分割送信）
  - `200 OK` 応答時の実 `requests.Response` 解析と 204 厳格契約の確認
  - 400 / 401 / 404 の非リトライ動作とレスポンス本文・Webhook URL の非漏洩
  - 429（`retry_after` JSON 読み取り）および 503 / 500 のリトライ回復・上限到達時の安全終了
  - 実ソケットタイムアウト時の安全終了と診断ログ確認
- **オフライン保護維持**:
  - ループバック許可フィクスチャ稼働中でも、外部ホスト（`https://api.ouraring.com/...` 等）への通信は `tests/conftest.py` の `sys.addaudithook` により即座に遮断されることをテストで確認済み。

---

## 6. 既知の正常バージョンを指定する復旧手順（Rollback Runbook）

### 6.1 なぜ PR の単純な `git revert` では復旧できないか

`requirements.txt` は `requests>=2.34.2` のように**下限のみ**を指定している。PR #33 を `git revert` して `requests>=2.31.0` に戻しても、`pip install -r requirements.txt` は PyPI の最新互換版（例: `requests==2.34.2`・`urllib3==2.8.1`）を引き続き解決・インストールするため、**バージョンはダウングレードされない**。

障害発生時は、必ず**既知の正常バージョンを `==` で明示固定**して再インストールすること。

### 6.2 既知の正常バージョン組み合わせ

| プロファイル | `requests` | `urllib3` | 実績・用途 |
| --- | --- | --- | --- |
| 今回実 HTTP 検証済み（2026-12-27） | `2.34.2` | `2.8.1` | Python 3.11.15 / 3.12.16 で実ループバック HTTP テスト全件合格 |
| PR #33 CI 実績（2026-08-31, run `33362160837`） | `2.34.2` | `2.7.0` | `urllib3` 2.8.x 起因の障害時に `requests` 2.34.2 を維持したまま切り戻す場合 |
| PR #33 以前への緊急切り戻し | `2.33.1` | `2.6.3` | `requests` 2.34.x 自体の非互換が発覚した場合（※ `requirements.txt` の下限変更が必要） |

### 6.3 ローカル / 実行環境でのロールバック手順

#### パターン A: `requests==2.34.2` を維持し `urllib3==2.7.0` へ固定する（`requirements.txt` の下限と競合しない場合）

```bash
# 1. 既知の正常バージョンを constraints ファイルに書き出す（一時ファイルまたは管理外パス）
cat <<'EOF' > /tmp/constraints-rollback.txt
requests==2.34.2
urllib3==2.7.0
certifi==2026.11.20
charset-normalizer==3.5.3
idna==3.22
EOF

# 2. constraints を適用して強制的に既知版へ揃える
python -m pip install --upgrade --force-reinstall -r requirements.txt -c /tmp/constraints-rollback.txt

# 3. 実際にダウングレードされたバージョンを確認する
python -m pip show requests urllib3

# 4. オフライン実 HTTP 結合テストで互換性を確認する
pytest tests/test_http_client_real_requests.py -v
```

#### パターン B: `requests` を 2.34.2 未満（例: `2.33.1` / `urllib3==2.6.3`）へ緊急ダウングレードする場合

`requirements.txt` に `requests>=2.34.2` があると `constraints` の `requests==2.33.1` と競合するため、`requirements.txt` の `requests` 行自体をピン留めした上で再インストールする。

```bash
# 1. requirements.txt の requests>=2.34.2 を一時的に固定版へ差し替える
#    例:
#      requests==2.33.1
#      urllib3==2.6.3

# 2. 依存関係を再適用する
python -m pip install --upgrade --force-reinstall -r requirements.txt

# 3. バージョンとオフライン実 HTTP テストを確認する
python -m pip show requests urllib3
pytest tests/test_http_client_real_requests.py -v
```

### 6.4 GitHub Actions（`.github/workflows/notify.yml` 等）での緊急切り戻し

GitHub Actions 実行環境で依存障害が発生した場合は、リポジトリの `requirements.txt` に既知の正常バージョンを `==`（例: `requests==2.34.2` および `urllib3==2.7.0`）で明示追記した緊急修正 PR をマージする。`pip install -r requirements.txt` が毎回クリーン環境で実行されるため、`requirements.txt` の `==` 固定がそのまま反映される。

---

## 7. 再検証ルール

以下のいずれかが発生した場合は、第 4.1 節の隔離環境コマンドおよび `local-ci run .` を再実行し、本文書の検証メタデータ・解決バージョン表・脆弱性監査結果を更新すること。

1. `requirements.txt` または `requirements-dev.txt` を変更したとき
2. `main` ブランチの HEAD が更新され、依存関係や HTTP クライアントに影響があるとき
3. `pillow` の `CVE-2026-137940` 修正版が PyPI に公開されたとき（`.github/workflows/ci.yml` の `--ignore-vuln CVE-2026-137940` 解除とあわせて再検証）
