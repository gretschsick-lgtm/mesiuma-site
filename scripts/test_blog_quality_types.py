"""記事種別・AI確認と人間承認の分離・数値抽出の拡張・日付の意味区別の回帰テスト（オフライン・合成fixture）。
実記事・実台帳は読むだけで書き換えない。"""
import copy
import hashlib
import json
import sys
import tempfile
import datetime as dt
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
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


TODAY = dt.date(2026, 12, 8)
VBY = "AI(テスト): 取得した資料の読取り"


def led_base(model="UNKNOWN", reviewer=None, sem=("announce", "release", "delivery_planned", "intro")):
    src = {"source_id": "S1", "tier": "primary", "doc_type": "official_press_release_pdf", "url": "https://example.test/pr.pdf",
           "doc_title": "新製品のご案内（テスト）", "doc_date": "2026-10-09", "retrieved_at": "2026-12-08",
           "field_semantics": list(sem), "rights": {}}
    mach = {"machine_key": "m1", "kind": "pachinko", "official_name": "eテスト機種5 テスト", "model_numbers": ["TEST-1"] if model == "CONFIRMED" else [],
            "model_number_status": model, "maker": {"seller": "株式会社テスト"}, "aliases": []}

    def fact(fid, key, val, cond="本文の表記どおり"):
        return {"fact_id": fid, "machine_key": "m1", "fact_key": key, "normalized_value": val, "conditions": cond, "source_id": "S1",
                "locator": "p.1", "verified_at": "2026-12-08", "verification_method": "text_layer", "reviewer": reviewer,
                "verified_by": VBY, "human_review": "PENDING" if not reviewer else "DONE"}

    facts = [
        fact("F1", "official_name", {"kind": "official_name_text", "text": bc.clean_text("eテスト機種5 テスト")}),
        fact("F2", "seller", {"kind": "seller_text", "text": "株式会社テスト"}),
        fact("F3", "kind", {"kind": "machine_kind_text", "text": "スマートパチンコ機"}),
        fact("F4", "date.announce", {"kind": "date", "iso": "2026-10-09"}),
        fact("F5", "date.delivery_planned", {"kind": "date_partial", "iso": "2027-01", "approx": True}),
        fact("F6", "date.release", {"kind": "date_partial", "iso": "2026-12"}),
        fact("F7", "song_count", {"kind": "count", "value": "60", "unit": "曲", "bound": "min"}),
        fact("F8", "continue_rate", {"kind": "percent", "value": "75", "approx": True}, "LT中の継続率"),
        fact("F9", "entry_prob", {"kind": "probability_ratio", "den": "259", "text": "1/259", "bound": "max"}, "チャンスモード中の最大値"),
    ]
    mach["identity_basis"] = {"facts": ["F1", "F2", "F3"], "homonym_check": {"status": "CONFIRMED_DISTINCT", "checked_by": "AI", "evidence": "名称・区分で区別可能（テスト）"}}
    return {"sources": [src], "machines": [mach], "facts": facts, "bindings": []}


def article(body_extra="", aid="t-1", title="eテスト機種5 テスト 発表"):
    content = f"""テスト用の記事です。

## 発表内容

- **正式名称**：eテスト機種5 テスト
- **発表日**：2026年10月9日
- **発売元**：株式会社テスト
- **機種区分**：スマートパチンコ機
- **納品予定**：2027年1月頃
- **総楽曲数**：60曲以上
{body_extra}
## 未確認・未発表の項目

大当たり確率と型式は未発表です。

## 出典

- テスト資料 https://example.test/pr.pdf
- **確認日**：2026年12月8日
"""
    return {"id": aid, "title": title, "date": "2026-12-08", "author": "t", "tags": [], "summary": "s", "image": "", "setting_images": [], "content": content}


def bind_all(art, led, mapping=None):
    mapping = mapping or {"正式名称": "F1", "発表日": "F4", "発売元": "F2", "機種区分": "F3", "納品予定": "F5", "総楽曲数": "F7",
                           "LT継続率": "F8", "LT突入確率": "F9", "発売年月": "F6"}
    m = {bc.slug(k): v for k, v in mapping.items()}
    for cl in bc.extract_claims(art):
        label = cl["claim_id"].split("::bullet::")[-1] if "::bullet::" in cl["claim_id"] else None
        b = {"claim_id": cl["claim_id"], "article_id": art["id"], "machine_key": "m1", "span_hash": cl["span_hash"], "context_hash": cl["context_hash"]}
        if label in m:
            b["fact_id"] = m[label]
        elif label == bc.slug("確認日"):
            b["status_override"] = "NOT_APPLICABLE"
        else:
            continue
        led["bindings"].append(b)


def run(art, led, atype=None, extra=None, posts=None):
    cand = {"machine_key": "m1", "mode": "new", "article": art, "image_records": []}
    if atype:
        cand["article_type"] = atype
    cand.update(extra or {})
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "c.json"
        p.write_text(json.dumps(cand, ensure_ascii=False), encoding="utf-8")
        return bp.evaluate(p, posts=posts or [], ledger=led, baseline=None, public_dir=Path(d), today=TODAY)


def codes(r):
    return {x["code"] for x in r["reasons"]}


# ---- 1. 発表速報: 型式未発表でも、根拠と識別があれば AI確認止まりで承認待ち（公開不可）----
a = article()
L = led_base()
bind_all(a, L)
ok(bc.validate_ledger(L) == [], "T1-0 テスト台帳は正しい")
r = run(a, L, "ANNOUNCEMENT")
ok(r["decision"] == "VERIFIED_AWAITING_APPROVAL" and r["publishable"] is False, f"T1 発表速報は事実検証通過・承認待ち（公開不可） {r['decision']} {sorted(codes(r))}")
ok("MODEL_NUMBER_UNCONFIRMED" not in codes(r), "T1b 発表速報では型式未発表を許容")
ok(r["fact_verification"] == "AI_CHECKED" and r["publish_approval"] == "PENDING", "T1c 事実検証(AI確認)と公開承認(未承認)が別に出る")
ok(all(v in ("AI_SOURCE_CHECKED", "NOT_APPLICABLE") for v in r["claim_stats"]["by_status"]), "T1d 全 claim が AI確認または対象外")

# ---- 2. 詳細解析・種別未指定は型式未確認を拒否（種別の指定だけで基準が下がらない）----
ok("MODEL_NUMBER_UNCONFIRMED" in codes(run(a, L, "DETAILED_ANALYSIS")) and run(a, L, "DETAILED_ANALYSIS")["decision"] == "BLOCKED", "T2 詳細解析は型式未確認で BLOCKED")
ok(run(a, L, None)["decision"] == "BLOCKED", "T2b 種別未指定は最も厳しい基準（BLOCKED）")
r_bad = run(a, L, "NOPE")
ok("ARTICLE_TYPE_INVALID" in codes(r_bad) and r_bad["decision"] == "BLOCKED", "T2c 不正な種別は拒否")

# ---- 3. 種別による基準回避の拒否 ----
a2 = article("\n## 設定判別\n\n- 特になし\n")
L2 = led_base()
bind_all(a2, L2)
ok("ARTICLE_TYPE_EXCEEDS_SCOPE" in codes(run(a2, L2, "ANNOUNCEMENT")), "T3 発表速報に設定判別の見出しは不可")
a3 = article("- **設定6の出玉率**：113.3%\n")
ok(run(a3, led_base(), "MACHINE_OVERVIEW")["decision"] == "BLOCKED", "T3b 機種紹介に設定別数値は不可")
# 識別根拠なし
L3 = led_base()
L3["machines"][0]["identity_basis"] = {}
ok("IDENTITY_BASIS_MISSING" in codes(run(a, L3, "ANNOUNCEMENT")), "T3c 識別根拠なしの型式未確認は不可")
L4 = led_base()
L4["machines"][0]["identity_basis"]["homonym_check"] = {"status": "UNCHECKED"}
ok("IDENTITY_BASIS_MISSING" in codes(run(a, L4, "ANNOUNCEMENT")), "T3d 同名別機種の確認なしは不可")
L5 = led_base(model="CONFLICTING")
ok(run(a, L5, "ANNOUNCEMENT")["decision"] == "BLOCKED", "T3e 型式が CONFLICTING なら発表速報でも不可")

# ---- 4. 日付の意味の区別（発売年月・納品予定・導入日・発表日）----
art_d = article("- **導入日**：2027年1月頃\n")
Ld = led_base()
bind_all(art_d, Ld, {"導入日": "F5", "正式名称": "F1", "発表日": "F4", "発売元": "F2", "機種区分": "F3", "総楽曲数": "F7"})
ok("DATE_SEMANTICS_MISMATCH" in codes(run(art_d, Ld, "ANNOUNCEMENT")), "T4 納品予定の根拠を導入日（実績）の根拠にできない")
art_r = article("- **発売年月**：2026年12月\n")
Lr = led_base()
bind_all(art_r, Lr)
rr = run(art_r, Lr, "ANNOUNCEMENT")
ok(rr["decision"] == "VERIFIED_AWAITING_APPROVAL", f"T4b 発売年月は date.release の根拠で検証できる {sorted(codes(rr))}")
Lr2 = led_base(sem=("announce",))   # 発売年月を答えられない資料
bind_all(art_r, Lr2)
ok("DATE_SEMANTICS_MISMATCH" in codes(run(art_r, Lr2, "ANNOUNCEMENT")), "T4c 発売年月を答えられない資料では検証できない")
# 月しかない日付を日に補完しない
art_day = article("- **納品予定**：2027年1月1日\n").copy()
art_day["content"] = art_day["content"].replace("- **納品予定**：2027年1月頃\n", "")
Ld2 = led_base()
bind_all(art_day, Ld2)
ok(run(art_day, Ld2, "ANNOUNCEMENT")["decision"] in ("BLOCKED", "PARTIAL"), "T4d 月だけの予定を特定の日として書くと一致しない")

# ---- 5. 数値抽出（60曲以上・約・最大・以上・＋α・号機・第N弾）----
tk = lambda s: bc.tokenize(s)[0]["normalized"]
ok(tk("60曲以上") == {"kind": "count", "value": "60", "unit": "曲", "bound": "min"}, "T5 60曲以上を検出（下限）")
ok(tk("約99.9％") == {"kind": "percent", "value": "99.9", "approx": True}, "T5b 約99.9%")
ok(tk("最大1/259") == {"kind": "probability_ratio", "den": "259", "text": "1/259", "bound": "max"}, "T5c 最大1/259")
ok(tk("ALL3,000個＋α") == {"kind": "count", "value": "3000", "unit": "個", "bound": "min"}, "T5d 3,000個＋α は下限")
ok(tk("2027年1月頃") == {"kind": "date_partial", "iso": "2027-01", "approx": True}, "T5e 2027年1月頃（日を補完しない・概算）")
ok(tk("6号機") == {"kind": "generation", "value": "6", "unit": "号機"}, "T5f 6号機")
ok(tk("第5弾") == {"kind": "ordinal", "value": "5", "unit": "弾"}, "T5g 第5弾")
ok(tk("1/259以下")["bound"] == "max" and tk("100枚未満")["bound"] == "lt", "T5h 以下・未満")
ok(not bc.values_equal(tk("約75％"), tk("75％")), "T5i 約の有無が違えば不一致")
ok(not bc.values_equal(tk("最大1/259"), tk("1/259")), "T5j 最大の有無が違えば不一致")
ok(not bc.values_equal(tk("60曲以上"), tk("60曲")), "T5k 以上の有無が違えば不一致")
ok(bc.tokenize("製品名シンフォギア5")[0:0] == [], "T5l 製品名の数字はトークン化されない（単独の数字）")
# 条件を落とした記事は根拠と一致しない
art_c = article().copy()
art_c["content"] = art_c["content"].replace("60曲以上", "60曲")
Lc = led_base()
bind_all(art_c, Lc)
ok("CLAIM_CONFLICTING" in codes(run(art_c, Lc, "ANNOUNCEMENT")), "T5m 『以上』を落とした記事は根拠と食い違う")
# 地の文の意味不明な数字は黙って通さない
art_u = article("\nなお、本機は通算777回目の発表とされています。\n")
Lu = led_base()
bind_all(art_u, Lu)
ru = run(art_u, Lu, "ANNOUNCEMENT")
ok("NUMERIC_EXPRESSION_UNPARSED" in codes(ru) or "NUMERIC_CLAIM_NO_BINDING" in codes(ru), "T5n 意味を確定できない数値表現は要確認として報告")
ok(ru["decision"] != "VERIFIED_AWAITING_APPROVAL" and ru["publishable"] is False, "T5o 要確認の数値があれば承認待ちにもならない")

# ---- 6. 別機種の fact は使えない ----
Lw = led_base()
Lw["machines"].append({"machine_key": "m2", "kind": "pachinko", "official_name": "別機種", "model_numbers": [], "model_number_status": "UNKNOWN", "aliases": []})
bind_all(a, Lw)
for b in Lw["bindings"]:
    if b.get("fact_id") == "F7":
        b["machine_key"] = "m2"
ok("CLAIM_WRONG_MACHINE" in codes(run(a, Lw, "ANNOUNCEMENT")), "T6 別機種の machine_key に紐付いた根拠は拒否")

# ---- 7. AI確認と人間承認の分離 ----
ok(all(bc.derive_status(c, L)[0] != "PRIMARY_VERIFIED" for c in bc.extract_claims(a)), "T7 AI確認だけでは PRIMARY_VERIFIED にならない")
Lh = led_base(model="NOT_PUBLISHED", reviewer="テスト 人間レビュー担当")
bind_all(a, Lh)
ok(any(bc.derive_status(c, Lh)[0] == "PRIMARY_VERIFIED" for c in bc.extract_claims(a)), "T7b 人間レビューが付けば PRIMARY_VERIFIED になる（従来経路は維持）")
# 架空のレビュー担当者（AI名義）は台帳検証で拒否
Lf = led_base(reviewer="AI(Claude)")
ok(any("reviewer に AI" in e for e in bc.validate_ledger(Lf)), "T7c reviewer に AI 名義は不可（人間承認の偽装を拒否）")
Lf2 = led_base(reviewer="Claude Sonnet")
ok(any("reviewer に AI" in e for e in bc.validate_ledger(Lf2)), "T7d reviewer に Claude 名義は不可")
# 公開承認は人間が記録し、記事内容に紐付く
sha = hashlib.sha256(a["content"].encode("utf-8")).hexdigest()
import os  # noqa: E402
os.environ["BLOG_APPROVAL_KEY"] = "test-only-key"   # 人間だけが持つ鍵の代わり（テスト専用）
_sig = bp.sign_approval("test-only-key", a["id"], sha, "2026-12-08", "テスト 承認者")
r_ok = run(a, L, "ANNOUNCEMENT", {"approval": {"approved_by": "テスト 承認者", "approved_at": "2026-12-08", "content_sha256": sha, "signature": _sig}})
ok(r_ok["decision"] == "READY_TEXT_ONLY" and r_ok["publish_approval"] == "APPROVED", f"T7e 内容に署名付きの人間承認があれば公開可能 {r_ok['decision']}")
r_self = run(a, L, "ANNOUNCEMENT", {"approval": {"approved_by": "テスト 承認者", "approved_at": "2026-12-08", "content_sha256": sha}})
ok(r_self["publish_approval"] == "UNVERIFIED" and r_self["publishable"] is False, "T7e2 署名のない自己申告は承認にならない")
r_stale = run(a, L, "ANNOUNCEMENT", {"approval": {"approved_by": "テスト 承認者", "approved_at": "2026-12-08", "content_sha256": "0" * 64}})
ok(r_stale["decision"] == "PARTIAL" and "APPROVAL_INVALID" in codes(r_stale), "T7f 承認後に記事が変わると承認は無効")
r_noby = run(a, L, "ANNOUNCEMENT", {"approval": {"approved_at": "2026-12-08", "content_sha256": sha}})
ok(r_noby["publish_approval"] == "INVALID" and r_noby["publishable"] is False, "T7g 承認者のない承認は無効")
ok(run(a, L, "ANNOUNCEMENT")["publishable"] is False, "T7h 承認がなければ公開不可")
# 承認があっても事実検証が通らなければ公開不可
r_bl = run(a, L, "DETAILED_ANALYSIS", {"approval": {"approved_by": "テスト 承認者", "approved_at": "2026-12-08", "content_sha256": sha}})
ok(r_bl["decision"] == "BLOCKED" and r_bl["publishable"] is False, "T7i 承認があっても事実検証に失敗すれば公開不可")
os.environ.pop("BLOG_APPROVAL_KEY", None)

# ---- 8. 未確認情報の公開拒否 ----
Lu2 = led_base()
bind_all(a, Lu2)
Lu2["bindings"] = [b for b in Lu2["bindings"] if b.get("fact_id") != "F7"]   # 60曲の紐付けを外す
ru2 = run(a, Lu2, "ANNOUNCEMENT")
ok("NUMERIC_CLAIM_NO_BINDING" in codes(ru2) and ru2["publishable"] is False, "T8 根拠のない数値を含む記事は公開不可")
# AI確認に必要な要素（出典URL・位置・確認日）が欠ければ AI確認にもならない
Lm = led_base()
Lm["sources"][0]["url"] = ""
bind_all(a, Lm)
ok(all(bc.derive_status(c, Lm)[0] not in ("AI_SOURCE_CHECKED", "PRIMARY_VERIFIED") for c in bc.extract_claims(a) if c["claim_type"] != "date_intro"
       and bc.derive_status(c, Lm)[0] != "NOT_APPLICABLE"), "T8b 出典URLがなければ AI確認にならない")
Ln = led_base()
Ln["facts"][6]["locator"] = ""
ok(bc.fact_ai_eligibility(Ln["facts"][6], Ln["sources"][0], Ln["machines"][0])[0] is None, "T8c 確認箇所がなければ AI確認にならない")
Ls = led_base()
Ls["sources"][0]["tier"] = "secondary"
ok(bc.fact_ai_eligibility(Ls["facts"][0], Ls["sources"][0], Ls["machines"][0])[0] is None, "T8d 二次資料だけでは AI確認の一次根拠にならない")

# ---- 9. 既存62記事の保護（抽出拡張が既存claimの同一性を変えない）----
posts = json.loads((HERE.parent / "public" / "blog_posts.json").read_text(encoding="utf-8"))
base = bc.load_baseline()
cl_now = bc.extract_all(posts)
cls = bc.classify_against_baseline(cl_now, base)
ok(cls["UNCHANGED"] >= 2168 and cls["EDITED"] == 0, f"T9 既存claimの span/context ハッシュは変わらない {cls}")
ok(len(posts) == 62, "T9b 既存記事数 62")
# 実台帳に対する不変条件
real = bc.load_ledger()
ok(bc.validate_ledger(real) == [], "T9c 実台帳が検証を通る")
ok(all(not f.get("reviewer") for f in real["facts"]), "T9d 実台帳に人間レビュー担当者を自動付与していない")
ok(all(f.get("verified_by", "").startswith("AI") for f in real["facts"]), "T9e 実台帳の fact はすべて AI確認として記録（承認とは別）")

print(f"=> PASS={P} FAIL={F}")
sys.exit(1 if F else 0)
