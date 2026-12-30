"""顔写真チェッカー: 指定サイトの画像に自分が写っているかを調べるローカルアプリ。"""
import os
import signal
import socket
import sys
import threading
import webbrowser
from urllib.parse import urlsplit

from flask import Flask, Response, abort, jsonify, render_template, request

import faces
import updater
from scanner import Engines, Job

PORT = int(os.environ.get("PORT", 5057))

app = Flask(__name__)
app.config.update(TRUSTED_HOSTS=["127.0.0.1", "localhost"], MAX_CONTENT_LENGTH=300_000_000,
                  MAX_FORM_MEMORY_SIZE=2_000_000)
engines = None
job = None
lock = threading.Lock()


@app.before_request
def same_origin_only():
    origin = request.headers.get("Origin")
    if request.method == "POST" and origin and urlsplit(origin).netloc != request.host:
        abort(403)


@app.get("/")
def index():
    return render_template("index.html")


@app.post("/start")
def start():
    global job
    with lock:
        if job and job.running:
            return jsonify(error="すでに実行中です"), 409
        refs, problems = [], []
        for file in request.files.getlist("refs"):
            if not file.filename:
                continue
            found = engines.analyze(file.read())
            if found is None:
                problems.append(f"{file.filename}: 画像を読み込めません（HEICの場合はJPEGに変換してください）")
            elif len(found) != 1:
                problems.append(f"{file.filename}: " + ("顔が見つかりません" if not found else "複数の顔が写っています。1人だけの写真にしてください"))
            else:
                refs.append(found[0][0])
        if not refs:
            return jsonify(error="使える自分の写真がありません。", problems=problems), 400
        urls = []
        for line in request.form.get("urls", "").split():
            u = line if "://" in line else "https://" + line
            try:
                p = urlsplit(u)
                valid = p.scheme in ("http", "https") and p.hostname
            except ValueError:
                valid = False
            if not valid:
                return jsonify(error=f"URLの形式が正しくありません: {line}"), 400
            if u not in urls:
                urls.append(u)
        uploads = [(x.filename, x.read()) for x in request.files.getlist("targets") if x.filename]
        if not urls and not uploads:
            return jsonify(error="調べるURLか画像を指定してください。"), 400
        whole = request.form.get("scope") == "site"
        job = Job(engines, refs, urls, uploads, whole, problems, request.form.get("related") == "1")
        threading.Thread(target=job.run, daemon=True).start()
    return jsonify(ok=True)


@app.get("/status")
def status():
    return jsonify(job.snapshot() if job else {"running": False})


@app.get("/face/<int:site>/<int:i>")
def face(site, i):
    if not job or site >= len(job.scans) or i >= len(job.scans[site].thumbs):
        abort(404)
    return Response(job.scans[site].thumbs[i], mimetype="image/jpeg", headers={"Cache-Control": "no-store"})


@app.post("/stop")
def stop_scan():
    if job:
        job.stop.set()
    return jsonify(ok=True)


@app.get("/ping")
def ping():
    return "face-checker"


@app.get("/version")
def version():
    return jsonify(updater.state)


@app.post("/quit")
def quit_app():
    threading.Timer(0.3, quit_now).start()  # 返事を送ってから終了する
    return jsonify(ok=True)


def quit_now(*_):
    """検索中でも、作業スレッドの完了を待たずにすぐ終了する（保存すべきデータはない）。"""
    print("\n終了しました", flush=True)
    os._exit(0)


if __name__ == "__main__":
    if "--check" in sys.argv:  # 更新の適用前に、新しい版が動くかを確かめる
        faces.ensure_models()
        Engines()
        with app.test_client() as c:
            sys.exit(0 if c.get("/").status_code == 200 else 1)
    for name in ("SIGINT", "SIGTERM", "SIGHUP"):  # Ctrl+C、終了要求、ターミナルを閉じたとき
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), quit_now)
    with socket.socket() as s:
        s.settimeout(1)
        if s.connect_ex(("127.0.0.1", PORT)) == 0:
            sys.exit(f"すでに起動しています → http://127.0.0.1:{PORT}\n"
                     "前に起動したターミナルで Ctrl+C を押すか、そのウインドウを閉じてから、もう一度起動してください。")
    faces.ensure_models()
    engines = Engines()
    url = f"http://127.0.0.1:{PORT}"
    print(f"\n起動しました → {url}\n終了するには Ctrl+C\n", flush=True)
    updater.start()
    if not os.environ.get("NO_BROWSER"):
        threading.Timer(1, webbrowser.open, [url]).start()
    app.run("127.0.0.1", PORT, threaded=True)
