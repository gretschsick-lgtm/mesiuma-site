#!/usr/bin/env python3
"""blog_prepublish.py の回帰テスト。fixture と一時ディレクトリのみ。ネットワーク・本番ファイル書込みなし。"""
from __future__ import annotations

import copy
import datetime as dt
import hashlib
import io
import json
import os
import socket
import sys
import tempfile
from contextlib import redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import blog_claims as bc  # noqa: E402
import blog_prepublish as bp  # noqa: E402

PASS = FAIL = 0
ROOT = Path(__file__).resolve().parent.parent
TODAY = dt.date(2026, 12, 20)


def ok(cond, name, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  OK  {name}")
    else:
        FAIL += 1
        print(f"  ❌ FAIL  {name} {extra}")


CONTENT = (
    "## 基本スペック\n\n- **メーカー**：テスト工業\n- **型式名**：Lテスト機A\n- **導入日**：2027年1月12日\n- **機種タイプ**：スマスロ（L機）\n\n"
    "## 設定別スペック\n\n| 設定 | 機械割 | AT初当り確率 |\n|---|---|---|\n| 設定1 | 97.3% | 1/498.7 |\n| 設定6 | 110.0% | 1/301.2 |\n"
)


def art0(**kw):
    a = {"id": "2027-01-12-test-a", "title": "【スペック解説】Lテスト機A｜基本スペック", "date": "2027-01-12", "author": "x",
         "tags": [], "summary": "", "image": "", "content": CONTENT}
    a.update(kw)
    return a


def ledger_for(art, key="mk-a", extra_machines=(), **over):
    """記事のclaimのうち数値・日付を、対応するfactに紐付けた台帳を作る（全て有効な状態）。"""
    src = {"source_id": "src1", "tier": "primary", "doc_title": "公式PDF", "url": "https://example.invalid/x", "doc_type": "press",
           "field_semantics": ["intro", "announce"], "rights": {}}
    mach = {"machine_key": key, "kind": "slot", "official_name": "Lテスト機A", "model_numbers": ["Lテスト機A"], "model_number_status": "CONFIRMED"}
    facts, binds = [], []
    for c in bc.extract_claims(art):
        if c["claim_type"] == "date_intro":
            fk = "date.intro"
        elif c["claim_type"] == "table_cell":
            fk = f'{c["setting"]}.{c["metric"]}'
        else:
            continue
        fid = "f-" + c["claim_id"].split("::", 1)[1].replace("::", "-")
        facts.append({"fact_id": fid, "machine_key": key, "fact_key": fk, "normalized_value": copy.deepcopy(c["normalized_value"]),
                      "conditions": {"mode": "通常"}, "source_id": "src1", "locator": "p.3", "verified_at": "2026-12-01",
                      "verification_method": "human_read", "reviewer": "tester", "confidence": "high"})
        binds.append({"claim_id": c["claim_id"], "article_id": art["id"], "machine_key": key, "fact_id": fid,
                      "span_hash": c["span_hash"], "context_hash": c["context_hash"]})
    led = {"sources": [src], "machines": [mach, *extra_machines], "facts": facts, "bindings": binds}
    led.update(over)
    return led


def run(art=None, led=None, posts=None, records=None, baseline=None, mode=None, machine_key=None, tmp=None, today=TODAY, pub=None, raw=None):
    art = art or art0()
    led = led if led is not None else ledger_for(art)
    cand = {"article": art}
    if records is not None:
        cand["image_records"] = records
    if mode:
        cand["mode"] = mode
    if machine_key:
        cand["machine_key"] = machine_key
    d = Path(tmp or tempfile.mkdtemp())
    p = d / "cand.json"
    p.write_text(raw if raw is not None else json.dumps(cand, ensure_ascii=False), encoding="utf-8")
    return bp.evaluate(p, posts=posts if posts is not None else [], ledger=led, baseline=baseline, public_dir=Path(pub or d / "public"), today=today)


def codes(rep):
    return {r["code"] for r in rep["reasons"]}


def mkpub(files):
    d = Path(tempfile.mkdtemp()) / "public"
    for name, data in files.items():
        f = d / name.lstrip("/")
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(data)
    return d


IMG = "/blog-images/a.png"
GOOD_REC = {"url": IMG, "kind": "machine", "machine_key": "mk-a", "source_origin": "公式", "rights": "EXPLICITLY_ALLOWED", "caption": "",
            "visual_check": {"checked_at": "2026-12-01", "reviewer": "tester", "matches_machine": True, "matches_caption": True}}

print("[1] 正しい機種と出典")
r = run()
ok(r["decision"] == "READY_TEXT_ONLY" and r["publishable"], "1a 画像なし・全claim検証済み → READY_TEXT_ONLY", str(codes(r)))
ok("TEXT_ONLY" in codes(r), "24 画像なし記事は TEXT_ONLY として区別")
pub = mkpub({IMG: b"\x89PNGfake"})
r = run(art=art0(image=IMG), records=[dict(GOOD_REC)], pub=pub)
ok(r["decision"] == "READY" and r["publishable"], "17 正しい画像確認記録 → READY", str(r["reasons"]))

print("[2] 別機種の出典")
b = {"machine_key": "mk-b", "kind": "slot", "official_name": "Lテスト機B", "model_numbers": ["Lテスト機B"], "model_number_status": "CONFIRMED"}
led = ledger_for(art0(), key="mk-b", extra_machines=[])
led["machines"] = [dict(led["machines"][0], machine_key="mk-b", official_name="Lテスト機B", model_numbers=["Lテスト機B"]),
                   {"machine_key": "mk-a", "kind": "slot", "official_name": "Lテスト機A", "model_numbers": ["Lテスト機A"], "model_number_status": "CONFIRMED"}]
r = run(led=led)
ok(r["decision"] == "BLOCKED" and "CLAIM_WRONG_MACHINE" in codes(r), "2 claimが別機種(mk-b)の根拠に紐付く → BLOCKED", str(codes(r)))

print("[3] 同名別スペック")
a = art0(content=CONTENT.replace("- **型式名**：Lテスト機A\n", ""))
led = ledger_for(a)
led["machines"].append({"machine_key": "mk-a2", "kind": "slot", "official_name": "Lテスト機A", "model_numbers": ["Lテスト機A2"], "model_number_status": "CONFIRMED"})
r = run(art=a, led=led)
ok(r["decision"] == "BLOCKED" and "MACHINE_AMBIGUOUS" in codes(r), "3 型式なし・同名2機種 → MACHINE_AMBIGUOUS", str(codes(r)))
r = run(art=a, led=led, machine_key="mk-a")
ok("MACHINE_AMBIGUOUS" not in codes(r) and "MACHINE_UNRESOLVED" not in codes(r), "3b machine_key明示なら機種は特定される(型式の記載がない点は別途判定)", str(codes(r)))

print("[4] 型式不一致")
a = art0(content=CONTENT.replace("Lテスト機A", "Lテスト機Z"))
r = run(art=a, led=ledger_for(art0()))
ok(r["decision"] == "BLOCKED" and "MACHINE_UNRESOLVED" in codes(r), "4a 台帳に無い型式 → MACHINE_UNRESOLVED", str(codes(r)))
led2 = ledger_for(art0())
r = run(art=a, led=led2, machine_key="mk-a")
ok(r["decision"] == "BLOCKED" and "MODEL_NUMBER_MISMATCH" in codes(r), "4b 機種明示でも記事の型式が台帳と違う → MODEL_NUMBER_MISMATCH", str(codes(r)))
led3 = ledger_for(art0())
led3["machines"][0]["model_number_status"] = "UNKNOWN"
r = run(led=led3, machine_key="mk-a")
ok(r["decision"] == "BLOCKED" and "MODEL_NUMBER_UNCONFIRMED" in codes(r), "4c 型式が未確認 → BLOCKED")
led4 = ledger_for(art0()); led4["machines"][0]["kind"] = "pachinko"
r = run(led=led4, machine_key="mk-a")
ok("KIND_MISMATCH" in codes(r) and r["decision"] == "BLOCKED", "4d パチンコ/パチスロ区分の不一致 → KIND_MISMATCH")

print("[5] 数値不一致 / [6] 設定違い / [7] 単位違い")
led = ledger_for(art0())
for f in led["facts"]:
    if f["fact_key"] == "setting1.payout_pct":
        f["normalized_value"] = {"kind": "percent", "value": "97.4"}
r = run(led=led)
ok(r["decision"] == "BLOCKED" and "CLAIM_CONFLICTING" in codes(r), "5 数値不一致 → CLAIM_CONFLICTING", str(codes(r)))
led = ledger_for(art0())
for f in led["facts"]:
    if f["fact_key"] == "setting6.payout_pct":
        f["fact_key"] = "setting1.payout_pct"
r = run(led=led)
ok(r["decision"] == "BLOCKED" and "CLAIM_SETTING_MISMATCH" in codes(r), "6 設定違い → CLAIM_SETTING_MISMATCH", str(codes(r)))
led = ledger_for(art0())
for f in led["facts"]:
    if f["fact_key"] == "setting1.payout_pct":
        f["normalized_value"] = {"kind": "count", "value": "97.3"}
r = run(led=led)
ok(r["decision"] == "BLOCKED" and "CLAIM_CONFLICTING" in codes(r), "7 単位(種別)違い → CLAIM_CONFLICTING", str(codes(r)))
led = ledger_for(art0())
for f in led["facts"]:
    if f["fact_key"] == "setting6.at_prob":
        f["fact_key"] = "setting6.payout_pct"
r = run(led=led)
ok("CLAIM_METRIC_MISMATCH" in codes(r) and r["decision"] == "BLOCKED", "7b 項目違い → CLAIM_METRIC_MISMATCH")

print("[8] 適用条件 / [10] 出典URLのみ / [11] 未確認")
led = ledger_for(art0())
for f in led["facts"]:
    f["conditions"] = {}
r = run(led=led)
ok(r["decision"] == "PARTIAL" and "CLAIM_UNVERIFIED" in codes(r) and any("conditions_missing" in x["detail"] for x in r["reasons"]), "8 適用条件なし → PARTIAL(conditions_missing)")
led = ledger_for(art0())
for f in led["facts"]:
    f.pop("locator"); f.pop("reviewer")
r = run(led=led)
ok(r["decision"] == "PARTIAL" and any("locator_missing" in x["detail"] for x in r["reasons"]), "10 出典URLのみ(該当箇所・確認者なし) → PARTIAL(確認済みにしない)")
led = ledger_for(art0())
for f in led["facts"]:
    f["verification_method"] = "ocr"; f["ocr_review"] = "OCR_UNREVIEWED"
r = run(led=led)
ok(r["decision"] == "PARTIAL" and any("ocr_unreviewed" in x["detail"] for x in r["reasons"]), "11 OCR未レビュー → PARTIAL")

print("[9] 根拠なし数値")
r = run(led=ledger_for(art0(), bindings=[]))
ok(r["decision"] == "PARTIAL" and "NUMERIC_CLAIM_NO_BINDING" in codes(r), "9 紐付けなし → NUMERIC_CLAIM_NO_BINDING")
ok(r["reason_counts"].get("NUMERIC_CLAIM_NO_BINDING", 0) >= 5, "9b 未紐付けの数値・日付が全て報告される", str(r["reason_counts"]))

print("[12] 矛盾claim / [15] 記事内数値矛盾")
a = art0(content=CONTENT + "\n## 追加\n\n| 設定 | 機械割 |\n|---|---|\n| 設定1 | 98.0% |\n")
r = run(art=a, led=ledger_for(a))
ok(r["decision"] == "BLOCKED" and "ARTICLE_NUMERIC_CONTRADICTION" in codes(r), "12/15 同じ設定・項目で数値が矛盾 → BLOCKED", str(codes(r)))

print("[13] 古いclaim / STALE")
led = ledger_for(art0())
for f in led["facts"]:
    f["verified_at"] = "2025-01-01"
r = run(led=led)
ok(r["decision"] == "PARTIAL" and "FACT_OLD" in codes(r), "13a 根拠の確認日が古い → FACT_OLD(PARTIAL)")
a_new = art0(content=CONTENT.replace("97.3%", "97.5%"))
r = run(art=a_new, led=ledger_for(art0()))
ok(r["decision"] == "BLOCKED" and "CLAIM_STALE" in codes(r), "13b 検証後に記事が変更された → CLAIM_STALE", str(codes(r)))

print("[14] 導入予定日と実績日の混同")
led = ledger_for(art0())
for f in led["facts"]:
    if f["fact_key"] == "date.intro":
        f["fact_key"] = "date.announce"
r = run(led=led)
ok(r["decision"] == "BLOCKED" and "DATE_SEMANTICS_MISMATCH" in codes(r), "14a 導入日を発表日factで検証 → BLOCKED")
led = ledger_for(art0())
led["sources"][0]["field_semantics"] = ["announce"]
r = run(led=led)
ok(r["decision"] == "BLOCKED" and "DATE_SEMANTICS_MISMATCH" in codes(r), "14b 出典が導入日を答えられない → BLOCKED", str(codes(r)))

print("[16] 重複記事")
other = art0(id="2026-12-01-other", title="【別】Lテスト機A｜別記事")
r = run(posts=[other])
ok(r["decision"] == "BLOCKED" and "DUPLICATE_ARTICLE" in codes(r), "16a 同一機種名の既存記事 → DUPLICATE_ARTICLE")
r = run(posts=[art0()], mode="new")
ok(r["decision"] == "BLOCKED" and "DUPLICATE_SLUG" in codes(r), "16b mode=new で同一ID → DUPLICATE_SLUG")

print("[18〜23] 画像")
pub = mkpub({IMG: b"\x89PNGfake"})
a = art0(image=IMG)
r = run(art=a, records=[dict(GOOD_REC, machine_key="mk-b")], pub=pub)
ok(r["decision"] == "BLOCKED" and "IMAGE_OTHER_MACHINE" in codes(r), "18 別機種の画像記録 → BLOCKED")
ext = "https://third.example/x.png"
r = run(art=art0(image=ext), records=[dict(GOOD_REC, url=ext)], pub=pub)
ok(r["decision"] == "BLOCKED" and "IMAGE_SOURCE_UNAPPROVED" in codes(r), "19a 出所が承認外 → BLOCKED")
r = run(art=a, records=[], pub=pub)
ok(r["decision"] == "PARTIAL" and "IMAGE_NOT_RECORDED" in codes(r), "19b 確認記録なし → PARTIAL(承認済みパスだけでは確認済みにしない)")
r = run(art=a, records=[dict(GOOD_REC, rights="UNKNOWN")], pub=pub)
ok(r["decision"] == "BLOCKED" and "IMAGE_RIGHTS_UNCONFIRMED" in codes(r), "20 掲載許可未確認 → BLOCKED")
r = run(art=a, records=[dict(GOOD_REC)], pub=mkpub({}))
ok(r["decision"] == "BLOCKED" and "IMAGE_FILE_MISSING" in codes(r), "21 画像ファイル欠損 → BLOCKED")
bad = "/blog-images/a.txt"
r = run(art=art0(image=bad), records=[dict(GOOD_REC, url=bad)], pub=mkpub({bad: b"x"}))
ok("IMAGE_FORMAT_INVALID" in codes(r) and r["decision"] == "BLOCKED", "21b 形式不正 → BLOCKED")
a2 = art0(image="", setting_images=[{"url": "", "caption": "AT終了画面 設定6濃厚"}])
r = run(art=a2)
ok(r["decision"] == "PARTIAL" and "IMAGE_URL_EMPTY" in codes(r), "22a 設定画像の空URL → PARTIAL")
r = run(art=art0(image=""))
ok(r["decision"] == "READY_TEXT_ONLY", "22b メイン画像が空 → 本文のみ記事として判定")
r = run(art=art0(image=None))
ok(r["decision"] == "READY_TEXT_ONLY", "22c メイン画像 null → 本文のみ記事として判定")
cap = "AT終了画面 設定6濃厚"
a3 = art0(image="", setting_images=[{"url": IMG, "caption": cap}])
rec = dict(GOOD_REC, kind="setting_hint", caption="AT終了画面 設定4以上")
r = run(art=a3, records=[rec], pub=pub)
ok(r["decision"] == "BLOCKED" and "IMAGE_CAPTION_MISMATCH" in codes(r), "23a 設定示唆キャプション不一致 → BLOCKED")
rec_ok = dict(GOOD_REC, kind="setting_hint", caption=cap)
r = run(art=a3, records=[rec_ok], pub=pub)
ok(r["decision"] == "READY_TEXT_ONLY" and not (codes(r) & {"IMAGE_CAPTION_MISMATCH"}), "23b キャプション一致・画像確認済み(メイン画像なしの記事)", str(codes(r)))
r = run(art=a, records=[dict(GOOD_REC, visual_check={})], pub=pub)
ok(r["decision"] == "PARTIAL" and "IMAGE_VISUAL_UNCONFIRMED" in codes(r), "23c 目視確認の記録なし → PARTIAL(手動確認が必要)")
r = run(art=a, records=[dict(GOOD_REC, kind="bogus")], pub=pub)
ok("IMAGE_KIND_INVALID" in codes(r), "23d 画像区分が不正")
# 画像の流用: 別記事で同じURL / 同一内容の別ファイル
r = run(art=a, records=[dict(GOOD_REC)], pub=pub, posts=[dict(art0(id="2026-12-01-other", title="【別】別機種"), image=IMG)])
ok(r["decision"] == "BLOCKED" and "IMAGE_REUSED" in codes(r), "23e 別記事と同一画像URL → IMAGE_REUSED")
pub2 = mkpub({IMG: b"same", "/blog-images/b.png": b"same"})
a4 = art0(image=IMG, setting_images=[{"url": "/blog-images/b.png", "caption": "x"}])
r = run(art=a4, records=[dict(GOOD_REC), dict(GOOD_REC, url="/blog-images/b.png", kind="other")], pub=pub2)
ok("IMAGE_REUSED" in codes(r), "23f 同一内容のファイルを別URLで使用 → IMAGE_REUSED")

print("[25〜28] baseline と既存記事の扱い")
upd = art0()
base_claims = [[c["claim_id"], c["span_hash"], c["context_hash"]] for c in bc.extract_claims(upd)]
baseline = {"claims": base_claims}
empty_led = {"sources": [], "machines": [], "facts": [], "bindings": []}
r = run(art=upd, led=empty_led, posts=[upd], baseline=baseline)
ok("NUMERIC_CLAIM_NO_BINDING" not in codes(r) and "LEGACY_UNCHANGED_UNVERIFIED" in codes(r), "25 既存記事の未変更claimはbaselineで評価対象外(承認ではない)", str(codes(r)))
ok(r["decision"] == "PARTIAL" and r["mode"] == "update", "25b 既存記事の修正は台帳未登録でもハードブロックしない(PARTIAL)", r["decision"])
ok(any(x["code"] == "MACHINE_UNRESOLVED" and x["severity"] == "PARTIAL" for x in r["reasons"]), "25c 機種未登録は要確認(PARTIAL)として残る")
r = run(art=upd, led=empty_led, posts=[], baseline=baseline)
ok("NUMERIC_CLAIM_NO_BINDING" in codes(r) and r["mode"] == "new" and r["decision"] == "BLOCKED", "26 新規記事のclaimはbaselineにあっても免除されない")
edited = art0(content=CONTENT.replace("97.3%", "97.5%"))
r = run(art=edited, led=empty_led, posts=[upd], baseline=baseline)
ok("NUMERIC_CLAIM_NO_BINDING" in codes(r) and "LEGACY_UNCHANGED_UNVERIFIED" in codes(r), "27a 変更したclaimは免除されず、未変更claimだけが免除される")
led = ledger_for(upd)
for f in led["facts"]:
    if f["fact_key"] == "setting1.payout_pct":
        f["normalized_value"] = {"kind": "percent", "value": "97.4"}
r = run(art=upd, led=led, posts=[], baseline=None)
ok("CLAIM_CONFLICTING" in codes(r), "27b 変更claimの検証は根拠と照合される")
real_posts = json.loads((ROOT / "public" / "blog_posts.json").read_text(encoding="utf-8"))
r = run(posts=real_posts, baseline=bc.load_baseline())
ok(r["decision"] == "READY_TEXT_ONLY", "28 既存62記事の未確認claimで新規記事の検証が自己ロックしない", f'{r["decision"]} {sorted(codes(r))}')

print("[29〜30] 不正な候補・検証失敗")
tmpd = Path(tempfile.mkdtemp())
for name, raw in (("29a 壊れたJSON", "{not json"), ("29b articleなし", "{}"), ("29c content欠落", json.dumps({"article": {"id": "x", "title": "t"}})),
                  ("29d image_records型違い", json.dumps({"article": art0(), "image_records": "x"})), ("29e 配列", "[]")):
    r = run(raw=raw, tmp=tmpd)
    ok(r["decision"] == "BLOCKED" and "CANDIDATE_INVALID" in codes(r) and not r["publishable"], name)
bad_led = ledger_for(art0()); bad_led["facts"].append("not-a-dict")
r = run(led=bad_led)
ok(r["decision"] == "BLOCKED" and "INTERNAL_ERROR" in codes(r) and not r["publishable"], "30a 台帳が壊れていて検証できない → BLOCKED/INTERNAL_ERROR")
led_err = ledger_for(art0()); led_err["sources"][0]["tier"] = "bogus"
r = run(led=led_err)
ok(r["decision"] == "BLOCKED" and "INTERNAL_ERROR" in codes(r), "30b 台帳の検証エラー → 公開不可")
# CLI の終了コード
def cli(cand_obj, led):
    d = Path(tempfile.mkdtemp()); (d / "led").mkdir()
    (d / "c.json").write_text(json.dumps(cand_obj, ensure_ascii=False), encoding="utf-8")
    (d / "b.json").write_text("[]", encoding="utf-8")
    for layer, fn in bc.LAYER_FILES.items():
        (d / "led" / fn).write_text(json.dumps({"schema_version": 1, layer: led[layer]}, ensure_ascii=False), encoding="utf-8")
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = bp.main([str(d / "c.json"), "--blog", str(d / "b.json"), "--ledger-dir", str(d / "led"), "--public-dir", str(d / "pub"), "--today", "2026-12-20"])
    return rc, json.loads(buf.getvalue())
rc, rep = cli({"article": art0()}, ledger_for(art0()))
ok(rc == 0 and rep["decision"] == "READY_TEXT_ONLY", "30c CLI: READY系は終了コード0")
rc, rep = cli({"article": art0()}, ledger_for(art0(), bindings=[]))
ok(rc == 1 and rep["decision"] == "PARTIAL", "30d CLI: PARTIALは終了コード1")
rc, rep = cli({"article": art0()}, {"sources": [], "machines": [], "facts": [], "bindings": []})
ok(rc == 2 and rep["decision"] == "BLOCKED", "30e CLI: BLOCKEDは終了コード2")
buf = io.StringIO()
with redirect_stdout(buf):
    rc = bp.main(["/nonexistent/candidate.json"])
ok(rc == 2 and json.loads(buf.getvalue())["decision"] == "BLOCKED", "30f CLI: 候補が読めない → BLOCKED(終了コード2)")

print("[31] 本番ファイルへの書込み0")
watch = [bc.BLOG_PATH, *[bc.LEDGER_DIR / fn for fn in (*bc.LAYER_FILES.values(), "legacy_baseline.json")]]
before = {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in watch}
src = (ROOT / "scripts" / "blog_prepublish.py").read_text(encoding="utf-8")
cand_real = Path(tempfile.mkdtemp()) / "c.json"
cand_real.write_text(json.dumps({"article": art0()}, ensure_ascii=False), encoding="utf-8")
buf = io.StringIO()
with redirect_stdout(buf):
    bp.main([str(cand_real)])
after = {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in watch}
ok(before == after, "31a 実ファイルのハッシュが実行前後で不変（記事・台帳・baseline）")
ok(not any(t in src for t in ("write_text", "write_bytes", ".write(", "open(", "os.remove", "unlink", "shutil", "subprocess")), "31b ソースに書込み・削除・外部コマンドの呼び出しが無い")

print("[32] 外部通信0")
ok(not any(t in src for t in ("import requests", "urllib", "http.client", "import socket", "httpx", "aiohttp")), "32a ネットワーク系モジュールを使わない")
orig = socket.socket
def boom(*a, **k):
    raise RuntimeError("network used")
socket.socket = boom  # type: ignore
try:
    r = run(art=art0(image=ext), records=[dict(GOOD_REC, url=ext)], pub=mkpub({}))
    ok(r["decision"] == "BLOCKED", "32b ソケットを禁止しても判定でき、外部URL画像は通信せず承認外で拒否")
finally:
    socket.socket = orig

print("[33] 再現性")
a = art0(image=IMG, setting_images=[{"url": "", "caption": "x"}])
j1 = json.dumps(run(art=a, records=[dict(GOOD_REC)], pub=pub), sort_keys=True, ensure_ascii=False)
j2 = json.dumps(run(art=a, records=[dict(GOOD_REC)], pub=pub), sort_keys=True, ensure_ascii=False)
ok(j1 == j2, "33 同じ入力 → 同じ判定・同じ理由の順序")

print("[34] 認証情報の非混入")
secret = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4"
a = art0(content=CONTENT + f"\nメモ {secret}\n")
os.environ["TEST_PREPUBLISH_SECRET"] = "ENVSECRET_zz9988"
r = run(art=a)
out = json.dumps(r, ensure_ascii=False)
ok(r["decision"] == "BLOCKED" and "SECRET_IN_CANDIDATE" in codes(r), "34a 認証情報らしき文字列を含む候補 → BLOCKED")
ok(secret not in out and "ENVSECRET_zz9988" not in out, "34b 判定出力に秘密値を再掲しない")
r = run()
ok("ENVSECRET_zz9988" not in json.dumps(r, ensure_ascii=False), "34c 通常出力にも環境変数の値が出ない")
del os.environ["TEST_PREPUBLISH_SECRET"]

print("[その他] 台帳・理由コードの整合")
ok(all(r_["code"] in bp.CODES for r_ in run(art=art0(image=IMG), records=[], pub=pub)["reasons"]), "全ての理由コードが定義済み")
ok(set(bp.DECISIONS) == {"READY", "READY_TEXT_ONLY", "VERIFIED_AWAITING_APPROVAL", "PARTIAL", "BLOCKED"}, "判定は5区分のみ（承認待ちを追加。公開可能なのは READY / READY_TEXT_ONLY だけ）")
ok(bp.report("x", "VERIFIED_AWAITING_APPROVAL", [])["publishable"] is False, "承認待ちは公開可能ではない")
ok(all(v[0] in ("BLOCK", "PARTIAL", "INFO", "AWAIT") for v in bp.CODES.values()), "重大度は BLOCK/PARTIAL/INFO/AWAIT のみ")

print("\n" + "=" * 50)
print(f"=> PASS={PASS} FAIL={FAIL}")
sys.exit(1 if FAIL else 0)
