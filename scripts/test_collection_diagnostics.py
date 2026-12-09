"""PAGE_NOT_READY の原因切り分け（画面種別・未準備内訳）と縮退停止（既定無効）の純粋関数テスト。外部通信なし。"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import collection_health as CH  # noqa: E402

P = F = 0


def ok(c, m):
    global P, F
    if c:
        P += 1
    else:
        F += 1
        print("FAIL", m)


def sig(raw=None, head=""):
    base = {"ready_state": "complete", "article_count": 0, "has_primary_column": True, "has_empty_state_el": False,
            "has_spinner": False, "has_login_form": False, "chrome_len": 500}
    base.update(raw or {})
    return CH.probe_signals_from_dom(base, head)


# --- screen_kind（観測専用・固定コード）---
ok(CH.screen_kind(None) == "UNOBSERVED", "signals 無しは UNOBSERVED")
ok(CH.screen_kind({}) == "UNOBSERVED", "空 signals は UNOBSERVED")
ok(CH.screen_kind(sig({"article_count": 3})) == "TIMELINE_WITH_POSTS", "投稿ありはタイムライン")
ok(CH.screen_kind(sig({"has_login_form": True})) == "LOGIN_FORM", "ログインフォーム")
ok(CH.screen_kind(sig(head="Rate limit exceeded")) == "ACCESS_RESTRICTED_TEXT", "制限文言")
ok(CH.screen_kind(sig(head="Sign in to X")) == "LOGIN_PROMPT_TEXT", "ログイン促し文言")
ok(CH.screen_kind(sig(head="Something went wrong. Try again")) == "SERVICE_ERROR_TEXT", "サービスエラー文言")
ok(CH.screen_kind(sig({"has_spinner": True})) == "LOADING_SPINNER", "スピナー")
ok(CH.screen_kind(sig({"ready_state": "loading"})) == "DOC_LOADING", "文書読込中")
ok(CH.screen_kind(sig({"has_empty_state_el": True})) == "EMPTY_STATE_CANDIDATE", "空状態候補")
ok(CH.screen_kind(sig({"has_primary_column": False, "chrome_len": 0})) == "BLANK_PAGE", "空白ページ")
ok(CH.screen_kind(sig({"has_primary_column": False, "chrome_len": 900})) == "NO_PRIMARY_COLUMN_WITH_CONTENT", "主要カラム無し(内容あり)")
ok(CH.screen_kind(sig()) == "PRIMARY_COLUMN_NO_POSTS", "主要カラムあり・投稿なし")
ok(CH.screen_kind(sig()) in CH.SCREEN_KINDS, "戻り値は固定コード")

# --- 観測専用シグナルは分類結果を変えない（文言だけで認証失効と断定しない）---
ok(CH.classify_search_outcome(sig(head="Sign in to X")) == CH.UNKNOWN_EMPTY, "ログイン促し文言だけでは AUTH_REQUIRED にしない")
ok(CH.classify_search_outcome(sig(head="Something went wrong")) == CH.UNKNOWN_EMPTY, "エラー文言だけでは失敗扱いにしない")
ok(CH.classify_search_outcome(sig({"has_primary_column": False})) == CH.PAGE_NOT_READY, "未準備の判定は従来どおり")
ok(CH.classify_search_outcome(sig({"has_login_form": True})) == CH.AUTH_REQUIRED, "ログインフォームは従来どおり AUTH_REQUIRED")

# --- not_ready_reason ---
ok(CH.not_ready_reason(sig({"has_primary_column": False})) == "NO_PRIMARY_COLUMN", "未準備: 主要カラム無し")
ok(CH.not_ready_reason(sig({"has_spinner": True})) == "SPINNER", "未準備: スピナー")
ok(CH.not_ready_reason(sig({"ready_state": "loading"})) == "DOC_NOT_COMPLETE", "未準備: 文書未完了")
ok(CH.not_ready_reason(sig()) is None, "準備完了なら None")
ok(CH.not_ready_reason({}) is None, "観測なしは None")
ok(CH.not_ready_reason(sig({"has_primary_column": False, "has_spinner": True})) == "NO_PRIMARY_COLUMN", "優先順位は分類と同じ")

# --- テレメトリ集計: 件数のみ・本文を含まない ---
h = CH.CollectionHealth()
h.note_screen(sig({"has_primary_column": False, "chrome_len": 0}))
h.note_screen(sig({"has_primary_column": False, "chrome_len": 0}))
h.note_screen(sig({"article_count": 2}))
s = h.summary()
ok(s["screen_kind_counts"] == {"BLANK_PAGE": 2, "TIMELINE_WITH_POSTS": 1}, "画面種別の件数")
ok(s["not_ready_reason_counts"] == {"NO_PRIMARY_COLUMN": 2}, "未準備内訳の件数")
ok(CH.assert_no_secret_material(s) == [], "秘密情報らしき語を含まない")
head_secret = "Sign in to X auth_token=abc cookie"
h2 = CH.CollectionHealth()
h2.note_screen(sig(head=head_secret))
ok("abc" not in json.dumps(h2.summary(), ensure_ascii=False) and "auth_token" not in json.dumps(h2.summary()), "画面本文は出力に含まれない")
ok("screen_kind_counts" in CH.format_step_summary(s), "step summary に画面種別の件数が出る")

# --- 縮退停止（既定で無効）---
ok(CH.not_ready_stop_threshold(None) is None, "未設定は無効")
ok(CH.not_ready_stop_threshold("") is None, "空は無効")
ok(CH.not_ready_stop_threshold("abc") is None, "非整数は無効")
ok(CH.not_ready_stop_threshold("0") is None, "0 は無効")
ok(CH.not_ready_stop_threshold("-5") is None, "負数は無効")
ok(CH.not_ready_stop_threshold("40") == 40, "正の整数は有効")
ok(CH.not_ready_stop_decision(None, 10_000) == (False, None), "既定では何件連続しても停止しない")
ok(CH.not_ready_stop_decision(40, 39) == (False, None), "閾値未満は停止しない")
ok(CH.not_ready_stop_decision(40, 40) == (True, CH.NOT_READY_STOP_REASON), "閾値で停止")
# 既存の方針（明示的制限以外の連続では既定停止しない）が維持されている
ok(CH.early_stop_decision(True, 0) == (False, None), "既存の early_stop は PAGE_NOT_READY 連続では停止しない")
ok(CH.restriction_stop_decision(CH.PAGE_NOT_READY) == (False, None), "PAGE_NOT_READY は明示的制限ではない")
ok(CH.restriction_stop_decision(CH.ACCESS_RESTRICTED) == (True, CH.ACCESS_RESTRICTED), "明示的制限は 1 回で停止（従来どおり）")

print(f"=> PASS={P} FAIL={F}")
sys.exit(1 if F else 0)
