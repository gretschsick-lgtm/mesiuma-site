import type { Metadata } from "next";
import CalendarClient from "./calendar-client";

export const metadata: Metadata = {
  title: "全国イベントカレンダー | メシウマ稼働株式会社",
  description: "全国のパチンコ・パチスロ来店イベントを日付・都道府県・店舗・演者で絞り込み。確認できた情報のみ掲載します。",
};

export default function Page() {
  return <CalendarClient />;
}
