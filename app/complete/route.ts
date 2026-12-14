// コンプリート機能は廃止済み。無関係なページへ一律リダイレクトせず、410 Gone で恒久的な終了を示す。
const HTML = `<!doctype html><html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex">
<title>コンプリート機能は終了しました | メシウマ</title></head>
<body style="font-family:sans-serif;max-width:560px;margin:48px auto;padding:0 16px;line-height:1.7">
<h1 style="font-size:20px">コンプリート機能は終了しました</h1>
<p>コンプリートランキング・速報の提供は終了しました。</p>
<p><a href="/">トップページ</a> / <a href="/blog">ブログ</a> / <a href="/stores">ホール検索</a> / <a href="/torisai">店舗取材</a></p>
</body></html>`;

export function GET() {
  return new Response(HTML, {
    status: 410,
    headers: { "content-type": "text/html; charset=utf-8", "x-robots-tag": "noindex" },
  });
}
