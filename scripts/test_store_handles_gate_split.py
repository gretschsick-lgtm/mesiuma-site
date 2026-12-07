#!/usr/bin/env python3
"""
分類Bot自己ロック解消の回帰テスト（fixture / 一時ディレクトリのみ。実データ・外部通信なし）。

検証:
  1. 未分類 0/1/4 件・混在で「分類前ゲート(--pre-classify)」が通る（自己ロックしない）
  2. 構造破損（JSON破損・重複キー・不正type・不正status・verified破損）は分類前ゲートで止まる
  3. 分類後品質監査(--quality-audit / 引数なし)は未分類が残る限り必ず FAIL（検査は削除されていない）
  4. resolve classify() で全未分類が分類され、冪等・既存分類済み保持・レコード削除なし
  5. 分類失敗/分類後も未分類が残るケースは品質監査 FAIL（保存させない）
  6. workflow 実行順序: pre-classify → gate → write → full audit、他 workflow は従来どおり全件テスト

実行: python3 scripts/test_store_handles_gate_split.py
"""
import copy
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
import resolve_store_handles as R  # noqa: E402
import yaml  # noqa: E402

TEST = HERE / "test_store_handles_resolution.py"
PASS = FAIL = 0


def ok(cond, label, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1; print(f"  OK  {label}")
    else:
        FAIL += 1; print(f"  NG  {label}  {detail}")


def run_mode(path, mode=None):
    env = dict(os.environ, STORE_HANDLES_PATH=str(path))
    cmd = [sys.executable, str(TEST)] + ([mode] if mode else [])
    r = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=120)
    return r.returncode, r.stdout


def good(n_unclassified=0, mixed=True):
    d = {
        "ver1": {"store": "A店", "x_url": "https://x.com/ver1", "count": 9, "type": "store",
                 "store_id": "sidA", "verification_status": "verified", "evidence_type": "canonical_x_url",
                 "canonical_handle": True},
        "cand1": {"store": "B店", "x_url": "https://x.com/cand1", "count": 3, "type": "store",
                  "store_id": None, "verification_status": "candidate"},
        "mgr1": {"store": "A店 店長", "x_url": "https://x.com/mgr1", "count": 1, "type": "manager",
                 "verification_status": "excluded_manager"},
    } if mixed else {}
    for i in range(n_unclassified):
        d[f"new{i}"] = {"store": "新規（自動発掘）", "x_url": f"https://x.com/new{i}", "count": 0, "type": "store"}
    return d


def write(tmp, name, obj):
    p = Path(tmp) / name
    p.write_text(obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False), encoding="utf-8")
    return p


def t_unclassified(tmp):
    print("[1] 未分類 0/1/4/混在: 分類前ゲートは通り、品質監査は未分類があれば落ちる")
    for n in (0, 1, 4):
        p = write(tmp, f"u{n}.json", good(n))
        rc, _ = run_mode(p, "--pre-classify")
        ok(rc == 0, f"未分類{n}件(分類済みと混在): --pre-classify は PASS（開始可能）", rc)
        rc, out = run_mode(p, "--quality-audit")
        ok((rc == 0) == (n == 0), f"未分類{n}件: --quality-audit は{'PASS' if n == 0 else 'FAIL(残件を報告)'}", out[-200:])
        rc, _ = run_mode(p)
        ok((rc == 0) == (n == 0), f"未分類{n}件: 引数なし(従来の全件)は{'PASS' if n == 0 else 'FAIL'}（検査は削除されていない）")
    p = write(tmp, "only_unclassified.json", good(4, mixed=False))
    rc, _ = run_mode(p, "--pre-classify")
    ok(rc == 0, "全件未分類のみでも --pre-classify は PASS")
    rc, out = run_mode(write(tmp, "u4b.json", good(4)), "--quality-audit")
    ok("4件未分類" in out, "未分類が残る場合は件数を報告する", out[-200:])


def t_corrupt(tmp):
    print("[2] 構造破損は分類前ゲートで止まる")
    cases = {}
    cases["json破損"] = "{ not json"
    cases["重複キー"] = '{"a": {"store":"x","x_url":"u","type":"store"}, "a": {"store":"y","x_url":"u","type":"store"}}'
    cases["トップが配列"] = "[]"
    d = good(1); d["new0"]["type"] = "bogus"; cases["不正type"] = d
    d = good(1); d["cand1"]["verification_status"] = "weird"; cases["不正status"] = d
    d = good(1); del d["ver1"]["store_id"]; cases["verified破損(store_idなし)"] = d
    d = good(1); d["ver1"]["evidence_type"] = "name_match"; cases["verified破損(evidence不正)"] = d
    d = good(1); d["ver1b"] = copy.deepcopy(d["ver1"]); cases["canonical_handle重複(同store_id)"] = d
    d = good(1); d["mgr1"]["verification_status"] = "verified"; d["mgr1"]["store_id"] = "s"; d["mgr1"]["evidence_type"] = "canonical_x_url"
    cases["managerがverified"] = d
    d = good(1); del d["cand1"]["x_url"]; cases["必須項目(x_url)欠落"] = d
    for name, obj in cases.items():
        rc, _ = run_mode(write(tmp, f"c_{abs(hash(name))}.json", obj), "--pre-classify")
        ok(rc == 1, f"{name}: --pre-classify は FAIL", rc)


def t_classify(tmp):
    print("[3] classify(): 全未分類を分類・冪等・既存分類済み保持・削除なし")
    db = [{"id": "sidA", "name": "A店", "normalized_name": "a店", "x_url": "https://x.com/ver1",
           "is_active": True, "pref": "東京都"}]
    by_norm, by_xh, by_id = R.build_indexes(db)
    before = good(4)
    snap = copy.deepcopy(before)
    meta = R.classify(before, by_norm, by_xh, by_id, "2026-12-08")
    ok(before == snap, "classify は入力を破壊しない")
    after = R.apply_meta(before, meta)
    ok(set(after) == set(before), "レコード削除・追加なし（キー集合不変）")
    unc = [h for h, v in after.items() if v.get("type") == "store" and "verification_status" not in v]
    ok(not unc, "分類後は未分類ゼロ", unc)
    ok(all(after[h].get("verification_status") == before[h].get("verification_status")
           for h in ("ver1", "cand1", "mgr1")), "既存の分類済みレコードの status は保持")
    ok(after["ver1"]["store_id"] == "sidA" and after["ver1"].get("canonical_handle") is True,
       "既存 verified の store_id/canonical_handle を保持")
    for i in range(4):
        h = f"new{i}"
        ok(after[h]["verification_status"] == "candidate" and after[h].get("store_id") is None,
           f"{h}: 根拠なし新規は candidate・store_id 付与なし（推測しない）")
    meta2 = R.classify(after, by_norm, by_xh, by_id, "2026-12-08")
    after2 = R.apply_meta(after, meta2)
    ok(after2 == after, "再実行で差分0（冪等）")
    p = write(tmp, "classified.json", after)
    ok(run_mode(p, "--quality-audit")[0] == 0, "分類後データは --quality-audit PASS")
    ok(run_mode(p)[0] == 0, "分類後データは全件テスト PASS")
    ok(run_mode(p, "--pre-classify")[0] == 0, "分類後データは --pre-classify PASS")


def t_fail_paths(tmp):
    print("[4] 分類失敗・不正な分類結果は保存前に止まる")
    # 分類処理が失敗した（未分類が残った）状態を模擬 → 品質監査は FAIL
    p = write(tmp, "failed_classify.json", good(2))
    ok(run_mode(p, "--quality-audit")[0] == 1, "分類が行われず未分類が残る → 品質監査 FAIL")
    # 不正な分類結果（不正status）を書いた場合 → 全件テスト(分類後ゲート)で FAIL
    d = good(0); d["cand1"]["verification_status"] = "unknown_status"
    ok(run_mode(write(tmp, "bad_result.json", d))[0] == 1, "不正な分類結果は分類後ゲートで FAIL")
    d = good(0); d["cand1"]["type"] = "weird"
    ok(run_mode(write(tmp, "bad_result2.json", d))[0] == 1, "不正typeの分類結果は分類後ゲートで FAIL")


def t_workflows():
    print("[5] workflow 実行順序・関連 workflow の安全性維持")
    wf = ROOT / ".github" / "workflows"
    txt = (wf / "resolve_store_handles.yml").read_text(encoding="utf-8")
    yaml.safe_load(txt)
    i_pre = txt.index("test_store_handles_resolution.py --pre-classify")
    i_gate = txt.index("/tmp/drift_gate.py gate)")
    i_write = txt.index("resolve_store_handles.py --write")
    i_full = txt.index("python3 scripts/test_store_handles_resolution.py\n", i_write)
    i_post = txt.index("/tmp/drift_gate.py postcheck)")
    ok(i_pre < i_gate < i_write < i_full < i_post, "順序: pre-classify → gate → write → 全件品質監査 → postcheck")
    ok(txt.count("test_store_handles_resolution.py --pre-classify") == 1, "分類前ゲートは --pre-classify の1か所")
    before_write = txt[:i_write]
    ok("python3 scripts/test_store_handles_resolution.py\n" not in before_write.split("attempt ${attempt}")[1],
       "write 前に未分類ゼロ必須の全件テストを置かない")
    ok("set -euo pipefail" in txt, "set -euo pipefail 維持")
    for name in ("discover_free_performers", "discover_store_x", "verify_free_status",
                 "discover_emerging_creators", "dmm_backfill"):
        t = (wf / f"{name}.yml").read_text(encoding="utf-8")
        yaml.safe_load(t)
        ok("test_store_handles_resolution.py" in t and "--pre-classify" not in t and "--quality-audit" not in t,
           f"{name}: 従来どおり全件テスト（変更なし・安全性維持）")
    for name in ("resolve_store_handles", "discover_manager_handles"):
        yaml.safe_load((wf / f"{name}.yml").read_text(encoding="utf-8"))
    ok(True, "対象 workflow の YAML 構文 OK")


def main():
    with tempfile.TemporaryDirectory() as tmp:
        t_unclassified(tmp)
        t_corrupt(tmp)
        t_classify(tmp)
        t_fail_paths(tmp)
    t_workflows()
    print(f"\n=> PASS={PASS} FAIL={FAIL}")
    sys.exit(1 if FAIL else 0)


if __name__ == "__main__":
    main()
