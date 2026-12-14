#!/bin/bash
# クリーン環境検証: 非公開下書き・プレビュー・調査資料・認証情報をコピーせずに全 Python テストを実行する。
# 使い方: bash scripts/run_clean_env_tests.sh [作業ディレクトリ]   (既定: mktemp)
# コピーするもの: scripts/ のうち追跡済みファイル + テストに必要な追跡済み public/*.json
# コピーしないもの: blog_drafts/ blog_preview/ blog_research/ offline_reports/ .x_session.enc .env* *.pem
set -u
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
W="${1:-$(mktemp -d)}"
rm -rf "$W/scripts" "$W/public"
mkdir -p "$W/scripts" "$W/public"
cd "$ROOT" || exit 2

# 追跡済み(git ls-files)のみ。未追跡の下書き類は自然に含まれない。
git ls-files scripts | grep -v -E '^scripts/(blog_drafts|blog_preview|blog_research|offline_reports)/|\.x_session\.enc|\.env|\.pem$' | while IFS= read -r f; do
  mkdir -p "$W/$(dirname "$f")"
  cp "$f" "$W/$f"
done
# 台帳(追跡済み・未コミット変更を含む作業ツリーの現在値)は検証対象なので作業ツリーから複製
if [ -d scripts/blog_claims ]; then
  mkdir -p "$W/scripts/blog_claims"
  cp scripts/blog_claims/*.json "$W/scripts/blog_claims/"
fi
# 未コミットの新規テスト/モジュール(追跡前)も、下書き・資料以外なら複製
for f in scripts/*.py scripts/*.sh; do
  [ -f "$W/$f" ] || cp "$f" "$W/$f"
done
git ls-files public | grep -E '^public/[^/]+\.json$' | while IFS= read -r f; do
  cp "$f" "$W/$f"
done

# 一部テストはソース(アプリ/ワークフロー定義)を読む。追跡済みの非機密ファイルのみ複製。
{ git ls-files -c -o --exclude-standard archive; git ls-files app lib components .github next.config.ts tsconfig.json package.json 2>/dev/null; } | grep -v -E '\.env|\.pem$' | while IFS= read -r f; do
  mkdir -p "$W/$(dirname "$f")"
  cp "$f" "$W/$f"
done

echo "clean env: $W"
for leak in scripts/blog_drafts scripts/blog_preview scripts/blog_research scripts/offline_reports scripts/.x_session.enc; do
  if [ -e "$W/$leak" ]; then echo "LEAK: $leak"; exit 3; fi
done

cd "$W" || exit 2
FAILED=0
for t in scripts/test_*.py; do
  out="$(python3 "$t" 2>&1 | tail -1)"
  rc=$?
  case "$out" in
    *"FAIL=0"*) printf 'OK   %s %s\n' "$t" "$out" ;;
    *) printf 'NG   %s %s\n' "$t" "$out"; FAILED=$((FAILED+1)) ;;
  esac
done
echo "failed_files=$FAILED"
[ "$FAILED" -eq 0 ]
