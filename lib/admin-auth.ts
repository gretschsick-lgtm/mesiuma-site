// 管理 API の認可。/api/admin/* は service_role で DB を操作するため、必ず先頭でこれを通す。
// この版は緊急封鎖: 管理者認証の土台が入るまで、全リクエストを 401 で拒否する（fail closed）。
import { NextRequest, NextResponse } from "next/server";

export async function requireAdmin(_req: NextRequest): Promise<NextResponse | null> {
  return NextResponse.json({ error: "unauthenticated" }, { status: 401, headers: { "cache-control": "no-store" } });
}
