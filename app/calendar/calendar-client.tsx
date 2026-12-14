"use client";
// 全国イベントカレンダー。データは /api/events（年を確認できたイベントのみ）。
// 『データが無い』と『収集できていない』を区別して表示する（収集停止中に「イベントなし」と誤認させない）。
import Link from "next/link";
import { useCallback, useEffect, useMemo, useState } from "react";

const PREFS = ["北海道","青森県","岩手県","宮城県","秋田県","山形県","福島県","茨城県","栃木県","群馬県","埼玉県","千葉県","東京都","神奈川県","新潟県","富山県","石川県","福井県","山梨県","長野県","岐阜県","静岡県","愛知県","三重県","滋賀県","京都府","大阪府","兵庫県","奈良県","和歌山県","鳥取県","島根県","岡山県","広島県","山口県","徳島県","香川県","愛媛県","高知県","福岡県","佐賀県","長崎県","熊本県","大分県","宮崎県","鹿児島県","沖縄県"];

type Row = { id: string; store_name: string | null; pref: string | null; date: string | null; date_iso?: string; year_status?: string; event_name: string | null; detail: string | null; cast_names: string[] | null; x_url: string | null; source_url: string | null; source: string | null };
type Meta = { latest_event_date: string | null; upcoming_count: number; stale: boolean; unresolved_year_excluded: number };
type Preset = "today" | "tomorrow" | "week" | "month" | "nextmonth" | "date" | "recent";

const iso = (d: Date) => `${d.getUTCFullYear()}-${String(d.getUTCMonth() + 1).padStart(2, "0")}-${String(d.getUTCDate()).padStart(2, "0")}`;
const addDays = (s: string, n: number) => { const [y, m, d] = s.split("-").map(Number); return iso(new Date(Date.UTC(y, m - 1, d + n))); };
function range(p: Preset, today: string, picked: string): [string, string] {
  const [y, m] = today.split("-").map(Number);
  switch (p) {
    case "today": return [today, today];
    case "tomorrow": return [addDays(today, 1), addDays(today, 1)];
    case "week": return [today, addDays(today, 6)];
    case "month": return [today, iso(new Date(Date.UTC(y, m, 0)))];
    case "nextmonth": return [iso(new Date(Date.UTC(y, m, 1))), iso(new Date(Date.UTC(y, m + 1, 0)))];
    case "date": return [picked, picked];
    case "recent": return [addDays(today, -30), addDays(today, -1)];
  }
}
const LABEL: Record<Preset, string> = { today: "今日", tomorrow: "明日", week: "今週(7日)", month: "今月", nextmonth: "来月", date: "日付指定", recent: "開催済み(直近30日)" };

export default function CalendarClient() {
  const today = useMemo(() => iso(new Date(new Date().getTime() + 9 * 3600 * 1000)), []);
  const [preset, setPreset] = useState<Preset>("week");
  const [picked, setPicked] = useState(today);
  const [pref, setPref] = useState("");
  const [store, setStore] = useState("");
  const [cast, setCast] = useState("");
  const [rows, setRows] = useState<Row[]>([]);
  const [meta, setMeta] = useState<Meta | null>(null);
  const [state, setState] = useState<"loading" | "ok" | "error">("loading");

  const load = useCallback(async () => {
    setState("loading");
    const [from, to] = range(preset, today, picked);
    const q = new URLSearchParams({ from, to, limit: "1000" });
    if (pref) q.set("pref", pref);
    if (store.trim()) q.set("store", store.trim());
    if (cast.trim()) q.set("cast", cast.trim());
    try {
      const r = await fetch(`/api/events?${q}`);
      if (!r.ok) throw new Error(String(r.status));
      const d = await r.json();
      setRows(d.data ?? []); setMeta(d.meta ?? null); setState("ok");
    } catch { setState("error"); }
  }, [preset, picked, pref, store, cast, today]);
  useEffect(() => { const t = setTimeout(() => void load(), 0); return () => clearTimeout(t); }, [load]);

  const grouped = useMemo(() => {
    const m = new Map<string, Row[]>();
    for (const r of rows) { const k = r.date_iso ?? ""; if (!m.has(k)) m.set(k, []); m.get(k)!.push(r); }
    return [...m.entries()];
  }, [rows]);
  const prefCounts = useMemo(() => { const c = new Map<string, number>(); rows.forEach((r) => c.set(r.pref ?? "不明", (c.get(r.pref ?? "不明") ?? 0) + 1)); return c; }, [rows]);

  const btn = (active: boolean): React.CSSProperties => ({ padding: "8px 12px", borderRadius: 18, border: `1px solid ${active ? "#e60000" : "#ddd"}`, background: active ? "#e60000" : "#fff", color: active ? "#fff" : "#333", fontWeight: 700, fontSize: 13, cursor: "pointer" });
  const isFutureRange = preset !== "recent";

  return (
    <div style={{ background: "#f5f5f5", minHeight: "100vh", fontFamily: "system-ui, sans-serif", color: "#222" }}>
      <header style={{ background: "#fff", borderBottom: "2px solid #e60000", padding: "12px 16px" }}>
        <div style={{ maxWidth: 960, margin: "0 auto", display: "flex", justifyContent: "space-between", alignItems: "center" }}>
          <h1 style={{ margin: 0, fontSize: 18 }}>📅 全国イベントカレンダー</h1>
          <Link href="/" style={{ fontSize: 13, color: "#e60000" }}>← トップ</Link>
        </div>
      </header>
      <main style={{ maxWidth: 960, margin: "0 auto", padding: "12px 12px 60px" }}>
        <div style={{ display: "flex", gap: 6, overflowX: "auto", paddingBottom: 6 }}>
          {(Object.keys(LABEL) as Preset[]).map((p) => <button key={p} onClick={() => setPreset(p)} style={{ ...btn(preset === p), flexShrink: 0 }}>{LABEL[p]}</button>)}
        </div>
        {preset === "date" && <input type="date" value={picked} onChange={(e) => setPicked(e.target.value)} style={{ marginTop: 8, padding: 8, border: "1px solid #ccc", borderRadius: 6 }} />}
        <div style={{ display: "grid", gap: 6, gridTemplateColumns: "repeat(auto-fit,minmax(150px,1fr))", marginTop: 10 }}>
          <select value={pref} onChange={(e) => setPref(e.target.value)} aria-label="都道府県" style={{ padding: 8, border: "1px solid #ccc", borderRadius: 6 }}>
            <option value="">全国 47 都道府県</option>{PREFS.map((p) => <option key={p}>{p}</option>)}
          </select>
          <input value={store} onChange={(e) => setStore(e.target.value)} placeholder="店舗名" aria-label="店舗名" style={{ padding: 8, border: "1px solid #ccc", borderRadius: 6 }} />
          <input value={cast} onChange={(e) => setCast(e.target.value)} placeholder="演者・取材媒体名" aria-label="演者名" style={{ padding: 8, border: "1px solid #ccc", borderRadius: 6 }} />
        </div>

        {state === "error" && <Notice tone="warn">イベント情報を取得できませんでした。時間をおいて再度お試しください（「イベントがない」という意味ではありません）。</Notice>}
        {state === "ok" && meta?.stale && isFutureRange && (
          <Notice tone="warn">
            現在、全国で確認できている今後の開催予定は {meta.upcoming_count} 件です。イベント情報の自動収集が停止している可能性があります（最後に確認できた開催日: {meta.latest_event_date ?? "不明"}）。
            「イベントがない」とは限りません。各店舗の公式情報もご確認ください。
          </Notice>
        )}
        {state === "ok" && meta && <p style={{ fontSize: 11, color: "#777", margin: "8px 0" }}>※ 開催年は投稿日時からの推定です。年を確認できない {meta.unresolved_year_excluded.toLocaleString()} 件は表示していません。</p>}

        {state === "loading" && <p style={{ color: "#888", padding: 30, textAlign: "center" }}>読み込み中…</p>}
        {state === "ok" && rows.length === 0 && !meta?.stale && <p style={{ color: "#666", padding: 30, textAlign: "center" }}>この条件に該当するイベントは確認できていません。</p>}
        {state === "ok" && rows.length === 0 && meta?.stale && isFutureRange && <p style={{ color: "#666", padding: 20, textAlign: "center" }}>この期間は<b>データ未確認</b>です。「開催済み(直近30日)」で過去の掲載を確認できます。</p>}

        {state === "ok" && rows.length > 0 && (
          <>
            <p style={{ fontSize: 12, color: "#555" }}>{rows.length.toLocaleString()} 件 / {prefCounts.size} 都道府県</p>
            {grouped.map(([d, list]) => (
              <section key={d} style={{ marginBottom: 14 }}>
                <h2 style={{ fontSize: 14, margin: "6px 0", color: "#e60000" }}>{d}</h2>
                {list.map((e) => (
                  <article key={e.id} style={{ background: "#fff", border: "1px solid #e0e0e0", borderRadius: 8, padding: 10, marginBottom: 6 }}>
                    <div style={{ fontWeight: 800, fontSize: 14 }}>{e.store_name} <span style={{ fontWeight: 400, color: "#888", fontSize: 12 }}>{e.pref}</span></div>
                    <div style={{ fontSize: 12, color: "#555", margin: "2px 0" }}>{e.event_name} {(e.cast_names ?? []).join(" ")}</div>
                    <div style={{ fontSize: 12, color: "#444", lineHeight: 1.5, overflowWrap: "anywhere" }}>{(e.detail ?? "").slice(0, 120)}</div>
                    <div style={{ fontSize: 11, color: "#999", marginTop: 4 }}>
                      開催年: {e.year_status === "INFERRED" ? "推定" : e.year_status} ・ 出典: {e.source === "x" ? "X 投稿" : e.source ?? "不明"}
                      {e.x_url && <> ・ <a href={e.x_url} target="_blank" rel="noopener noreferrer" style={{ color: "#06c" }}>元の投稿</a></>}
                    </div>
                  </article>
                ))}
              </section>
            ))}
          </>
        )}
      </main>
    </div>
  );
}

function Notice({ tone, children }: { tone: "warn"; children: React.ReactNode }) {
  return <div role="status" style={{ background: tone === "warn" ? "#fff6e5" : "#eef", border: "1px solid #f0c36d", borderRadius: 8, padding: 10, fontSize: 13, lineHeight: 1.7, margin: "10px 0" }}>{children}</div>;
}
