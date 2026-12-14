import { NextRequest, NextResponse } from "next/server";
import { loadStaticEvents } from "@/lib/events/static-source";
import { todayJstIso, addDaysIso } from "@/lib/events/dates";

// ─── 型定義 ────────────────────────────────────────────────────────────────

type EventRow = {
  id: string;
  store_id: string | null;
  store_name: string | null;
  pref: string | null;
  area: string | null;
  date: string | null;
  event_name: string | null;
  detail: string | null;
  cast_names: string[] | null;  // 後方互換維持
  performer_id: number | null;  // cast_members.id FK
  x_url: string | null;
  source_url: string | null;
  source: string | null;
  highlight: boolean;
  created_at: string;
  updated_at: string;
  date_iso?: string;
  year_status?: string;
  // image_url は意図的に含めない
};

type EventsResponse = {
  data: EventRow[];
  count: number;
  meta: {
    source: "static_verified";
    latest_event_date: string | null;  // 年が確認できたイベントの最新開催日
    upcoming_count: number;            // 今日以降の開催予定（年確認済み）
    stale: boolean;                    // 今後の予定が全国で 0 件、または最新イベント日が 14 日以上前＝収集停止の可能性
    unresolved_year_excluded: number;  // 年が確定できず一覧から除外した件数
    note: string;
  };
};

type ErrorResponse = {
  error: string;
};

function metaOf(src: { rows: { date_iso: string }[]; latestEventDate: string | null; unresolved: number }, today: string, rows: EventRow[]): EventsResponse["meta"] {
  // 全国で今後の開催予定が 1 件も確認できない、または最新の開催日が 14 日以上前なら『収集停止の可能性』
  const anyUpcoming = src.rows.some((r) => r.date_iso >= today);
  const stale = !anyUpcoming || src.latestEventDate === null || src.latestEventDate < addDaysIso(today, -14);
  return {
    source: "static_verified", latest_event_date: src.latestEventDate,
    upcoming_count: rows.filter((r) => (r.date_iso ?? "") >= today).length, stale,
    unresolved_year_excluded: src.unresolved,
    note: "開催年は投稿日時からの推定（INFERRED）。年を確認できないイベントは一覧に含めません。収集が停止している間は『イベントなし』ではなく『未確認』です。",
  };
}

// ─── ルートハンドラ ────────────────────────────────────────────────────────
// データ源: public/events_public.json（年を投稿日時から補完できたものだけ）。
// 旧実装は Supabase の events テーブル（service_role 必須）を参照していたが、本番では鍵が未設定かつ
// テーブルが 0 行のため 500/空になっていた。公開情報の読み取りに service_role は不要。
export async function GET(
  req: NextRequest
): Promise<NextResponse<EventsResponse | ErrorResponse>> {
  try {
    const { searchParams } = req.nextUrl;
    const limitRaw = parseInt(searchParams.get("limit") ?? "200", 10);
    const limit    = Number.isNaN(limitRaw) ? 200 : Math.min(Math.max(limitRaw, 1), 1000);
    const pref     = searchParams.get("pref")     ?? null;
    const store    = searchParams.get("store")    ?? null;
    const date     = searchParams.get("date")     ?? null;   // YYYY-MM-DD
    const storeExact = searchParams.get("store_exact") ?? null; // 店舗名の完全一致（店舗詳細用）
    const isoRe = /^20\d{2}-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])$/;
    const from = isoRe.test(searchParams.get("from") ?? "") ? searchParams.get("from") : null;   // 期間指定（YYYY-MM-DD）
    const to   = isoRe.test(searchParams.get("to") ?? "")   ? searchParams.get("to")   : null;
    const cast = searchParams.get("cast") ?? null;              // 演者名（部分一致）

    const src = await loadStaticEvents(req.nextUrl.origin);
    if (!src) return NextResponse.json({ error: "Service Unavailable" }, { status: 503 });

    const today = todayJstIso();
    let rows = src.rows as unknown as EventRow[];
    if (pref)  rows = rows.filter((r) => r.pref === pref);
    if (date)  rows = rows.filter((r) => r.date_iso === date);
    if (store) rows = rows.filter((r) => (r.store_name ?? "").includes(store));
    if (storeExact) rows = rows.filter((r) => r.store_name === storeExact);
    if (cast) rows = rows.filter((r) => (r.cast_names ?? []).some((c) => c.includes(cast)) || (r.detail ?? "").includes(cast));
    if (from || to) {
      // 期間指定: 日付昇順で返す（カレンダー用）。年を確認できたイベントのみ。
      const ranged = rows.filter((r) => (!from || (r.date_iso ?? "") >= from) && (!to || (r.date_iso ?? "") <= to))
        .sort((a, b) => ((a.date_iso ?? "") < (b.date_iso ?? "") ? -1 : 1)).slice(0, limit);
      return NextResponse.json(
        { data: ranged, count: ranged.length, meta: metaOf(src, today, rows) },
        { headers: { "Cache-Control": "public, s-maxage=300, stale-while-revalidate=3600" } }
      );
    }
    // 今日以降を先に（近い順）、その後に過去（新しい順）。home は上位 limit 件だけを使う。
    const upcoming = rows.filter((r) => (r.date_iso ?? "") >= today).sort((a, b) => (a.date_iso! < b.date_iso! ? -1 : 1));
    const past = rows.filter((r) => (r.date_iso ?? "") < today);
    const out = [...upcoming, ...past].slice(0, limit);

    return NextResponse.json(
      { data: out, count: out.length, meta: metaOf(src, today, rows) },
      { headers: { "Cache-Control": "public, s-maxage=300, stale-while-revalidate=3600" } }
    );
  } catch (e) {
    console.error("[api/events] Unexpected error:", e instanceof Error ? e.message : "unknown");
    return NextResponse.json({ error: "Internal Server Error" }, { status: 500 });
  }
}
