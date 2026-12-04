# ----------------------------------------------------------------
# FILENAME: Exporter_Drucken_GUI.py
# PROJECT:  Notenverwaltung Orchester
# AUTHOR:   Jonas Thern
# NOTE:     Kommentare und Formatierung wurden mit Unterstuetzung von
#           kuenstlicher Intelligenz (Claude, Anthropic) erstellt.
# ----------------------------------------------------------------
# Ablauf: Ordner waehlen (wird sofort eingelesen) -> Kopienzahlen pruefen/anpassen
# -> Exportieren. Scan und Export laufen in einem Hintergrund-Thread
# mit Fortschrittsanzeige, damit die Oberflaeche nicht einfriert.
# Die Vorschau rechts zeigt die gewaehlte Stimme mit der eingestellten
# Skalierung (benoetigt pypdfium2 und Pillow, sonst nur ein Hinweis).
# Skalierung gilt pro Stimme, einzelne Seiten koennen in der Vorschau
# einen eigenen Wert bekommen. Gerendert wird in einem eigenen Thread.
# Namenskonvention unveraendert: Stimme = Suffix nach dem letzten
# Unterstrich, "Partitur" wird unveraendert kopiert.
# ----------------------------------------------------------------

import gc
import itertools
import os
import queue
import shutil
import threading
import unicodedata
from datetime import datetime
from collections import OrderedDict
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from pypdf import PdfReader, PdfWriter, Transformation

from ui_theme import apply_theme, style_canvas

try:
    import pypdfium2 as pdfium
    from PIL import Image, ImageFilter, ImageTk
except ImportError:  # Vorschau ist optional, Export funktioniert ohne
    pdfium = None

OUTPUT_FOLDER = "Drucken"

# Standard-Kopienzahlen fuer die Streichergruppen (Pulte/Spieler)
COPIES_VIOLINE1 = 10
COPIES_VIOLINE2 = 9
COPIES_VIOLA = 4
COPIES_CELLO = 8
COPIES_BASS = 2

# Skalierung in Prozent (100 = unveraendert)
SCALE_DEFAULT = 100
SCALE_MIN = 50
SCALE_MAX = 200

# Tabellenspalten: (Ueberschrift, Mindestbreite in Pixeln, Ausrichtung).
# Kopfzeile und Zeilen nutzen dieselben Werte, damit alles buendig ist:
# Zahlen rechtsbuendig, Eingabefelder linksbuendig unter der Ueberschrift.
COLUMNS = (("Stimme", 190, "w"), ("Seiten", 64, "e"), ("Kopien", 150, "w"),
           ("Druckseiten", 96, "e"), ("Skalierung (%)", 150, "w"),
           ("Einzelseiten", 110, "w"))
COL_PAD = 6  # Abstand links/rechts je Zelle
SCORES_ROW = "Partituren"  # Sammelzeile, wird unveraendert kopiert
NO_SELECTION = "Keine Stimme ausgewählt"

# Vorschau: Renderhoehe in Pixeln (die Anzeige passt sich dem verfuegbaren
# Platz an) und Grauwert, unter dem ein Pixel als Inhalt (Notentinte)
# gilt. Ein schmaler Rand wird bei der Inhaltssuche ignoriert, damit
# dunkle Scankanten nicht als Inhalt zaehlen.
RENDER_HEIGHT = 800
PREVIEW_PANEL_WIDTH = 340
INK_THRESHOLD = 160
EDGE_IGNORE = 0.015
# Obergrenzen, damit grosse Notensaetze den Speicher nicht volllaufen lassen
IMAGE_CACHE_SIZE = 30   # gerenderte Seitenbilder
MAX_OPEN_DOCS = 8       # gleichzeitig geoeffnete PDFs im Render-Thread
# Abstand, in dem Ergebnisse aus dem Hintergrund abgeholt werden (ms)
POLL_MS = 40
# Speicherbereinigung im Hauptthread (ms), siehe ExporterGUI.__init__
GC_INTERVAL_MS = 2000


def get_copy_count(voice_name):
    """Ermittelt die Standard-Kopienzahl anhand des Stimmennamens."""
    v_lower = voice_name.lower()

    # Prioritaet 1: Streichergruppen
    if "violine1" in v_lower:
        return COPIES_VIOLINE1
    if "violine2" in v_lower:
        return COPIES_VIOLINE2
    if "viola" in v_lower:
        return COPIES_VIOLA
    if "cello" in v_lower or "violoncello" in v_lower:
        return COPIES_CELLO
    if "bass" in v_lower or "kontrabass" in v_lower:
        return COPIES_BASS

    # Prioritaet 2: kombinierte Stimmen (z. B. Trompete12 -> 2 Kopien)
    if voice_name.endswith("12"):
        return 2

    return 1


def extract_voice_name(filename):
    """Liest den Stimmennamen aus dem Dateinamen.

    Erkennt beide Namensvarianten:
    - Stueck_Violine1.pdf  -> Violine1
    - Stueck_Violine_1.pdf -> Violine1 (Zahl-Suffix wird angehaengt)
    Leerzeichen im Stimmennamen werden entfernt (Violine 1 -> Violine1).
    """
    stem = filename.rsplit(".", 1)[0]
    parts = stem.split("_")
    if len(parts) < 2:
        return stem

    voice = parts[-1]
    # Besteht das letzte Segment nur aus Ziffern (z. B. Violine_1),
    # gehoert es zum vorherigen Segment
    if voice.isdigit() and len(parts) >= 3:
        voice = parts[-2] + voice

    # NFC: macOS/OneDrive liefern Umlaute teils zerlegt (o + Trema)
    return unicodedata.normalize("NFC", voice.replace(" ", ""))


# Umschreibungen, die als gleich gelten (Floete1 == Flöte1)
UMLAUT_MAP = str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue", "ß": "ss"})


def voice_key(voice_name):
    """Vergleichsschluessel: Gross-/Kleinschreibung und Umlaut-Schreibweise egal."""
    return voice_name.casefold().translate(UMLAUT_MAP)


def display_name(variants):
    """Waehlt den Anzeigenamen: bevorzugt die Schreibweise mit Umlaut."""
    with_umlaut = [v for v in variants if any(c in "äöüßÄÖÜ" for c in v)]
    return (with_umlaut or variants)[0]


def scale_page_centered(page, factor):
    """Skaliert den Seiteninhalt um die Seitenmitte, Seitengroesse bleibt.

    Anders als z. B. der Browser-Druckdialog, der von der linken unteren
    Ecke aus skaliert, bleibt der Inhalt hier zentriert. Bei factor > 1
    werden die Raender gleichmaessig beschnitten, bei factor < 1 entsteht
    gleichmaessig mehr Rand.
    """
    if factor == 1:
        return
    box = page.cropbox  # sichtbarer Bereich (Standard: MediaBox)
    cx = (float(box.left) + float(box.right)) / 2
    cy = (float(box.bottom) + float(box.top)) / 2
    # Punkt p -> factor * p + (1 - factor) * Mitte: die Mitte bleibt fix
    page.add_transformation(
        Transformation().scale(factor, factor)
        .translate(cx * (1 - factor), cy * (1 - factor)))


def max_scale_without_crop(image):
    """Groesster Skalierungsfaktor, bei dem kein Inhalt ueber den Rand ragt.

    Sucht die Bounding-Box der dunklen Pixel und berechnet, wie weit
    sie um die Seitenmitte wachsen kann, bis sie den Rand beruehrt.
    """
    w, h = image.size
    mx, my = round(w * EDGE_IGNORE), round(h * EDGE_IGNORE)
    ink = (image.convert("L")
           .point(lambda v: 255 if v < INK_THRESHOLD else 0)
           .filter(ImageFilter.MedianFilter(3)))  # einzelne Staubpunkte weg
    bbox = ink.crop((mx, my, w - mx, h - my)).getbbox()
    limit = SCALE_MAX / 100
    if bbox is None:
        return limit
    x0, y0, x1, y1 = bbox[0] + mx, bbox[1] + my, bbox[2] + mx, bbox[3] + my
    cx, cy = w / 2, h / 2
    if x0 < cx:
        limit = min(limit, cx / (cx - x0))
    if x1 > cx:
        limit = min(limit, cx / (x1 - cx))
    if y0 < cy:
        limit = min(limit, cy / (cy - y0))
    if y1 > cy:
        limit = min(limit, cy / (y1 - cy))
    return limit


def clamp_scale(percent):
    return max(SCALE_MIN, min(SCALE_MAX, int(percent)))


def parse_scale(text):
    """Liest eine Prozentangabe, liefert None bei ungueltiger Eingabe."""
    try:
        return clamp_scale(float(str(text).replace(",", ".")))
    except ValueError:
        return None


class PageRenderer:
    """Rendert Vorschauseiten in einem eigenen Hintergrund-Thread.

    pdfium ist nicht threadsicher: Oeffnen, Rendern und Schliessen
    laufen deshalb ausschliesslich in diesem einen Thread. Die
    Oberflaeche stellt nur Auftraege ein und holt fertige Bilder ueber
    eine Queue ab, sie wartet also nie auf das Rendern.

    Auftraege tragen Generation (neuer Scan) und Job (gewaehlte Stimme).
    Veraltete Auftraege werden uebersprungen, damit nach einem
    Stimmwechsel nicht erst die alte Stimme fertig gerendert wird.
    """

    def __init__(self):
        self.requests = queue.PriorityQueue()
        self.results = queue.Queue()
        self.generation = 0
        self.job = 0
        self._seq = itertools.count()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def request(self, key, urgent=False):
        # Prioritaet: 0 = sichtbare Seite, 1 = Hintergrund (Max.-Berechnung)
        self.requests.put((0 if urgent else 1, next(self._seq),
                           self.generation, self.job, key))

    def reset(self):
        """Neuer Scan: alte Auftraege verwerfen, offene PDFs schliessen."""
        self.generation += 1
        self.requests.put((-1, next(self._seq), self.generation, self.job, None))

    def stop(self, timeout=3):
        """Beim Schliessen: laufende Seite fertig rendern, PDFs schliessen,
        Thread beenden. Sonst baut pypdfium2 beim Programmende die
        Bibliothek ab, waehrend der Thread sie noch benutzt (Absturz)."""
        self.generation += 1
        self.requests.put((-2, next(self._seq), self.generation, self.job, "stop"))
        self.thread.join(timeout)

    @staticmethod
    def _close_all(docs):
        for doc in docs.values():
            try:
                doc.close()
            except Exception:
                pass
        docs.clear()

    def _run(self):
        docs = OrderedDict()  # Pfad -> PdfDocument, zuletzt benutzt am Ende
        while True:
            _, _, gen, job, key = self.requests.get()
            if key == "stop":
                self._close_all(docs)
                return
            if key is None:
                self._close_all(docs)
                continue
            if gen != self.generation or job != self.job:
                continue  # veraltet
            try:
                image, page_max = self._render(docs, key)
                self.results.put((gen, key, image, page_max, None))
            except FileNotFoundError:
                self.results.put((gen, key, None, None,
                                  f"Datei nicht gefunden: {os.path.basename(key[0])}"))
            except Exception as e:  # der Thread darf nie sterben
                self.results.put((gen, key, None, None, str(e) or type(e).__name__))

    @staticmethod
    def _render(docs, key):
        path, idx = key
        doc = docs.pop(path, None)
        if doc is None:
            doc = pdfium.PdfDocument(path)
        docs[path] = doc
        while len(docs) > MAX_OPEN_DOCS:
            docs.popitem(last=False)[1].close()

        page = doc[idx]
        try:
            bitmap = page.render(scale=RENDER_HEIGHT / page.get_height())
            try:
                image = bitmap.to_pil().convert("RGB")  # Kopie, unabhaengig vom Bitmap
            finally:
                bitmap.close()  # explizit hier, nicht spaeter per GC im Hauptthread
        finally:
            page.close()
        return image, max_scale_without_crop(image)


class PreviewPanel:
    """Seitenvorschau mit Skalierung pro Stimme und pro Seite.

    Seiten werden im PageRenderer gerendert und zwischengespeichert, die
    Skalierung wird danach nur noch im Bild nachgebildet (gleiche
    Rechnung wie scale_page_centered), damit Aenderungen sofort sichtbar
    sind.

    Eigene Seitenwerte stehen im Dict `overrides` (Seitenindex der
    Stimme -> Prozent). Es gehoert der Hauptoberflaeche und wird hier
    direkt bearbeitet; on_pages_changed meldet jede Aenderung.
    """

    def __init__(self, parent, on_apply, on_pages_changed, palette):
        self.on_apply = on_apply
        self.on_pages_changed = on_pages_changed
        self.palette = palette
        self.frame = ttk.LabelFrame(parent, text="Vorschau", padding=10)
        self.renderer = PageRenderer() if pdfium else None
        self.images = OrderedDict()  # (Pfad, Seite) -> Bild, begrenzt
        self.maxes = {}              # (Pfad, Seite) -> max. Faktor
        self.errors = {}             # (Pfad, Seite) -> Fehlermeldung
        self.pending = {}            # (Pfad, Seite) -> Job der Anfrage
        self.pages = []              # [(Pfad, Seite)] der gewaehlten Stimme
        self.overrides = {}
        self.index = 0
        self.voice_percent = SCALE_DEFAULT
        self.scalable = False
        self.photo = None
        self._syncing = False        # unterdrueckt Rueckkopplung beim Setzen
        self._redraw_pending = False

        self.title_var = tk.StringVar(value=NO_SELECTION)
        ttk.Label(self.frame, textvariable=self.title_var,
                  style="Strong.TLabel").pack(anchor="w")

        nav = ttk.Frame(self.frame)
        nav.pack(fill="x", pady=(6, 8))
        self.prev_btn = ttk.Button(nav, text="‹", width=3, command=lambda: self.turn(-1))
        self.prev_btn.pack(side="left")
        self.page_var = tk.StringVar(value="")
        ttk.Label(nav, textvariable=self.page_var, anchor="center").pack(
            side="left", fill="x", expand=True)
        self.next_btn = ttk.Button(nav, text="›", width=3, command=lambda: self.turn(1))
        self.next_btn.pack(side="right")

        # Bedienelemente von unten aufbauen, damit die Seitenansicht den
        # restlichen Platz bekommt und bei kleinen Fenstern schrumpft
        voice_box = ttk.Frame(self.frame)
        voice_box.pack(side="bottom", fill="x")
        max_row = ttk.Frame(voice_box)
        max_row.pack(fill="x", pady=(4, 0))
        self.max_var = tk.StringVar(value="")
        ttk.Label(max_row, textvariable=self.max_var, wraplength=200,
                  justify="left").pack(side="left")
        self.apply_btn = ttk.Button(max_row, text="Übernehmen", state="disabled",
                                    command=self.apply_max)
        self.apply_btn.pack(side="right")
        bulk_row = ttk.Frame(voice_box)
        bulk_row.pack(fill="x", pady=(6, 0))
        self.fit_all_btn = ttk.Button(bulk_row, text="Jede Seite maximieren",
                                      state="disabled", command=self.fit_each_page)
        self.fit_all_btn.pack(side="left")
        self.clear_btn = ttk.Button(bulk_row, text="Zurücksetzen",
                                    state="disabled", command=self.clear_overrides)
        self.clear_btn.pack(side="right")
        ttk.Separator(self.frame).pack(side="bottom", fill="x", pady=8)

        page_box = ttk.Frame(self.frame)
        page_box.pack(side="bottom", fill="x")
        self.own_var = tk.BooleanVar(value=False)
        self.own_check = ttk.Checkbutton(page_box, text="Individuelle Skalierung für diese Seite",
                                         variable=self.own_var, command=self.toggle_own)
        self.own_check.pack(anchor="w")
        spin_row = ttk.Frame(page_box)
        spin_row.pack(fill="x", pady=(4, 0))
        self.page_scale_var = tk.StringVar(value=str(SCALE_DEFAULT))
        self.page_spin = ttk.Spinbox(spin_row, from_=SCALE_MIN, to=SCALE_MAX, increment=1,
                                     textvariable=self.page_scale_var, width=5)
        self.page_spin.pack(side="left")
        ttk.Label(spin_row, text="%").pack(side="left", padx=(4, 0))
        self.page_fit_btn = ttk.Button(spin_row, text="Maximum", command=self.fit_page)
        self.page_fit_btn.pack(side="right")
        self.page_scale_var.trace_add("write", lambda *a: self.on_page_scale())

        self.warn_var = tk.StringVar(value="")
        self.warn_label = ttk.Label(self.frame, textvariable=self.warn_var, anchor="w",
                                    justify="left", wraplength=PREVIEW_PANEL_WIDTH - 30)
        self.warn_label.pack(side="bottom", fill="x", pady=(8, 8))

        self.canvas = tk.Canvas(self.frame, width=200, height=200)
        style_canvas(self.canvas, palette, "preview_bg")
        self.canvas.pack(fill="both", expand=True)
        self.canvas.bind("<Configure>", lambda e: self.schedule_redraw())

        if pdfium is None:
            self.title_var.set("Vorschau nicht verfügbar")
            self.warn_var.set("Für die Vorschau werden pypdfium2 und Pillow benötigt:\n"
                              "pip install pypdfium2 pillow")
        else:
            self._show_hint()
            self.frame.after(POLL_MS, self._poll)
        self._update_controls()

    # -- Daten ---------------------------------------------------
    def shutdown(self):
        if self.renderer:
            self.renderer.stop()

    def reset(self):
        """Nach einem neuen Scan: Dokumente schliessen, Cache leeren."""
        if self.renderer:
            self.renderer.job += 1
            self.renderer.reset()
        self.images.clear()
        self.maxes.clear()
        self.errors.clear()
        self.pending.clear()
        self.pages = []
        self.overrides = {}
        self.canvas.delete("all")
        self.title_var.set(NO_SELECTION if pdfium else "Vorschau nicht verfügbar")
        self.page_var.set("")
        self.max_var.set("")
        if pdfium:
            self._show_hint()
        self._update_controls()

    def _show_hint(self):
        self.warn_label.configure(foreground=self.palette["muted"])
        self.warn_var.set("Zum Anzeigen eine Stimme in der Tabelle auswählen.")

    def show_voice(self, name, pages, voice_percent, overrides, scalable):
        if pdfium is None:
            return
        self.renderer.job += 1  # Hintergrundauftraege der alten Stimme verwerfen
        self.title_var.set(name)
        self.pages = pages
        self.overrides = overrides
        self.index = 0
        self.voice_percent = voice_percent
        self.scalable = scalable
        if self.pages:
            self._request(self.pages[0], urgent=True)
        # Alle Seiten fuer die maximale Skalierung im Hintergrund anfordern
        for key in self.pages:
            self._request(key)
        self._sync_page_controls()
        self._update_voice_info()
        self.redraw()

    def set_voice_percent(self, percent):
        self.voice_percent = percent
        self._sync_page_controls()
        self._update_voice_info()
        self.redraw()

    def page_percent(self, i):
        return self.overrides.get(i, self.voice_percent)

    def _request(self, key, urgent=False):
        if key in self.images or (key in self.maxes and not urgent):
            return
        if key in self.errors:
            return
        job = self.renderer.job
        if self.pending.get(key) in ((job, True), (job, urgent)):
            return  # schon angefordert, mindestens so dringend
        self.pending[key] = (job, urgent)
        self.renderer.request(key, urgent)

    def _poll(self):
        """Holt fertige Seiten aus dem Render-Thread (nie blockierend)."""
        changed = False
        current = self.pages[self.index] if self.pages else None
        try:
            for _ in range(20):  # begrenzt, damit die Oberflaeche reaktiv bleibt
                gen, key, image, page_max, error = self.renderer.results.get_nowait()
                if gen != self.renderer.generation:
                    continue
                self.pending.pop(key, None)
                if error is not None:
                    self.errors[key] = error
                else:
                    self.maxes[key] = page_max
                    self.images[key] = image
                    self.images.move_to_end(key)
                    while len(self.images) > IMAGE_CACHE_SIZE:
                        oldest = next(iter(self.images))
                        if oldest == current:
                            self.images.move_to_end(oldest)
                            continue
                        del self.images[oldest]
                if key in self.pages:
                    changed = True
        except queue.Empty:
            pass
        if changed:
            self._update_voice_info()
            if current is not None and (current in self.images or current in self.errors):
                self.schedule_redraw()
        self.frame.after(POLL_MS, self._poll)

    # -- Bedienung -----------------------------------------------
    def turn(self, step):
        if self.pages:
            self.index = (self.index + step) % len(self.pages)
            self._sync_page_controls()
            self.redraw()

    def toggle_own(self):
        if not (self.pages and self.scalable):
            return
        if self.own_var.get():
            value = parse_scale(self.page_scale_var.get()) or self.voice_percent
            self.overrides[self.index] = value
        else:
            self.overrides.pop(self.index, None)
        self._after_override_change()

    def on_page_scale(self):
        if self._syncing or not (self.pages and self.scalable):
            return
        value = parse_scale(self.page_scale_var.get())
        if value is None:
            return  # unfertige Eingabe, z. B. leeres Feld
        if not self.own_var.get():
            # Wer den Seitenwert aendert, will ihn fuer diese Seite
            if value == self.voice_percent:
                return
            self.own_var.set(True)
        self.overrides[self.index] = value
        self._after_override_change()

    def fit_page(self):
        key = self.pages[self.index] if self.pages else None
        if key in self.maxes:
            self.overrides[self.index] = clamp_scale(self.maxes[key] * 100)
            self._after_override_change()

    def fit_each_page(self):
        """Setzt fuer jede Seite ihren eigenen Maximalwert."""
        for i, key in enumerate(self.pages):
            if key in self.maxes:
                self.overrides[i] = clamp_scale(self.maxes[key] * 100)
        self._after_override_change()

    def clear_overrides(self):
        self.overrides.clear()
        self._after_override_change()

    def _after_override_change(self):
        self._sync_page_controls()
        self._update_voice_info()
        self.redraw()
        self.on_pages_changed()

    def apply_max(self):
        value = self._voice_max()
        if value is not None:
            self.on_apply(clamp_scale(value * 100))

    # -- Anzeige -------------------------------------------------
    def _voice_max(self):
        """Groesste Stimmenskalierung ohne Beschnitt fuer alle Seiten ohne
        eigenen Wert; None, solange noch nicht alle berechnet sind."""
        keys = [k for i, k in enumerate(self.pages) if i not in self.overrides]
        if not keys or any(k not in self.maxes and k not in self.errors for k in keys):
            return None
        values = [self.maxes[k] for k in keys if k in self.maxes]
        return min(values) if values else None

    def _update_voice_info(self):
        if not self.pages:
            self._update_controls()
            return
        known = sum(1 for k in self.pages if k in self.maxes or k in self.errors)
        if known < len(self.pages):
            self.max_var.set(f"Maximale Skalierung wird ermittelt … "
                             f"({known}/{len(self.pages)})")
        else:
            cut = [i + 1 for i, k in enumerate(self.pages) if k in self.maxes
                   and self.page_percent(i) / 100 > self.maxes[k] + 0.005]
            vmax = self._voice_max()
            text = (f"Max. ohne Beschnitt: {int(vmax * 100)} %" if vmax is not None
                    else "Alle Seiten individuell skaliert.")
            if cut:
                pages = ", ".join(map(str, cut[:6])) + (" …" if len(cut) > 6 else "")
                text += f"\nBeschnitt auf Seite {pages}"
            self.max_var.set(text)
        self._update_controls()

    def _update_controls(self):
        multi = "normal" if len(self.pages) > 1 else "disabled"
        self.prev_btn.configure(state=multi)
        self.next_btn.configure(state=multi)
        active = bool(self.pages and self.scalable)
        all_known = active and all(k in self.maxes or k in self.errors for k in self.pages)
        current = self.pages[self.index] if self.pages else None
        self.own_check.configure(state="normal" if active else "disabled")
        self.page_spin.configure(state="normal" if active else "disabled")
        self.page_fit_btn.configure(
            state="normal" if active and current in self.maxes else "disabled")
        self.apply_btn.configure(
            state="normal" if all_known and self._voice_max() is not None else "disabled")
        self.fit_all_btn.configure(state="normal" if all_known else "disabled")
        self.clear_btn.configure(state="normal" if active and self.overrides else "disabled")

    def _sync_page_controls(self):
        """Zeigt den Wert der aktuellen Seite an, ohne ihn zu veraendern."""
        self._syncing = True
        try:
            own = self.index in self.overrides
            self.own_var.set(own)
            self.page_scale_var.set(str(self.page_percent(self.index) if self.pages
                                        else SCALE_DEFAULT))
        finally:
            self._syncing = False
        self._update_controls()

    def schedule_redraw(self):
        # Mehrere Ausloeser (Groessenaenderung, Ergebnisse) zusammenfassen
        if not self._redraw_pending:
            self._redraw_pending = True
            self.frame.after_idle(self.redraw)

    def redraw(self):
        self._redraw_pending = False
        self._update_controls()
        self.canvas.delete("all")
        if not self.pages:
            self.page_var.set("")
            return
        key = self.pages[self.index]
        own = " · individuell" if self.index in self.overrides else ""
        self.page_var.set(f"Seite {self.index + 1} von {len(self.pages)}{own}")
        cw, ch = self.canvas.winfo_width(), self.canvas.winfo_height()

        if key in self.errors:
            self.warn_label.configure(foreground=self.palette["error"])
            self.warn_var.set(f"Seite konnte nicht geladen werden:\n{self.errors[key]}")
            return
        image = self.images.get(key)
        if image is None:
            self._request(key, urgent=True)
            self.canvas.create_text(cw // 2, ch // 2, text="Seite wird geladen…",
                                    fill=self.palette["muted"])
            self.warn_var.set("")
            return
        self.images.move_to_end(key)

        # Seite in den verfuegbaren Platz einpassen und wie beim Export um
        # die Mitte skalieren; was ueber den Rand ragt, faellt weg
        factor = self.page_percent(self.index) / 100
        dh = max(1, min(ch - 8, round((cw - 8) * image.height / image.width)))
        dw = max(1, round(image.width * dh / image.height))
        sw, sh = max(1, round(dw * factor)), max(1, round(dh * factor))
        shown = Image.new("RGB", (dw, dh), "white")
        shown.paste(image.resize((sw, sh), Image.BILINEAR), ((dw - sw) // 2, (dh - sh) // 2))

        x, y = (cw - dw) // 2, (ch - dh) // 2
        self.photo = ImageTk.PhotoImage(shown)
        self.canvas.create_image(x, y, image=self.photo, anchor="nw")

        page_max = self.maxes.get(key, SCALE_MAX / 100)
        cut = factor > page_max + 0.005
        color = self.palette["error"] if cut else self.palette["success"]
        self.canvas.create_rectangle(x - 1, y - 1, x + dw, y + dh, outline=color, width=2)
        self.warn_label.configure(foreground=color)
        if cut:
            self.warn_var.set(f"Inhalt wird abgeschnitten. Maximal ohne Beschnitt: "
                              f"{int(page_max * 100)} %.")
        else:
            self.warn_var.set("Inhalt passt vollständig auf die Seite.")


def collect_pdf_paths(base_folder):
    """Sammelt alle PDF-Pfade aus den Unterordnern (ohne Ausgabeordner)."""
    pdf_paths = []
    piece_folders = sorted(
        f for f in os.listdir(base_folder)
        if os.path.isdir(os.path.join(base_folder, f)) and f != OUTPUT_FOLDER
    )
    for piece in piece_folders:
        piece_path = os.path.join(base_folder, piece)
        for root, dirs, files in os.walk(piece_path):
            if OUTPUT_FOLDER in dirs:
                dirs.remove(OUTPUT_FOLDER)
            for file in sorted(files):
                if file.lower().endswith(".pdf"):
                    pdf_paths.append(os.path.join(root, file))
    return pdf_paths


def scan_pdfs(pdf_paths, progress):
    """Liest die Seitenzahlen aller PDFs und sortiert sie nach Stimme.

    progress(index, total, dateiname) meldet den Fortschritt.
    Rueckgabe:
        voices: dict Stimme -> Liste (Pfad, Seitenzahl)
        scores: Liste (Pfad, Dateiname, Seitenzahl) fuer Partituren
        errors: Liste von Fehlermeldungen
    """
    grouped = {}   # Vergleichsschluessel -> Liste (Pfad, Seitenzahl)
    variants = {}  # Vergleichsschluessel -> gefundene Schreibweisen
    scores = []
    errors = []
    total = len(pdf_paths)

    for i, full_path in enumerate(pdf_paths, start=1):
        file = os.path.basename(full_path)
        progress(i, total, file)
        try:
            page_count = len(PdfReader(full_path).pages)
        except Exception as e:
            errors.append(f"„{file}“: {e}")
            continue

        voice_name = extract_voice_name(file)
        key = voice_key(voice_name)
        if key == "partitur":
            scores.append((full_path, file, page_count))
        else:
            grouped.setdefault(key, []).append((full_path, page_count))
            names = variants.setdefault(key, [])
            if voice_name not in names:
                names.append(voice_name)

    # Unterschiedliche Schreibweisen (Floete1/Flöte1) zu einer Stimme zusammenfassen
    voices = {display_name(variants[key]): pages for key, pages in grouped.items()}
    return voices, scores, errors


class ExporterGUI:
    """Grafische Oberflaeche fuer den Druckexport."""

    def __init__(self, master):
        self.master = master
        self.master.title("Druckexporter")
        self.palette = apply_theme(self.master)
        self.master.geometry("1160x900")
        self.master.minsize(980, 760)

        self.voices = {}
        self.scores = []
        # (Stimmenname, Seitenzahl, Kopien-Variable, Summen-Label,
        #  Skalierungs-Variable oder None)
        self.rows = []
        self.name_labels = {}  # Stimmenname -> Label (Markierung der Auswahl)
        # Eigene Seitenwerte: Stimmenname -> {Seitenindex der Stimme: Prozent}
        self.page_scales = {}
        self.page_labels = {}  # Stimmenname -> Hinweis "n S. eigen"
        self.selected = None
        self.msg_queue = queue.Queue()
        self.worker = None

        self.setup_folder_ui()
        self.setup_table_ui()
        self.setup_bottom_ui()

        # Nachrichten aus dem Hintergrund-Thread regelmaessig abholen
        self.master.after(100, self.poll_queue)

        # Automatische Speicherbereinigung aus, stattdessen regelmaessig im
        # Hauptthread aufraeumen. Sonst kann der GC zufaellig in einem
        # Hintergrund-Thread laufen und dort tk-Objekte (Variablen, Bilder)
        # freigeben, was Tcl mit einem Absturz (Tcl_AsyncDelete) quittiert.
        gc.disable()
        self.master.after(GC_INTERVAL_MS, self._collect_garbage)
        self.master.protocol("WM_DELETE_WINDOW", self.close)

    # ------------------------------------------------------------
    # UI-Aufbau
    # ------------------------------------------------------------
    def setup_folder_ui(self):
        # Kopfbereich mit Titel und Kurzbeschreibung
        head = ttk.Frame(self.master, padding=(16, 14, 16, 4))
        head.pack(fill="x")
        ttk.Label(head, text="Druckexporter", style="Title.TLabel").pack(anchor="w")
        ttk.Label(head, text="Stimmen zusammenführen, Auflage festlegen und Druckskalierung prüfen",
                  style="Muted.TLabel", foreground=self.palette["muted"]).pack(anchor="w")

        frame = ttk.Frame(self.master, padding=(16, 10, 16, 4))
        frame.pack(fill="x")

        ttk.Label(frame, text="Notenordner").pack(side="left")
        self.folder_var = tk.StringVar(value=os.getcwd())
        ttk.Entry(frame, textvariable=self.folder_var).pack(
            side="left", fill="x", expand=True, padx=8)
        self.browse_btn = ttk.Button(frame, text="Durchsuchen…", command=self.browse_folder)
        self.browse_btn.pack(side="left", padx=(0, 6))
        self.scan_btn = ttk.Button(frame, text="Neu einlesen", command=self.start_scan)
        self.scan_btn.pack(side="left")

        # Statuszeile mit Fortschrittsbalken
        status_frame = ttk.Frame(self.master, padding=(16, 2, 16, 6))
        status_frame.pack(fill="x")
        self.status_var = tk.StringVar(value="Bereit. Notenordner auswählen, um zu beginnen.")
        ttk.Label(status_frame, textvariable=self.status_var, style="Muted.TLabel",
                  foreground=self.palette["muted"]).pack(side="left")
        self.progress = ttk.Progressbar(status_frame, mode="determinate", length=200)
        self.progress.pack(side="right", pady=4)

    def setup_table_ui(self):
        middle = ttk.Frame(self.master, padding=(16, 0))
        middle.pack(fill="both", expand=True)

        # Rechts: Vorschau, links: Tabelle mit Kopfzeile
        self.preview = PreviewPanel(middle, on_apply=self.apply_scale,
                                    on_pages_changed=self.update_page_label,
                                    palette=self.palette)
        # Feste Breite, damit das Panel bei wechselnden Texten nicht springt
        self.preview.frame.configure(width=PREVIEW_PANEL_WIDTH)
        self.preview.frame.pack_propagate(False)
        self.preview.frame.pack(side="right", fill="y", padx=(12, 0))

        left = ttk.LabelFrame(middle, text="Stimmen", padding=(10, 6, 6, 6))
        left.pack(side="left", fill="both", expand=True)

        # Kopfzeile; rechts so viel Platz wie die Scrollleiste der Zeilen
        header = ttk.Frame(left, padding=(0, 2, 16, 6))
        header.pack(fill="x")
        self._configure_columns(header)
        for col, (text, _, anchor) in enumerate(COLUMNS):
            ttk.Label(header, text=text, style="Muted.TLabel",
                      foreground=self.palette["muted"]).grid(
                row=0, column=col, sticky=anchor, padx=COL_PAD)
        ttk.Separator(left).pack(fill="x", pady=(0, 4))

        container = ttk.Frame(left)
        container.pack(fill="both", expand=True)
        self.canvas = tk.Canvas(container)
        style_canvas(self.canvas, self.palette)
        scrollbar = ttk.Scrollbar(container, orient="vertical", command=self.canvas.yview)
        self.table_frame = ttk.Frame(self.canvas)

        self.table_frame.bind(
            "<Configure>",
            lambda e: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        table_window = self.canvas.create_window((0, 0), window=self.table_frame, anchor="nw")
        # Zeilen auf volle Breite ziehen, damit Trennlinien durchgehen
        self.canvas.bind("<Configure>", lambda e: self.canvas.itemconfigure(
            table_window, width=e.width))
        self.canvas.configure(yscrollcommand=scrollbar.set)
        self.canvas.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")

        self.canvas.bind_all("<MouseWheel>", self._on_mousewheel)
        self.canvas.bind_all("<Button-4>", lambda e: self.canvas.yview_scroll(-1, "units"))
        self.canvas.bind_all("<Button-5>", lambda e: self.canvas.yview_scroll(1, "units"))

    def setup_bottom_ui(self):
        frame = ttk.Frame(self.master, padding=(16, 12, 16, 16))
        frame.pack(fill="x")

        self.total_var = tk.StringVar(value="Druckvolumen gesamt: 0 Seiten")
        ttk.Label(frame, textvariable=self.total_var,
                  style="Strong.TLabel").pack(side="left")

        self.export_btn = ttk.Button(frame, text="Exportieren", style="Accent.TButton",
                                     command=self.start_export, state="disabled")
        self.export_btn.pack(side="right")
        ttk.Button(frame, text="Ausgabeordner öffnen",
                   command=self.open_output).pack(side="right", padx=(0, 6))

    @staticmethod
    def _configure_columns(frame):
        for col, (_, width, _) in enumerate(COLUMNS):
            frame.columnconfigure(col, minsize=width)
        frame.columnconfigure(len(COLUMNS) - 1, weight=1)  # Rest nach rechts

    def _on_mousewheel(self, event):
        if self.canvas.winfo_ismapped():
            self.canvas.yview_scroll(int(-1 * (event.delta / 120)), "units")

    # ------------------------------------------------------------
    # Thread-Kommunikation
    # ------------------------------------------------------------
    def poll_queue(self):
        """Verarbeitet Nachrichten aus dem Hintergrund-Thread."""
        try:
            while True:
                kind, payload = self.msg_queue.get_nowait()
                if kind == "status":
                    self.status_var.set(payload)
                elif kind == "progress":
                    value, maximum = payload
                    self.progress.configure(maximum=maximum, value=value)
                elif kind == "scan_done":
                    self.finish_scan(*payload)
                elif kind == "export_done":
                    self.finish_export(*payload)
                elif kind == "export_failed":
                    self.fail_export(payload)
        except queue.Empty:
            pass
        self.master.after(100, self.poll_queue)

    def close(self):
        """Fenster schliessen: zuerst den Render-Thread sauber beenden."""
        self.preview.shutdown()
        self.master.destroy()

    def _collect_garbage(self):
        gc.collect()
        self.master.after(GC_INTERVAL_MS, self._collect_garbage)

    def set_busy(self, busy):
        """Sperrt die Bedienelemente waehrend laufender Hintergrundarbeit."""
        state = "disabled" if busy else "normal"
        self.scan_btn.configure(state=state)
        self.browse_btn.configure(state=state)
        if busy:
            self.export_btn.configure(state="disabled")

    @staticmethod
    def show_problems(title, intro, problems):
        """Zeigt uebersprungene Dateien gesammelt in einem Hinweisdialog."""
        shown = problems[:10]
        more = f"\n… und {len(problems) - 10} weitere" if len(problems) > 10 else ""
        messagebox.showwarning(title, intro + "\n\n" + "\n".join(shown) + more)

    # ------------------------------------------------------------
    # Scannen
    # ------------------------------------------------------------
    def browse_folder(self):
        path = filedialog.askdirectory(initialdir=self.folder_var.get(),
                                       title="Notenordner auswählen")
        if path:
            self.folder_var.set(path)
            # Nach der Ordnerwahl direkt einlesen
            self.start_scan()

    def start_scan(self):
        base = self.folder_var.get()
        if not os.path.isdir(base):
            messagebox.showerror("Ordner nicht gefunden",
                                 f"Der Ordner „{base}“ existiert nicht oder ist nicht "
                                 f"erreichbar.")
            return

        pdf_paths = collect_pdf_paths(base)
        if not pdf_paths:
            self.status_var.set("Keine PDF-Dateien gefunden.")
            messagebox.showwarning("Keine PDF-Dateien gefunden",
                                   "Erwartet wird je Werk ein Unterordner mit Dateien "
                                   "nach dem Schema Werk_Stimme.pdf.")
            return

        self.set_busy(True)
        self.status_var.set(f"{len(pdf_paths)} PDF-Dateien werden eingelesen …")

        # Verwaiste tk-Variablen jetzt im Hauptthread einsammeln, damit
        # der Garbage-Collector sie nicht spaeter im Worker-Thread
        # finalisiert (fuehrt sonst zu Tcl_AsyncDelete-Abstuerzen)
        gc.collect()

        def worker():
            def progress(i, total, filename):
                self.msg_queue.put(("status", f"Lese {filename} … ({i}/{total})"))
                self.msg_queue.put(("progress", (i, total)))

            try:
                voices, scores, errors = scan_pdfs(pdf_paths, progress)
            except Exception as e:
                self.msg_queue.put(("scan_done", ({}, [], [f"Einlesen fehlgeschlagen: {e}"])))
                return
            self.msg_queue.put(("scan_done", (voices, scores, errors)))

        self.worker = threading.Thread(target=worker, daemon=True)
        self.worker.start()

    def finish_scan(self, voices, scores, errors):
        """Baut nach dem Scan die Tabelle im Hauptthread auf."""
        self.voices = voices
        self.scores = scores

        for widget in self.table_frame.winfo_children():
            widget.destroy()
        self.rows.clear()
        self.name_labels.clear()
        self.page_scales.clear()
        self.page_labels.clear()
        self.selected = None
        self.preview.reset()
        gc.collect()  # alte Zeilen-Variablen im Hauptthread finalisieren

        for voice_name in sorted(self.voices.keys()):
            pages = sum(p for _, p in self.voices[voice_name])
            self.add_row(voice_name, pages, get_copy_count(voice_name))

        if self.scores:
            score_pages = sum(p for _, _, p in self.scores)
            # Partituren werden unveraendert kopiert -> keine Skalierung
            if self.voices:
                ttk.Separator(self.table_frame).pack(fill="x", pady=4)
            self.add_row(SCORES_ROW, score_pages, 1, scalable=False)

        self.update_total()
        self.set_busy(False)
        self.progress.configure(value=0)

        if self.voices or self.scores:
            self.export_btn.configure(state="normal")
            skipped = f", {len(errors)} Datei(en) übersprungen" if errors else ""
            self.status_var.set(f"{len(self.voices)} Stimmen und {len(self.scores)} "
                                f"Partituren eingelesen{skipped}. Kopienzahl und "
                                f"Skalierung prüfen, anschließend exportieren.")
        else:
            self.status_var.set("Keine Stimmen gefunden.")
        if errors:
            self.show_problems("Dateien übersprungen",
                               "Folgende Dateien konnten nicht gelesen werden und "
                               "fehlen in der Tabelle:", errors)

    def add_row(self, name, pages, default_copies, scalable=True):
        """Fuegt eine Tabellenzeile mit editierbarer Kopienzahl hinzu."""
        row = ttk.Frame(self.table_frame, padding=(0, 3, 0, 3))
        row.pack(fill="x")
        self._configure_columns(row)

        def cell(widget, col):
            widget.grid(row=0, column=col, sticky=COLUMNS[col][2], padx=COL_PAD)
            return widget

        name_label = cell(ttk.Label(row, text=name, cursor="hand2"), 0)
        self.name_labels[name] = name_label
        cell(ttk.Label(row, text=str(pages)), 1)

        copies_var = tk.StringVar(value=str(default_copies))
        copies_box = cell(ttk.Spinbox(row, from_=0, to=99, textvariable=copies_var,
                                      width=5), 2)
        total_label = cell(ttk.Label(row, text=str(pages * default_copies)), 3)

        scale_var = None
        if scalable:
            scale_var = tk.StringVar(value=str(SCALE_DEFAULT))
            scale_box = cell(ttk.Spinbox(row, from_=SCALE_MIN, to=SCALE_MAX, increment=1,
                                         textvariable=scale_var, width=5), 4)
            # Anzahl der Seiten mit individueller Skalierung
            page_label = cell(ttk.Label(row, text="–", foreground=self.palette["muted"],
                                        cursor="hand2"), 5)
            page_label.bind("<Button-1>", lambda e: self.select_voice(name))
            self.page_labels[name] = page_label
            self.page_scales[name] = {}
            scale_box.bind("<FocusIn>", lambda e: self.select_voice(name), add="+")
            scale_var.trace_add("write", lambda *args: self.on_scale_change(name))
        else:
            for col in (4, 5):
                cell(ttk.Label(row, text="unverändert" if col == 4 else "",
                               foreground=self.palette["muted"]), col)

        # Klick auf die Zeile oder Fokus in einem Feld waehlt die Stimme
        # fuer die Vorschau aus
        for widget in (row, name_label):
            widget.bind("<Button-1>", lambda e: self.select_voice(name))
        copies_box.bind("<FocusIn>", lambda e: self.select_voice(name), add="+")

        self.rows.append((name, pages, copies_var, total_label, scale_var))
        copies_var.trace_add("write", lambda *args: self.update_total())

    # ------------------------------------------------------------
    # Vorschau
    # ------------------------------------------------------------
    def _row(self, name):
        return next(r for r in self.rows if r[0] == name)

    def _pages_of(self, name):
        if name in self.voices:
            return [(path, i) for path, count in self.voices[name] for i in range(count)]
        return [(path, i) for path, _, count in self.scores for i in range(count)]

    def select_voice(self, name):
        if name == self.selected:
            return
        if self.selected in self.name_labels:
            self.name_labels[self.selected].configure(style="TLabel", foreground="")
        self.selected = name
        self.name_labels[name].configure(style="Strong.TLabel",
                                         foreground=self.palette["accent"])
        scale_var = self._row(name)[4]
        self.preview.show_voice(name, self._pages_of(name), self.get_scale(scale_var),
                                self.page_scales.get(name, {}), scale_var is not None)

    def on_scale_change(self, name):
        if name != self.selected:
            self.select_voice(name)  # z. B. Pfeiltaste ohne vorherigen Klick
        else:
            self.preview.set_voice_percent(self.get_scale(self._row(name)[4]))

    def update_page_label(self):
        """Aktualisiert den Hinweis auf eigene Seitenwerte in der Tabelle."""
        label = self.page_labels.get(self.selected)
        if label is not None:
            count = len(self.page_scales[self.selected])
            if count:
                label.configure(text=f"{count} angepasst", foreground=self.palette["accent"])
            else:
                label.configure(text="–", foreground=self.palette["muted"])

    def apply_scale(self, percent):
        """Uebernimmt die maximale Skalierung ohne Beschnitt."""
        scale_var = self._row(self.selected)[4] if self.selected else None
        if scale_var is not None:
            scale_var.set(str(max(SCALE_MIN, min(SCALE_MAX, percent))))

    def get_copies(self, copies_var):
        try:
            return max(0, int(copies_var.get()))
        except ValueError:
            return 0

    def get_scale(self, scale_var):
        """Liest die Skalierung in Prozent, ungueltige Werte -> 100."""
        if scale_var is None:
            return SCALE_DEFAULT
        try:
            value = int(float(scale_var.get().replace(",", ".")))
        except ValueError:
            return SCALE_DEFAULT
        return min(SCALE_MAX, max(SCALE_MIN, value))

    def update_total(self):
        grand_total = 0
        for name, pages, copies_var, total_label, _ in self.rows:
            total = pages * self.get_copies(copies_var)
            total_label.configure(text=str(total))
            grand_total += total
        self.total_var.set(f"Druckvolumen gesamt: {grand_total} Seiten")

    # ------------------------------------------------------------
    # Exportieren
    # ------------------------------------------------------------
    def start_export(self):
        base = self.folder_var.get()
        copies_by_row = [(name, pages, self.get_copies(var), self.get_scale(scale_var))
                         for name, pages, var, _, scale_var in self.rows]
        scale_by_voice = {name: scale for name, _, _, scale in copies_by_row}
        # Kopie, damit spaetere Aenderungen in der Oberflaeche den laufenden
        # Export nicht beeinflussen
        page_scales = {name: dict(pages) for name, pages in self.page_scales.items() if pages}
        voices = self.voices
        scores = self.scores

        self.set_busy(True)
        gc.collect()  # siehe start_scan: verhindert GC von tk-Variablen im Worker

        def worker():
            out_dir = os.path.join(base, OUTPUT_FOLDER)
            try:
                export(out_dir)
            except Exception as e:  # z. B. Zieldatei noch im PDF-Reader geoeffnet
                self.msg_queue.put(("export_failed", str(e) or type(e).__name__))
            else:
                self.msg_queue.put(("export_done", (out_dir, problems)))

        problems = []  # beim Export uebersprungene Dateien

        def export(out_dir):
            os.makedirs(out_dir, exist_ok=True)
            report_lines = []
            report = report_lines.append

            # Stimmen zusammenfuehren
            total_voices = len(voices)
            for n, voice_name in enumerate(sorted(voices.keys()), start=1):
                self.msg_queue.put(("status", f"Exportiere {voice_name} … "
                                              f"({n}/{total_voices})"))
                self.msg_queue.put(("progress", (n, total_voices)))
                voice_scale = scale_by_voice.get(voice_name, SCALE_DEFAULT)
                own = page_scales.get(voice_name, {})
                writer = PdfWriter()
                offset = 0  # Seitenindex innerhalb der Stimme (wie in der Vorschau)
                for path, count in voices[voice_name]:
                    try:
                        for i, page in enumerate(PdfReader(path).pages):
                            added = writer.add_page(page)
                            scale_page_centered(added, own.get(offset + i, voice_scale) / 100)
                    except Exception as e:
                        problems.append(f"„{os.path.basename(path)}“ ({voice_name}): {e}")
                    offset += count
                filename = f"{voice_name}.pdf".replace(" ", "_")
                with open(os.path.join(out_dir, filename), "wb") as f:
                    writer.write(f)

            # Partituren kopieren
            for full_path, file, _ in scores:
                out_path = os.path.join(out_dir, file)
                if os.path.abspath(full_path) != os.path.abspath(out_path):
                    shutil.copy(full_path, out_path)

            # Druckuebersicht erstellen
            report("=" * 78)
            report(f"{'DRUCKÜBERSICHT':^78}")
            report("=" * 78)
            report(f"Notenordner: {base}")
            report(f"Erstellt:    {datetime.now():%d.%m.%Y %H:%M}")
            report("-" * 78)
            report(f"{'Stimme':<24} | {'Seiten':>8} | {'Kopien':>8} | {'Druckseiten':>11}"
                   f" | {'Skalierung':>10}")
            report("-" * 78)

            grand_total = 0
            for name, pages, copies, scale in copies_by_row:
                total = pages * copies
                grand_total += total
                mark = "*" if name in page_scales else ""  # siehe Liste unten
                scale_text = "unverändert" if name == SCORES_ROW else f"{scale} %{mark}"
                report(f"{name:<24} | {pages:>8} | {copies:>8} | {total:>11}"
                       f" | {scale_text:>10}")

            report("=" * 78)
            report(f"{'DRUCKVOLUMEN GESAMT (Seiten)':<46} | {grand_total:>11}")
            report("=" * 78)

            if page_scales:
                report("")
                report("* Individuell skalierte Seiten:")
                for name in sorted(page_scales):
                    entries = ", ".join(f"S. {i + 1}: {pct} %"
                                        for i, pct in sorted(page_scales[name].items()))
                    report(f"  {name}: {entries}")

            report_path = os.path.join(out_dir, "Druckuebersicht.txt")
            with open(report_path, "w", encoding="utf-8") as f:
                f.write("\n".join(report_lines))

        self.worker = threading.Thread(target=worker, daemon=True)
        self.worker.start()

    def finish_export(self, out_dir, problems):
        self.set_busy(False)
        self.export_btn.configure(state="normal")
        self.progress.configure(value=0)
        self.status_var.set("Export abgeschlossen. Druckübersicht: "
                            "Druckuebersicht.txt im Ausgabeordner.")
        if problems:
            self.show_problems("Export mit Hinweisen",
                               f"Export abgeschlossen, folgende Dateien konnten jedoch "
                               f"nicht gelesen werden und fehlen in den Stimmen:\n"
                               f"Ausgabeordner: {out_dir}", problems)
        else:
            messagebox.showinfo("Export abgeschlossen",
                                f"Alle Stimmen wurden exportiert.\n\nAusgabeordner:\n{out_dir}")

    def fail_export(self, message):
        self.set_busy(False)
        self.export_btn.configure(state="normal")
        self.progress.configure(value=0)
        self.status_var.set("Export fehlgeschlagen.")
        messagebox.showerror("Export fehlgeschlagen",
                             f"Der Export konnte nicht abgeschlossen werden.\n\n{message}\n\n"
                             f"Ist eine Datei im Ausgabeordner noch in einem anderen "
                             f"Programm geöffnet?")

    def open_output(self):
        out_dir = os.path.join(self.folder_var.get(), OUTPUT_FOLDER)
        if os.path.isdir(out_dir):
            if os.name == "nt":
                os.startfile(out_dir)
        else:
            messagebox.showinfo("Ausgabeordner",
                                "Der Ausgabeordner wird beim ersten Export angelegt.")


if __name__ == "__main__":
    root = tk.Tk()
    gui = ExporterGUI(root)
    root.mainloop()