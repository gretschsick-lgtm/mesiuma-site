"""normalize_machine（ランキング表示名の正規化）の回帰テスト。外部通信なし。
新台・別機種が既存機種名へ部分一致で書き換えられないこと、既存の正しい表記ゆれ吸収が維持されることを確認する。
（実在機種名を使った合成 fixture。保存データ由来の名称は別途オフライン比較で 0 変更を確認済み。）"""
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


n = f.normalize_machine
# --- 新台・別機種は既存機種名へ書き換えない（以前は 'バジリスク絆2' になっていた）---
for nm in ["スマスロ バジリスク～甲賀忍法帖～Ⅳ", "Lバジリスク～甲賀忍法帖～Ⅳ", "スマスロ バジリスク甲賀忍法帖IV",
           "バジリスク4", "バジリスク ４", "スマスロ バジリスクⅣ"]:
    chk("basilisk4:" + nm, n(nm), nm)
chk("basilisk-tenzen", n("L/バジリスク絆2～天膳～"), "L/バジリスク絆2～天膳～")
chk("basilisk-tenzen2", n("Lバジリスク絆2 天膳"), "Lバジリスク絆2 天膳")
# --- 既存の正しい表記ゆれ吸収は維持 ---
chk("basilisk-kizuna2", n("バジリスク絆2"), "バジリスク絆2")
chk("basilisk-kizuna2-full", n("スマスロ バジリスク絆２"), "バジリスク絆2")
chk("basilisk-bare", n("バジリスク"), "バジリスク絆2")
chk("million-kamigami", n("ミリオンゴッド-神々の軌跡-"), "Lミリオンゴッド神々の軌跡")
chk("million-bare", n("ミリオンゴッド"), "Lミリオンゴッド神々の軌跡")
chk("hokuto-tensei", n("スマスロ北斗の拳 転生の章2"), "スマスロ北斗の拳転生の章2")
chk("hokuto-tensei-short", n("北斗転生"), "スマスロ北斗の拳転生の章2")
chk("yoshimune", n("吉宗"), "L吉宗")
chk("kabaneri", n("甲鉄城のカバネリ"), "L甲鉄城のカバネリ海門決戦")
# --- 同系列の別機種・別遊技区分は書き換えない ---
chk("e-million-tenku", n("eミリオンゴッド-天空の雷撃-"), "eミリオンゴッド-天空の雷撃-")
chk("fw-e-million-tenku", n("ｅミリオンゴッド　天空の雷撃"), "ｅミリオンゴッド　天空の雷撃")
chk("e-million3", n("eミリオンゴッド3"), "eミリオンゴッド3")
chk("P-million-ichigeki", n("Pミリオンゴッド一撃"), "Pミリオンゴッド一撃")
chk("fwP-million", n("Ｐミリオンゴッド"), "Ｐミリオンゴッド")
chk("e-hokuto11", n("e北斗の拳11 暴凶星"), "e北斗の拳11 暴凶星")
chk("e-hokuto-gekito", n("e北斗の拳 激闘"), "e北斗の拳 激闘")
chk("L-hokuto-gekito", n("L北斗の拳 激闘"), "L北斗の拳 激闘")
chk("e-tokyoghoul", n("e東京喰種"), "e東京喰種")
chk("L-tokyoghoul", n("L東京喰種"), "L東京喰種")
chk("toaru2", n("スマスロ とある魔術の禁書目録2"), "スマスロ とある魔術の禁書目録2")
chk("toaru1", n("スマスロ とある魔術の禁書目録"), "スマスロ とある魔術の禁書目録")
chk("symphogear5", n("eフィーバー戦姫絶唱シンフォギア5 超デカ×スマートスタート"), "eフィーバー戦姫絶唱シンフォギア5 超デカ×スマートスタート")
chk("symphogear4", n("eフィーバー戦姫絶唱シンフォギア4"), "eフィーバー戦姫絶唱シンフォギア4")
chk("symphogear-slot", n("L戦姫絶唱シンフォギア 正義の歌"), "L戦姫絶唱シンフォギア 正義の歌")
chk("monogatari-slot", n("Lパチスロ もののがたり"), "Lパチスロ もののがたり")
chk("monogatari-pachinko", n("eフィーバーもののがたり"), "eフィーバーもののがたり")
# --- NG・不正入力 ---
chk("ng-word", n("コンプリート達成"), None)
chk("too-short", n("a"), None)
chk("digits-only", n("12345"), None)
chk("empty", n(""), None)

print(f"=> PASS={P} FAIL={F}")
sys.exit(1 if F else 0)
