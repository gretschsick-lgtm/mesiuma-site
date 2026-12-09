"""ランキング集計が表示名(normalize_machine)ではなく machine_id 基準であることの回帰テスト。
実リポジトリの public/ には一切書き込まない（一時ディレクトリに scripts/*.py をコピーして実行）。"""
import importlib.util
import json
import re
import shutil
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
P = F = 0


def chk(name, cond, detail=""):
    global P, F
    if cond:
        P += 1
    else:
        F += 1
        print(f"FAIL {name} {detail}")


# ---- 静的証明: normalize_machine の呼び出しは表示名生成の1箇所のみ。resolver 入力には使わない ----
src = (HERE / "fetch_complete_info.py").read_text(encoding="utf-8")
calls = [m.start() for m in re.finditer(r"\bnormalize_machine\(", src)]
defs = [m.start() for m in re.finditer(r"def normalize_machine\(", src)]
chk("S1 normalize_machine 呼び出しは定義を除き1箇所", len(calls) - len(defs) == 1, f"calls={len(calls)} defs={len(defs)}")
line = [ln for ln in src.splitlines() if "normalize_machine(" in ln and "def " not in ln][0]
chk("S2 呼び出しは disp(表示名)代入のみ", line.strip().startswith("disp ="), line)
chk("S3 resolver.resolve の入力は生の機種名", "_save_resolver.resolve(_raw)" in src and "_raw = (_e.get(\"machine\") or \"\").strip()" in src)
patch_src = (HERE / "patch_complete_data.py").read_text(encoding="utf-8")
chk("S4 patch_complete_data に MACHINE_NORMALIZE/normalize_machine なし",
    "MACHINE_NORMALIZE" not in patch_src and "normalize_machine" not in patch_src)

# ---- 動的証明: 一時ツリーで update_ranking を実行し、表示名を変えても件数が不変 ----
def run_ranking(norm_override):
    tmp = Path(tempfile.mkdtemp())
    try:
        (tmp / "scripts").mkdir()
        (tmp / "public").mkdir()
        for p in HERE.glob("*.py"):
            shutil.copy(p, tmp / "scripts" / p.name)
        recs = []
        def add(i, store, machine, mid, mtype):
            recs.append({"id": f"r{i}", "date": "2026-12-01", "store": store, "machine": machine,
                         "machine_id": mid, "machine_type": mtype, "x_url": f"https://x.com/a/status/{i}"})
        for i in range(3):
            add(i, "店A", "スマスロ バジリスク～甲賀忍法帖～Ⅳ", "M-BASI4", "slot")
        for i in range(3, 5):
            add(i, "店B", "L バジリスク絆2", "M-KIZUNA2", "slot")
        add(5, "店A", "eミリオンゴッド-天空の雷撃-", "M-MG-RAIGEKI", "pachinko")
        add(6, "店B", "ミリオンゴッド 神々の軌跡", "M-MG-KAMIGAMI", "slot")
        (tmp / "public" / "complete_2026-12-01.json").write_text(json.dumps(recs, ensure_ascii=False), encoding="utf-8")
        spec = importlib.util.spec_from_file_location("fci_tmp", tmp / "scripts" / "fetch_complete_info.py")
        mod = importlib.util.module_from_spec(spec)
        sys.path.insert(0, str(tmp / "scripts"))
        try:
            spec.loader.exec_module(mod)
            if norm_override:
                mod.normalize_machine = norm_override
            mod.update_ranking()
        finally:
            sys.path.remove(str(tmp / "scripts"))
        return json.loads((tmp / "public" / "complete_ranking.json").read_text(encoding="utf-8"))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def counts(rk):
    t = rk["total"]
    return (sorted(x["count"] for x in t["slot_machines"]),
            sorted(x["count"] for x in t["pachinko_machines"]), t["total_count"])


base = run_ranking(None)
# 表示名を全く別の文字列にしても件数・順位構造は変わらない
alt = run_ranking(lambda name: "X" + name[:3] if name else None)
chk("D1 表示名関数を変えても machine_id 別件数は不変", counts(base) == counts(alt), f"{counts(base)} vs {counts(alt)}")
slot_names = [x["name"] for x in base["total"]["slot_machines"]]
chk("D2 新台と旧機種が別エントリで集計される", len(slot_names) == 3, str(slot_names))
chk("D3 新台が絆2名で表示されない",
    not any(x["name"] == "バジリスク絆2" and x["count"] == 3 for x in base["total"]["slot_machines"]),
    str(slot_names))
chk("D4 件数 3/2/1 が保持される", counts(base)[0] == [1, 2, 3], str(counts(base)))

print(f"=> PASS={P} FAIL={F}")
sys.exit(1 if F else 0)
