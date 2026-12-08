"use client";

import React, { useEffect, useState } from "react";
import Link from "next/link";
import { useParams } from "next/navigation";
import { parseTableAt, usableImageUrl, type ParsedTable } from "@/lib/blogTable";

type SettingImage = { url: string; caption: string };

type Post = {
  id: string;
  title: string;
  date: string;
  author: string;
  tags: string[];
  summary: string;
  content: string;
  image: string;
  setting_images?: SettingImage[];
};

const C = {
  bg: "#f5f5f5", white: "#ffffff", border: "#e0e0e0",
  red: "#e60000", text: "#222222", sub: "#444444",
  muted: "#888888", dim: "#cccccc",
};

function renderInline(text: string): React.ReactNode[] {
  const parts: React.ReactNode[] = [];
  const re = /\*\*(.+?)\*\*/g;
  let last = 0, m: RegExpExecArray | null;
  while ((m = re.exec(text)) !== null) {
    if (m.index > last) parts.push(text.slice(last, m.index));
    parts.push(<strong key={m.index} style={{ fontWeight: 800, color: C.text }}>{m[1]}</strong>);
    last = m.index + m[0].length;
  }
  if (last < text.length) parts.push(text.slice(last));
  return parts;
}

function renderTable(t: ParsedTable, key: number) {
  const cell: React.CSSProperties = {
    padding: "8px 10px", border: `1px solid ${C.border}`, textAlign: "left",
    fontSize: 13, lineHeight: 1.6, verticalAlign: "top", color: C.sub,
  };
  return (
    <div key={key} style={{ margin: "14px 0", overflowX: "auto", maxWidth: "100%" }}>
      <table style={{ borderCollapse: "collapse", minWidth: "100%", background: C.white }}>
        <thead>
          <tr>
            {t.header.map((h, ci) => (
              <th key={ci} style={{ ...cell, background: C.red, color: "#ffffff", fontWeight: 800, border: `1px solid ${C.red}`, whiteSpace: "nowrap" }}>
                {renderInline(h)}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {t.rows.map((r, ri) => (
            <tr key={ri} style={{ background: ri % 2 === 0 ? C.white : "#f5f5f5" }}>
              {r.map((c, ci) => <td key={ci} style={cell}>{renderInline(c)}</td>)}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function renderContent(text: string) {
  const lines = text.split("\n");
  const out: React.ReactNode[] = [];
  for (let i = 0; i < lines.length; i++) {
    const tbl = parseTableAt(lines, i);
    if (tbl) { out.push(renderTable(tbl, i)); i += tbl.consumed - 1; continue; }
    out.push(renderLine(lines[i], i));
  }
  return out;
}

function renderLine(line: string, i: number): React.ReactNode {
  {
    if (line.startsWith("## ")) return (
      <h2 key={i} style={{
        color: C.text, fontSize: 18, fontWeight: 900,
        margin: "28px 0 10px", paddingBottom: 6,
        borderBottom: `2px solid ${C.red}`,
      }}>
        {line.replace("## ", "")}
      </h2>
    );
    if (line.startsWith("### ")) return (
      <h3 key={i} style={{
        color: C.text, fontSize: 15, fontWeight: 800,
        margin: "20px 0 8px", paddingLeft: 10,
        borderLeft: `3px solid ${C.red}`,
      }}>
        {line.replace("### ", "")}
      </h3>
    );
    if (line.startsWith("# ")) return (
      <h1 key={i} style={{ color: C.text, fontSize: 22, fontWeight: 900, margin: "24px 0 12px" }}>
        {line.replace("# ", "")}
      </h1>
    );
    if (line.startsWith("- ") || line.startsWith("・")) {
      const body = line.replace(/^[-・]\s*/, "");
      return (
        <div key={i} style={{ display: "flex", gap: 8, margin: "4px 0 4px 8px" }}>
          <span style={{ color: C.red, fontWeight: 900, flexShrink: 0 }}>▶</span>
          <p style={{ margin: 0, lineHeight: 1.75, color: C.sub }}>{renderInline(body)}</p>
        </div>
      );
    }
    if (line === "") return <div key={i} style={{ height: 10 }} />;
    if (line.startsWith("---")) return <hr key={i} style={{ border: "none", borderTop: `1px solid ${C.border}`, margin: "20px 0" }} />;
    // 画像: ![caption](url)
    if (line.startsWith("![")) {
      const imgMatch = line.match(/^!\[([^\]]*)\]\(([^)]+)\)$/);
      if (imgMatch) {
        const [, caption, url] = imgMatch;
        return (
          <div key={i} style={{ margin: "16px 0" }}>
            {/* eslint-disable-next-line @next/next/no-img-element */}
            <img src={url} alt={caption} style={{ width: "100%", borderRadius: 8, display: "block" }} loading="lazy" />
            {caption && <p style={{ fontSize: 12, color: C.muted, margin: "6px 0 0", textAlign: "center" }}>{caption}</p>}
          </div>
        );
      }
    }
    return <p key={i} style={{ margin: "0 0 12px", lineHeight: 1.85, color: C.sub }}>{renderInline(line)}</p>;
  }
}

export default function BlogPostPage() {
  const params = useParams();
  const slug = params?.slug as string;
  const [post, setPost] = useState<Post | null>(null);
  const [notFound, setNotFound] = useState(false);

  useEffect(() => {
    if (!slug) return;
    fetch("/blog_posts.json").then(r => r.json()).then((posts: Post[]) => {
      const found = posts.find(p => p.id === slug);
      if (found) setPost(found);
      else setNotFound(true);
    }).catch(() => setNotFound(true));
  }, [slug]);

  if (notFound) return (
    <div style={{ background: C.bg, minHeight: "100vh", display: "flex", alignItems: "center", justifyContent: "center", fontFamily: "'Hiragino Kaku Gothic ProN','Noto Sans JP',sans-serif" }}>
      <div style={{ textAlign: "center" }}>
        <div style={{ fontSize: 48, marginBottom: 16 }}>📭</div>
        <div style={{ color: C.muted, marginBottom: 12 }}>記事が見つかりません</div>
        <Link href="/blog" style={{ color: C.red, fontSize: 13 }}>← ブログ一覧へ</Link>
      </div>
    </div>
  );

  if (!post) return (
    <div style={{ background: C.bg, minHeight: "100vh", display: "flex", alignItems: "center", justifyContent: "center" }}>
      <div style={{ color: C.muted }}>読み込み中...</div>
    </div>
  );

  return (
    <div style={{ background: C.bg, minHeight: "100vh", color: C.text, fontFamily: "'Hiragino Kaku Gothic ProN','Noto Sans JP',sans-serif" }}>

      {/* ヘッダー */}
      <header style={{
        position: "sticky", top: 0, zIndex: 100,
        background: C.white, borderBottom: `3px solid ${C.red}`,
        boxShadow: "0 2px 8px rgba(0,0,0,.08)",
      }}>
        <div style={{ maxWidth: 1160, margin: "0 auto", padding: "0 16px", display: "flex", alignItems: "center", gap: 16, height: 52 }}>
          <Link href="/blog" style={{ color: C.muted, textDecoration: "none", fontSize: 13 }}>← ブログ一覧</Link>
          <span style={{ color: C.border }}>|</span>
          <Link href="/" style={{ color: C.muted, textDecoration: "none", fontSize: 12 }}>トップ</Link>
        </div>
      </header>

      <div style={{ maxWidth: 760, margin: "0 auto", padding: "28px 16px 80px" }}>

        {/* メタ情報 */}
        <div style={{ display: "flex", gap: 7, flexWrap: "wrap", alignItems: "center", marginBottom: 14 }}>
          <span style={{ background: "#fff0f0", color: C.red, fontSize: 12, fontWeight: 700, padding: "3px 10px", borderRadius: 3, border: `1px solid #ffaaaa` }}>
            📅 {post.date}
          </span>
          {post.tags.map(t => (
            <span key={t} style={{ background: "#f5f5f5", color: C.muted, fontSize: 11, padding: "3px 9px", borderRadius: 3, border: `1px solid ${C.border}` }}>
              #{t}
            </span>
          ))}
        </div>

        {/* タイトル */}
        <h1 style={{ color: C.text, fontSize: 24, fontWeight: 900, lineHeight: 1.4, marginBottom: 8, borderLeft: `4px solid ${C.red}`, paddingLeft: 14 }}>
          {post.title}
        </h1>
        <div style={{ color: C.muted, fontSize: 12, marginBottom: 24 }}>by {post.author}</div>

        {/* 機種画像 */}
        {usableImageUrl(post.image) && post.image && (
          <div style={{ marginBottom: 24, borderRadius: 10, overflow: "hidden", border: `1px solid ${C.border}`, background: "#f0f0f0", maxHeight: 320, display: "flex", alignItems: "center", justifyContent: "center" }}>
            {/* eslint-disable-next-line @next/next/no-img-element */}
            <img
              src={post.image}
              alt={post.title}
              style={{ width: "100%", maxHeight: 320, objectFit: "contain", display: "block" }}
              onError={e => { (e.currentTarget as HTMLImageElement).style.display = "none"; }}
            />
          </div>
        )}

        {/* 本文 */}
        <div style={{
          background: C.white, border: `1px solid ${C.border}`,
          borderRadius: 8, padding: "24px 24px",
        }}>
          {renderContent(post.content)}
        </div>

        {/* 設定濃厚画面ギャラリー */}
        {post.setting_images && post.setting_images.length > 0 && (
          <div style={{ marginTop: 28 }}>
            <div style={{ display: "flex", alignItems: "center", gap: 8, marginBottom: 14 }}>
              <div style={{ width: 4, height: 20, background: C.red, borderRadius: 2 }} />
              <h2 style={{ fontSize: 17, fontWeight: 900, color: C.text, margin: 0 }}>設定濃厚画面</h2>
            </div>
            <div style={{
              display: "grid",
              gridTemplateColumns: "repeat(auto-fill, minmax(200px, 1fr))",
              gap: 12,
            }}>
              {post.setting_images.map((img, i) => (
                <div key={i} style={{
                  background: "#f8f8f8", border: `1px solid ${C.border}`,
                  borderRadius: 8, overflow: "hidden",
                  display: "flex", flexDirection: "column",
                }}>
                  {usableImageUrl(img.url) && (
                    // eslint-disable-next-line @next/next/no-img-element
                    <img
                      src={img.url}
                      alt={img.caption}
                      style={{ width: "100%", height: "auto", maxHeight: 220, objectFit: "contain", display: "block", background: "#f0f0f0" }}
                      loading="lazy"
                      onError={e => { (e.currentTarget as HTMLImageElement).parentElement!.style.display = "none"; }}
                    />
                  )}
                  <div style={{ padding: "6px 8px", fontSize: 11, color: C.muted, lineHeight: 1.4 }}>
                    {img.caption}
                  </div>
                </div>
              ))}
            </div>
          </div>
        )}

        {/* フッターナビ */}
        <div style={{ marginTop: 28, display: "flex", justifyContent: "space-between", borderTop: `1px solid ${C.border}`, paddingTop: 20 }}>
          <Link href="/blog" style={{ color: C.red, fontSize: 13, textDecoration: "none", fontWeight: 700 }}>← 記事一覧に戻る</Link>
          <Link href="/" style={{ color: C.muted, fontSize: 13, textDecoration: "none" }}>トップへ →</Link>
        </div>
      </div>

      <footer style={{ textAlign: "center", padding: "24px 16px", borderTop: `1px solid ${C.border}`, background: C.white, color: C.muted, fontSize: 11 }}>
        © メシウマ稼働株式会社
      </footer>
    </div>
  );
}
