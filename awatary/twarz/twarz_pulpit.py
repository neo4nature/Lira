#!/usr/bin/python3
"""Twarz na pulpicie: sama głowa z ramionami na przezroczystym tle, bez okna (jak Harley z postac-3d).

    /usr/bin/python3 twarz_pulpit.py [--pozycja X,Y] ["pierwsze zdanie 🙂"]
    /usr/bin/python3 twarz_pulpit.py --postac lira --pozycja 520,0
    /usr/bin/python3 twarz_pulpit.py --powiedz "kolejne zdanie 🤔"     # dorzuca do kolejki działającej twarzy

  przeciągnij myszką — przesuwa · dwuklik — zamyka · kółko myszy — większa / mniejsza

Między zdaniami mruga co 3–6 s. Zdanie: głos i plan przygotowuje twarz.py w venv (edge-tts, czas słów),
tu gra paplay i składają się klatki (te same warstwy i ta sama klasa Twarz co w okienku ffplay).
Dwa głosy nigdy naraz: ta sama blokada /tmp/lira_tts.lock co voice/tts.py i czytnik stołu.
"""
import argparse, json, os, random, subprocess, sys, tempfile, threading, time
from pathlib import Path

os.environ.setdefault("GDK_BACKEND", "x11")  # zawsze-na-wierzchu i pozycja działają tylko przez X11 (jak harley_pulpit)

import cairo  # noqa: E402
import gi  # noqa: E402
import numpy as np  # noqa: E402

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, GLib, Gtk  # noqa: E402

TU = Path(__file__).resolve().parent
sys.path.insert(0, str(TU))
import twarz as T  # noqa: E402

VENV_PY = os.getenv("TWARZ_PYTHON", sys.executable)
BLOKADA = Path(os.getenv("LIRA_TTS_LOCKFILE", "/tmp/lira_tts.lock"))
BUFOR_MS = 40
TERAZ = Path(os.getenv("LIRA_TTS_TERAZ", "/tmp/lira_tts_teraz.json"))      # ogłoszenie z voice/tts.py
# shortcut: stałe opóźnienie paplay czytnika (start procesu + bufor) — zgadnięte, nie zmierzone; zmierzyć na nagraniu
# ekranu przy odbiorze i wpisać tu albo w SORYEL_TWARZ_OPOZN_S
OPOZN_CZYTNIKA = float(os.getenv("SORYEL_TWARZ_OPOZN_S", "0.12"))


def zajmij_glos(maks_s=60):
    """Ten sam protokół co voice/tts.py: czekaj, aż inny głos skończy (blokada świeża < 60 s), potem weź ją."""
    for _ in range(int(maks_s / 0.2)):
        try:
            if time.time() - BLOKADA.stat().st_mtime > 60:
                BLOKADA.unlink(missing_ok=True)
                break
        except FileNotFoundError:
            break
        time.sleep(0.2)
    BLOKADA.write_text(str(os.getpid()), encoding="utf-8")


def oddaj_glos():
    try:
        if BLOKADA.read_text(encoding="utf-8").strip() == str(os.getpid()):
            BLOKADA.unlink()
    except OSError:
        pass


class Pulpit(Gtk.Window):
    def __init__(self, pozycja, kto="Soryel", postac_cfg=None, gesty_w_ciszy=False):
        super().__init__(type=Gtk.WindowType.TOPLEVEL)
        self.postac_cfg = postac_cfg
        self.gesty_w_ciszy = gesty_w_ciszy
        if postac_cfg:
            T.ustaw_postac(postac_cfg)
        P, M, (self.W, self.H) = T.wczytaj()
        self.twarz = T.Twarz(P, M, T.wytnij_tlo(P, M["twarz"]), cfg=postac_cfg)
        self.set_decorated(False)
        self.set_app_paintable(True)
        self.set_keep_above(True)
        self.set_skip_taskbar_hint(True)
        tytul = postac_cfg.get("nazwa", "Twarz") if postac_cfg else kto
        self.set_title(tytul)
        wiz = self.get_screen().get_rgba_visual()
        if wiz is not None:
            self.set_visual(wiz)
        # Miejsce i skala okna przeżywają restart: --pozycja > zapamiętane > pozycja_okna z configu.
        self.plik_okna = Path.home() / ".cache" / f"twarz_{kto.lower()}" / "okno.json"
        zapis = {}
        try:
            zapis = json.loads(self.plik_okna.read_text())
        except Exception:
            pass
        self.skala = min(3.0, max(0.4, float(zapis.get("skala", 1.0))))
        self.set_default_size(int(self.W * self.skala), int(self.H * self.skala))
        if pozycja:
            self.move(*pozycja)
        elif "x" in zapis and "y" in zapis:
            self.move(int(zapis["x"]), int(zapis["y"]))
        elif postac_cfg and postac_cfg.get("pozycja_okna"):
            self.move(*postac_cfg["pozycja_okna"])
        self._zapis_okna_id = None
        self.connect("configure-event", self._po_ruchu)
        self.add_events(Gdk.EventMask.BUTTON_PRESS_MASK | Gdk.EventMask.SCROLL_MASK)
        self.connect("draw", self.rysuj)
        self.connect("button-press-event", self.klik)
        self.connect("scroll-event", self.kolko)
        self.connect("destroy", self.koniec)
        self.t_start = time.monotonic()
        self.mowa = None            # (t0, plan, gracz, katalog) podczas zdania
        self.nastepne_mrug = 2.0
        self.przygotowuje = False
        self.obraz = None
        self._ostatnio_spokojna = False
        # Kolejka: z configu lub domyślna
        if postac_cfg and postac_cfg.get("kolejka"):
            self.kolejka = Path(os.path.expanduser(postac_cfg["kolejka"]))
        else:
            self.kolejka = Path(os.environ.get("SORYEL_TWARZ_KOLEJKA", Path.home() / ".cache/soryel_twarz/kolejka"))
        self.kolejka.mkdir(parents=True, exist_ok=True)
        GLib.timeout_add(1000 // T.FPS, self.tik)
        GLib.timeout_add(500, self.sprawdz_kolejke)
        self.kto, self.ostatnie_teraz = kto, time.time()
        self.rozmowczyni = (postac_cfg or {}).get("rozmowczyni", "Lira" if kto == "Soryel" else "Soryel")
        self.kat_sluchania = self.twarz.sluchanie_deg
        GLib.timeout_add(50, self.sprawdz_teraz)
        # Nazwa postaci do --postac w subprocess
        self.postac_nazwa = postac_cfg.get("_nazwa_pliku", "soryel") if postac_cfg else "soryel"

    # ------------------------------------------------------------------ mowa
    def sprawdz_kolejke(self):
        if self.mowa is None and not self.przygotowuje:
            pliki = sorted(self.kolejka.glob("*.txt"))
            if pliki:
                tekst = pliki[0].read_text(encoding="utf-8").strip()
                pliki[0].unlink()
                if tekst:
                    self.przygotowuje = True
                    threading.Thread(target=self._przygotuj, args=(tekst,), daemon=True).start()
        return True

    def _przygotuj(self, tekst):
        kat = Path(tempfile.mkdtemp(prefix="twarz_zdanie_"))
        r = subprocess.run([VENV_PY, str(TU / "twarz.py"), "--postac", self.postac_nazwa,
                            "--przygotuj", str(kat), tekst],
                           capture_output=True, text=True, timeout=120)
        if r.returncode != 0:
            print(f"[twarz_pulpit] przygotowanie nie wyszło: {r.stderr[-300:]}", file=sys.stderr)
            GLib.idle_add(self._koniec_przygotowania)
            return
        plan = json.loads((kat / "plan.json").read_text(encoding="utf-8"))
        zajmij_glos()
        GLib.idle_add(self._mow, plan, kat)

    def _koniec_przygotowania(self):
        self.przygotowuje = False
        return False

    def _mow(self, plan, kat):
        gracz = subprocess.Popen(["paplay", f"--latency-msec={BUFOR_MS}", str(kat / "glos.wav")])
        self.mowa = (time.monotonic() + BUFOR_MS / 1000, plan, gracz, kat)
        self.przygotowuje = False
        return False

    def _strona_rozmowczyni(self):
        """+1 gdy okno rozmówczyni stoi na lewo ode mnie, −1 gdy na prawo (z zapisanych pozycji okien)."""
        try:
            moje = json.loads(self.plik_okna.read_text())
            jej = json.loads((self.plik_okna.parent.parent / f"twarz_{self.rozmowczyni.lower()}" / "okno.json").read_text())
            srodek = lambda z: z["x"] + z.get("szer", 477 * z.get("skala", 1.0)) / 2   # środek okna, nie lewa krawędź (Lira: okna różnej wielkości)
            if jej["x"] != moje["x"] and srodek(jej) != srodek(moje):   # równe x (XWayland: dwa zera) = położenie nieznane
                return 1.0 if srodek(jej) < srodek(moje) else -1.0
            # shortcut: XWayland pod GNOME podaje obu oknom x=0 (pomiar xwininfo 11.12) — wtedy kierunek z ustawień postaci;
            # ulepszyć, gdy znajdziemy wiarygodne położenie okna (np. z klatki OBS)
        except (OSError, ValueError, KeyError):
            pass
        return 1.0 if self.kat_sluchania >= 0 else -1.0

    def _slucham(self, d):
        """Przechył w stronę mówiącej na czas jej wpisu; strona z położenia okien, kąt z ustawień postaci."""
        try:
            import wave
            with wave.open(d["plik"], "rb") as w:
                ile = w.getnframes() / w.getframerate()
            start_t = float(d["start"]) - time.time() + time.monotonic() - self.t_start
            kat = abs(self.kat_sluchania) * self._strona_rozmowczyni()
            self.twarz.sluchanie_deg = kat
            self.twarz.slucham(start_t + OPOZN_CZYTNIKA, ile)
            if self.twarz.zycie and self.twarz.zycie.get("reakcje"):
                try:
                    if getattr(self, "_cfg_rozmowczyni", None) is None:
                        self._cfg_rozmowczyni = T.wczytaj_postac(self.rozmowczyni.lower())
                    n_slow, gesty = T.gesty_rozmowczyni(d.get("tekst") or "", self._cfg_rozmowczyni)
                    for n, mina in gesty:
                        r = self.twarz.reaguj(mina, start_t + OPOZN_CZYTNIKA + n / n_slow * ile)
                        if r:
                            print(f"[twarz_pulpit] reakcja na {self.rozmowczyni}: jej mina {mina} → moja {r[1]} za "
                                  f"{r[0] - (time.monotonic() - self.t_start):.1f} s", file=sys.stderr, flush=True)
                except Exception as exc:
                    print(f"[twarz_pulpit] reakcje: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
            print(f"[twarz_pulpit] słucham {d.get('mowca')}: {ile:.1f} s, przechył {kat:+.0f}°", file=sys.stderr, flush=True)
        except Exception as exc:
            print(f"[twarz_pulpit] słuchanie: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)

    def _reaguj_na_goscia(self, d):
        """Gość bez twarzy (JSON, Neo 14.12 15:43): jego emotki z pliku czytnika, w MOJEJ numeracji min, i moja reakcja
        z tabeli zycie.reakcje_goscie[gość] — przy właściwym fragmencie głosu (proporcjonalnie do słów, jak u mówiącej)."""
        mapa = ((self.twarz.zycie or {}).get("reakcje_goscie") or {}).get(d.get("mowca") or "")
        if not mapa:
            return
        try:
            import wave
            with wave.open(d["plik"], "rb") as w:
                ile = w.getnframes() / w.getframerate()
            start_t = float(d["start"]) - time.time() + time.monotonic() - self.t_start + OPOZN_CZYTNIKA
            n_slow, gesty = T.gesty_rozmowczyni(d.get("tekst") or "", self.postac_cfg or {})
            for n, mina in gesty:
                r = self.twarz.reaguj(mina, start_t + n / n_slow * ile, mapa=mapa)
                if r:
                    print(f"[twarz_pulpit] reakcja na {d.get('mowca')}: mina {mina} → moja {r[1]} za "
                          f"{r[0] - (time.monotonic() - self.t_start):.1f} s", file=sys.stderr, flush=True)
        except Exception as exc:
            print(f"[twarz_pulpit] reakcje na gościa: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)

    def sprawdz_teraz(self):
        """Czytnik stołu właśnie gra wpis: jeśli autorką jestem ja, ruszam ustami z TEGO pliku (nic nie syntezuję)."""
        try:
            d = json.loads(TERAZ.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return True
        if float(d.get("start", 0)) <= self.ostatnie_teraz:
            return True
        self.ostatnie_teraz = float(d["start"])
        if d.get("mowca") != self.kto:
            if d.get("mowca") == self.rozmowczyni:   # słucham tylko drugiej twarzy, nie Xiana ani Ekosystemu (Lira, przegląd 11.12)
                self._slucham(d)
            else:
                self.twarz.sluchanie_do = -1.0
                self._reaguj_na_goscia(d)
            print(f"[twarz_pulpit] {time.strftime('%H:%M:%S')} czytnik: mówi {d.get('mowca') or '?'} — {self.kto} milczy",
                  file=sys.stderr, flush=True)
            return True                       # mówi ktoś inny — ta twarz milczy
        try:
            import wave
            with wave.open(d["plik"], "rb") as w:
                sr, n, kan, szer = w.getframerate(), w.getnframes(), w.getnchannels(), w.getsampwidth()
                x = np.frombuffer(w.readframes(n), np.int16 if szer == 2 else np.int8).astype(np.float32)
            x = (x.reshape(-1, kan).mean(1) if kan > 1 else x) / (32768.0 if szer == 2 else 128.0)
        except Exception as exc:
            print(f"[twarz_pulpit] nie przeczytałam {d.get('plik')}: {type(exc).__name__}", file=sys.stderr)
            return True
        self.twarz.sluchanie_do = -1.0          # mówię sama: przechył słuchania gaśnie od razu (Lira, przegląd 11.12)
        _mowa, zmiany = T.rozbierz_tekst(d.get("tekst") or "")
        czas = len(x) / sr
        n_slow = max(1, len(_mowa.split()))
        plan = {"czas_s": czas, "glosnosc": [float(v) for v in T.obwiednia(x, sr)],
                "zmiany": sorted([n / n_slow * czas, m] for n, m in zmiany)}   # bez czasów słów: proporcjonalnie
        if self.mowa and self.mowa[2] is not None:
            self.mowa[2].terminate()
        self.mowa = (float(d["start"]) - time.time() + time.monotonic() + OPOZN_CZYTNIKA, plan, None, None)
        print(f"[twarz_pulpit] {time.strftime('%H:%M:%S')} czytnik: mówię ja ({self.kto}), {czas:.1f} s, "
              f"miny {plan['zmiany']}", file=sys.stderr, flush=True)
        return True

    # ------------------------------------------------------------------ klatki
    def tik(self):
        teraz = time.monotonic()
        glosnosc = 0.0
        if self.mowa:
            t0, plan, gracz, kat = self.mowa
            ts = teraz - t0
            while plan["zmiany"] and plan["zmiany"][0][0] <= ts:
                self.twarz.zmien(plan["zmiany"].pop(0)[1], teraz - self.t_start)
            i = int(ts * T.FPS)
            if 0 <= i < len(plan["glosnosc"]):
                glosnosc = plan["glosnosc"][i]
            if ts > plan["czas_s"] + 0.8 and (gracz is None or gracz.poll() is not None):   # mina zostaje po słowie
                if gracz is not None:            # własne zdanie z kolejki (nie czytnik stołu): sprzątam i oddaję głos
                    oddaj_glos()
                    for f in kat.iterdir():
                        f.unlink()
                    kat.rmdir()
                self.mowa = None
        t = teraz - self.t_start
        self.twarz.aktualizuj_powrot(t, self.mowa is not None)
        if self.gesty_w_ciszy:
            self.twarz.aktualizuj_gesty_w_ciszy(t, self.mowa is not None or self.przygotowuje)
        if self.twarz.zycie and t >= getattr(self, "_strona_t", -1.0):
            # strona drugiej z zapisanych pozycji okien, co 2 s — także w spoczynku (Neo 15:21: „Soryel spogląda w jedną stronę”:
            # kierunek brał się z ustawień postaci, a Neo zamienił okna miejscami)
            self._strona_t = t + 2.0
            self.twarz.sluchanie_deg = abs(self.kat_sluchania) * self._strona_rozmowczyni()
        if self.twarz.zycie:                  # oczy, gesty w spoczynku, zaduma przy słuchaniu, reakcje (Neo 14.12)
            self.twarz.aktualizuj_zycie(t, self.mowa is not None or self.przygotowuje)
        if t >= self.nastepne_mrug:
            self.twarz.mrugnij(t)
            self.nastepne_mrug = t + random.uniform(3.0, 6.0)
        if self.mowa is None and self.obraz is not None and self.twarz.spokojna(t) and self._ostatnio_spokojna:
            return True                       # cisza między mrugnięciami: ta sama klatka, nic nie liczymy
        self._ostatnio_spokojna = self.mowa is None and self.twarz.spokojna(t)
        im = self.twarz.klatka(t, glosnosc)
        a = np.asarray(im, dtype=np.uint16)                          # RGBA → BGRA przemnożone przez alfę (cairo)
        al = a[..., 3:4]
        bgra = np.concatenate([a[..., 2::-1] * al // 255, al], axis=2).astype(np.uint8)
        self.obraz = np.ascontiguousarray(bgra)
        self.queue_draw()
        return True

    def rysuj(self, _w, cr):
        cr.set_operator(cairo.OPERATOR_SOURCE)
        cr.set_source_rgba(0, 0, 0, 0)
        cr.paint()
        if self.obraz is None:
            return
        h, w, _ = self.obraz.shape
        pow_ = cairo.ImageSurface.create_for_data(memoryview(self.obraz), cairo.FORMAT_ARGB32, w, h, w * 4)
        cr.scale(self.skala, self.skala)
        cr.set_operator(cairo.OPERATOR_OVER)
        cr.set_source_surface(pow_, 0, 0)
        cr.paint()

    # ------------------------------------------------------------------ mysz
    def klik(self, _w, ev):
        if ev.type == Gdk.EventType._2BUTTON_PRESS:
            self.destroy()
        elif ev.button == 1:
            self.begin_move_drag(ev.button, int(ev.x_root), int(ev.y_root), ev.time)
        return True

    def kolko(self, _w, ev):
        krok = 1.1 if ev.direction == Gdk.ScrollDirection.UP else (1 / 1.1 if ev.direction == Gdk.ScrollDirection.DOWN else 1)
        self.skala = min(3.0, max(0.4, self.skala * krok))
        self.resize(int(self.W * self.skala), int(self.H * self.skala))
        return True

    def _po_ruchu(self, *_):
        # configure-event leci seriami przy przeciąganiu — zapis raz, pół sekundy po ostatnim
        if self._zapis_okna_id:
            GLib.source_remove(self._zapis_okna_id)
        self._zapis_okna_id = GLib.timeout_add(500, self._zapisz_okno)
        return False

    def _zapisz_okno(self):
        self._zapis_okna_id = None
        x, y = self.get_position()
        try:
            self.plik_okna.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.plik_okna.with_suffix(".tmp")
            sz, _wys = self.get_size()
            tmp.write_text(json.dumps({"x": x, "y": y, "skala": round(self.skala, 3), "szer": int(sz)}))
            tmp.replace(self.plik_okna)
        except Exception as e:
            print(f"[twarz_pulpit] nie zapisałam miejsca okna: {e}", file=sys.stderr, flush=True)
        return False

    def koniec(self, *_):
        if self.mowa and self.mowa[2] is not None:
            self.mowa[2].terminate()
        oddaj_glos()
        Gtk.main_quit()


def _dopilnuj_warstw(cfg):
    """Warstwy przygotowane przed planszą gestów nie mają pól 10+ — wtedy dotnij je przy starcie (odbiór Liry 13:39)."""
    kat = TU / cfg["katalog_warstw"]
    g = cfg.get("gesty")
    brak_mimiki = any(not (kat / f"pole{i}.png").exists() for i in range(1, 10))
    brak_gestow = False
    if g:
        od = g.get("pierwsze_pole", 10)
        n = g.get("kolumny", 2) * g.get("wiersze", 2)
        brak_gestow = any(not (kat / f"pole{i}.png").exists() for i in range(od, od + n))   # komplet, nie tylko pierwsze
    if not (brak_mimiki or brak_gestow):
        return
    import tnij
    print(f"[twarz_pulpit] przygotowuję warstwy {kat.name} (mimika: {brak_mimiki}, gesty: {brak_gestow})", file=sys.stderr, flush=True)
    if brak_mimiki:
        tnij.tnij(cfg)
    if g:
        tnij.tnij_gesty(cfg)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("tekst", nargs="?")
    ap.add_argument("--gesty-w-ciszy", action="store_true", help="próba krótkich gestów pomiędzy wypowiedziami")
    ap.add_argument("--postac", default="soryel", help="nazwa postaci (plik postacie/<nazwa>.json)")
    ap.add_argument("--pozycja", help="X,Y")
    ap.add_argument("--powiedz", help="dorzuć zdanie do kolejki działającej twarzy i wyjdź")
    ap.add_argument("--kto", help="której autorki wpisy czytane przez czytnik stołu ruszają tą twarzą (domyślnie: z configu)")
    a = ap.parse_args()

    postac_cfg = T.wczytaj_postac(a.postac)
    postac_cfg["_nazwa_pliku"] = a.postac
    kto = a.kto or postac_cfg.get("nazwa", a.postac.capitalize())
    T.ustaw_postac(postac_cfg)

    # Kolejka: z configu
    if postac_cfg and postac_cfg.get("kolejka"):
        kolejka = Path(os.path.expanduser(postac_cfg["kolejka"]))
    else:
        kolejka = Path(os.environ.get("SORYEL_TWARZ_KOLEJKA", Path.home() / ".cache/soryel_twarz/kolejka"))

    if a.powiedz:
        kolejka.mkdir(parents=True, exist_ok=True)
        (kolejka / f"{time.time():.3f}.txt").write_text(a.powiedz, encoding="utf-8")
        return
    if a.tekst:
        kolejka.mkdir(parents=True, exist_ok=True)
        (kolejka / f"{time.time():.3f}.txt").write_text(a.tekst, encoding="utf-8")
    if postac_cfg:
        _dopilnuj_warstw(postac_cfg)
    pozycja = tuple(int(v) for v in a.pozycja.split(",")) if a.pozycja else None
    okno = Pulpit(pozycja, kto=kto, postac_cfg=postac_cfg, gesty_w_ciszy=a.gesty_w_ciszy)
    okno.show_all()
    Gtk.main()


if __name__ == "__main__":
    main()
