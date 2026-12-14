#!/usr/bin/env python3
import os, sys
from datetime import date, datetime, timezone
sys.path.insert(0, os.path.dirname(__file__))
import event_dates as ED
PASS = FAIL = 0
def ok(c, m):
    global PASS, FAIL
    if c: PASS += 1
    else: FAIL += 1; print("NG", m)

def url_at(dt_utc: datetime) -> str:
    ms = int(dt_utc.timestamp() * 1000) - ED._TWITTER_EPOCH_MS
    return f"https://x.com/a/status/{ms << 22}"

U = lambda y, m, d, h=3: url_at(datetime(y, m, d, h, 0, tzinfo=timezone.utc))
# 実データの例（ID 2006349876754632875）が 2025 年末であること
p = ED.post_datetime_jst("https://x.com/VZONE_kashiwa/status/2006349876754632875")
ok(p is not None and p.year == 2025 and p.month == 12, f"snowflake 復元: {p}")
r = ED.resolve_event_date("12/31", "https://x.com/VZONE_kashiwa/status/2006349876754632875")
ok(r["status"] == ED.RESOLVED and r["date"] == "2025-12-31", f"実データ例: {r}")
# 年末年始
ok(ED.resolve_event_date("1/2", U(2026, 12, 30))["date"] == "2027-01-02", "12/30 投稿の 1/2 は翌年")
ok(ED.resolve_event_date("12/31", U(2027, 1, 3))["date"] == "2026-12-31", "1/3 投稿の 12/31 は前年（速報）")
ok(ED.resolve_event_date("1/1", U(2026, 12, 31, 14))["date"] == "2027-01-01", "12/31 夜(JST 元日)の投稿 1/1")
ok(ED.resolve_event_date("12/31", U(2026, 12, 14))["date"] == "2026-12-31", "同年内の告知")
# 範囲外・曖昧は年を付けない
r = ED.resolve_event_date("6/1", U(2026, 12, 14))
ok(r["status"] == ED.UNRESOLVED and r["date"] is None, f"範囲外(半年超): {r}")
ok(ED.resolve_event_date("2/30", U(2026, 2, 1))["status"] == ED.NO_EVIDENCE or ED.resolve_event_date("2/30", U(2026, 2, 1))["date"] is None, "存在しない日付は年を付けない")
ok(ED.resolve_event_date("2/29", U(2026, 2, 20))["date"] is None, "2026 は閏年でない: 2/29 は採用しない")
ok(ED.resolve_event_date("2/29", U(2027, 12, 20))["date"] == "2028-02-29", "閏年 2028 の 2/29")
# 根拠なし
ok(ED.resolve_event_date("12/31", "https://news.yahoo.co.jp/x")["status"] == ED.NO_EVIDENCE, "投稿時刻なしは根拠なし")
ok(ED.resolve_event_date("12/31", "https://www.youtube.com/watch?v=abc")["date"] is None, "YouTube は年を推測しない")
ok(ED.resolve_event_date("13/40", U(2026, 1, 1))["status"] == ED.NO_EVIDENCE, "不正な月日")
ok(ED.resolve_event_date(None, None)["date"] is None, "None 安全")
# 開催判定
today = date(2026, 12, 14)
ok(ED.classify_upcoming(ED.resolve_event_date("12/20", U(2026, 12, 10)), today) is True, "今後")
ok(ED.classify_upcoming(ED.resolve_event_date("12/14", U(2026, 12, 14)), today) is True, "当日は今後に含む")
ok(ED.classify_upcoming(ED.resolve_event_date("12/13", U(2026, 12, 13)), today) is False, "昨日は終了")
ok(ED.classify_upcoming(ED.resolve_event_date("12/20", "https://example.com"), today) is None, "年不明は None（終了とも未来とも断定しない）")
print(f"=> PASS={PASS} FAIL={FAIL}"); sys.exit(1 if FAIL else 0)
