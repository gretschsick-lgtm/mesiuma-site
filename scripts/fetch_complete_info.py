#!/usr/bin/env python3
from __future__ import annotations
"""
X (Twitter) から店舗アカウントが投稿した「コンプリート」情報を収集して
public/complete_info.json を生成する。

店舗が上げているツイートのみ対象:
  - 台番号（○○番台）が含まれる
  - コンプリート機能 発動/作動
  - おめでとうございます + コンプリート
  - 店舗の挨拶パターン

Usage:
    python scripts/fetch_complete_info.py
    python scripts/fetch_complete_info.py --headless
    python scripts/fetch_complete_info.py --date 2026-05-20
"""

import argparse
import hashlib
import json
import os
import re
import sys
import time
from datetime import date, datetime, timezone
from pathlib import Path

try:
    from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeout
    HAS_PLAYWRIGHT = True
except ImportError:
    # merge_complete_data.py など playwright 不要なインポート元でも動作するよう
    # ここでは exit しない。main() 実行時に確認する。
    HAS_PLAYWRIGHT = False
    sync_playwright = None  # type: ignore
    PlaywrightTimeout = Exception  # type: ignore

try:
    from playwright_stealth import Stealth
    HAS_STEALTH = True
except ImportError:
    HAS_STEALTH = False

try:
    import browser_cookie3
    HAS_BROWSER_COOKIE3 = True
except ImportError:
    HAS_BROWSER_COOKIE3 = False

COMPLETE_JSON      = Path(__file__).parent.parent / "public/complete_info.json"
RANKING_JSON       = Path(__file__).parent.parent / "public/complete_ranking.json"
PLAYWRIGHT_PROFILE = Path(__file__).parent / ".x_auth_profile"
SESSION_FILE       = Path(__file__).parent / ".x_session.enc"

# ---------------------------------------------------------------------------
# CC-QUALITY-2M: Quality Funnel telemetry（メタデータのみ・raw text/画像/生ハンドル非保存）
#
# 目的: 判定パイプラインの各段階で何件が accept/reject/unresolved になったかを
# 集計する。tweet本文・画像・URL・生ハンドルは一切カウンタに含めない
# （key は事前定義の stable reason code / STORE_TWEET_PATTERNS・EXCLUDE_PATTERNS
# のインデックスのみ）。
# Observation failure が collector を止めてはいけないため、書き込み側
# (write_quality_summary) のみ try/except で保護する。カウンタ自体は
# 例外を起こさない単純な dict 加算のみで構成する。
# ---------------------------------------------------------------------------
_QUALITY: dict[str, int] = {}


def _qcount(key: str, n: int = 1) -> None:
    """Quality funnel カウンタを加算する（raw content は一切受け取らない）。"""
    _QUALITY[key] = _QUALITY.get(key, 0) + n


def reset_quality_counters() -> None:
    """テスト/マルチラン用にカウンタをリセットする。"""
    _QUALITY.clear()


def get_quality_counters() -> dict[str, int]:
    """現在のカウンタのコピーを返す（呼び出し元がミューテートしても内部状態に影響しない）。"""
    return dict(_QUALITY)


def write_quality_summary(path) -> bool:
    """カウンタを JSON ファイルへ書き出す。失敗しても例外を外へ伝播しない（fail-open）。

    ファイル構造: {"counts": {...整数カウンタのみ...}, "meta": {"run_number":..., "git_sha":...}}
    meta は before/after 比較用の version identity（GITHUB_RUN_NUMBER / GITHUB_SHA を
    そのまま使う。新しい version 管理テーブルは作らない）。raw content は一切含まない。

    戻り値: 書き込み成功なら True、失敗（I/O エラー等）なら False。
    collector 本体（partial JSON 保存・Supabase 書き込み）はこの関数の
    成否に一切依存しない。
    """
    try:
        payload = {
            "counts": _QUALITY,
            "meta": {
                "run_number": os.environ.get("GITHUB_RUN_NUMBER"),
                "git_sha":    os.environ.get("GITHUB_SHA"),
            },
        }
        try:  # CC-HEALTH-1: counts とは別セクション（merge は counts のみ合算するため影響なし）
            _hs = _HEALTH.summary()
            if not _CH.assert_no_secret_material(_hs):
                payload["health"] = _hs
        except Exception:
            pass
        Path(path).write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True),
            encoding="utf-8",
        )
        return True
    except Exception as e:
        log(f"⚠️  Quality summary 書き込みエラー（collector には影響なし）: {e}")
        return False

# ---------------------------------------------------------------------------
# CC-HEALTH-1: 収集の取得状態・job 品質テレメトリ（観測のみ。収集動作は変えない）
# 判定ロジックは scripts/collection_health.py（純粋関数・外部通信なし）。
# ここでは page からシグナルを集めて渡すだけで、観測の失敗は収集を止めない。
# ---------------------------------------------------------------------------
import collection_health as _CH

_HEALTH = _CH.CollectionHealth()
_QUERY_OUTCOME: dict = {"state": None}


def _probe_search_page(page) -> dict:
    """検索画面の準備状態シグナルを集める（本文・HTML は保存しない。失敗時は空シグナル）。
    body_head は PROBE_JS が「投稿(article)を除いた画面本体」のテキストだけを返す。"""
    try:
        raw = page.evaluate(_CH.PROBE_JS)
        head = raw.pop("body_head", "") if isinstance(raw, dict) else ""
        return _CH.probe_signals_from_dom(raw if isinstance(raw, dict) else {}, head)
    except Exception:
        _HEALTH.note_observation_error("PROBE_EVALUATE_FAILED")
        return {}


def _health_now() -> str:
    """UTC 現在時刻（ISO）。main() 内のローカル import による timezone 名の遮蔽を避けるため関数化。"""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


_HEALTH_EMITTED = False


def _emit_health(path=None) -> None:
    """job の品質テレメトリをログ行・GITHUB_STEP_SUMMARY（・quality JSON）に出力する。
    出力失敗は収集に影響しない（fail-open）が、観測失敗として記録する（HEALTHY にはしない）。
    認証情報らしき語を検出した場合は出力を抑止する。全終了経路で 1 回だけ出力する。"""
    global _HEALTH_EMITTED
    try:
        summary = _HEALTH.summary()
        leaks = _CH.assert_no_secret_material(summary)
        if leaks:
            log(f"⚠️  health 出力に機密らしき語を検出したため出力を抑止: {leaks}")
            return
        _HEALTH_EMITTED = True
        log(_CH.format_log_line(summary))
        step_summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
        if step_summary_path:
            with open(step_summary_path, "a", encoding="utf-8") as f:
                f.write(_CH.format_step_summary(summary))
    except Exception as e:
        _HEALTH_EMITTED = True
        try:
            _HEALTH.note_observation_error("EMIT_FAILED")
        except Exception:
            pass
        log(f"⚠️  health 出力エラー（collector には影響なし）: {e}")


# ---------------------------------------------------------------------------
# 検索クエリ（店舗投稿に特化）
# ---------------------------------------------------------------------------
COMPLETE_QUERIES = [
    "コンプリート機能発動 番台",
    "コンプリート機能作動 番台",
    "番台 コンプリート機能発動",
    "コンプリート機能が発動",
    "コンプリート機能が作動",
    "コンプリート報告",
    "遊技台停止 番台",
    "番台 コンプリート達成",
    "コンプリート達成 番台 スロット",
    "コンプリート おめでとうございます 番台",
    "コンプリート達成おめでとう 番台",
    "#コンプリート機能発動",
    "#コンプリート達成 スロット",
    "#コンプリート機能発動 filter:media",
    "#スマスロ コンプリート 番台",
    "#パチスロ コンプリート 番台",
    "スマスロ コンプリート機能 発動",
    "スマスロ コンプリート おめでとうございます",
    "スマスロ コンプリート 達成 番台",
    "コンプリート機能発動 スマスロ filter:media",
    "東京喰種 コンプリート 番台",
    "からくりサーカス コンプリート 番台",
    "モンキーターン コンプリート 番台",
    "カバネリ コンプリート 番台",
    "ヴァルヴレイヴ コンプリート 番台",
    "北斗転生 コンプリート 番台",
    "北斗 コンプリート機能発動",
    "炎炎ノ消防隊 コンプリート 番台",
    "ミリオンゴッド コンプリート 番台",
    "バイオハザード コンプリート 番台",
    "キン肉マン コンプリート 番台",
    "ブルーロック コンプリート 番台",
    "牙狼 コンプリート 番台",
    "攻殻機動隊 コンプリート 番台",
    "チバリヨ コンプリート 番台",
    "吉宗 コンプリート 番台",
    "沖ドキ コンプリート 番台",
    "ゴジラ コンプリート 番台",
    "シャーマンキング コンプリート 番台",
    "スマスロ バイオハザードRE:3 コンプリート",
    "Lパチスロ コンプリート 番台",
    "コンプリートのご報告",
    "コンプリートしました 番台",
    "ゴッドイーター コンプリート 番台",
    "かぐや様 コンプリート 番台",
    "アズールレーン コンプリート 番台",
    "戦国乙女 コンプリート 番台",
    "鬼武者 コンプリート 番台",
    "賭ケグルイ コンプリート 番台",
    "ダイナム コンプリート 番台",
    "ダイナム コンプリート機能",
    "#ダイナム コンプリート 番台",
    "ダイナム コンプリート おめでとうございます",
    "マルハン コンプリート 番台",
    "マルハン コンプリート機能発動",
    "キコーナ コンプリート 番台",
    "楽園 コンプリート 番台",
    "ガーデン コンプリート 番台",
    "メガガイア コンプリート 番台",
    "キャッスル コンプリート 番台",
    "コンコルド コンプリート 番台",
    "ZENT コンプリート 番台",
    "メッセ コンプリート 番台",
    "ガイア コンプリート 番台",
    "ミリオン コンプリート 番台",
    "エスパス コンプリート 番台",
    "ワンダーランド コンプリート 番台",
    "ビックマーチ コンプリート 番台",
    "パラッツォ コンプリート 番台",
    "クリエ コンプリート 番台",
    "ジャパン コンプリート 番台",
    "ニューアルファ コンプリート 番台",
    "コンプリート機能発動 filter:media",
    "コンプリート達成 番台 filter:media",
    "コンプリート おめでとうございます filter:media",
    "コンプリート機能 発動 おめでとう",
    "本日 コンプリート機能 発動",
    "コンプリート 速報 番台",
    "当店 コンプリート機能 発動",
    "コンプリート達成 スマスロ",
    "コンプリート機能 おめでとうございます",
    "#完走 番台",
    "コンプ達成 番台",
    "コンプ おめでとうございます 番台",
    "18000枚 番台",
    "ヴヴヴ2 コンプリート 番台",
    "e女神のカフェテラス コンプリート 番台",
    "東京喰種W コンプリート 番台",
    "牙狼12黄金騎士極限 コンプリート 番台",
    "スマスロ ミリオンゴッド コンプリート 番台",
    "リコリス・リコイル コンプリート 番台",
    "L革命機ヴァルヴレイヴ コンプリート 番台",
    "ひきこまり コンプリート 番台",
    "ビッグドリーム コンプリート 番台",
    "ゾンビランドサガ コンプリート 番台",
    "タクトオーパス コンプリート 番台",
    "鉄拳 コンプリート 番台",
    "超電磁砲 コンプリート 番台",
    "一騎当千 コンプリート 番台",
    "番長 コンプリート 番台",
    "エヴァ コンプリート 番台",
    "エヴァンゲリオン コンプリート 番台",
    "L革命機ヴァルヴレイヴ2 コンプリート 番台",
    "スマスロ北斗の拳転生の章2 コンプリート 番台",
    "e牙狼12黄金騎士極限 コンプリート 番台",
    "Lミリオンゴッド神々の軌跡 コンプリート 番台",
    "e牙狼12 コンプリート 番台",
    "L東京喰種 コンプリート 番台",
    "eフィーバーキン肉マン コンプリート 番台",
    "L炎炎ノ消防隊2 コンプリート 番台",
    "Lチバリヨ2ZB コンプリート 番台",
    "スマスロ攻殻機動隊 コンプリート 番台",
    "Lかぐや様は告らせたい コンプリート 番台",
    "eバイオハザード6 コンプリート 番台",
    "e東京喰種 コンプリート 番台",
    "eカケグルイ コンプリート 番台",
    "L甲鉄城のカバネリ海門決戦 コンプリート 番台",
    "スマスロ北斗の拳 コンプリート 番台",
    "Lからくりサーカス コンプリート 番台",
    "eリコリス・リコイル コンプリート 番台",
    "L真打吉宗 コンプリート 番台",
    "e新世紀エヴァンゲリオン コンプリート 番台",
    "eひきこまり吸血姫の悶々 コンプリート 番台",
    "いざ！番長 コンプリート 番台",
    "スマスロ モンスターハンターライズ コンプリート 番台",
    "スロット ゾンビランドサガ コンプリート 番台",
    "Lシャーマンキング コンプリート 番台",
    "Lビッグドリーム コンプリート 番台",
    "チバリヨ2 コンプリート 番台",
    "女神のカフェテラス コンプリート 番台",
    "スマスロ ミリオンゴッド-神々の軌跡- コンプリート 番台",
    "Lモンキーターン コンプリート 番台",
    "L戦国乙女4 コンプリート 番台",
    "L革命機ヴァルヴレイヴ2 コンプリート機能発動",
    "スマスロ北斗の拳転生の章2 コンプリート機能発動",
    "e牙狼12黄金騎士極限 コンプリート機能発動",
    "e牙狼12 コンプリート機能発動",
    "eフィーバーキン肉マン コンプリート機能発動",
    "L炎炎ノ消防隊2 コンプリート機能発動",
    "eバイオハザード6 コンプリート機能発動",
    "e東京喰種 コンプリート機能発動",
    "フェイス コンプリート 番台",
    "メガフェイス コンプリート 番台",
    "キクヤ コンプリート 番台",
    "Dステーション コンプリート 番台",
    "テキサス コンプリート 番台",
    "キング観光 コンプリート 番台",
    "SPACE コンプリート 番台",
    "ニラク コンプリート 番台",
    "スタジアム コンプリート 番台",
    "やすだ コンプリート 番台",
    "123 コンプリート 番台",
    "マルハン コンプリート おめでとうございます",
    "キコーナ コンプリート機能発動",
    "ワンダーランド コンプリート機能発動",
    "キャッスル コンプリート機能発動",
    "ダイナム コンプリート 達成",
    "アビバ コンプリート 番台",
    "テキサス コンプリート機能発動",
    "フェイス コンプリート おめでとうございます",
    "メガフェイス コンプリート おめでとうございます",
    "革命機ヴァルヴレイヴ2 コンプリート 番台",
    "ヴァルヴレイヴ2 コンプリート 番台",
    "北斗の拳転生 コンプリート 番台",
    "牙狼12黄金騎士 コンプリート 番台",
    "ミリオンゴッド神々の軌跡 コンプリート 番台",
    "Lミリオンゴッド コンプリート 番台",
    "フィーバーキン肉マン コンプリート 番台",
    "eキン肉マン コンプリート 番台",
    "チバリヨ2ZB コンプリート 番台",
    "Lチバリヨ2 コンプリート 番台",
    "スマスロ攻殻 コンプリート 番台",
    "かぐや様は告らせたい コンプリート 番台",
    "カケグルイ コンプリート 番台",
    "L沖ドキDUO コンプリート 番台",
    "沖ドキDUO アンコール コンプリート 番台",
    "甲鉄城のカバネリ コンプリート 番台",
    "真打吉宗 コンプリート 番台",
    "ひきこまり吸血姫 コンプリート 番台",
    "本日 コンプリート おめでとうございます",
    "コンプリート達成 おめでとうございます filter:media",
    "コンプリート機能発動 おめでとう filter:media",
    "#コンプリート機能 番台",
    "コンプリート機能 発動 番台",
    "スマスロ コンプリート 機能発動",
    "#スマスロ コンプリート機能発動",
    "コンプリート おめでとう 番台",
    "コンプリート達成 filter:media 番台",
    "パチスロ コンプリート機能発動 番台",
    "17000枚 番台",
    "G松原 コンプリート 番台",
    "楽園池袋 コンプリート 番台",
    "キャッスル春日井 コンプリート 番台",
    "マルハン仙台 コンプリート 番台",
    "L革命機ヴァルヴレイヴ コンプリート 発動",
    "L革命機ヴァルヴレイヴ2 コンプリート達成",
    "スマスロ北斗の拳転生の章2 コンプリート達成",
    "e牙狼12黄金騎士極限 コンプリート達成",
    "e牙狼12 コンプリート達成",
    "L東京喰種 コンプリート達成",
    "eフィーバーキン肉マン コンプリート達成",
    "L炎炎ノ消防隊2 コンプリート達成",
    "Lチバリヨ2ZB コンプリート達成",
    "スマスロ攻殻機動隊 コンプリート達成",
    "#牙狼 コンプリート 番台",
    "#ヴァルヴレイヴ コンプリート",
    "#北斗転生 コンプリート",
    "#炎炎 コンプリート 番台",
    "#ミリオンゴッド コンプリート",
    "21SEIKI コンプリート 番台",
    "ニラク コンプリート機能発動",
    "スタジアム コンプリート機能発動",
    "アビバ コンプリート機能発動",
    "ユーコーラッキー コンプリート機能発動",
    "ZENT コンプリート機能発動",
    "ビックマーチ コンプリート機能発動",
    "コンコルド コンプリート機能発動",
    "テキサス コンプリート おめでとうございます",
    "キング観光 コンプリート おめでとうございます",
    "楽園 コンプリート 達成 番台",
    "ガーデン コンプリート 達成 番台",
    "コンプリート機能 達成 番台",
    "パチスロ コンプリート おめでとうございます 番台",
    "スマスロ コンプリート おめでとう",
    "コンプリート機能 発動 おめでとうございます 番台",
    "L革命機 コンプリート 番台",
    "コンプリート 達成 おめでとうございます スロット"
]

# ---------------------------------------------------------------------------
# 店舗ツイート判定: これらのいずれかを含む = 店舗の投稿
# ---------------------------------------------------------------------------
STORE_TWEET_PATTERNS = [
    re.compile(r'\d{2,4}番台'),                               # 台番号（最強シグナル）
    re.compile(r'コンプリート機能(?:が|を)?(?:発動|作動)'),   # 機能発動/作動（「機能」あり）
    re.compile(r'コンプリート(?:が|を)?(?:発動|作動)'),       # 機能発動/作動（「機能」なし）
    re.compile(r'コンプリート(?:達成)?おめでとうございます'),  # 店舗の祝福メッセージ
    re.compile(r'おめでとうございます.{0,60}コンプリート', re.DOTALL),
    re.compile(r'コンプリート.{0,60}おめでとう', re.DOTALL),  # おめでとうまでの範囲拡大
    re.compile(r'こんばんは.{0,20}(?:店|ホール)', re.DOTALL), # 店舗の挨拶
    re.compile(r'こんにちは.{0,20}(?:店|ホール)', re.DOTALL),
    re.compile(r'お知らせ.{0,30}コンプリート', re.DOTALL),    # お知らせ投稿
    re.compile(r'本日.*コンプリート', re.DOTALL),              # 本日+コンプリート（機能なし対応）
    re.compile(r'該当台は明日から'),                           # DMM公式フレーズ
    re.compile(r'明日朝.*ご遊技'),                             # 店舗の翌日案内
    re.compile(r'#コンプリート機能発動'),                      # ハッシュタグ
    re.compile(r'#コンプリート達成'),
    re.compile(r'全台コンプリート'),                           # 全台コンプリート
    re.compile(r'同時コンプリート'),                           # 同時コンプリート
    re.compile(r'ご来店.*コンプリート|コンプリート.*ご来店', re.DOTALL),
    re.compile(r'コンプリート.{0,80}(?:店|ホール|パーラー)', re.DOTALL),
    re.compile(r'(?:店|ホール|パーラー).{0,80}コンプリート', re.DOTALL),
    re.compile(r'コンプリート達成.*本日|本日.*コンプリート達成', re.DOTALL),
    re.compile(r'(?:当店|弊店|当ホール|自店).{0,50}コンプリート', re.DOTALL),
    re.compile(r'コンプリート.{0,50}(?:当店|弊店|当ホール|自店)', re.DOTALL),
    re.compile(r'低貸.*コンプリート|コンプリート.*低貸', re.DOTALL),
    re.compile(r'2台(?:同時)?.*コンプリート|コンプリート.*2台(?:同時)?', re.DOTALL),
]

# ---------------------------------------------------------------------------
# 除外パターン（個人プレイヤーの投稿）
# ---------------------------------------------------------------------------
EXCLUDE_PATTERNS = [
    re.compile(r'youtube\.com', re.IGNORECASE),
    re.compile(r'生配信|ライブ配信'),
    re.compile(r'ブログ'),
    re.compile(r'ミッションコンプリート'),
    re.compile(r'ガチャ.*コンプ|コンプ.*ガチャ'),
    re.compile(r'コンプリート率が基準値'),
    re.compile(r'コレクション.*コンプ'),
    # ── パチンコ・パチスロ以外のコンプリートを除外 ──────────────────────
    re.compile(r'オリパ.*コンプ|コンプ.*オリパ'),             # TCGオリパ完売
    re.compile(r'トレカ|カードゲーム|TCG'),                   # トレカ店
    re.compile(r'金箱報酬|金箱.*コンプ'),                     # モバイルゲーム系
    re.compile(r'コンプリートまであと\d'),                     # 個人「あと○枚」未達成
    re.compile(r'アーカイブで視聴|配信.*コンプリートおめ'),     # VTuber視聴者コメント
    re.compile(r'プレイヤーLv|ランクアップ|レベルアップ.*コンプ'), # ソシャゲ/ゲーム系
    re.compile(r'フィギュア.*コンプ|コンプ.*フィギュア'),       # フィギュアコレクション
    re.compile(r'スタンプ.*コンプ|コンプ.*スタンプ'),           # スタンプカード
    re.compile(r'読了|クリア.*コンプリート'),                  # 読書・ゲームクリア
    # ── 追加: 明らかにパチンコ・スロット無関係 ───────────────────────────
    re.compile(r'ポケモン|モンスターボール|ポケカ'),            # ポケモン系
    re.compile(r'アイドル.*コンプ|コンプ.*アイドル'),           # アイドルコレクション
    re.compile(r'麻雀.*コンプ|コンプ.*麻雀'),                  # 麻雀
    re.compile(r'メダルゲーム(?!.*パチ)'),                     # メダルゲーム（パチ関係なし）
    re.compile(r'クレーンゲーム|UFOキャッチャー'),              # クレーンゲーム
    re.compile(r'ダーツ.*コンプ|ビリヤード.*コンプ'),           # ダーツ等
    re.compile(r'カプセル.*コンプ|ガチャポン.*コンプ'),         # カプセルトイ
    re.compile(r'(?:^|\s)RT\s'),                               # RTで始まるリツイートっぽい投稿
    # ── 個人の不満・皮肉投稿を除外 ───────────────────────────────────────────
    re.compile(r'逆コンプリート'),                                      # 「逆コンプリート達成」= 個人の負け自虐投稿
    # ── コンプリート未達成を除外 ────────────────────────────────────────────
    re.compile(r'コンプリートならず|コンプリートできず|コンプリートしなかった|惜しくもコンプ'),
    re.compile(r'あと一歩.*コンプリート|コンプリート.*あと一歩'),
    re.compile(r'コンプリートまで惜しかった|惜しかったですね.{0,10}コンプ|コンプリートは惜しくも'),
    re.compile(r'コンプリートまで あと|コンプリートまであと少し|あと少しでコンプリート|コンプリートまで少し'),
    # ── 過去日まとめ・ランキング紹介投稿を除外 ─────────────────────────────
    re.compile(r'\d+万発.*まとめ|\d+/\d+[|｜].*まとめ'),      # 「05/07｜5万発まとめ」等
    re.compile(r'\d+月\d+日.*出玉ランキング|出玉ランキング.*\d+位'), # 出玉ランキングまとめ
    re.compile(r'ランキングをご紹介|週目までのランキング|今週のコンプリートランキング'),  # 週次まとめ紹介
]

# ---------------------------------------------------------------------------
# 機種名抽出パターン（優先度順）
# ---------------------------------------------------------------------------
MACHINE_PATTERNS = [
    # 【機種名】コンプリート 形式（括弧内）
    re.compile(r'[『「【]([^』」】]{3,30})[』」】](?:にて|で|の)?(?:コンプリート|コンプ)'),
    # ASCII角括弧 [L機種名] / [e機種名] の全文抽出（L鋼鉄城のカバネリ 海門決戦 等）
    re.compile(r'\[([LＬeｅ][^\]\n]{4,35})\]'),
    # スマスロ【機種名】 形式（括弧付き）
    re.compile(r'(?:スマスロ|Lパチスロ|パチスロ|スマパチ)\s*[【「]([^】」]{3,25})[】」]'),
    # スマスロ 機種名 形式（スマパチはpreprocessで e prefix変換済み — ここには含めない）
    # 「の」をlookaheadから除外: 「北斗の拳転生の章2」で「の」に引っかかる誤り防止
    re.compile(r'(?:スマスロ|Lパチスロ|パチスロ)\s*[　]?([^\s　\n#「」【】、。]{3,25}?)(?=\s*(?:にて|で|が|コンプ|達成|機能|\n|$|\d+番台))'),
    # L北斗の拳転生（汎用Lパターンは「の」で早期停止するため先に専用パターンを置く）
    re.compile(r'([LＬ]北斗の拳[　\s]*転生(?:の章[２2Ⅱ]?)?)'),
    # L機種名（半角・全角両対応 — プレフィックス込みでキャプチャ）
    # 「の」をlookaheadから除外: 「L甲鉄城のカバネリ」で「の」に引っかかる誤り防止
    re.compile(r'([LＬ][^\s　\n#「」【】、。]{2,19}?)(?=\s*(?:にて|で|が|コンプ|達成|機能|\n|$|\d+番台|』|」|】))'),
    # e機種名 バージョン番号 にて形式（スマパチ→e変換後の eカケグルイ 219ver にて等）
    re.compile(r'([eｅ][^\s　\n#「」【】、。（(』]{2,15})\s+\d{2,5}[Vvｖ][Ee][Rr]?\S{0,5}(?=\s*(?:にて|で|コンプ|達成|機能))'),
    # e機種名（プレフィックス込み — 『e機種名』・【e機種名】・e機種名\s全形式対応）
    # 「の」をlookaheadから除外（e機種の場合はeプレフィックスで型が確定するため不要）
    re.compile(r'([eｅ][^\s　\n#「」【】、。（(』]{2,19}?)(?=\s*(?:にて|で|が|コンプ|達成|機能|\n|$|（|\d+番台|』|」|】))'),
    # e機種名 バージョン番号 番台 形式（例: eカケグルイ 7500ver 219番台）
    re.compile(r'([eｅ][^\s　\n#「」【】、。（(』]{2,20})\s+\S{2,10}\s+(?=\d{2,4}番台)'),
    # e機種名　バージョン がコンプリート形式（全角スペース区切り: eカケグルイ　7500ver がコンプリート）
    re.compile(r'([eｅ][^\s　\n#「」【】、。（(』]{2,20})[　\s]\S{2,15}[　\s]が(?:コンプリート|コンプ|達成)'),
    # e機種名（スペースあり、スペース込みで取れない場合の補完）
    re.compile(r'[eｅ]\s+([^\s　\n#「」【】、。（(』]{3,25}?)(?=\s*(?:にて|で|の|が|コンプ|達成|機能|\n|$|（|\d+番台))'),
    re.compile(r'\d{2,4}番台\s*(?:の\s*)?[^\s\n]{0,3}?([^\s\n#]{3,25}?)(?=\s*(?:にて|で|が|コンプ|\n))'),
    re.compile(r'(北斗[^\s　\n#「」【】、。！!]{1,15})'),
    re.compile(r'(バジリスク[^\s　\n#「」【】、。！!]{0,15})'),
    re.compile(r'(ミリオンゴッド[^\s　\n#「」【】、。！!]{0,15})'),
    re.compile(r'(東京喰種[^\s　\n#「」【】、。！!]{0,10})'),
    re.compile(r'(ヴァルヴレイヴ[^\s　\n#「」【】、。！!]{0,10})'),
    re.compile(r'(炎炎ノ消防隊[^\s　\n#「」【】、。！!]{0,10})'),
    re.compile(r'(攻殻機動隊[^\s　\n#「」【】、。！!]{0,10})'),
    re.compile(r'(甲鉄城のカバネリ海門決戦)'),   # フルネーム先行マッチ
    re.compile(r'(カバネリ海門決戦)'),
    re.compile(r'(カバネリ[^\s　\n#「」【】、。！!]{0,10})'),
    re.compile(r'([LＬ]?モンキーターン[^\s　\n#「」【】、。！!]{0,5})'),
    re.compile(r'(モンスターハンター[^\s　\n#「」【】、。！!]{0,15})'),
    re.compile(r'(リコリス[^\s　\n#「」【】、。！!]{0,15})'),
    re.compile(r'(ゾンビランドサガ[^\s　\n#「」【】、。！!]{0,10})'),
    re.compile(r'(ジャグラー[^\s　\n#「」【】、。！!]{0,10})'),
    re.compile(r'(牙狼[^\s　\n#「」【】、。！!]{0,15})'),
    re.compile(r'(チバリヨ[^\s　\n#「」【】、。！!]{0,10})'),
    re.compile(r'(真打吉宗[^\s　\n#「」【】、。！!]{0,5})'),  # 真打吉宗（より長いパターンを先に）
    re.compile(r'(吉宗[^\s　\n#「」【】、。！!]{0,10})'),
    re.compile(r'(鉄拳[^\s　\n#「」【】、。！!]{0,10})'),
    re.compile(r'(からくりサーカス[^\s　\n#「」【】、。！!]{0,10})'),
]

# ── CC-QUALITY-3E3: MACHINE_PATTERNS の安定semantic ID（metadata-only telemetry用）───
# MACHINE_PATTERNS と同じ順序・同じ件数で対応させる。順序を変えたり要素を追加/削除する
# 場合は必ずこちらも同時に更新すること（test_quality_funnel.py が件数一致をassertする）。
MACHINE_PATTERN_SLUGS = [
    "bracket_before_complete",   # 0
    "ascii_bracket_le",          # 1
    "smasuro_bracket",           # 2
    "smasuro_generic",           # 3
    "hokuto_tensei_special",     # 4
    "l_generic",                 # 5  ← CC-QUALITY-3D/3Eで根本原因として特定
    "e_ver_form",                # 6
    "e_generic",                 # 7  ← CC-QUALITY-3D/3Eで根本原因として特定
    "e_bandai_form",             # 8
    "e_ga_complete_form",        # 9
    "e_space_fallback",          # 10
    "bandai_follow",             # 11
    "hokuto_anchor",             # 12
    "basilisk_anchor",           # 13
    "milliongod_anchor",         # 14
    "tokyoghoul_anchor",         # 15
    "valvrave_anchor",           # 16
    "enen_anchor",               # 17
    "koukaku_anchor",            # 18
    "kabaneri_full_anchor",      # 19
    "kabaneri_kaimon_anchor",    # 20
    "kabaneri_anchor",           # 21
    "monkeyturn_anchor",         # 22
    "monhan_anchor",             # 23
    "lycoris_anchor",            # 24
    "zombieland_anchor",         # 25
    "juggler_anchor",            # 26
    "garo_anchor",               # 27
    "chibariyo_anchor",          # 28
    "shinuchi_yoshimune_anchor", # 29
    "yoshimune_anchor",          # 30
    "tekken_anchor",             # 31
    "karakuri_anchor",           # 32
]

_L_GENERIC_PATTERN_IDX = MACHINE_PATTERN_SLUGS.index("l_generic")
_E_GENERIC_PATTERN_IDX = MACHINE_PATTERN_SLUGS.index("e_generic")
# シリーズ名アンカー群 = hokuto_anchor(12) 〜 karakuri_anchor(32) の連続区間
_SERIES_ANCHOR_INDICES = frozenset(
    range(MACHINE_PATTERN_SLUGS.index("hokuto_anchor"),
          MACHINE_PATTERN_SLUGS.index("karakuri_anchor") + 1)
)

# CC-QUALITY-2M系と同じ思想: raw candidate文字列は一切保存せず、bucket名+整数のみ
# quality funnelへ加算する。境界文字集合はCC-QUALITY-3Eのproduction simulationで
# regression=0を確認済みのものと同一（machines_master 371件・machines_aliases 144件）。
_ASCII_RUN_RE = re.compile(r'^[a-zA-Z0-9]+')
_SERIES_BRACKET_RE = re.compile(r'[（(][^）)]*[）)]')
_SERIES_PARTICLE_RE = re.compile(r'(は|も|が|で|に|を|へ|と|から|まで|より|なら|です|な|ね|よ|わ|ぞ)')


def _ascii_run_after_prefix(name: str) -> int:
    """L/eプレフィックス直後から連続する[a-zA-Z0-9]の長さを返す（先頭1文字=prefixは除く）。"""
    if not name or len(name) < 2:
        return 0
    m = _ASCII_RUN_RE.match(name[1:])
    return len(m.group()) if m else 0


def _series_particle_boundary_present(trailing: str) -> bool:
    """シリーズ名アンカー直後のtrailing capture内に、括弧外の会話的助詞境界が
    存在するかを返す（CC-QUALITY-3Eで括弧内除外の安全性をproduction確認済み）。"""
    if not trailing:
        return False
    masked = _SERIES_BRACKET_RE.sub(lambda mm: "#" * len(mm.group()), trailing)
    return bool(_SERIES_PARTICLE_RE.search(masked))


# シリーズ名アンカーの素の文字列（MACHINE_PATTERNS[12..32]の各正規表現が
# アンカーとして使っている literal と1対1対応）。trailing部分の切り出しにのみ使う。
_SERIES_ANCHOR_TEXT: dict[int, str] = {
    12: "北斗", 13: "バジリスク", 14: "ミリオンゴッド", 15: "東京喰種",
    16: "ヴァルヴレイヴ", 17: "炎炎ノ消防隊", 18: "攻殻機動隊",
    19: "甲鉄城のカバネリ海門決戦",  # 固定全文一致（trailingは常に空）
    20: "カバネリ海門決戦",          # 固定全文一致（trailingは常に空）
    21: "カバネリ", 22: "モンキーターン", 23: "モンスターハンター",
    24: "リコリス", 25: "ゾンビランドサガ", 26: "ジャグラー", 27: "牙狼",
    28: "チバリヨ", 29: "真打吉宗", 30: "吉宗", 31: "鉄拳", 32: "からくりサーカス",
}


def _classify_pattern_bucket(pattern_idx: int, name: str) -> dict | None:
    """pattern_idxとcapture結果からmetadata bucketを1つ計算する（raw文字列は返さない）。"""
    if pattern_idx == _L_GENERIC_PATTERN_IDX:
        run = _ascii_run_after_prefix(name)
        return {"kind": "l_generic", "bucket": "0_1" if run < 2 else "2plus"}
    if pattern_idx == _E_GENERIC_PATTERN_IDX:
        run = _ascii_run_after_prefix(name)
        bucket = "0_2" if run <= 2 else ("3_5" if run <= 5 else "6plus")
        # CC-QUALITY-3E5: 既存run bucketとは別に、candidate本体のunderscore有無だけを
        # 追加のfixed shape分類として記録する（raw candidateそのものは保持しない）。
        # ene_kyobashi のようなhandle-likeノイズはunderscoreでASCII runが切れるため
        # 0_2 bucketへ入るが、run bucketだけでは正規のe-prefix機種と区別できない。
        shape = "underscore" if "_" in name else "no_underscore"
        return {"kind": "e_generic", "bucket": bucket, "shape": shape}
    if pattern_idx in _SERIES_ANCHOR_INDICES:
        anchor = _SERIES_ANCHOR_TEXT.get(pattern_idx, "")
        idx = name.find(anchor) if anchor else -1
        trailing = name[idx + len(anchor):] if idx != -1 else ""
        boundary = _series_particle_boundary_present(trailing)
        slug = MACHINE_PATTERN_SLUGS[pattern_idx]
        return {"kind": "series", "slug": slug, "boundary": boundary}
    return None


# ── CC-QUALITY-3H: valvrave_anchor限定のresolver fallback（T3-C） ────────────
_VALVRAVE_ANCHOR_IDX = MACHINE_PATTERN_SLUGS.index("valvrave_anchor")


def _series_truncate_candidate(pattern_idx: int, name: str) -> str | None:
    """PRESENT boundary検出済みのseries anchor candidateについて、助詞境界の
    直前までtruncateした候補文字列を返す（`_classify_pattern_bucket()`の
    boundary検出と同一ロジックの再計算・raw_machine自体は書き換えない）。
    anchor不一致/boundary非検出/truncate結果が元と同一ならNoneを返す。
    """
    anchor = _SERIES_ANCHOR_TEXT.get(pattern_idx, "")
    if not anchor:
        return None
    idx = name.find(anchor)
    if idx == -1:
        return None
    trailing = name[idx + len(anchor):]
    masked = _SERIES_BRACKET_RE.sub(lambda mm: "#" * len(mm.group()), trailing)
    m = _SERIES_PARTICLE_RE.search(masked)
    if not m:
        return None
    truncated = name[:idx + len(anchor) + m.start()]
    return truncated if truncated != name else None


def _derive_valvrave_t3_fallback(meta: dict | None, raw_machine: str) -> str | None:
    """CC-QUALITY-3H: valvrave_anchor限定のresolver fallback候補を返す。

    3G3のREAD-ONLY監査で実DB(master/alias)全件回帰0件・A→B誤解決0件を確認した
    唯一のanchor（valvrave_anchor）にのみ適用する。以下をすべて満たす場合のみ
    truncated候補を返し、それ以外はNone（呼び出し側はfail-open、resolver.resolve()を
    再度呼ばない）:
      1. meta（CC-QUALITY-3E3のbucket分類）がkind="series"かつslug="valvrave_anchor"
      2. meta["boundary"]がTrue（PRESENT boundary検出済み）
      3. truncate結果が元のraw_machineと異なる
      4. truncate結果にextract_identity_tokens()で識別トークン（数字等）が1つ以上残る
         （3G3で確認した安全条件: 数字なしのbare truncateはambiguity guardの対象のまま
         残すべきで、fallbackを試みても無意味かつ不要な2回目resolve呼び出しになる）
    raw_machine自体・truncated候補自体はどこにも永続化しない（呼び出し元の一時計算のみ）。
    """
    if not meta or meta.get("kind") != "series":
        return None
    if meta.get("slug") != "valvrave_anchor":
        return None
    if not meta.get("boundary"):
        return None
    truncated = _series_truncate_candidate(_VALVRAVE_ANCHOR_IDX, raw_machine)
    if not truncated:
        return None
    from machine_resolver import extract_identity_tokens
    if not extract_identity_tokens(truncated):
        return None
    return truncated


def _resolve_machine_with_t3(resolver, raw_machine: str, meta: dict | None):
    """CC-QUALITY-3K: 機種解決の唯一の正規経路（original → valvrave限定T3 fallback）。

    save_partial()（partialのkeep/drop/unknown判断）とsupabase_write_complete()の
    両方がこの関数を使う。3Jで、T3がsupabase_write_complete()内にしか無かったため、
    save_partial()が先にoriginalだけで未解決と判断し（save_unknown＋partial除外）、
    T3の回収結果がpartial→merge→complete_info.json→ランキングに届かないことを確認した。

    - originalが解決すればそれを返す（T3は評価しない）。
    - 未解決なら_derive_valvrave_t3_fallback()（3Hの適格条件G0〜G5は無変更）で
      truncated候補を導出し、適格なら2回目のresolveを1回だけ行う。
    - 同一entryでT3を二重に試行しないよう、試行済みは meta["t3_attempted"] に
      boolで記録する（メモリ上のみ。metaは3E3Aのcleanupでentryと同時に破棄され、
      JSON/Supabaseには出ない。truncated候補文字列は一切保持しない）。
    - DB書き込み（save_unknown）は一切行わない。呼び出し側がoriginal raw候補で行う。
    戻り値: resolve結果dict または None。
    """
    resolved = resolver.resolve(raw_machine)
    if resolved is not None:
        return resolved
    if meta is not None and meta.get("t3_attempted"):
        return None
    t3_candidate = _derive_valvrave_t3_fallback(meta, raw_machine)
    if not t3_candidate:
        return None
    meta["t3_attempted"] = True
    _qcount("T3_VALVRAVE_ATTEMPTED")
    resolved = resolver.resolve(t3_candidate)
    _qcount("T3_VALVRAVE_RESOLVED" if resolved else "T3_VALVRAVE_UNRESOLVED")
    return resolved


# 直近1回の extract_machine()/extract_machines() 呼び出しで、返却されたcandidate
# （1件 or 複数件、返却順と一致）ごとのbucket metadataを保持する使い捨てscratch。
# raw candidate文字列そのものは保持しない（bucket dictのみ）。
_LAST_EXTRACT_META: list[dict | None] = []

# id(entry dict) -> bucket metadata。parse_tweet()がentry構築時に登録し、
# supabase_write_complete()がresolver結果確定後に取り出して消費（pop）する。
# 同一プロセス内（fetch_complete_info.py 単体実行）でのみ有効な一時対応表。
_MACHINE_EXTRACTION_META: dict[int, dict] = {}


def _record_extraction_telemetry(meta: dict | None, resolved: bool) -> None:
    """CC-QUALITY-3E3: pattern bucket × resolver結果をQuality Funnelへ加算する。
    metaがNone（対象外pattern）の場合は何もしない。raw candidateは一切受け取らない。"""
    if not meta:
        return
    suffix = "RESOLVED" if resolved else "UNRESOLVED"
    kind = meta.get("kind")
    if kind == "l_generic":
        _qcount(f"EXTRACT_L_GENERIC_RUN_{meta['bucket'].upper()}_{suffix}")
    elif kind == "e_generic":
        _qcount(f"EXTRACT_E_GENERIC_RUN_{meta['bucket'].upper()}_{suffix}")
        # CC-QUALITY-3E5: handle-shape observability（fixed 2値enumのみ、raw文字列なし）
        _qcount(f"EXTRACT_E_GENERIC_SHAPE_{meta['shape'].upper()}_{suffix}")
    elif kind == "series":
        boundary = "PRESENT" if meta.get("boundary") else "NONE"
        _qcount(f"EXTRACT_SERIES_{meta['slug'].upper()}_BOUNDARY_{boundary}_{suffix}")


def _dedupe_entries_with_telemetry_cleanup(all_new: list[dict]) -> list[dict]:
    """entry["id"]基準の重複除去（判定・順序は既存仕様のまま不変）。

    CC-QUALITY-3E3A: dedupでdropされたentry（戻り値に残らなかったもの）は、この後
    resolve_store_ids()/supabase_write_complete() のいずれにも渡らないため、
    parse_tweet() が登録したtelemetry metadata（_MACHINE_EXTRACTION_META）が
    popされないまま残留する。dedupの結果・順序には一切手を入れず、除外された
    側だけをobject identityで特定してcleanupする。
    """
    seen: set[str] = set()
    deduped = [e for e in all_new if not (e["id"] in seen or seen.add(e["id"]))]  # type: ignore
    kept_ids = {id(e) for e in deduped}
    for e in all_new:
        if id(e) not in kept_ids:
            _MACHINE_EXTRACTION_META.pop(id(e), None)
    return deduped


# ---------------------------------------------------------------------------
# 店舗名抽出パターン
# ---------------------------------------------------------------------------
STORE_PATTERNS = [
    # 挨拶パターン
    re.compile(r'こんばんは\s*([^\s　\n「」、。！!]{2,20}(?:店|ホール))(?:です|でございます)'),
    re.compile(r'こんにちは\s*([^\s　\n「」、。！!]{2,20}(?:店|ホール))(?:です|でございます)'),
    # 「この後も #店名 で」「#店名 です」形式（店/ホール不要）
    re.compile(r'(?:この後も|当店|当ホール)\s*#([^\s　\n#「」【】、。！!]{2,20})\s*(?:で|です)'),
    re.compile(r'(?:ぜひ|是非)\s*#([^\s　\n#「」【】、。！!]{2,20})\s*(?:へ|に|で)'),
    # ハッシュタグ: 大手チェーン名（店/ホールなし）
    re.compile(r'#((?:キャッスル|ガーデン|マルハン|キコーナ|ダイナム|アミューズ|コンコルド|ワンダーランド|ビックマーチ|ミリオン|楽園|Dステーション|メッセ|クリエ|グランド|ゴールド|スクェア|フェイス|ニューアルファ|ジャパン|コスモ|エスパス|スーパーUSA|ライラック|ガイア|フラミンゴ|ZENT|ゼント)[^\s　\n#「」【】、。！!]{0,15})'),
    # ハッシュタグ: 店/ホール付き
    re.compile(r'#([^\s　\n#「」【】、。！!]{2,20}(?:店|ホール|パーラー))'),
    # 大手チェーン名をテキスト内で直接マッチ
    re.compile(r'(マルハン[^\s　、。！!\n]{0,15}(?:店|ホール)?)'),
    re.compile(r'(キコーナ[^\s　、。！!\n]{0,15}(?:店|ホール)?)'),
    re.compile(r'(楽園[^\s　、。！!\n]{0,15}(?:店|ホール))'),
    re.compile(r'(ダイナム[^\s　、。！!\n]{0,25}(?:店|ホール|南口|北口|東口|西口)?)'),
    re.compile(r'(キャッスル[^\s　、。！!\n]{0,15}(?:店|ホール)?)'),
    re.compile(r'(アミューズ[^\s　、。！!\n]{0,15}(?:店|ホール)?)'),
    re.compile(r'(Ｄステーション|Dステーション[^\s　、。！!\n]{0,15}(?:店|ホール)?)'),
    re.compile(r'(コンコルド[^\s　、。！!\n]{0,15}(?:店|ホール)?)'),
    re.compile(r'(ワンダーランド[^\s　、。！!\n]{0,15}(?:店|ホール)?)'),
    re.compile(r'(ビックマーチ[^\s　、。！!\n]{0,15}(?:店|ホール)?)'),
    re.compile(r'(ミリオン[^\s　、。！!\n]{0,15}(?:店|ホール)?)'),
    re.compile(r'(メッセ[^\s　、。！!\n]{0,10}(?:店|ホール))'),
    re.compile(r'(クリエ[^\s　、。！!\n]{0,10}(?:店|ホール))'),
    re.compile(r'(グランキコーナ[^\s　、。！!\n]{0,15}(?:店|ホール)?)'),
    re.compile(r'(メガフェイス[^\s　、。！!\n]{0,15}(?:店|ホール)?)'),
    re.compile(r'(ZENT|ゼント[^\s　、。！!\n]{0,15}(?:店|ホール)?)'),
    re.compile(r'([^\s　\n「」【】]{2,15}(?:パチンコ|スロット)[^\s　、。！!\n]{0,10}(?:店|ホール))'),
    re.compile(r'([^\s　\n「」【】、。！!]{2,15}(?:店|ホール))(?:です|でございます|より|です♪|でした|です！)'),
]

STORE_NG = ["ご来店", "来店", "閉店", "景品", "感謝", "毎日", "通常", "本日の遊技", "空台",
            "ミリオンゴッド", "ゴッド", "ヴァルヴレイヴ", "バジリスク", "北斗の拳", "炎炎ノ消防隊",
            "攻殻機動隊", "カバネリ", "モンスターハンター", "ジャグラー", "牙狼", "吉宗", "鉄拳"]


def log(msg: str):
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


def _fernet_key(raw_key: str) -> bytes:
    import base64, hashlib
    return base64.urlsafe_b64encode(hashlib.sha256(raw_key.encode()).digest())


def _save_session(ctx) -> None:
    """ブラウザコンテキストから auth_token / ct0 を取り出し、暗号化してファイルに保存する。"""
    encrypt_key = os.environ.get("COOKIE_ENCRYPT_KEY", "")
    if not encrypt_key:
        return
    try:
        from cryptography.fernet import Fernet
        cookies = ctx.cookies("https://x.com")
        session = {c["name"]: c["value"] for c in cookies if c["name"] in ("auth_token", "ct0")}
        if len(session) < 2:
            log("⚠️  セッション保存スキップ（auth_token / ct0 が取得できず）")
            return
        encrypted = Fernet(_fernet_key(encrypt_key)).encrypt(json.dumps(session).encode())
        SESSION_FILE.write_bytes(encrypted)
        log(f"🔐 セッションを暗号化して保存: {SESSION_FILE.name}")
    except Exception as e:
        log(f"⚠️  セッション保存エラー: {e}")


def _load_session_cookies() -> list[dict]:
    """暗号化されたセッションファイルからクッキーを復元する。"""
    encrypt_key = os.environ.get("COOKIE_ENCRYPT_KEY", "")
    if not encrypt_key or not SESSION_FILE.exists():
        return []
    try:
        from cryptography.fernet import Fernet
        decrypted = json.loads(Fernet(_fernet_key(encrypt_key)).decrypt(SESSION_FILE.read_bytes()))
        auth_token = decrypted.get("auth_token", "")
        ct0        = decrypted.get("ct0", "")
        if not auth_token or not ct0:
            return []
        log("🔑 暗号化セッションファイルからクッキーを復元")
        return [
            {"name": "auth_token", "value": auth_token,
             "domain": ".x.com", "path": "/", "secure": True, "httpOnly": True, "sameSite": "None"},
            {"name": "ct0", "value": ct0,
             "domain": ".x.com", "path": "/", "secure": True, "httpOnly": False, "sameSite": "Lax"},
        ]
    except Exception as e:
        log(f"⚠️  セッション復元エラー: {e}")
        return []


def _get_cookies() -> list[dict]:
    """
    優先順位: 環境変数(X_AUTH_TOKEN/X_CT0) → 暗号化セッションファイル → Chrome cookie
    """
    auth_token = os.environ.get("X_AUTH_TOKEN", "")
    ct0        = os.environ.get("X_CT0", "")

    if auth_token and ct0:
        log("🔑 環境変数からXのcookieを注入（CI環境）")
        return [
            {"name": "auth_token", "value": auth_token,
             "domain": ".x.com", "path": "/", "secure": True, "httpOnly": True, "sameSite": "None"},
            {"name": "ct0", "value": ct0,
             "domain": ".x.com", "path": "/", "secure": True, "httpOnly": False, "sameSite": "Lax"},
        ]

    # 暗号化セッションファイルから復元
    session_cookies = _load_session_cookies()
    if session_cookies:
        return session_cookies

    if not HAS_BROWSER_COOKIE3:
        return []
    result = []
    try:
        jar = browser_cookie3.chrome(domain_name=".x.com")
        for c in jar:
            pw_cookie: dict = {
                "name": c.name, "value": c.value,
                "domain": c.domain if c.domain else ".x.com",
                "path": c.path or "/", "secure": bool(c.secure),
                "httpOnly": False, "sameSite": "None",
            }
            if c.expires:
                pw_cookie["expires"] = int(c.expires)
            result.append(pw_cookie)
        log(f"🍪 Chrome cookie {len(result)}個取得")
    except Exception as e:
        log(f"⚠️  browser_cookie3: {e}")
    return result


def _login_with_credentials(page, username: str, password: str) -> bool:
    """
    X_AUTH_TOKEN/X_CT0 が切れた場合にユーザー名+パスワードで再ログインする。
    成功したら True を返す。
    """
    log("🔐 クッキー切れ検出 — ユーザー名/パスワードで再ログインを試みます...")
    try:
        page.goto("https://x.com/i/flow/login", timeout=30000, wait_until="domcontentloaded")
        page.wait_for_timeout(3000)

        # ① ユーザー名入力
        user_input = page.wait_for_selector('input[autocomplete="username"]', timeout=10000)
        user_input.fill(username)
        page.keyboard.press("Enter")
        page.wait_for_timeout(2000)

        # ② 「不審なアクティビティ」確認 (電話/メール入力) が挟まる場合
        verify_input = page.query_selector('input[data-testid="ocfEnterTextTextInput"]')
        if verify_input:
            log("⚠️  追加確認画面を検出 — ユーザー名で突破を試みます")
            verify_input.fill(username)
            page.keyboard.press("Enter")
            page.wait_for_timeout(2000)

        # ③ パスワード入力
        pw_input = page.wait_for_selector('input[name="password"]', timeout=10000)
        pw_input.fill(password)
        page.keyboard.press("Enter")
        page.wait_for_timeout(6000)

        cur_url = page.url.lower()
        if "login" not in cur_url and "flow" not in cur_url:
            log("✅ 再ログイン成功")
            return True
        log(f"❌ 再ログイン失敗 (url={page.url})")
        return False
    except Exception as e:
        log(f"❌ 再ログインエラー: {e}")
        return False


def launch_browser(playwright, headless: bool):
    PLAYWRIGHT_PROFILE.mkdir(parents=True, exist_ok=True)
    browser = playwright.chromium.launch(
        headless=headless,
        args=["--disable-blink-features=AutomationControlled"],
    )
    ctx = browser.new_context(
        locale="ja-JP",
        user_agent=(
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
        ),
    )
    cookies = _get_cookies()
    if cookies:
        ctx.add_cookies(cookies)
        log(f"✅ Cookie {len(cookies)}個注入")
    return ctx


def is_store_tweet(text: str) -> bool:
    """店舗アカウントの投稿かどうか判定"""
    # 改行を空白に正規化（除外パターンが改行をまたいで効かない問題を防ぐ）
    normalized = text.replace("\n", " ").replace("\r", " ")
    # 除外パターンに引っかかるものはスキップ
    # （CC-QUALITY-2M: for-loop化のみ。any()と同じ順序・同じ短絡評価・同じ戻り値）
    for idx, pat in enumerate(EXCLUDE_PATTERNS):
        if pat.search(normalized):
            _qcount("EXCLUDED_PATTERN")
            _qcount(f"exclude_pattern_{idx}")
            return False
    # 店舗投稿パターンのどれかにマッチ
    for idx, pat in enumerate(STORE_TWEET_PATTERNS):
        if pat.search(normalized):
            _qcount("STORE_PATTERN_MATCHED")
            _qcount(f"store_pattern_{idx}")
            return True
    _qcount("NO_STORE_PATTERN")
    return False


# ---------------------------------------------------------------------------
# 機種タイプ判定（パチスロ / パチンコ）
# ---------------------------------------------------------------------------

# L/Ｌ プレフィックス = スマスロ（パチスロ）
_SMASLO_PREFIX = re.compile(r'^[LＬ][^\s]')

# e/ｅ プレフィックス = スマパチ（パチンコ）
_SMAPACHI_PREFIX = re.compile(r'^[eｅ][^\s]')

# 識別子(L/e/P の半角・全角) + 空白(0個以上、Pのみ空白なしも可) + 日本語。
# 空白あり: L/e/P すべて対象。空白なし: P のみ追加（L/e は上の既存正規表現が担当）。
_SPACED_PREFIX = re.compile(r'^(?:([LＬeｅPＰ])[\s]+|([PＰ]))(?=[^\x00-\x7f\s])')

# CR プレフィックス = パチンコ
_CR_PREFIX = re.compile(r'^CR')

# パチスロキーワード（L/eプレフィックスなしの機種名に使用）
_SLOT_KEYWORDS = [
    "スマスロ", "Lパチスロ", "パチスロ", "ヴァルヴレイヴ", "ミリオンゴッド",
    "攻殻機動隊", "カバネリ", "バジリスク",
    "モンスターハンター", "ゾンビランドサガ", "ジャグラー",
    "チバリヨ", "吉宗", "鉄拳", "まどマギ", "鬼武者", "エウレカ",
    "Re:ゼロ", "転スラ", "バイオハザード", "ブルーロック",
    # 「炎炎ノ消防隊」「からくりサーカス」は slot/pachinko 両方に存在するため除外
    # 「東京喰種」「リコリス」「北斗」は slot/pachinko 両方に存在するため除外
    # → prefix なし入力は get_machine_type() でデフォルト slot ではなく
    #   machine_resolver が unknown_machines に送る設計
]

# パチンコキーワード（eプレフィックスなしでも判定できるもの）
_PACHINKO_KEYWORDS = [
    "牙狼", "スマパチ", "大当たり", "確変", "甘デジ",
    "ミドル", "ライトミドル", "右打ち",
]


def get_machine_type(machine: str) -> str:
    """機種名からパチスロ(slot) / パチンコ(pachinko) を判定する。デフォルト: slot。

    優先順位:
    1. L/Ｌ プレフィックス → スマスロ (slot)
    2. e/ｅ プレフィックス → スマパチ (pachinko)
    3. CR プレフィックス  → パチンコ (pachinko)
    4. パチンコキーワード → pachinko
    5. スロットキーワード → slot
    6. デフォルト        → slot
    """
    if not machine:
        return "slot"
    # 括弧類（『「【〔[(）を先頭から除いてプレフィックスを判定
    m = re.sub(r'^[『「【〔\[\(（]+', '', machine.strip())

    # 1. L/Ｌ プレフィックス = スマスロ（スロット）
    if _SMASLO_PREFIX.match(m):
        return "slot"

    # 2. e/ｅ プレフィックス = スマパチ（パチンコ）
    if _SMAPACHI_PREFIX.match(m):
        return "pachinko"

    # 2b. 識別子と機種名の間に空白がある表記（例: "ｅ　東京喰種"）/ P・Ｐ プレフィックス
    #     直後が日本語（非ASCII）のときのみ有効。S 単独は曖昧なため判定しない。
    sp = _SPACED_PREFIX.match(m)
    if sp:
        ident = sp.group(1) or sp.group(2)
        return "slot" if ident in ("L", "Ｌ") else "pachinko"

    # 3. CR プレフィックス = パチンコ
    if _CR_PREFIX.match(m):
        return "pachinko"

    # 4. パチンコキーワード
    for kw in _PACHINKO_KEYWORDS:
        if kw in m:
            return "pachinko"

    # 5. スロットキーワード
    for kw in _SLOT_KEYWORDS:
        if kw in m:
            return "slot"

    return "slot"


def extract_machine(text: str) -> str:
    # 前処理: 「北斗の拳」と「転生」の間の空白（半角・全角）を除去
    # 例: "スマスロ北斗の拳　転生の章２" → "スマスロ北斗の拳転生の章２"
    text = re.sub(r'(北斗の拳)[　\s]+(転生)', r'\1\2', text)
    # 炎炎の消防隊（ひらがなの・半角ﾉ → カタカナノ）
    text = re.sub(r'炎炎[のﾉ]消防隊', '炎炎ノ消防隊', text)
    # カバネリ 海門決戦（スペース区切り）→ 結合（例: "甲鉄城のカバネリ 海門決戦" → "甲鉄城のカバネリ海門決戦"）
    text = re.sub(r'(カバネリ)[　\s]+(海門決戦)', r'\1\2', text)
    # スマパチ (パチンコ) → eプレフィックスに変換し後段パターンで捕捉（例: "スマパチ カケグルイ" → "eカケグルイ"）
    text = re.sub(r'スマパチ\s+([^\s　\n]{3,})', lambda m: ('e' + m.group(1)) if not m.group(1).startswith(('e', 'ｅ')) else m.group(1), text)
    _LAST_EXTRACT_META.clear()
    for _pidx, pat in enumerate(MACHINE_PATTERNS):
        m = pat.search(text)
        if m:
            name = m.group(1).strip()
            if len(name) < 2 or re.match(r'^[#@\s!！]+$', name):
                continue
            if "http" in name.lower():
                continue
            if name in ("スロ", "パチスロ", "スマスロ", "スマパチ", "コンプリート"):
                continue
            # 英数字・記号のみ（日本語文字なし）はXのユーザー名等の誤抽出として除外
            if re.match(r'^[a-zA-Z0-9_\-\.\@\#\s]+$', name):
                continue
            # 先頭の開き括弧を除去（例: 【炎炎ノ消防隊2 → 炎炎ノ消防隊2、《Lスマスロ北斗 → Lスマスロ北斗）
            name = re.sub(r'^[『「【（(《〈«❮〔≪]+', '', name).strip()
            # 末尾の閉じ括弧を除去（例: 牙狼12黄金騎士極限』 → 牙狼12黄金騎士極限、北斗の拳転生の章2》 → 北斗の拳転生の章2）
            name = re.sub(r'[』」】）)》〉»❯〕≫]+$', '', name).strip()
            if len(name) < 2:
                continue
            # 末尾の助詞・接続詞を除去（例: カバネリ海門決戦から → カバネリ海門決戦）
            name = re.sub(r'(から|にて|より|での|への|として|まで|にて|っ|て|が|は|で|に|を|も|と|の)+$', '', name).strip()
            # 「から一撃」「から速報」等の余分なテキストを除去
            name = re.sub(r'から[一-龠ぁ-んァ-ン]{1,4}$', '', name).strip()
            if len(name) < 2:
                continue
            # ポイント・枚数・玉数の混入を除去（例: 攻殻機動隊/19,010Pt.）
            name = re.sub(r'[/／]\s*[\d,]+(?:Pt\.|pt\.|枚|点|玉).*$', '', name).strip()
            name = re.sub(r'\s+[\d,]+(?:Pt\.|pt\.|枚|点|玉).*$', '', name).strip()
            name = re.sub(r'[\s/／]+$', '', name).strip()
            # 末尾のバージョン番号を除去（例: eカケグルイ7500ver → eカケグルイ）
            name = re.sub(r'\d{3,6}[Vvｖ][Eeｅ][Rrｒ]$', '', name).strip()
            name = re.sub(r'[Vvｖ][Eeｅ][Rrｒ]\d{1,4}$', '', name).strip()
            if len(name) < 2:
                continue
            # 「コンプリート達成」等が機種名に混入した場合に除去（例: 牙狼コンプリート達成 → 牙狼）
            name = re.sub(r'コンプリート.*$', '', name).strip()
            if len(name) < 2:
                continue
            # 台番号・時刻・出玉など「数値＋単位のみ」の断片を除外
            # （例: 47,500玉 / 18571枚 / 17:55頃 / 1006番台 — 機種名は日本語/英字を含む）
            if re.search(r'\d+番台', name) or re.search(r'\d+時\d+分', name):
                continue
            if re.fullmatch(r'[\d,，.:：]+(?:枚|玉|点|個|台|回|連|頃|時|分|Pt\.?|pt\.?|万|k|K)?', name):
                continue
            # 明らかに機種名でない語句を除外（番台パターン等の誤抽出防止）
            _MACHINE_EXTRACT_NG = {
                "お客様", "お客様より", "閉店間際になんと", "なんと２台同時",
                "18000枚Over", "18,000枚Over", "お客様も大変", "不明",
            }
            if name in _MACHINE_EXTRACT_NG:
                continue
            # 「おめでとうございます」「オススメ機種」等の非機種名フレーズを除外
            _MACHINE_NG_PATTERNS = [
                re.compile(r'^おめでとう'),
                re.compile(r'オススメ機種|おすすめ機種|今週のオススメ|今週おすすめ'),
                re.compile(r'^本日.*台目$|^本日もコンプ|^本日のMVP'),
                re.compile(r'誠におめ|ございます[！!]*$'),
            ]
            if any(p.search(name) for p in _MACHINE_NG_PATTERNS):
                continue
            final_name = name[:35]
            _LAST_EXTRACT_META.append(_classify_pattern_bucket(_pidx, final_name))
            return final_name
    return ""


def extract_machines(text: str) -> list[str]:
    """テキスト内の全機種名を抽出（複数機種対応版）。

    1投稿に複数機種が含まれる場合、全機種名のリストを返す。
    抽出できなければ空リストを返す（呼び出し側で extract_machine にフォールバックすること）。
    """
    # extract_machine と同じ前処理
    text = re.sub(r'(北斗の拳)[　\s]+(転生)', r'\1\2', text)
    text = re.sub(r'炎炎[のﾉ]消防隊', '炎炎ノ消防隊', text)
    text = re.sub(r'(カバネリ)[　\s]+(海門決戦)', r'\1\2', text)
    text = re.sub(r'スマパチ\s+([^\s　\n]{3,})', lambda m: ('e' + m.group(1)) if not m.group(1).startswith(('e', 'ｅ')) else m.group(1), text)

    _NG: set[str] = {
        "お客様", "お客様より", "閉店間際になんと", "なんと２台同時",
        "18000枚Over", "18,000枚Over", "お客様も大変", "不明",
        "速報", "e速報", "お客様おめ", "お客様〜",
    }
    _NG_PATS = [
        re.compile(r'^おめでとう'),
        re.compile(r'オススメ機種|おすすめ機種|今週のオススメ|今週おすすめ'),
        re.compile(r'^本日.*台目$|^本日もコンプ|^本日のMVP'),
        re.compile(r'誠におめ|ございます[！!]*$'),
        re.compile(r'^お客様'),        # お客様おめ、お客様〜 等の誤抽出
        re.compile(r'^ご遊技'),        # ご遊技されていた方おめ 等
        re.compile(r'らしい|の名に|を見せ|がお勧め|速報$|おめ$|おめで'),  # 説明フレーズ
    ]

    def _validate(raw: str, match_start: int) -> str | None:
        # プレフィックス補完: マッチ位置の直前 1-2 文字に e/L があれば付加
        # 例: 専用パターン `(東京喰種...)` が e東京喰種 の「東」にマッチした場合、直前の「e」を補完
        if match_start >= 1:
            pre2 = text[max(0, match_start - 2):match_start]
            prefix_m = re.search(r'[eLＬｅ][fｆ]?$', pre2)
            if prefix_m and not raw.startswith(tuple('eLＬｅ')):
                raw = prefix_m.group() + raw

        name = raw.strip()
        if len(name) < 2 or re.match(r'^[#@\s!！]+$', name):
            return None
        if "http" in name.lower():
            return None
        if name in ("スロ", "パチスロ", "スマスロ", "スマパチ", "コンプリート"):
            return None
        if re.match(r'^[a-zA-Z0-9_\-\.\@\#\s]+$', name):
            return None
        name = re.sub(r'^[『「【（(《〈«❮〔≪、。・，,！!…　\s]+', '', name).strip()
        name = re.sub(r'[』」】）)》〉»❯〕≫]+$', '', name).strip()
        if len(name) < 2:
            return None
        name = re.sub(r'(から|にて|より|での|への|として|まで|にて|っ|て|が|は|で|に|を|も|と|の|増台|等|など)+$', '', name).strip()
        name = re.sub(r'から[一-龠ぁ-んァ-ン]{1,4}$', '', name).strip()
        if len(name) < 2:
            return None
        name = re.sub(r'[/／]\s*[\d,]+(?:Pt\.|pt\.|枚|点|玉).*$', '', name).strip()
        name = re.sub(r'\s+[\d,]+(?:Pt\.|pt\.|枚|点|玉).*$', '', name).strip()
        name = re.sub(r'[\s/／]+$', '', name).strip()
        name = re.sub(r'\d{3,6}[Vvｖ][Eeｅ][Rrｒ]$', '', name).strip()
        name = re.sub(r'[Vvｖ][Eeｅ][Rrｒ]\d{1,4}$', '', name).strip()
        if len(name) < 2:
            return None
        name = re.sub(r'コンプリ[ート]*.*$', '', name).strip()
        if len(name) < 2:
            return None
        # コンプリ除去後に再度末尾助詞を除去（「よりコンプリー」→「より」が残るケース対策）
        name = re.sub(r'(から|にて|より|での|への|として|まで|にて|っ|て|が|は|で|に|を|も|と|の|増台|等|など)+$', '', name).strip()
        if len(name) < 2:
            return None
        # 台番号・時刻パターンを含む誤抽出を除外
        if re.search(r'\d+番台', name):
            return None
        if re.search(r'\d+時\d+分', name):
            return None
        # 出玉・枚数・時刻など「数値＋単位のみ」の断片を除外（例: 47,500玉 / 18571枚 / 17:55頃）
        # 機種名は必ず日本語 or 英字を含むため、数値と単位/記号だけの語は機種名ではない
        if re.fullmatch(r'[\d,，.:：]+(?:枚|玉|点|個|台|回|連|頃|時|分|Pt\.?|pt\.?|万|k|K)?', name):
            return None
        if name in _NG:
            return None
        if any(p.search(name) for p in _NG_PATS):
            return None
        return name[:35]

    _LAST_EXTRACT_META.clear()
    found_with_pos: list[tuple[int, str, int]] = []
    for pidx, pat in enumerate(MACHINE_PATTERNS):
        for m in pat.finditer(text):
            validated = _validate(m.group(1), m.start(1))
            if validated:
                found_with_pos.append((m.start(1), validated, pidx))

    if not found_with_pos:
        return []

    found_with_pos.sort(key=lambda x: x[0])
    all_names = [n for _, n, _ in found_with_pos]
    # name -> 最初に見つかったpattern_idx（CC-QUALITY-3E3 telemetry用、raw文字列は保持しない）
    _first_pidx_by_name: dict[str, int] = {}
    for _, name, pidx in found_with_pos:
        _first_pidx_by_name.setdefault(name, pidx)

    # サブストリング重複除去: 他の名前に含まれる短い名前を除外
    # 例: 「東京喰種」が「e東京喰種」の部分文字列 → 除外して「e東京喰種」のみ残す
    result: list[str] = []
    seen: set[str] = set()
    for _, name, _pidx in found_with_pos:
        if any(name != other and name in other for other in all_names):
            continue
        if name not in seen:
            seen.add(name)
            result.append(name)
            _LAST_EXTRACT_META.append(_classify_pattern_bucket(_first_pidx_by_name[name], name))

    return result


def extract_store(text: str) -> str:
    for pat in STORE_PATTERNS:
        m = pat.search(text)
        if m:
            name = m.group(1).strip()
            # ── 先頭の【公式】【NEW】等メタデータを除去
            name = re.sub(r'^【[^】]{0,8}】\s*', '', name).strip()
            # ── 末尾の【公式】【チェーン名】等を除去
            name = re.sub(r'\s*【[^】]{0,12}】$', '', name).strip()
            # ── "つじちゃん店長@店舗名" 形式: @以降の店舗名を優先
            at_match = re.search(r'@([^\s@]{3,20}(?:店|ホール|パーラー|ランド))', name)
            if at_match:
                name = at_match.group(1)
            else:
                # ── @ハンドル・@タグを削除（"聖地ウエスタン西葛西店@新店長" → "ウエスタン西葛西店"）
                name = re.sub(r'@\S+', '', name).strip()
                # ── 先頭の役職・ニックネーム部分を除去（"聖地"等の余分なプレフィックス）
                name = re.sub(r'^[^\s]{1,4}(?=\S+(?:店|ホール|パーラー))', '', name).strip() \
                       if re.search(r'(?:店|ホール|パーラー)', name) else name
            # ── 末尾の不要語・助詞を除去
            name = re.sub(
                r'(です|でした|でございます|ございます|より|ます|ました|ください|'
                r'させていただ|から|へ|では|として|にて|でお|は創業|周年).*$',
                '', name
            ).strip()
            if len(name) < 3:
                continue
            if any(ng in name for ng in STORE_NG):
                continue
            if re.match(r'^\d', name):
                continue
            return name[:28]
    return ""


def extract_slot_number(text: str) -> str:
    """台番号を抽出（全角数字も対応）"""
    m = re.search(r'(\d{2,4})番台', text)
    if not m:
        return ""
    s = m.group(1)
    return s.translate(str.maketrans('０１２３４５６７８９', '0123456789'))


def extract_date_from_text(text: str, posting_date: str) -> str:
    """
    ツイートテキスト内の「5/24(日)」「5月24日(土)」形式の日付を抽出し、
    ツイート投稿日と近ければ（±3日）その日付を返す。
    抽出できなければ posting_date をそのまま返す。
    """
    if not posting_date:
        return posting_date
    # 曜日付きパターン優先（確実性が高い）: "5/24(日)" "5月24日(土)" 等
    # 曜日なしも許容するが括弧なし単独数字は誤検知しやすいので曜日必須
    m = re.search(r'(\d{1,2})[/月](\d{1,2})(?:日)?[（(][日月火水木金土][）)]', text)
    if not m:
        return posting_date
    mo_text, dy_text = int(m.group(1)), int(m.group(2))
    # 基準年: ツイート投稿年
    post_yr = int(posting_date[:4])
    for yr in [post_yr, post_yr - 1]:
        try:
            from datetime import date as _date, timedelta
            candidate = _date(yr, mo_text, dy_text)
            posting   = _date.fromisoformat(posting_date)
            if abs((posting - candidate).days) <= 3:
                return candidate.strftime("%Y-%m-%d")
        except ValueError:
            pass
    return posting_date


def get_tweet_datetime(article) -> tuple[str, str]:
    """Xの<time datetime="...">からJSTの (date, time) を取得して返す"""
    from datetime import date as _date, timedelta as _td
    try:
        time_el = article.query_selector("time")
        if time_el:
            dt = time_el.get_attribute("datetime") or ""
            if dt:
                # "2026-05-20T13:30:00.000Z" → JST date + time
                m = re.search(r'(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})', dt)
                if m:
                    yr, mo, dy, h, mn = (int(x) for x in m.groups())
                    # UTC → JST (+9h)
                    h += 9
                    if h >= 24:
                        h -= 24
                        d = _date(yr, mo, dy) + _td(days=1)
                        return d.strftime("%Y-%m-%d"), f"{h:02d}:{mn:02d}"
                    return f"{yr}-{mo:02d}-{dy:02d}", f"{h:02d}:{mn:02d}"
    except Exception:
        pass

    # <time> 取得失敗時: 相対時間テキスト（"1時間前"等）から推定
    try:
        time_el = article.query_selector("time")
        if time_el:
            rel = time_el.inner_text().strip()  # 例: "1時間前", "昨日", "5月26日"
            from datetime import timezone as _tz
            JST = _tz(_td(hours=9))
            now_jst = datetime.now(JST)
            # "昨日" → yesterday
            if "昨日" in rel:
                d = (now_jst - _td(days=1)).date()
                return d.strftime("%Y-%m-%d"), ""
            # "N時間前" (N=1..23) → same day or yesterday
            m2 = re.search(r'(\d+)時間前', rel)
            if m2:
                hours_ago = int(m2.group(1))
                d = (now_jst - _td(hours=hours_ago)).date()
                return d.strftime("%Y-%m-%d"), (now_jst - _td(hours=hours_ago)).strftime("%H:%M")
            # "N分前" → same day
            m3 = re.search(r'(\d+)分前', rel)
            if m3:
                mins_ago = int(m3.group(1))
                d = (now_jst - _td(minutes=mins_ago)).date()
                return d.strftime("%Y-%m-%d"), (now_jst - _td(minutes=mins_ago)).strftime("%H:%M")
    except Exception:
        pass

    return "", ""


AUTHOR_NG = ["コンプリート", "パチスロ", "スロット", "パチンコ", "スマスロ", "速報", "まとめ", "情報", "bot"]

# ── ハンドル → 正規店舗名マップ（main()で store_handles.json から読み込む）
_HANDLE_TO_STORE: dict[str, str] = {}
# ── ハンドル → 店舗info dict（type/x_url/store等 — store_handles.json の全フィールド）
_HANDLE_TO_INFO: dict[str, dict] = {}


def _clean_author_name(name: str) -> str:
    """Twitter表示名から余分な装飾を除去して店舗名を取り出す"""
    # ── "ニックネーム＠店舗名" 形式: ＠以降が店舗名っぽければそちらを優先 ──
    at_store = re.search(r'[＠@]([^\s＠@]{3,20}(?:店|ホール|パーラー|ランド|スペース|パレス|センター))', name)
    if at_store:
        return at_store.group(1)[:28]
    # 先頭の【公式】等を除去
    name = re.sub(r'^【[^】]{0,10}】\s*', '', name).strip()
    # 末尾の【公式】【NEW】等を除去
    name = re.sub(r'\s*【[^】]{0,12}】\s*$', '', name).strip()
    # ＠役職X / @役職X などの役職タグを除去
    name = re.sub(r'[＠@]\S*(役職|担当|担|公式|official|Official)\S*', '', name, flags=re.IGNORECASE).strip()
    # 「@Since.1991」「 SINCE 2005.01.22」「【公式】SINCE...」「～Since～YYYY」形式を除去
    # 【...】SINCE... / @Since... / (space)SINCE... / ～Since～... のいずれかを除去
    name = re.sub(r'(?:【[^】]{0,12}】|[＠@]|[　\s])\s*(?:SINCE|Since|since)[\s\.\-/\d]+.*$', '', name).strip()
    name = re.sub(r'[　\s]*～Since～.*$', '', name).strip()
    # 末尾の「@xxx」「＠xxx」を除去（Since除去後の残存@含む）
    name = re.sub(r'[＠@]\S+$', '', name).strip()
    name = re.sub(r'[＠@]\s*$', '', name).strip()
    # アプリ宣伝系フレーズを除去
    name = re.sub(r'(アプリ|データ確認|はこちら|登録は|ご利用).{0,30}$', '', name).strip()
    # 先頭の絵文字を除去
    name = re.sub(r'^[\U0001F300-\U0001FFFF\U00002600-\U000027FF]+\s*', '', name).strip()
    # 末尾の【公式】等を再度除去（SINCE除去後に残った場合のため）
    name = re.sub(r'\s*【[^】]{0,12}】\s*$', '', name).strip()
    return name[:28]


def _is_store_name(name: str) -> bool:
    """表示名が店舗名っぽいかどうか"""
    if len(name) < 3 or len(name) > 30:
        return False
    if any(ng in name for ng in AUTHOR_NG):
        return False
    return bool(re.search(r'店|ホール|パーラー|PALACE|palace|ランド|マルハン|キコーナ|ダイナム', name))


def parse_tweet(text: str, tweet_url: str,
                today_str: str, tweet_date: str, tweet_time: str,
                author_name: str = "") -> list[dict]:
    """1投稿を解析してコンプリートエントリのリストを返す。

    複数機種が含まれる投稿では機種ごとに1エントリを生成する。
    1機種目の id は後方互換のため md5(tweet_url)、
    2機種目以降は md5(tweet_url + ":" + machine) を使う。
    """
    if not is_store_tweet(text):
        return []

    # ── ハンドルから既知店舗名を優先使用（最高精度・誤抽出ゼロ）
    store = ""
    is_known_store_handle = False
    handle_match = re.search(r'x\.com/([^/]+)/status', tweet_url)
    if handle_match:
        handle = handle_match.group(1).lower()
        if handle in _HANDLE_TO_STORE:
            store = _HANDLE_TO_STORE[handle]
            is_known_store_handle = True

    if not store:
        store = extract_store(text)

    # author_name の装飾を除去（既知ハンドルから店舗名を取得した場合はスキップ）
    clean_author = _clean_author_name(author_name) if author_name else ""

    # ── チェーン名のみ（支店名なし）で取れた場合は author_name を優先 ──
    # 例: "#ダイナム" → "ダイナム" のみ → author_name "ダイナム長野上田店" を使う
    CHAIN_ONLY = {"ダイナム", "マルハン", "キコーナ", "楽園", "ガイア", "キャッスル",
                  "アミューズ", "コンコルド", "ワンダーランド", "ビックマーチ", "ミリオン",
                  "エスパス", "ガーデン", "ゼント", "ZENT", "メッセ", "クリエ"}
    if store in CHAIN_ONLY and clean_author and len(clean_author) > len(store):
        if _is_store_name(clean_author) or re.search(r'店|ホール', clean_author):
            store = clean_author

    # テキストから取れなければ作者の表示名を使う（店舗名と確認できる場合のみ）
    if not store and clean_author and _is_store_name(clean_author):
        store = clean_author

    # ── 未知ハンドル × 店舗名未確定 → お客様・PR投稿として除外 ────────────────
    # 既知店舗ハンドル以外からのツイートは、店舗名がテキスト/author_name から
    # 確実に特定できた場合のみ受け入れる（個人アカウント・インフルエンサー対策）
    if not store and not is_known_store_handle:
        _qcount("STORE_EXTRACTION_FAILED")
        return []
    # 既知ハンドルだが store が未設定の場合は _HANDLE_TO_STORE から補完
    if not store and is_known_store_handle and handle_match:
        resolved = _HANDLE_TO_STORE.get(handle_match.group(1).lower(), "")
        if resolved:
            store = resolved

    # 全機種名を抽出（複数機種対応）。取れなければ単一抽出にフォールバック
    machines = extract_machines(text)
    if machines:
        _qcount("EXTRACTION_PATH_MULTI")
        _ext_meta_by_index = list(_LAST_EXTRACT_META)
    else:
        machines = [extract_machine(text)]
        _qcount("EXTRACTION_PATH_SINGLE")
        _ext_meta_by_index = list(_LAST_EXTRACT_META)

    slot_number = extract_slot_number(text)

    # 機種名も店舗名も台番号も取れないものは除外
    if not machines[0] and not store and not slot_number:
        _qcount("NO_EXTRACTABLE_DATA")
        return []

    if not machines[0]:
        _qcount("MACHINE_EXTRACTION_FAILED")
    if not slot_number:
        _qcount("SLOT_NOT_FOUND")
    if len(machines) > 1:
        _qcount("MULTI_MACHINE")
        if slot_number:
            # 現行設計: slot_number は1機種目のエントリにのみ付与される
            # （2機種目以降は空になる既知の情報欠落、CC-QUALITY-1で確認済み）
            _qcount("SLOT_MACHINE_MISMATCH")

    # Xの<time>から取得した日付を使う（取得できなければ収集日を推定）
    if not tweet_date:
        # 深夜（JST 00:00-05:59）に実行中の場合は前日の方が確率が高い
        from datetime import timezone as _tz, timedelta as _td
        JST = _tz(_td(hours=9))
        now_jst = datetime.now(JST)
        if now_jst.hour < 6:
            from datetime import date as _d
            tweet_date = (_d.fromisoformat(today_str) - _td(days=1)).strftime("%Y-%m-%d")
        else:
            tweet_date = today_str

    # テキスト内に「5/24(日)」等の曜日付き日付があればそちらを優先
    # （日付変わり後に前日のコンプリートを投稿するケースに対応）
    tweet_date = extract_date_from_text(text, tweet_date)

    # 深夜0〜5時の投稿はテキスト内に日付言及がなければ前日扱い
    # 例: 5/28 00:04 投稿 → 5/27 のコンプリート報告
    if tweet_time and tweet_date:
        h_str = tweet_time.split(":")[0]
        if h_str.isdigit() and 0 <= int(h_str) < 6:
            from datetime import date as _d2, timedelta as _td2
            backdated = (_d2.fromisoformat(tweet_date) - _td2(days=1)).strftime("%Y-%m-%d")
            # テキストに日付の明示がなければバックデート
            if not re.search(r'\d+[/月]\d+', text):
                tweet_date = backdated

    # テキストに「昨日」が含まれ、コンプリートと近接する場合は前日扱い
    # 例: 「昨日 252番台 eカケグルイ がコンプリート達成」→ 投稿日の前日
    if tweet_date and not re.search(r'\d+[/月]\d+', text):
        if re.search(r'昨日.{0,60}(?:コンプリート|コンプ|番台)', text, re.DOTALL) or \
           re.search(r'(?:コンプリート|コンプ|番台).{0,60}昨日', text, re.DOTALL):
            from datetime import date as _d3, timedelta as _td3
            tweet_date = (_d3.fromisoformat(tweet_date) - _td3(days=1)).strftime("%Y-%m-%d")

    primary_id = hashlib.md5(tweet_url.encode()).hexdigest()[:12]

    # ── 投稿元アカウント種別 + 店舗 X リンクを解決 ──────────────────────────
    # 優先順: store_official(公式) > store_manager(店長) > unknown
    source_account_type = "unknown"
    store_x_url_val     = ""
    manager_x_url_val   = ""
    store_handle_val    = ""
    if handle_match:
        _h = handle_match.group(1).lower()
        store_handle_val = _h
        _info = _HANDLE_TO_INFO.get(_h)
        if _info:
            _htype = _info.get("type", "store")
            _hxurl = _info.get("x_url", f"https://x.com/{_h}")
            if _htype == "manager":
                source_account_type = "store_manager"
                manager_x_url_val   = _hxurl
            else:
                source_account_type = "store_official"
                store_x_url_val     = _hxurl

    collected_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    truncated_text = text[:250].replace("\n", " ")

    results: list[dict] = []
    for i, machine in enumerate(machines):
        if not machine and i > 0:
            continue  # 2機種目以降で機種名なしはスキップ
        # 1機種目は後方互換のため x_url のみで id 生成
        # 2機種目以降は x_url + machine で衝突しない id を生成
        entry_id = primary_id if i == 0 else hashlib.md5(f"{tweet_url}:{machine}".encode()).hexdigest()[:12]
        entry = {
            "id":                   entry_id,
            "date":                 tweet_date,
            "time":                 tweet_time,
            "store":                store,
            "machine":              machine,
            "machine_type":         get_machine_type(machine),
            "slot_number":          slot_number if i == 0 else "",
            "text":                 truncated_text,
            "x_url":                tweet_url,
            "store_handle":         store_handle_val,
            "store_x_url":          store_x_url_val,
            "manager_x_url":        manager_x_url_val,
            "source_account_type":  source_account_type,
            "collected_at":         collected_at,
        }
        results.append(entry)
        # CC-QUALITY-3E3: pattern bucket metadataをid()キーで一時対応表に登録。
        # entry dict自体には一切追加しない（Supabase/JSON payloadの形は不変）。
        if i < len(_ext_meta_by_index) and _ext_meta_by_index[i] is not None:
            _MACHINE_EXTRACTION_META[id(entry)] = _ext_meta_by_index[i]
    _qcount("PARSED_OK", len(results))
    return results


def _extract_text_from_article(article) -> str:
    """articleからツイートテキストを多段フォールバックで抽出する。

    X の React hydration タイミングにより inner_text() が空になることがあるため、
    text_content() → JS evaluate() の順でフォールバックを試みる。
    """
    for sel in ['[data-testid="tweetText"]', '[lang]']:
        el = article.query_selector(sel)
        if not el:
            continue
        # 1st: inner_text（通常ケース）
        try:
            t = (el.inner_text() or "").strip()
            if len(t) > 10:
                return t
        except Exception:
            pass
        # 2nd: text_content（partial hydration fallback）
        try:
            t = (el.text_content() or "").strip()
            if len(t) > 10:
                return t
        except Exception:
            pass
    # 3rd: JS evaluate（hydration 未完了時の最終手段）
    try:
        t = article.evaluate(
            "el => {"
            "  const tw = el.querySelector('[data-testid=\"tweetText\"]');"
            "  if (tw) { const v = tw.innerText || tw.textContent || '';"
            "    if (v.trim().length > 10) return v.trim(); }"
            "  const lang = el.querySelector('[lang]');"
            "  if (lang) { const v = lang.innerText || lang.textContent || '';"
            "    if (v.trim().length > 10) return v.trim(); }"
            "  return '';"
            "}"
        )
        t = (t or "").strip()
        if len(t) > 10:
            return t
    except Exception:
        pass
    return ""


def scrape_query(page, query: str, today_str: str, max_tweets: int = 400) -> list[dict]:
    results = []
    seen_urls: set[str] = set()
    _QUERY_OUTCOME["state"] = None  # CC-HEALTH-1: このクエリの取得状態（観測のみ）

    # 7日前〜翌日を収集（GitHub Actions 停止・週末・深夜・インデックス漏れを広くカバー）
    from datetime import date as _dt, timedelta
    since_date = (_dt.fromisoformat(today_str) - timedelta(days=7)).strftime("%Y-%m-%d")
    until_date = (_dt.fromisoformat(today_str) + timedelta(days=1)).strftime("%Y-%m-%d")
    # -filter:retweets で RT を除外し、店舗の原投稿に絞る
    date_filter = f" since:{since_date} until:{until_date} -filter:retweets"
    encoded = (query + date_filter).replace(" ", "%20").replace("#", "%23")
    url = f"https://x.com/search?q={encoded}&src=typed_query&f=live"

    try:
        page.goto(url, timeout=15000, wait_until="domcontentloaded")
    except PlaywrightTimeout:
        log(f"  ⏱ Timeout: {query}")
        _QUERY_OUTCOME["state"] = _CH.classify_search_outcome(None, goto_timeout=True)
        return results

    # ─── ログインページへのリダイレクト検出 ───────────────────────────────
    redir_url = page.url.lower()
    if "login" in redir_url or "/flow/" in redir_url or "twitter.com/i/flow" in redir_url:
        _QUERY_OUTCOME["state"] = _CH.classify_search_outcome(None, login_redirect=True)
        raise RuntimeError("LOGIN_REQUIRED")

    try:
        page.wait_for_selector('article[data-testid="tweet"]', timeout=10000)
    except PlaywrightTimeout:
        pass

    # ページ初期レンダリング完了まで少し待つ
    page.wait_for_timeout(1000)

    # 20回スクロール: wheel距離5000px × 20回 = 合計100,000px（約250〜300ツイート分）
    # 30→20に削減: 1クエリ約2秒節約 → 195クエリで約6分節約、40分制限内で完走可能
    for _ in range(20):
        page.mouse.wheel(0, 5000)
        page.wait_for_timeout(200)

    articles = page.query_selector_all('article[data-testid="tweet"]')

    # CC-HEALTH-2: 取得状態の分類（画面準備状態のシグナルで判定。タイトルは使わない）。
    # 認証異常/アクセス制限の明示は、古い投稿要素が残っていても結果ありより優先される。
    _pc = {"found": 0, "url_missing": 0, "duplicate": 0, "extract_errors": 0,
           "body_missing": 0, "not_target": 0, "parse_exceptions": 0, "accepted": 0}
    try:
        _sig = _probe_search_page(page)
        if articles and not (isinstance(_sig, dict) and _sig.get("article_count")):
            _sig = dict(_sig or {})
            _sig["article_count"] = len(articles)   # 観測 evaluate が失敗しても実取得件数は反映
        _st = _CH.classify_search_outcome(_sig)
        _QUERY_OUTCOME["state"] = _st
        _HEALTH.note_screen(_sig)   # 画面種別・未準備内訳（件数のみ・観測専用）
        if _st == _CH.UNKNOWN_EMPTY and isinstance(_sig, dict) and _sig.get("has_empty_state"):
            _HEALTH.note_empty_candidate()   # 空状態らしき要素はあるが根拠が未確認 → UNKNOWN_EMPTY のまま
    except Exception:
        _HEALTH.note_observation_error("CLASSIFY_FAILED")

    for article in articles[:max_tweets]:
        _done = False   # この投稿の最終結果を 1 つだけ計上するためのフラグ
        _url_ok = False
        try:
            _pc["found"] += 1
            text = _extract_text_from_article(article)

            tweet_url = ""
            time_el = article.query_selector("time")
            if time_el:
                href = time_el.evaluate("el => el.closest('a') ? el.closest('a').href : ''")
                if href and "status" in href:
                    tweet_url = href
            if not tweet_url:
                for lnk in article.query_selector_all('a[href*="/status/"]'):
                    href = lnk.get_attribute("href") or ""
                    if "/status/" in href:
                        tweet_url = f"https://x.com{href}" if href.startswith("/") else href
                        break

            if not tweet_url:
                _pc["url_missing"] += 1; _done = True
                continue
            if tweet_url in seen_urls:
                _pc["duplicate"] += 1; _done = True
                continue
            seen_urls.add(tweet_url)
            _url_ok = True

            tweet_date, tweet_time = get_tweet_datetime(article)
            # 作者表示名を取得（ツイートカードのUser-Name）
            author_name = ""
            try:
                author_el = article.query_selector('[data-testid="User-Name"] span')
                if author_el:
                    author_name = author_el.inner_text().strip()
            except Exception:
                pass
            _qcount("COLLECTED")
            parsed_entries = parse_tweet(text, tweet_url, today_str, tweet_date, tweet_time, author_name)
            if parsed_entries:
                _pc["accepted"] += 1; _done = True
            elif not (text or "").strip():
                _pc["body_missing"] += 1; _done = True     # 本文が取れていない（本文取得失敗）
            else:
                _pc["not_target"] += 1; _done = True       # 本文はあるがコンプリート報告ではない（正常な対象外）
            if parsed_entries:
                # 画像URL取得（pbs.twimg.com の画像のみ・プロフィール画像除外）
                images: list[str] = []
                try:
                    img_els = article.query_selector_all('img[src*="pbs.twimg.com"]')
                    for img_el in img_els[:4]:
                        src = img_el.get_attribute("src") or ""
                        if not src or "profile_images" in src:
                            continue
                        # クエリパラメータを高解像度に統一
                        src = re.sub(r'\?.*$', '', src) + "?format=jpg&name=large"
                        if src not in images:
                            images.append(src)
                except Exception:
                    pass
                for entry in parsed_entries:
                    if images:
                        entry["images"]    = images
                        entry["image_url"] = images[0]
                    results.append(entry)
                store_label   = parsed_entries[0]["store"] or "店舗不明"
                machine_label = "/".join(e["machine"] for e in parsed_entries if e["machine"]) or "機種不明"
                slot          = f" [{parsed_entries[0]['slot_number']}番台]" if parsed_entries[0]["slot_number"] else ""
                img_flag      = " 🖼" if images else ""
                log(f"    ✅ {store_label} / {machine_label}{slot} {entry['time']}{img_flag}")

        except Exception:
            # CC-HEALTH-2: 例外は「正常な対象外」と区別して計上（従来どおり continue）
            if not _done:
                _pc["parse_exceptions" if _url_ok else "extract_errors"] += 1
            continue

    try:
        _HEALTH.add_post_counts(found=_pc["found"], url_missing=_pc["url_missing"],
                                duplicate=_pc["duplicate"], extract_errors=_pc["extract_errors"],
                                body_missing=_pc["body_missing"], not_target=_pc["not_target"],
                                parse_exceptions=_pc["parse_exceptions"], accepted=_pc["accepted"])
    except Exception:
        _HEALTH.note_observation_error("POST_COUNT_FAILED")
    return results


def scrape_timeline(page, handle: str, today_str: str) -> list[dict]:
    """店舗アカウントのタイムラインを直接収集（X search のインデックス漏れ補完）。

    X検索は全ツイートをインデックスしていないため、検索経由では漏れが生じる。
    タイムライン直接収集は検索インデックスに依存しないので、実績店舗からの漏れを防ぐ。
    """
    from datetime import date as _dt, timedelta
    results = []
    seen_urls: set[str] = set()

    url = f"https://x.com/{handle}"
    try:
        page.goto(url, timeout=15000, wait_until="domcontentloaded")
    except PlaywrightTimeout:
        log(f"  ⏱ Timeout timeline: @{handle}")
        return results

    redir_url = page.url.lower()
    if "login" in redir_url or "/flow/" in redir_url:
        raise RuntimeError("LOGIN_REQUIRED")

    # CC-HEALTH-2: 明示的な認証異常/アクセス制限を検出したら、追加アクセスをせずに呼び出し元へ伝える
    _tl_state = _CH.classify_search_outcome(_probe_search_page(page))
    if _tl_state == _CH.ACCESS_RESTRICTED:
        raise RuntimeError("ACCESS_RESTRICTED")
    if _tl_state == _CH.AUTH_REQUIRED:
        raise RuntimeError("LOGIN_REQUIRED")

    try:
        page.wait_for_selector('article[data-testid="tweet"]', timeout=8000)
    except PlaywrightTimeout:
        return results

    page.wait_for_timeout(1000)

    # 7日前を下限として、それより古いツイートが出てきたら停止
    cutoff_date = (_dt.fromisoformat(today_str) - timedelta(days=7)).strftime("%Y-%m-%d")

    # 20回スクロール（タイムラインは日付逆順で深掘りが必要）
    # 30→20に削減: タイムライン1アカウントあたり約2秒節約
    for scroll_i in range(20):
        page.mouse.wheel(0, 5000)
        page.wait_for_timeout(200)

        # 10回ごとに古すぎるツイートが出ていないか確認して早期終了
        if scroll_i > 0 and scroll_i % 10 == 0:
            articles_check = page.query_selector_all('article[data-testid="tweet"]')
            too_old = 0
            for art in articles_check[-5:]:  # 末尾5件だけチェック
                try:
                    t_el = art.query_selector("time")
                    if t_el:
                        dt_attr = t_el.get_attribute("datetime") or ""
                        if dt_attr:
                            from datetime import datetime as _dtt, timezone as _tz
                            JST = _tz(timedelta(hours=9))
                            tweet_dt = _dtt.fromisoformat(dt_attr.replace("Z", "+00:00")).astimezone(JST)
                            tweet_date_str = tweet_dt.strftime("%Y-%m-%d")
                            if tweet_date_str < cutoff_date:
                                too_old += 1
                except Exception:
                    pass
            if too_old >= 3:
                break  # 古いツイートが増えてきたら打ち切り

    articles = page.query_selector_all('article[data-testid="tweet"]')
    store_name = _HANDLE_TO_STORE.get(handle.lower(), "")

    for article in articles[:150]:
        try:
            text = _extract_text_from_article(article)

            if not text:
                continue

            # コンプリート関連ツイートだけを対象（タイムライン全件の中からフィルタ）
            if not any(kw in text for kw in ["コンプリート", "コンプ"]):
                continue
            # 除外パターンチェック
            if any(p.search(text) for p in EXCLUDE_PATTERNS):
                continue

            tweet_url = ""
            time_el = article.query_selector("time")
            if time_el:
                href = time_el.evaluate("el => el.closest('a') ? el.closest('a').href : ''")
                if href and "status" in href:
                    tweet_url = href
            if not tweet_url:
                for lnk in article.query_selector_all('a[href*="/status/"]'):
                    href = lnk.get_attribute("href") or ""
                    if "/status/" in href:
                        tweet_url = f"https://x.com{href}" if href.startswith("/") else href
                        break

            if not tweet_url or tweet_url in seen_urls:
                continue
            seen_urls.add(tweet_url)

            tweet_date, tweet_time = get_tweet_datetime(article)

            # 収集対象日より古いものは除外
            if tweet_date and tweet_date < cutoff_date:
                continue

            # タイムライン収集ではハンドルが確定しているので、直接 store_name を使用
            _qcount("COLLECTED")
            parsed_entries = parse_tweet(text, tweet_url, today_str, tweet_date, tweet_time,
                                         author_name=store_name)
            if parsed_entries:
                # 画像取得
                images: list[str] = []
                try:
                    img_els = article.query_selector_all('img[src*="pbs.twimg.com"]')
                    for img_el in img_els[:4]:
                        src = img_el.get_attribute("src") or ""
                        if not src or "profile_images" in src:
                            continue
                        src = re.sub(r'\?.*$', '', src) + "?format=jpg&name=large"
                        if src not in images:
                            images.append(src)
                except Exception:
                    pass
                for entry in parsed_entries:
                    # 店舗名が取れなかった場合もタイムライン収集では handle から補完
                    if not entry.get("store") and store_name:
                        entry["store"] = store_name
                    if images:
                        entry["images"]    = images
                        entry["image_url"] = images[0]
                    results.append(entry)

        except Exception:
            continue

    if results:
        log(f"    ✅ timeline @{handle}: {len(results)}件")
    return results


def load_all() -> list[dict]:
    if not COMPLETE_JSON.exists():
        return []
    with open(COMPLETE_JSON, encoding="utf-8") as f:
        return json.load(f)


def load_ranking_history() -> list[dict]:
    """ランキング集計用の全履歴母集団を返す。

    complete_info.json は直近30日フィード専用（load_all）で全期間を保持しないため、
    ランキング（月間・トータル）は日付別アーカイブ public/complete_YYYY-MM-DD.json を
    union して全履歴を復元する。complete_info.json も安全のため取り込む（最新分の取りこぼし防止）。

    重複除去は (x_url, machine) キー = システムのエントリ ID 設計（i=0: MD5(x_url) /
    i>0: MD5(x_url:machine)）と同義。これにより「同一ツイートの別機種」（正当な複数レコード）は
    保持しつつ、「同一ツイート・同一機種」がラン間で別 ID として二重登録されたものだけを除去する。
    load_all()（30日フィード仕様）は変更しない。
    """
    import glob as _glob
    seen: dict[tuple, dict] = {}
    paths = sorted(_glob.glob(str(COMPLETE_JSON.parent / "complete_2*.json")))
    # complete_info.json も母集団に含める（最新ランで日付別未書込のエントリを取りこぼさない）
    if COMPLETE_JSON.exists():
        paths.append(str(COMPLETE_JSON))
    for p in paths:
        try:
            with open(p, encoding="utf-8") as f:
                arr = json.load(f)
        except Exception:
            continue
        if not isinstance(arr, list):
            continue
        for e in arr:
            if not isinstance(e, dict):
                continue
            key = ((e.get("x_url") or "").strip(), (e.get("machine") or "").strip())
            # x_url が空の異常データはスキップ（無効データ除外）
            if not key[0]:
                continue
            seen.setdefault(key, e)
    return list(seen.values())


def save_complete(new_entries: list[dict], target_date: str):
    all_data = load_all()

    # 30日より古いデータを除去（ピンツイート対策）― JST基準
    from datetime import timezone as _tz, timedelta as _td
    _JST = _tz(_td(hours=9))
    cutoff = (datetime.now(_JST) - _td(days=30)).strftime("%Y-%m-%d")
    all_data = [e for e in all_data if e.get("date", "") >= cutoff]

    # 既存IDセット（全期間）で重複防止
    existing_ids = {e["id"] for e in all_data}

    # 新規エントリー: 既存に無いものだけ追加（日付に関わらず全期間でIDチェック）
    new_only = [e for e in new_entries if e["id"] not in existing_ids]

    # コンプリート日付が30日以上前のものは追加しない（古いピンツイート対策）
    new_only = [e for e in new_only if e.get("date", "") >= cutoff]

    # ── 日付ズレ防止: target_date より未来のエントリは保存しない ──────────
    # X検索の until: を target_date+1 に設定しているため、翌日ツイートが
    # 混入する場合がある。日付は X の <time datetime> から UTC→JST 変換した
    # 正確な値を使っているが、誤パース・深夜0時前後の境界で1日ズレが起きた
    # 場合に備え、target_date 以前のエントリのみ受け入れる。
    skipped_future = [e for e in new_only if e.get("date", "") > target_date]
    if skipped_future:
        log(f"⚠️  日付ズレ除外: {len(skipped_future)}件 (target={target_date}): "
            + ", ".join(f"{e['date']} {e.get('store','?')}" for e in skipped_future[:3]))
    new_only = [e for e in new_only if e.get("date", "") <= target_date]

    # ── machine_resolver でフィルタリング（machine_id 未解決は JSON に保存しない）──
    # Supabase 環境変数が設定されている場合のみ有効（ローカル・未設定時はスキップ）
    try:
        import sys as _sys2, os as _os2
        _sd = _os2.path.dirname(_os2.path.abspath(__file__))
        if _sd not in _sys2.path:
            _sys2.path.insert(0, _sd)
        from machine_resolver import get_resolver as _get_resolver
        _save_resolver = _get_resolver()
    except (ImportError, Exception):
        _save_resolver = None

    if _save_resolver:
        _filtered, _skipped_unresolved = [], 0
        for _e in new_only:
            _raw = (_e.get("machine") or "").strip()
            if not _raw or _raw == "不明":
                _skipped_unresolved += 1
                continue
            _resolved = _save_resolver.resolve(_raw)
            if _resolved:
                _e["machine"]      = _resolved["official_name"]
                _e["machine_type"] = _resolved["machine_type"]
                _e["machine_id"]   = _resolved["machine_id"]
                _filtered.append(_e)
            else:
                _save_resolver.save_unknown(_raw, _e.get("x_url", ""))
                _skipped_unresolved += 1
        if _skipped_unresolved:
            log(f"⚠️  machine_id 未解決 {_skipped_unresolved}件を除外（unknown_machines に記録）")
        new_only = _filtered
    else:
        log("⚠️  machine_resolver 未初期化 — フィルタリングをスキップ（Supabase 環境変数を確認）")

    # ── store_resolver でフィルタリング（store_id 未解決は JSON に保存しない）──
    try:
        from store_resolver import get_resolver as _get_store_resolver
        _store_resolver = _get_store_resolver()
    except (ImportError, Exception):
        _store_resolver = None

    if _store_resolver:
        _store_resolver._ensure_loaded()
        _store_count = len(_store_resolver._stores)
        # store_id は任意メタ（ランキングは store_id 無しでも店舗名で集計する）。
        # canonical DB に無い実在店舗のコンプリートを破棄するとデータ欠落するため、
        # 常に enrichment モード（解決できた分だけ store_id を付与し、未解決でも保存する）。
        _store_filter_enabled = False
        log(f"ℹ️  store_resolver: stores DB={_store_count}件 → enrichmentモード（store_id 付与のみ・未解決も保存）")
        _s_filtered, _s_resolved, _s_unresolved = [], 0, 0
        for _e in new_only:
            _store_name = (_e.get("store") or "").strip()
            if _store_name:
                _resolved_store = _store_resolver.resolve(_store_name)
                if _resolved_store:
                    _e["store_id"] = _resolved_store["store_id"]
                    _s_resolved += 1
                else:
                    _store_resolver.save_unknown(_store_name, _e.get("x_url", ""))
                    _s_unresolved += 1
                    if _store_filter_enabled:
                        continue  # stores DB充実時のみ除外
            _s_filtered.append(_e)
        if _s_unresolved:
            log(f"{'⚠️  store_id 未解決 除外' if _store_filter_enabled else 'ℹ️  store_id 未解決（保存継続）'}: {_s_unresolved}件 → unknown_stores")
        if _s_resolved:
            log(f"✅ store_id 解決: {_s_resolved}件")
        new_only = _s_filtered
    else:
        log("⚠️  store_resolver 未初期化 — store_id 解決をスキップ")

    combined = all_data + new_only

    # コンプリートした日付（X datetime由来）→ 時刻 の新しい順でソート
    combined.sort(key=lambda x: (x.get("date", ""), x.get("time", "")), reverse=True)
    combined = combined[:3000]

    # ── 日付別ファイルに保存（public/complete_YYYY-MM-DD.json）───────────────
    # 各日のデータを独立したファイルに保存することで:
    # 1. GH Actions の git push コンフリクトを軽減（今日のファイルしか変わらない）
    # 2. フロントエンドが特定日のデータだけを軽量ロードできる
    # 3. git log で日別の変化が追いやすくなる
    import tempfile
    dates_in_new = {e["date"] for e in new_only if e.get("date")}
    for day in dates_in_new:
        day_entries = [e for e in combined if e.get("date") == day]
        day_path = COMPLETE_JSON.parent / f"complete_{day}.json"
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", dir=COMPLETE_JSON.parent, delete=False, suffix=".tmp"
        ) as tf:
            json.dump(day_entries, tf, ensure_ascii=False, indent=2)
            tmp_path = tf.name
        os.replace(tmp_path, day_path)

    # 日付別ファイルは **全履歴ランキング(load_ranking_history)の元データ** なので削除しない。
    # （complete_info.json は 30 日ローリングだが、月別/トータルの全履歴集計は日次ファイル
    #  の union に依存する。cutoff で消すと過去月がランキングから欠落する回帰になる。）
    # 保持コスト: 1 日 1 小 JSON。フロントは complete_info.json + 特定日ファイルのみ読み込む。

    # ── complete_info.json（全件統合ファイル・後方互換性維持）─────────────────
    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=COMPLETE_JSON.parent, delete=False, suffix=".tmp"
    ) as tf:
        json.dump(combined, tf, ensure_ascii=False, indent=2)
        tmp_path = tf.name
    os.replace(tmp_path, COMPLETE_JSON)

    # 本日（target_date）の合計件数
    today_total = sum(1 for e in combined if e.get("date") == target_date)
    log(f"💾 {len(new_only)}件新規追加 / {target_date}合計{today_total}件 / 全体{len(combined)}件")
    return len(new_only)


# ---------------------------------------------------------------------------
# Supabase ヘルパー（書き込み失敗時もスクリプトを止めない設計）
# ---------------------------------------------------------------------------
import urllib.request
import urllib.error
import ssl as _ssl


def _sb_env() -> tuple[str, str] | None:
    """環境変数からSupabase接続情報を取得。未設定なら None を返す（書き込みをスキップ）。"""
    url = os.environ.get("NEXT_PUBLIC_SUPABASE_URL", "").rstrip("/")
    key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "")
    if not url or not key:
        return None
    return url, key


def _sb_request(method: str, path: str,
                body: list | dict | None = None,
                prefer: str | None = None) -> tuple[int, bytes]:
    """
    Supabase REST API へリクエストを送る低レベル関数。
    戻り値: (http_status_code, response_body_bytes)
    例外は呼び出し元で握りつぶすこと。
    """
    env = _sb_env()
    if not env:
        return 0, b""
    sb_url, sb_key = env

    ctx = _ssl._create_unverified_context()   # macOS + GitHub Actions 両対応
    headers: dict[str, str] = {
        "apikey":        sb_key,
        "Authorization": f"Bearer {sb_key}",
        "Content-Type":  "application/json",
    }
    if prefer:
        headers["Prefer"] = prefer

    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        f"{sb_url}/rest/v1/{path}",
        data=data,
        headers=headers,
        method=method,
    )
    try:
        with urllib.request.urlopen(req, context=ctx, timeout=15) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def supabase_log_start(job_name: str) -> int | None:
    """
    fetch_logs に実行開始レコードを INSERT し、生成された id を返す。
    失敗しても None を返してスクリプトは継続。
    """
    if not _sb_env():
        return None
    try:
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        status, body = _sb_request(
            "POST", "fetch_logs",
            body={
                "job_name":       job_name,
                "started_at":     now,
                "status":         "failed",   # 万が一スクリプトが途中終了した場合も failed になる
                "fetched_count":  0,
                "new_count":      0,
                "duplicate_count": 0,
                "error_count":    0,
            },
            prefer="return=representation",
        )
        if status in (200, 201) and body:
            rows = json.loads(body)
            if isinstance(rows, list) and rows:
                return rows[0].get("id")
    except Exception as e:
        log(f"⚠️  Supabase log_start エラー: {e}")
    return None


def supabase_log_end(log_id: int | None, status: str,
                     fetched: int, new_count: int,
                     dupes: int, errors: int,
                     error_detail: str | None = None) -> None:
    """fetch_logs の実行結果を PATCH で更新する。log_id が None の場合はスキップ。"""
    if log_id is None or not _sb_env():
        return
    try:
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        patch_body: dict = {
            "finished_at":    now,
            "status":         status,
            "fetched_count":  fetched,
            "new_count":      new_count,
            "duplicate_count": dupes,
            "error_count":    errors,
        }
        if error_detail:
            patch_body["error_detail"] = error_detail[:1000]
        _sb_request(
            "PATCH", f"fetch_logs?id=eq.{log_id}",
            body=patch_body,
            prefer="return=minimal",
        )
    except Exception as e:
        log(f"⚠️  Supabase log_end エラー: {e}")


def supabase_update_fetch_state(job_name: str) -> None:
    """fetch_state の last_success_at / last_run_at を現在時刻に更新する。"""
    if not _sb_env():
        return
    try:
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        _sb_request(
            "PATCH", f"fetch_state?job_name=eq.{job_name}",
            body={"last_success_at": now, "last_run_at": now, "updated_at": now},
            prefer="return=minimal",
        )
    except Exception as e:
        log(f"⚠️  Supabase fetch_state 更新エラー: {e}")


def resolve_store_ids(entries: list[dict], resolver=None) -> tuple[int, int]:
    """
    CC-2C: entries の store_name を store_resolver（canonical stores マスタ）で解決し、
    成功分だけ store_id を付与する。

    canonicalization は enrichment（メタデータ付与）であり collector filter ではない。
    未解決・resolver 未初期化のいずれの場合も entries から一切除外しない（fail-open）。
    既に store_id が設定済みの entry は上書きしない（既存値を尊重）。

    save_complete()（merge 経路）内の同等ブロックと同じ store_resolver・同じ
    confidence 閾値で判定する（独自の fuzzy/threshold/店舗名クリーンアップは持たない）。

    CC-2C1: unresolved 時に resolver.save_unknown()（unknown_stores への
    telemetry write）は呼ばない。この関数の責務は store_id enrichment のみで、
    unknown-store telemetry の記録は別責務（既存 save_complete() 側のみが担う）。
    実測により resolution=merge-duplicates が unknown_stores の実際の unique
    制約に対して機能しておらず、同一 raw_name でも行が際限なく増え続ける
    （count が実際には集約されない）ことを確認済み。matrix 7 並列の partial
    経路にこの write をそのまま持ち込むと、この非冪等な増殖を最大 7 倍に
    増幅するリスクがあるため、partial 経路では意図的に呼ばない。

    戻り値: (resolved件数, unresolved件数)
    """
    if resolver is None:
        try:
            from store_resolver import get_resolver as _get_store_resolver
            resolver = _get_store_resolver()
        except (ImportError, Exception):
            resolver = None
    if not resolver:
        return 0, 0

    try:
        resolver._ensure_loaded()
    except Exception:
        # resolver 側の load 失敗はここでも fail-open にする（canonicalization の
        # 失敗で report 自体を失わないため）。実 StoreResolver._load() は内部で
        # 例外を握り潰し self._stores=[] にする設計だが、念のため二重に保護する。
        return 0, 0

    resolved_n = 0
    unresolved_n = 0
    for e in entries:
        if e.get("store_id"):
            continue  # 既存値を尊重（別解決で上書きしない）
        store_name = (e.get("store") or "").strip()
        if not store_name:
            continue
        resolved = resolver.resolve(store_name)
        if resolved:
            e["store_id"] = resolved["store_id"]
            resolved_n += 1
        else:
            # CC-2C1: unknown_stores への write はしない(責務外・非冪等増殖リスク回避)
            unresolved_n += 1
    return resolved_n, unresolved_n


def supabase_write_complete(entries: list[dict]) -> tuple[int, int]:
    """
    complete_reports テーブルに UPSERT（ON CONFLICT DO UPDATE）。

    ・保存するフィールド: id, date, report_time, store_name, machine, machine_id,
                          slot_number, x_url, collected_at
    ・保存しないフィールド: text（本文）, images（画像配列）, image_url（画像URL）← 転載禁止
    ・DB保存前に machine_resolver で機種名を正規化・解決する（CLAUDE.md 参照）
    ・重複 ID は INSERT をスキップし duplicate_count に加算
    ・Supabase 書き込み失敗時は (0, 0) を返してスクリプトを継続

    戻り値: (new_count, duplicate_count)
    """
    if not entries or not _sb_env():
        # CC-QUALITY-3E3A: このentries分は一切処理されないため、telemetry metadataが
        # 残留する。DBアクセスは発生させず、ローカルなpopのみ行ってcleanupする。
        for _e in entries:
            _MACHINE_EXTRACTION_META.pop(id(_e), None)
        return 0, 0

    # DB保存前に機種名を解決するリゾルバを初期化（失敗時は None で継続）
    resolver = None
    try:
        import os as _os, sys as _sys
        _scripts_dir = _os.path.dirname(_os.path.abspath(__file__))
        if _scripts_dir not in _sys.path:
            _sys.path.insert(0, _scripts_dir)
        from machine_resolver import get_resolver
        resolver = get_resolver()
    except (ImportError, Exception):
        pass  # machine_resolver 未インストール時はスキップ（スクリプトは継続）

    total_new = 0
    total_dup = 0
    BATCH_SIZE = 100

    for i in range(0, len(entries), BATCH_SIZE):
        batch = entries[i : i + BATCH_SIZE]

        rows: list[dict] = []
        for e in batch:
            x_url = (e.get("x_url") or "").strip()
            if not x_url:
                # CC-QUALITY-3E3A: このentryを処理しないままbatchを抜けるため、
                # 対応するtelemetry metadataも同時にcleanupする（残留防止）。
                _MACHINE_EXTRACTION_META.pop(id(e), None)
                continue   # x_url は NOT NULL のため空行はスキップ

            # DB保存前に機種名正規化・解決（CLAUDE.md: DB保存前に必ず正規化）
            raw_machine = e.get("machine") or ""
            official_machine: str | None = raw_machine or None
            machine_id: str | None = None
            # CC-QUALITY-3E3A: resolved/unresolved/resolver例外/resolver未使用のいずれの
            # 経路でも、このentryのtelemetry metadataを必ず1回だけpopする（残留=誤相関の防止）。
            # finallyはresolve()が例外を送出した場合でも実行され、例外自体は再送出される
            # （既存のexception policyは変更しない）。
            try:
                if resolver and raw_machine and raw_machine != "不明":
                    _meta = _MACHINE_EXTRACTION_META.get(id(e))
                    # CC-QUALITY-3K: 解決はsave_partial()と共有する唯一の正規経路を使う。
                    # save_partial()でT3に成功したentryはmachineが公式名に書き換わっており、
                    # ここではoriginal解決が成功する（T3は再評価されない）。save_partial()で
                    # T3を試行して失敗したentryは meta["t3_attempted"] によりここで再試行しない。
                    resolved = _resolve_machine_with_t3(resolver, raw_machine, _meta)
                    if resolved:
                        official_machine = resolved["official_name"]
                        machine_id       = resolved["machine_id"]
                        _qcount("MACHINE_RESOLVED")
                        _record_extraction_telemetry(_meta, resolved=True)
                    else:
                        # 85% 未満 → unknown_machines に保存（AI 推測のみでは確定しない）
                        # T3 fallbackも失敗した場合を含め、常にORIGINAL raw_machineを保存する
                        # （truncated候補を保存することはない＝fail-open元の意味論を維持）。
                        resolver.save_unknown(raw_machine, x_url)
                        _qcount("MACHINE_UNRESOLVED")
                        _record_extraction_telemetry(_meta, resolved=False)
            finally:
                _MACHINE_EXTRACTION_META.pop(id(e), None)

            row: dict = {
                "id":           e["id"],
                "date":         e.get("date") or None,
                "report_time":  e.get("time") or None,       # "time" → DB の "report_time"
                "x_url":        x_url,
                "collected_at": e.get("collected_at")
                                or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                # text / images / image_url は意図的に送信しない
            }
            # NULL値は含めない: ON CONFLICT DO UPDATE で既存の正常値をNULLで上書きしないため
            if e.get("store") or None:
                row["store_name"] = e["store"]
            if e.get("slot_number") or None:
                row["slot_number"] = e["slot_number"]
            if official_machine:
                row["machine"] = official_machine
            if machine_id:
                row["machine_id"] = machine_id   # 解決済みのみ: NULL上書きを防止
            if e.get("store_id"):
                row["store_id"] = e["store_id"]
            rows.append(row)

        if not rows:
            continue

        # PostgREST のバルク INSERT は「配列内の全オブジェクトが同一キー構成」であることを
        # 要求する（キーが揃っていないと PGRST102 "All object keys must match" で
        # バッチ全体が 400 で失敗し 1 件も保存されない）。
        # 一方でここでは NULL 上書き防止のため行ごとに存在するキーだけを載せているので、
        # 行ごとにキー構成が異なる。そこで「同一キー構成」ごとにグループ化して個別に
        # POST する。これで NULL 上書き防止を保ったままバルク INSERT の制約を満たす。
        groups: dict[tuple[str, ...], list[dict]] = {}
        for row in rows:
            sig = tuple(sorted(row.keys()))
            groups.setdefault(sig, []).append(row)

        for group_rows in groups.values():
            try:
                status, body = _sb_request(
                    "POST", "complete_reports",
                    body=group_rows,
                    # merge-duplicates = ON CONFLICT DO UPDATE SET (payload列のみ更新)
                    # NULL値はpayloadから除外済みのため既存の正常値を上書きしない
                    # return=representation で実際に INSERT/UPDATE された行数を取得
                    prefer="resolution=merge-duplicates,return=representation",
                )
                if status in (200, 201):
                    inserted = len(json.loads(body)) if body else 0
                    total_new += inserted
                    total_dup += len(group_rows) - inserted
                else:
                    err_text = body.decode(errors="replace")[:200] if body else ""
                    log(f"⚠️  Supabase complete_reports HTTP {status}: {err_text}")
                    # Supabase エラーでもスクリプトは継続
            except Exception as e:
                log(f"⚠️  Supabase complete_reports 書き込みエラー: {e}")
                # スクリプトは継続

    if total_new or total_dup:
        log(f"☁️  Supabase: 新規{total_new}件 / 重複skip{total_dup}件")

    return total_new, total_dup


# ── 機種名NG（誤抽出されやすい非機種名文字列）────────────────────────
MACHINE_NAME_NG = {
    "不明",  # 機種名が特定できなかったエントリ（フィードには表示するがランキング除外）
    "コンプリート達成", "コンプリート機能", "コンプリート", "お客様",
    "ありがとうございます", "発動", "作動", "本日", "達成", "発生",
    "機能", "番台", "スロット", "パチスロ", "スマスロ", "来店",
    "誠におめ", "おめでとう", "おめでとうございます", "おめでとうございます！", "ございます",
    "コンプ", "完走", "出玉", "今日", "昨日",
    # 誤抽出フレーズ
    "コンプリート達成しました", "コンプリートおめ", "コンプリート達成おめ",
    "にてコンプリート達成されました", "にてコンプリート達成しました",
    "はコンプリート機能発動", "よりコンプリート達成", "、コンプリート",
    "は本日の遊技は終了となりました…",
    "コンプリート機能発動の為、本日は停止となります。",
    # 投稿文の断片・X username・その他誤抽出
    "お客様より", "真打じゃない方の吉宗より",
    "から、、、", "にて...", "にて…", "コーナー", "オススメ機種",
    "閉店間際になんと", "なんと２台同時",
    "▶︎▶︎▶︎▶︎", ")じゃないよね????", "・スマスロは", "TT-KR",
    "18000枚Over", "コンプおめ", "誠におめ",
    "コンプリート機能発動", "今週のオススメ機種", "でコンプリート～",
    "カバネリ4台", "コーナー",
    "にて...", "にて…", "から、、、",
    "おめでとうございます！！！！！！", "おめでとうございます！！！！！",
    # 今回追加: 抽出ゴミ
    "から", "がお見事", "にて", "er", "コンプおめ", "＋9000枚", "ＬＥＴＥ",
    "から...", "𝟡𝟝,𝟘𝟘𝟘玉",
}

# ── 機種名の表記ゆれ正規化マップ ────────────────────────────────────
# キー: 元の表記（部分一致でOK）→ 値: 統一後の正式名称
# 長いパターンを先に書くこと（「ヴァルヴレイヴ2」より先に「革命機ヴァルヴレイヴ」）
MACHINE_NORMALIZE: list[tuple[str, str]] = [
    # スマスロ北斗の拳転生の章2（先に書く：「転生」より長いパターンを優先）
    ("転生の章2",             "スマスロ北斗の拳転生の章2"),
    ("転生の章Ⅱ",            "スマスロ北斗の拳転生の章2"),
    ("転生の章２",            "スマスロ北斗の拳転生の章2"),
    ("転生2",                 "スマスロ北斗の拳転生の章2"),
    ("転生２",                "スマスロ北斗の拳転生の章2"),
    ("転生の章",              "スマスロ北斗の拳転生の章2"),   # 章番号省略も2に統一
    # 北斗転生系の表記ゆれ（番号なしも2026年時点では転生の章2）
    ("北斗の拳転生",          "スマスロ北斗の拳転生の章2"),
    ("北斗転生",              "スマスロ北斗の拳転生の章2"),
    # L革命機ヴァルヴレイヴ2
    ("革命機ヴァルヴレイヴ２", "L革命機ヴァルヴレイヴ2"),
    ("革命機ヴァルヴレイヴ2",  "L革命機ヴァルヴレイヴ2"),
    ("Lヴァルヴレイヴ2",       "L革命機ヴァルヴレイヴ2"),
    ("ヴァルヴレイヴ２",       "L革命機ヴァルヴレイヴ2"),
    ("ヴァルヴレイヴ2",        "L革命機ヴァルヴレイヴ2"),
    ("ヴァルヴレイヴ",         "L革命機ヴァルヴレイヴ2"),
    # L炎炎ノ消防隊2（prefix 付きのみ保持。prefix なし → AMBIGUOUS_SERIES で unknown_machines 送り）
    ("Ｌ炎炎ノ消防隊２",      "L炎炎ノ消防隊2"),
    # 「炎炎ノ消防隊」「炎炎の消防隊」等 prefix なしは L炎炎(slot) と e炎炎/eフィーバー炎炎(pachinko) 両方存在
    # → MACHINE_NORMALIZE から除外。machine_resolver の AMBIGUOUS_SERIES で unknown_machines 送り
    # Lミリオンゴッド神々の軌跡
    ("Lミリオンゴッド神々の軌跡", "Lミリオンゴッド神々の軌跡"),
    ("ミリオンゴッド神々の軌跡",  "Lミリオンゴッド神々の軌跡"),
    ("ミリオンゴッド‐神々",    "Lミリオンゴッド神々の軌跡"),
    ("ミリオンゴッド-神々",    "Lミリオンゴッド神々の軌跡"),
    ("ミリオンゴッド",         "Lミリオンゴッド神々の軌跡"),
    # L甲鉄城のカバネリ海門決戦（長いパターンを先に書く）
    ("L甲鉄城のカバネリ海門決戦", "L甲鉄城のカバネリ海門決戦"),
    ("甲鉄城のカバネリ海門決戦",  "L甲鉄城のカバネリ海門決戦"),
    ("甲鉄城のカバネリ",          "L甲鉄城のカバネリ海門決戦"),
    ("カバネリ海門決戦",          "L甲鉄城のカバネリ海門決戦"),
    ("カバネリ",                  "L甲鉄城のカバネリ海門決戦"),
    ("甲鉄城",                    "L甲鉄城のカバネリ海門決戦"),
    # 「東京喰種」「北斗の拳」「北斗」はプレフィックスなしで slot/pachinko 両方存在
    # → MACHINE_NORMALIZE から除外。machine_resolver の AMBIGUOUS_SERIES で unknown_machines 送り
    # スマスロ北斗の拳（転生パターンは上で処理済み。prefix なし "北斗" は除外）
    # スマスロ攻殻機動隊
    ("攻殻機動隊",             "スマスロ攻殻機動隊"),
    # バジリスク絆2
    ("バジリスク絆２",         "バジリスク絆2"),
    ("バジリスク絆",           "バジリスク絆2"),
    ("バジリスク",             "バジリスク絆2"),
    # 吉宗（真打を先に書く・別機種）
    ("真打吉宗",               "L真打吉宗"),
    ("L吉宗",                  "L吉宗"),
    ("吉宗",                   "L吉宗"),
    # ゴッドイーター
    ("ゴッドイーター",         "スマスロゴッドイーター"),
    # 牙狼シリーズ（長いパターン先・e牙狼12黄金騎士極限は保持）
    ("e牙狼12黄金騎士極限",    "e牙狼12黄金騎士極限"),
    ("牙狼",                   "e牙狼12"),
    # L沖ドキDUO アンコール
    ("L沖ドキDUO アンコール",  "L沖ドキDUO アンコール"),
    ("沖ドキ！DUOアンコール",  "L沖ドキDUO アンコール"),
    ("沖ドキDUOアンコール",    "L沖ドキDUO アンコール"),
    ("沖ドキDUO アンコール",   "L沖ドキDUO アンコール"),
    ("沖ドキDUO",              "L沖ドキDUO アンコール"),
    ("沖ドキ",                 "L沖ドキDUO アンコール"),
    # Lチバリヨ2ZB（全角・括弧表記ゆれを統一）
    ("チバリヨ２ＺＢ",         "Lチバリヨ2ZB"),
    ("チバリヨ２ZB",           "Lチバリヨ2ZB"),
    ("チバリヨ2ZB",            "Lチバリヨ2ZB"),
    ("チバリヨ2",              "Lチバリヨ2ZB"),
    ("チバリヨ",               "Lチバリヨ2ZB"),
    # eバイオハザード6（型番・括弧ゆれ統一）
    ("eバイオハザード6APN",     "eバイオハザード6"),   # APN型番ゆれ
    ("eバイオハザード6",        "eバイオハザード6"),
    ("ｅバイオハザード６",      "eバイオハザード6"),
    ("eバイオ",                "eバイオハザード6"),
    # eフィーバーキン肉マン（eFキン肉マン / eFEVERキン肉マン / eキン肉マン 統一）
    ("eFEVERキン肉マン",        "eフィーバーキン肉マン"),
    ("eFキン肉マン",            "eフィーバーキン肉マン"),
    ("eＦキン肉マン",           "eフィーバーキン肉マン"),
    ("eフィーバーキン肉マン",    "eフィーバーキン肉マン"),
    ("eキン肉マン",             "eフィーバーキン肉マン"),
    # シャーマンキング
    ("シャーマンキング",        "Lシャーマンキング"),
    # 新鬼武者3
    ("新鬼武者3",              "L新鬼武者3"),
    ("鬼武者3",                "L新鬼武者3"),
    # かぐや様
    ("かぐや様",               "Lかぐや様は告らせたい"),
    # スマスロバイオハザードRE:3
    ("バイオハザードRe：3",     "スマスロバイオハザードRE:3"),   # 全角コロン
    ("バイオハザードRe",        "スマスロバイオハザードRE:3"),
    ("バイオハザードRE:3",      "スマスロバイオハザードRE:3"),
    ("LバイオハザードRe",       "スマスロバイオハザードRE:3"),
    # Re:ゼロ
    ("Re:ゼロ",               "Re:ゼロから始める異世界生活"),
    ("リゼロ",                 "Re:ゼロから始める異世界生活"),
    # ゴジラ
    ("ゴジラ",                 "Lゴジラ"),
    # eフィーバーもののがたり系（Fが付く甘デジは別機種なので先に書いて保護する）
    ("eフィーバーもののがたりF", "eフィーバーもののがたりF"),  # 甘デジ・別機種（先に書く）
    ("eフィーバーもののがたり",  "eフィーバーもののがたり"),
    ("eFEVERもののがたり",       "eフィーバーもののがたり"),
    ("eもののがたり",           "eフィーバーもののがたり"),
    # eひきこまり吸血姫の悶々（「鬼」→「姫」誤記を統一）
    ("eひきこまり吸血鬼の悶々",     "eひきこまり吸血姫の悶々"),  # 鬼は誤字
    ("eひきこまり吸血姫の悶々FHV",  "eひきこまり吸血姫の悶々"),  # FHVバリアント
    ("eひきこまり吸血姫の悶々",     "eひきこまり吸血姫の悶々"),
    ("eひきこまり",                "eひきこまり吸血姫の悶々"),
    # eカケグルイ（型番・サブタイトルゆれを統一）
    ("eカケグルイ",                "eカケグルイ"),
    # e転生したらスライムだった件2
    ("転生したらスライムだった件",  "e転生したらスライムだった件2"),
    ("転スラ",                     "e転生したらスライムだった件2"),
    # 「からくりサーカス」prefix なしは Lからくりサーカス(slot) と Pフィーバーからくりサーカス(pachinko) 両方存在
    # → MACHINE_NORMALIZE から除外。machine_resolver の AMBIGUOUS_SERIES で unknown_machines 送り
    # L鉄拳6（「鉄拳6から一撃」等の余分なテキストは extract_machine で除去済）
    ("鉄拳6",                      "L鉄拳6"),
    ("鉄拳",                       "L鉄拳6"),
    # モンキーターン系（LモンキーターンとモンキーターンVは別機種）
    ("LモンキーターンV",            "LモンキーターンV"),   # identity: 別機種保護
    ("Lモンキーターン",             "Lモンキーターン"),    # identity
    ("モンキーターンV",             "モンキーターンV"),    # identity
    ("モンキーターン",              "Lモンキーターン"),    # プレフィックスなし → Lモンキーターン
]

# 別機種として識別できる固有表記（NFKC 後に判定）。含む場合は MACHINE_NORMALIZE の部分一致で
# 既存機種名へ書き換えない（表示名の取り違え防止。集計自体は machine_id 基準）。
# 例: 「バジリスク～甲賀忍法帖～Ⅳ」を「バジリスク絆2」、「ミリオンゴッド一撃」を「神々の軌跡」と表示してしまう誤り。
_MACHINE_IDENTITY_GUARDS = (
    re.compile(r"甲賀忍法帖"),
    re.compile(r"天膳"),
    re.compile(r"天空の雷撃"),
    re.compile(r"ミリオンゴッド.{0,2}一撃"),
    re.compile(r"バジリスク\s*(?:4|iv)(?![0-9a-z])", re.I),
)


def _has_machine_identity_guard(name: str) -> bool:
    import unicodedata as _ud
    n = _ud.normalize("NFKC", name)
    return any(g.search(n) for g in _MACHINE_IDENTITY_GUARDS)


def normalize_machine(name: str) -> str | None:
    """機種名を正規化。NG文字列はNoneを返す。"""
    name = name.strip()
    # 短すぎ・空はスキップ
    if len(name) < 2:
        return None
    # NG文字列チェック
    if name in MACHINE_NAME_NG:
        return None
    # 数字のみ・記号のみはスキップ
    if re.match(r'^[\d\s]+$', name):
        return None
    # e/ｅ プレフィックス（パチンコ）の機種は、L/スマスロ名への正規化を適用しない
    # 「【e東京喰種】」のように括弧で囲まれた場合も e プレフィックスを正しく検出する
    name_stripped = re.sub(r'^[『「【〔\[\(（\s]+', '', name)
    is_pachinko_prefix = bool(re.match(r'^[eｅPＰ]', name_stripped))
    # 別機種として識別できる固有表記は書き換えない（表示名の取り違え防止）
    if _has_machine_identity_guard(name):
        return name
    # 正規化マップ適用（前方一致）
    for pattern, normalized in MACHINE_NORMALIZE:
        if pattern in name:
            # パチンコ機種をスロット名（L/スマスロ）に誤変換しない
            if is_pachinko_prefix and (
                normalized.startswith("L") or normalized.startswith("Ｌ")
                or normalized.startswith("スマスロ")
            ):
                continue
            return normalized
    return name


def update_ranking():
    """
    complete_info.json から月間・トータルランキングを集計して
    complete_ranking.json を更新する。
    店舗別・機種別のTOP5を月ごとに保持し、全期間集計も持つ。
    """
    from collections import Counter
    from datetime import timezone, timedelta

    JST = timezone(timedelta(hours=9))
    now_jst = datetime.now(JST)
    this_month = now_jst.strftime("%Y-%m")

    # ランキングは全履歴母集団から集計する（complete_info.json の30日フィードではなく
    # 日付別アーカイブ union）。monthly と total を同一母集団から毎回フル再計算する。
    all_data = load_ranking_history()


    # ── store_x_urls.json を読み込み（ランキングのX URLリンク用）
    STORE_X_URLS_JSON = Path(__file__).parent.parent / "public/store_x_urls.json"
    store_x_urls_map: dict = {}
    if STORE_X_URLS_JSON.exists():
        try:
            store_x_urls_map = json.loads(STORE_X_URLS_JSON.read_text(encoding="utf-8"))
        except Exception:
            pass

    # store_handles.json も store_name→x_url マップとして使用（store_x_urls.json を補完）
    STORE_HANDLES_JSON2 = Path(__file__).parent.parent / "public/store_handles.json"
    handle_to_store: dict[str, str] = {}  # handle → 正式店舗名（store空欄補完用）
    handle_to_store_id: dict[str, str] = {}  # handle → canonical store_id（確定対応のみ）
    if STORE_HANDLES_JSON2.exists():
        try:
            _sh2 = json.loads(STORE_HANDLES_JSON2.read_text(encoding="utf-8"))
            for _h2, _info2 in _sh2.items():
                if isinstance(_info2, dict) and _info2.get("store") and _info2.get("x_url"):
                    _sname2 = _info2["store"]
                    if _sname2 not in store_x_urls_map:
                        store_x_urls_map[_sname2] = _info2["x_url"]
                    # handle → store_name マップ（(店舗名不明) は除外）
                    if _sname2 and _sname2 != "(店舗名不明)":
                        handle_to_store[_h2.lower()] = _sname2
                # handle → canonical store_id（store_id 解決済＝完全一致/一意対応のみ）
                if isinstance(_info2, dict) and _info2.get("store_id"):
                    handle_to_store_id[_h2.lower()] = _info2["store_id"]
                    _xh2 = (_info2.get("x_url") or "").split("/status/")[0].rstrip("/").split("/")[-1].lower()
                    if _xh2:
                        handle_to_store_id[_xh2] = _info2["store_id"]
        except Exception:
            pass

    def _resolve_store_id(e: dict) -> str | None:
        """レコードの store_id を返す。無ければ x_url ハンドル→store_id 対応表で解決（確定分のみ）。"""
        sid = e.get("store_id")
        if sid:
            return sid
        u = e.get("x_url") or ""
        if u:
            h = u.split("/status/")[0].rstrip("/").split("/")[-1].lower()
            return handle_to_store_id.get(h)
        return None

    # ── 店舗名の表記ゆれ正規化マップ（ランキング集計用）
    STORE_NORMALIZE: list[tuple[str, str]] = [
        ("楽園ハッピーロード大山 店長石川＠アカウント", "楽園ハッピーロード大山店"),
    ]

    # x_url のアカウントハンドル → 正式店舗名（スペース区切りの支店名対応）
    X_URL_STORE_OVERRIDE: dict[str, str] = {
        "rakuenikebukuro": "楽園池袋店ゲートウェイ",
        "Rakuen_GS":       "楽園池袋店グリーンサイド",
        "rakuen_gs":       "楽園池袋店グリーンサイド",
    }

    def normalize_store(name: str, x_url: str = "") -> str:
        # x_url ベースの補正（優先）
        if x_url:
            handle = x_url.split("/status/")[0].rstrip("/").split("/")[-1]
            if handle in X_URL_STORE_OVERRIDE:
                return X_URL_STORE_OVERRIDE[handle]
        for pattern, normalized in STORE_NORMALIZE:
            if name == pattern:
                return normalized
        return name

    # ── 集計方針（月間・トータルを同一母集団 all_data から毎回フル再計算）───────────
    # ・既存 monthly の保持/継ぎ足しはしない（過去値を信用せず全月再構築）
    # ・1レコード=1ヶ月（JST の date[:7]。ファイル名でなくレコードの発生日で判定）
    # ・total_count = 対象レコード全件数（monthly 各月の合計 == total で整合）
    # ・機種は machine_id で集計（表記ゆれ吸収・別機種の誤結合防止）。machine_id なしは
    #   機種ランキング対象外だが total_count・店舗集計には算入（#10 既存公開仕様と統一）
    # ・店舗は store_id 基準で集計（同一店舗の表記ゆれ・複数アカウントを1店舗に統合）。
    #   store_id 未確定レコードは従来どおり正規化店舗名で集計（別枠）。出力キーは表示名
    #   （canonical 店舗名）を保持し store_complete_counts/stores の name キー互換を維持。
    #   いずれも 1レコード=1キー のため total_count == Σ monthly は不変。
    # ・top10 への slice は全件集計後に実施
    month_records:                  dict[str, int]     = {}
    month_store_counter:            dict[str, Counter] = {}
    month_slot_machine_counter:     dict[str, Counter] = {}   # key = machine_id
    month_pachinko_machine_counter: dict[str, Counter] = {}   # key = machine_id

    total_records = 0
    total_store_counter:            Counter = Counter()
    total_slot_machine_counter:     Counter = Counter()       # key = machine_id
    total_pachinko_machine_counter: Counter = Counter()       # key = machine_id
    machine_id_name:                dict[str, str] = {}       # machine_id → 表示名(正式名)

    # ── store_id → canonical 表示名（store_id 基準集約用）。store_id を持つレコードの
    #    正規化店舗名を多数決で1つに寄せ、表記ゆれ・複数アカウントを1店舗に統合する。
    _sid_name_votes: dict[str, Counter] = {}
    for e in all_data:
        sid = _resolve_store_id(e)
        if not sid:
            continue
        nm = normalize_store((e.get("store") or "").strip(), e.get("x_url") or "")
        if nm and nm != "店舗不明":
            _sid_name_votes.setdefault(sid, Counter())[nm] += 1
    store_id_display: dict[str, str] = {sid: c.most_common(1)[0][0] for sid, c in _sid_name_votes.items()}
    _store_with_sid = 0
    _store_without_sid = 0

    for e in all_data:
        d = e.get("date", "")
        if not d or len(d) < 7:
            continue
        ym = d[:7]  # JST の発生日ベース "YYYY-MM"
        month_records[ym] = month_records.get(ym, 0) + 1
        total_records += 1

        # 店舗: store_id があれば store_id 基準（表記ゆれ・複数アカウントを統合）、
        #        無ければ正規化店舗名で集計（別枠）。出力キーは表示名を保つ。
        _raw_store = (e.get("store") or "").strip()
        if not _raw_store:
            _sh_key = (e.get("store_handle") or "").lower()
            if _sh_key and _sh_key in handle_to_store:
                _raw_store = handle_to_store[_sh_key]
        _sid = _resolve_store_id(e)
        if _sid and _sid in store_id_display:
            store = store_id_display[_sid]
            _store_with_sid += 1
        else:
            store = normalize_store(_raw_store, e.get("x_url") or "")
            if _sid:
                _store_with_sid += 1
            else:
                _store_without_sid += 1
        if store and store not in ("店舗不明",):
            month_store_counter.setdefault(ym, Counter())[store] += 1
            total_store_counter[store] += 1

        # 機種（machine_id 基準。machine_id なしは機種ランキング対象外）
        mid = e.get("machine_id")
        if mid:
            disp = normalize_machine(e.get("machine") or "") or (e.get("machine") or "").strip()
            if disp:
                machine_id_name.setdefault(mid, disp)
                mt = e.get("machine_type") or get_machine_type(e.get("machine") or "")
                if mt == "pachinko":
                    month_pachinko_machine_counter.setdefault(ym, Counter())[mid] += 1
                    total_pachinko_machine_counter[mid] += 1
                else:
                    month_slot_machine_counter.setdefault(ym, Counter())[mid] += 1
                    total_slot_machine_counter[mid] += 1

    def _make_store_items(counter: Counter) -> list:
        items = []
        for i, (name, cnt) in enumerate(counter.most_common(10)):
            item: dict = {"rank": i + 1, "name": name, "count": cnt}
            x_url = store_x_urls_map.get(name)
            if x_url:
                item["x_url"] = x_url
            items.append(item)
        return items

    def _make_machine_items(counter: Counter) -> list:
        # counter は machine_id → count。表示名は machine_id_name（正式名）で解決。
        return [{"rank": i + 1, "name": machine_id_name.get(mid, mid), "count": cnt}
                for i, (mid, cnt) in enumerate(counter.most_common(10))]

    # ── 月別（全履歴に存在する全月を再構築。過去値の保持なし）
    monthly_array = []
    for ym in sorted(month_records.keys(), reverse=True):
        y_part, m_part = ym.split("-")
        monthly_array.append({
            "month":             ym,
            "label":             f"{y_part}年{int(m_part)}月",
            "total_count":       month_records[ym],
            "stores":            _make_store_items(month_store_counter.get(ym, Counter())),
            "slot_machines":     _make_machine_items(month_slot_machine_counter.get(ym, Counter())),
            "pachinko_machines": _make_machine_items(month_pachinko_machine_counter.get(ym, Counter())),
        })

    # ── トータル（同一母集団 all_data の全期間集計）
    total_stores_top            = _make_store_items(total_store_counter)
    total_slot_machines_top     = _make_machine_items(total_slot_machine_counter)
    total_pachinko_machines_top = _make_machine_items(total_pachinko_machine_counter)

    # ── store_complete_counts（店舗ページ用・全期間店舗集計と一致）
    store_complete_counts = dict(total_store_counter.most_common())

    ranking = {
        "generated_at": now_jst.strftime("%Y-%m-%dT%H:%M:%S+09:00"),
        "monthly":       monthly_array,
        "total": {
            "stores":            total_stores_top,
            "slot_machines":     total_slot_machines_top,
            "pachinko_machines": total_pachinko_machines_top,
            "total_count":       total_records,   # = Σ monthly.total_count（整合保証）
        },
        "store_complete_counts": store_complete_counts,
        # store_id 基準集約のカバレッジ（透明性・別枠内訳）。既存 consumer は無視可。
        "store_id_coverage": {
            "records_with_store_id":    _store_with_sid,
            "records_without_store_id": _store_without_sid,
            "canonical_store_ids":      len(store_id_display),
        },
    }

    import tempfile
    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=RANKING_JSON.parent, delete=False, suffix=".tmp"
    ) as tf:
        json.dump(ranking, tf, ensure_ascii=False, indent=2)
        tmp_path = tf.name
    os.replace(tmp_path, RANKING_JSON)

    log(f"🏆 ランキング更新: 月別{len(monthly_array)}ヶ月分 / トータル店舗TOP{len(total_stores_top)} / スロット機種TOP{len(total_slot_machines_top)}")

    # ── store_handles.json を最新データで更新（新規ハンドルの自動登録）───────────
    STORE_HANDLES_JSON = Path(__file__).parent.parent / "public/store_handles.json"
    try:
        existing_handles: dict = {}
        if STORE_HANDLES_JSON.exists():
            existing_handles = json.loads(STORE_HANDLES_JSON.read_text(encoding="utf-8"))

        # 全エントリから handle を抽出してカウント
        handle_count: dict[str, int] = {}
        handle_store: dict[str, str] = {}
        for e in all_data:
            url = e.get("x_url", "")
            store = (e.get("store") or "").strip()
            if url and "/status/" in url:
                handle = url.split("/status/")[0].rstrip("/").split("/")[-1].lower()
                if handle:
                    handle_count[handle] = handle_count.get(handle, 0) + 1
                    if store and len(store) >= 3:
                        # クリーン済み店舗名を優先（装飾なし・より長い）
                        cur_store = handle_store.get(handle, "")
                        if not cur_store or len(store) >= len(cur_store):
                            handle_store[handle] = store

        # 既存ハンドルを更新・新規追加
        added = 0
        for handle, count in handle_count.items():
            if handle not in existing_handles:
                sname = handle_store.get(handle, "")
                if not sname:
                    continue  # 店舗名不明のハンドルは追加しない（個人アカウント混入防止）
                existing_handles[handle] = {
                    "store": sname,
                    "x_url": f"https://x.com/{handle}",
                    "count": count,
                }
                added += 1
            else:
                existing_handles[handle]["count"] = count
                # 店舗名も更新（装飾除去後により良い名称があれば）
                cur = existing_handles[handle].get("store", "")
                new = handle_store.get(handle, "")
                if new:
                    new_clean = _clean_author_name(new)
                    cur_clean = _clean_author_name(cur) if cur else ""
                    # クリーン名が既存より良い（より具体的・装飾なし）場合のみ更新
                    if new_clean and new_clean != cur_clean and len(new_clean) >= len(cur_clean):
                        existing_handles[handle]["store"] = new_clean

        # count降順でソート
        sorted_handles = dict(sorted(existing_handles.items(), key=lambda x: -(x[1].get("count", 0) if isinstance(x[1], dict) else 0)))

        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", dir=STORE_HANDLES_JSON.parent, delete=False, suffix=".tmp"
        ) as tf2:
            json.dump(sorted_handles, tf2, ensure_ascii=False, indent=2)
            tmp2 = tf2.name
        os.replace(tmp2, STORE_HANDLES_JSON)
        if added:
            log(f"📋 store_handles.json 更新: {added}件新規追加 / 計{len(sorted_handles)}店舗")
    except Exception as _she:
        log(f"⚠️ store_handles.json 更新エラー: {_she}")


def save_partial(new_entries: list[dict], today_str: str, mode_name: str) -> int:
    """--partial モード: complete_partial_{mode}.json に書き出す。

    machine_resolver で解決済みのエントリのみを対象日付フィルタ後に保存。
    merge_complete_data.py が複数の部分ファイルを統合して complete_info.json を更新する。
    """
    from datetime import timezone as _tz, timedelta as _td
    _JST = _tz(_td(hours=9))
    cutoff = (datetime.now(_JST) - _td(days=30)).strftime("%Y-%m-%d")

    # 日付フィルタ
    valid = [e for e in new_entries
             if e.get("date", "") >= cutoff and e.get("date", "") <= today_str]

    # machine_resolver
    try:
        import sys as _sys2, os as _os2
        _sd = _os2.path.dirname(_os2.path.abspath(__file__))
        if _sd not in _sys2.path:
            _sys2.path.insert(0, _sd)
        from machine_resolver import get_resolver as _get_resolver
        _pr = _get_resolver()
    except Exception:
        _pr = None

    if _pr:
        resolved_entries = []
        unresolved = 0
        for e in valid:
            raw = (e.get("machine") or "").strip()
            if not raw or raw == "不明":
                unresolved += 1
                continue
            # CC-QUALITY-3K: keep/drop/unknownの判断より前に、T3を含む正規の解決経路を使う。
            # T3成功時は公式名で保持され（save_unknownは呼ばれない）、partial→merge→
            # complete_info.json→ランキングまで届く。失敗時はoriginal rawでsave_unknownする。
            res = _resolve_machine_with_t3(_pr, raw, _MACHINE_EXTRACTION_META.get(id(e)))
            if res:
                e["machine"] = res["official_name"]
                e["machine_type"] = res["machine_type"]
                e["machine_id"] = res["machine_id"]
                resolved_entries.append(e)
            else:
                _pr.save_unknown(raw, e.get("x_url", ""))
                unresolved += 1
        if unresolved:
            log(f"⚠️  machine_id 未解決 {unresolved}件を除外")
        valid = resolved_entries

    partial_path = COMPLETE_JSON.parent / f"complete_partial_{mode_name}.json"
    partial_path.write_text(
        json.dumps(valid, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    log(f"📦 部分結果: {len(valid)}件 → {partial_path.name}")
    return len(valid)


def select_rotated_handles(active_handles: list, window: int, hour: int) -> list:
    """
    CC-AUTO-2: count>=1 の対象アカウントが window 件を超える場合に、
    JST時刻(0-23時)ベースの決定論的 rotation で対象 window を選ぶ純粋関数。

    従来は count 降順の上位 window 件に固定していたため、window を超える分の
    アカウントが恒久的に direct handle 収集の対象外になっていた（keyword 検索での
    偶発的な再発見のみ）。本関数は state file・DB・乱数を一切使わず、hour だけから
    決定論的にオフセットを計算し、1日(24時間)のうちに全アカウントが少なくとも
    1回は window 内に入ることを保証する。

    - active_handles は (handle, info) の list。呼び出し側で
      count 降順 + handle 名(tie-break) の安定ソート済みであること。
    - window 以下の場合はそのまま全件返す（従来どおり・rotation不要）。
    - offset は hour=0 で 0、hour=23 で (total-window) にちょうど到達するよう
      線形補間する。隣接 hour 間のoffset差は window よりも十分小さいため、
      1日を通して隙間なく全区間をカバーできる。
    - 同じ hour なら常に同じ結果（determinism・no random shuffle）。
    """
    total = len(active_handles)
    if total <= window:
        return list(active_handles)
    max_offset = total - window
    # hour: 0-23 → offset: 0-max_offset に線形マッピング(23時でちょうど上限に到達)
    offset = round(hour * max_offset / 23) if max_offset > 0 else 0
    rotated = active_handles[offset:] + active_handles[:offset]
    return rotated[:window]


def select_run_rotated_handles(active_handles: list, window: int, run_number) -> list:
    """
    CC-AUTO-4: 「時刻」ではなく「実際に成立した workflow run」を rotation の種にする
    決定論的 window 選択。state file・DB cursor・乱数は使わない。

    背景: CC-AUTO-3 の監査で、GitHub Actions の concurrency 制約により scheduled
    trigger の一部が実行されずに終わる（少なくとも run object が観測できる形では
    作成されない）ことを確認した。時刻ベースの rotation(select_rotated_handles) は
    「24 hour 分の trigger が全部実行される」ことを前提にすると理論値ぴったりだが、
    trigger が欠落する環境では取りこぼしうる。github.run_number は GitHub Actions が
    そのワークフロー専用に「新しい run が実際に作成されるたび」単調増加させる値で、
    trigger が欠落した回はそもそも増加しない。したがって run_number を種にすれば、
    「実際に成立した run の回数」だけに基づいて rotation が進む。
    (rerun では run_number は変わらない = 同一 run の再試行では同じ target になる。
     run_attempt は使わない。)

    設計(N=total, W=window に一般化。383/200 に固定しない):
      - N <= W: 全件返す(rotation不要)。
      - W*2 >= N: 2-window で足りる。offset=0 と offset=(N-W) を run_number の偶奇で
        交互に選ぶ。2つの window の union は必ず N 全体をカバーする
        (0..W-1 と N-W..N-1 の間に隙間がない: W-1 >= N-W-1 ⟺ 2W >= N)。
      - それ以外(N > 2W): num_windows = ceil(N/W) 個の window に一般化し、
        offset を 0 〜 (N-W) の範囲に均等配置して run_number % num_windows で選ぶ。
        隣接 offset 間の差が W 未満である限り隙間なく全区間をカバーする。

    run_number が取得できない(None)場合は offset=0 側に倒す(呼び出し側で
    時刻ベース rotation にフォールバックする設計を推奨。ここでは単に安全側の
    デフォルト値として扱う)。
    """
    total = len(active_handles)
    if total <= window:
        return list(active_handles)
    if run_number is None:
        run_number = 0
    try:
        run_number = int(run_number)
    except (TypeError, ValueError):
        run_number = 0

    max_offset = total - window
    if window * 2 >= total:
        # 2-window design: run_numberの偶奇でAとBを交互に選ぶ
        offset = 0 if run_number % 2 == 0 else max_offset
    else:
        # 一般化 cycle design: N > 2W の場合
        num_windows = -(-total // window)  # ceil(total / window)
        idx = run_number % num_windows
        step = max_offset / (num_windows - 1) if num_windows > 1 else 0
        offset = round(idx * step)
        offset = min(offset, max_offset)

    rotated = active_handles[offset:] + active_handles[:offset]
    return rotated[:window]


def _main_impl():
    parser = argparse.ArgumentParser()
    parser.add_argument("--headless", action="store_true")
    parser.add_argument("--date", default=None)
    parser.add_argument("--mode", default="all",
        choices=["all", "handle_a", "handle_b", "handle_c", "handle_d",
                 "keyword_a", "keyword_b", "keyword", "handle", "manager"],
        help="収集モード: handle_a=上位50 / handle_b=51-100 / handle_c=101-150 / handle_d=151-200 / manager=店長専用 / keyword_a/b=キーワード前後半")
    parser.add_argument("--partial", action="store_true",
        help="部分収集モード: complete_partial_{mode}.json に書き出す（merge_complete_data.py で統合）")
    args = parser.parse_args()

    reset_quality_counters()  # CC-QUALITY-2M: プロセス内カウンタを明示的に初期状態から開始
    # CC-HEALTH-1: job 品質テレメトリの初期化（観測のみ・値は ID/番号/モードのみ）
    _HEALTH.reset()
    global _HEALTH_EMITTED
    _HEALTH_EMITTED = False
    _health_started_at = _health_now()
    _HEALTH.set_meta(run_id=os.environ.get("GITHUB_RUN_ID"),
                     run_number=os.environ.get("GITHUB_RUN_NUMBER"), shard=args.mode)

    # playwright が必要な処理の場合はここで確認
    if not HAS_PLAYWRIGHT:
        print("❌ playwright not installed. Run: pip install playwright && playwright install chromium")
        sys.exit(1)

    # GH Actions は UTC で動くので JST (+9h) に変換する
    if args.date:
        today = args.date
    else:
        from datetime import timezone, timedelta
        JST = timezone(timedelta(hours=9))
        today = datetime.now(JST).strftime("%Y-%m-%d")

    # ── 既知店舗の from:handle クエリを生成（キーワード検索より高精度・0%フォールスポジティブ）
    STORE_HANDLES_JSON = Path(__file__).parent.parent / "public/store_handles.json"
    handle_queries: list[str] = []
    store_handles_data: dict = {}   # タイムライン収集フェーズでも参照する
    if STORE_HANDLES_JSON.exists():
        try:
            store_handles_data: dict = json.loads(STORE_HANDLES_JSON.read_text(encoding="utf-8"))
            # ハンドル → 店舗名マップをグローバルに登録（parse_tweet で使用）
            for h, info in store_handles_data.items():
                if isinstance(info, dict) and info.get("store"):
                    _HANDLE_TO_STORE[h.lower()] = info["store"]
                    _HANDLE_TO_INFO[h.lower()] = info
            log(f"📋 ハンドル→店舗名マップ {len(_HANDLE_TO_STORE)}件 登録")
            # count >= 1 の実績ある店舗アカウントを対象（direct query window: 200件）
            # CC-AUTO-2/4: 200件を超える分が恒久的に対象外にならないよう決定論的に
            # window をずらす。GITHUB_RUN_NUMBER(実際に成立した workflow run ごとに
            # 単調増加・GitHub Actions が全 step に自動提供)が取得できれば
            # select_run_rotated_handles を優先する(scheduled trigger が欠落しても
            # 「実際に成立した run の回数」だけに基づいて進むため、2 run 相当でほぼ
            # 全件を巡回できる)。取得できない(ローカル実行等)場合のみ、従来の
            # JST時刻ベース rotation にフォールバックする(fail-open・collector停止なし)。
            active_handles = [
                (h, info) for h, info in store_handles_data.items()
                if isinstance(info, dict) and info.get("count", 0) >= 1
                and info.get("type", "store") != "manager"
            ]
            # tie-break に handle 名を加え、count 同値時も rotation が安定するようにする
            active_handles.sort(key=lambda x: (-x[1].get("count", 0), x[0]))
            _run_number = os.environ.get("GITHUB_RUN_NUMBER")
            if _run_number is not None:
                windowed_handles = select_run_rotated_handles(active_handles, 200, _run_number)
                _rotation_desc = f"run_number={_run_number}"
            else:
                from datetime import timezone as _tz, timedelta as _td
                _jst_hour = datetime.now(_tz(_td(hours=9))).hour
                windowed_handles = select_rotated_handles(active_handles, 200, _jst_hour)
                _rotation_desc = f"JST{_jst_hour}時台window(GITHUB_RUN_NUMBER未取得のためfallback)"
            handle_queries = [f"from:{h} コンプリート" for h, _ in windowed_handles]
            log(f"📋 from:handle クエリ {len(handle_queries)}件 追加"
                f"（対象{len(active_handles)}件中 {_rotation_desc}）")

            # 店長・副店長・主任アカウント（count閾値なし・全件対象）
            manager_handles_list = [
                (h, info) for h, info in store_handles_data.items()
                if isinstance(info, dict) and info.get("type") == "manager"
            ]
            manager_handles_list.sort(key=lambda x: -x[1].get("count", 0))
            manager_queries = [f"from:{h} コンプリート" for h, _ in manager_handles_list]
            log(f"📋 manager from:handle クエリ {len(manager_queries)}件 追加")
        except Exception as _he:
            log(f"⚠️ store_handles.json 読み込みエラー: {_he}")

    # モード別クエリ選択
    _mode = args.mode
    if _mode == "keyword" or _mode == "keyword_a":
        # keyword_a: COMPLETE_QUERIES の前半50件
        _kw_slice = COMPLETE_QUERIES[:50] if _mode == "keyword_a" else list(COMPLETE_QUERIES)
        all_queries = _kw_slice
    elif _mode == "keyword_b":
        all_queries = COMPLETE_QUERIES[50:]
    elif _mode == "handle":
        all_queries = handle_queries
    elif _mode == "handle_a":
        # handle_a: 上位50ハンドル + タイムライン収集あり
        all_queries = handle_queries[:50]
    elif _mode == "handle_b":
        # handle_b: 51〜100ハンドル
        all_queries = handle_queries[50:100]
    elif _mode == "handle_c":
        # handle_c: 101〜150ハンドル
        all_queries = handle_queries[100:150]
    elif _mode == "handle_d":
        # handle_d: 151〜200ハンドル
        all_queries = handle_queries[150:200]
    elif _mode == "manager":
        # manager: 店長・副店長・主任アカウント専用
        all_queries = manager_queries
    else:  # "all"
        all_queries = list(COMPLETE_QUERIES) + handle_queries

    log("=" * 60)
    log(f"🎰 コンプリート収集開始（店舗投稿のみ）  {today}  クエリ数={len(all_queries)} (mode:{args.mode}  keyword:{len(COMPLETE_QUERIES)} / handle:{len(handle_queries)})")

    _HEALTH.set_plan(all_queries)  # CC-HEALTH-1: 予定クエリ/ハンドル数（未実行数の算出元）

    # ── Supabase: 実行開始を記録 ──────────────────────────────────────────
    sb_log_id = supabase_log_start("complete")

    all_new: list[dict] = []
    query_errors = 0   # クエリ単位のエラー数

    # ── 時間制限: 40分で強制終了（GH Actions ステップタイムアウト50分の余裕を確保）
    MAX_RUNTIME_MIN = 40
    # ── 連続0件での早期終了: X側のレート制限検出
    # キーワードクエリを全件実行し終わってから from:handle クエリで連続0件が続いた場合のみ終了
    # ※ 半数判定（//2）だとキーワード後半〜from:handle が全スキップされるバグがあったため修正
    MAX_CONSECUTIVE_ZEROS = 12
    MIN_QUERIES_BEFORE_EARLY_STOP = len(COMPLETE_QUERIES)  # キーワード全件実行後に有効化
    consecutive_zeros = 0
    _not_ready_streak = 0   # PAGE_NOT_READY の連続数（縮退停止は既定無効）
    _NOT_READY_STOP_THRESHOLD = _CH.not_ready_stop_threshold(os.environ.get(_CH.NOT_READY_STOP_ENV))
    script_start = time.monotonic()

    with sync_playwright() as pw:
        ctx = launch_browser(pw, headless=args.headless)
        page = ctx.new_page()

        if HAS_STEALTH:
            Stealth().apply_stealth_sync(page)

        page.set_extra_http_headers({"Accept-Language": "ja-JP,ja;q=0.9"})

        _health_auth = None
        _health_title_kind = None
        try:
            page.goto("https://x.com/home", timeout=30000, wait_until="domcontentloaded")
            page.wait_for_timeout(5000)
            cur_url = page.url.lower()
            title = page.title()
            LOGGED_OUT_TITLES = ["いま", "what's happening", "happening now", "sign in", "log in"]
            is_logged_out = (
                "login" in cur_url or "flow" in cur_url or
                (title and any(t in title.lower() for t in LOGGED_OUT_TITLES))
            )
            _health_title_kind = _CH.title_kind(title)
            _health_auth = _CH.classify_login_check(_health_title_kind, logged_out=bool(is_logged_out))
            if is_logged_out:
                log(f"⚠️  クッキー認証失敗 (url={page.url}, title={title!r})")
                x_user = os.environ.get("X_USERNAME", "")
                x_pass = os.environ.get("X_PASSWORD", "")
                if x_user and x_pass:
                    if not _login_with_credentials(page, x_user, x_pass):
                        log("❌ 再ログイン失敗。収集を中止します")
                        ctx.close()
                        supabase_log_end(sb_log_id, "failed", 0, 0, 0, 1, "Xログイン失敗")
                        _HEALTH.set_auth(_CH.AUTH_REQUIRED, _health_title_kind)
                        _HEALTH.finish("AUTH_REQUIRED", elapsed_seconds=time.monotonic() - script_start,
                                       started_at=_health_started_at)
                        _emit_health()
                        return
                    _save_session(ctx)
                else:
                    log("❌ X_USERNAME/X_PASSWORD 未設定。収集を中止します")
                    ctx.close()
                    supabase_log_end(sb_log_id, "failed", 0, 0, 0, 1, "Xログイン失敗（credentials未設定）")
                    _HEALTH.set_auth(_CH.AUTH_REQUIRED, _health_title_kind)
                    _HEALTH.finish("AUTH_REQUIRED", elapsed_seconds=time.monotonic() - script_start,
                                   started_at=_health_started_at)
                    _emit_health()
                    return
            else:
                log(f"✅ Xログイン確認OK (title={title!r})")
                _save_session(ctx)  # 成功のたびに最新クッキーを保存
        except PlaywrightTimeout:
            log("⚠️  ログイン確認タイムアウト — 続行")
            _health_auth = _CH.classify_login_check(None, logged_out=False, check_timeout=True)
            _health_title_kind = None

        # CC-HEALTH-1: ログイン確認（認証状態）は検索可能状態とは別に記録する
        _HEALTH.set_auth(_health_auth, _health_title_kind)

        login_lost = False
        _access_restricted = False   # CC-HEALTH-2: 明示的なアクセス制限を検出したら追加アクセスを止める
        _health_termination = "COMPLETED"

        # ── フェーズ0: タイムライン直接収集（X search インデックス漏れ補完）────────────
        # count >= 3 の実績豊富な上位アカウントのタイムラインを直接訪問して収集
        # X search は全ツイートをインデックスしないため、これが最も確実な収集手段

        # バックフィル実行時（--date が当日以外）はタイムライン収集をスキップ
        # 過去日付のタイムラインは最新ツイートが先頭に来るため収集効果がほぼゼロ
        from datetime import date as _today_date
        _is_backfill = (today != _today_date.today().strftime("%Y-%m-%d"))

        timeline_handles = [
            h for h, info in store_handles_data.items()
            if isinstance(info, dict) and info.get("count", 0) >= 3
        ]
        timeline_handles.sort(key=lambda h: -store_handles_data.get(h, {}).get("count", 0))
        timeline_handles = timeline_handles[:30]  # 上位30アカウント（50→30: 時間節約のため削減）

        # タイムライン収集はhandle_a・allモードのみ実行
        if args.mode not in ("all", "handle_a"):
            log(f"📅 mode={args.mode}: タイムライン収集をスキップ")
            timeline_handles = []

        if _is_backfill:
            log(f"📅 バックフィル実行（{today}）: タイムライン収集をスキップ（時間節約）")
            timeline_handles = []

        _HEALTH.timeline_handles_planned = len(timeline_handles)
        _HEALTH.set_timeline_attempted(0)
        if timeline_handles and not login_lost:
            log(f"📡 タイムライン直接収集フェーズ: {len(timeline_handles)}アカウント")
            tl_total = 0
            for tl_handle in timeline_handles:
                elapsed_min = (time.monotonic() - script_start) / 60
                if elapsed_min >= MAX_RUNTIME_MIN - 5:  # 残り5分以上残す
                    log("⏰ タイムライン収集を打ち切り（残り時間不足）")
                    break
                _HEALTH.timeline_handles_attempted = (_HEALTH.timeline_handles_attempted or 0) + 1
                try:
                    tl_results = scrape_timeline(page, tl_handle, today)
                    all_new.extend(tl_results)
                    tl_total += len(tl_results)
                except RuntimeError as e:
                    if "LOGIN_REQUIRED" in str(e):
                        log("❌ タイムライン収集中にセッション切れ")
                        login_lost = True
                        _HEALTH.note_restriction(_CH.AUTH_REQUIRED)
                        break
                    if "ACCESS_RESTRICTED" in str(e):
                        log("❌ タイムライン収集中にアクセス制限を検出 — 追加アクセスを停止します")
                        _access_restricted = True
                        query_errors += 1
                        _HEALTH.note_restriction(_CH.ACCESS_RESTRICTED)
                        break
                except Exception as e:
                    log(f"  ⚠️ timeline @{tl_handle} エラー: {e}")
            log(f"📡 タイムライン収集完了: 計{tl_total}件")

        for i, query in enumerate(all_queries, 1):
            # CC-HEALTH-2: 明確な認証異常/アクセス制限の後は追加アクセスしない
            if login_lost or _access_restricted:
                _health_termination = _CH.AUTH_REQUIRED if login_lost else _CH.ACCESS_RESTRICTED
                break
            # ── 時間制限チェック ──────────────────────────────────────────────
            elapsed_min = (time.monotonic() - script_start) / 60
            if elapsed_min >= MAX_RUNTIME_MIN:
                log(f"⏰ {MAX_RUNTIME_MIN}分の時間制限に達しました "
                    f"({i-1}/{len(all_queries)}クエリ完了) — 保存して終了")
                _health_termination = _CH.BUDGET_EXHAUSTED  # CC-HEALTH-1: 未実行クエリは not_attempted に計上
                break

            log(f"  [{i}/{len(all_queries)}] 🔍 {query}  (経過{elapsed_min:.1f}分)")

            # ── クエリ実行（失敗時1回リトライ）─────────────────────────────
            query_result_count = 0
            _hq_state = None            # CC-HEALTH-1: このクエリの最終的な取得状態
            _hq_start = time.monotonic()
            for attempt in range(2):
                try:
                    results = scrape_query(page, query, today)
                    query_result_count = len(results)
                    log(f"       → {query_result_count} 件（店舗投稿）")
                    all_new.extend(results)
                    _hq_state = _QUERY_OUTCOME.get("state")
                    time.sleep(1)
                    break
                except RuntimeError as e:
                    if "LOGIN_REQUIRED" in str(e):
                        log("❌ Xのログインセッション切れを検出 — 収集を中止します")
                        login_lost = True
                        _hq_state = _CH.AUTH_REQUIRED
                        break
                    _hq_state = _CH.classify_exception(e)
                    if attempt == 0:
                        log(f"  ⚠️ リトライします: {e}")
                        _HEALTH.note_retry()
                        time.sleep(3)
                    else:
                        log(f"  ❌ スキップ: {e}")
                        query_errors += 1
                except Exception as e:
                    _hq_state = _CH.classify_exception(e)
                    if attempt == 0:
                        log(f"  ⚠️ リトライします: {e}")
                        _HEALTH.note_retry()
                        time.sleep(3)
                    else:
                        log(f"  ❌ スキップ: {e}")
                        query_errors += 1

            # CC-HEALTH-2: 取得状態を記録（観測のみ。失敗しても収集は継続）。
            # 状態は scrape_query が画面シグナルから決めたものを使う。「結果が取れたから成功」と
            # 上書きしない（古い投稿要素が残った制限画面を正常取得と誤判定しないため）。
            # 状態が得られなかった場合のみ、取得件数から推定する（0 件は UNKNOWN_EMPTY）。
            try:
                if _hq_state is None:
                    _hq_state = _CH.SUCCESS_WITH_RESULTS if query_result_count > 0 else _CH.UNKNOWN_EMPTY
                _HEALTH.record_query(query, _hq_state, query_result_count,
                                     int((time.monotonic() - _hq_start) * 1000))
            except Exception:
                _HEALTH.note_observation_error("RECORD_FAILED")

            # 明確な認証異常/アクセス制限は 1 回の検出で追加アクセスを停止する（設定に関係なく常に有効）。
            # 取得済みの正常レコードは all_new に保持され、この後の保存処理で通常どおり保存される。
            _stop, _stop_reason = _CH.restriction_stop_decision(_hq_state)
            if _stop:
                if _stop_reason == _CH.AUTH_REQUIRED:
                    login_lost = True
                else:
                    _access_restricted = True
                    query_errors += 1
                    log(f"❌ アクセス制限を検出 — 追加アクセスを停止します（{i}/{len(all_queries)}クエリ完了）")
            if login_lost:
                _health_termination = _CH.AUTH_REQUIRED
                break
            if _access_restricted:
                _health_termination = _CH.ACCESS_RESTRICTED
                break

            # ── 連続の「明確な取得失敗」チェック（旧: 連続0件チェック）──────────────
            # 旧処理は「0 件」を連続して数えており、正常なゼロ件や根拠不明の空も異常として数えていた。
            # CC-HEALTH-2: 数える対象は明確な取得失敗（タイムアウト/ネットワーク/解析/不明な例外）のみ。
            # 結果あり・正常ゼロ件・UNKNOWN_EMPTY・PAGE_NOT_READY は異常として数えず、連続も解消する。
            if _hq_state in _CH.STREAK_ABNORMAL:
                consecutive_zeros += 1
                if i >= MIN_QUERIES_BEFORE_EARLY_STOP and consecutive_zeros >= MAX_CONSECUTIVE_ZEROS:
                    log(f"⚠️ {consecutive_zeros}クエリ連続で取得失敗を検出 "
                        f"({i}/{len(all_queries)}クエリ完了) — X側制限の可能性、保存して終了")
                    _health_termination = "CONSECUTIVE_FAILURE_STOP"
                    break
            else:
                consecutive_zeros = 0

            # ── PAGE_NOT_READY の連続による縮退停止（既定で無効。環境変数で明示的に有効化したときのみ）──
            # 連続は PAGE_NOT_READY だけを数える。結果あり/正常ゼロ/UNKNOWN_EMPTY/その他の状態で解消する。
            if _hq_state == _CH.PAGE_NOT_READY:
                _not_ready_streak += 1
            else:
                _not_ready_streak = 0
            _nr_stop, _nr_reason = _CH.not_ready_stop_decision(_NOT_READY_STOP_THRESHOLD, _not_ready_streak)
            if _nr_stop:
                log(f"⚠️ PAGE_NOT_READY が{_not_ready_streak}件連続 — 追加アクセスを停止します"
                    f"（{i}/{len(all_queries)}クエリ完了・収集済み分は保存）")
                _health_termination = _nr_reason
                break

        page.close()
        ctx.close()

        if login_lost:
            # セッション切れでも収集済み分は保存して終了（supabase_log_end は後で呼ぶ）
            log(f"⚠️ セッション切れのため中断。収集済み{len(all_new)}件は保存します")

    # 重複除去（CC-QUALITY-3E3A: dropされたentryのtelemetry metadataも同時cleanup）
    deduped = _dedupe_entries_with_telemetry_cleanup(all_new)
    _health_dups = max(0, len(all_new) - len(deduped))  # CC-HEALTH-1
    _health_generated, _health_after_dedup = len(all_new), len(deduped)

    log(f"\n📊 収集: {len(deduped)} 件（店舗投稿・重複除去後）")

    # ── JSON 保存 ──────────────────────────────────────────────────────────
    json_added = 0
    if args.partial:
        # 部分収集モード: complete_partial_{mode}.json に書き出す
        if deduped:
            try:
                json_added = save_partial(deduped, today, args.mode)
            except Exception:
                _HEALTH.set_save_status("FAILED")   # 保存失敗は collection_health に反映（例外は従来どおり再送出）
                raise
            _HEALTH.set_save_status("OK")
            log(f"✅ 部分保存: {json_added}件 → complete_partial_{args.mode}.json")
        else:
            log("ℹ️  新規の店舗投稿コンプリートが見つかりませんでした")
        # ランキング更新はスキップ（merge_complete_data.py が行う）
        # CC-2C: DB書込み直前にcanonical store_idを解決（enrichment・失敗しても保存継続）
        _cc2c_resolved, _cc2c_unresolved = resolve_store_ids(deduped)
        if _cc2c_resolved or _cc2c_unresolved:
            log(f"ℹ️  store_id 解決(partial): 成功{_cc2c_resolved}件 / 未解決{_cc2c_unresolved}件（未解決も保存継続）")
        _qcount("STORE_RESOLVED", _cc2c_resolved)
        _qcount("STORE_UNRESOLVED", _cc2c_unresolved)
        _sb_new, _sb_dup = supabase_write_complete(deduped)
        _qcount("SAVED_SUPABASE", _sb_new)
        _qcount("DUPLICATE", _sb_dup)
        # CC-QUALITY-2M: メタデータのみの quality funnel サマリを書き出す
        # （raw text/画像/生ハンドルは _QUALITY に一切含まれない）。
        # 失敗しても collector の成否には一切影響しない（write_quality_summary は fail-open）。
        _quality_path = Path(__file__).parent.parent / f"public/complete_quality_{args.mode}.json"
        # CC-HEALTH-1: job 品質テレメトリを確定して出力（quality JSON の health セクションにも入る）
        try:
            _HEALTH.finish(_health_termination, elapsed_seconds=time.monotonic() - script_start,
                           records_saved=json_added, duplicates_removed=_health_dups,
                           records_generated=_health_generated, records_after_dedup=_health_after_dedup,
                           started_at=_health_started_at,
                           ended_at=_health_now())
        except Exception:
            pass
        _emit_health()
        write_quality_summary(_quality_path)
        supabase_log_end(
            sb_log_id, "success",
            fetched=len(deduped), new_count=json_added, dupes=0,
            errors=query_errors,
        )
        log("=" * 60)
        return
    else:
        if deduped:
            try:
                json_added = save_complete(deduped, today)
            except Exception:
                _HEALTH.set_save_status("FAILED")
                raise
            _HEALTH.set_save_status("OK")
            log(f"✅ {json_added}件を新規追加")
        else:
            log("ℹ️  新規の店舗投稿コンプリートが見つかりませんでした")

    log(f"\n=== {today} 店舗コンプリート一覧 ===")
    today_entries = [e for e in deduped if e.get("date") == today]
    for e in today_entries:
        t = e.get("time", "--:--")
        store = e["store"] or "店舗不明"
        machine = e["machine"] or "機種不明"
        slot = f" [{e['slot_number']}番台]" if e.get("slot_number") else ""
        log(f"  🎰 {t} {store} / {machine}{slot}")

    # ── Supabase 書き込み（JSON保存の後・失敗してもスクリプトは継続）────────
    sb_new, sb_dup = supabase_write_complete(deduped)

    # ── Supabase: 実行結果を記録 ──────────────────────────────────────────
    sb_status = "failed" if login_lost else ("success" if query_errors == 0 else "partial")
    supabase_log_end(
        sb_log_id, sb_status,
        fetched=len(deduped),
        new_count=sb_new,
        dupes=sb_dup,
        errors=query_errors,
    )
    if deduped:  # 何か収集できていれば fetch_state を更新
        supabase_update_fetch_state("complete")

    # CC-HEALTH-1: 非 partial 経路でも job 品質テレメトリを出力（観測のみ）
    try:
        _HEALTH.finish(_health_termination, elapsed_seconds=time.monotonic() - script_start,
                       records_saved=json_added, duplicates_removed=_health_dups,
                           records_generated=_health_generated, records_after_dedup=_health_after_dedup,
                       started_at=_health_started_at,
                       ended_at=_health_now())
    except Exception:
        pass
    _emit_health()

    # ランキング更新（クラッシュしても収集データは保存済み→必ずexitコード0で終わらせる）
    try:
        update_ranking()
    except Exception as _rank_err:
        log(f"⚠️ ランキング更新エラー（収集データは保存済み）: {_rank_err}")

    log("=" * 60)


def main():
    """収集本体（_main_impl）を呼び、どの終了経路でも job 品質テレメトリを 1 回だけ出力する。

    未処理例外（途中例外・保存失敗など）の場合も termination_reason=UNHANDLED_EXCEPTION で出力してから、
    例外はそのまま再送出する（既存の失敗挙動は変えない）。quality JSON への出力は partial 正常終了経路のみ
    （未処理例外経路ではログ行と GITHUB_STEP_SUMMARY のみ）。"""
    global _HEALTH_EMITTED
    _HEALTH_EMITTED = False
    try:
        _main_impl()
    except BaseException:
        try:
            if not _HEALTH_EMITTED:
                _HEALTH.finish("UNHANDLED_EXCEPTION", started_at=None, ended_at=_health_now())
                _emit_health()
        except Exception:
            pass
        raise
    else:
        try:
            if not _HEALTH_EMITTED:   # 想定外の経路（出力漏れ）でも必ず出力する
                _emit_health()
        except Exception:
            pass


if __name__ == "__main__":
    # [COMPLETE-RETIRED] コンプリート機能は正式廃止。環境変数などでの再開手段は残さない。
    # 再開が必要になった場合は、このガードを削除するコード変更（レビュー・承認付き）が必要。
    import sys as _sys
    print("コンプリート機能は廃止済みのため実行しません（COMPLETE_RETIREMENT.md 参照）", file=_sys.stderr)
    _sys.exit(0)
