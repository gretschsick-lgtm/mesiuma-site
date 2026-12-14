"""archive/complete/ の完全性マニフェスト（sha256）。--write で作成、--verify で検証（欠落・改変・余剰を検出）。"""
import hashlib
import json
import sys
from pathlib import Path

ARCH = Path(__file__).resolve().parent.parent / "archive" / "complete"
MAN = ARCH / "MANIFEST.json"


def digest(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def current() -> dict:
    return {p.name: digest(p) for p in sorted(ARCH.glob("*.json")) if p.name != "MANIFEST.json"}


def verify() -> list[str]:
    if not MAN.exists():
        return ["MANIFEST.json が無い"]
    want = json.loads(MAN.read_text(encoding="utf-8"))["files"]
    have = current()
    errs = [f"欠落: {k}" for k in want if k not in have]
    errs += [f"改変: {k}" for k in want if k in have and have[k] != want[k]]
    errs += [f"未登録: {k}" for k in have if k not in want]
    return errs


if __name__ == "__main__":
    if "--write" in sys.argv:
        files = current()
        MAN.write_text(json.dumps({"note": "コンプリート廃止時のアーカイブ完全性(sha256)。公開配信対象外。", "count": len(files), "files": files}, ensure_ascii=False, indent=1), encoding="utf-8")
        print("written", len(files))
    else:
        e = verify()
        print("OK" if not e else "\n".join(e[:20]))
        sys.exit(1 if e else 0)
