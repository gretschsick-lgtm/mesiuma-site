#!/usr/bin/env python3
"""
CC-HEALTH-1 回帰テスト: コンプリート収集の取得状態分類・品質テレメトリ・job 品質判定。

fixture / mock のみ。実際の X・外部サイト・DB へは接続しない（socket.connect を遮断し、
試行されたら失敗とする）。public/ 配下には何も書かない（保存関数・品質 JSON 出力は一時領域へ差し替え）。

実行: python3 scripts/test_collection_health.py   （PASS=n FAIL=m を出力）
"""
import contextlib
import hashlib
import inspect
import io
import json
import os
import socket
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))

PASS = FAIL = 0
CONNECT_ATTEMPTS = []


def ok(cond, label, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1; print(f"  OK  {label}")
    else:
        FAIL += 1; print(f"  NG  {label}  {detail}")


# ── 外部通信の遮断（試行を記録して失敗させる）──────────────────────────────
_orig_connect = socket.socket.connect


def _blocked_connect(self, *a, **k):
    CONNECT_ATTEMPTS.append(a)
    raise OSError("network disabled in test_collection_health")


socket.socket.connect = _blocked_connect

for _k in ("NEXT_PUBLIC_SUPABASE_URL", "SUPABASE_SERVICE_ROLE_KEY", "SUPABASE_URL", "SUPABASE_KEY"):
    os.environ.pop(_k, None)

import collection_health as CH  # noqa: E402
import fetch_complete_info as F  # noqa: E402


# ══════════════════════════════════════════════════════════════════════════
# fake playwright 環境
# ══════════════════════════════════════════════════════════════════════════
class FakeEl:
    def __init__(self, href):
        self.href = href

    def evaluate(self, js):
        return self.href


class FakeArticle:
    def __init__(self, text, url, boom=False):
        self.text, self.url, self.boom = text, url, boom

    def query_selector(self, sel):
        return FakeEl(self.url) if sel == "time" else None

    def query_selector_all(self, sel):
        return []

    def get_attribute(self, n):
        return ""


class _Mouse:
    def wheel(self, *a):
        pass


class FakePage:
    """behavior(query) -> dict。キー: goto_timeout / goto_exc / login / articles(list of (text,url,boom)) /
    dom(dict) / body(str) / eval_boom / cost(秒) / title"""

    def __init__(self, behavior, clock):
        self.behavior, self.clock = behavior, clock
        self.cur = {}
        self._url = "https://x.com/home"
        self.mouse = _Mouse()
        self.title_text = "Home / X"

    @property
    def url(self):
        return self._url

    def set_extra_http_headers(self, h):
        pass

    def title(self):
        return self.cur.get("title", self.title_text) if self.cur else self.title_text

    def goto(self, url, timeout=0, wait_until=None):
        if "x.com/home" in url:
            self._url = url
            self.cur = {}
            return
        import urllib.parse as up
        q = up.parse_qs(up.urlparse(url).query).get("q", [""])[0]
        q = q.split(" since:")[0]
        self.cur = self.behavior(q) or {}
        self.clock[0] += self.cur.get("cost", 16)
        self._url = url
        if self.cur.get("goto_timeout"):
            raise F.PlaywrightTimeout("goto timeout")
        if self.cur.get("goto_exc"):
            raise Exception(self.cur["goto_exc"])
        if self.cur.get("login"):
            self._url = "https://x.com/i/flow/login"

    def wait_for_selector(self, sel, timeout=0):
        if not self.cur.get("articles"):
            raise F.PlaywrightTimeout("no article")

    def wait_for_timeout(self, ms):
        pass

    def query_selector_all(self, sel):
        return [FakeArticle(t, u, b) for (t, u, b) in self.cur.get("articles", [])]

    def evaluate(self, js):
        if self.cur.get("eval_boom"):
            raise RuntimeError("evaluate failed")
        dom = {"ready_state": "complete", "article_count": len(self.cur.get("articles", [])),
               "has_primary_column": True, "has_empty_state_el": False, "has_spinner": False,
               "body_head": self.cur.get("body", "")}
        dom.update(self.cur.get("dom", {}))
        return dom

    def close(self):
        pass


class FakeCtx:
    def __init__(self, page):
        self.page = page

    def new_page(self):
        return self.page

    def close(self):
        pass


class FakeCM:
    def __enter__(self):
        return object()

    def __exit__(self, *a):
        return False


def res(n, prefix="u", text="HIT"):
    """結果あり fixture: n 件の記事（ユニーク URL）。"""
    return {"articles": [(text, f"https://x.com/{prefix}/status/{prefix}{i}", False) for i in range(n)], "cost": 7}


EMPTY_OK = {"dom": {"has_empty_state_el": True}, "cost": 7}       # 画面準備済み + 空状態を確認
EMPTY_UNK = {"cost": 16}                                          # 画面準備済みだが空状態の根拠なし
NOT_READY = {"dom": {"has_primary_column": False}, "cost": 16}
ACCESS = {"body": "Rate limit exceeded. Try again later.", "cost": 7}


def run_main(mode, behavior, *, queries=None, extra_env=None, args_extra=None,
             step_summary_path="auto", patch_summary_boom=False, per_query_cost=None,
             parse_fn=None, home_title=None, partial=True, save_boom=False, no_date=False,
             fake_now=None):
    """main() を完全にモックした環境で 1 回実行する。戻り値 dict。"""
    clock = [0.0]
    page = FakePage(behavior, clock)
    if home_title is not None:
        page.title_text = home_title
    saved, logs = [], []
    tmp = Path(tempfile.mkdtemp(prefix="chealth_"))
    qjson = tmp / "q.json"
    orig = {k: getattr(F, k) for k in (
        "HAS_PLAYWRIGHT", "sync_playwright", "launch_browser", "HAS_STEALTH", "_save_session",
        "supabase_log_start", "supabase_log_end", "supabase_update_fetch_state", "save_partial",
        "resolve_store_ids", "supabase_write_complete", "write_quality_summary", "log",
        "_extract_text_from_article", "get_tweet_datetime", "parse_tweet", "COMPLETE_QUERIES",
        "save_complete", "update_ranking", "datetime")}
    orig_mono, orig_sleep = F.time.monotonic, F.time.sleep
    orig_argv, orig_env = sys.argv[:], dict(os.environ)
    wq = orig["write_quality_summary"]
    partial_calls = []
    try:
        F.HAS_PLAYWRIGHT = True
        F.sync_playwright = lambda: FakeCM()
        F.launch_browser = lambda pw, headless: FakeCtx(page)
        F.HAS_STEALTH = False
        F._save_session = lambda ctx: None
        F.supabase_log_start = lambda j: None
        F.supabase_log_end = lambda *a, **k: None
        F.supabase_update_fetch_state = lambda j: None

        def _sp(entries, today, m):
            if save_boom:
                raise OSError("disk full (simulated)")
            partial_calls.append(len(entries)); saved.extend(entries); return len(entries)
        F.save_partial = _sp

        def _sc(entries, today):
            if save_boom:
                raise OSError("disk full (simulated)")
            partial_calls.append(len(entries)); saved.extend(entries); return len(entries)
        F.save_complete = _sc
        F.update_ranking = lambda: None
        F.resolve_store_ids = lambda e: (0, 0)
        F.supabase_write_complete = lambda e: (0, 0)
        F.write_quality_summary = lambda path: wq(qjson)
        F.log = lambda m: logs.append(str(m))
        F._extract_text_from_article = lambda a: (_ for _ in ()).throw(RuntimeError("boom")) if a.boom else a.text
        F.get_tweet_datetime = lambda a: ("2026-01-01", "12:00")

        def _pt(text, url, *a, **k):
            return [{"id": hashlib.md5(url.encode()).hexdigest()[:12], "store": "S", "machine": "M",
                     "slot_number": "1", "time": "12:00", "x_url": url}] if text == "HIT" else []
        F.parse_tweet = parse_fn or _pt
        if fake_now is not None:
            import datetime as _dtm

            class _FakeDT(_dtm.datetime):
                @classmethod
                def now(cls, tz=None):
                    base = fake_now.replace(tzinfo=_dtm.timezone.utc)
                    return base.astimezone(tz) if tz else base.replace(tzinfo=None)
            F.datetime = _FakeDT
        if queries is not None:
            F.COMPLETE_QUERIES = queries
        F.time.monotonic = lambda: clock[0]
        F.time.sleep = lambda s: None
        if step_summary_path == "auto":
            os.environ["GITHUB_STEP_SUMMARY"] = str(tmp / "step.md")
        elif step_summary_path:
            os.environ["GITHUB_STEP_SUMMARY"] = step_summary_path
        os.environ.pop(CH.EARLY_STOP_ENV, None)
        os.environ.update(extra_env or {})
        argv = ["fetch_complete_info.py", "--headless"] + ([] if no_date else ["--date", "2026-01-01"]) + ["--mode", mode]
        if partial:
            argv.append("--partial")
        sys.argv = argv + (args_extra or [])
        real_summary = CH.CollectionHealth.summary
        if patch_summary_boom:
            CH.CollectionHealth.summary = lambda self: (_ for _ in ()).throw(RuntimeError("summary boom"))
        try:
            F.main()
            exc = None
        except BaseException as e:  # noqa: BLE001
            exc = e
        finally:
            CH.CollectionHealth.summary = real_summary
        health = F._HEALTH.summary()
        qpayload = json.loads(qjson.read_text(encoding="utf-8")) if qjson.exists() else None
        step = (tmp / "step.md").read_text(encoding="utf-8") if (tmp / "step.md").exists() else ""
        return {"health": health, "q": qpayload, "saved": saved, "logs": logs, "step": step,
                "exc": exc, "partial_calls": partial_calls, "clock": clock[0]}  # noqa
    finally:
        for k, v in orig.items():
            setattr(F, k, v)
        F.time.monotonic, F.time.sleep = orig_mono, orig_sleep
        sys.argv = orig_argv
        os.environ.clear(); os.environ.update(orig_env)


@contextlib.contextmanager
def empty_evidence_verified(flag=True):
    """空状態の根拠が実画面で確認済みと仮定した場合の判定（仕組みの検証用）。実運用の既定は False。"""
    old = CH.EMPTY_STATE_EVIDENCE_VERIFIED
    CH.EMPTY_STATE_EVIDENCE_VERIFIED = flag
    try:
        yield
    finally:
        CH.EMPTY_STATE_EVIDENCE_VERIFIED = old


KW = [f"kw{i}" for i in range(20)]
# 既存の「連続0件での早期終了」(MIN_QUERIES_BEFORE_EARLY_STOP=len(COMPLETE_QUERIES)) が小さい fixture で
# 偶発的に発動しないよう、実運用と同じ「予定クエリ数 < len(COMPLETE_QUERIES)」の構成にする。
BIG = [f"kw{i}" for i in range(227)]


# ══════════════════════════════════════════════════════════════════════════
def test_unit_classification():
    print("[1] 取得状態の分類（純粋関数）")
    S = lambda **kw: CH.probe_signals_from_dom({"ready_state": "complete", "article_count": 0, "has_primary_column": True,
                                                 "has_empty_state_el": False, "has_spinner": False, **kw})
    ok(CH.classify_search_outcome(S(article_count=5)) == CH.SUCCESS_WITH_RESULTS, "結果あり → SUCCESS_WITH_RESULTS")
    with empty_evidence_verified(True):
        ok(CH.classify_search_outcome(S(has_empty_state_el=True)) == CH.SUCCESS_EMPTY,
           "空状態の根拠が確認済みの場合のみ、空状態を確認 → SUCCESS_EMPTY")
    ok(CH.classify_search_outcome(S()) == CH.UNKNOWN_EMPTY, "空配列だけでは SUCCESS_EMPTY にしない → UNKNOWN_EMPTY")
    ok(CH.classify_search_outcome(S(has_primary_column=False)) == CH.PAGE_NOT_READY, "主要カラム無し → PAGE_NOT_READY")
    ok(CH.classify_search_outcome(S(has_spinner=True)) == CH.PAGE_NOT_READY, "読込中 → PAGE_NOT_READY")
    ok(CH.classify_search_outcome(CH.probe_signals_from_dom({"ready_state": "complete", "article_count": 0,
       "has_primary_column": True}, "Rate limit exceeded")) == CH.ACCESS_RESTRICTED, "明示的な制限文言 → ACCESS_RESTRICTED")
    ok(CH.classify_search_outcome(None, login_redirect=True) == CH.AUTH_REQUIRED, "ログイン画面へ遷移 → AUTH_REQUIRED")
    ok(CH.classify_search_outcome(None, goto_timeout=True) == CH.QUERY_TIMEOUT, "goto タイムアウト → QUERY_TIMEOUT")
    ok(CH.classify_exception(Exception("net::ERR_CONNECTION_RESET")) == CH.NETWORK_ERROR, "net:: エラー → NETWORK_ERROR")
    ok(CH.classify_exception(ValueError("weird")) == CH.UNKNOWN_ERROR, "不明な例外 → UNKNOWN_ERROR")
    ok(CH.classify_search_outcome({}) == CH.UNKNOWN_EMPTY, "観測できなかった場合は断定せず UNKNOWN_EMPTY")
    sig = inspect.signature(CH.classify_search_outcome)
    ok("title" not in " ".join(sig.parameters), "分類関数は画面タイトルを入力に取らない（タイトルだけで断定できない）")
    ok(CH.classify_search_outcome(S(article_count=2)) == CH.SUCCESS_WITH_RESULTS, "タイトルが待機画面でも結果があれば成功（タイトル非依存）")
    ok(CH.classify_login_check("home", logged_out=False) == "AUTH_CONFIRMED_HOME", "ログイン確認: home 画面 → AUTH_CONFIRMED_HOME")
    ok(CH.classify_login_check("other", logged_out=False) == "LOGIN_CHECK_PASSED_UNVERIFIED",
       "ログイン確認: 別タイトルは認証済みと断定せず UNVERIFIED（検索可能状態とは別）")
    ok(CH.title_kind("しばらくお待ちください...") == "other" and CH.title_kind("Home / X") == "home", "タイトルは種別のみに丸める")


def test_main_scenarios():
    print("[2] main() シナリオ（fake playwright・保存関数差し替え）")
    # 1 正常取得
    r = run_main("keyword", lambda q: res(2, q), queries=KW[:5])
    h = r["health"]
    ok(h["queries_with_results"] == 5 and h["collection_health"] == CH.HEALTHY and r["exc"] is None, "正常取得 → HEALTHY", h)
    ok(len(r["saved"]) == 10 and h["records_saved"] == 10, "取得レコードが保存される(10件)")
    # 2/3/4 正常ゼロ件（連続・全クエリ実行）
    with empty_evidence_verified(True):
        r = run_main("keyword_a", lambda q: EMPTY_OK, queries=BIG)
    h = r["health"]
    ok(h["queries_confirmed_empty"] == 50 and h["collection_health"] == CH.HEALTHY_EMPTY, "正常なゼロ件の連続 → HEALTHY_EMPTY", h["state_counts"])
    ok(h["consecutive_unknown_empty_max"] == 0 and h["error_reason_counts"] == {}, "SUCCESS_EMPTY は異常カウンターに含めない")
    ok(h["queries_attempted"] == 50 and h["queries_not_attempted"] == 0 and h["termination_reason"] == "COMPLETED", "正常ゼロ件でも全クエリ実行")
    # 5 画面未準備
    r = run_main("keyword", lambda q: NOT_READY, queries=KW[:10])
    h = r["health"]
    ok(h["state_counts"].get("PAGE_NOT_READY") == 10 and h["collection_health"] == CH.DEGRADED, "画面準備未完了が全件 → PAGE_NOT_READY / DEGRADED", h["state_counts"])
    # 6 ログイン要求
    r = run_main("keyword", lambda q: {"login": True, "cost": 3}, queries=KW[:10])
    h = r["health"]
    ok(h["termination_reason"] == "AUTH_REQUIRED" and h["collection_health"] == CH.FAILED and h["queries_attempted"] == 1,
       "ログイン要求 → AUTH_REQUIRED で終了(既存経路)・FAILED", (h["termination_reason"], h["queries_attempted"]))
    # 7 明確なアクセス制限
    r = run_main("keyword", lambda q: ACCESS, queries=KW[:10])
    h = r["health"]
    ok(h["state_counts"].get("ACCESS_RESTRICTED") == 1 and h["collection_health"] == CH.FAILED, "明示的な制限文言 → ACCESS_RESTRICTED / FAILED")
    # PHASE-03B-R1 で仕様変更: 明確な制限は設定に関係なく 1 回の検出で追加アクセスを停止する
    ok(h["queries_attempted"] == 1 and h["termination_reason"] == CH.ACCESS_RESTRICTED,
       "明確な制限は 1 回で停止（追加アクセス 0。旧: 既定では全クエリ実行）", (h["queries_attempted"], h["termination_reason"]))
    # 8 ネットワークエラー
    r = run_main("keyword", lambda q: {"goto_exc": "net::ERR_CONNECTION_RESET", "cost": 1}, queries=KW[:4])
    h = r["health"]
    ok(h["state_counts"].get("NETWORK_ERROR") == 4 and h["queries_failed"] == 4 and h["collection_health"] == CH.DEGRADED,
       "ネットワークエラー → NETWORK_ERROR（リトライ後に1クエリ1記録）", h["state_counts"])
    # 9 タイムアウト
    r = run_main("keyword", lambda q: {"goto_timeout": True, "cost": 15}, queries=KW[:4])
    h = r["health"]
    ok(h["timeout_count"] == 4 and h["state_counts"].get("QUERY_TIMEOUT") == 4, "goto タイムアウト → QUERY_TIMEOUT / timeout_count")
    # 10 解析エラー（記事単位）
    r = run_main("keyword", lambda q: {"articles": [("HIT", "https://x.com/a/status/1", False), ("X", "https://x.com/a/status/2", True)], "cost": 7},
                 queries=KW[:2])
    h = r["health"]
    ok(h["posts_parse_rejected"] >= 2 and h["posts_parse_accepted"] == 2 and r["exc"] is None, "記事単位の解析エラーを拒否として計上し収集は継続", h)
    ok(CH.PARSE_ERROR in CH.HARD_ABNORMAL, "PARSE_ERROR は明確な異常状態に分類される")
    # 11 原因不明の空
    r = run_main("keyword", lambda q: EMPTY_UNK, queries=KW[:6])
    h = r["health"]
    ok(h["state_counts"].get("UNKNOWN_EMPTY") == 6 and h["collection_health"] == CH.UNKNOWN, "原因不明の空 → UNKNOWN_EMPTY / UNKNOWN（異常とも正常とも断定しない）")
    # 12 異常ゼロ件の連続
    ok(h["consecutive_unknown_empty_max"] == 6, "UNKNOWN_EMPTY の連続数を記録")
    # 13 取得でリセット
    seq = ["u", "u", "u", "r", "u"]
    r = run_main("keyword", lambda q: res(1, q) if seq[int(q[2:]) % 5] == "r" else EMPTY_UNK, queries=KW[:5])
    ok(r["health"]["consecutive_unknown_empty_max"] == 3,
       "取得成功で連続カウンタがリセットされる（U,U,U,R,U の最大連続は3）")
    # 14 タイトルだけで断定しない（待機タイトル + 空シグナル）
    r = run_main("keyword", lambda q: {"title": "しばらくお待ちください...", "cost": 16}, queries=KW[:3])
    h = r["health"]
    ok(h["state_counts"] == {"UNKNOWN_EMPTY": 3} and h["authentication_status"] in ("LOGIN_CHECK_PASSED_UNVERIFIED", "AUTH_CONFIRMED_HOME"),
       "待機系タイトルだけでは認証異常/制限と断定しない", h["state_counts"])
    # 15 取得成功と job 成功の区別
    ok(r["exc"] is None and h["collection_health"] != CH.HEALTHY, "workflow としては正常終了でも collection_health は HEALTHY ではない")
    # 16 40分制限 / 17 未実行クエリ / 19 部分取得
    r = run_main("keyword_b", lambda q: (res(1, q) if int(q[2:]) % 10 == 0 else EMPTY_UNK), queries=BIG)
    h = r["health"]
    ok(h["termination_reason"] == CH.BUDGET_EXHAUSTED and h["queries_attempted"] < 177, "40分制限に到達 → BUDGET_EXHAUSTED", (h["termination_reason"], h["queries_attempted"]))
    ok(h["queries_not_attempted"] == 177 - h["queries_attempted"] and h["queries_not_attempted"] > 0, "未実行クエリ数が正確 (予定-実行)")
    # PHASE-03B-R1 で仕様変更: 取得状態不明が大半＋未実行ありは、PARTIAL ではなく DEGRADED（HEALTHY/PARTIAL にしない）
    ok(h["partial_collection"] is True and h["collection_health"] == CH.DEGRADED, "不明が大半+未実行あり → DEGRADED（旧: PARTIAL）", h["collection_health"])
    ok(len(r["saved"]) == h["queries_with_results"], "未実行があっても取得済みの正常レコードは保存される")
    # 18 未巡回アカウント（manager モード: 実 store_handles を読み取りのみ）
    r = run_main("manager", lambda q: (res(1, q) if hash(q) % 5 == 0 else EMPTY_UNK))
    h = r["health"]
    ok(h["handles_planned"] == h["queries_planned"] and h["handles_planned"] > 100, "manager: handles_planned = 予定クエリ数", h["handles_planned"])
    ok(h["handles_not_attempted"] == h["handles_planned"] - h["handles_attempted"] and h["handles_not_attempted"] > 0, "未巡回アカウント数が正確")
    ok(h["handles_attempted"] == h["queries_attempted"], "ハンドル巡回数=ハンドルクエリ実行数")


def test_data_protection():
    print("[3] 取得済みデータの保護・重複・出力耐性")
    # 20 取得済み正常データの維持（異常クエリが混在）
    mix = {"kw0": res(2, "a"), "kw1": {"goto_timeout": True}, "kw2": res(1, "b"), "kw3": {"goto_exc": "net::ERR_X"}, "kw4": EMPTY_UNK}
    r = run_main("keyword", lambda q: mix[q], queries=KW[:5])
    ok(len(r["saved"]) == 3 and r["health"]["records_saved"] == 3, "異常クエリが混在しても取得済みレコードを維持")
    # 21 空結果で既存データ消失防止（保存関数を呼ばず、public を書かない）
    pub = ROOT / "public"
    before = {p.name: hashlib.md5(p.read_bytes()).hexdigest() for p in list(pub.glob("complete_*.json")) + [pub / "store_handles.json"]}
    r = run_main("keyword", lambda q: EMPTY_UNK, queries=KW[:5])
    after = {p.name: hashlib.md5(p.read_bytes()).hexdigest() for p in list(pub.glob("complete_*.json")) + [pub / "store_handles.json"]}
    ok(r["partial_calls"] == [] and before == after, "空結果では保存処理を呼ばず、既存データを変更しない")
    ok(not list(pub.glob("complete_quality_*.json")) and not list(pub.glob("complete_partial_*.json")), "テストが public/ に出力ファイルを残さない")
    # 22 他シャードへの影響防止
    ra = run_main("keyword", lambda q: res(1, q), queries=KW[:3])
    rb = run_main("handle_b", lambda q: EMPTY_UNK)
    ok(ra["health"]["shard"] == "keyword" and rb["health"]["shard"] == "handle_b", "shard 識別子が job ごとに独立")
    ok(rb["health"]["queries_with_results"] == 0 and rb["health"]["records_saved"] is None or rb["health"]["records_saved"] == 0,
       "前 job の状態が次 job に持ち越されない(reset)")
    # 23 既存重複排除の維持
    same = lambda q: {"articles": [("HIT", "https://x.com/dup/status/1", False)], "cost": 7}
    r = run_main("keyword", same, queries=KW[:3])
    ok(len(r["saved"]) == 1 and r["health"]["duplicates_removed"] == 2, "同一投稿は既存どおり1件に重複排除（除外2件を記録）", r["health"]["duplicates_removed"])
    # 24 件数整合性
    r = run_main("keyword_a", lambda q: [res(2, q), EMPTY_OK, EMPTY_UNK, NOT_READY, {"goto_timeout": True}][int(q[2:]) % 5], queries=BIG)
    h = r["health"]
    classified = (h["queries_with_results"] + h["queries_confirmed_empty"] + h["queries_unknown_empty"]
                  + h["queries_failed"] + h["state_counts"].get("PAGE_NOT_READY", 0))
    ok(classified == h["queries_attempted"] == sum(h["state_counts"].values()), "テレメトリ件数が整合（状態別合計=実行数）", (classified, h["queries_attempted"]))
    ok(h["queries_planned"] == h["queries_attempted"] + h["queries_not_attempted"], "予定=実行+未実行")
    ok(h["posts_fetched"] <= h["posts_found"] and h["posts_parse_accepted"] + h["posts_parse_rejected"] >= h["posts_fetched"] - h["posts_body_missing"] - 1,
       "投稿数の整合（取得 ≤ 発見）", (h["posts_found"], h["posts_fetched"]))
    ok(h["records_saved"] == len(r["saved"]), "records_saved は保存件数と一致し、投稿数・クエリ数と混同しない")
    # 25 未計測値と 0 の区別
    fresh = CH.CollectionHealth().summary()
    ok(fresh["posts_found"] is None and fresh["records_saved"] is None and fresh["queries_planned"] is None
       and fresh["handles_planned"] is None and fresh["queries_not_attempted"] is None, "未計測値は None（0 に置き換えない）")
    ok(fresh["collection_health"] == CH.UNKNOWN and fresh["partial_collection"] is None, "計画未設定は UNKNOWN / partial は None")
    ch = CH.CollectionHealth(); ch.set_plan(["a"] * 3)
    ok(ch.summary()["records_saved"] is None and ch.summary()["posts_found"] is None, "計画後でも未計測の項目は None のまま")
    # 26 テレメトリ出力失敗時の既存処理保護
    r = run_main("keyword", lambda q: res(1, q), queries=KW[:3], patch_summary_boom=True)
    ok(r["exc"] is None and len(r["saved"]) == 3, "summary 生成が例外でも収集・保存は継続")
    r = run_main("keyword", lambda q: res(1, q), queries=KW[:3], step_summary_path="/nonexistent_dir_zz/step.md")
    ok(r["exc"] is None and len(r["saved"]) == 3, "step summary を書けなくても収集・保存は継続")
    r = run_main("keyword", lambda q: dict(res(1, q), eval_boom=True), queries=KW[:3])
    ok(r["exc"] is None and len(r["saved"]) == 3 and r["health"]["observation_errors"] >= 3, "画面検査が失敗しても収集は継続（観測エラーを記録）")
    ok(r["health"]["state_counts"].get("SUCCESS_WITH_RESULTS") == 3, "画面検査失敗時も実取得件数から結果ありと判定")
    # 27 認証情報のログ混入防止
    sec = {"X_AUTH_TOKEN": "SECRETVALUE_abc123", "X_CT0": "SECRETVALUE_ct0xyz", "X_PASSWORD": "SECRETVALUE_pw", "COOKIE_ENCRYPT_KEY": "SECRETVALUE_key"}
    r = run_main("keyword", lambda q: res(1, q), queries=KW[:3], extra_env=sec)
    blob = json.dumps(r["health"], ensure_ascii=False) + "\n".join(r["logs"]) + r["step"] + json.dumps(r["q"], ensure_ascii=False)
    ok("SECRETVALUE" not in blob, "認証情報の値がログ・summary・品質JSONに混入しない")
    ok("[HEALTH]" in "\n".join(r["logs"]) and "## Collection Health" in r["step"], "ログ行と step summary に健全性が出力される")
    ok(CH.assert_no_secret_material({"x": "auth_token=abc"}) != [] and CH.assert_no_secret_material(r["health"]) == [], "機密らしき語の検査が機能する")
    ok("health" in r["q"] and "counts" in r["q"] and all(isinstance(v, int) for v in r["q"]["counts"].values()),
       "品質JSONは health を別セクションに追加し counts(整数のみ・merge合算対象)は不変")
    # 28 既存の解析結果の維持（real parse_tweet を通す経路）
    texts = ["本日 150番台 e東京喰種 コンプリート達成 おめでとうございます", "営業中です", "コンプリート機能発動 220番台 Lスマスロ北斗"]
    direct = [F.parse_tweet(t, f"https://x.com/shopx/status/{i}", "2026-01-01", "2026-01-01", "12:00", "") for i, t in enumerate(texts)]
    page_behavior = lambda q: {"articles": [(t, f"https://x.com/shopx/status/{i}", False) for i, t in enumerate(texts)], "cost": 7}
    clock = [0.0]; fp = FakePage(page_behavior, clock)
    saved_ext, saved_gt = F._extract_text_from_article, F.get_tweet_datetime
    try:
        F._extract_text_from_article = lambda a: a.text
        F.get_tweet_datetime = lambda a: ("2026-01-01", "12:00")
        fp.goto("https://x.com/search?q=zz&src=typed_query")
        via = F.scrape_query(fp, "zz", "2026-01-01")
    finally:
        F._extract_text_from_article, F.get_tweet_datetime = saved_ext, saved_gt
    ok(sorted(e["id"] for e in via) == sorted(e["id"] for d in direct for e in d), "scrape_query 経由の抽出結果が parse_tweet 直接呼び出しと一致")


def test_early_stop_and_network():
    print("[4] 早期終了（既定無効）・外部通信")
    ok(CH.early_stop_decision(False, 99) == (False, None), "早期終了は既定で無効（無効時は何連続でも停止しない）")
    ok(CH.early_stop_decision(True, 2) == (False, None) and CH.early_stop_decision(True, 3) == (True, "ACCESS_RESTRICTED_STREAK"),
       "有効時の根拠は ACCESS_RESTRICTED の連続のみ（閾値3）")
    r = run_main("keyword", lambda q: ACCESS, queries=KW[:10], extra_env={CH.EARLY_STOP_ENV: "1"})
    ok(r["health"]["queries_attempted"] == 1 and r["health"]["termination_reason"] == CH.ACCESS_RESTRICTED,
       "環境変数の有無に関係なく ACCESS_RESTRICTED は 1 回で終了（R1 で仕様変更。旧: 有効化時のみ3連続で終了）")
    r = run_main("keyword_a", lambda q: EMPTY_UNK, queries=BIG, extra_env={CH.EARLY_STOP_ENV: "1"})
    ok(r["health"]["queries_attempted"] == 50 and r["health"]["termination_reason"] == "COMPLETED",
       "有効化しても UNKNOWN_EMPTY の連続では停止しない（取りこぼし防止）")
    r = run_main("keyword_a", lambda q: NOT_READY, queries=BIG, extra_env={CH.EARLY_STOP_ENV: "1"})
    ok(r["health"]["queries_attempted"] == 50, "有効化しても PAGE_NOT_READY の連続では停止しない")
    ok(CONNECT_ATTEMPTS == [], "外部通信の試行が0件（socket.connect 遮断下で全テスト通過）", CONNECT_ATTEMPTS[:2])


# ══════════════════════════════════════════════════════════════════════════
# PHASE-03B-R1: 品質判定の是正（取得状態不明を HEALTHY にしない 他）
# ══════════════════════════════════════════════════════════════════════════
def mk(planned, ok=0, empty=0, unk=0, pnr=0, fail=0, handles=False, **flags):
    """CollectionHealth を指定の最終結果件数で作る（planned は予定数、残りは未実行）。"""
    h = CH.CollectionHealth()
    pre = "from:h{} コンプリート" if handles else "kw{}"
    h.set_plan([pre.format(i) for i in range(planned)] if planned is not None else [])
    if planned is None:
        h.queries_planned = None
    n = 0
    for state, cnt in ((CH.SUCCESS_WITH_RESULTS, ok), (CH.SUCCESS_EMPTY, empty), (CH.UNKNOWN_EMPTY, unk),
                       (CH.PAGE_NOT_READY, pnr), (CH.QUERY_TIMEOUT, fail)):
        for _ in range(cnt):
            h.record_query(pre.format(n), state, 1 if state == CH.SUCCESS_WITH_RESULTS else 0, 1); n += 1
    for k, v in flags.items():
        setattr(h, k, v)
    return h


def test_r1_health_contract():
    print("[R1-1] 品質判定の基本契約（取得状態不明を HEALTHY にしない）")
    D = lambda h: h.collection_health()
    ok(D(mk(50, ok=50)) == CH.HEALTHY, "50件中50件正常取得 → HEALTHY")
    ok(D(mk(50, empty=50)) == CH.HEALTHY_EMPTY, "50件中50件確認済みゼロ → HEALTHY_EMPTY")
    h = mk(50, ok=7, unk=43)
    ok(D(h) == CH.DEGRADED and h.partial_collection() is True and h.health_decision()[1] == "UNHEALTHY_FRACTION",
       "【再現した誤判定】7件取得+43件UNKNOWN_EMPTY → DEGRADED（旧実装は HEALTHY / partial=false）", h.health_decision())
    h = mk(50, ok=49, unk=1)
    ok(D(h) == CH.PARTIAL and h.partial_collection() is True, "49件正常+1件UNKNOWN_EMPTY → PARTIAL")
    ok(D(mk(50, unk=50)) == CH.UNKNOWN, "50件全て UNKNOWN_EMPTY → UNKNOWN")
    ok(D(mk(50, fail=50)) in (CH.DEGRADED, CH.FAILED), "50件全て明確な取得失敗 → DEGRADED または FAILED")
    h = mk(50, ok=10)
    ok(D(h) in (CH.PARTIAL, CH.DEGRADED) and D(h) != CH.HEALTHY and h.partial_collection() is True,
       "50件中10件取得・40件未実行 → PARTIAL/DEGRADED（HEALTHY にしない）", D(h))
    ok(D(mk(50, ok=45)) == CH.PARTIAL, "45件正常・5件未実行 → PARTIAL")
    ok(D(mk(None, ok=3)) == CH.UNKNOWN, "予定件数不明 → UNKNOWN")
    ok(D(mk(0)) == CH.UNKNOWN, "予定0件 → UNKNOWN")
    ok(D(mk(5)) == CH.UNKNOWN, "1件も実行していない → UNKNOWN（HEALTHY にしない）")
    h = mk(50, ok=49, unk=1)
    h.note_observation_error("PROBE_EVALUATE_FAILED")
    ok(D(h) == CH.PARTIAL and h.summary()["telemetry_complete"] is False
       and h.summary()["observation_error_codes"] == {"PROBE_EVALUATE_FAILED": 1}, "テレメトリ計測が一部失敗 → PARTIAL（固定理由コードを記録）")
    h = mk(3, ok=3)
    for _ in range(3):
        h.note_observation_error()
    ok(D(h) == CH.UNKNOWN and h.health_decision()[1] == "TELEMETRY_UNUSABLE", "テレメトリ計測が全件失敗 → UNKNOWN")
    h = mk(10, ok=10)
    h.note_observation_error("EMIT_FAILED")
    ok(D(h) == CH.PARTIAL, "観測が1件でも失敗していれば HEALTHY にしない")
    ok(D(mk(10, ok=3, unk=0, fail=0, restriction_seen=CH.ACCESS_RESTRICTED)) == CH.FAILED, "明確なアクセス制限 → FAILED")
    ok(D(mk(10, ok=10, authentication_status=CH.AUTH_REQUIRED)) == CH.FAILED, "認証異常 → FAILED")
    h = mk(10, ok=10); h.set_save_status("FAILED")
    ok(D(h) == CH.PARTIAL and h.health_decision()[1] == "SAVE_FAILED", "取得は正常でも保存失敗 → PARTIAL")
    h = mk(10, ok=10); h.finish("UNHANDLED_EXCEPTION")
    ok(D(h) == CH.FAILED, "未処理例外で終了 → FAILED")
    h = mk(10, ok=10, empty=0); h.add_post_counts(found=10, body_missing=6, accepted=0, not_target=4)
    ok(D(h) == CH.DEGRADED and h.health_decision()[1] == "POST_PIPELINE_BROKEN",
       "検索は成功でも投稿の本文取得が大半失敗 → DEGRADED（投稿要素があるだけで HEALTHY にしない）")
    h = mk(10, ok=10); h.add_post_counts(found=10, not_target=10)
    ok(D(h) == CH.HEALTHY, "正常な対象外投稿だけ（例外/本文欠損なし）は異常として扱わない")
    # しきい値は暫定値であることを明示
    ok(CH.DEGRADED_FRACTION == 0.5 and "暫定" in (CH.CollectionHealth.health_decision.__doc__ or ""), "50%しきい値は暫定値と明記されている")


def test_r1_consistency_grid():
    print("[R1-2] 全組み合わせで collection_health / partial_collection / 件数が矛盾しない")
    bad = []
    n = 0
    for planned in (1, 2, 5, 10):
        for okc in range(0, planned + 1):
            for empty in range(0, planned - okc + 1):
                for unk in range(0, planned - okc - empty + 1):
                    for pnr in range(0, planned - okc - empty - unk + 1):
                        for fail in range(0, planned - okc - empty - unk - pnr + 1):
                            h = mk(planned, ok=okc, empty=empty, unk=unk, pnr=pnr, fail=fail, handles=(planned % 2 == 0))
                            n += 1
                            st, why = h.health_decision()
                            sm = h.summary()
                            a = sm["queries_attempted"]
                            if sm["queries_planned"] != a + sm["queries_not_attempted"]:
                                bad.append(("planned!=att+notatt", planned, okc, empty, unk, pnr, fail))
                            if a != (sm["queries_with_results"] + sm["queries_confirmed_empty"] + sm["queries_unknown_empty"]
                                     + sm["queries_page_not_ready"] + sm["queries_failed"]):
                                bad.append(("att!=sum", planned, okc, empty, unk, pnr, fail))
                            if sm["handles_attempted"] != (sm["handles_with_results"] + sm["handles_confirmed_empty"]
                                                           + sm["handles_unknown"] + sm["handles_failed"]):
                                bad.append(("handles att!=sum", planned, okc, empty, unk, pnr, fail))
                            if sm["queries_completed"] != okc + empty:
                                bad.append(("completed", planned, okc, empty, unk, pnr, fail))
                            dirty = unk + pnr + fail + (planned - a)
                            if st in (CH.HEALTHY, CH.HEALTHY_EMPTY) and (dirty > 0 or sm["partial_collection"]):
                                bad.append(("HEALTHY but dirty", st, planned, okc, empty, unk, pnr, fail))
                            if st in (CH.PARTIAL, CH.DEGRADED) and not sm["partial_collection"]:
                                bad.append(("PARTIAL/DEGRADED but partial False", st, planned, okc, empty, unk, pnr, fail))
                            if dirty == 0 and a > 0 and st not in (CH.HEALTHY, CH.HEALTHY_EMPTY):
                                bad.append(("clean but not HEALTHY", st, planned, okc, empty, unk, pnr, fail))
                            if st == CH.HEALTHY_EMPTY and okc != 0:
                                bad.append(("EMPTY with results", planned, okc))
    ok(not bad and n > 500, f"{n}通りの組み合わせで『HEALTHY は不明/失敗/未実行が0・partial と整合・件数合計一致』が成立", bad[:3])


def test_r1_classification_precedence():
    print("[R1-3] 状態判定の優先順位（古い投稿要素が残った異常画面を正常取得にしない）")
    base = {"ready_state": "complete", "article_count": 5, "has_primary_column": True}
    P = lambda raw, head="": CH.probe_signals_from_dom({**base, **raw}, head)
    ok(CH.classify_search_outcome(P({}, "Rate limit exceeded")) == CH.ACCESS_RESTRICTED,
       "投稿要素が残っていても、画面本体の明示的な制限文言があれば ACCESS_RESTRICTED")
    ok(CH.classify_search_outcome(P({"has_login_form": True})) == CH.AUTH_REQUIRED,
       "投稿要素が残っていても、ログインフォームがあれば AUTH_REQUIRED")
    ok(CH.classify_search_outcome(P({"has_login_form": True}, "Rate limit exceeded")) == CH.AUTH_REQUIRED,
       "認証異常と制限が同時に観測された場合は AUTH_REQUIRED が優先")
    ok(CH.classify_search_outcome(P({})) == CH.SUCCESS_WITH_RESULTS,
       "画面本体に制限文言がなく投稿要素がある → SUCCESS_WITH_RESULTS（投稿本文中の文言は body_head に含まれない）")
    ok(CH.classify_search_outcome(P({}, ""), ) == CH.SUCCESS_WITH_RESULTS, "投稿本文中の『レート制限』等は判定に使われない")
    ok(CH.classify_search_outcome(P({"article_count": 0}, "")) != CH.ACCESS_RESTRICTED, "単純な空配列をアクセス制限と誤認しない")
    ok(CH.classify_search_outcome(None, login_redirect=True) == CH.AUTH_REQUIRED
       and CH.classify_search_outcome(P({}, "Rate limit exceeded"), goto_timeout=True) == CH.QUERY_TIMEOUT,
       "リダイレクト/タイムアウトなど強い根拠が画面内容より優先される")
    ok(CH.restriction_stop_decision(CH.ACCESS_RESTRICTED) == (True, CH.ACCESS_RESTRICTED)
       and CH.restriction_stop_decision(CH.AUTH_REQUIRED) == (True, CH.AUTH_REQUIRED)
       and all(CH.restriction_stop_decision(x) == (False, None) for x in
               (CH.UNKNOWN_EMPTY, CH.PAGE_NOT_READY, CH.SUCCESS_EMPTY, CH.SUCCESS_WITH_RESULTS, CH.QUERY_TIMEOUT, None)),
       "停止判定: 明示的な制限/認証異常のみ停止。空/不明/未準備/正常ゼロ/タイムアウトでは停止しない")
    # 画面検査 JS: 投稿(article)を除いた画面本体のみを返す設計であること（実ブラウザでの検証は未実施）
    ok("querySelectorAll('article" in CH.PROBE_JS and ".remove()" in CH.PROBE_JS and "document.body.innerText" not in CH.PROBE_JS,
       "PROBE_JS は article を除いた画面本体のテキストのみを返す（実画面での動作は本番観測で確認が必要）")
    seen = []

    class RecPage:
        def evaluate(self, js):
            seen.append(js); return {"ready_state": "complete", "article_count": 0, "has_primary_column": True, "body_head": ""}
    F._probe_search_page(RecPage())
    ok(seen == [CH.PROBE_JS], "fetch 側は PROBE_JS をそのまま page.evaluate に渡す")


def test_r1_main_restriction_and_precedence():
    print("[R1-4] main(): 明確な制限・認証異常で追加アクセス0・取得済みデータ保護・競合判定")
    calls = []

    def beh(q):
        calls.append(q); return {"articles": [("HIT", f"https://x.com/s/status/{q}", False)], "body": "Rate limit exceeded", "cost": 7}
    r = run_main("keyword", beh, queries=KW[:10])
    h = r["health"]
    ok(calls == ["kw0"] and h["queries_attempted"] == 1 and h["termination_reason"] == CH.ACCESS_RESTRICTED,
       "投稿要素と制限が同時に存在 → 1回で停止、以降の検索アクセス0件", (calls, h["termination_reason"]))
    ok(h["state_counts"] == {"ACCESS_RESTRICTED": 1} and h["collection_health"] == CH.FAILED, "古い投稿要素があっても SUCCESS_WITH_RESULTS にしない → FAILED")
    ok(len(r["saved"]) == 1 and r["exc"] is None, "制限画面から得た取得済みレコードは保護され保存される")
    # 環境変数に関係なく停止
    calls.clear()
    r = run_main("keyword", beh, queries=KW[:10], extra_env={CH.EARLY_STOP_ENV: "0"})
    ok(calls == ["kw0"], "COMPLETE_HEALTH_EARLY_STOP の設定に関係なく明確な制限は尊重される")
    # 認証異常（ログインフォーム）
    calls.clear()

    def beh_login(q):
        calls.append(q); return {"articles": [("HIT", f"https://x.com/s/status/{q}", False)], "dom": {"has_login_form": True}, "cost": 7}
    r = run_main("keyword", beh_login, queries=KW[:10])
    h = r["health"]
    ok(calls == ["kw0"] and h["termination_reason"] == CH.AUTH_REQUIRED and h["collection_health"] == CH.FAILED and len(r["saved"]) == 1,
       "ログインフォーム+古い投稿要素 → AUTH_REQUIRED で停止・追加アクセス0・取得済み保存", (calls, h["termination_reason"]))
    # ログインリダイレクト後の追加アクセス
    calls.clear()

    def beh_redirect(q):
        calls.append(q); return {"login": True, "cost": 3}
    r = run_main("keyword", beh_redirect, queries=KW[:10])
    ok(calls == ["kw0"], "ログイン画面へのリダイレクト後の追加アクセス0件")
    # 投稿本文中だけに制限文言（画面本体には無い）
    r = run_main("keyword", lambda q: {"articles": [("レート制限 Rate limit exceeded アクセス制限", f"https://x.com/s/status/{q}", False)],
                                        "body": "", "cost": 7}, queries=KW[:6])
    h = r["health"]
    ok(h["queries_attempted"] == 6 and h["state_counts"] == {"SUCCESS_WITH_RESULTS": 6} and h["termination_reason"] == "COMPLETED",
       "投稿本文中の制限関連文言だけではアクセス制限と判定せず、収集を継続", h["state_counts"])
    # タイムライン巡回での制限検出 → 検索を含む追加アクセス0
    calls.clear()
    from datetime import date as _d
    r = run_main("handle_a", lambda q: (calls.append(q) or {"body": "Rate limit exceeded", "cost": 3}) if q == "" else (calls.append(q) or res(1, q)),
                 args_extra=["--date", _d.today().strftime("%Y-%m-%d")])
    h = r["health"]
    ok(calls == [""] and h["queries_attempted"] == 0 and h["termination_reason"] == CH.ACCESS_RESTRICTED and h["collection_health"] == CH.FAILED,
       "タイムライン巡回で制限を検出 → 以降のタイムライン/検索アクセス0件・FAILED", (calls[:3], h["termination_reason"]))
    # 制限を回避する処理（Cookie 変更・プロキシ・リトライ増）を health 側に追加していない
    chsrc = Path(HERE / "collection_health.py").read_text(encoding="utf-8").lower()
    ok(not any(w in chsrc for w in ("proxy", "add_cookies", "set_cookie", "user_agent", "stealth")), "判定モジュールに制限回避の処理を含まない")


def test_r1_zero_streak():
    print("[R1-5] 旧: 連続ゼロ件打ち切り。正常ゼロ件・不明の空を異常として数えない")
    # mode=all: 予定 = COMPLETE_QUERIES(5) + 実 handle クエリ → 旧しきい値 i>=len(COMPLETE_QUERIES) を大きく超える
    with empty_evidence_verified(True):
        r = run_main("all", lambda q: EMPTY_OK, queries=KW[:5])
    h = r["health"]
    ok(h["queries_attempted"] > 40 and h["termination_reason"] in ("COMPLETED", CH.BUDGET_EXHAUSTED) and h["queries_confirmed_empty"] == h["queries_attempted"],
       "正常なゼロ件が旧しきい値(12連続)を大きく超えて続いても停止しない", (h["queries_attempted"], h["termination_reason"]))
    r = run_main("all", lambda q: EMPTY_UNK, queries=KW[:5])
    h = r["health"]
    ok(h["queries_attempted"] > 40 and h["termination_reason"] in ("COMPLETED", CH.BUDGET_EXHAUSTED), "UNKNOWN_EMPTY が長く連続しても停止しない", h["termination_reason"])
    ok(h["consecutive_unknown_empty_max"] == h["queries_attempted"], "UNKNOWN_EMPTY の連続は記録のみ（停止根拠にしない）")
    r = run_main("all", lambda q: {"goto_timeout": True, "cost": 15}, queries=KW[:5])
    h = r["health"]
    ok(h["termination_reason"] == "CONSECUTIVE_FAILURE_STOP" and h["queries_attempted"] == 12,
       "連続した『明確な取得失敗』のみ従来どおり打ち切る（12連続・旧しきい値）", (h["termination_reason"], h["queries_attempted"]))
    seq = lambda q: {"goto_timeout": True, "cost": 15} if int(q[2:]) % 7 else EMPTY_UNK
    r = run_main("keyword", seq, queries=BIG[:100])
    ok(r["health"]["termination_reason"] != "CONSECUTIVE_FAILURE_STOP", "失敗の連続は不明な空で解消される（連続カウンタのリセット）")


def test_r1_post_pipeline():
    print("[R1-6] 検索・取得・解析・保存の分離")
    def pf(text, url, *a, **k):
        if text == "PBOOM":
            raise ValueError("parse boom")
        return [{"id": hashlib.md5(url.encode()).hexdigest()[:12], "store": "S", "machine": "M", "slot_number": "1",
                 "time": "12:00", "x_url": url}] if text == "HIT" else []
    arts = [("HIT", "https://x.com/a/status/1", False), ("HIT", "https://x.com/a/status/1", False),   # accepted + duplicate
            ("OTHER", "", False),                                                                         # url_missing
            ("X", "https://x.com/a/status/3", True),                                                      # extract error
            ("PBOOM", "https://x.com/a/status/4", False),                                                 # parse exception
            ("", "https://x.com/a/status/5", False),                                                      # body_missing
            ("OTHER", "https://x.com/a/status/6", False)]                                                 # not_target
    r = run_main("keyword", lambda q: {"articles": arts, "cost": 7}, queries=KW[:1], parse_fn=pf)
    h = r["health"]
    exp = dict(posts_found=7, posts_parse_accepted=1, posts_duplicate=1, posts_url_missing=1, posts_extract_errors=1,
               posts_parse_exceptions=1, posts_body_missing=1, posts_not_target=1)
    ok(all(h[k] == v for k, v in exp.items()), "投稿の最終結果が排他的に分類される（受理/重複/URL無/抽出例外/解析例外/本文欠損/対象外）", {k: h[k] for k in exp})
    ok(h["posts_found"] == sum(h[k] for k in ("posts_parse_accepted", "posts_duplicate", "posts_url_missing", "posts_extract_errors",
                                                "posts_parse_exceptions", "posts_body_missing", "posts_not_target")),
       "found = 各最終結果の合計")
    ok(h["posts_fetched"] == h["posts_found"] - h["posts_url_missing"] - h["posts_duplicate"] - h["posts_extract_errors"] == 4, "fetched の定義が一貫")
    ok(h["posts_parse_rejected"] == 2 and h["posts_not_target"] == 1, "旧 posts_parse_rejected は例外のみ（正常な対象外を混在させない）")
    ok(h["state_counts"] == {"SUCCESS_WITH_RESULTS": 1}, "投稿要素の検出（検索結果の確認）と、解析成功は別に計測される")
    # 本文取得失敗 → 検索は成功でも HEALTHY にしない
    r = run_main("keyword", lambda q: res(3, q, text=""), queries=KW[:4])
    h = r["health"]
    ok(h["posts_body_missing"] == 12 and h["collection_health"] == CH.DEGRADED and h["health_reason"] == "POST_PIPELINE_BROKEN",
       "投稿要素あり・本文取得失敗 → DEGRADED（HEALTHY にしない）", (h["posts_body_missing"], h["collection_health"]))
    # 解析例外が大半
    r = run_main("keyword", lambda q: {"articles": [("PBOOM", f"https://x.com/a/status/{q}{i}", False) for i in range(3)], "cost": 7},
                 queries=KW[:3], parse_fn=pf)
    ok(r["health"]["posts_parse_exceptions"] == 9 and r["health"]["collection_health"] == CH.DEGRADED, "取得成功・解析例外が大半 → DEGRADED")
    # 正常な対象外のみ
    r = run_main("keyword", lambda q: {"articles": [("OTHER", f"https://x.com/a/status/{q}{i}", False) for i in range(3)], "cost": 7},
                 queries=KW[:3], parse_fn=pf)
    h = r["health"]
    ok(h["posts_not_target"] == 9 and h["posts_parse_rejected"] == 0 and h["collection_health"] == CH.HEALTHY, "正常な対象外投稿のみ → 例外として数えず HEALTHY")
    # 保存対象と保存成功の区別 / 重複排除
    same = lambda q: {"articles": [("HIT", "https://x.com/dup/status/1", False)], "cost": 7}
    r = run_main("keyword", same, queries=KW[:3])
    h = r["health"]
    ok((h["records_generated"], h["records_after_dedup"], h["records_saved"], h["duplicates_removed"]) == (3, 1, 1, 2),
       "生成3件→重複除去後1件(保存対象)→保存1件、除外2件を区別", (h["records_generated"], h["records_after_dedup"], h["records_saved"]))
    ok(h["save_status"] == "OK", "保存成功は save_status で別に記録")
    # 解析成功・保存失敗
    r = run_main("keyword", lambda q: res(1, q), queries=KW[:3], save_boom=True)
    h = r["health"]
    ok(isinstance(r["exc"], OSError) and h["save_status"] == "FAILED" and h["records_saved"] is None,
       "解析成功・保存失敗 → save_status=FAILED（保存件数は未計測の None。架空の件数を作らない）", (r["exc"], h["save_status"], h["records_saved"]))
    ok(h["collection_health"] == CH.FAILED and h["termination_reason"] == "UNHANDLED_EXCEPTION", "保存失敗（例外）の経路もテレメトリ出力・FAILED")
    ok(any("[HEALTH]" in l for l in r["logs"]), "保存失敗の経路でもログ行が出力される")
    r = run_main("keyword", lambda q: res(1, q), queries=KW[:3], save_boom=True, partial=False)
    ok(isinstance(r["exc"], OSError) and r["health"]["save_status"] == "FAILED", "非 partial 経路でも保存失敗を記録")


def test_r1_query_accounting():
    print("[R1-7] クエリ・handle 計測値の整合性（リトライ・未実行・中断）")
    st = {"n": 0}

    def flaky(q):
        st["n"] += 1
        return {"goto_exc": "net::ERR_X", "cost": 1} if st["n"] == 1 else res(2, q)
    r = run_main("keyword", flaky, queries=KW[:1])
    h = r["health"]
    ok(h["queries_attempted"] == 1 and h["retry_attempts"] == 1 and sum(h["state_counts"].values()) == 1
       and h["queries_with_results"] == 1 and h["posts_found"] == 2,
       "リトライしても 1 クエリ 1 記録（二重計上しない）。リトライ回数は別に計測", h["state_counts"])
    r = run_main("keyword", lambda q: {"goto_exc": "net::ERR_X", "cost": 1}, queries=KW[:3])
    h = r["health"]
    ok(h["queries_attempted"] == 3 and h["retry_attempts"] == 3 and h["queries_failed"] == 3, "リトライ後も失敗なら 1 クエリ 1 失敗・retry_attempts=3")
    # 未実行と失敗の区別
    r = run_main("keyword_b", lambda q: res(1, q) if int(q[2:]) % 4 == 0 else EMPTY_UNK, queries=BIG)
    h = r["health"]
    ok(h["queries_failed"] == 0 and h["queries_not_attempted"] > 0 and h["queries_interrupted"] == h["queries_not_attempted"]
       and h["termination_reason"] == CH.BUDGET_EXHAUSTED, "未実行（打切り）は失敗とは別。interrupted は not_attempted に包含")
    r = run_main("keyword", lambda q: {"goto_timeout": True}, queries=KW[:4])
    h = r["health"]
    ok(h["queries_failed"] == 4 and h["queries_not_attempted"] == 0 and h["queries_interrupted"] == 0, "実行して失敗した分は未実行に含めない")
    ok(h["queries_completed"] == 0 and h["queries_attempted"] == 4, "実行済みと正常完了を混同しない（attempted=4, completed=0）")
    # handle: 巡回数と正常完了の区別
    r = run_main("handle_b", lambda q: EMPTY_UNK)
    h = r["health"]
    ok(h["handles_attempted"] == 50 and h["handles_not_attempted"] == 0 and h["handles_completed"] == 0 and h["handles_unknown"] == 50,
       "handles_not_attempted=0 でも全アカウントが正常完了とは限らない（completed=0, unknown=50）", h["handles_completed"])
    r = run_main("handle_c", lambda q: [res(1, q), EMPTY_UNK, {"goto_timeout": True}][hash(q) % 3])
    h = r["health"]
    ok(h["handles_attempted"] == h["handles_with_results"] + h["handles_confirmed_empty"] + h["handles_unknown"] + h["handles_failed"]
       and h["handles_planned"] == h["handles_attempted"] + h["handles_not_attempted"], "handle 計測値の合計が母数と一致")
    ok(h["handles_completed"] == h["handles_with_results"] + h["handles_confirmed_empty"], "handles_completed = 結果あり + 確認済みゼロ")


def test_r1_telemetry_failures():
    print("[R1-8] テレメトリ自体の異常・全終了経路の出力")
    r = run_main("keyword", lambda q: dict(res(1, q), eval_boom=True), queries=KW[:3])
    h = r["health"]
    ok(h["collection_health"] == CH.UNKNOWN and h["health_reason"] == "TELEMETRY_UNUSABLE" and h["telemetry_complete"] is False,
       "全クエリで画面検査が失敗 → UNKNOWN（観測失敗を正常に変換しない）", h["collection_health"])
    ok(h["observation_error_codes"].get("PROBE_EVALUATE_FAILED") == 3 and len(r["saved"]) == 3, "固定の理由コードを記録し、取得済みデータは失われない")
    cnt = {"n": 0}
    orig_eval = FakePage.evaluate

    def one_boom(self, js):
        cnt["n"] += 1
        if cnt["n"] == 2:
            raise RuntimeError("evaluate failed once")
        return orig_eval(self, js)
    FakePage.evaluate = one_boom
    try:
        r = run_main("keyword", lambda q: res(1, q), queries=KW[:5])
    finally:
        FakePage.evaluate = orig_eval
    h = r["health"]
    ok(h["observation_errors"] >= 1 and h["collection_health"] in (CH.PARTIAL, CH.UNKNOWN) and h["collection_health"] != CH.HEALTHY,
       "画面検査が一部失敗 → HEALTHY にしない（PARTIAL）", h["collection_health"])
    orig_rec = CH.CollectionHealth.record_query
    k = {"n": 0}

    def rec_boom(self, *a, **kw):
        k["n"] += 1
        if k["n"] == 1:
            raise RuntimeError("record failed")
        return orig_rec(self, *a, **kw)
    CH.CollectionHealth.record_query = rec_boom
    try:
        r = run_main("keyword", lambda q: res(1, q), queries=KW[:4])
    finally:
        CH.CollectionHealth.record_query = orig_rec
    h = r["health"]
    ok(r["exc"] is None and len(r["saved"]) == 4 and h["observation_error_codes"].get("RECORD_FAILED") == 1 and h["collection_health"] != CH.HEALTHY,
       "記録処理の失敗でも収集・保存は継続し、HEALTHY にはしない", h["collection_health"])
    # summary 生成失敗
    r = run_main("keyword", lambda q: res(1, q), queries=KW[:3], patch_summary_boom=True)
    ok(r["exc"] is None and len(r["saved"]) == 3, "summary 生成が失敗しても収集・保存は継続（出力不能の制約: ログ行/summary は出ない）")

    # 全終了経路: ログ行 1 本・step summary 1 つ・ログ内容 = 最終 summary
    def paths():
        yield "正常終了", dict(mode="keyword", beh=lambda q: res(1, q), queries=KW[:3])
        yield "ゼロ件(不明)", dict(mode="keyword", beh=lambda q: EMPTY_UNK, queries=KW[:3])
        yield "ログイン要求(検索中)", dict(mode="keyword", beh=lambda q: {"login": True}, queries=KW[:3])
        yield "初回ログイン確認の失敗", dict(mode="keyword", beh=lambda q: res(1, q), queries=KW[:3], home_title="Log in to X")
        yield "アクセス制限", dict(mode="keyword", beh=lambda q: {"body": "Rate limit exceeded"}, queries=KW[:3])
        yield "40分制限", dict(mode="keyword_b", beh=lambda q: EMPTY_UNK, queries=BIG)
        yield "途中例外/保存失敗", dict(mode="keyword", beh=lambda q: res(1, q), queries=KW[:3], save_boom=True)
        yield "非partial正常", dict(mode="keyword", beh=lambda q: res(1, q), queries=KW[:3], partial=False)
    bad = []
    for name, kw in paths():
        kw = dict(kw)
        r = run_main(kw.pop("mode"), kw.pop("beh"), **kw)
        lines = [l for l in r["logs"] if l.startswith("[HEALTH] ")]
        step_n = r["step"].count("## Collection Health")
        try:
            logged = json.loads(lines[0][len("[HEALTH] "):]) if lines else None
        except Exception:
            logged = None
        if len(lines) != 1 or step_n != 1 or logged != r["health"]:
            bad.append((name, len(lines), step_n, logged == r["health"]))
        if r["q"] is not None and r["q"].get("health") != r["health"]:
            bad.append((name, "quality json != summary"))
        if r["health"]["collection_health"] in (CH.HEALTHY, CH.HEALTHY_EMPTY) and name not in ("正常終了", "非partial正常"):
            bad.append((name, "unexpected healthy"))
    ok(not bad, "全終了経路で『ログ行1本・step summary 1つ・内容が最終 summary と一致・quality JSON と矛盾しない』", bad)
    r = run_main("keyword", lambda q: res(1, q), queries=KW[:3], home_title="Log in to X")
    h = r["health"]
    ok(h["termination_reason"] == CH.AUTH_REQUIRED and h["collection_health"] == CH.FAILED and h["queries_attempted"] == 0, "初回のログイン確認失敗 → 追加アクセス0・FAILED")


def test_r1_empty_state_unverified():
    print("[R1-9] SUCCESS_EMPTY の根拠（未検証のまま確定しない）")
    ok(CH.EMPTY_STATE_EVIDENCE_VERIFIED is False, "空状態の根拠は実画面で未確認のため、既定は未検証(False)")
    r = run_main("keyword_a", lambda q: EMPTY_OK, queries=BIG)
    h = r["health"]
    ok(h["queries_confirmed_empty"] == 0 and h["state_counts"] == {"UNKNOWN_EMPTY": 50} and h["collection_health"] == CH.UNKNOWN,
       "推定した emptyState 要素だけでは SUCCESS_EMPTY を確定せず UNKNOWN_EMPTY（HEALTHY_EMPTY にならない）", h["state_counts"])
    ok(h["empty_state_candidates_unverified"] == 50, "空状態候補を未検証として計測（本番検証用）")
    ok(CH.classify_search_outcome(CH.probe_signals_from_dom({"ready_state": "complete", "article_count": 0, "has_primary_column": True,
                                                              "has_empty_state_el": True})) == CH.UNKNOWN_EMPTY,
       "既定では空状態の要素が見えても UNKNOWN_EMPTY")


def test_r1_timezone():
    print("[R1-10] timezone（_health_now）と日付処理")
    import datetime as dtm
    ok(F._health_now().endswith("Z") and len(F._health_now()) == 20, "_health_now は UTC の ISO（Z 付き）を返す")
    r = run_main("keyword", lambda q: res(1, q), queries=KW[:2])
    ok(r["exc"] is None and r["health"]["started_at"].endswith("Z"), "--date 指定あり: UnboundLocalError なし")
    r = run_main("keyword", lambda q: res(1, q), queries=KW[:2], no_date=True)
    ok(r["exc"] is None and r["health"]["queries_attempted"] == 2, "--date 指定なし: 例外なく完走", r["exc"])
    # 日付境界: UTC 14:59 は JST 同日、UTC 15:00 は JST 翌日（既存の収集日判定）
    for utc_now, jst in ((dtm.datetime(2026, 1, 1, 14, 59, 59), "2026-01-01"), (dtm.datetime(2026, 1, 1, 15, 0, 0), "2026-01-02"),
                         (dtm.datetime(2026, 12, 31, 15, 30, 0), "2027-01-01")):
        r = run_main("keyword", lambda q: res(1, q), queries=KW[:1], no_date=True, fake_now=utc_now)
        line = next((l for l in r["logs"] if "コンプリート収集開始" in l), "")
        ok(r["exc"] is None and f"  {jst}  " in line and r["health"]["started_at"] == utc_now.strftime("%Y-%m-%dT%H:%M:%SZ"),
           f"UTC {utc_now:%Y-%m-%d %H:%M:%S} → 収集日 JST {jst}、telemetry の開始時刻は UTC のまま", line[:60])


def test_r1_shard_isolation_and_secrets():
    print("[R1-11] 他シャード独立・機密非混入")
    ra = run_main("keyword", lambda q: {"articles": [("HIT", f"https://x.com/s/status/{q}", False)], "body": "Rate limit exceeded"}, queries=KW[:3])
    rb = run_main("keyword_a", lambda q: res(1, q), queries=BIG)
    ok(ra["health"]["collection_health"] == CH.FAILED and len(ra["saved"]) == 1, "シャードA: 制限で停止・取得済み1件は保存")
    ok(rb["health"]["collection_health"] == CH.HEALTHY and rb["health"]["termination_reason"] == "COMPLETED" and len(rb["saved"]) == 50
       and F._HEALTH.restriction_seen is None,
       "シャードB: Aの制限状態・保存状態を持ち越さず独立して正常収集（reset）")
    sec = {"X_AUTH_TOKEN": "SECRETVALUE_a1", "X_CT0": "SECRETVALUE_c2", "X_PASSWORD": "SECRETVALUE_p3", "COOKIE_ENCRYPT_KEY": "SECRETVALUE_k4"}
    blobs = ""
    for kw in (dict(mode="keyword", beh=lambda q: {"body": "Rate limit exceeded"}), dict(mode="keyword", beh=lambda q: res(1, q), save_boom=True),
               dict(mode="keyword", beh=lambda q: res(1, q), home_title="Log in to X")):
        kw = dict(kw)
        r = run_main(kw.pop("mode"), kw.pop("beh"), queries=KW[:3], extra_env=sec, **kw)
        blobs += json.dumps(r["health"], ensure_ascii=False) + "\n".join(r["logs"]) + r["step"] + json.dumps(r["q"], ensure_ascii=False)
    ok("SECRETVALUE" not in blobs, "制限/例外/認証異常の経路でも認証情報の値がログ・summary・品質JSONに混入しない")
    ok(CH.assert_no_secret_material(r["health"]) == [], "新規フィールドにも機密らしき語は含まれない")


def main():
    test_unit_classification()
    test_main_scenarios()
    test_data_protection()
    test_r1_health_contract()
    test_r1_consistency_grid()
    test_r1_classification_precedence()
    test_r1_main_restriction_and_precedence()
    test_r1_zero_streak()
    test_r1_post_pipeline()
    test_r1_query_accounting()
    test_r1_telemetry_failures()
    test_r1_empty_state_unverified()
    test_r1_timezone()
    test_r1_shard_isolation_and_secrets()
    test_early_stop_and_network()
    print(f"\n=> PASS={PASS} FAIL={FAIL}")
    sys.exit(1 if FAIL else 0)


if __name__ == "__main__":
    main()
