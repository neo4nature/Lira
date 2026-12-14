"""Pole przesunięć skrętu głowy dla odtwarzacza (11.12.2026, Neo: „jak dojdzie ruch głową”).

Z filmu obrotu (Dot) bierze dwie klatki: przód i lekki skręt. MediaPipe znajduje na nich punkty twarzy,
klatki wyrównuje do pola 1, a ruch punktów (skręt − przód) przenosi na pole 1. Z tego robi gładkie pole
przesunięć (trójkąty Delaunaya, rogi kadru stoją). Odtwarzacz wygina nim własną planszę, nie miesza obrazów.
Wymaga MediaPipe i OpenCV (.venv repo). Kierunek skrętu = kierunek w wybranej klatce (w stronę rozmówczyni).

    python3 skret.py --postac soryel --model face_landmarker.task
Ustawienia w postacie/<nazwa>.json: "skret": {"film": ..., "przod_s": 0.0, "lewo_s": 1.2, "prawo_s": 3.2}
Wynik: <katalog_warstw>/skret_D_lewo.npy i skret_D_prawo.npy (h×w×2, float16) — nos idzie w lewo / w prawo kadru;
odtwarzacz wybiera mapę tak samo jak kierunek spojrzenia (Lira, przegląd 11.12).
"""
import argparse, json, math, os, subprocess, tempfile
from pathlib import Path
import numpy as np
import cv2
import mediapipe as mp
from mediapipe.tasks import python as mpt
from mediapipe.tasks.python import vision

TU = Path(__file__).resolve().parent


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--postac", default="soryel")
    ap.add_argument("--model", default=os.getenv("TWARZ_FACE_LANDMARKER",
                    "face_landmarker.task"))
    a = ap.parse_args()
    cfg = json.loads((TU / f"postacie/{a.postac}.json").read_text(encoding="utf-8"))
    sk = cfg["skret"]
    kat = TU / cfg["katalog_warstw"]
    det = vision.FaceLandmarker.create_from_options(vision.FaceLandmarkerOptions(
        base_options=mpt.BaseOptions(model_asset_path=a.model), num_faces=1, output_facial_transformation_matrixes=True))

    def klatka(t):
        with tempfile.TemporaryDirectory() as d:
            subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", str(t), "-i", os.path.expanduser(sk["film"]),
                            "-frames:v", "1", f"{d}/k.png"], check=True)
            return cv2.imread(f"{d}/k.png")

    def punkty(img):
        h, w = img.shape[:2]
        r = det.detect(mp.Image(image_format=mp.ImageFormat.SRGB, data=cv2.cvtColor(img, cv2.COLOR_BGR2RGB)))
        if not r.face_landmarks:
            raise SystemExit("MediaPipe nie znalazł twarzy")
        M = np.array(r.facial_transformation_matrixes[0])
        return (np.array([[l.x * w, l.y * h] for l in r.face_landmarks[0]], np.float32),
                math.degrees(math.atan2(-M[2, 0], math.hypot(M[2, 1], M[2, 2]))))

    A = cv2.imread(str(kat / "pole1.png"))
    h, w = A.shape[:2]
    pa, yaw_a = punkty(A)
    fp, _ = punkty(klatka(sk["przod_s"]))
    for strona in ("lewo", "prawo"):
        zrob_mape(strona, sk[f"{strona}_s"], A, pa, yaw_a, fp, punkty, klatka, kat, a.postac)


def zrob_mape(strona, t_skret, A, pa, yaw_a, fp, punkty, klatka, kat, postac):
    h, w = A.shape[:2]
    fs, yaw_s = punkty(klatka(t_skret))
    S, _ = cv2.estimateAffinePartial2D(fp, pa)
    ruch = (fs - fp) @ S[:, :2].T                            # sam ruch, w skali i obrocie pola 1

    ramka = np.array([[0, 0], [w - 1, 0], [0, h - 1], [w - 1, h - 1], [w // 2, 0], [w // 2, h - 1], [0, h // 2], [w - 1, h // 2]], np.float32)
    src, dst = np.vstack([pa, ramka]), np.vstack([pa + ruch, ramka])
    sub = cv2.Subdiv2D((0, 0, w, h))
    for x, y in src:
        sub.insert((float(np.clip(x, 0, w - 1)), float(np.clip(y, 0, h - 1))))
    idx = {(round(float(np.clip(x, 0, w - 1)), 1), round(float(np.clip(y, 0, h - 1)), 1)): i for i, (x, y) in enumerate(src)}
    D = np.zeros((h, w, 2), np.float32)
    for t in sub.getTriangleList():
        v = [idx.get((round(float(t[k]), 1), round(float(t[k + 1]), 1))) for k in (0, 2, 4)]
        if None in v:
            continue
        s3, d3 = np.float32(src[v]), np.float32(dst[v])
        x, y, ww, hh = cv2.boundingRect(s3)
        if ww == 0 or hh == 0:
            continue
        Mt = cv2.getAffineTransform(s3, d3)
        m = np.zeros((hh, ww), np.uint8)
        cv2.fillConvexPoly(m, np.int32(s3 - [x, y]), 1)
        ys, xs = np.nonzero(m)
        X, Y = xs + x, ys + y
        ok = (X < w) & (Y < h)
        X, Y = X[ok], Y[ok]
        D[Y, X, 0] = Mt[0, 0] * X + Mt[0, 1] * Y + Mt[0, 2] - X
        D[Y, X, 1] = Mt[1, 0] * X + Mt[1, 1] * Y + Mt[1, 2] - Y
    D = cv2.GaussianBlur(D, (0, 0), 2.0)
    gx, gy = np.meshgrid(np.arange(w, dtype=np.float32), np.arange(h, dtype=np.float32))
    wyn = cv2.remap(A, gx - D[..., 0], gy - D[..., 1], cv2.INTER_LINEAR, borderMode=cv2.BORDER_REFLECT_101)
    pw, yaw_w = punkty(wyn)
    nos = lambda P: P[1, 0] - (P[234, 0] + P[454, 0]) / 2
    if (nos(pw) - nos(pa) < 0) != (strona == "lewo"):
        print(f"UWAGA {postac} {strona}: nos idzie w przeciwną stronę ({nos(pa):+.1f} → {nos(pw):+.1f}) — sprawdź {strona}_s")
    np.save(kat / f"skret_D_{strona}.npy", D.astype(np.float16))
    print(f"{postac} {strona}: yaw pole1 {yaw_a:+.1f}° → po skręcie {yaw_w:+.1f}° (Dot {yaw_s:+.1f}°); nos względem owalu "
          f"{nos(pa):+.1f} → {nos(pw):+.1f} px; max przesunięcie {np.abs(D).max():.1f} px → {kat / f'skret_D_{strona}.npy'}")


if __name__ == "__main__":
    main()
