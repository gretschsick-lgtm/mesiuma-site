// ブログ Markdown 表パーサの回帰テスト（node で lib/blogTable.ts を直接実行）。ネットワーク通信なし。
import { readFileSync } from "node:fs";
import { parseTableAt, splitCells, separatorColumnCount, usableImageUrl } from "../lib/blogTable.ts";

let pass = 0, fail = 0;
const ok = (name, cond, extra = "") => {
  if (cond) pass++; else { fail++; console.log("FAIL:", name, extra); }
};
const eq = (name, a, b) => ok(name, JSON.stringify(a) === JSON.stringify(b), `got=${JSON.stringify(a)} want=${JSON.stringify(b)}`);
const P = (s) => parseTableAt(s.split("\n"), 0);

// 1 基本2列
{ const t = P("| a | b |\n|---|---|\n| 1 | 2 |");
  eq("1.header", t?.header, ["a", "b"]); eq("1.rows", t?.rows, [["1", "2"]]); eq("1.consumed", t?.consumed, 3); }
// 2 6列
{ const t = P("| a | b | c | d | e | f |\n|--|--|--|--|--|--|\n| 1 | 2 | 3 | 4 | 5 | 6 |");
  eq("2.header", t?.header.length, 6); eq("2.row", t?.rows[0], ["1","2","3","4","5","6"]); }
// 3 複数行・順序
{ const t = P("| a | b |\n|---|---|\n| 1 | 2 |\n| 3 | 4 |\n| 5 | 6 |");
  eq("3.rows", t?.rows, [["1","2"],["3","4"],["5","6"]]); }
// 4 空セル
{ const t = P("| a | b | c |\n|---|---|---|\n| 1 |  | 3 |\n|  |  |  |");
  eq("4.rows", t?.rows, [["1","","3"],["","",""]]); }
// 5 太字（解析は文字列保持）
{ const t = P("| a | b |\n|---|---|\n| **x** | y |"); eq("5.bold", t?.rows[0], ["**x**", "y"]); }
// 6 エスケープされたパイプ
{ const t = P("| a | b |\n|---|---|\n| x\\|y | z |"); eq("6.escpipe", t?.rows[0], ["x|y", "z"]);
  eq("6.splitCells", splitCells("| a\\|b | c |"), ["a|b", "c"]); }
// 7 前後にパイプがない形式
{ const t = P("a | b\n---|---\n1 | 2"); eq("7.header", t?.header, ["a", "b"]); eq("7.rows", t?.rows, [["1", "2"]]); }
// 8 正常な区切り行（配置指定つき）
{ eq("8.sep", separatorColumnCount("|:--|:-:|--:|"), 3); eq("8.sep2", separatorColumnCount("| --- | --- |"), 2); }
// 9 不正な区切り行 → 表にしない
{ eq("9.badsep1", P("| a | b |\n|--|x|\n| 1 | 2 |"), null);
  eq("9.badsep2", P("| a | b |\n| 1 | 2 |\n| 3 | 4 |"), null);
  eq("9.badsep3", P("| a | b |\n|-|-|\n| 1 | 2 |"), null);
  eq("9.sepcols", P("| a | b |\n|---|---|---|\n| 1 | 2 |"), null); }
// 10 列数不一致 → null（補完しない）
{ eq("10.short", P("| a | b |\n|---|---|\n| 1 |"), null); eq("10.long", P("| a | b |\n|---|---|\n| 1 | 2 | 3 |"), null); }
// 11 既知の余分な末尾パイプ
{ const t = P("| 設定 | 機械割 | AT |\n|------|--------|--------------||\n| 設定1 | 97.3% | 1/498.7 |");
  eq("11.header", t?.header, ["設定", "機械割", "AT"]); eq("11.rows", t?.rows, [["設定1", "97.3%", "1/498.7"]]); }
// 12 連続する複数の表
{ const lines = "| a | b |\n|---|---|\n| 1 | 2 |\n\n| c | d |\n|---|---|\n| 3 | 4 |".split("\n");
  const t1 = parseTableAt(lines, 0); const t2 = parseTableAt(lines, t1.consumed + 1);
  eq("12.t1", t1?.rows, [["1","2"]]); eq("12.t2", [t2?.header, t2?.rows], [["c","d"],[["3","4"]]]);
  eq("12.blank-not-table", parseTableAt(lines, t1.consumed), null); }
// 13 表の前後の段落は表に含めない
{ const lines = "前の段落\n| a | b |\n|---|---|\n| 1 | 2 |\n後ろの段落".split("\n");
  eq("13.para-not-table", parseTableAt(lines, 0), null);
  const t = parseTableAt(lines, 1); eq("13.consumed", t?.consumed, 3); eq("13.after-not-table", parseTableAt(lines, 4), null); }
// 14 見出し・箇条書きは表に取り込まない
{ const lines = "| a | b |\n|---|---|\n| 1 | 2 |\n## 見出し | x\n- 項目 | y".split("\n");
  const t = parseTableAt(lines, 0); eq("14.stops-at-heading", t?.consumed, 3);
  eq("14.heading-not-head", parseTableAt("## a | b\n|---|---|\n| 1 | 2 |".split("\n"), 0), null);
  eq("14.bullet-not-head", parseTableAt("- a | b\n|---|---|\n| 1 | 2 |".split("\n"), 0), null); }
// 15/16 画像・通常文は表にならない（パイプなし／単独パイプ文）
{ eq("15.img", parseTableAt(["![cap](/blog-images/a.png)", "|---|"], 0), null);
  eq("16.plain", parseTableAt(["ただの文章です。", "次の文章です。"], 0), null);
  eq("16.noend", parseTableAt(["| a | b |"], 0), null); }
// 17 XSS: パーサは文字列のまま返し HTML を生成しない／page.tsx に危険 API が無い
{ const t = P('| <script>alert(1)</script> | <img src=x onerror=alert(1)> |\n|---|---|\n| <b>x</b> | y |');
  eq("17.raw-preserved", t?.header, ["<script>alert(1)</script>", "<img src=x onerror=alert(1)>"]);
  const src = readFileSync(new URL("../app/blog/[slug]/page.tsx", import.meta.url), "utf8");
  ok("17.no-dangerouslySetInnerHTML", !src.includes("dangerouslySetInnerHTML"));
  ok("17.no-innerHTML", !/innerHTML/.test(src));
  const lib = readFileSync(new URL("../lib/blogTable.ts", import.meta.url), "utf8");
  ok("17.lib-no-html", !/innerHTML|dangerouslySet|document\./.test(lib)); }
// 18 全記事: 全89表を解析し、セル内容が原文と完全一致
{ const raw = JSON.parse(readFileSync(new URL("../public/blog_posts.json", import.meta.url), "utf8"));
  const posts = Array.isArray(raw) ? raw : raw.posts;
  let tables = 0, withTable = 0, mism = 0, cellCount = 0, consumedLines = 0;
  const known = new Set(), perPost = {};
  for (const p of posts) {
    const L = p.content.split("\n"); let n = 0;
    for (let i = 0; i < L.length; i++) {
      const t = parseTableAt(L, i);
      if (!t) continue;
      n++; tables++;
      // 独立照合: 原文の各行を単純 split("|") してトリム（コーパスに \| は無い）
      const src = L.slice(i, i + t.consumed).filter((_, k) => k !== 1);
      const want = src.map((l) => { let c = l.trim().split("|").map((x) => x.trim()); if (l.trim().startsWith("|")) c.shift(); if (l.trim().endsWith("|")) c.pop(); return c; });
      const got = [t.header, ...t.rows];
      if (JSON.stringify(got) !== JSON.stringify(want)) { mism++; console.log("MISMATCH", p.id, i); }
      cellCount += got.reduce((a, r) => a + r.length, 0);
      if (/\|\|\s*$/.test(L[i + 1])) known.add(p.id);
      i += t.consumed - 1;
    }
    if (n) { withTable++; perPost[p.id] = n; }
  }
  eq("18.posts", posts.length, 62);
  eq("18.tables", tables, 89);
  eq("18.articles-with-tables", withTable, 46);
  eq("18.articles-without", posts.length - withTable, 16);
  eq("18.cell-mismatch", mism, 0);
  eq("18.known-malformed", [...known].sort(), ["2026-07-13-l-supabinmusume", "2026-07-27-mhrise-sunbreak"]);
  ok("18.cells>0", cellCount > 0);
  console.log(`corpus: tables=${tables} articlesWithTables=${withTable} cells=${cellCount}`);
}

// 19 画像URLの安全処理（空文字・空白・null・undefined・非文字列は使わない／有効URLは無加工）
{ eq("19.empty", usableImageUrl(""), null); eq("19.spaces", usableImageUrl("   "), null);
  eq("19.tab-nl", usableImageUrl("\t\n"), null); eq("19.null", usableImageUrl(null), null);
  eq("19.undef", usableImageUrl(undefined), null); eq("19.number", usableImageUrl(0), null);
  eq("19.object", usableImageUrl({}), null);
  eq("19.valid-local", usableImageUrl("/blog-images/a.png"), "/blog-images/a.png");
  eq("19.valid-https", usableImageUrl("https://example.com/x.jpg?a=1"), "https://example.com/x.jpg?a=1");
  const src = readFileSync(new URL("../app/blog/[slug]/page.tsx", import.meta.url), "utf8");
  ok("19.page-guards-main", /usableImageUrl\(post\.image\)/.test(src));
  ok("19.page-guards-setting", /usableImageUrl\(img\.url\)/.test(src));
  ok("19.page-keeps-caption", /\{img\.caption\}/.test(src));
  ok("19.page-imports", /import \{[^}]*usableImageUrl[^}]*\} from "@\/lib\/blogTable"/.test(src)); }
// 20 実データ: 画像なしの記事数と空の設定画像（データは変更しない。描画側で安全に処理する前提の実数）
{ const raw = JSON.parse(readFileSync(new URL("../public/blog_posts.json", import.meta.url), "utf8"));
  const posts = Array.isArray(raw) ? raw : raw.posts;
  const noMain = posts.filter((p) => usableImageUrl(p.image) === null).length;
  const emptySetting = posts.reduce((a, p) => a + (p.setting_images || []).filter((x) => usableImageUrl(x.url) === null).length, 0);
  eq("20.noMainImage", noMain, 11); eq("20.emptySettingImages", emptySetting, 3); }
console.log(`=> PASS=${pass} FAIL=${fail}`);
process.exit(fail ? 1 : 0);
