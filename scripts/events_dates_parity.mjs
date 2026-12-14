// lib/events/dates.ts（TS）と scripts/event_dates.py（Python）が同じ結果を返すことを検証する。
// 入力: argv[2] = [{mmdd,url,expected_date|null,expected_status}] の JSON ファイル
import { readFileSync } from "node:fs";
import { resolveEventDate, todayJstIso, addDaysIso } from "../lib/events/dates.ts";
const cases = JSON.parse(readFileSync(process.argv[2], "utf8"));
let bad = 0, n = 0;
for (const c of cases) {
  n++;
  const r = resolveEventDate(c.mmdd, c.url);
  if (r.dateIso !== c.date) { bad++; if (bad <= 5) console.log("MISMATCH", c.mmdd, c.url, r.dateIso, c.date); }
}
const ok = (c, m) => { if (!c) { bad++; console.log("NG", m); } };
ok(todayJstIso(new Date("2026-12-31T16:00:00Z")) === "2027-01-01", "JST 日付境界（UTC 16:00 は翌日）");
ok(todayJstIso(new Date("2026-12-31T14:59:00Z")) === "2026-12-31", "JST 日付境界（直前）");
ok(addDaysIso("2026-12-30", 3) === "2027-01-02", "年またぎ加算");
ok(addDaysIso("2028-02-28", 1) === "2028-02-29", "閏日");
console.log(`=> checked=${n} mismatches=${bad}`);
process.exit(bad ? 1 : 0);
