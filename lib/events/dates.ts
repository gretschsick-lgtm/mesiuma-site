// イベント日付（'MM/DD' 年なし）の年補完。scripts/event_dates.py と同一仕様（純粋ロジック）。
// 年の根拠は『X 投稿 URL の status ID から復元した投稿日時』のみ。根拠が無ければ年を付けない。
// 型は VERIFIED（一次資料で確認）/ INFERRED（投稿日時と期間条件からの推定）/ UNKNOWN / CONFLICTING。
export type YearStatus = "VERIFIED" | "INFERRED" | "UNKNOWN" | "CONFLICTING";

const TWITTER_EPOCH_MS = 1288834974657;
const WINDOW_BEFORE_DAYS = 45;   // 投稿より過去の開催日（出玉速報など）
const WINDOW_AFTER_DAYS = 120;   // 投稿より未来の開催日（告知）
const JST_OFFSET_MS = 9 * 3600 * 1000;

export type Resolved = { status: YearStatus; dateIso: string | null; basis: string; postDate: string | null };

export function postDateJst(url: string | null | undefined): string | null {
  const m = /\/status\/(\d{10,20})/.exec(url ?? "");
  if (!m) return null;
  try {
    // BigInt リテラル（ES2020）を避け、10 進文字列を 2^22 で割る（精度のため BigInt() 呼び出しのみ使用）
    const ms = Number(BigInt(m[1]) / BigInt(4194304)) + TWITTER_EPOCH_MS;
    const d = new Date(ms + JST_OFFSET_MS);
    const y = d.getUTCFullYear();
    if (y < 2006 || y > 2100) return null;
    return `${y}-${String(d.getUTCMonth() + 1).padStart(2, "0")}-${String(d.getUTCDate()).padStart(2, "0")}`;
  } catch { return null; }
}

function dayNumber(y: number, m: number, d: number): number | null {
  const t = Date.UTC(y, m - 1, d);
  const chk = new Date(t);
  if (chk.getUTCFullYear() !== y || chk.getUTCMonth() !== m - 1 || chk.getUTCDate() !== d) return null; // 2/30 や閏日不正
  return Math.floor(t / 86400000);
}

export function resolveEventDate(mmdd: string | null | undefined, url: string | null | undefined): Resolved {
  const mm = /^\s*(\d{1,2})\/(\d{1,2})\s*$/.exec(mmdd ?? "");
  const mo = mm ? Number(mm[1]) : 0, da = mm ? Number(mm[2]) : 0;
  if (!mm || mo < 1 || mo > 12 || da < 1 || da > 31) return { status: "UNKNOWN", dateIso: null, basis: "invalid_mmdd", postDate: null };
  const post = postDateJst(url);
  if (!post) return { status: "UNKNOWN", dateIso: null, basis: "no_post_time", postDate: null };
  const [py, pm, pd] = post.split("-").map(Number);
  const pn = dayNumber(py, pm, pd)!;
  const fits: string[] = [];
  for (const y of [py - 1, py, py + 1]) {
    const n = dayNumber(y, mo, da);
    if (n === null) continue;
    const delta = n - pn;
    if (delta >= -WINDOW_BEFORE_DAYS && delta <= WINDOW_AFTER_DAYS) fits.push(`${y}-${String(mo).padStart(2, "0")}-${String(da).padStart(2, "0")}`);
  }
  if (fits.length === 1) return { status: "INFERRED", dateIso: fits[0], basis: "post_date", postDate: post };
  return { status: fits.length > 1 ? "CONFLICTING" : "UNKNOWN", dateIso: null, basis: fits.length ? "ambiguous" : "out_of_window", postDate: post };
}

export function todayJstIso(now: Date = new Date()): string {
  const d = new Date(now.getTime() + JST_OFFSET_MS);
  return `${d.getUTCFullYear()}-${String(d.getUTCMonth() + 1).padStart(2, "0")}-${String(d.getUTCDate()).padStart(2, "0")}`;
}

export function addDaysIso(iso: string, days: number): string {
  const [y, m, d] = iso.split("-").map(Number);
  const t = new Date(Date.UTC(y, m - 1, d + days));
  return `${t.getUTCFullYear()}-${String(t.getUTCMonth() + 1).padStart(2, "0")}-${String(t.getUTCDate()).padStart(2, "0")}`;
}
