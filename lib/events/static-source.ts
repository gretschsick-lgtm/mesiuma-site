// 確認済みの静的イベントデータ（public/events_public.json）を、年補完済みの API 行に変換する（サーバー専用）。
// Supabase の events テーブルが空・取得不能でも、古い情報を最新として見せずに公開データを返すための経路。
import { resolveEventDate, type YearStatus } from "./dates";

type RawEvent = {
  id: string; date: string; store: string; pref: string; area: string; event: string; detail: string;
  cast: string; highlight: string | boolean; x_url: string; url: string; source?: string;
};

export type ApiEventRow = {
  id: string; store_id: null; store_name: string; pref: string; area: string;
  date: string;              // 表示用 MM/DD（従来互換）
  date_iso: string;          // YYYY-MM-DD（判定はこちらを使う）
  year_status: YearStatus;   // 開催年の確認状態（INFERRED = 投稿日時からの推定。一次資料での確定ではない）
  event_name: string; detail: string; cast_names: string[]; performer_id: null;
  x_url: string; source_url: string; source: string; highlight: boolean;
  created_at: string; updated_at: string;
};

export type StaticEvents = { rows: ApiEventRow[]; total: number; unresolved: number; latestEventDate: string | null; loadedAt: number };

let cache: StaticEvents | null = null;
const TTL_MS = 10 * 60 * 1000;

export function convertStatic(events: RawEvent[]): StaticEvents {
  const rows: ApiEventRow[] = [];
  let unresolved = 0, latest: string | null = null;
  for (const e of events) {
    const r = resolveEventDate(e.date, e.url || e.x_url);
    if (!r.dateIso) { unresolved++; continue; }   // 年が確定できないものは『開催予定』として出さない
    if (latest === null || r.dateIso > latest) latest = r.dateIso;
    rows.push({
      id: e.id, store_id: null, store_name: e.store ?? "", pref: e.pref ?? "", area: e.area ?? "",
      date: e.date, date_iso: r.dateIso, year_status: r.status,
      event_name: e.event ?? "", detail: e.detail ?? "",
      cast_names: e.cast ? [e.cast] : [], performer_id: null,
      x_url: e.x_url ?? "", source_url: e.url ?? "", source: e.source ?? "", highlight: !!e.highlight,
      created_at: r.postDate ?? "", updated_at: r.postDate ?? "",
    });
  }
  rows.sort((a, b) => (a.date_iso < b.date_iso ? 1 : a.date_iso > b.date_iso ? -1 : 0));
  return { rows, total: events.length, unresolved, latestEventDate: latest, loadedAt: Date.now() };
}

/** 自サイトの静的ファイルを CDN から取得（失敗時は直前のキャッシュを返す。無ければ null）。 */
export async function loadStaticEvents(origin: string): Promise<StaticEvents | null> {
  if (cache && Date.now() - cache.loadedAt < TTL_MS) return cache;
  try {
    const r = await fetch(`${origin}/events_public.json`, { next: { revalidate: 600 } });
    if (!r.ok) throw new Error(`status ${r.status}`);
    const j = await r.json();
    const list: RawEvent[] = Array.isArray(j) ? j : j.events;
    if (!Array.isArray(list)) throw new Error("bad shape");
    cache = convertStatic(list);
    return cache;
  } catch {
    return cache;   // 古いキャッシュがあれば使う（loadedAt で鮮度を確認できる）
  }
}
