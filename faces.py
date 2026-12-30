"""顔の検出と照合（YuNet + SFace）。すべてこのPC内で処理する。"""
import hashlib
import os
from pathlib import Path

os.environ.setdefault("OPENCV_IO_MAX_IMAGE_PIXELS", str(80_000_000))
import cv2
import numpy as np
import requests

DETECT_SIDE = 1920
MODEL_DIR = Path(__file__).parent / "models"
BASE = "https://media.githubusercontent.com/media/opencv/opencv_zoo/main/models/"
MODELS = {
    "face_detection_yunet_2023mar.onnx": (
        "face_detection_yunet/",
        "8f2383e4dd3cfbb4553ea8718107fc0423210dc964f9f4280604804ed2552fa4"),
    "face_recognition_sface_2021dec.onnx": (
        "face_recognition_sface/",
        "0ba9fbfa01b5270c96627c4ef784da859931e02f04419c829e83484087c34e79"),
}


def ensure_models():
    """初回だけモデルをダウンロードし、ハッシュで破損・改ざんを確認する。"""
    MODEL_DIR.mkdir(exist_ok=True)
    for name, (folder, sha) in MODELS.items():
        path = MODEL_DIR / name
        if path.exists() and hashlib.sha256(path.read_bytes()).hexdigest() == sha:
            continue
        print(f"顔認識モデルをダウンロード中: {name}", flush=True)
        r = requests.get(BASE + folder + name, timeout=120)
        r.raise_for_status()
        if hashlib.sha256(r.content).hexdigest() != sha:
            raise RuntimeError(f"{name} の内容が想定と異なります")
        path.write_bytes(r.content)


def _jpeg_size(data):
    """JPEGのヘッダーから長辺を読む。JPEG以外や不明なら0。"""
    if data[:2] != b"\xff\xd8":
        return 0
    i = 2
    while i + 9 < len(data) and data[i] == 0xFF:
        marker = data[i + 1]
        if marker == 0xFF:
            i += 1
        elif 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            return max(int.from_bytes(data[i + 5:i + 7], "big"), int.from_bytes(data[i + 7:i + 9], "big"))
        else:
            i += 2 + int.from_bytes(data[i + 2:i + 4], "big")
    return 0


def decode(data):
    """画像バイト列 -> BGR画像。読めなければ None。EXIFの向きも反映される。"""
    if not data:
        return None
    # 検出は長辺1920pxで行うので、大きなJPEGは縮小しながら読んで時間を節約する
    big = _jpeg_size(data) >= DETECT_SIDE * 2
    try:
        return cv2.imdecode(np.frombuffer(data, np.uint8),
                            cv2.IMREAD_REDUCED_COLOR_2 if big else cv2.IMREAD_COLOR)
    except cv2.error:
        return None


class FaceEngine:
    def __init__(self):
        # パスではなく中身を渡す（Windowsでフォルダ名に日本語があっても動くように）
        def load(name):
            return np.frombuffer((MODEL_DIR / name).read_bytes(), np.uint8)
        empty = np.empty(0, np.uint8)
        self.det = cv2.FaceDetectorYN.create(
            "onnx", load("face_detection_yunet_2023mar.onnx"), empty, (320, 320), 0.8, 0.3, 500)
        self.rec = cv2.FaceRecognizerSF.create(
            "onnx", load("face_recognition_sface_2021dec.onnx"), empty)

    def _detect(self, img, side):
        scale = min(1.0, side / max(img.shape[:2]))
        if scale < 1:
            img = cv2.resize(img, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
        self.det.setInputSize((img.shape[1], img.shape[0]))
        found = self.det.detect(img)[1]
        return img, ([] if found is None else found)

    def analyze(self, img):
        """[(特徴ベクトル, 顔の切り抜き, 顔の幅px)] を返す。"""
        if min(img.shape[:2]) < 40:
            return []
        small, found = self._detect(img, DETECT_SIDE)
        if len(found) == 0 and max(img.shape[:2]) > 640:
            small, found = self._detect(img, 640)  # 画面いっぱいの顔は縮小すると検出できる
        out = []
        for f in found:
            vec = self.rec.feature(self.rec.alignCrop(small, f)).flatten()
            x, y, w, h = f[:4]
            m = 0.3 * max(w, h)
            H, W = small.shape[:2]
            crop = small[int(max(0, y - m)):int(min(H, y + h + m)),
                         int(max(0, x - m)):int(min(W, x + w + m))]
            out.append((vec / np.linalg.norm(vec), crop, int(w)))
        return out


def thumbnail(crop, side=200):
    s = side / max(crop.shape[:2])
    return cv2.imencode(".jpg", cv2.resize(crop, None, fx=s, fy=s))[1].tobytes()
