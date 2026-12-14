#!/usr/bin/env python3
"""イベント日付（'MM/DD' 年なし）の年補完。純粋ロジック・外部通信なし。

方針（推測で年を割り当てない）:
  - 年の根拠にするのは『投稿日時』のみ。X の投稿 URL の status ID（Snowflake）から投稿時刻を復元する。
  - 投稿時刻が分からないもの（Yahoo/YouTube 等）は year=None のまま。今日の年を当てはめない。
  - 投稿日を基準に『開催日が投稿の 45 日前〜120 日後』に入る年だけを採用する（通常の告知・速報の範囲）。
    範囲外・複数候補で曖昧なものは unresolved（年は付けない）。
  - 開催日 / 投稿日 / 取得日 / 更新日 / 中止日は別の概念。ここで決めるのは『開催日の年』と、その根拠だけ。
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone

JST = timezone(timedelta(hours=9))
_TWITTER_EPOCH_MS = 1288834974657
_STATUS_RE = re.compile(r"/status/(\d{10,20})")
_MMDD_RE = re.compile(r"^\s*(\d{1,2})/(\d{1,2})\s*$")

WINDOW_BEFORE_DAYS = 45    # 投稿より過去の開催日（出玉速報など）
WINDOW_AFTER_DAYS = 120    # 投稿より未来の開催日（告知）

RESOLVED = "resolved"
UNRESOLVED = "unresolved"      # 根拠はあるが範囲外/曖昧
NO_EVIDENCE = "no_evidence"    # 投稿日時の根拠が無い


def post_datetime_jst(url: str | None) -> datetime | None:
    """X の status URL から投稿時刻（JST）。取得できなければ None。"""
    m = _STATUS_RE.search(url or "")
    if not m:
        return None
    try:
        ms = (int(m.group(1)) >> 22) + _TWITTER_EPOCH_MS
        dt = datetime.fromtimestamp(ms / 1000, tz=timezone.utc).astimezone(JST)
    except (ValueError, OverflowError, OSError):
        return None
    return dt if 2006 <= dt.year <= 2100 else None


def parse_mmdd(text: str | None) -> tuple[int, int] | None:
    m = _MMDD_RE.match(text or "")
    if not m:
        return None
    mo, d = int(m.group(1)), int(m.group(2))
    return (mo, d) if 1 <= mo <= 12 and 1 <= d <= 31 else None


def resolve_event_date(mmdd: str | None, url: str | None) -> dict:
    """{'status', 'date'(YYYY-MM-DD|None), 'basis', 'post_date'}。根拠が無ければ date=None。"""
    md = parse_mmdd(mmdd)
    if md is None:
        return {"status": NO_EVIDENCE, "date": None, "basis": "invalid_mmdd", "post_date": None}
    post = post_datetime_jst(url)
    if post is None:
        return {"status": NO_EVIDENCE, "date": None, "basis": "no_post_time", "post_date": None}
    pd = post.date()
    fits: list[date] = []
    for y in (pd.year - 1, pd.year, pd.year + 1):
        try:
            cand = date(y, md[0], md[1])   # 2/30 や 閏日の不正は例外 → 候補にしない
        except ValueError:
            continue
        delta = (cand - pd).days
        if -WINDOW_BEFORE_DAYS <= delta <= WINDOW_AFTER_DAYS:
            fits.append(cand)
    if len(fits) == 1:
        return {"status": RESOLVED, "date": fits[0].isoformat(), "basis": "post_date", "post_date": pd.isoformat()}
    return {"status": UNRESOLVED, "date": None,
            "basis": "ambiguous" if fits else "out_of_window", "post_date": pd.isoformat()}


def classify_upcoming(resolved: dict, today: date) -> bool | None:
    """今日以降の開催か。年が確定できないものは None（『終了済み』とも『開催なし』とも扱わない）。"""
    if resolved.get("status") != RESOLVED:
        return None
    return date.fromisoformat(resolved["date"]) >= today
