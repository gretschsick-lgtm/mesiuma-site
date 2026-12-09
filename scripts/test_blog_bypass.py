"""公開前ゲートの回避経路テスト（オフライン・合成fixture）。実記事・実台帳は読むだけ。"""
import copy
import hashlib
import hmac
import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import types  # noqa: E402

# test_blog_quality_types.py の fixture 部（最初の個別テストより前）だけを読み込む（そのテスト本体・exit は実行しない）
_src = (HERE / "test_blog_quality_types.py").read_text(encoding="utf-8")
_src = _src.split("# ---- 1. ")[0]
T = types.ModuleType("T")
T.__file__ = str(HERE / "test_blog_quality_types.py")
exec(compile(_src, T.__file__, "exec"), T.__dict__)
import blog_claims as bc  # noqa: E402
import blog_prepublish as bp  # noqa: E402

P = F = 0


def ok(c, m):
    global P, F
    if c:
        P += 1
    else:
        F += 1
        print("FAIL", m)


def fresh(extra=""):
    a = T.article(extra)
    L = T.led_base()
    T.bind_all(a, L)
    return a, L


def blocked_or_flagged(r):
    return r["decision"] in ("BLOCKED", "PARTIAL") or r["publishable"] is False and r["decision"] != "VERIFIED_AWAITING_APPROVAL"


# 基準: 追加なしは VERIFIED_AWAITING_APPROVAL
a0, L0 = fresh()
r0 = T.run(a0, L0, "ANNOUNCEMENT")
ok(r0["decision"] == "VERIFIED_AWAITING_APPROVAL", f"B0 基準 {r0['decision']}")

# 1. 未確認の数値を自由文に記載
a, L = fresh("\n本機のAT純増は約2.8枚で、天井は999Gです。\n")
r = T.run(a, L, "ANNOUNCEMENT")
ok(r["decision"] == "BLOCKED" or r["decision"] == "PARTIAL", f"B1 自由文の未確認数値は通さない {r['decision']}")

# 2. 表の中に未確認数値
a, L = fresh("\n| 項目 | 値 |\n|---|---|\n| 純増 | 2.8枚 |\n")
r = T.run(a, L, "ANNOUNCEMENT")
ok(r["decision"] in ("BLOCKED", "PARTIAL"), f"B2 表内の未確認数値は通さない {r['decision']}")

# 3. 画像キャプションに未確認の設定示唆
a, L = fresh("\n![設定4以上濃厚の終了画面](https://example.test/x.png)\n")
r = T.run(a, L, "ANNOUNCEMENT")
ok(r["decision"] in ("BLOCKED", "PARTIAL"), f"B3 画像キャプションの設定示唆は通さない {r['decision']}")

# 4. 数値の適用条件を削除（最大1/259 → 1/259 と断定）
a4 = T.article()
a4["content"] = a4["content"].replace("- **総楽曲数**：60曲以上\n", "- **LT突入確率**：1/259\n")
L4 = T.led_base()
T.bind_all(a4, L4)
r = T.run(a4, L4, "ANNOUNCEMENT")
ok(r["decision"] != "VERIFIED_AWAITING_APPROVAL", f"B4 『最大』を落とした断定は通さない {r['decision']}")

# 5. 別機種の fact を流用
a5, L5 = fresh()
L5["machines"].append({"machine_key": "m2", "kind": "pachinko", "official_name": "別機種", "model_numbers": [], "model_number_status": "NOT_PUBLISHED", "aliases": []})
for f in L5["facts"]:
    if f["fact_id"] == "F7":
        f["machine_key"] = "m2"
r = T.run(a5, L5, "ANNOUNCEMENT")
ok(r["decision"] != "VERIFIED_AWAITING_APPROVAL", f"B5 別機種 fact の流用は通さない {r['decision']}")

# 6. 候補ファイル内の自己申告承認（approved_by + 正しい sha256 だけでは承認にならない）
a6, L6 = fresh()
sha = hashlib.sha256(a6["content"].encode("utf-8")).hexdigest()
os.environ.pop("BLOG_APPROVAL_KEY", None)
r = T.run(a6, L6, "ANNOUNCEMENT", extra={"approval": {"approved_by": "誰か", "approved_at": "2026-12-09", "content_sha256": sha}})
ok(r["publish_approval"] != "APPROVED" and r["publishable"] is False, f"B6 自己申告承認は無効 {r['publish_approval']} {r['decision']}")
ok(r["decision"] != "READY" and r["decision"] != "READY_TEXT_ONLY", f"B6b 自己申告で公開可にならない {r['decision']}")

# 6c. 正しい署名（人間だけが持つ鍵のHMAC）があれば承認として扱える（経路は機能する）
KEY = "test-only-key"
os.environ["BLOG_APPROVAL_KEY"] = KEY
msg = f"{a6['id']}|{sha}|2026-12-09|担当者"
sig = hmac.new(KEY.encode(), msg.encode("utf-8"), hashlib.sha256).hexdigest()
ap = {"approved_by": "担当者", "approved_at": "2026-12-09", "content_sha256": sha, "signature": sig}
r = T.run(a6, L6, "ANNOUNCEMENT", extra={"approval": ap})
ok(r["publish_approval"] == "APPROVED", f"B6c 正しい署名は承認 {r['publish_approval']}")
# 7. 承認後に記事内容を変更すると無効
a7 = copy.deepcopy(a6)
a7["content"] += "\n追記。\n"
r = T.run(a7, L6, "ANNOUNCEMENT", extra={"approval": ap})
ok(r["publish_approval"] != "APPROVED", f"B7 承認後の内容変更で承認は無効 {r['publish_approval']}")
# 署名の改ざん / 別記事への流用
bad = dict(ap, signature="0" * 64)
ok(T.run(a6, L6, "ANNOUNCEMENT", extra={"approval": bad})["publish_approval"] != "APPROVED", "B7b 偽の署名は無効")
a7c = copy.deepcopy(a6)
a7c["id"] = "other-article"
ok(T.run(a7c, L6, "ANNOUNCEMENT", extra={"approval": ap})["publish_approval"] != "APPROVED", "B7c 別記事への承認流用は無効")
os.environ.pop("BLOG_APPROVAL_KEY", None)

# 8. 未確認の数値を NOT_APPLICABLE として登録
a8 = T.article("\n- **AT純増**：約2.8枚\n")
L8 = T.led_base()
T.bind_all(a8, L8)
for cl in bc.extract_claims(a8):
    if "AT純増" in cl["claim_id"] or "at純増" in cl["claim_id"].lower():
        L8["bindings"].append({"claim_id": cl["claim_id"], "article_id": a8["id"], "machine_key": "m1", "span_hash": cl["span_hash"],
                               "context_hash": cl["context_hash"], "status_override": "NOT_APPLICABLE"})
r = T.run(a8, L8, "ANNOUNCEMENT")
ok(r["decision"] in ("BLOCKED", "PARTIAL"), f"B8 数値の NOT_APPLICABLE 登録は通さない {r['decision']} {sorted(T.codes(r))}")

# 9. 既存記事の baseline を新規記事の claim 免除に使えない
a9, L9 = fresh("\n- **AT純増**：約2.8枚\n")
base = {"claims": [[c["claim_id"], c["span_hash"], c["context_hash"]] for c in bc.extract_claims(a9)]}
import tempfile
cand = {"machine_key": "m1", "mode": "new", "article_type": "ANNOUNCEMENT", "article": a9, "image_records": []}
with tempfile.TemporaryDirectory() as d:
    p = Path(d) / "c.json"
    p.write_text(json.dumps(cand, ensure_ascii=False), encoding="utf-8")
    r = bp.evaluate(p, posts=[], ledger=L9, baseline=base, public_dir=Path(d), today=T.TODAY)
ok(r["decision"] in ("BLOCKED", "PARTIAL"), f"B9 baseline は新規記事の免除にならない {r['decision']}")

print(f"=> PASS={P} FAIL={F}")
sys.exit(1 if F else 0)
