"""Tnie planszę mimiki (3x3) na pola i wyrównuje je do pola 1 (korelacja fazowa, sama translacja).

    python3 tnij.py                 # domyślnie: soryel
    python3 tnij.py --postac lira   # Lira
"""
import argparse, json
from pathlib import Path
from PIL import Image
import numpy as np

TU = Path(__file__).resolve().parent
REPO = TU.parent  # katalog awatary/: plansze/ leżą obok twarz/


def _repo_plik(wzgledna):
    """Rozwiązuje ścieżkę względem repo — w worktree output/ nie istnieje, więc sięgamy do głównego repo."""
    p = REPO / wzgledna
    if p.exists():
        return p
    # worktree: główne repo obok .git/commondir
    import subprocess
    try:
        git_common = subprocess.run(["git", "-C", str(REPO), "rev-parse", "--git-common-dir"],
                                    capture_output=True, text=True, check=True).stdout.strip()
        glowne = Path(git_common).resolve().parent
        q = glowne / wzgledna
        if q.exists():
            return q
    except Exception:
        pass
    return p  # zwróć oryginalną — Image.open da czytelny błąd


def wczytaj_postac(nazwa):
    with open(TU / f"postacie/{nazwa}.json", encoding="utf-8") as f:
        return json.load(f)


def tnij(cfg):
    kat = TU / cfg["katalog_warstw"]
    kat.mkdir(exist_ok=True)
    src = _repo_plik(cfg["plansza"])
    im = Image.open(str(src)).convert("RGB")
    XS = [tuple(p) for p in cfg["siatka"]["XS"]]
    YS = [tuple(p) for p in cfg["siatka"]["YS"]]
    W = min(b - a for a, b in XS)
    H = min(b - a for a, b in YS)
    kf = cfg.get("koryguj_fazowo", {})
    ky0, ky1 = kf.get("y_od", 60), kf.get("y_do", 300)
    kx0, kx1 = kf.get("x_od", 120), kf.get("x_do", 360)

    pola = []
    for (y0, y1) in YS:
        for (x0, x1) in XS:
            pola.append(np.asarray(im.crop((x0, y0, x0 + W, y0 + H))).astype(np.float32))

    def przesun(ref, img):
        g = lambda x: x.mean(axis=2)[ky0:ky1, kx0:kx1]
        A = np.fft.fft2(g(ref))
        B = np.fft.fft2(g(img))
        R = A * np.conj(B)
        R /= np.abs(R) + 1e-9
        r = np.fft.ifft2(R).real
        dy, dx = np.unravel_index(np.argmax(r), r.shape)
        if dy > r.shape[0] // 2:
            dy -= r.shape[0]
        if dx > r.shape[1] // 2:
            dx -= r.shape[1]
        return int(dy), int(dx)

    wyn = {}
    for i, p in enumerate(pola, 1):
        dy, dx = przesun(pola[0], p)
        q = np.roll(np.roll(p, dy, axis=0), dx, axis=1)
        Image.fromarray(q.clip(0, 255).astype(np.uint8)).save(kat / f"pole{i}.png")
        wyn[i] = (dy, dx)
    print("rozmiar", W, H, "przesuniecia", wyn)
    json.dump({"W": W, "H": H, "przesuniecia": wyn}, open(kat / "uklad.json", "w"))


def tnij_gesty(cfg):
    """Dokłada pola z planszy gestów (siatka kolumny×wiersze, inna skala niż plansza mimiki) jako pole<N>.png.
    Każde pole dopasowane do pola 1 skalą (przeszukanie) i przesunięciem (korelacja fazowa na okolicy twarzy)."""
    g = cfg.get("gesty")
    if not g:
        return
    kat = TU / cfg["katalog_warstw"]
    ref = np.asarray(Image.open(kat / "pole1.png").convert("RGB")).astype(np.float32)
    H, W, _ = ref.shape
    kf = cfg.get("koryguj_fazowo", {})
    ky0, ky1 = kf.get("y_od", 60), kf.get("y_do", 300)
    kx0, kx1 = kf.get("x_od", 120), kf.get("x_do", 360)
    okno = np.outer(np.hanning(ky1 - ky0), np.hanning(kx1 - kx0))
    gref = ref.mean(2)[ky0:ky1, kx0:kx1]
    gref = (gref - gref.mean()) * okno
    A = np.fft.fft2(gref)

    def faza(img):
        gi = img.mean(2)[ky0:ky1, kx0:kx1]
        gi = (gi - gi.mean()) * okno
        R = A * np.conj(np.fft.fft2(gi))
        R /= np.abs(R) + 1e-9
        r = np.fft.ifft2(R).real
        dy, dx = np.unravel_index(np.argmax(r), r.shape)
        szczyt = float(r[dy, dx])
        if dy > r.shape[0] // 2:
            dy -= r.shape[0]
        if dx > r.shape[1] // 2:
            dx -= r.shape[1]
        return szczyt, int(dy), int(dx)

    def na_plotno(img, s):
        h, w, _ = img.shape
        m = np.asarray(Image.fromarray(img.astype(np.uint8)).resize((round(w * s), round(h * s)), Image.LANCZOS)).astype(np.float32)
        mh, mw, _ = m.shape
        out = np.empty((H, W, 3), np.float32)
        out[...] = m[:4, :4].reshape(-1, 3).mean(0)          # brzeg poza kadrem = kolor tła z rogu
        y0, x0 = (mh - H) // 2, (mw - W) // 2                    # środek do środka
        sy0, sx0 = max(0, y0), max(0, x0)
        dy0, dx0 = max(0, -y0), max(0, -x0)
        hh, ww = min(H - dy0, mh - sy0), min(W - dx0, mw - sx0)
        out[dy0:dy0 + hh, dx0:dx0 + ww] = m[sy0:sy0 + hh, sx0:sx0 + ww]
        return out

    im = Image.open(str(_repo_plik(g["plansza"]))).convert("RGB")
    a = np.asarray(im).astype(np.float32)
    Hp, Wp, _ = a.shape
    kol, wie, ramka = g.get("kolumny", 2), g.get("wiersze", 2), g.get("ramka", 4)
    tw, th = Wp // kol, Hp // wie
    wyn = {}
    n = g.get("pierwsze_pole", 10)
    for r in range(wie):
        for c in range(kol):
            kafel = a[r * th + ramka:(r + 1) * th - ramka, c * tw + ramka:(c + 1) * tw - ramka]
            najl = None
            for s in np.arange(g.get("skala_od", 0.55), g.get("skala_do", 0.80), 0.005):
                p = na_plotno(kafel, s)
                sz, dy, dx = faza(p)
                if najl is None or sz > najl[0]:
                    najl = (sz, float(s), dy, dx, p)
            sz, s, dy, dx, p = najl
            q = np.roll(np.roll(p, dy, axis=0), dx, axis=1)
            Image.fromarray(q.clip(0, 255).astype(np.uint8)).save(kat / f"pole{n}.png")
            wyn[n] = {"skala": round(s, 3), "dy": dy, "dx": dx, "szczyt": round(sz, 3)}
            n += 1
    print("gesty", wyn)
    uk = json.load(open(kat / "uklad.json")) if (kat / "uklad.json").exists() else {}
    uk["gesty"] = wyn
    json.dump(uk, open(kat / "uklad.json", "w"))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--postac", default="soryel", help="nazwa postaci (plik postacie/<nazwa>.json)")
    a = ap.parse_args()
    cfg = wczytaj_postac(a.postac)
    tnij(cfg)
    tnij_gesty(cfg)
