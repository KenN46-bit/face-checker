"""自動更新。GitHubの公開リポジトリから新しい版を取得・検証し、次回起動時に使えるよう準備する。

切り替えと、起動に失敗したときの巻き戻しは mac/ctl.sh が行う。
Macアプリとして動いているとき（FACE_CHECKER_DIR があるとき）だけ働く。
"""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path, PurePosixPath

import requests

HERE = Path(__file__).parent
try:
    CURRENT = json.loads((HERE / "version.json").read_text("utf-8"))
except (OSError, ValueError):
    CURRENT = {"version": "0", "repo": ""}
state = {"version": CURRENT["version"], "message": ""}


def _num(v):
    return tuple(int(x) for x in v.split("."))


def _safe(path):
    p = PurePosixPath(path)
    return not p.is_absolute() and ".." not in p.parts and "\\" not in path and ":" not in path


def prepare(home):
    """新しい版があれば app.new に用意し、その版番号を返す。"""
    base = os.environ.get("FACE_CHECKER_UPDATE_BASE") or \
        f"https://raw.githubusercontent.com/{CURRENT['repo']}/main/"
    r = requests.get(base + "version.json", timeout=15)
    r.raise_for_status()
    info = r.json()
    new = info["version"]
    if _num(new) <= _num(CURRENT["version"]):
        return None
    try:
        if json.loads((home / "skip.json").read_text("utf-8"))["version"] == new:
            return None  # 以前、起動に失敗した版
    except (OSError, ValueError, KeyError):
        pass
    ready = home / "app.new"
    try:
        if json.loads((ready / "version.json").read_text("utf-8"))["version"] == new:
            return new
    except (OSError, ValueError, KeyError):
        pass
    tmp = home / "app.tmp"
    shutil.rmtree(tmp, ignore_errors=True)
    try:
        for path, sha in info["files"].items():
            if not _safe(path):
                raise ValueError(f"不正なパス: {path}")
            f = requests.get(base + path, timeout=30)
            f.raise_for_status()
            if hashlib.sha256(f.content).hexdigest() != sha:
                raise ValueError(f"内容が一致しません: {path}")
            (tmp / path).parent.mkdir(parents=True, exist_ok=True)
            (tmp / path).write_bytes(f.content)
        (tmp / "version.json").write_bytes(r.content)
        shutil.copytree(HERE / "models", tmp / "models")
        if (tmp / "requirements.txt").read_bytes() != (HERE / "requirements.txt").read_bytes():
            subprocess.run([sys.executable, "-m", "pip", "install", "-q", "--disable-pip-version-check",
                            "-r", str(tmp / "requirements.txt")], check=True, timeout=600)
        subprocess.run([sys.executable, str(tmp / "app.py"), "--check"], check=True, timeout=120,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        shutil.rmtree(ready, ignore_errors=True)
        tmp.rename(ready)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return new


def _loop(home):
    while True:
        try:
            new = prepare(home)
            state["message"] = f"新しい版 {new} を準備しました。次に起動したときに更新されます" if new else "最新版です"
        except Exception as e:  # 更新の失敗でアプリ本体を止めない
            print(f"更新を確認できませんでした: {e}", flush=True)
            state["message"] = "更新を確認できませんでした"
        time.sleep(24 * 3600)


def start():
    home = os.environ.get("FACE_CHECKER_DIR")
    if not home:
        return
    if not CURRENT.get("repo"):
        state["message"] = "自動更新は未設定です"
        return
    threading.Thread(target=_loop, args=(Path(home),), daemon=True).start()
