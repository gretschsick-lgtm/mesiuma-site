#!/usr/bin/env python3
"""/api/events が使う TS 版の年補完が、Python 版（scripts/event_dates.py）と実データ全件で一致することを検証。"""
import json, os, subprocess, sys, tempfile
sys.path.insert(0, os.path.dirname(__file__))
import event_dates as ED
PASS = FAIL = 0
def ok(c, m):
    global PASS, FAIL
    if c: PASS += 1
    else: FAIL += 1; print("NG", m)

root = os.path.join(os.path.dirname(__file__), "..")
ev = json.load(open(os.path.join(root, "public", "events_public.json"), encoding="utf-8"))
ev = ev["events"] if isinstance(ev, dict) else ev
cases = []
for e in ev:
    url = e.get("url") or e.get("x_url")
    cases.append({"mmdd": e["date"], "url": url, "date": ED.resolve_event_date(e["date"], url)["date"]})
cases += [{"mmdd": m, "url": u, "date": ED.resolve_event_date(m, u)["date"]} for m, u in [
    ("2/29", "https://x.com/a/status/2006349876754632875"), ("13/1", None), (None, None), ("12/31", "https://youtube.com/watch?v=x")]]
with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as f:
    json.dump(cases, f); path = f.name
try:
    r = subprocess.run(["node", os.path.join(root, "scripts", "events_dates_parity.mjs"), path], capture_output=True, text=True, timeout=180)
finally:
    os.unlink(path)
last = (r.stdout.strip().splitlines() or [""])[-1]
ok(r.returncode == 0, f"TS/Python 不一致: {r.stdout[-400:]} {r.stderr[-300:]}")
ok("mismatches=0" in last, f"結果: {last}")
ok(f"checked={len(cases)}" in last, "全件を検証")
# 静的ソースの重要な性質: 年を確認できないものを開催予定に出さない
src = open(os.path.join(root, "lib", "events", "static-source.ts"), encoding="utf-8").read()
ok("if (!r.dateIso) { unresolved++; continue; }" in src, "年不明イベントは API 行に含めない")
api = open(os.path.join(root, "app", "api", "events", "route.ts"), encoding="utf-8").read()
ok("createAdminClient" not in api and "SERVICE_ROLE" not in api, "/api/events は service_role を使わない")
ok("stale" in api and "unresolved_year_excluded" in api, "鮮度・除外件数を meta で返す")
print(f"=> PASS={PASS} FAIL={FAIL}"); sys.exit(1 if FAIL else 0)
