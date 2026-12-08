"""ブログ表パーサ回帰テストのランナー（node で .mjs を実行し PASS=/FAIL= を出力）。"""
import subprocess, sys, pathlib
root = pathlib.Path(__file__).resolve().parent.parent
r = subprocess.run(["node", "scripts/test_blog_table_render.mjs"], cwd=root, capture_output=True, text=True)
print(r.stdout.strip()); 
if r.returncode and r.stderr: print(r.stderr.strip()[-800:])
sys.exit(r.returncode)
