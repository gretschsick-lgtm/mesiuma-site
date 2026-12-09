#!/usr/bin/env python3
"""
ブログ公開前の品質ゲート（検証専用・ローカルCLI）

候補記事（JSON）を、既存の claim 台帳（blog_claims.py）と既存記事・画像から検証し、
READY / READY_TEXT_ONLY / PARTIAL / BLOCKED の判定と固定コードの理由を標準出力へ出す。

設計上の制約:
  - どのファイルにも書き込まない（標準出力のみ）。公開・commit・push もしない。
  - ネットワークに接続しない（画像URLの有効性はローカルファイルの存在でのみ確認）。
  - 既存62記事の未確認claimは評価しない（候補記事のclaimだけを評価）。自己ロックしない。
  - 既存 baseline は「変更検知」にのみ使う。新規・変更されたclaimを免除しない。
  - 内部エラーや不正な候補は BLOCKED として扱う（検証できなかったものを公開可にしない）。

候補ファイルの形式:
  {
    "mode": "new|update（省略時は記事IDの有無で推定。new で既存IDなら DUPLICATE_SLUG）",
    "article": { ...blog_posts.json と同じ形式の1記事... },
    "machine_key": "任意。台帳の機種を明示する場合",
    "image_records": [
      {"url": "...", "kind": "machine|cabinet|game_screen|setting_hint|ending|trophy|other",
       "machine_key": "...", "source_origin": "...", "rights": "EXPLICITLY_ALLOWED",
       "caption": "...(設定示唆画像は記事のキャプションと一致が必要)",
       "visual_check": {"checked_at": "YYYY-MM-DD", "reviewer": "...", "matches_machine": true, "matches_caption": true}}
    ]
  }
画像の確認記録は台帳の外（候補のサイドカー）で扱う。台帳への画像層の追加は設計案として別途報告する。

使い方:
  python scripts/blog_prepublish.py CANDIDATE.json [--today YYYY-MM-DD] [--json]
終了コード: 0=READY/READY_TEXT_ONLY, 1=PARTIAL, 2=BLOCKED（内部エラー含む）
"""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import os
import hashlib
import hmac
import json
import re
import sys
from pathlib import Path

import blog_claims as bc

SCRIPTS_DIR = Path(__file__).resolve().parent
ROOT = SCRIPTS_DIR.parent

DECISIONS = ("READY", "READY_TEXT_ONLY", "VERIFIED_AWAITING_APPROVAL", "PARTIAL", "BLOCKED")
# 記事種別。未指定は最も厳しい DETAILED_ANALYSIS として扱う（種別の指定だけで基準が下がらない）。
ARTICLE_TYPES = ("ANNOUNCEMENT", "MACHINE_OVERVIEW", "DETAILED_ANALYSIS")
DEFAULT_ARTICLE_TYPE = "DETAILED_ANALYSIS"
# 発表速報・機種紹介に含めてはならない詳細解析の見出し・数値項目
DETAIL_HEADINGS = re.compile(r"設定判別|設定示唆|設定差|天井|ゾーン|モード|終了画面|トロフィー|リセット|設定別")
DETAIL_METRICS = frozenset({"at_prob", "cz_prob", "reg_prob", "bb_prob", "bonus_prob", "jackpot_prob", "ceiling", "base", "coin_unit_price", "payout_pct"})
IMAGE_KINDS = ("machine", "cabinet", "game_screen", "setting_hint", "ending", "trophy", "other")
IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".gif")
FACT_STALE_DAYS = 180
# verify_blog.py と同じ承認済み出所（重複定義を避けるため、読めるときはそちらを使う）
try:  # pragma: no cover - import の成否のみ
    from verify_blog import APPROVED_IMAGE_PREFIXES  # type: ignore
except Exception:  # pragma: no cover
    APPROVED_IMAGE_PREFIXES = ("/blog-images/",)

SECRET_PATTERN = re.compile(r"(sk-[A-Za-z0-9]{16,}|ghp_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16}|Bearer\s+[A-Za-z0-9._\-]{20,}|eyJ[A-Za-z0-9_\-]{20,}\.[A-Za-z0-9_\-]{10,})")

# コード → (重大度, 説明)。重大度は BLOCK / PARTIAL / INFO
CODES = {
    "CANDIDATE_INVALID": ("BLOCK", "候補ファイルが不正（JSONまたは必須項目）"),
    "INTERNAL_ERROR": ("BLOCK", "検証中に内部エラー（検証できないものは公開不可）"),
    "SECRET_IN_CANDIDATE": ("BLOCK", "認証情報らしき文字列が候補に含まれる"),
    "MACHINE_UNRESOLVED": ("BLOCK", "機種を台帳の完全一致で特定できない"),
    "MACHINE_AMBIGUOUS": ("BLOCK", "同名別スペック等で機種が一意に定まらない"),
    "MODEL_NUMBER_UNCONFIRMED": ("BLOCK", "型式が確認済み(またはNOT_PUBLISHED)ではない"),
    "MODEL_NUMBER_MISMATCH": ("BLOCK", "記事の型式と台帳の型式が一致しない"),
    "KIND_MISMATCH": ("BLOCK", "パチンコ/パチスロ区分が台帳と一致しない"),
    "DUPLICATE_SLUG": ("BLOCK", "既存記事と記事IDが重複"),
    "DUPLICATE_ARTICLE": ("BLOCK", "同一機種の既存記事がある"),
    "CLAIM_WRONG_MACHINE": ("BLOCK", "別機種の根拠に紐付いている"),
    "CLAIM_SETTING_MISMATCH": ("BLOCK", "設定（1〜6など）が根拠と一致しない"),
    "CLAIM_METRIC_MISMATCH": ("BLOCK", "項目が根拠と一致しない"),
    "CLAIM_CONFLICTING": ("BLOCK", "数値・単位が根拠と食い違う"),
    "CLAIM_STALE": ("BLOCK", "記事の該当箇所が検証後に変更されている"),
    "DATE_SEMANTICS_MISMATCH": ("BLOCK", "導入日と発表日・納品日（予定と実績）が混同されている"),
    "ARTICLE_NUMERIC_CONTRADICTION": ("BLOCK", "記事内で同じ項目の数値が矛盾している"),
    "ARTICLE_TYPE_INVALID": ("BLOCK", "記事種別が不正（ANNOUNCEMENT / MACHINE_OVERVIEW / DETAILED_ANALYSIS）"),
    "ARTICLE_TYPE_EXCEEDS_SCOPE": ("BLOCK", "発表速報・機種紹介に詳細解析の内容（設定別数値・天井・設定判別等）が含まれる"),
    "IDENTITY_BASIS_MISSING": ("BLOCK", "型式が未確認の記事に、機種同一性の根拠（公式名称・発行主体・区分の一次資料）と同名別機種でない確認がない"),
    "ANNOUNCEMENT_FIELDS_MISSING": ("BLOCK", "発表速報の必須情報（公式名称・発表日・出典）が根拠付きで揃っていない"),
    "UNANNOUNCED_NOT_STATED": ("PARTIAL", "未発表・未確認の項目が本文で明示されていない"),
    "NUMERIC_EXPRESSION_UNPARSED": ("PARTIAL", "意味を確定できない数値表現がある（要確認。黙って無視しない）"),
    "NOT_APPLICABLE_MISUSED": ("BLOCK", "数値・日付の主張が NOT_APPLICABLE（検証対象外）として登録されている"),
    "APPROVAL_UNVERIFIED": ("PARTIAL", "公開承認の記録に人間の署名（BLOG_APPROVAL_KEY による HMAC）が確認できない。候補ファイルの自己申告は承認ではない"),
    "APPROVAL_INVALID": ("PARTIAL", "公開承認の記録が不正または記事内容と一致しない（承認後に記事が変更された等）"),
    "AI_CHECKED_PENDING_APPROVAL": ("AWAIT", "AI が一次資料で確認済み。人間の公開承認が必要（承認の自動付与はしない）"),
    "CLAIM_UNVERIFIED": ("PARTIAL", "根拠が未成熟（出典URLのみ・位置情報なし等）"),
    "NUMERIC_CLAIM_NO_BINDING": ("PARTIAL", "数値の主張に根拠（fact）の紐付けがない"),
    "FACT_OLD": ("PARTIAL", "根拠の確認日が古い（再確認が必要）"),
    "IMAGE_URL_EMPTY": ("PARTIAL", "画像URLが空（画像なしとして扱う項目の記録不備）"),
    "IMAGE_NOT_RECORDED": ("PARTIAL", "画像の確認記録がない"),
    "IMAGE_VISUAL_UNCONFIRMED": ("PARTIAL", "画像と機種の一致の目視確認記録がない（手動確認が必要）"),
    "IMAGE_CHECK_DATE_MISSING": ("PARTIAL", "画像の確認日・確認者がない"),
    "IMAGE_FILE_MISSING": ("BLOCK", "画像ファイルが存在しない"),
    "IMAGE_FORMAT_INVALID": ("BLOCK", "画像の形式（拡張子）が不正"),
    "IMAGE_SOURCE_UNAPPROVED": ("BLOCK", "画像の出所が承認済みではない"),
    "IMAGE_RIGHTS_UNCONFIRMED": ("BLOCK", "画像の掲載許可が明示されていない"),
    "IMAGE_OTHER_MACHINE": ("BLOCK", "画像が別機種の記録になっている"),
    "IMAGE_KIND_INVALID": ("BLOCK", "画像の区分が不正"),
    "IMAGE_CAPTION_MISMATCH": ("BLOCK", "設定示唆などのキャプションが確認記録と一致しない"),
    "IMAGE_REUSED": ("BLOCK", "同一画像が別の記事・別機種に流用されている"),
    "LEGACY_UNCHANGED_UNVERIFIED": ("INFO", "既存の未変更claim（baselineは承認ではない）"),
    "TEXT_ONLY": ("INFO", "画像なし（本文のみ）"),
}


def reason(code: str, where: str = "", detail: str = "") -> dict:
    sev, msg = CODES[code]
    return {"code": code, "severity": sev, "message": msg, "where": where, "detail": detail}


# ───────────────────────── 入力 ─────────────────────────
def load_candidate(path: Path) -> tuple[dict | None, list[dict]]:
    try:
        raw = path.read_text(encoding="utf-8")
        cand = json.loads(raw)
    except Exception as e:
        return None, [reason("CANDIDATE_INVALID", "file", f"{type(e).__name__}")]
    if not isinstance(cand, dict) or not isinstance(cand.get("article"), dict):
        return None, [reason("CANDIDATE_INVALID", "article", "article が無い")]
    art = cand["article"]
    for k in ("id", "title", "content"):
        if not isinstance(art.get(k), str) or not art[k].strip():
            return None, [reason("CANDIDATE_INVALID", f"article.{k}", "必須の文字列が無い")]
    if "image_records" in cand and not isinstance(cand["image_records"], list):
        return None, [reason("CANDIDATE_INVALID", "image_records", "list ではない")]
    if SECRET_PATTERN.search(raw):
        return None, [reason("SECRET_IN_CANDIDATE", "file", "（内容は表示しない）")]
    return cand, []


# ───────────────────────── 機種の同一性 ─────────────────────────
def check_identity(art: dict, cand: dict, led: dict, posts: list[dict], is_update: bool, article_type: str = DEFAULT_ARTICLE_TYPE) -> tuple[str | None, list[dict]]:
    """posts は「候補以外の既存記事」。is_update は候補IDが既存記事に存在するか。"""
    out: list[dict] = []
    machines = led.get("machines", [])
    key = cand.get("machine_key")
    hint = bc.article_hints(art)
    if key:
        m = next((x for x in machines if x.get("machine_key") == key), None)
        if m is None:
            out.append(reason("MACHINE_UNRESOLVED", "machine_key", "台帳に無い machine_key"))
            return None, out
    else:
        res = bc.machine_candidates(art, machines)
        if res["machine_key"] is None:
            code = "MACHINE_AMBIGUOUS" if res["reason"] == "ambiguous_multiple_machines" else "MACHINE_UNRESOLVED"
            out.append(reason(code, "article", res["reason"] or ""))
            return None, out
        key = res["machine_key"]
        m = next(x for x in machines if x["machine_key"] == key)
    # 型式
    st = m.get("model_number_status", "UNKNOWN")
    if not ((st == "CONFIRMED" and m.get("model_numbers")) or st == "NOT_PUBLISHED"):
        if st != "CONFLICTING" and article_type in ("ANNOUNCEMENT", "MACHINE_OVERVIEW"):
            # 型式が未確認でも、十分な識別根拠があれば発表速報・機種紹介に限り許容する（詳細解析は不可）
            out += check_identity_basis(m, key, led, article_type)
        else:
            out.append(reason("MODEL_NUMBER_UNCONFIRMED", key, st))
    elif st == "CONFIRMED" and hint["model_number"]:
        ours = bc.nfkc(hint["model_number"]).replace(" ", "")
        if ours not in [bc.nfkc(x).replace(" ", "") for x in m.get("model_numbers", [])]:
            out.append(reason("MODEL_NUMBER_MISMATCH", key, "記事の型式が台帳に無い"))
    if hint["kind_hint"] and m.get("kind") and hint["kind_hint"] != m["kind"]:
        out.append(reason("KIND_MISMATCH", key, f'{hint["kind_hint"]} != {m["kind"]}'))
    # 重複: 意図が new なのに既存IDがある → DUPLICATE_SLUG。update は同一ID自身を除いて機種重複を見る
    if is_update and cand.get("mode") == "new":
        out.append(reason("DUPLICATE_SLUG", art["id"], "mode=new だが同じIDの記事が既にある"))
    for p in posts:
        ph = bc.article_hints(p)
        if bc.slug(ph["title_name"]) == bc.slug(hint["title_name"]) and bc.slug(ph["title_name"]):
            out.append(reason("DUPLICATE_ARTICLE", p["id"], "同一機種名の既存記事"))
            break
    return key, out


def check_identity_basis(m: dict, key: str, led: dict, article_type: str) -> list[dict]:
    """型式未確認の機種の同一性根拠。公式名称・発行主体(メーカー/製造元/発売元)・区分の一次資料 fact と、
    同名別機種でないことの確認（evidence 付き）が必要。AI 確認の fact でも可（人間承認とは別管理）。"""
    basis = m.get("identity_basis") or {}
    facts = {f["fact_id"]: f for f in led.get("facts", [])}
    sources = {x["source_id"]: x for x in led.get("sources", [])}
    keys: set[str] = set()
    for fid in basis.get("facts") or []:
        f = facts.get(fid)
        if not f or f.get("machine_key") != key:
            return [reason("IDENTITY_BASIS_MISSING", key, f"fact が存在しない/別機種: {fid}")]
        tier, _ = bc.fact_ai_eligibility(f, sources.get(f.get("source_id")), m)
        tier2, _ = bc.fact_eligibility(f, sources.get(f.get("source_id")), m)
        if not (tier or tier2):
            return [reason("IDENTITY_BASIS_MISSING", key, f"根拠として成立しない fact: {fid}")]
        keys.add(f.get("fact_key"))
    hc = basis.get("homonym_check") or {}
    need_ok = ("official_name" in keys) and (keys & {"maker", "producer", "seller"}) and (keys & {"kind", "machine_type"})
    if not (need_ok and hc.get("status") == "CONFIRMED_DISTINCT" and str(hc.get("evidence") or "").strip()):
        return [reason("IDENTITY_BASIS_MISSING", key, "official_name + 発行主体 + 区分 と homonym_check(CONFIRMED_DISTINCT+evidence) が必要")]
    return []


def check_scope(art: dict, claims: list[dict], article_type: str) -> list[dict]:
    """発表速報・機種紹介に詳細解析の内容を持ち込ませない（記事種別による基準回避の防止）。"""
    out: list[dict] = []
    if article_type == "DETAILED_ANALYSIS":
        return out
    for ln in art.get("content", "").split("\n"):
        if ln.startswith("#") and DETAIL_HEADINGS.search(bc.nfkc(ln)):
            out.append(reason("ARTICLE_TYPE_EXCEEDS_SCOPE", "heading", bc.clean_text(ln)[:40]))
    for ln in art.get("content", "").split("\n"):
        t = bc.nfkc(ln)
        if not ln.startswith("#") and re.search(r"設定\s*[1-6]", t) and bc.tokenize(t):
            out.append(reason("ARTICLE_TYPE_EXCEEDS_SCOPE", "line", "設定を指定した数値: " + bc.clean_text(ln)[:30]))
    for c in claims:
        if c.get("setting"):
            out.append(reason("ARTICLE_TYPE_EXCEEDS_SCOPE", c["claim_id"], "設定別の数値"))
        elif article_type == "ANNOUNCEMENT" and c.get("metric") in DETAIL_METRICS:
            out.append(reason("ARTICLE_TYPE_EXCEEDS_SCOPE", c["claim_id"], f'metric={c["metric"]}'))
    return out


def check_announcement(art: dict, key: str | None, led: dict) -> list[dict]:
    """発表速報の必須情報: 公式名称・発表日が（AI確認または人間確認の）一次資料 fact として台帳にあり、本文に出典URL。
    未発表項目の明示も求める。"""
    out: list[dict] = []
    facts = [f for f in led.get("facts", []) if f.get("machine_key") == key]
    sources = {x["source_id"]: x for x in led.get("sources", [])}
    machine = next((m for m in led.get("machines", []) if m.get("machine_key") == key), None)

    def has(fk: str) -> bool:
        for f in facts:
            if f.get("fact_key") == fk:
                t1, _ = bc.fact_ai_eligibility(f, sources.get(f.get("source_id")), machine)
                t2, _ = bc.fact_eligibility(f, sources.get(f.get("source_id")), machine)
                if t1 or t2:
                    return True
        return False

    missing = [k for k in ("official_name", "date.announce") if not has(k)]
    if missing or not re.search(r"https?://", art.get("content", "")):
        out.append(reason("ANNOUNCEMENT_FIELDS_MISSING", key or "", ",".join(missing) or "出典URLが本文にない"))
    if not re.search(r"未確認|未発表", art.get("content", "")):
        out.append(reason("UNANNOUNCED_NOT_STATED", "content"))
    return out


_NUM = re.compile(r"\d+(?:\.\d+)?")


def check_unparsed_numbers(art: dict, led: dict) -> list[dict]:
    """既知の数値トークンにも、機種名・URLにも属さない数字を「要確認」として報告する（黙って無視しない）。"""
    names = [art.get("title", "")] + [m.get("official_name", "") for m in led.get("machines", [])]
    out: list[dict] = []
    for i, ln in enumerate(art.get("content", "").split("\n")):
        if ln.startswith("#") or not ln.strip() or ln.lstrip().startswith("|") or ln.lstrip().startswith("- **"):
            continue   # 見出し・表・「ラベル：値」の箇条書きは構造化 claim 側で扱う。ここでは地の文の数字を見る
        t = bc.nfkc(ln).replace(",", "")
        t = re.sub(r"https?://\S+", " ", t)
        t = re.sub(r"設定\s*\d(?:\s*[〜~\-]\s*\d)?", " ", t)   # 設定1〜6 の参照は設定位置として別途扱う
        for n in names:
            nn = bc.nfkc(n).replace(",", "")
            if nn:
                t = t.replace(nn, " ")
        t = bc._TOKEN.sub(" ", t)
        rest = [x for x in _NUM.findall(t)]
        if rest:
            out.append(reason("NUMERIC_EXPRESSION_UNPARSED", f"line{i + 1}", ",".join(rest[:4])))
    return out


# ───────────────────────── claim ─────────────────────────
_REASON_MAP = (
    ("machine_mismatch", "CLAIM_WRONG_MACHINE"),
    ("setting_mismatch", "CLAIM_SETTING_MISMATCH"),
    ("metric_mismatch", "CLAIM_METRIC_MISMATCH"),
    ("date_semantics_mismatch", "DATE_SEMANTICS_MISMATCH"),
    ("source_cannot_answer_date_kind", "DATE_SEMANTICS_MISMATCH"),
)


def _is_numeric(c: dict) -> bool:
    kind = (c.get("normalized_value") or {}).get("kind")
    if kind:
        return not str(kind).endswith("_text")
    return bool(c.get("tokens"))   # 地の文・キャプション等の数値（構造化できない数値も数値として扱う）


NA_ALLOWED_LABELS = ("確認日", "最終確認日", "最終更新日")


def _na_allowed(c: dict) -> bool:
    """NOT_APPLICABLE（検証対象外）にできるのは、記事自身の記録（確認日など）に限る。機種の数値・日付は不可。"""
    cid = c.get("claim_id", "")
    label = cid.split("::bullet::", 1)[1] if "::bullet::" in cid else ""
    return bc.nfkc(label) in tuple(bc.nfkc(x) for x in NA_ALLOWED_LABELS) or bc.slug(label) in tuple(bc.slug(x) for x in NA_ALLOWED_LABELS)


def check_claims(art: dict, key: str | None, led: dict, baseline: dict | None, is_update: bool, today: dt.date) -> list[dict]:
    out: list[dict] = []
    claims = bc.extract_all([art])
    facts = {f["fact_id"]: f for f in led.get("facts", [])}
    base = {r[0]: (r[1], r[2]) for r in (baseline or {}).get("claims", [])} if is_update else {}
    # 記事内の矛盾: 同じ (設定, 項目) で数値が食い違う
    seen: dict[tuple, list[str]] = collections.defaultdict(list)
    for c in claims:
        if c.get("metric") and c.get("normalized_value") is not None and c["claim_type"] == "table_cell":
            seen[(c.get("setting"), c["metric"])].append(bc.canonical_json(c["normalized_value"]))
    for k2, vals in sorted(seen.items(), key=lambda x: str(x[0])):
        if len(set(vals)) > 1:
            out.append(reason("ARTICLE_NUMERIC_CONTRADICTION", f"setting={k2[0]} metric={k2[1]}"))
    for c in claims:
        cid = c["claim_id"]
        if is_update and base.get(cid) == (c["span_hash"], c["context_hash"]):
            out.append(reason("LEGACY_UNCHANGED_UNVERIFIED", cid))  # 変更なし: 評価対象外（承認ではない）
            continue
        status, why = bc.derive_status(c, led)
        if status == "NOT_APPLICABLE" and not _na_allowed(c):
            out.append(reason("NOT_APPLICABLE_MISUSED", cid, "数値・日付の主張は NOT_APPLICABLE にできない（確認日など記事自身の記録のみ）"))
            continue
        if status in ("PRIMARY_VERIFIED", "SECONDARY_CORROBORATED", "NOT_APPLICABLE", "AI_SOURCE_CHECKED"):
            if status == "AI_SOURCE_CHECKED":
                out.append(reason("AI_CHECKED_PENDING_APPROVAL", cid))
            # 紐付けた機種が候補の機種と一致するか
            for b in led.get("bindings", []):
                if b.get("claim_id") == cid and b.get("machine_key") and key and b["machine_key"] != key and b.get("status_override") is None:
                    out.append(reason("CLAIM_WRONG_MACHINE", cid, "binding.machine_key != 記事の機種"))
            # 根拠が古い
            for b in led.get("bindings", []):
                f = facts.get(b.get("fact_id"))
                if f and f.get("verified_at"):
                    try:
                        age = (today - dt.date.fromisoformat(f["verified_at"][:10])).days
                    except ValueError:
                        age = None
                    if age is None or age < 0 or age > FACT_STALE_DAYS:
                        out.append(reason("FACT_OLD", cid, f'verified_at={f["verified_at"]}'))
            continue
        if status == "CONFLICTING":
            out.append(reason("CLAIM_CONFLICTING", cid, ",".join(why)))
        elif status == "STALE":
            out.append(reason("CLAIM_STALE", cid, ",".join(why)))
        else:  # UNVERIFIED
            mapped = next((code for tag, code in _REASON_MAP if tag in why), None)
            if mapped:
                out.append(reason(mapped, cid, ",".join(why)))
            elif why == ["no_binding"]:
                if _is_numeric(c):
                    out.append(reason("NUMERIC_CLAIM_NO_BINDING", cid))
            elif _is_numeric(c):
                out.append(reason("CLAIM_UNVERIFIED", cid, ",".join(why)))
    return out


# ───────────────────────── 画像 ─────────────────────────
def article_image_slots(art: dict) -> list[dict]:
    slots = [{"where": "image", "url": art.get("image"), "caption": None}]
    for i, s in enumerate(art.get("setting_images") or []):
        slots.append({"where": f"setting_images[{i}]", "url": (s or {}).get("url"), "caption": (s or {}).get("caption")})
    for i, m in enumerate(re.finditer(r"!\[([^\]]*)\]\(([^)]*)\)", art.get("content", ""))):
        slots.append({"where": f"content[{i}]", "url": m.group(2), "caption": m.group(1)})
    return slots


def _sha256(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def check_images(art: dict, key: str | None, cand: dict, posts: list[dict], public_dir: Path) -> tuple[list[dict], int]:
    """(理由, 検証対象となる有効な画像URLの数)"""
    out: list[dict] = []
    records = {r.get("url"): r for r in cand.get("image_records", []) if isinstance(r, dict)}
    used = 0
    sha_seen: dict[str, str] = {}
    other_urls = collections.defaultdict(set)
    for p in posts:
        if p.get("id") == art["id"]:
            continue
        for s in article_image_slots(p):
            if bc.nfkc(str(s["url"] or "")).strip():
                other_urls[s["url"]].add(p["id"])
    for s in article_image_slots(art):
        url, where = s["url"], s["where"]
        if not isinstance(url, str) or not url.strip():
            if where != "image":  # メイン画像なしは本文のみ記事として許容。設定画像・本文中の空URLは記録不備
                out.append(reason("IMAGE_URL_EMPTY", where))
            continue
        used += 1
        rec = records.get(url)
        if rec is None:
            out.append(reason("IMAGE_NOT_RECORDED", where, url))
            continue
        if not any(url.startswith(p) for p in APPROVED_IMAGE_PREFIXES):
            out.append(reason("IMAGE_SOURCE_UNAPPROVED", where, url))
            continue
        if not url.lower().split("?")[0].endswith(IMAGE_EXTS):
            out.append(reason("IMAGE_FORMAT_INVALID", where, url))
        f = (public_dir / url.lstrip("/")).resolve()
        if public_dir.resolve() not in f.parents or not f.is_file():
            out.append(reason("IMAGE_FILE_MISSING", where, url))
        else:
            h = _sha256(f)
            if h in sha_seen and sha_seen[h] != url:
                out.append(reason("IMAGE_REUSED", where, "同一内容のファイルを別URLで使用"))
            sha_seen.setdefault(h, url)
        if other_urls.get(url):
            out.append(reason("IMAGE_REUSED", where, "別記事: " + ",".join(sorted(other_urls[url]))[:80]))
        if rec.get("kind") not in IMAGE_KINDS:
            out.append(reason("IMAGE_KIND_INVALID", where, str(rec.get("kind"))))
        if rec.get("rights") != "EXPLICITLY_ALLOWED":
            out.append(reason("IMAGE_RIGHTS_UNCONFIRMED", where, str(rec.get("rights"))))
        if key and rec.get("machine_key") != key:
            out.append(reason("IMAGE_OTHER_MACHINE", where, str(rec.get("machine_key"))))
        vc = rec.get("visual_check") or {}
        if vc.get("matches_machine") is not True:
            out.append(reason("IMAGE_VISUAL_UNCONFIRMED", where))
        if not vc.get("checked_at") or not vc.get("reviewer"):
            out.append(reason("IMAGE_CHECK_DATE_MISSING", where))
        if s["caption"] is not None and rec.get("kind") in ("setting_hint", "ending", "trophy"):
            if rec.get("caption") != s["caption"] or vc.get("matches_caption") is not True:
                out.append(reason("IMAGE_CAPTION_MISMATCH", where))
    return out, used


# ───────────────────────── 判定 ─────────────────────────
def decide(reasons: list[dict], images_used: int, has_main_image: bool, approved: bool = False) -> str:
    sev = {r["severity"] for r in reasons}
    if "BLOCK" in sev:
        return "BLOCKED"
    if "PARTIAL" in sev:
        return "PARTIAL"
    if "AWAIT" in sev and not approved:
        return "VERIFIED_AWAITING_APPROVAL"   # 事実検証は通過。人間の公開承認が必要（自動付与しない）
    return "READY" if (images_used > 0 and has_main_image) else "READY_TEXT_ONLY"


def evaluate(cand_path: Path, *, posts: list[dict], ledger: dict, baseline: dict | None, public_dir: Path, today: dt.date) -> dict:
    cand, errs = load_candidate(cand_path)
    if cand is None:
        return report(None, "BLOCKED", errs)
    try:
        art = cand["article"]
        is_update = any(p.get("id") == art["id"] for p in posts)
        ledger_errs = bc.validate_ledger(ledger)
        reasons: list[dict] = []
        if ledger_errs:
            reasons.append(reason("INTERNAL_ERROR", "ledger", f"台帳が不正: {len(ledger_errs)}件"))
        others = [p for p in posts if p.get("id") != art["id"]]
        atype = cand.get("article_type", DEFAULT_ARTICLE_TYPE)
        if atype not in ARTICLE_TYPES:
            reasons.append(reason("ARTICLE_TYPE_INVALID", "article_type", str(atype)[:30]))
            atype = DEFAULT_ARTICLE_TYPE   # 不正な種別は最も厳しい基準で評価する
        key, id_reasons = check_identity(art, cand, ledger, others, is_update, atype)
        if is_update:  # 既存記事の修正: 台帳に機種が無いこと自体は自己ロックさせず PARTIAL（変更・追加claimは別途検証）
            for r in id_reasons:
                if r["code"] in ("MACHINE_UNRESOLVED", "MODEL_NUMBER_UNCONFIRMED"):
                    r["severity"] = "PARTIAL"
                    r["detail"] = (r["detail"] + " [既存記事の修正: 台帳未登録は要確認として扱う]").strip()
        reasons += id_reasons
        reasons += check_claims(art, key, ledger, baseline, is_update, today)
        _claims = bc.extract_all([art])
        reasons += check_scope(art, _claims, atype)
        if atype == "ANNOUNCEMENT":
            reasons += check_announcement(art, key, ledger)
        if not is_update:   # 既存記事の未変更部分には適用しない（新規・下書きのみ）
            reasons += check_unparsed_numbers(art, ledger)
        approval, appr_reasons = check_approval(art, cand)
        reasons += appr_reasons
        img_reasons, used = check_images(art, key, cand, posts, public_dir)
        reasons += img_reasons
        has_main = isinstance(art.get("image"), str) and bool(art["image"].strip())
        decision = decide(reasons, used, has_main, approved=(approval == "APPROVED"))
        if decision == "READY_TEXT_ONLY":
            reasons.append(reason("TEXT_ONLY", "images"))
        extra = {"article_type": atype, "publish_approval": approval, "claim_stats": claim_stats(_claims, ledger),
                 "fact_verification": fact_verification(reasons), "image_check": image_check(reasons, used)}
        return report(art["id"], decision, reasons, is_update, extra)
    except Exception as e:  # 検証できなかったものは公開不可
        return report(cand.get("article", {}).get("id"), "BLOCKED", [reason("INTERNAL_ERROR", "evaluate", type(e).__name__)])


APPROVAL_KEY_ENV = "BLOG_APPROVAL_KEY"


def approval_message(article_id: str, sha: str, approved_at: str, approved_by: str) -> str:
    return f"{article_id}|{sha}|{approved_at}|{approved_by}"


def sign_approval(key: str, article_id: str, sha: str, approved_at: str, approved_by: str) -> str:
    return hmac.new(key.encode("utf-8"), approval_message(article_id, sha, approved_at, approved_by).encode("utf-8"), hashlib.sha256).hexdigest()


def check_approval(art: dict, cand: dict) -> tuple[str, list[dict]]:
    """公開承認は人間が記録するもの。AI・本ツールは付与しない。
    候補ファイルの自己申告（承認者名＋内容ハッシュ）だけでは承認にならない。承認は、人間だけが持つ鍵
    （環境変数 BLOG_APPROVAL_KEY・リポジトリ外）で作った HMAC 署名が、記事ID・記事内容のsha256・承認日・承認者に
    対して一致する場合のみ有効。鍵が無い環境では承認を検証できないため APPROVED にしない。
    承認後に記事内容が変わればハッシュが合わず無効。"""
    ap = cand.get("approval")
    if ap is None:
        return "PENDING", []
    sha = hashlib.sha256(art.get("content", "").encode("utf-8")).hexdigest()
    shape_ok = (isinstance(ap, dict) and str(ap.get("approved_by") or "").strip() and str(ap.get("approved_at") or "").strip()
                and ap.get("content_sha256") == sha)
    if not shape_ok:
        return "INVALID", [reason("APPROVAL_INVALID", "approval", "approved_by/approved_at/content_sha256(記事内容と一致)が必要")]
    key = os.environ.get(APPROVAL_KEY_ENV, "")
    sig = str(ap.get("signature") or "")
    if not key or not sig:
        return "UNVERIFIED", [reason("APPROVAL_UNVERIFIED", "approval", "署名または検証鍵がない")]
    want = sign_approval(key, art.get("id", ""), sha, str(ap["approved_at"]), str(ap["approved_by"]))
    if not hmac.compare_digest(want, sig):
        return "INVALID", [reason("APPROVAL_INVALID", "approval", "署名が一致しない")]
    return "APPROVED", []


def claim_stats(claims: list[dict], led: dict) -> dict:
    c = collections.Counter()
    for cl in claims:
        c[bc.derive_status(cl, led)[0]] += 1
    return {"claims": len(claims), "bound": sum(1 for cl in claims if any(b.get("claim_id") == cl["claim_id"] for b in led.get("bindings", []))),
            "by_status": dict(sorted(c.items()))}


def fact_verification(reasons: list[dict]) -> str:
    """事実検証の結果（公開承認とは別）。FAIL=BLOCK、PARTIAL=未了あり、AI_CHECKED=AI確認済みで人間承認待ち、PASS=人間確認済み。"""
    codes = {r["severity"] for r in reasons if r["code"] not in ("TEXT_ONLY",) and not r["code"].startswith("IMAGE_")}
    if "BLOCK" in codes:
        return "FAIL"
    if "PARTIAL" in codes:
        return "PARTIAL"
    if "AWAIT" in codes:
        return "AI_CHECKED"
    return "PASS"


def image_check(reasons: list[dict], used: int) -> str:
    if any(r["code"].startswith("IMAGE_") and r["severity"] == "BLOCK" for r in reasons):
        return "FAIL"
    if any(r["code"].startswith("IMAGE_") for r in reasons):
        return "PARTIAL"
    return "VERIFIED" if used > 0 else "NO_IMAGE"


def report(article_id: str | None, decision: str, reasons: list[dict], is_update: bool | None = None, extra: dict | None = None) -> dict:
    reasons = sorted(reasons, key=lambda r: (r["severity"] != "BLOCK", r["severity"] != "PARTIAL", r["code"], r["where"], r["detail"]))
    counts = collections.Counter(r["code"] for r in reasons)
    return {
        "article_id": article_id,
        "mode": None if is_update is None else ("update" if is_update else "new"),
        "decision": decision,
        "publishable": decision in ("READY", "READY_TEXT_ONLY"),
        "reason_counts": dict(sorted(counts.items())),
        "reasons": reasons,
        "note": "検証専用。公開・commit・pushは行わない。baselineは承認ではない。",
        **(extra or {}),
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="ブログ公開前ゲート（検証専用）")
    ap.add_argument("candidate")
    ap.add_argument("--today", default=None, help="YYYY-MM-DD（既定: 実行日）")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--blog", default=str(bc.BLOG_PATH))
    ap.add_argument("--ledger-dir", default=str(bc.LEDGER_DIR))
    ap.add_argument("--public-dir", default=str(ROOT / "public"))
    args = ap.parse_args(argv)
    try:
        today = dt.date.fromisoformat(args.today) if args.today else dt.date.today()
        posts = json.loads(Path(args.blog).read_text(encoding="utf-8"))
        led = bc.load_ledger(Path(args.ledger_dir))
        baseline = bc.load_baseline(Path(args.ledger_dir) / "legacy_baseline.json")
        rep = evaluate(Path(args.candidate), posts=posts, ledger=led, baseline=baseline, public_dir=Path(args.public_dir), today=today)
    except Exception as e:
        rep = report(None, "BLOCKED", [reason("INTERNAL_ERROR", "main", type(e).__name__)])
    print(json.dumps(rep, ensure_ascii=False, indent=2 if args.json else None, sort_keys=True))
    return {"READY": 0, "READY_TEXT_ONLY": 0, "PARTIAL": 1, "VERIFIED_AWAITING_APPROVAL": 3}.get(rep["decision"], 2)


if __name__ == "__main__":
    sys.exit(main())
