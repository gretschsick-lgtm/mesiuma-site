"""人間専用: 下書きの公開承認に署名を付ける（AI・自動処理は使わない）。

使い方（担当者が自分の端末で実行）:
    BLOG_APPROVAL_KEY='<自分だけが知る鍵>' python3 scripts/blog_approve.py scripts/blog_drafts/xxx.draft.json "承認者名"

- 鍵は環境変数で渡す。リポジトリ・ログ・チャットに書かない。
- 実行すると、記事の全文ハッシュと承認内容を表示し、端末（/dev/tty）で「APPROVE <ハッシュ先頭8桁>」の入力を求める。
  パイプ・リダイレクトなど端末でない入力では承認しない（自動化の防止）。
- 承認は記事内容（sha256）に紐付く。承認後に1文字でも変えると無効になる。
- 本ツールは候補ファイルに approval を書き込むだけで、公開・commit・pushは行わない。
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import blog_prepublish as bp  # noqa: E402


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        print(__doc__)
        return 2
    path, who = Path(argv[1]), argv[2].strip()
    key = os.environ.get(bp.APPROVAL_KEY_ENV, "")
    if not key or not who:
        print(f"環境変数 {bp.APPROVAL_KEY_ENV} と承認者名が必要です。")
        return 2
    try:
        tty = open("/dev/tty", "r+")
    except OSError:
        print("端末（TTY）がないため承認できません。自動実行では承認を付与しません。")
        return 3
    cand = json.loads(path.read_text(encoding="utf-8"))
    art = cand["article"]
    sha = hashlib.sha256(art["content"].encode("utf-8")).hexdigest()
    tty.write(f"記事: {art['title']}\n記事ID: {art['id']}\n内容sha256: {sha}\n承認者: {who}\n")
    tty.write("記事の全文・出典・事実確認の結果を確認した上で、承認する場合は次を入力: " f"APPROVE {sha[:8]}\n> ")
    tty.flush()
    if tty.readline().strip() != f"APPROVE {sha[:8]}":
        tty.write("承認しませんでした。\n")
        return 1
    at = dt.date.today().isoformat()
    cand["approval"] = {"approved_by": who, "approved_at": at, "content_sha256": sha,
                        "signature": bp.sign_approval(key, art["id"], sha, at, who)}
    path.write_text(json.dumps(cand, ensure_ascii=False, indent=2), encoding="utf-8")
    tty.write("承認を記録しました（公開はされません）。\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
