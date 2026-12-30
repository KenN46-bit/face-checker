"""配布用の version.json を作る。使い方: python3 tools/release.py 1.2.0 [owner/repo]"""
import hashlib
import json
import re
import sys
from pathlib import Path

root = Path(__file__).resolve().parent.parent
target = root / "version.json"
old = json.loads(target.read_text("utf-8")) if target.exists() else {}
version = sys.argv[1]
repo = sys.argv[2] if len(sys.argv) > 2 else old.get("repo", "")
assert re.fullmatch(r"\d+(\.\d+)*", version), "版番号は 1.2.0 の形式で指定してください"
assert not repo or re.fullmatch(r"[\w.-]+/[\w.-]+", repo), "リポジトリは owner/name の形式で指定してください"
files = sorted([*root.glob("*.py"), root / "requirements.txt", root / "templates/index.html", root / "mac/ctl.sh"])
target.write_text(json.dumps({
    "version": version, "repo": repo,
    "files": {f.relative_to(root).as_posix(): hashlib.sha256(f.read_bytes()).hexdigest() for f in files},
}, indent=2) + "\n", "utf-8")
print(f"version.json を {version} で作成しました（{len(files)}ファイル）")
