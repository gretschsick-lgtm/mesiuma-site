#!/usr/bin/env python3
"""
CC-HEALTH-2（PHASE-03B-R1 で判定契約を是正。初版 CC-HEALTH-1）: コンプリート収集の「取得状態」分類・品質テレメトリ・job 品質判定（純粋ロジック）。

目的:
  GitHub Actions が success でも、検索が全件 0 件のまま終わる job を可視化する。
  「空配列が返った」だけでは正常なゼロ件(SUCCESS_EMPTY)にしない。画面が準備でき、
  かつ空状態の根拠を確認できた場合に限る。根拠が足りなければ UNKNOWN_EMPTY。

設計上の制約:
  - playwright / 外部通信 / DB / 環境変数の値に依存しない（本モジュールは判定と集計のみ）。
  - 認証情報・Cookie・トークン・投稿本文・HTML を保持/出力しない（整数・列挙値・短い理由コードのみ）。
  - 画面タイトルだけで認証異常/アクセス制限/ネットワーク異常を断定しない（タイトルは分類に使わない）。
  - 計測できない値は None（0 に置き換えない）。
  - 観測の失敗が収集を止めない（呼び出し側は try/except で保護する。本モジュールの
    記録メソッドは例外を投げない単純な加算のみ）。
  - 早期終了は既定で無効。UNKNOWN_EMPTY / PAGE_NOT_READY の連続だけを根拠にした打ち切りは実装しない。
"""
from __future__ import annotations

import json
import re
from typing import Any

COLLECTOR_VERSION = "CC-HEALTH-2"

# ── 取得状態（クエリ単位） ───────────────────────────────────────────────
SUCCESS_WITH_RESULTS = "SUCCESS_WITH_RESULTS"
SUCCESS_EMPTY = "SUCCESS_EMPTY"
PAGE_NOT_READY = "PAGE_NOT_READY"
AUTH_REQUIRED = "AUTH_REQUIRED"
ACCESS_RESTRICTED = "ACCESS_RESTRICTED"
QUERY_TIMEOUT = "QUERY_TIMEOUT"
NETWORK_ERROR = "NETWORK_ERROR"
PARSE_ERROR = "PARSE_ERROR"
UNKNOWN_EMPTY = "UNKNOWN_EMPTY"
UNKNOWN_ERROR = "UNKNOWN_ERROR"       # 例外の種別が上記のいずれにも判定できない場合
BUDGET_EXHAUSTED = "BUDGET_EXHAUSTED"  # 実行時間上限により未実行（job の終了理由）

QUERY_STATES = (
    SUCCESS_WITH_RESULTS, SUCCESS_EMPTY, PAGE_NOT_READY, AUTH_REQUIRED, ACCESS_RESTRICTED,
    QUERY_TIMEOUT, NETWORK_ERROR, PARSE_ERROR, UNKNOWN_EMPTY, UNKNOWN_ERROR,
)

# ── job 品質状態（workflow の success/failure とは独立） ─────────────────────
HEALTHY = "HEALTHY"
HEALTHY_EMPTY = "HEALTHY_EMPTY"
DEGRADED = "DEGRADED"
PARTIAL = "PARTIAL"
FAILED = "FAILED"
UNKNOWN = "UNKNOWN"

HEALTH_STATES = (HEALTHY, HEALTHY_EMPTY, DEGRADED, PARTIAL, FAILED, UNKNOWN)

# 明確な根拠（異常）として数える状態。UNKNOWN_EMPTY は「根拠不足」であり異常とは断定しない。
HARD_ABNORMAL = frozenset({PAGE_NOT_READY, QUERY_TIMEOUT, NETWORK_ERROR, PARSE_ERROR,
                           UNKNOWN_ERROR, ACCESS_RESTRICTED, AUTH_REQUIRED})
# 「結果が 0 件で、正常な 0 件と確認できていない」連続を数える状態（品質低下の記録用・停止根拠にしない）
UNVERIFIED_EMPTY = frozenset({UNKNOWN_EMPTY, PAGE_NOT_READY})

# アクセス制限の明示的な文言（画面本文の先頭のみを判定に使い、文言そのものは保存しない）。
# 画面タイトルは判定に使わない。
ACCESS_RESTRICTED_PATTERNS = (
    re.compile(r"rate limit exceeded", re.I),
    re.compile(r"レート制限"),
    re.compile(r"アクセス.{0,12}制限"),
)
# 空状態（検索結果なし）の明示的な文言。DOM の emptyState 要素と併用する。
EMPTY_STATE_PATTERNS = (
    re.compile(r"no results for", re.I),
    re.compile(r"に一致する結果はありません"),
    re.compile(r"検索結果(が|は)?(ありません|見つかりません)"),
)

# 画面種別の観測専用パターン（画面本体の先頭のみ・文言は保存しない）。
# これらは screen_kind の集計にだけ使い、AUTH_REQUIRED / ACCESS_RESTRICTED の判定には使わない
# （画面の文言だけで認証失効や制限と断定しないため）。
LOGIN_PROMPT_PATTERNS = (
    re.compile(r"sign in to x", re.I),
    re.compile(r"log in to x", re.I),
    re.compile(r"xにログイン"),
    re.compile(r"ログインしてください"),
)
SERVICE_ERROR_PATTERNS = (
    re.compile(r"something went wrong", re.I),
    re.compile(r"問題が発生しました"),
    re.compile(r"try again", re.I),
    re.compile(r"再試行"),
)

# SUCCESS_EMPTY（正常なゼロ件）の根拠となる「空状態の要素/文言」が、実際の X 画面で確認済みか。
# 現時点では実画面のマークアップを確認していない（推定したセレクタのみ）ため False。
# False の間は、空状態らしき要素を見つけても SUCCESS_EMPTY とは確定せず UNKNOWN_EMPTY とする
# （候補は empty_state_candidates_unverified として数え、本番観測で根拠を確認してから True にする）。
EMPTY_STATE_EVIDENCE_VERIFIED = False

# 旧: COMPLETE_HEALTH_EARLY_STOP による「ACCESS_RESTRICTED が3連続したら停止」。
# CC-HEALTH-2 以降、明示的な ACCESS_RESTRICTED / AUTH_REQUIRED は 1 回の検出で必ず停止する
# （restriction_stop_decision）。この環境変数は互換のため残すが、挙動は変えない
# （明示的な制限は設定に関係なく常に尊重される）。
EARLY_STOP_ENV = "COMPLETE_HEALTH_EARLY_STOP"
EARLY_STOP_ACCESS_RESTRICTED_STREAK = 3

# job 品質判定の「品質低下」しきい値（初期の運用値。実測で確立した値ではない）。
# 予定クエリのうち「取得状態不明 + 取得失敗 + 未実行」がこの割合以上なら DEGRADED。
DEGRADED_FRACTION = 0.5
# 取得できた投稿のうち「本文欠損 + 抽出/解析例外」がこの割合以上なら DEGRADED（同じく暫定値）。
POST_BROKEN_FRACTION = 0.5
# 連続した「明確な取得失敗」（空結果・不明は含まない）で既存処理が打ち切るしきい値の対象状態。
STREAK_ABNORMAL = frozenset({QUERY_TIMEOUT, NETWORK_ERROR, PARSE_ERROR, UNKNOWN_ERROR})

# 画面検査用 JS（page.evaluate に渡す）。判定ロジックの入力を作るだけで、本文/HTML は返さない。
# body_head は「投稿(article)を除いた画面本体のテキスト」。投稿本文中の文言を
# アクセス制限と誤認しないため、article 要素は複製側で取り除く。
PROBE_JS = r"""() => {
  const q = (s) => document.querySelector(s);
  const col = q('[data-testid="primaryColumn"]') || document.body;
  let chrome = '';
  if (col) {
    const c = col.cloneNode(true);
    c.querySelectorAll('article, [data-testid="sidebarColumn"]').forEach((a) => a.remove());
    chrome = (c.textContent || '').replace(/\s+/g, ' ').slice(0, 3000);
  }
  return {
    ready_state: document.readyState,
    article_count: document.querySelectorAll('article[data-testid="tweet"]').length,
    has_primary_column: !!q('[data-testid="primaryColumn"]'),
    has_empty_state_el: !!q('[data-testid="emptyState"]'),
    has_spinner: !!q('[role="progressbar"]'),
    has_login_form: !!(q('input[autocomplete="username"]') || q('[data-testid="LoginForm_Login_Button"]')),
    has_react_root: !!q('#react-root'),
    has_sidebar: !!q('[data-testid="sidebarColumn"]'),
    has_nav: !!q('nav[role="navigation"]'),
    chrome_len: chrome.length,
    body_head: chrome
  };
}"""

_SECRET_HINTS = ("auth_token", "ct0", "cookie", "password", "secret", "token=", "bearer ")


def probe_signals_from_dom(raw: dict | None, body_head: str = "") -> dict:
    """ページ検査の生データ（page.evaluate の結果）から、分類用の最小シグナルを作る。

    raw 例: {"ready_state": "complete", "article_count": 0, "has_primary_column": True,
             "has_empty_state_el": False, "has_spinner": False}
    body_head は「投稿(article)を除いた画面本体」のテキスト（PROBE_JS が作る）。メモリ上で判定にのみ使い、
    戻り値には含めない。投稿本文中の文言をアクセス制限と誤認しないため、呼び出し側は article を除いて渡す。
    """
    raw = raw or {}
    head = body_head or ""
    return {
        "ready_state": raw.get("ready_state"),
        "article_count": raw.get("article_count"),
        "has_primary_column": raw.get("has_primary_column"),
        "has_empty_state": bool(raw.get("has_empty_state_el")) or any(p.search(head) for p in EMPTY_STATE_PATTERNS),
        "has_spinner": raw.get("has_spinner"),
        "has_login_form": bool(raw.get("has_login_form")),
        "access_restricted_text": any(p.search(head) for p in ACCESS_RESTRICTED_PATTERNS),
        # 以下は観測専用（classify_search_outcome の判定には使わない）
        "login_prompt_text": any(p.search(head) for p in LOGIN_PROMPT_PATTERNS),
        "service_error_text": any(p.search(head) for p in SERVICE_ERROR_PATTERNS),
        "has_react_root": raw.get("has_react_root"),
        "has_sidebar": raw.get("has_sidebar"),
        "has_nav": raw.get("has_nav"),
        "chrome_len_bucket": _len_bucket(raw.get("chrome_len")),
    }


def _len_bucket(n) -> str | None:
    """画面本体テキスト長の粗い区分（本文そのものは保持しない）。"""
    if not isinstance(n, int) or isinstance(n, bool) or n < 0:
        return None
    if n == 0:
        return "0"
    if n < 200:
        return "1-199"
    if n < 1000:
        return "200-999"
    return "1000+"


def not_ready_reason(signals: dict | None) -> str | None:
    """PAGE_NOT_READY の内訳（classify_search_outcome の未準備条件と同じ順で 1 つ返す）。未準備でなければ None。"""
    s = signals or {}
    if not s or s.get("article_count") is None:
        return None
    if s.get("has_primary_column") is False:
        return "NO_PRIMARY_COLUMN"
    if s.get("has_spinner"):
        return "SPINNER"
    if s.get("ready_state") not in (None, "complete", "interactive"):
        return "DOC_NOT_COMPLETE"
    return None


SCREEN_KINDS = (
    "TIMELINE_WITH_POSTS", "LOGIN_FORM", "ACCESS_RESTRICTED_TEXT", "LOGIN_PROMPT_TEXT", "SERVICE_ERROR_TEXT",
    "LOADING_SPINNER", "DOC_LOADING", "EMPTY_STATE_CANDIDATE", "BLANK_PAGE", "NO_PRIMARY_COLUMN_WITH_CONTENT",
    "PRIMARY_COLUMN_NO_POSTS", "UNOBSERVED",
)


def screen_kind(signals: dict | None) -> str:
    """画面の種別（固定コード・観測専用）。認証失効やアクセス制限の断定には使わない。
    画面タイトルは使わない。判定不能は UNOBSERVED。"""
    s = signals or {}
    if not s or s.get("article_count") is None:
        return "UNOBSERVED"
    if isinstance(s.get("article_count"), int) and s["article_count"] > 0:
        return "TIMELINE_WITH_POSTS"
    if s.get("has_login_form"):
        return "LOGIN_FORM"
    if s.get("access_restricted_text"):
        return "ACCESS_RESTRICTED_TEXT"
    if s.get("login_prompt_text"):
        return "LOGIN_PROMPT_TEXT"
    if s.get("service_error_text"):
        return "SERVICE_ERROR_TEXT"
    if s.get("has_spinner"):
        return "LOADING_SPINNER"
    if s.get("ready_state") not in (None, "complete", "interactive"):
        return "DOC_LOADING"
    if s.get("has_empty_state"):
        return "EMPTY_STATE_CANDIDATE"
    if s.get("has_primary_column") is False:
        return "BLANK_PAGE" if s.get("chrome_len_bucket") == "0" else "NO_PRIMARY_COLUMN_WITH_CONTENT"
    return "PRIMARY_COLUMN_NO_POSTS"


def classify_search_outcome(signals: dict | None, *, goto_timeout: bool = False,
                            login_redirect: bool = False, exception: BaseException | None = None,
                            empty_evidence_verified: bool | None = None) -> str:
    """検索 1 回の取得状態を返す。画面タイトルは引数に取らない（タイトルのみでの断定を構造的に防ぐ）。

    優先順位（根拠が強い順。複数の状態が同時に観測された場合は上が勝つ）:
      1. ログイン画面へのリダイレクト                       → AUTH_REQUIRED
      2. goto タイムアウト                                   → QUERY_TIMEOUT
      3. 例外（ネットワーク/その他）                         → NETWORK_ERROR / QUERY_TIMEOUT / UNKNOWN_ERROR
      4. 画面にログインフォームがある                         → AUTH_REQUIRED（古い投稿要素が残っていても優先）
      5. 画面本体（投稿を除く）にアクセス制限の明示文言       → ACCESS_RESTRICTED（同上）
      6. ツイート要素が 1 件以上                             → SUCCESS_WITH_RESULTS
      7. 画面が未準備（主要カラム無し/読込中/未完了）          → PAGE_NOT_READY
      8. 空状態の明示 かつ 根拠が実画面で確認済み             → SUCCESS_EMPTY
      9. 上記いずれの根拠も無い 0 件（未確認の空状態を含む）  → UNKNOWN_EMPTY

    投稿本文中の文字列は 5 の判定に使わない（body_head は投稿を除いた画面本体のみ）。
    empty_evidence_verified: None の場合は EMPTY_STATE_EVIDENCE_VERIFIED（呼び出し時に参照）。
    """
    if login_redirect:
        return AUTH_REQUIRED
    if goto_timeout:
        return QUERY_TIMEOUT
    if exception is not None:
        return classify_exception(exception)
    s = signals or {}
    if s.get("has_login_form"):
        return AUTH_REQUIRED
    if s.get("access_restricted_text"):
        return ACCESS_RESTRICTED
    n = s.get("article_count")
    if isinstance(n, int) and n > 0:
        return SUCCESS_WITH_RESULTS
    # 観測自体ができていない（signals 空）場合は、未準備と断定せず根拠不足とする。
    if not s or n is None:
        return UNKNOWN_EMPTY
    not_ready = (s.get("has_primary_column") is False or bool(s.get("has_spinner"))
                 or (s.get("ready_state") not in (None, "complete", "interactive")))
    if not_ready:
        return PAGE_NOT_READY
    verified = EMPTY_STATE_EVIDENCE_VERIFIED if empty_evidence_verified is None else empty_evidence_verified
    if s.get("has_empty_state") and verified:
        return SUCCESS_EMPTY
    return UNKNOWN_EMPTY


def restriction_stop_decision(state: str | None) -> tuple[bool, str | None]:
    """明示的な認証異常/アクセス制限は 1 回の検出で追加アクセスを止める（設定に関係なく常に有効）。

    根拠不明の空配列・UNKNOWN_EMPTY・PAGE_NOT_READY・正常ゼロ件では停止しない。
    """
    if state == ACCESS_RESTRICTED:
        return True, ACCESS_RESTRICTED
    if state == AUTH_REQUIRED:
        return True, AUTH_REQUIRED
    return False, None


def classify_exception(exc: BaseException) -> str:
    name = type(exc).__name__
    msg = str(exc) or ""
    if name == "TimeoutError" or "Timeout" in name or "timeout" in msg.lower()[:200]:
        return QUERY_TIMEOUT
    if "net::" in msg or "ERR_" in msg or isinstance(exc, (ConnectionError, OSError)):
        return NETWORK_ERROR
    return UNKNOWN_ERROR


def classify_login_check(title_kind: str | None, *, logged_out: bool, check_timeout: bool = False,
                         relogin_failed: bool = False, credentials_missing: bool = False) -> str:
    """ログイン確認の結果（検索可能状態とは別）。タイトルは種別（home/other）のみを受け取る。"""
    if credentials_missing or relogin_failed:
        return AUTH_REQUIRED
    if check_timeout:
        return "CHECK_TIMEOUT_CONTINUED"
    if logged_out:
        return AUTH_REQUIRED
    # ログイン画面ではない = 認証済みと断定はしない。home 画面を確認できた場合のみ確認済みとする。
    return "AUTH_CONFIRMED_HOME" if title_kind == "home" else "LOGIN_CHECK_PASSED_UNVERIFIED"


def title_kind(title: str | None) -> str:
    """タイトルを home / other / empty の種別だけに丸める（本文は保持しない。分類には使わない）。"""
    if not title:
        return "empty"
    t = title.strip().lower()
    return "home" if t.startswith("home") or t.startswith("ホーム") else "other"


def early_stop_decision(enabled: bool, consecutive_access_restricted: int) -> tuple[bool, str | None]:
    """早期終了判定。既定で無効。有効でも根拠は ACCESS_RESTRICTED の明示検出の連続のみ。

    UNKNOWN_EMPTY / PAGE_NOT_READY / SUCCESS_EMPTY の連続は、いくつ続いても停止根拠にしない。
    """
    if enabled and consecutive_access_restricted >= EARLY_STOP_ACCESS_RESTRICTED_STREAK:
        return True, "ACCESS_RESTRICTED_STREAK"
    return False, None


# PAGE_NOT_READY の連続による縮退停止（既定で無効）。
# 2026-12-08 の本番 1 run（クエリ 551 件中 504 件が PAGE_NOT_READY）の観測だけでは、原因が一時的な読込遅延か
# 恒常的な取得不能かを区別できない。そのため既定では停止しない。運用者が環境変数に正の整数を設定した場合のみ、
# その回数だけ連続した PAGE_NOT_READY（結果あり・正常ゼロ・UNKNOWN_EMPTY が挟まれば解消）で追加アクセスを止める。
# 明示的な AUTH_REQUIRED / ACCESS_RESTRICTED の 1 回停止（restriction_stop_decision）とは別物で、既存の収集結果は保存される。
NOT_READY_STOP_ENV = "COMPLETE_HEALTH_NOT_READY_STOP"
NOT_READY_STOP_REASON = "NOT_READY_STREAK_STOP"


def not_ready_stop_threshold(env_value: str | None) -> int | None:
    """環境変数の値から閾値を返す。未設定・空・非整数・0 以下は None（無効）。"""
    try:
        n = int(str(env_value).strip()) if env_value is not None else 0
    except (ValueError, TypeError):
        return None
    return n if n > 0 else None


def not_ready_stop_decision(threshold: int | None, consecutive_not_ready: int) -> tuple[bool, str | None]:
    """threshold が None（既定）なら常に停止しない。有効時は PAGE_NOT_READY の連続数だけを根拠にする。"""
    if threshold is not None and consecutive_not_ready >= threshold:
        return True, NOT_READY_STOP_REASON
    return False, None


class CollectionHealth:
    """job 単位の収集品質テレメトリ。整数・列挙値のみを保持する。

    ── 計測値の定義（クエリ単位。リトライは 1 クエリ 1 記録＝最終結果のみ） ──────────
      planned        予定クエリ数（set_plan）
      attempted      実行を開始したクエリ数。= with_results + confirmed_empty + unknown_empty
                     + page_not_ready + failed（互いに排他的な最終結果。合計は attempted と一致）
      not_attempted  planned - attempted（未実行。実行開始前に終了した分）
      interrupted    終了理由が COMPLETED 以外のとき not_attempted と同数（実行が中断された分。
                     not_attempted に包含される）。COMPLETED なら 0、未確定なら None
      completed      正常に完了＝ with_results + confirmed_empty（取得状態が確認できたもの）
      with_results   検索結果（ツイート要素）を確認できた
      confirmed_empty 画面準備済み + 空状態の根拠を確認（根拠が確認済みの場合のみ）
      unknown_empty  0 件だが、正常な 0 件とも異常とも確認できない
      page_not_ready 画面が準備できていない（読込中/主要カラム無し）
      failed         明確な取得失敗（認証/制限/タイムアウト/ネットワーク/解析/不明な例外）
      retry_attempts リトライを行った回数（クエリ数には加算しない）
    handle 側（from: クエリ）も同じ区分: handles_planned/attempted/completed/with_results/
      confirmed_empty/unknown/failed/not_attempted。attempted = with_results + confirmed_empty
      + unknown + failed（page_not_ready は failed に含む）。handles_not_attempted が 0 でも
      全アカウントの巡回が正常完了したとは限らない（completed と比較する）。

    ── 投稿単位（検索結果の投稿要素ごとに最終結果は 1 つ。互いに排他的） ──────────────
      found = url_missing + duplicate + extract_errors + body_missing + not_target
              + parse_exceptions + accepted
      fetched = found - url_missing - duplicate - extract_errors   （投稿の URL と本文取得まで到達）
      accepted        コンプリート報告として解析できた
      not_target      本文は取れたがコンプリート報告ではない（正常な対象外。例外ではない）
      body_missing    本文が空（本文取得失敗）
      extract_errors / parse_exceptions  抽出/解析中の例外
      posts_parse_rejected（旧名）= extract_errors + parse_exceptions（例外のみ。対象外は含まない）
    レコード単位: records_generated(解析で生成) → records_after_dedup(重複除去後=保存対象) →
      records_saved(実際に保存された新規件数)。save_status で保存の成否を別に持つ。
    """

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.meta: dict[str, Any] = {"collector_version": COLLECTOR_VERSION}
        self.queries_planned: int | None = None
        self.handles_planned: int | None = None
        self.queries_attempted = 0
        self.queries_completed = 0
        self.queries_with_results = 0
        self.queries_confirmed_empty = 0
        self.queries_unknown_empty = 0
        self.queries_page_not_ready = 0
        self.queries_failed = 0
        self.retry_attempts = 0
        self.handles_attempted = 0
        self.handles_completed = 0
        self.handles_with_results = 0
        self.handles_confirmed_empty = 0
        self.handles_unknown = 0
        self.handles_failed = 0
        self.state_counts: dict[str, int] = {}
        self.query_duration_ms_total = 0
        self.consecutive_unknown_empty = 0
        self.consecutive_unknown_empty_max = 0
        self.consecutive_access_restricted = 0
        self.empty_state_candidates_unverified = 0
        self.screen_kind_counts: dict[str, int] = {}
        self.not_ready_reason_counts: dict[str, int] = {}
        self.restriction_seen: str | None = None
        self.posts_found: int | None = None
        self.posts_url_missing: int | None = None
        self.posts_duplicate: int | None = None
        self.posts_extract_errors: int | None = None
        self.posts_body_missing: int | None = None
        self.posts_not_target: int | None = None
        self.posts_parse_exceptions: int | None = None
        self.posts_parse_accepted: int | None = None
        self.records_generated: int | None = None
        self.records_after_dedup: int | None = None
        self.duplicates_removed: int | None = None
        self.records_saved: int | None = None
        self.save_status: str | None = None
        self.timeline_handles_planned: int | None = None
        self.timeline_handles_attempted: int | None = None
        self.authentication_status: str | None = None
        self.title_kind: str | None = None
        self.termination_reason: str | None = None
        self.observation_errors = 0
        self.observation_error_codes: dict[str, int] = {}
        self.elapsed_seconds: float | None = None
        self._started_at: str | None = None
        self._ended_at: str | None = None

    # ── 計画/メタ ──────────────────────────────────────────────────────────
    def set_meta(self, **kw: Any) -> None:
        for k, v in kw.items():
            if v is None or isinstance(v, (int, float, str, bool)):
                self.meta[k] = v

    def set_plan(self, queries: list[str], timeline_handles: int | None = None) -> None:
        self.queries_planned = len(queries)
        self.handles_planned = sum(1 for q in queries if is_handle_query(q))
        self.timeline_handles_planned = timeline_handles

    def set_auth(self, status: str | None, kind: str | None) -> None:
        self.authentication_status = status
        self.title_kind = kind

    def set_timeline_attempted(self, n: int) -> None:
        self.timeline_handles_attempted = n

    def set_save_status(self, status: str | None) -> None:
        self.save_status = status if status in ("OK", "FAILED", None) else None

    def note_restriction(self, kind: str) -> None:
        """クエリ外（タイムライン巡回など）で明示的な認証異常/制限を検出した場合に記録する。"""
        if kind in (ACCESS_RESTRICTED, AUTH_REQUIRED):
            self.restriction_seen = kind

    def note_retry(self) -> None:
        self.retry_attempts += 1

    def note_screen(self, signals: dict | None) -> None:
        """画面種別と未準備の内訳を件数だけ記録する（観測専用。収集動作・判定は変えない）。"""
        k = screen_kind(signals)
        self.screen_kind_counts[k] = self.screen_kind_counts.get(k, 0) + 1
        r = not_ready_reason(signals)
        if r:
            self.not_ready_reason_counts[r] = self.not_ready_reason_counts.get(r, 0) + 1

    def note_empty_candidate(self) -> None:
        """空状態らしき要素を見たが根拠が未確認のため UNKNOWN_EMPTY とした回数。"""
        self.empty_state_candidates_unverified += 1

    # ── 計測 ──────────────────────────────────────────────────────────────
    def add_post_counts(self, found: int = 0, url_missing: int = 0, duplicate: int = 0,
                        extract_errors: int = 0, body_missing: int = 0, not_target: int = 0,
                        parse_exceptions: int = 0, accepted: int = 0) -> None:
        for attr, v in (("posts_found", found), ("posts_url_missing", url_missing),
                        ("posts_duplicate", duplicate), ("posts_extract_errors", extract_errors),
                        ("posts_body_missing", body_missing), ("posts_not_target", not_target),
                        ("posts_parse_exceptions", parse_exceptions),
                        ("posts_parse_accepted", accepted)):
            setattr(self, attr, (getattr(self, attr) or 0) + int(v))

    @property
    def posts_fetched(self) -> int | None:
        if self.posts_found is None:
            return None
        return max(0, self.posts_found - (self.posts_url_missing or 0) - (self.posts_duplicate or 0)
                   - (self.posts_extract_errors or 0))

    @property
    def posts_parse_rejected(self) -> int | None:
        """旧名（互換）。抽出/解析の例外のみ。正常な対象外投稿は含まない。"""
        if self.posts_found is None:
            return None
        return (self.posts_extract_errors or 0) + (self.posts_parse_exceptions or 0)

    def record_query(self, query: str, state: str, results: int, duration_ms: int) -> None:
        """クエリ 1 件の最終結果を記録する。state は QUERY_STATES のいずれか。"""
        is_handle = is_handle_query(query)
        self.queries_attempted += 1
        self.state_counts[state] = self.state_counts.get(state, 0) + 1
        self.query_duration_ms_total += max(0, int(duration_ms))
        if is_handle:
            self.handles_attempted += 1
        if state == SUCCESS_WITH_RESULTS:
            self.queries_with_results += 1
            self.queries_completed += 1
            if is_handle:
                self.handles_with_results += 1
                self.handles_completed += 1
        elif state == SUCCESS_EMPTY:
            self.queries_confirmed_empty += 1
            self.queries_completed += 1
            if is_handle:
                self.handles_confirmed_empty += 1
                self.handles_completed += 1
        elif state == UNKNOWN_EMPTY:
            self.queries_unknown_empty += 1
            if is_handle:
                self.handles_unknown += 1
        elif state == PAGE_NOT_READY:
            self.queries_page_not_ready += 1
            if is_handle:
                self.handles_failed += 1
        else:
            self.queries_failed += 1
            if is_handle:
                self.handles_failed += 1
        # 連続カウンタ（記録用。停止根拠ではない）
        if state in UNVERIFIED_EMPTY:
            self.consecutive_unknown_empty += 1
            self.consecutive_unknown_empty_max = max(self.consecutive_unknown_empty_max,
                                                     self.consecutive_unknown_empty)
        elif state in (SUCCESS_WITH_RESULTS, SUCCESS_EMPTY):
            self.consecutive_unknown_empty = 0
        self.consecutive_access_restricted = (self.consecutive_access_restricted + 1
                                              if state == ACCESS_RESTRICTED else 0)
        if state in (ACCESS_RESTRICTED, AUTH_REQUIRED):
            self.restriction_seen = state

    def note_observation_error(self, code: str = "UNSPECIFIED") -> None:
        """観測処理（画面検査・記録・出力）の失敗。固定の理由コードのみ記録する（例外文は保存しない）。"""
        self.observation_errors += 1
        code = code if isinstance(code, str) and re.fullmatch(r"[A-Z_]{1,40}", code) else "UNSPECIFIED"
        self.observation_error_codes[code] = self.observation_error_codes.get(code, 0) + 1

    def finish(self, termination_reason: str, *, elapsed_seconds: float | None = None,
               records_saved: int | None = None, duplicates_removed: int | None = None,
               records_generated: int | None = None, records_after_dedup: int | None = None,
               started_at: str | None = None, ended_at: str | None = None) -> None:
        self.termination_reason = termination_reason
        self.elapsed_seconds = None if elapsed_seconds is None else round(float(elapsed_seconds), 1)
        if records_saved is not None:
            self.records_saved = int(records_saved)
        if duplicates_removed is not None:
            self.duplicates_removed = int(duplicates_removed)
        if records_generated is not None:
            self.records_generated = int(records_generated)
        if records_after_dedup is not None:
            self.records_after_dedup = int(records_after_dedup)
        self._started_at, self._ended_at = started_at, ended_at

    # ── 判定 ──────────────────────────────────────────────────────────────
    @property
    def queries_not_attempted(self) -> int | None:
        return None if self.queries_planned is None else max(0, self.queries_planned - self.queries_attempted)

    @property
    def queries_interrupted(self) -> int | None:
        na = self.queries_not_attempted
        if na is None or self.termination_reason is None:
            return None
        return 0 if self.termination_reason == "COMPLETED" else na

    @property
    def handles_not_attempted(self) -> int | None:
        return None if self.handles_planned is None else max(0, self.handles_planned - self.handles_attempted)

    def hard_abnormal(self) -> int:
        return sum(self.state_counts.get(s, 0) for s in HARD_ABNORMAL)

    def _bad_queries(self) -> int:
        """正常に取得状態を確認できなかった予定クエリ数（不明 + 失敗 + 画面未準備 + 未実行）。"""
        return (self.queries_unknown_empty + self.queries_page_not_ready + self.queries_failed
                + (self.queries_not_attempted or 0))

    def health_decision(self) -> tuple[str, str]:
        """(collection_health, 判定理由コード)。workflow の終了コードとは独立。

        優先順位（上が勝つ）:
          1 明確な認証異常/アクセス制限、または未処理例外                  → FAILED
          2 予定件数不明 / 観測が全クエリで失敗                            → UNKNOWN
          3 予定 0 件 / 1 件も実行していない                               → UNKNOWN
          4 実行したクエリが全て取得状態不明                               → UNKNOWN
          5 正常に確認できたクエリが 0 で、失敗がある                       → DEGRADED
          6 (不明+失敗+未実行)/予定 >= DEGRADED_FRACTION（暫定）           → DEGRADED
          7 取得できた投稿の (本文欠損+例外) の割合 >= POST_BROKEN_FRACTION（暫定）→ DEGRADED
          8 不明/失敗/未実行が 1 件でも残る                                → PARTIAL
          9 保存失敗 / 観測（テレメトリ）の失敗が一部ある                   → PARTIAL
         10 全て確認済みのゼロ件                                           → HEALTHY_EMPTY
         11 それ以外（全クエリが正常に確認でき、後続処理も正常）            → HEALTHY
        """
        sc = self.state_counts
        if (sc.get(AUTH_REQUIRED, 0) or sc.get(ACCESS_RESTRICTED, 0) or self.restriction_seen
                or self.authentication_status == AUTH_REQUIRED
                or self.termination_reason in (AUTH_REQUIRED, ACCESS_RESTRICTED)):
            return FAILED, "AUTH_OR_ACCESS_RESTRICTED"
        if self.termination_reason == "UNHANDLED_EXCEPTION":
            return FAILED, "UNHANDLED_EXCEPTION"
        if self.queries_planned is None:
            return UNKNOWN, "PLAN_UNKNOWN"
        if self.observation_errors_blocking():
            return UNKNOWN, "TELEMETRY_UNUSABLE"
        if self.queries_planned == 0 or self.queries_attempted == 0:
            return UNKNOWN, "NOTHING_ATTEMPTED"
        ok = self.queries_with_results + self.queries_confirmed_empty
        failed_grp = self.queries_failed + self.queries_page_not_ready
        if ok == 0 and failed_grp == 0:
            return UNKNOWN, "ALL_UNVERIFIED"
        if ok == 0:
            return DEGRADED, "NO_VERIFIED_QUERY"
        if self._bad_queries() / self.queries_planned >= DEGRADED_FRACTION:
            return DEGRADED, "UNHEALTHY_FRACTION"
        if self.posts_found:
            broken = (self.posts_body_missing or 0) + self.posts_parse_rejected
            if broken / self.posts_found >= POST_BROKEN_FRACTION:
                return DEGRADED, "POST_PIPELINE_BROKEN"
        if self._bad_queries() > 0:
            return PARTIAL, "UNVERIFIED_FAILED_OR_NOT_RUN"
        if self.save_status == "FAILED":
            return PARTIAL, "SAVE_FAILED"
        if self.observation_errors > 0:
            return PARTIAL, "TELEMETRY_INCOMPLETE"
        if self.queries_with_results == 0:
            return HEALTHY_EMPTY, "ALL_CONFIRMED_EMPTY"
        return HEALTHY, "ALL_VERIFIED"

    def collection_health(self) -> str:
        return self.health_decision()[0]

    def observation_errors_blocking(self) -> bool:
        # 観測エラーが全クエリに及ぶ場合は判定不能（一部なら判定は維持するが HEALTHY にはしない）
        return self.queries_attempted > 0 and self.observation_errors >= self.queries_attempted

    def partial_collection(self) -> bool | None:
        """収集が不完全か。HEALTHY/HEALTHY_EMPTY のとき False、PARTIAL/DEGRADED のとき True になるよう
        collection_health と整合させる（未実行・不明・失敗・保存失敗・観測失敗のいずれかがあれば True）。"""
        if self.queries_planned is None:
            return None
        return (self._bad_queries() > 0 or self.save_status == "FAILED" or self.observation_errors > 0)

    def page_ready_status(self) -> dict[str, int]:
        sc = self.state_counts
        return {"ready_with_results": sc.get(SUCCESS_WITH_RESULTS, 0),
                "ready_confirmed_empty": sc.get(SUCCESS_EMPTY, 0),
                "not_ready": sc.get(PAGE_NOT_READY, 0),
                "unverified_empty": sc.get(UNKNOWN_EMPTY, 0)}

    def summary(self) -> dict:
        """JSON 出力用。未計測は None。認証情報・本文・HTML を含まない。"""
        sc = self.state_counts
        health, reason = self.health_decision()
        d: dict[str, Any] = {
            **self.meta,
            "elapsed_seconds": self.elapsed_seconds,
            "started_at": self._started_at, "ended_at": self._ended_at,
            "queries_planned": self.queries_planned,
            "queries_attempted": self.queries_attempted,
            "queries_completed": self.queries_completed,
            "queries_with_results": self.queries_with_results,
            "queries_confirmed_empty": self.queries_confirmed_empty,
            "queries_unknown_empty": self.queries_unknown_empty,
            "queries_page_not_ready": self.queries_page_not_ready,
            "queries_failed": self.queries_failed,
            "queries_not_attempted": self.queries_not_attempted,
            "queries_interrupted": self.queries_interrupted,
            "retry_attempts": self.retry_attempts,
            "consecutive_unknown_empty_max": self.consecutive_unknown_empty_max,
            "empty_state_candidates_unverified": self.empty_state_candidates_unverified,
            "screen_kind_counts": dict(self.screen_kind_counts),
            "not_ready_reason_counts": dict(self.not_ready_reason_counts),
            "query_duration_ms_total": self.query_duration_ms_total,
            "handles_planned": self.handles_planned,
            "handles_attempted": self.handles_attempted,
            "handles_completed": self.handles_completed,
            "handles_with_results": self.handles_with_results,
            "handles_confirmed_empty": self.handles_confirmed_empty,
            "handles_unknown": self.handles_unknown,
            "handles_failed": self.handles_failed,
            "handles_not_attempted": self.handles_not_attempted,
            "timeline_handles_planned": self.timeline_handles_planned,
            "timeline_handles_attempted": self.timeline_handles_attempted,
            "posts_found": self.posts_found, "posts_fetched": self.posts_fetched,
            "posts_url_missing": self.posts_url_missing, "posts_duplicate": self.posts_duplicate,
            "posts_extract_errors": self.posts_extract_errors,
            "posts_body_missing": self.posts_body_missing,
            "posts_not_target": self.posts_not_target,
            "posts_parse_exceptions": self.posts_parse_exceptions,
            "posts_parse_accepted": self.posts_parse_accepted,
            "posts_parse_rejected": self.posts_parse_rejected,
            "records_generated": self.records_generated,
            "records_after_dedup": self.records_after_dedup,
            "duplicates_removed": self.duplicates_removed,
            "records_saved": self.records_saved,
            "save_status": self.save_status,
            "page_ready_status": self.page_ready_status(),
            "authentication_status": self.authentication_status,
            "login_title_kind": self.title_kind,
            "error_reason_counts": {k: v for k, v in sorted(sc.items()) if k in HARD_ABNORMAL},
            "state_counts": dict(sorted(sc.items())),
            "timeout_count": sc.get(QUERY_TIMEOUT, 0),
            "termination_reason": self.termination_reason,
            "collection_health": health,
            "health_reason": reason,
            "partial_collection": self.partial_collection(),
            "observation_errors": self.observation_errors,
            "observation_error_codes": dict(sorted(self.observation_error_codes.items())),
            "telemetry_complete": self.observation_errors == 0,
        }
        return d


def is_handle_query(q: str) -> bool:
    return isinstance(q, str) and q.startswith("from:")


def assert_no_secret_material(payload: Any) -> list[str]:
    """出力に認証情報らしき文字列が混入していないか検査する（違反の説明を返す）。"""
    s = json.dumps(payload, ensure_ascii=False).lower()
    return [h for h in _SECRET_HINTS if h in s]


def format_log_line(summary: dict) -> str:
    """job ログに 1 行で残す（GitHub のログ保持期間内に確認可能にする）。"""
    return "[HEALTH] " + json.dumps(summary, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def format_step_summary(summary: dict) -> str:
    """GITHUB_STEP_SUMMARY 用の Markdown（整数・列挙値のみ）。"""
    rows = ["| field | value |", "|---|---|"]
    for k in ("shard", "run_number", "collection_health", "health_reason", "termination_reason",
              "partial_collection", "queries_planned", "queries_attempted", "queries_not_attempted",
              "queries_with_results", "queries_confirmed_empty", "queries_unknown_empty",
              "queries_page_not_ready", "queries_failed", "retry_attempts",
              "consecutive_unknown_empty_max", "empty_state_candidates_unverified",
              "screen_kind_counts", "not_ready_reason_counts",
              "handles_planned", "handles_attempted", "handles_completed", "handles_not_attempted",
              "posts_found", "posts_body_missing", "posts_not_target", "posts_parse_exceptions",
              "records_generated", "records_after_dedup", "records_saved", "save_status",
              "authentication_status", "telemetry_complete", "elapsed_seconds"):
        rows.append(f"| {k} | {summary.get(k)} |")
    return "\n## Collection Health (CC-HEALTH-2)\n\n" + "\n".join(rows) + "\n"
