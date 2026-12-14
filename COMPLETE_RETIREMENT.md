# コンプリート機能 廃止ノート（2026-12）

X 側の制限で安定収集が困難なため、コンプリート機能を廃止する。**復旧・収集範囲拡大・巡回改善は行わない。**
本ドキュメントは、ローカルで実施した撤去内容・停止対象・過去データの扱い・本番反映手順・ロールバックをまとめる。
（commit / push / deploy / workflow 停止 / Secrets 変更は未実施。承認後に実施。）

## 1. 撤去した機能（サイト側・ローカル済）

| 対象 | 変更 |
|---|---|
| `app/complete/page.tsx`（ランキング・速報・実績） | 削除。`app/complete/route.ts` を新設し **410 Gone**（noindex・トップ/ブログ/ホール検索/取材への案内のみ。一律リダイレクトはしない） |
| `app/api/complete/route.ts`（`complete_reports` を返す API） | 削除。`410` JSON のみ返す tombstone に置換（データは返さない） |
| トップページ `app/home-client.tsx` | ナビ 3 箇所（PC 上部タブ・PC ナビ・スマホ下部バー）のコンプリート導線、「本日のコンプリート」速報、`complete_info.json` の取得を撤去。空いた枠は「最新ブログ」（`blog_posts.json` の新しい順 3 件）に置換 |
| 店舗詳細 `app/stores/[id]/page.tsx` | `complete_ranking.json` 取得とコンプリート回数バッジを撤去 |
| `app/sitemap.ts` | `/complete` を除外 |
| `lib/supabase.ts` | `getPublicCompleteReports()` を削除（他に参照なし） |
| 管理画面 `app/admin/page.tsx` | コンプリート統計 3 ブロック・総数カード・X 検索リンク・収集スケジュール表示を撤去 |

構造化データ・SEO メタに `/complete` を含む箇所、フッターのコンプリートリンクは存在しなかった（grep 済）。

## 2. 停止対象の自動収集（ローカルで schedule を無効化済・**本番は push するまで動き続ける**）

| workflow | 旧 cron（UTC） | 処理 | 状態 |
|---|---|---|---|
| `update_complete.yml` | `*/30 6-17`・13:00・14:30・23:00・01:00・04:00・18:00・20:00・22:00 | X 検索・店舗/店長アカウント巡回・投稿収集・達成台数解析・ランキング生成 | schedule をコメントアウト。`workflow_dispatch` 残置 |
| `fetch_complete_images.yml` | `15,45 6-17` | コンプリート画像・動画 URL 補完 | 同上 |
| `post_complete_x.yml` | `0 12` | 日次集計を X へ投稿（**外部向け投稿**） | 同上 |
| `verify_complete.yml` | `0 23` | パイプライン検証 | 同上 |

- 外部 Bot: コンプリート専用の Telegram 等は無し（Telegram は無効化済み）。`post_complete_x` が唯一の外部投稿。
- 実行環境: GitHub Actions（`gretschsick-lgtm/mesiuma-site`）。使用 Secrets は `X_AUTH_TOKEN`・`X_CT0`・`X_USERNAME`・`X_PASSWORD`・`COOKIE_ENCRYPT_KEY`・`NEXT_PUBLIC_SUPABASE_URL`・`SUPABASE_SERVICE_ROLE_KEY`。**Secrets は削除しない**（他機能と共有）。

## 3. 他機能との共有部分（停止・削除しない）

- `public/store_handles.json` / `store_x_urls.json`: `update_complete.yml` が更新していたが、`discover_store_x` / `discover_emerging_creators` / `discover_free_performers` / `discover_manager_handles` / `resolve_store_handles` / `dmm_backfill` / `verify_free_status` も書き込む。**停止後は `update_complete.yml` 経由の自動更新（count 加算・チェーン店メンテ）のみ止まる。**
- `scripts/machine_resolver.py`（機種名解決）、`fetch_complete_info.py` を import する保守スクリプト（`fetch_chain_handles.py` / `fetch_manager_handles.py` / `fix_store_handle.py` / `recrawl_empty_text.py` など）: **コードは削除せず残置**。
- Supabase `complete_reports` / `machines_master` 等の DB: 削除しない。`x_session.enc`・`.x_session` 関連: 削除しない。
- `update_events.yml`・`verify_blog.yml` など他 workflow はコンプリートに依存しない（grep 済）。
- `scripts/patrol_select.py` と `PATROL_EXPLORE_SHARE` 配線は未使用のまま残置（無効）。

## 4. 過去データの保管

- `public/complete_info.json`・`complete_ranking.json`・`complete_YYYY-MM-DD.json`（223 ファイル）を **`archive/complete/` へ `git mv`**（公開ディレクトリ外・Vercel から配信されない）。実測: ローカルサーバーで `/complete_*.json` はすべて 404。
- 公開 JSON / API から取得できる経路は無い（`/api/complete` は 410）。
- DB（`complete_reports` 等）・調査資料（`scripts/offline_reports/` 等）・既存実装・未コミット成果物・stash 5 件は保持。
- **Git 履歴の制約**: 過去コミットには旧 `public/complete_*.json` が残る（履歴書き換えは禁止のため）。公開リポジトリであれば過去の版は履歴から閲覧可能。完全な非公開化が必要なら別途判断（履歴書き換え・リポジトリ可視性）。
- テスト変更: `test_ranking_integrity.py` はデータをアーカイブから読むよう変更（公開側に履歴が無い環境では履歴依存の検査のみ省略）。

## 5. 本番反映手順（承認後）

順序が重要。**先に workflow の schedule 停止、同時にサイト反映**（収集が `public/complete_*.json` を再生成しないため）。
1. 承認後に commit（コンプリート撤去分のみ。`scripts/blog_*` など別作業と分けてステージ）。
2. push（同一 push に workflow 4 本の schedule 無効化を含める）。
3. Vercel デプロイ（`vercel --prod` 手動）。
4. 確認: `/` に「コンプリート」表示なし・`/complete` と `/api/complete` が 410・`/sitemap.xml` に `complete` なし・`/complete_info.json` 等が 404・`/stores` `/blog` `/torisai` `/cast` `/raiten` が 200。
5. GitHub Actions で 4 workflow に新しい schedule 実行が出ていないことを確認。

## 6. ロールバック

- コード: 該当 commit を `git revert`（`git reset --hard` は使わない）。`archive/complete/` のファイルは `git mv` で `public/` に戻す。
- workflow: `# [COMPLETE-RETIRED]` 行のコメントを外す（`schedule:` と `- cron:`）。
- 再開しても X 側の収集不安定は解消しない（2026-12-10 の診断: 6/7 shard が `PAGE_NOT_READY`）。
