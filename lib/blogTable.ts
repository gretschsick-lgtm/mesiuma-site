// ブログ本文の Markdown 表を解析する純粋関数（依存なし・描画は呼び出し側）。
// 方針:
//  - セル内容は変更しない（trim と `\|` → `|` の復元のみ）
//  - 列数が合わない・区切り行が不正な表は null を返し、呼び出し側で従来のテキスト表示に戻す
//  - 区切り行は列数を数える対象（既知の「末尾に余分な `|`」形式 `|---|---||` は許容）
//  - HTML は生成しない（文字列だけを返す。描画は React のエスケープに任せる）

export type ParsedTable = {
  header: string[];
  rows: string[][];
  /** 表が占める行数（ヘッダー + 区切り + データ行） */
  consumed: number;
};

/** 1 行をセルに分割する。`\|` はセル内のパイプとして復元する。外側のパイプは取り除く。 */
export function splitCells(line: string): string[] {
  const s = line.trim();
  const out: string[] = [];
  let cur = "";
  for (let i = 0; i < s.length; i++) {
    const c = s[i];
    if (c === "\\" && s[i + 1] === "|") { cur += "|"; i++; continue; }
    if (c === "|") { out.push(cur); cur = ""; continue; }
    cur += c;
  }
  out.push(cur);
  if (s.startsWith("|")) out.shift();
  if (s.endsWith("|") && !s.endsWith("\\|")) out.pop();
  return out.map((x) => x.trim());
}

const SEP_CELL = /^(?:-{2,}:?|:-+:?)$/; // `--` 以上、または配置指定つき（`:-:` など）

/** 区切り行ならセル数（余分な末尾の空セルを除く）を返す。区切り行でなければ null。 */
export function separatorColumnCount(line: string): number | null {
  if (!line.includes("|")) return null;
  const cells = splitCells(line);
  while (cells.length > 0 && cells[cells.length - 1] === "") cells.pop();
  if (cells.length === 0) return null;
  return cells.every((c) => SEP_CELL.test(c)) ? cells.length : null;
}

function isBlockBreak(line: string): boolean {
  return (
    line.trim() === "" ||
    !line.includes("|") ||
    line.startsWith("#") ||
    line.startsWith("- ") ||
    line.startsWith("・") ||
    line.startsWith("![")
  );
}

/** lines[start] から始まる表を解析する。表でない・壊れている場合は null。 */
export function parseTableAt(lines: string[], start: number): ParsedTable | null {
  const head = lines[start];
  const sep = lines[start + 1];
  if (head === undefined || sep === undefined) return null;
  if (!head.includes("|") || isBlockBreak(head)) return null;
  const header = splitCells(head);
  const sepCols = separatorColumnCount(sep);
  if (sepCols === null || sepCols !== header.length) return null;
  const rows: string[][] = [];
  let j = start + 2;
  while (j < lines.length && !isBlockBreak(lines[j])) {
    const cells = splitCells(lines[j]);
    if (cells.length !== header.length) return null; // 補完せずテキスト表示へ戻す
    rows.push(cells);
    j++;
  }
  return { header, rows, consumed: j - start };
}

/** 画像 URL として使える文字列だけを返す（空文字・空白のみ・null・undefined・非文字列は null）。値は加工しない。 */
export function usableImageUrl(u: unknown): string | null {
  return typeof u === "string" && u.trim() !== "" ? u : null;
}
