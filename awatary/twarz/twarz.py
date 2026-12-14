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
TAU_ZUCHWY = 0.05   # s; żuchwa dochodzi do celu w ~3 klatkach (95 % po 0,15 s), usta bez zwłoki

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
    for numer, plik in (cfg or {}).get("dodatkowe_klatki", {}).items():
        with Image.open(TU / plik) as obraz:
            klatka = np.asarray(obraz.convert("RGB"), dtype=np.float32)
        if klatka.shape != P[1].shape:
            raise ValueError(f"Klatka {plik} ma inny rozmiar niż pole 1")
        P[int(numer)] = klatka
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


def gesty_rozmowczyni(tekst, cfg):
    """Miny z tekstu DRUGIEJ twarzy w JEJ numeracji (jej emotki i słowne {mina}) → (liczba słów, [(nr słowa, mina)]).
    Słuchająca twarz czyta ten sam plik czytnika co mówiąca, więc wie, kiedy tamta puści oczko (reakcje, Neo 14.12)."""
    global MINY, EMOTKI, SLOWNE
    stare = MINY, EMOTKI, SLOWNE
    try:
        MINY, EMOTKI = cfg.get("miny", MINY), cfg.get("emotki", EMOTKI)
        SLOWNE = re.compile(r"\{(" + "|".join(re.escape(k) for k in MINY) + r")\}")
        mowa, zmiany = rozbierz_tekst(tekst)
    finally:
        MINY, EMOTKI, SLOWNE = stare
    return max(1, len(mowa.split())), zmiany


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
        self.nastepne_zerkniecie = None
        self.zerkniecie_w_ciszy_do = 0.0
        self.zerkniecie_w_ciszy_px = 0.0
        self.cfg = cfg or _postac_cfg
        c = self.cfg or {}
        self.powrot_do_spokoju_s = c.get("powrot_do_spokoju_s", {})
        self.gest_trwa_s = c.get("gest_trwa_s", {})
        self.unies_px = c.get("unies_px", {})   # gest z uniesieniem głowy (buziak): piksele w górę
        self.unies = 0.0
        self.gesty_w_ciszy = c.get("gesty_w_ciszy", [])
        self.oczy_w_ciszy = c.get("oczy_w_ciszy")
        self.pole_mrug = c.get("pole_mrug", 7)
        self.pole_eh = c.get("pole_eh", 8)
        self.pole_ah = c.get("pole_ah", 9)
        self.pole_zaduma = c.get("pole_zaduma", 4)
        self.przechyl_zaduma = c.get("przechyl_zaduma", 3.0)
        self.sluchanie_deg = float(c.get("sluchanie_przechyl", 0.0))   # gest „słucham Cię”: przechył w stronę mówiącej (Neo 11.12, live)
        self.sluchanie_do = -1.0
        # zerknięcie samymi oczami (Neo 11.12): mapa z oczy.py, tęczówki jadą o zerk px w poziomie, powieki stoją
        self.zerk, self.zerk_px = 0.0, float(c.get("zerkniecie_px", 4.0))
        # „Życie” (Neo 14.12 14:55/15:01): oczy rozglądają się jak u Cogleya, gesty w spoczynku, zaduma przy słuchaniu,
        # reakcje na gesty drugiej twarzy. Wszystko z pliku postaci, żeby każda miała swój rytm; bez klucza — nic.
        self.zycie = c.get("zycie") or None
        self.zerk_y = 0.0
        self._oko = (0.0, 0.0); self._oko_mikro = (0.0, 0.0)
        self._oko_nast = self._oko_mikro_nast = None
        self._zycie_mowi = False
        self._zycie_do = self._zycie_powrot = self._zycie_mina = None
        self._zycie_nast = {}
        self._reakcje = []
        self._t_klatki = 0.0
        self.spojrzenie_do = -1.0           # spojrzenie w spoczynku: ta sama poza co słuchanie (Neo 15:21)
        self._spojrzenie_znak = 1.0         # +1 na drugą, −1 w przeciwną stronę (Neo 15:27: „w drugą stronę też”)
        self.oczy_W = None
        # skręt głowy przy słuchaniu (Neo 11.12): pole przesunięć z ruchu punktów w filmie Dota (skret.py), głowa za oczami
        self.skret, self.skret_D, self._siatki = 0.0, {}, {}     # mapy: "lewo"/"prawo" — nos w lewo/prawo kadru
        for strona in ("lewo", "prawo"):
            try:
                Ds = np.load(TU / c.get("katalog_warstw", "warstwy") / f"skret_D_{strona}.npy")
            except (OSError, ValueError):
                continue                                # brak mapy — w tę stronę tylko przechył i oczy
            if Ds.shape != (*self.P[1].shape[:2], 2):
                print(f"[twarz] skret_D_{strona}.npy: rozmiar {Ds.shape} nie pasuje do pola 1 — pominięta", file=sys.stderr, flush=True)
                continue
            self.skret_D[strona] = np.nan_to_num(Ds.astype(np.float32))
            for q in range(21):                         # siatki przy starcie: bez skoków czasu klatki w trakcie gestu
                self._siatka_skretu(strona, q / 20)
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
        if self.oczy_w_ciszy:
            self._aktualizuj_wzrok_w_ciszy(t, mowi)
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

    def reaguj(self, mina_mowcy, t_gestu, mapa=None):
        """Druga twarz pokaże gest (w JEJ numeracji min) o t_gestu — może odpowiem swoją miną, chwilę po fakcie.
        mapa: inna tabela reakcji (gość bez twarzy, np. JSON — jego emotki czytam w MOJEJ numeracji)."""
        z = self.zycie or {}
        moja = (mapa if mapa is not None else z.get("reakcje", {})).get(str(mina_mowcy))
        if moja is None or moja not in self.P or random.random() > z.get("reakcje_szansa", 0.66):
            return None
        t0 = t_gestu + random.uniform(*z.get("reakcje_opozn_s", [0.3, 0.6]))
        self._reakcje.append((t0, moja, random.uniform(*z.get("reakcje_trwa_s", [1.5, 2.5]))))
        return t0, moja

    def _zacznij_zycie(self, mina, t, trwa):
        if mina not in self.P:
            return
        self._zycie_powrot, self._zycie_mina, self._zycie_do = self.mina, mina, t + trwa
        self.zmien(mina, t)

    def aktualizuj_zycie(self, t, mowi):
        """Gesty „życia”: w spoczynku czasem zaduma/półuśmiech i rzadko oczko/języczek, przy słuchaniu chwila zadumy,
        reakcje na gesty drugiej. Nigdy przy własnej mowie; nie nadpisuje świeżej miny z wiadomości."""
        z = self.zycie
        if not z:
            return
        self._t_klatki = t
        self._zycie_mowi = mowi
        if mowi:                                       # mówię: gest życia ustępuje mowie (Lira 14:56)
            if self._zycie_do is not None and self.mina == self._zycie_mina:
                self.zmien(self._zycie_powrot or 1, t)
            self._zycie_do = None
            self.spojrzenie_do = -1.0
            self._zycie_nast.clear(); self._reakcje.clear()
            return
        if self._zycie_do is not None:                 # trwa gest życia
            if self.mina != self._zycie_mina:          # coś go przejęło (mina z wiadomości, powrót gestu)
                self._zycie_do = None
            elif t >= self._zycie_do:
                self.zmien(self._zycie_powrot or 1, t)
                self._zycie_do = None
            return
        while self._reakcje and self._reakcje[0][0] <= t:
            t0, mina, trwa = self._reakcje.pop(0)
            if t - t0 < 1.0 and self.mina in z.get("z_min", [1, 2]):
                self._zacznij_zycie(mina, t, trwa)
                return
        if self.mina not in z.get("z_min", [1, 2]) or t - self.t_zmiany < 2.0:
            self._zycie_nast.clear()
            return
        # zakładka 1,5 s: czytnik dzieli wpis na kawałki, a przerwa między nimi nie może zerować licznika myślenia
        slucham = t < self.sluchanie_do + 1.5
        tory = [("sluchanie", z.get("sluchanie"))] if slucham else [("spoczynek", z.get("spoczynek")), ("rzadkie", z.get("rzadkie")),
                                                                     ("spojrzenie", z.get("spojrzenie"))]
        for nazwa in list(self._zycie_nast):
            if nazwa not in dict(tory):
                del self._zycie_nast[nazwa]               # zmiana trybu: losuj od nowa
        for nazwa, tor in tory:
            if not tor:
                continue
            nast = self._zycie_nast.get(nazwa)
            if nast is None:
                self._zycie_nast[nazwa] = t + random.uniform(*tor["co_s"])
            elif t >= nast:
                self._zycie_nast[nazwa] = None
                if nazwa == "spojrzenie":                 # bez zmiany miny: sama poza „patrzę na Ciebie”
                    if t >= self.spojrzenie_do:
                        self.spojrzenie_do = t + random.uniform(*tor["trwa_s"])
                        self._spojrzenie_znak = 1.0 if random.random() < tor.get("na_nia", 0.5) else -1.0
                    continue
                mina = random.choice(tor["miny"])
                trwa = self.gest_trwa_s.get(str(mina)) or random.uniform(*tor.get("trwa_s", [1.5, 3.0]))
                self._zacznij_zycie(mina, t, trwa)
                return

    def _aktualizuj_wzrok_w_ciszy(self, t, mowi):
        if self.zycie and self.zycie.get("oczy"):       # oczy prowadzi „życie” (zycie.oczy) — bez dwóch kierowców
            return
        if mowi or t < self.sluchanie_do or self.mina != 1 or t - self.t_zmiany < 0.35:
            self.nastepne_zerkniecie = None
            self.zerkniecie_w_ciszy_do = 0.0
            return
        if self.nastepne_zerkniecie is None:
            self.nastepne_zerkniecie = t + random.uniform(*self.oczy_w_ciszy["odstep_s"])
        elif t >= self.nastepne_zerkniecie:
            self.zerkniecie_w_ciszy_px = random.choice((-1, 1)) * random.uniform(*self.oczy_w_ciszy["ruch_px"])
            self.zerkniecie_w_ciszy_do = t + random.uniform(*self.oczy_w_ciszy["trwanie_s"])
            self.nastepne_zerkniecie = self.zerkniecie_w_ciszy_do + random.uniform(*self.oczy_w_ciszy["odstep_s"])

    def mrugnij(self, t):
        self.t_mrug = t

    def slucham(self, t, ile_s):
        """Mówi druga twarz: przez ile_s głowa lekko przechyla się w jej stronę, potem miękko wraca."""
        self.sluchanie_do = t + ile_s

    def _cel_przechylu(self, t):
        if self.mina == self.pole_zaduma:
            return self.przechyl_zaduma
        return self._kat() if self._patrzy_na_nia(t) else 0.0

    def _kat(self):
        """Kąt pozy patrzenia: przy słuchaniu zawsze w stronę mówiącej, przy spojrzeniu w spoczynku czasem w przeciwną."""
        return self.sluchanie_deg * (self._spojrzenie_znak if self._t_klatki >= self.sluchanie_do else 1.0)

    def _patrzy_na_nia(self, t):
        """Głowa, oczy i przechył w stronę drugiej: przy słuchaniu albo przy spojrzeniu w spoczynku."""
        return t < self.sluchanie_do or t < self.spojrzenie_do

    def _cel_oczu(self, t):
        """(x, y) w px. Słuchanie: w stronę rozmówczyni (jak dotąd). Życie: duże skoki co kilka sekund w losowe miejsce,
        czasem na drugą twarz, mikro-drgnięcia co ~1 s (Cogley: autonomy.py), przy mówieniu wzrok wraca do widza."""
        x = self._cel_zerkniecia(t)
        z = (self.zycie or {}).get("oczy")
        if not z or self.oczy_W is None:
            return x, 0.0
        if self._oko_nast is None or t >= self._oko_nast or t < self._oko_nast - 30:
            stary = self._oko
            if self._zycie_mowi or t < self.sluchanie_do:
                self._oko = (random.uniform(-0.25, 0.25) * z["x_px"], random.uniform(-0.3, 0.3) * z["y_px"])
            elif random.random() < z.get("na_rozmowczynie", 0.3):
                strona = 1.0 if self.sluchanie_deg > 0 else -1.0
                self._oko = (-strona * self.zerk_px, random.uniform(-0.3, 0.3) * z["y_px"])
            else:
                self._oko = (random.uniform(-1, 1) * z["x_px"], random.uniform(-1, 1) * z["y_px"])
            if self._oko_nast is not None and abs(self._oko[0] - stary[0]) > 0.6 * z["x_px"] \
                    and random.random() < z.get("mrug_przy_skoku", 0.4) and t - self.t_mrug > 1.0:
                self.t_mrug = t                          # duży skok oczu → mrugnięcie (jak u Cogleya)
            self._oko_nast = t + random.uniform(*z["co_s"])
        if self._oko_mikro_nast is None or t >= self._oko_mikro_nast or t < self._oko_mikro_nast - 30:
            m = z.get("mikro_px", 0.3)
            self._oko_mikro = (random.uniform(-m, m), random.uniform(-m, m) * 0.5)
            self._oko_mikro_nast = t + random.uniform(*z.get("mikro_co_s", [0.6, 1.6]))
        if self._patrzy_na_nia(t) and self._kat() != 0:
            return x + self._oko[0] + self._oko_mikro[0], self._oko[1] + self._oko_mikro[1]
        return self._oko[0] + self._oko_mikro[0], self._oko[1] + self._oko_mikro[1]

    def _cel_zerkniecia(self, t):
        if self.oczy_W is None:
            return 0.0
        if self._patrzy_na_nia(t) and self._kat():
            return -self.zerk_px if self._kat() > 0 else self.zerk_px
        if self.mina == 1 and t < self.zerkniecie_w_ciszy_do:
            return self.zerkniecie_w_ciszy_px
        return 0.0

    def _zerknij(self, img):
        """Przesuwa piksele oczu o zerk·W w poziomie (interpolacja liniowa) w prostokącie wokół oczu."""
        r0, r1, c0, c1 = self.oczy_box
        sub = img[r0:r1, c0:c1]
        h, w = sub.shape[:2]
        zx = np.arange(w, dtype=np.float32)[None, :] - self.zerk * self.oczy_Wc
        x0 = np.clip(np.floor(zx).astype(np.int32), 0, w - 2)
        f = np.clip(zx - x0, 0, 1)[..., None]
        if abs(self.zerk_y) <= 0.05:
            rows = np.arange(h)[:, None]
            img[r0:r1, c0:c1] = sub[rows, x0] * (1 - f) + sub[rows, x0 + 1] * f
            return img
        zy = np.arange(h, dtype=np.float32)[:, None] - self.zerk_y * self.oczy_Wc   # oczy w pionie (życie, 14.12)
        y0 = np.clip(np.floor(zy).astype(np.int32), 0, h - 2)
        g = np.clip(zy - y0, 0, 1)[..., None]
        gora = sub[y0, x0] * (1 - f) + sub[y0, x0 + 1] * f
        dol = sub[y0 + 1, x0] * (1 - f) + sub[y0 + 1, x0 + 1] * f
        img[r0:r1, c0:c1] = gora * (1 - g) + dol * g
        return img

    def _strona_skretu(self):
        """Ta sama strona co spojrzenie: przechył + (rozmówczyni po lewej) → nos w lewo (Lira, przegląd 11.12)."""
        return "lewo" if self._kat() > 0 else "prawo"

    def _cel_skretu(self, t):
        return 1.0 if self._strona_skretu() in self.skret_D and self._patrzy_na_nia(t) else 0.0

    def _siatka_skretu(self, strona, u):
        """Siatka PIL.MESH dla skrętu u (0..1), kwantowana co 0,05 i trzymana w pamięci: komórki 12 px,
        rogi źródła = rogi celu − u·D. Wyginanie robi PIL w C (numpy na całym kadrze brało 32 ms)."""
        q = round(u * 20) / 20
        if (strona, q) not in self._siatki:
            D = self.skret_D[strona]
            h, w = D.shape[:2]
            kr = 12
            xs = list(range(0, w, kr)) + [w]
            ys = list(range(0, h, kr)) + [h]
            src = lambda x, y: (x - q * float(D[min(y, h - 1), min(x, w - 1), 0]), y - q * float(D[min(y, h - 1), min(x, w - 1), 1]))
            mesh = []
            for y0, y1 in zip(ys[:-1], ys[1:]):
                for x0, x1 in zip(xs[:-1], xs[1:]):
                    mesh.append(((x0, y0, x1, y1), (*src(x0, y0), *src(x0, y1), *src(x1, y1), *src(x1, y0))))
            self._siatki[(strona, q)] = mesh
        return self._siatki[(strona, q)]

    def spokojna(self, t):
        """Nic się nie rusza (po przejściu, po mrugnięciu, przechył osiadł) — klatka taka jak poprzednia."""
        cel = self._cel_przechylu(t)
        cel_u = float(self.unies_px.get(str(self.mina), 0))
        ox, oy = self._cel_oczu(t)
        if abs(ox - self.zerk) > 0.05 or abs(oy - self.zerk_y) > 0.05 or abs(self._cel_skretu(t) - self.skret) > 0.01:
            return False
        if getattr(self, "_zuchwa_px", 0.0) > 0.05:     # broda jeszcze wraca po mowie — pulpit nie może zamrozić klatki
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
            # Chroń kąciki wszystkich pól uśmiechu także przy przejściu między minami.
            kaciki = c.get("usmiech_kaciki_ust", [])
            if kaciki:
                dystans = np.minimum.reduce([np.hypot(xx - x, yy - y) for x, y in kaciki])
                od_krawedzi = np.maximum(dystans - 3.0, 0.0)
                m_sm *= -np.expm1(-0.5 * (od_krawedzi / 7.0) ** 2)
            self.Mc_usmiech_usta = m_sm[self.Y, self.X][..., None]

    def _przygotuj_ruch_policzkow(self):
        # Wspólne pole kącika i dolnego policzka, w układzie współrzędnych klatki.
        punkty = (self.cfg or {}).get("proba_ruchu_policzkow", {})
        self.pola_policzkow = {}
        if not punkty:
            return
        kotwice = np.array(list(punkty.values()), dtype=np.float32)
        h, w = self.Pc[1].shape[:2]
        start = np.array([self.X.start, self.Y.start])
        x0, y0 = np.maximum(0, np.floor(kotwice.min(axis=(0, 1, 2)) - [28, 33]) - start).astype(int)
        x1, y1 = np.minimum([w, h], np.ceil(kotwice.max(axis=(0, 1, 2)) + [28, 33]) - start).astype(int)
        y, x = np.mgrid[y0:y1, x0:x1].astype(np.float32)
        self.okno_policzkow = np.s_[y0:y1, x0:x1]
        self.siatka_policzkow = x, y
        for numer, pary in punkty.items():
            pole = np.zeros((*x.shape, 2), dtype=np.float32)
            for znacznik, para in zip((1, -1), pary):
                cx, cy = np.mean(para, axis=0) - start
                odleglosc = ((x - cx) / 28) ** 2 + ((y - cy) / 33) ** 2
                waga = np.clip(1 - odleglosc, 0, 1)
                waga *= waga * (3 - 2 * waga)
                pole[..., 0] += znacznik * 3.0 * waga
                pole[..., 1] += 5.0 * waga
            self.pola_policzkow[int(numer)] = pole
        self.bez_ruchu_policzkow = np.zeros_like(pole)

    def _przygotuj_zuchwe(self):
        """Podbródek jedzie w dół razem z otwarciem ust (Neo 14.12: „żuchwa ma delikatnie poruszać się z ustami”).
        Na planszy ust żuchwa jest już opuszczona (MediaPipe 152: eh +9,4 px, ah +16 px), ale maska ust kończy się
        nad brodą — bez tego pola usta się otwierają, a broda stoi. Pole: zero przy górnej wardze, pełne na brodzie,
        wygasa w szyi przed dolną krawędzią owalu, żeby kołnierz i szyja zostały na miejscu."""
        z = (self.cfg or {}).get("podbrodek")
        self.pole_zuchwy = None
        if not z:
            return
        h, w = self.Pc[1].shape[:2]
        sx, sy = self.X.start, self.Y.start
        cx, cy, ug = z["x"] - sx, z["y"] - sy, z["usta_y"] - sy
        dol = min(cy + z["dol"], h - 3)              # wygaszenie kończy się przed krawędzią wycinka
        y0, y1 = max(0, int(ug)), int(np.ceil(dol)) + 1
        x0, x1 = max(0, int(cx - z["rx"])), min(w, int(cx + z["rx"]) + 1)
        y, x = np.mgrid[y0:y1, x0:x1].astype(np.float32)
        gora = np.clip((y - ug) / (cy - ug), 0, 1)
        spod = np.clip((dol - y) / (dol - cy), 0, 1)
        pion = np.where(y <= cy, gora * gora * (3 - 2 * gora), spod * spod * (3 - 2 * spod))
        poz = np.clip(1 - ((x - cx) / z["rx"]) ** 2, 0, 1)
        self.pole_zuchwy = (pion * poz * poz).astype(np.float32)
        self.okno_zuchwy = np.s_[y0:y1, x0:x1]
        self.siatka_zuchwy = x, y
        self.zuchwa_px = (z["px_eh"] * z["skala"], z["px_ah"] * z["skala"])
        self._zuchwa_px, self._zuchwa_t = 0.0, None

    def _przygotuj_smiech_mowy(self):
        """Śmiech przy mowie (Neo 14.12 14:26): usta mają się w trakcie mowy bardziej domykać — z gotowego przejścia
        uśmiech ↔ śmiech, bo pola niosą wszystkie zarysy (dołki przy ustach, policzki, broda). Głośna sylaba → śmiech,
        dolina między sylabami → uśmiech; oczy zostają ze śmiechu (maska tylko dolnej części twarzy)."""
        c = self.cfg or {}
        z = c.get("mowa_przejsciem") or c.get("smiech_mowa")   # 14.12: śmiech, potem zdziwienie (Neo 14:41)
        self.smiech_mowy = None
        self._smiech_otw, self._smiech_t = 1.0, None
        if not z:
            return
        y = np.arange(self.Y.start, self.Y.stop, dtype=np.float32)
        r = np.clip((y - z["maska_od_y"]) / (z["maska_do_y"] - z["maska_od_y"]), 0, 1)
        pion = (r * r * (3 - 2 * r))[:, None, None]
        # para: mina → pole „domknięte” (śmiech 13 → uśmiech 3, zdziwienie 5 → spokój 1); stary zapis: pola + zamkniete
        pary = {int(p): v for p, v in z["pary"].items()} if "pary" in z else {p: z["zamkniete"] for p in z["pola"]}
        szerzej = {int(p): v for p, v in z.get("szerzej", {}).items()}
        self.smiech_mowy = {"pola": set(pary), "pary": pary, "szerzej": szerzej,
                            "maska": (self.Mc["twarz"] * pion).astype(np.float32)}

    def _przesun_zuchwe(self, img, cel_px, t):
        """Przesunięcie w dół o px, z bezwładnością: dojście do celu ze stałą czasu TAU_ZUCHWY (Lira 14.12: po pauzie broda
        skakała o 4,3 px w jednej klatce). Próbkowanie dwuliniowe w pionie jak w policzkach."""
        dt = None if self._zuchwa_t is None else t - self._zuchwa_t
        self._zuchwa_t = t
        if dt is None or dt < 0 or dt > 0.5:            # pierwsza klatka albo skok zegara: bez rozpędu
            self._zuchwa_px = cel_px
        else:
            self._zuchwa_px += (cel_px - self._zuchwa_px) * (1 - np.exp(-dt / TAU_ZUCHWY))
        px = self._zuchwa_px
        if px < 0.05:
            return
        x, y = self.siatka_zuchwy
        sy = np.clip(y - px * self.pole_zuchwy, 0, img.shape[0] - 1)
        y0 = sy.astype(np.intp)
        y1 = np.minimum(y0 + 1, img.shape[0] - 1)
        dy = (sy - y0)[..., None]
        xi = x.astype(np.intp)
        img[self.okno_zuchwy] = img[y0, xi] * (1 - dy) + img[y1, xi] * dy

    def _przesun_policzki(self, img, sila, przejscie):
        teraz = self.pola_policzkow.get(self.mina, self.bez_ruchu_policzkow)
        przed = self.pola_policzkow.get(self.poprzednia, self.bez_ruchu_policzkow)
        pole = teraz if przejscie == 1 else przed * (1 - przejscie) + teraz * przejscie
        x, y = self.siatka_policzkow
        sx = np.clip(x - sila * pole[..., 0], 0, img.shape[1] - 1)
        sy = np.clip(y - sila * pole[..., 1], 0, img.shape[0] - 1)
        x0, y0 = sx.astype(np.intp), sy.astype(np.intp)
        x1 = np.minimum(x0 + 1, img.shape[1] - 1)
        y1 = np.minimum(y0 + 1, img.shape[0] - 1)
        dx, dy = (sx - x0)[..., None], (sy - y0)[..., None]
        gora = img[y0, x0] * (1 - dx) + img[y0, x1] * dx
        dol = img[y1, x0] * (1 - dx) + img[y1, x1] * dx
        img[self.okno_policzkow] = gora * (1 - dy) + dol * dy

    def klatka(self, t, glosnosc):
        self._t_klatki = t
        if not hasattr(self, "baza"):
            self._przytnij()
            self._przygotuj_ruch_policzkow()
            self._przygotuj_zuchwe()
            self._przygotuj_smiech_mowy()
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
        cel_zuchwy = 0.0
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
            sm = self.smiech_mowy
            w_sm = 0.0
            if sm:
                w_sm = min(1.0, (k if self.mina in sm["pola"] else 0.0) + ((1 - k) if self.poprzednia in sm["pola"] else 0.0))
                alfa = alfa * (1 - w_sm)                 # w śmiechu nie wklejamy eh/ah — były na nim za wąskie
            img = img * (1 - alfa) + usta * alfa
            if w_sm > 0.001:
                # otwarcie z głośności, z bezwładnością jak żuchwa; cisza w środku zdania → uśmiech
                cel_otw = gladko((a - 0.15) / 0.6)
                dt = None if self._smiech_t is None else t - self._smiech_t
                self._smiech_t = t
                if dt is None or dt < 0 or dt > 0.5:
                    self._smiech_otw = cel_otw
                else:
                    self._smiech_otw += (cel_otw - self._smiech_otw) * (1 - np.exp(-dt / TAU_ZUCHWY))
                o = self._smiech_otw
                pole_sm = self.mina if self.mina in sm["pola"] else self.poprzednia
                dol = P[sm["pary"][pole_sm]] * (1 - o) + P[pole_sm] * o
                sz = sm["szerzej"].get(pole_sm)
                if sz:
                    # Neo 14.12: na najgłośniejszych sylabach zdziwienie otwiera się szerzej, w stronę „ah”
                    ws = gladko((o - sz["od"]) / (1 - sz["od"])) * sz["waga"]
                    if ws > 0.001:
                        dol = dol * (1 - ws) + P[sz["pole"]] * ws
                m = sm["maska"] * (w_sm * gladko((a - 0.08) / 0.15))
                img = img * (1 - m) + dol * m
            if self.pole_zuchwy is not None:
                # Żuchwa idzie za ustami: to samo otwarcie (po redukcji uśmiechu), to samo wejście co maska ust.
                # Gesty ustami (języczek, buziak) trzymają usta z pola gestu, więc i brodę zostawiamy.
                w_bez_z = (min(1.0, w_bez) if pb else 0.0)
                eh_px, ah_px = self.zuchwa_px
                cel_zuchwy = (eh_px * (1 - otw) + ah_px * otw) * gladko((a - 0.08) / 0.15) * (1 - w_bez_z)
                cel_zuchwy *= 1 - w_sm                       # w śmiechu brodę niesie przejście pól, nie przesunięcie
            if self.pola_policzkow and (self.mina in self.pola_policzkow or self.poprzednia in self.pola_policzkow):
                # Nawet półuśmiech reaguje na obwiednię mowy, niezależnie od maski wnętrza ust.
                self._przesun_policzki(img, gladko((a - 0.08) / 0.67), k_eff)
        if getattr(self, "pole_zuchwy", None) is not None:
            self._przesun_zuchwe(img, cel_zuchwy, t)
        cel = self._cel_przechylu(t)   # zaduma albo słuchanie: lekki przechył
        self.przechyl += (cel - self.przechyl) * 0.06
        ox, oy = self._cel_oczu(t)
        self.zerk += (ox - self.zerk) * 0.3      # oczy szybciej niż głowa (0,06): najpierw wzrok
        self.zerk_y += (oy - self.zerk_y) * 0.3
        if self.oczy_W is not None and (abs(self.zerk) > 0.05 or abs(self.zerk_y) > 0.05):
            img = self._zerknij(img)
        kadr = self.baza.copy()
        kadr[self.Y, self.X, :3] = img.clip(0, 255).astype(np.uint8)
        self.skret += (self._cel_skretu(t) - self.skret) * 0.06          # głowa wolniej niż oczy (0,3): idzie za wzrokiem
        out = Image.fromarray(kadr, "RGBA" if self.alfa is not None else "RGB")
        if self.skret > 0.025:
            strona = self._skret_strona if self._cel_skretu(t) == 0 and hasattr(self, "_skret_strona") else self._strona_skretu()
            if strona in self.skret_D:
                self._skret_strona = strona            # powrót do przodu tą samą mapą, którą głowa się skręciła
                out = out.transform(out.size, Image.MESH, self._siatka_skretu(strona, self.skret), resample=Image.BILINEAR)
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
