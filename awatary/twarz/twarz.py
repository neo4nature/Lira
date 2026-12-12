"""Twarz na żywo — odtwarzacz warstw (10.12.2026, pomysł Neo: miny + mieszanie stanów jak u Cogleya,
usta od dźwięku, mina z tekstu jak u Miku).

    python3 twarz.py "No, zmień minę 🤔 w połowie zdania, a ja spokojnie dokończę 🙂 co miałam powiedzieć."
    python3 twarz.py --postac lira "Witaj ;> No to jak?"
    python3 twarz.py --bez-okna "..."      # tylko pomiar (CPU, zgodność ust), bez ffplay

Warstwy: warstwy/pole1..9.png (pocięta plansza, wyrównana do pola 1): 1 spokój, 2 półuśmiech, 3 uśmiech,
4 zaduma, 5 zdziwienie, 6 troska, 7 mrugnięcie, 8 usta „eh", 9 usta „ah".
Skład klatki: włosy i ubranie z pola 1 → owal twarzy z miny (przejście 0,3 s) → przy zmianie miny góra twarzy
przez 0,15 s z mrugnięcia → wąska maska ust (środek warg + żuchwa, kąciki zostają z miny) ← głośność głosu
→ przy zadumie lekki przechył głowy wokół szyi.
Głos: edge-tts; czas słów z WordBoundary steruje zmianą miny.
Okno: ffplay czyta surowe klatki RGB ze stdin; dźwięk gra paplay (jak tts.py), a klatki czekają na jego bufor.
"""
import argparse, asyncio, io, json, os, random, re, subprocess, sys, time
from pathlib import Path
import numpy as np
from PIL import Image, ImageFilter

TU = Path(__file__).resolve().parent
REPO = TU.parent  # katalog awatary/: plansze/ leżą obok twarz/
FPS = 25

# ---- domyślne stałe (Soryel) — zastępowane przez postac_cfg, gdy podana ----
MINY = {"spokój": 1, "półuśmiech": 2, "uśmiech": 3, "zaduma": 4, "zdziwienie": 5, "troska": 6}
EMOTKI = {"🙂": 2, ";>": 2, "😊": 3, ":)": 3, "🤔": 4, "😮": 5, "😟": 6, "😢": 6}

_postac_cfg = None   # globalny config postaci — None = tryb Soryel (kompatybilność wsteczna)


def wczytaj_postac(nazwa):
    with open(TU / f"postacie/{nazwa}.json", encoding="utf-8") as f:
        return json.load(f)


def ustaw_postac(cfg):
    """Ustawia globalny config postaci — wpływa na MINY, EMOTKI, SLOWNE i wczytaj()."""
    global _postac_cfg, MINY, EMOTKI, SLOWNE
    _postac_cfg = cfg
    MINY = cfg.get("miny", MINY)
    EMOTKI = cfg.get("emotki", EMOTKI)
    SLOWNE = re.compile(r"\{(" + "|".join(re.escape(k) for k in MINY) + r")\}")


SLOWNE = re.compile(r"\{(" + "|".join(re.escape(k) for k in MINY) + r")\}")


# ---------------------------------------------------------------------------------------- warstwy i maski
def wczytaj():
    cfg = _postac_cfg
    kat = TU / (cfg["katalog_warstw"] if cfg else "warstwy")
    P = {i: np.asarray(Image.open(kat / f"pole{i}.png").convert("RGB")).astype(np.float32)
         for i in range(1, 21) if (kat / f"pole{i}.png").exists()}   # 1–9 mimika, 10+ plansza gestów
    H, W, _ = P[1].shape
    yy, xx = np.mgrid[0:H, 0:W]

    def owal(cx, cy, rx, ry, rozmycie):
        m = (((xx - cx) / rx) ** 2 + ((yy - cy) / ry) ** 2 <= 1).astype(np.float32)
        m = np.asarray(Image.fromarray((m * 255).astype(np.uint8)).filter(ImageFilter.GaussianBlur(rozmycie))) / 255.0
        return m[..., None]

    if cfg and "maski" in cfg:
        mk = cfg["maski"]
        maski = {}
        for klucz in ("twarz", "gora", "usta"):
            o = mk[klucz]
            maski[klucz] = owal(o["cx"], o["cy"], o["rx"], o["ry"], o["rozmycie"])
    else:
        maski = {
            "twarz": owal(240, 185, 82, 112, 10),
            "gora": owal(240, 138, 78, 40, 8),
            "usta": owal(251, 238, 22, 27, 5),
        }
    return P, maski, (W, H)


# ---------------------------------------------------------------------------------------- głos
def rozbierz_tekst(tekst):
    """→ (tekst do powiedzenia, [(numer słowa, mina)]). Mina zaczyna się na słowie po znaczniku."""
    zmiany, mowa, n_slow = [], [], 0
    tokeny = re.findall(r"\{[^}]+\}|;>|;\)|:\)|:\*|;[pP](?![a-ząćęłńóśźż])|\S+", tekst)
    for t in tokeny:
        m = SLOWNE.fullmatch(t)
        mina = MINY[m.group(1)] if m else EMOTKI.get(t)
        if mina is None:
            for e, k in EMOTKI.items():
                if e in t and len(e) == 1:
                    mina, t = k, t.replace(e, "")
        if mina is not None:
            zmiany.append((n_slow, mina))
        if t and not SLOWNE.fullmatch(t) and t not in EMOTKI:
            mowa.append(t); n_slow += 1
    return " ".join(mowa), zmiany


def syntezuj(tekst):
    """edge-tts → (próbki float32 mono, sr, [czas_startu_słowa])."""
    import edge_tts
    sys.path.insert(0, str(REPO / "kernel/app"))
    cfg = _postac_cfg
    if cfg and "glos" in cfg:
        gc = cfg["glos"]
        glos = os.getenv(gc["edge_tts_voice_pl"], gc["domyslny_voice"])
        pitch = os.getenv(gc["edge_tts_pitch"], gc["domyslny_pitch"])
        rate = os.getenv(gc["edge_tts_rate"], gc["domyslny_rate"])
    else:
        glos = os.getenv("SORYEL_TTS_VOICE_PL", "pl-PL-ZofiaNeural")
        pitch = os.getenv("SORYEL_TTS_PITCH", "+5Hz")
        rate = os.getenv("SORYEL_TTS_RATE", "-5%")
    mp3, slowa = bytearray(), []

    async def _s():
        c = edge_tts.Communicate(tekst, glos, pitch=pitch, rate=rate, boundary="WordBoundary")
        async for ch in c.stream():
            if ch["type"] == "audio":
                mp3.extend(ch["data"])
            elif ch["type"] == "WordBoundary":
                slowa.append(ch["offset"] / 1e7)
    asyncio.run(asyncio.wait_for(_s(), timeout=60))
    pcm = subprocess.run(["ffmpeg", "-v", "error", "-i", "pipe:0", "-f", "f32le", "-ac", "1", "-ar", "24000", "pipe:1"],
                         input=bytes(mp3), capture_output=True, check=True).stdout
    return np.frombuffer(pcm, np.float32).copy(), 24000, slowa


def obwiednia(x, sr):
    """Głośność na klatkę (0..1): RMS okna 40 ms, szybki atak, wolniejsze opadanie, normalizacja do 95. percentyla."""
    n = int(sr / FPS)
    r = np.array([np.sqrt(np.mean(x[i:i + n] ** 2)) if len(x[i:i + n]) else 0 for i in range(0, len(x), n)])
    r = r / (np.percentile(r[r > 0], 95) if (r > 0).any() else 1)
    out, v = np.zeros_like(r), 0.0
    for i, a in enumerate(np.clip(r, 0, 1)):
        v = v + (a - v) * (0.7 if a > v else 0.35)
        out[i] = v
    return out


# ---------------------------------------------------------------------------------------- skład klatki
def gladko(t):
    t = min(max(t, 0.0), 1.0)
    return t * t * (3 - 2 * t)


def wytnij_tlo(P, maska_twarz=None):
    """Postać bez tła (na pulpit): alfa z min-odległości koloru do próbek tła pobranych z boków i rogów kadru.
    Multi-sample łapie gradient tła (Lira: (120,119) po bokach → (86,69,55) w środku góry).
    Próbki bierzemy TYLKO z lewej/prawej krawędzi + rogów + zewnętrznych ćwiartek górnej krawędzi,
    żeby nie łapać włosów/ubrania z dolnej i środkowej góry.
    Poprawka 4: alfa nie może spaść poniżej owalu twarzy — wnętrze twarzy jest zawsze nieprzezroczyste,
    nawet gdy kolor oczu zbliżony do tła (Lira: oczy bliskie (120,119,119) → dziury w alfie).
    shortcut: klucz po kolorze — prześwitujący materiał na ramieniu ma kolor zbliżony do tła i bywa
    częściowo przezroczysty; ulepszyć maską z segmentacji, gdy będzie (MediaPipe na Pi 5)."""
    a = P[1]
    H, W, _ = a.shape
    pas = 15
    blok = 20

    # Próbki tła: lewa i prawa krawędź (pełna wysokość), 4 rogi, zewnętrzne ćwiartki górnej krawędzi
    bg_colors = []
    for y0 in range(0, H, blok):
        y1 = min(y0 + blok, H)
        bg_colors.append(a[y0:y1, :pas].reshape(-1, 3).mean(0))
        bg_colors.append(a[y0:y1, -pas:].reshape(-1, 3).mean(0))
    cs = 25
    bg_colors.append(a[:cs, :cs].reshape(-1, 3).mean(0))
    bg_colors.append(a[:cs, -cs:].reshape(-1, 3).mean(0))
    bg_colors.append(a[-cs:, :cs].reshape(-1, 3).mean(0))
    bg_colors.append(a[-cs:, -cs:].reshape(-1, 3).mean(0))
    qw = W // 4
    bg_colors.append(a[:pas, :qw].reshape(-1, 3).mean(0))
    bg_colors.append(a[:pas, -qw:].reshape(-1, 3).mean(0))
    bg_arr = np.array(bg_colors)

    # Min-odległość do dowolnej próbki tła
    d_min = np.full((H, W), np.inf, np.float32)
    for bg_c in bg_arr:
        d = np.sqrt(((a - bg_c) ** 2).sum(2))
        d_min = np.minimum(d_min, d)

    cfg = _postac_cfg or {}
    prog, zakres = cfg.get("klucz_prog", 10), cfg.get("klucz_zakres", 18)   # jasne tło (Soryel): wyższy próg zdejmuje jasne obwódki włosów
    alfa = np.clip((d_min - prog) / zakres, 0, 1)
    alfa = np.asarray(Image.fromarray((alfa * 255).astype(np.uint8)).filter(ImageFilter.GaussianBlur(0.8))) / 255.0
    # Poprawka 4: owal twarzy = podłoga alfy — wnętrze nigdy przezroczyste
    if maska_twarz is not None:
        podloga = maska_twarz[..., 0] if maska_twarz.ndim == 3 else maska_twarz
        alfa = np.maximum(alfa, podloga)
    alfa *= np.clip((H - 1 - np.arange(H)) / 40.0, 0, 1)[:, None]          # wygaszenie 40 px u dołu
    # Szary klucz: poza powiększonym owalem twarzy i powyżej ramion zdejmij szare, mało nasycone piksele
    # jaśniejsze niż próg — u Soryel jasne pasma na brzegach loków, u Liry resztka chmury tła.
    # Ochrona: owal twarzy ×(ochrona_rx, ochrona_ry) trzyma kolczyk/uszy, do_y trzyma ubranie (srebrna klamra).
    # shortcut: reguła po kolorze, nie segmentacja; ulepszyć maską z segmentacji (MediaPipe na Pi 5).
    sk = (_postac_cfg or {}).get("szary_klucz")
    if sk:
        src = P[1]
        mx, mn = src.max(2), src.min(2)
        sat = (mx - mn) / np.maximum(mx, 1)
        szary = np.clip((0.16 - sat) / 0.08, 0, 1) * np.clip((src.mean(2) - sk["jasnosc_od"]) / 25, 0, 1)
        o = _postac_cfg["maski"]["twarz"]
        yy, xx = np.mgrid[0:H, 0:W]
        ochrona = (((xx - o["cx"]) / (o["rx"] * sk["ochrona_rx"])) ** 2
                   + ((yy - o["cy"]) / (o["ry"] * sk["ochrona_ry"])) ** 2 <= 1) | (yy >= sk["do_y"])
        alfa = alfa * (1 - szary * (~ochrona))
    # Odmieszanie: kolor tła z rogów (najczytelsze próbki)
    tlo = np.concatenate([a[:pas, :pas].reshape(-1, 3), a[:pas, -pas:].reshape(-1, 3)]).mean(0)
    al = alfa[..., None]
    for i in P:                                                             # odmieszanie szarości z brzegów
        P[i] = np.where(al > 0.02, (P[i] - (1 - al) * tlo) / np.maximum(al, 0.02), P[i]).clip(0, 255)
    return alfa.astype(np.float32)


class Twarz:
    def __init__(self, P, maski, alfa=None, cfg=None):
        self.P, self.M, self.alfa = P, maski, alfa
        self.mina, self.poprzednia, self.t_zmiany, self.przechyl = 1, 1, -9.0, 0.0
        self.t_mrug = -9.0
        self.cisza_od = None
        self.powrot_trwa = False
        self.nastepny_gest = None
        self.gest_w_ciszy_do = None
        self.cfg = cfg or _postac_cfg
        c = self.cfg or {}
        self.powrot_do_spokoju_s = c.get("powrot_do_spokoju_s", {})
        self.gest_trwa_s = c.get("gest_trwa_s", {})
        self.unies_px = c.get("unies_px", {})   # gest z uniesieniem głowy (buziak): piksele w górę
        self.unies = 0.0
        self.gesty_w_ciszy = c.get("gesty_w_ciszy", [])
        self.pole_mrug = c.get("pole_mrug", 7)
        self.pole_eh = c.get("pole_eh", 8)
        self.pole_ah = c.get("pole_ah", 9)
        self.pole_zaduma = c.get("pole_zaduma", 4)
        self.przechyl_zaduma = c.get("przechyl_zaduma", 3.0)
        self.sluchanie_deg = float(c.get("sluchanie_przechyl", 0.0))   # gest „słucham Cię”: przechył w stronę mówiącej (Neo 11.12, live)
        self.sluchanie_do = -1.0
        # zerknięcie samymi oczami (Neo 11.12): mapa z oczy.py, tęczówki jadą o zerk px w poziomie, powieki stoją
        self.zerk, self.zerk_px = 0.0, float(c.get("zerkniecie_px", 4.0))
        self.oczy_W = None
        plik_oczu = TU / c.get("katalog_warstw", "warstwy") / "oczy_waga.npy"
        try:
            W = np.load(plik_oczu)
            if W.shape != self.P[1].shape[:2]:          # mapa z innej planszy/rozmiaru — wyłożyłaby klatkę (Lira, przegląd 11.12)
                print(f"[twarz] {plik_oczu.name}: rozmiar {W.shape} ≠ pole1 {self.P[1].shape[:2]} — zerknięcie wyłączone, "
                      f"przelicz: python3 oczy.py --postac <nazwa>", file=sys.stderr, flush=True)
            else:
                self.oczy_W = np.nan_to_num(W.astype(np.float32)).clip(0, 1)
        except (OSError, ValueError):
            print(f"[twarz] brak {plik_oczu.name} — oczy stoją; zerknięcie po: python3 oczy.py --postac <nazwa> "
                  f"(wymaga mediapipe i opencv)", file=sys.stderr, flush=True)
        sr = c.get("srodek_obrotu", [240, 330])
        self.srodek_obrotu = tuple(sr)
        self.kolor_tla_pusty = tuple(c.get("kolor_tla_pusty", [190, 190, 192]))
        # Poprawka 1 — uśmiech: mniejsza maska otworu (zęby) + redukcja otwarcia
        self.pola_usmiech = set(c.get("pola_usmiech", []))
        self.pola_bez_ust = set(c.get("pola_bez_ust", []))
        self.usmiech_rx_sk = c.get("usmiech_usta_rx_skala", 1.0)
        self.usmiech_ry_sk = c.get("usmiech_usta_ry_skala", 1.0)
        self.usmiech_otwarcie = c.get("usmiech_otwarcie_mnoznik", 1.0)
        # Poprawka 3 — brew: cap wagi + powiększona/zmiękczyona maska gora
        self.brew_max_waga = c.get("brew_max_waga", 1.0)
        self.brew_pole = None
        if self.brew_max_waga < 1.0:
            for nazwa, numer in (c.get("miny") or {}).items():
                if nazwa == "brew":
                    self.brew_pole = numer
                    break
        # Powiększona maska gora dla brwi — krawędź nie przebija
        self.brew_gora_skala_rx = c.get("brew_gora_skala_rx", 1.15)
        self.brew_gora_skala_ry = c.get("brew_gora_skala_ry", 1.3)
        self.brew_gora_rozmycie = c.get("brew_gora_rozmycie", 0)  # dodatkowe rozmycie (0 = bez zmian)

    def zmien(self, mina, t):
        self.nastepny_gest = self.gest_w_ciszy_do = None
        if mina not in self.P:            # stare warstwy bez planszy gestów: mina pominięta zamiast KeyError
            print(f"[twarz] brak warstwy pole{mina}.png — uruchom tnij.py --postac <nazwa>", file=sys.stderr, flush=True)
            return
        if mina != self.mina:
            self.poprzednia, self.mina, self.t_zmiany = self.mina, mina, t
            self.powrot_trwa = False

    def aktualizuj_powrot(self, t, mowi):
        """Zegar ciszy opiera się na odtwarzaniu wypowiedzi, również w pauzach między słowami.
        Gesty z gest_trwa_s (oczko, języczek, buziak) wracają po swoim czasie także w trakcie mowy."""
        trwa = self.gest_trwa_s.get(str(self.mina))
        if trwa is not None and t - self.t_zmiany >= trwa:
            self.zmien(1, t)
            self.powrot_trwa = True
            return
        if not self.powrot_do_spokoju_s:
            return
        if mowi:
            self.cisza_od = None
            return
        if self.cisza_od is None:
            self.cisza_od = t
        limit = self.powrot_do_spokoju_s.get(str(self.mina))
        if self.mina != 1 and limit is not None and t - max(self.cisza_od, self.t_zmiany) >= limit:
            self.zmien(1, t)
            self.powrot_trwa = True

    def aktualizuj_gesty_w_ciszy(self, t, mowi):
        """Losuj krótki gest wyłącznie w spokoju. Jawna mina przejmuje twarz przez zmien()."""
        if not self.gesty_w_ciszy:
            return
        if mowi:
            self.nastepny_gest = None
            if self.gest_w_ciszy_do is not None:
                self.zmien(1, t)
            return
        if self.gest_w_ciszy_do is not None:
            if t >= self.gest_w_ciszy_do:
                self.zmien(1, t)
            return
        if self.mina != 1 or t - self.t_zmiany < 0.35:
            self.nastepny_gest = None
            return
        if self.nastepny_gest is None:
            self.nastepny_gest = t + random.uniform(25, 45)
        elif t >= self.nastepny_gest:
            self.zmien(random.choice(self.gesty_w_ciszy), t)
            self.gest_w_ciszy_do = t + 1.0

    def mrugnij(self, t):
        self.t_mrug = t

    def slucham(self, t, ile_s):
        """Mówi druga twarz: przez ile_s głowa lekko przechyla się w jej stronę, potem miękko wraca."""
        self.sluchanie_do = t + ile_s

    def _cel_przechylu(self, t):
        if self.mina == self.pole_zaduma:
            return self.przechyl_zaduma
        return self.sluchanie_deg if t < self.sluchanie_do else 0.0

    def _cel_zerkniecia(self, t):
        if self.oczy_W is None or t >= self.sluchanie_do or self.sluchanie_deg == 0:
            return 0.0
        return -self.zerk_px if self.sluchanie_deg > 0 else self.zerk_px   # przechył +: rozmówczyni po lewej → oczy w lewo

    def _zerknij(self, img):
        """Przesuwa piksele oczu o zerk·W w poziomie (interpolacja liniowa) w prostokącie wokół oczu."""
        r0, r1, c0, c1 = self.oczy_box
        sub = img[r0:r1, c0:c1]
        h, w = sub.shape[:2]
        zx = np.arange(w, dtype=np.float32)[None, :] - self.zerk * self.oczy_Wc
        x0 = np.clip(np.floor(zx).astype(np.int32), 0, w - 2)
        f = np.clip(zx - x0, 0, 1)[..., None]
        rows = np.arange(h)[:, None]
        img[r0:r1, c0:c1] = sub[rows, x0] * (1 - f) + sub[rows, x0 + 1] * f
        return img

    def spokojna(self, t):
        """Nic się nie rusza (po przejściu, po mrugnięciu, przechył osiadł) — klatka taka jak poprzednia."""
        cel = self._cel_przechylu(t)
        cel_u = float(self.unies_px.get(str(self.mina), 0))
        if abs(self._cel_zerkniecia(t) - self.zerk) > 0.05:
            return False
        return (t - self.t_zmiany > 0.35 and t - self.t_mrug > 0.2 and abs(cel - self.przechyl) < 0.05
                and abs(cel_u - self.unies) < 0.3)

    def _przytnij(self):
        """Raz: prostokąt owalu twarzy — poza nim klatka jest zawsze taka sama (pole 1), więc tam nic nie liczymy.
        Na pulpicie mówienie kosztowało 78% rdzenia przy liczeniu całego kadru (pomiar 10.12)."""
        m = self.M["twarz"][..., 0] > 0.002
        ys, xs = np.nonzero(m)
        self.Y, self.X = slice(ys.min(), ys.max() + 1), slice(xs.min(), xs.max() + 1)
        self.Pc = {i: v[self.Y, self.X] for i, v in self.P.items()}
        if self.oczy_W is not None:
            Wc = self.oczy_W[self.Y, self.X]
            ys, xs = np.nonzero(Wc > 0.01)
            if len(ys):
                m = 2
                self.oczy_box = (max(ys.min() - m, 0), ys.max() + m + 1, max(xs.min() - m, 0), xs.max() + m + 1)
                r0, r1, c0, c1 = self.oczy_box
                self.oczy_Wc = Wc[r0:r1, c0:c1]
            else:
                self.oczy_W = None
        self.Mc = {k: v[self.Y, self.X] for k, v in self.M.items()}
        kan = [self.P[1].clip(0, 255)] + ([self.alfa * 255] if self.alfa is not None else [])
        self.baza = np.dstack(kan).astype(np.uint8)
        # Poprawka 3b — pre-compute powiększona maska gora dla brwi
        if self.brew_pole is not None and (self.brew_gora_skala_rx > 1.0 or self.brew_gora_skala_ry > 1.0 or self.brew_gora_rozmycie > 0):
            c = self.cfg or {}
            mk = c.get("maski", {}).get("gora", {})
            cx_g = mk.get("cx", 240)
            cy_g = mk.get("cy", 138)
            rx_g = mk.get("rx", 78)
            ry_g = mk.get("ry", 40)
            blur_g = mk.get("rozmycie", 8)
            rx_big = rx_g * self.brew_gora_skala_rx
            ry_big = ry_g * self.brew_gora_skala_ry
            blur_big = blur_g + self.brew_gora_rozmycie
            H_full, W_full, _ = self.P[1].shape
            yy, xx = np.mgrid[0:H_full, 0:W_full]
            m_bg = (((xx - cx_g) / rx_big) ** 2 + ((yy - cy_g) / ry_big) ** 2 <= 1).astype(np.float32)
            m_bg = np.asarray(Image.fromarray((m_bg * 255).astype(np.uint8)).filter(
                ImageFilter.GaussianBlur(blur_big))) / 255.0
            self.Mc_brew_gora = m_bg[self.Y, self.X][..., None]
        # Poprawka 1 — pre-compute mniejsza maska otworu ust przy uśmiechu
        if self.pola_usmiech and (self.usmiech_rx_sk < 1.0 or self.usmiech_ry_sk < 1.0):
            c = self.cfg or {}
            mk = c.get("maski", {}).get("usta", {})
            cx = mk.get("cx", 251)
            cy_m = mk.get("cy", 238)
            rx = mk.get("rx", 22)
            ry = mk.get("ry", 27)
            blur = mk.get("rozmycie", 5)
            rx_sm = rx * self.usmiech_rx_sk
            ry_sm = ry * self.usmiech_ry_sk
            H_full, W_full, _ = self.P[1].shape
            yy, xx = np.mgrid[0:H_full, 0:W_full]
            m_sm = (((xx - cx) / rx_sm) ** 2 + ((yy - cy_m) / ry_sm) ** 2 <= 1).astype(np.float32)
            m_sm = np.asarray(Image.fromarray((m_sm * 255).astype(np.uint8)).filter(
                ImageFilter.GaussianBlur(blur))) / 255.0
            self.Mc_usmiech_usta = m_sm[self.Y, self.X][..., None]

    def klatka(self, t, glosnosc):
        if not hasattr(self, "baza"):
            self._przytnij()
        P, M = self.Pc, self.Mc
        od_zmiany = t - self.t_zmiany
        k = gladko(od_zmiany / 0.3)
        # Poprawka 3 — brew: cap wagi mieszania, żeby brew nie przebijała przy krawędzi maski
        k_eff = k
        if self.brew_pole is not None and self.brew_max_waga < 1.0:
            if self.mina == self.brew_pole:
                k_eff = min(k, self.brew_max_waga)
            elif self.poprzednia == self.brew_pole:
                k_eff = max(k, 1.0 - self.brew_max_waga)
        twarz = P[self.mina] if k_eff >= 1 else P[self.poprzednia] * (1 - k_eff) + P[self.mina] * k_eff
        # Przy automatycznym powrocie powieki zasłaniają mieszanie brwi do końca przejścia.
        czas_mrug_zmiany = 0.3 if self.powrot_trwa else 0.15
        if 0 <= od_zmiany < czas_mrug_zmiany or 0 <= t - self.t_mrug < 0.15:
            gora_m = M["gora"]
            # Poprawka 3b — powiększona maska gora przy brwi (unika prostokątnej łaty)
            if hasattr(self, "Mc_brew_gora") and self.brew_pole is not None:
                is_brew = self.mina == self.brew_pole or self.poprzednia == self.brew_pole
                if is_brew:
                    gora_m = self.Mc_brew_gora
            twarz = twarz * (1 - gora_m) + P[self.pole_mrug] * gora_m
        img = P[1] * (1 - M["twarz"]) + twarz * M["twarz"]
        a = float(glosnosc)
        if a > 0.08:                                       # usta mowy w wąskiej masce, kąciki z miny
            # Poprawka 1 — waga uśmiechu: ile z mieszanki to uśmiech
            w_usmiech = 0.0
            if self.pola_usmiech:
                m_smile = self.mina in self.pola_usmiech
                p_smile = self.poprzednia in self.pola_usmiech
                if m_smile and p_smile:
                    w_usmiech = 1.0
                elif m_smile:
                    w_usmiech = k
                elif p_smile:
                    w_usmiech = 1.0 - k
            otw = gladko((a - 0.15) / 0.6)
            if w_usmiech > 0.01 and hasattr(self, "Mc_usmiech_usta"):
                # Redukcja otwarcia proporcjonalnie do wagi uśmiechu
                otw *= 1.0 - w_usmiech * (1.0 - self.usmiech_otwarcie)
                # Mniejsza maska otworu: kąciki i zarys warg zostają z miny, mieszamy tylko wnętrze
                maska = M["usta"] * (1 - w_usmiech) + self.Mc_usmiech_usta * w_usmiech
            else:
                maska = M["usta"]
            eh = P[self.pole_eh]
            ah = P[self.pole_ah]
            usta = eh * (1 - otw) + ah * otw
            alfa = maska * gladko((a - 0.08) / 0.15)
            # Gesty ustami (języczek, buziak): usta zostają z pola gestu, mowa ich nie nadpisuje
            pb = self.pola_bez_ust
            if pb:
                w_bez = (k if self.mina in pb else 0.0) + ((1 - k) if self.poprzednia in pb else 0.0)
                alfa = alfa * (1 - min(1.0, w_bez))
            img = img * (1 - alfa) + usta * alfa
        cel = self._cel_przechylu(t)   # zaduma albo słuchanie: lekki przechył
        self.przechyl += (cel - self.przechyl) * 0.06
        self.zerk += (self._cel_zerkniecia(t) - self.zerk) * 0.3      # oczy szybciej niż głowa (0,06): najpierw wzrok
        if self.oczy_W is not None and abs(self.zerk) > 0.05:
            img = self._zerknij(img)
        kadr = self.baza.copy()
        kadr[self.Y, self.X, :3] = img.clip(0, 255).astype(np.uint8)
        out = Image.fromarray(kadr, "RGBA" if self.alfa is not None else "RGB")
        pusty = (*self.kolor_tla_pusty, 0) if self.alfa is not None else self.kolor_tla_pusty
        if abs(self.przechyl) > 0.05:
            out = out.rotate(self.przechyl, resample=Image.BILINEAR, center=self.srodek_obrotu, fillcolor=pusty)
        cel_u = float(self.unies_px.get(str(self.mina), 0))
        self.unies += (cel_u - self.unies) * 0.15                      # miękko w górę i z powrotem
        if abs(self.unies) > 0.3:
            out = out.transform(out.size, Image.AFFINE, (1, 0, 0, 0, 1, self.unies), resample=Image.BILINEAR, fillcolor=pusty)
        return out


def przygotuj(tekst, katalog):
    """Dla odtwarzacza na pulpicie (systemowy python bez edge-tts): głos → katalog/glos.wav, plan → katalog/plan.json."""
    import wave
    katalog = Path(katalog)
    katalog.mkdir(parents=True, exist_ok=True)
    mowa, zmiany = rozbierz_tekst(tekst)
    x, sr, slowa = syntezuj(mowa)
    with wave.open(str(katalog / "glos.wav"), "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(sr)
        w.writeframes((np.clip(x, -1, 1) * 32767).astype(np.int16).tobytes())
    plan = {"tekst": mowa, "czas_s": len(x) / sr,
            "glosnosc": [round(float(v), 3) for v in obwiednia(x, sr)],
            "zmiany": sorted([slowa[min(n, len(slowa) - 1)] if slowa else 0.0, m] for n, m in zmiany)}
    (katalog / "plan.json").write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
    return plan


# ---------------------------------------------------------------------------------------- przebieg
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("tekst")
    ap.add_argument("--postac", default="soryel", help="nazwa postaci (plik postacie/<nazwa>.json)")
    ap.add_argument("--bez-okna", action="store_true")
    ap.add_argument("--skala", type=float, default=1.5)
    ap.add_argument("--cisza-po", type=float, default=0.8, help="sekundy ciszy po zdaniu, np. 13 do próby powrotu")
    ap.add_argument("--zapis", help="zapisz też klatki + głos do pliku mp4 (do pomiaru)")
    ap.add_argument("--przygotuj", metavar="KATALOG", help="tylko głos + plan dla twarz_pulpit.py")
    a = ap.parse_args()
    if not np.isfinite(a.cisza_po) or a.cisza_po < 0:
        ap.error("--cisza-po musi być skończoną liczbą nieujemną")

    cfg = wczytaj_postac(a.postac)
    ustaw_postac(cfg)

    if a.przygotuj:
        przygotuj(a.tekst, a.przygotuj)
        return
    P, M, (W, H) = wczytaj()
    mowa, zmiany = rozbierz_tekst(a.tekst)
    x, sr, slowa = syntezuj(mowa)
    env = obwiednia(x, sr)
    plan = sorted((slowa[min(n, len(slowa) - 1)] if slowa else 0.0, m) for n, m in zmiany)
    twarz = Twarz(P, M, cfg=cfg)
    tytul = cfg.get("nazwa", a.postac.capitalize())
    czas_mowy = len(x) / sr
    dl = czas_mowy + a.cisza_po
    n_kl = int(dl * FPS)

    okno = None
    if not a.bez_okna:
        SW, SH = int(W * a.skala) // 2 * 2, int(H * a.skala) // 2 * 2
        okno = subprocess.Popen(["ffplay", "-v", "error", "-autoexit", "-window_title", tytul, "-fflags", "nobuffer",
                                 "-flags", "low_delay", "-framedrop", "-f", "rawvideo", "-pixel_format", "rgb24",
                                 "-video_size", f"{W}x{H}", "-framerate", str(FPS), "-vf", f"scale={SW}:{SH}", "-i", "-"],
                                stdin=subprocess.PIPE)
        okno.stdin.write(np.asarray(twarz.klatka(0, 0)).tobytes() * 3)   # okno otwiera się przed głosem
        time.sleep(1.0)
    zapis = []
    cpu0, t0 = time.process_time(), None
    opozn_audio = 0.0
    straz = None
    if not a.bez_okna:
        sys.path.insert(0, str(REPO / "kernel/app"))
        try:  # ta sama blokada co czytnik stołu i tts_daemon: dwa głosy nigdy naraz
            from voice import tts as straz
            straz._tts_guard_start()
        except Exception as exc:
            print(f"[twarz] bez blokady TTS ({type(exc).__name__})", file=sys.stderr)
            straz = None
        import tempfile, wave
        wav_tmp = tempfile.NamedTemporaryFile(suffix=".wav", delete=False).name
        with wave.open(wav_tmp, "wb") as w:
            w.setnchannels(1); w.setsampwidth(2); w.setframerate(sr)
            w.writeframes((np.clip(x, -1, 1) * 32767).astype(np.int16).tobytes())
        BUFOR_MS = 40
        cmd = ["paplay", f"--latency-msec={BUFOR_MS}"]
        sink = getattr(straz, "TTS_SINK", None) if straz else None
        if sink:
            cmd.append(f"--device={sink}")
        gracz = subprocess.Popen(cmd + [wav_tmp])
        opozn_audio = BUFOR_MS / 1000
    t0 = time.monotonic() + opozn_audio
    opoznienia = []
    for i in range(n_kl):
        t_cel = i / FPS
        teraz = time.monotonic() - t0
        if not a.bez_okna and t_cel > teraz:
            time.sleep(t_cel - teraz)
        while plan and plan[0][0] <= t_cel:
            twarz.zmien(plan.pop(0)[1], t_cel)
        twarz.aktualizuj_powrot(t_cel, t_cel < czas_mowy)
        g = env[i] if i < len(env) else 0.0
        im = twarz.klatka(t_cel, g)
        if okno:
            try:
                okno.stdin.write(im.tobytes())
            except BrokenPipeError:
                break
        if a.zapis:
            zapis.append(im.tobytes())
        opoznienia.append((time.monotonic() - t0) - t_cel)
    cpu = time.process_time() - cpu0
    if not a.bez_okna:
        gracz.wait(timeout=30)
        os.unlink(wav_tmp)
    if straz is not None:
        straz._tts_guard_end()
    if okno:
        okno.stdin.close(); okno.wait()
    wynik = {"tekst": mowa, "zmiany_min": plan_str(zmiany, slowa), "klatek": n_kl, "czas_s": round(dl, 2),
             "cpu_s": round(cpu, 2), "cpu_rdzenia_proc": round(100 * cpu / dl, 1),
             "spoznienie_klatki_ms_p95": round(1000 * float(np.percentile(opoznienia, 95)), 1),
             "opoznienie_karty_ms": round(1000 * opozn_audio, 1)}
    if a.zapis:
        wav = Path(a.zapis).with_suffix(".wav")
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "f32le", "-ar", str(sr), "-ac", "1", "-i", "pipe:0", str(wav)],
                       input=np.concatenate([x, np.zeros(int(a.cisza_po * sr), np.float32)]).tobytes(), check=True)
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "rgb24", "-video_size", f"{W}x{H}",
                        "-framerate", str(FPS), "-i", "pipe:0", "-i", str(wav), "-vf", "pad=ceil(iw/2)*2:ceil(ih/2)*2",
                        "-c:v", "libx264", "-pix_fmt", "yuv420p",
                        "-c:a", "aac", "-shortest", a.zapis], input=b"".join(zapis), check=True)
        wynik["zapis"] = a.zapis
    print(json.dumps(wynik, ensure_ascii=False))


def plan_str(zmiany, slowa):
    odwr = {v: k for k, v in MINY.items()}
    return [f"{odwr.get(m, f'?{m}?')}@{(slowa[min(n, len(slowa) - 1)] if slowa else 0):.2f}s" for n, m in zmiany]


if __name__ == "__main__":
    main()
