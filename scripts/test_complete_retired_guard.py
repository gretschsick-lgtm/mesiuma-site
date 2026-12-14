"""コンプリート廃止ガードの回帰テスト（誤実行されないこと）。"""
import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
PASS = FAIL = 0


def ok(c, m):
    global PASS, FAIL
    if c:
        PASS += 1
    else:
        FAIL += 1
        print("FAIL", m)


for name in ("fetch_complete_info", "post_complete_x", "fetch_complete_images"):
    env = dict(os.environ, COMPLETE_RETIRED_OVERRIDE="I_UNDERSTAND_RETIRED")  # 旧 override を設定しても実行されないこと
    r = subprocess.run([sys.executable, str(HERE / f"{name}.py")], capture_output=True, text=True, env=env, timeout=60)
    ok(r.returncode == 0 and "廃止済み" in r.stderr, f"{name}: 旧 override 環境変数を設定しても何もせず終了する")
    src = (HERE / f"{name}.py").read_text(encoding="utf-8")
    ok("COMPLETE_RETIRED_OVERRIDE" not in src and "environ" not in src.split('if __name__ == "__main__":')[-1], f"{name}: 再開用の環境変数・分岐が残っていない")

try:
    import yaml
    for wf in ("update_complete", "fetch_complete_images", "post_complete_x", "verify_complete"):
        f = ROOT / ".github" / "workflows" / f"{wf}.yml"
        if not f.exists():
            continue
        d = yaml.safe_load(f.read_text(encoding="utf-8"))
        on = d.get("on", d.get(True)) or {}
        ok("schedule" not in on, f"{wf}: schedule 無効")
        ok(all(j.get("if") == "${{ false }}" for j in d["jobs"].values()), f"{wf}: 全 job が if: false（手動実行でも動かない）")
except ImportError:
    print("yaml 未導入のため workflow 検査を省略")

# 公開側に旧データが無い
ok(not list((ROOT / "public").glob("complete_*.json")), "public/ にコンプリート JSON が無い")
print(f"=> PASS={PASS} FAIL={FAIL}")
sys.exit(1 if FAIL else 0)
