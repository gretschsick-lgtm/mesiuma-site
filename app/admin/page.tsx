"use client";

import { useEffect, useState, useMemo } from "react";
import Link from "next/link";

// ─── 型 ────────────────────────────────────────────────────────────────
type Event = {
  id?: string;
  store?: string;
  store_name?: string;
  date?: string;
  area?: string;
  pref?: string;
};

type MachineStore = {
  store_id: string;
  store_name: string;
  pref?: string;
  city?: string;
  machines?: unknown[];
};

// ─── ユーティリティ ──────────────────────────────────────────────────
function fmtNum(n: number) {
  return n.toLocaleString("ja-JP");
}

function StatCard({
  label,
  value,
  sub,
  color = "blue",
}: {
  label: string;
  value: string | number;
  sub?: string;
  color?: "blue" | "green" | "orange" | "purple" | "red";
}) {
  const colors = {
    blue: "from-blue-500 to-blue-700",
    green: "from-green-500 to-green-700",
    orange: "from-orange-400 to-orange-600",
    purple: "from-purple-500 to-purple-700",
    red: "from-red-500 to-red-700",
  };
  return (
    <div
      className={`bg-gradient-to-br ${colors[color]} rounded-xl p-4 text-white shadow-lg`}
    >
      <div className="text-sm opacity-80 mb-1">{label}</div>
      <div className="text-3xl font-bold">{fmtNum(Number(value))}</div>
      {sub && <div className="text-xs opacity-70 mt-1">{sub}</div>}
    </div>
  );
}

// ─── メイン ──────────────────────────────────────────────────────────
export default function AdminPage() {
  const [events, setEvents] = useState<Event[]>([]);
  const [storeCount, setStoreCount] = useState(0);
  const [machineStores, setMachineStores] = useState<MachineStore[]>([]);
  const [loading, setLoading] = useState(true);
  const [now] = useState(new Date());

  useEffect(() => {
    Promise.all([
      fetch("/events_public.json").then((r) => r.json()).then((d) => d?.events ?? d ?? []).catch(() => []),
      // 店舗総数・都道府県は stores.json から取得（areas.json は廃止済みで存在しない）
      fetch("/stores.json").then((r) => r.json()).catch(() => []),
      // store_machines.json は「店舗名 → 台数情報」のオブジェクト（配列ではない）
      fetch("/store_machines.json").then((r) => r.json()).catch(() => ({})),
    ]).then(([ev, stores, mach]) => {
      const storeList: { name?: string; pref?: string }[] = Array.isArray(stores) ? stores : [];
      const prefByName = new Map(storeList.map((st) => [st.name ?? "", st.pref ?? ""]));
      setStoreCount(storeList.length);
      setEvents(Array.isArray(ev) ? ev : []);
      const names = mach && typeof mach === "object" && !Array.isArray(mach) ? Object.keys(mach) : [];
      setMachineStores(
        names.map((name) => ({ store_id: name, store_name: name, pref: prefByName.get(name) || undefined })),
      );
      setLoading(false);
    }).catch(() => setLoading(false));
  }, []);

  // イベント統計
  const eventStats = useMemo(() => {
    if (!events.length) return null;

    // 都道府県別
    const byPref: Record<string, number> = {};
    for (const e of events) {
      const p = e.pref || e.area || "不明";
      byPref[p] = (byPref[p] || 0) + 1;
    }
    const topPref = Object.entries(byPref)
      .sort((a, b) => b[1] - a[1])
      .slice(0, 8);

    // 今日以降のイベント
    const todayStr = now.toISOString().slice(0, 10);
    const upcoming = events.filter((e) => (e.date || "") >= todayStr).length;

    return { topPref, upcoming };
  }, [events, now]);

  // 機種データがある店舗の都道府県別
  const machinesByPref = useMemo(() => {
    const byPref: Record<string, number> = {};
    for (const s of machineStores) {
      const p = s.pref || "不明";
      byPref[p] = (byPref[p] || 0) + 1;
    }
    return Object.entries(byPref)
      .sort((a, b) => b[1] - a[1])
      .slice(0, 10);
  }, [machineStores]);

  if (loading) {
    return (
      <div className="min-h-screen bg-gray-950 flex items-center justify-center">
        <div className="text-white text-xl">読み込み中...</div>
      </div>
    );
  }


  return (
    <div className="min-h-screen bg-gray-950 text-white">
      {/* ヘッダー */}
      <div className="bg-gradient-to-r from-gray-900 to-gray-800 border-b border-gray-700 px-6 py-4">
        <div className="max-w-6xl mx-auto flex items-center justify-between">
          <div>
            <h1 className="text-2xl font-bold text-white">📊 管理ダッシュボード</h1>
            <p className="text-sm text-gray-400 mt-1">
              {now.toLocaleDateString("ja-JP", {
                year: "numeric",
                month: "long",
                day: "numeric",
                weekday: "short",
                hour: "2-digit",
                minute: "2-digit",
              })}
            </p>
          </div>
          <Link
            href="/"
            className="text-sm text-blue-400 hover:text-blue-300 transition"
          >
            ← サイトに戻る
          </Link>
        </div>
      </div>

      <div className="max-w-6xl mx-auto px-4 py-8 space-y-8">
        {/* ─── サマリーカード ─── */}
        <section>
          <h2 className="text-lg font-semibold text-gray-300 mb-4">📦 データサマリー</h2>
          <div className="grid grid-cols-2 md:grid-cols-3 gap-4">
            <StatCard label="登録店舗数" value={storeCount} sub="全国47都道府県" color="blue" />
            <StatCard label="台数データ店舗" value={machineStores.length} sub={`${fmtNum(machineStores.length)} / ${fmtNum(storeCount)}`} color="green" />
            <StatCard label="イベント数" value={events.length} sub={eventStats ? `今後: ${eventStats.upcoming}件` : ""} color="purple" />
          </div>
        </section>

        {/* ─── 台数データカバレッジ ─── */}
        <section className="bg-gray-900 rounded-xl p-5 border border-gray-800">
          <h3 className="text-base font-bold text-blue-400 mb-4">
            🗾 台数データ取得済み都道府県
          </h3>
          <div className="grid grid-cols-2 md:grid-cols-5 gap-2">
            {machinesByPref.map(([pref, cnt]) => (
              <div key={pref} className="bg-gray-800 rounded-lg p-2 text-center">
                <div className="text-xs text-gray-400">{pref}</div>
                <div className="text-white font-bold">{cnt}店</div>
              </div>
            ))}
          </div>
          <p className="text-xs text-gray-500 mt-3">
            ※ 全国{fmtNum(storeCount)}店舗中 {machineStores.length}店舗取得済み
            （{storeCount ? Math.round((machineStores.length / storeCount) * 100) : 0}%）
          </p>
        </section>

        {/* ─── 分析ツールリンク ─── */}
        <section>
          <h2 className="text-lg font-semibold text-gray-300 mb-4">🔗 外部ツール</h2>
          <div className="grid md:grid-cols-2 gap-4">
            <a
              href="https://vercel.com/dashboard"
              target="_blank"
              rel="noopener noreferrer"
              className="bg-gray-900 border border-gray-700 hover:border-blue-500 rounded-xl p-4 transition group"
            >
              <div className="text-blue-400 text-lg mb-1">▲ Vercel Analytics</div>
              <div className="text-sm text-gray-400 group-hover:text-gray-300">
                ページビュー・訪問者数・Core Web Vitals
              </div>
            </a>
            <a
              href="https://github.com/gretschsick-lgtm/mesiuma-site/actions"
              target="_blank"
              rel="noopener noreferrer"
              className="bg-gray-900 border border-gray-700 hover:border-green-500 rounded-xl p-4 transition group"
            >
              <div className="text-green-400 text-lg mb-1">⚡ GitHub Actions</div>
              <div className="text-sm text-gray-400 group-hover:text-gray-300">
                自動収集スクリプトの実行ログ
              </div>
            </a>
          </div>
        </section>

        {/* ─── 自動収集スケジュール ─── */}
        <section className="bg-gray-900 rounded-xl p-5 border border-gray-800">
          <h3 className="text-base font-bold text-yellow-400 mb-4">
            ⏱ 自動収集スケジュール
          </h3>
          <div className="space-y-3">
            {[
              {
                name: "イベント情報",
                schedule: "3時間ごと（6並列）",
                file: "update_events.yml",
                color: "blue",
              },
              {
                name: "台数・機種データ",
                schedule: "3時間ごと（8地域並列）",
                file: "update_machines.yml",
                color: "green",
              },
            ].map((item) => (
              <div
                key={item.name}
                className="flex items-center justify-between p-3 bg-gray-800 rounded-lg"
              >
                <div>
                  <div className="text-sm font-medium text-white">{item.name}</div>
                  <div className="text-xs text-gray-500 mt-0.5">{item.file}</div>
                </div>
                <div className="text-sm text-yellow-300 font-mono">{item.schedule}</div>
              </div>
            ))}
          </div>
        </section>
      </div>
    </div>
  );
}
