// コンプリート API は廃止済み。データは返さない。
export function GET() {
  return Response.json(
    { error: "gone", message: "コンプリート機能は終了しました" },
    { status: 410, headers: { "x-robots-tag": "noindex" } },
  );
}
