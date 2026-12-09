"""get_machine_type の識別子(e/P/L/S)・全角/空白 回帰テスト（オフライン・純粋関数のみ）。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fetch_complete_info as f  # noqa: E402

P = F = 0


def chk(name, got, want):
    global P, F
    if got == want:
        P += 1
    else:
        F += 1
        print(f"FAIL {name}: got={got!r} want={want!r}")


g = f.get_machine_type
# 再現ケース（修正前は slot になっていた）
chk("fw-e+fw-space", g("ｅ　東京喰種"), "pachinko")
chk("hw-e+hw-space", g("e 東京喰種"), "pachinko")
chk("fw-e+multi-space", g("ｅ  東京喰種"), "pachinko")
chk("fw-e+mixed-space", g("ｅ 　 東京喰種"), "pachinko")
# 半角/全角 e（空白なし）既存
chk("hw-e", g("e東京喰種"), "pachinko")
chk("fw-e", g("ｅ東京喰種"), "pachinko")
# P
chk("hw-P", g("P東京喰種"), "pachinko")
chk("fw-P", g("Ｐ東京喰種"), "pachinko")
chk("fw-P+space", g("Ｐ　東京喰種"), "pachinko")
chk("hw-P+space", g("P 東京喰種"), "pachinko")
# L
chk("hw-L", g("L東京喰種"), "slot")
chk("fw-L", g("Ｌ東京喰種"), "slot")
chk("fw-L+space", g("Ｌ　東京喰種"), "slot")
chk("hw-L+space", g("L 北斗の拳"), "slot")
# S 単独は曖昧 → 識別子として扱わない（既定 slot・変更なし）
chk("S-no-prefix-effect", g("S東京喰種"), "slot")
# 同名 pachinko/pachislot の識別子による区別
chk("same-name-slot", g("スマスロ東京喰種"), "slot")
chk("same-name-pachinko", g("eフィーバー東京喰種"), "pachinko")
chk("same-name-pachinko-sp", g("e　東京喰種"), "pachinko")
# 機種名途中の英字は識別子ではない
chk("mid-letter", g("東京e喰種"), "slot")
chk("mid-P", g("北斗P拳"), "slot")
# 識別子なし / 空 / 不明
chk("no-id", g("東京喰種"), "slot")
chk("empty", g(""), "slot")
chk("only-e", g("e"), "slot")
chk("e-space-ascii", g("e abc"), "slot")
chk("unknown", g("謎の機種"), "slot")
# 既存の正しい分類を壊さない
chk("kw-pachinko", g("牙狼"), "pachinko")
chk("kw-slot", g("スマスロ北斗"), "slot")
chk("CR", g("CR北斗"), "pachinko")
chk("bracket", g("『ｅ　東京喰種』"), "pachinko")

# PHASE-04C: 範囲外だった入力の現状固定（実機種名による合成fixture。保存データ由来ではない）
chk("tab", g("e\t東京喰種"), "pachinko")
chk("tab+fw-space", g("ｅ\t　東京喰種"), "pachinko")
chk("e-followed-by-digit-name", g("e北斗の拳11"), "pachinko")
chk("fw-digits", g("ｅ北斗の拳１１"), "pachinko")
chk("e-then-ascii", g("eバジリスク"), "pachinko")
chk("spaces-inside-name", g("ｅ　北斗の拳　激闘"), "pachinko")
chk("real-name-e-ミリオン", g("eミリオンゴッド-天空の雷撃-"), "pachinko")
chk("real-name-e-シンフォギア", g("eフィーバー戦姫絶唱シンフォギア5"), "pachinko")
chk("real-name-Lパチスロ", g("Lパチスロ もののがたり"), "slot")
chk("real-name-A-SLOT", g("A-SLOT+ 開運JAPAN BT"), "slot")
# 大文字 E / 小文字 p,l は公式表記ではないため識別子として扱わない（既定の slot・現状固定）
chk("upper-E-not-id", g("E東京喰種"), "slot")
chk("lower-l-not-id", g("l 東京喰種"), "slot")
chk("P-digit-ambiguous", g("P1北斗"), "slot")

print(f"=> PASS={P} FAIL={F}")
sys.exit(1 if F else 0)
