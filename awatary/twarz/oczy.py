"""Mapa ruchu oczu dla odtwarzacza (11.12.2026, pomysł Neo: źrenice ruszają się niezależnie).

Liczy raz, na polu 1, wagę przesunięcia W (h×w): 1 na całej tęczówce (jedzie sztywno), gładko do 0 przy
powiekach (rzęsy i powieki stoją), 0 poza otworem oka. Odtwarzacz przesuwa piksele oka o px·W w poziomie.
Wymaga MediaPipe i OpenCV (np. .venv repo) — odtwarzacz na pulpicie ich nie potrzebuje, czyta tylko wynik.

    python3 oczy.py --postac lira --model face_landmarker.task
Wynik: <katalog_warstw>/oczy_waga.npy (float16). Model: --model albo zmienna TWARZ_FACE_LANDMARKER
(face_landmarker.task z MediaPipe: https://ai.google.dev/edge/mediapipe/solutions/vision/face_landmarker).
"""
import argparse, json, os
from pathlib import Path
import numpy as np
import cv2
import mediapipe as mp
from mediapipe.tasks import python as mpt
from mediapipe.tasks.python import vision

TU = Path(__file__).resolve().parent
OKO_A = [33, 7, 163, 144, 145, 153, 154, 155, 133, 173, 157, 158, 159, 160, 161, 246]       # obrys powiek, kolejno
OKO_B = [362, 382, 381, 380, 374, 373, 390, 249, 263, 466, 388, 387, 386, 385, 384, 398]
TECZ_A, TECZ_B = 468, 473                                                                     # środki tęczówek (+1..+4 brzeg)


def waga_oczu(img_bgr, model):
    det = vision.FaceLandmarker.create_from_options(vision.FaceLandmarkerOptions(
        base_options=mpt.BaseOptions(model_asset_path=model), num_faces=1))
    h, w = img_bgr.shape[:2]
    r = det.detect(mp.Image(image_format=mp.ImageFormat.SRGB, data=cv2.cvtColor(img_bgr, cv2.COLOR_BGR2RGB)))
    if not r.face_landmarks:
        raise SystemExit("MediaPipe nie znalazł twarzy na polu 1")
    P = np.array([[l.x * w, l.y * h] for l in r.face_landmarks[0]], np.float32)
    W = np.zeros((h, w), np.float32)
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    promienie = []
    for obrys, s in ((OKO_A, TECZ_A), (OKO_B, TECZ_B)):
        m = np.zeros((h, w), np.uint8)
        cv2.fillPoly(m, [np.int32(P[obrys])], 1)
        m = cv2.erode(m, np.ones((3, 3), np.uint8))
        d_brzeg = cv2.distanceTransform(m, cv2.DIST_L2, 3)
        rr = float(np.linalg.norm(P[s + 1] - P[s + 3]) / 2 + 1.0)
        promienie.append(round(rr, 1))
        d_tecz = np.maximum(0, np.hypot(xx - P[s][0], yy - P[s][1]) - rr)
        W = np.maximum(W, np.where(m > 0, d_brzeg / (d_brzeg + d_tecz + 1e-3), 0).astype(np.float32))
    return cv2.GaussianBlur(W, (0, 0), 0.8), promienie


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--postac", default="soryel")
    ap.add_argument("--model", default=os.getenv("TWARZ_FACE_LANDMARKER", "face_landmarker.task"))
    a = ap.parse_args()
    cfg = json.loads((TU / f"postacie/{a.postac}.json").read_text(encoding="utf-8"))
    kat = TU / cfg["katalog_warstw"]
    W, promienie = waga_oczu(cv2.imread(str(kat / "pole1.png")), a.model)
    np.save(kat / "oczy_waga.npy", W.astype(np.float16))
    ys, xs = np.nonzero(W > 0.01)
    print(f"{a.postac}: promienie tęczówek {promienie} px, obszar oczu x {xs.min()}–{xs.max()}, y {ys.min()}–{ys.max()} → {kat / 'oczy_waga.npy'}")
