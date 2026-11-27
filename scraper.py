#!/usr/bin/env python3
"""Lädt EIN Bundesgesetz von gesetze-im-internet.de als XML und PDF herunter.

Gehärtete Version. Beispiele:
    python gesetz_download.py bgb
    python gesetz_download.py stgb --out ./gesetze
    python gesetz_download.py bgb --nur xml
    python gesetz_download.py "Bürgerliches Gesetzbuch"
    python gesetz_download.py arbeitszeit --suche      # nur suchen, nichts laden
    python gesetz_download.py bgb --ueberschreiben     # vorhandene Dateien ersetzen

Schutzmaßnahmen:
  * Nur HTTPS und nur der Host www.gesetze-im-internet.de, auch bei Weiterleitungen.
  * Kürzel, Dateinamen und URL-Pfade werden streng geprüft (kein Path Traversal).
  * Limits für Downloadgröße, Dauer, ZIP-Einträge und entpackte Größe (ZIP-Bomben).
  * Das ZIP wird nur im Speicher gelesen; geschrieben werden ausschließlich geprüfte,
    flach benannte Dateien mit erwarteter Endung.
  * Das Inhaltsverzeichnis wird abgelehnt, wenn es Entity-Deklarationen enthält
    (Schutz vor "Billion Laughs").
  * Das PDF muss mit %PDF- beginnen; Dateien werden atomar über eine .part-Datei geschrieben.
  * Es wird erst geschrieben, wenn alle Downloads geprüft sind (alles oder nichts).
  * Vorhandene Dateien werden nur mit --ueberschreiben ersetzt.
  * Steuerzeichen aus Serverdaten werden vor der Ausgabe entfernt.

Keine Zusatzpakete nötig (nur Standardbibliothek, ab Python 3.9).
"""
from __future__ import annotations

import argparse
import http.client
import io
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
import zlib
from pathlib import Path
from urllib.parse import urljoin, urlsplit

MB = 1024 * 1024

HOST = "www.gesetze-im-internet.de"
BASE = f"https://{HOST}/"
TOC_URL = BASE + "gii-toc.xml"  # tagesaktuelles Inhaltsverzeichnis aller Gesetze
HEADERS = {"User-Agent": "gesetz-download-script/2.0 (privater Gebrauch)"}

# Limits
TIMEOUT = 30              # Sekunden pro Netzwerkoperation
GESAMT_TIMEOUT = 180      # Sekunden pro Download insgesamt
VERSUCHE = 3              # Versuche bei vorübergehenden Fehlern
MAX_TOC = 50 * MB
MAX_HTML = 2 * MB
MAX_ZIP = 100 * MB
MAX_PDF = 100 * MB
MAX_ENTPACKT = 200 * MB   # Summe aller entpackten Dateien
MAX_ZIP_EINTRAEGE = 200
ERLAUBTE_ENDUNGEN = {".xml", ".dtd", ".gif", ".jpg", ".jpeg", ".png"}

KUERZEL_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.\-]{0,79}")
DATEINAME_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.\-]{0,119}")
_STEUERZEICHEN = re.compile(r"[\x00-\x1f\x7f-\x9f\u200e\u200f\u202a-\u202e\u2066-\u2069]")


class DownloadFehler(Exception):
    """Fehler, bei dem das Skript kontrolliert abbricht."""


def bereinige(text: str, maxlen: int = 200) -> str:
    """Entfernt Steuerzeichen (z. B. ANSI-Escape-Folgen) aus Text, der vom Server stammt."""
    return _STEUERZEICHEN.sub("", text)[:maxlen]


# --------------------------------------------------------------------------- Netzwerk

def pruefe_url(url: str, kuerzel: str | None = None, endung: str | None = None) -> str:
    """Erlaubt nur https://www.gesetze-im-internet.de/. Mit kuerzel zusätzlich
    exakt den Pfad /<kuerzel>/<dateiname>."""
    try:
        teile = urlsplit(url)
        port = teile.port
    except ValueError:
        raise DownloadFehler(f"Ungültige URL: {bereinige(url)}") from None
    if (teile.scheme != "https" or teile.hostname != HOST
            or port not in (None, 443) or teile.username or teile.password):
        raise DownloadFehler(f"URL nicht erlaubt (nur https://{HOST}): {bereinige(url)}")
    if kuerzel is not None:
        segmente = teile.path.split("/")
        if (len(segmente) != 3 or segmente[0] != "" or segmente[1] != kuerzel
                or not DATEINAME_RE.fullmatch(segmente[2])
                or teile.query or teile.fragment):
            raise DownloadFehler(f"Unerwarteter URL-Pfad: {bereinige(url)}")
        if endung and not segmente[2].lower().endswith(endung):
            raise DownloadFehler(f"Unerwartete Dateiendung: {bereinige(url)}")
    return url


class _SichereRedirects(urllib.request.HTTPRedirectHandler):
    """Folgt Weiterleitungen nur innerhalb des erlaubten Hosts."""
    max_redirections = 3

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        pruefe_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_OPENER = urllib.request.build_opener(
    _SichereRedirects(),
    urllib.request.HTTPSHandler(context=ssl.create_default_context()),
)


def _einmal(url: str, max_bytes: int) -> bytes:
    req = urllib.request.Request(url, headers=HEADERS)
    ende = time.monotonic() + GESAMT_TIMEOUT
    with _OPENER.open(req, timeout=TIMEOUT) as antwort:
        pruefe_url(antwort.geturl())
        laenge = antwort.headers.get("Content-Length")
        erwartet = int(laenge) if laenge and laenge.strip().isdigit() else None
        if erwartet is not None and erwartet > max_bytes:
            raise DownloadFehler(
                f"Datei zu groß ({erwartet / MB:.1f} MB, erlaubt {max_bytes / MB:.0f} MB): "
                f"{bereinige(url)}")
        teile: list[bytes] = []
        gesamt = 0
        while True:
            block = antwort.read(64 * 1024)
            if not block:
                break
            gesamt += len(block)
            if gesamt > max_bytes:
                raise DownloadFehler(
                    f"Download überschreitet {max_bytes / MB:.0f} MB: {bereinige(url)}")
            if time.monotonic() > ende:
                raise DownloadFehler(f"Download dauert zu lange: {bereinige(url)}")
            teile.append(block)
    if erwartet is not None and gesamt != erwartet:
        raise ConnectionError("Download unvollständig")
    return b"".join(teile)


def abrufen(url: str, max_bytes: int) -> bytes:
    """Lädt eine URL mit Größen-/Zeitlimit und wiederholt bei vorübergehenden Fehlern."""
    pruefe_url(url)
    letzter: Exception | None = None
    for versuch in range(1, VERSUCHE + 1):
        try:
            return _einmal(url, max_bytes)
        except urllib.error.HTTPError as e:
            if e.code != 429 and e.code < 500:
                raise DownloadFehler(f"HTTP-Fehler {e.code} bei {bereinige(url)}") from e
            letzter = e
        except (OSError, http.client.HTTPException) as e:
            ursache = getattr(e, "reason", e)
            if isinstance(ursache, ssl.SSLCertVerificationError):
                raise DownloadFehler(
                    "TLS-Zertifikat konnte nicht geprüft werden – Abbruch.") from e
            letzter = e
        if versuch < VERSUCHE:
            time.sleep(2 ** versuch)
    raise DownloadFehler(f"Abruf fehlgeschlagen ({bereinige(url)}): {bereinige(str(letzter))}")


# --------------------------------------------------------------------------- Inhaltsverzeichnis

def inhaltsverzeichnis() -> list[tuple[str, str]]:
    """Liefert (kürzel_im_url, titel) für alle Gesetze."""
    daten = abrufen(TOC_URL, MAX_TOC)
    # NUL-Bytes deuten auf UTF-16/32 hin und würden die Prüfung auf Entities umgehen.
    if b"\x00" in daten or re.search(rb"<!ENTITY", daten):
        raise DownloadFehler("Inhaltsverzeichnis hat ein unerwartetes Format – abgebrochen.")
    try:
        wurzel = ET.fromstring(daten)
    except ET.ParseError as e:
        raise DownloadFehler(f"Inhaltsverzeichnis nicht lesbar: {e}") from e

    gesetze = []
    for item in wurzel.iter("item"):
        titel = bereinige((item.findtext("title") or "").strip())
        link = (item.findtext("link") or "").strip()
        treffer = re.search(r"/([^/]+)/xml\.zip$", link)
        if treffer and KUERZEL_RE.fullmatch(treffer.group(1)):
            gesetze.append((treffer.group(1), titel))
    if not gesetze:
        raise DownloadFehler("Inhaltsverzeichnis enthält keine Gesetze (Format geändert?).")
    return gesetze


def finde(suche: str, gesetze: list[tuple[str, str]]) -> list[tuple[str, str]]:
    s = suche.strip().lower()
    exakt = [g for g in gesetze if g[0].lower() == s]
    if exakt:
        return exakt
    return [g for g in gesetze if s in g[0].lower() or s in g[1].lower()]


# --------------------------------------------------------------------------- ZIP / PDF

def entpacke_zip(daten: bytes) -> dict[str, bytes]:
    """Liest das ZIP komplett im Speicher und gibt nur geprüfte Dateien zurück."""
    dateien: dict[str, bytes] = {}
    gesehen: set[str] = set()
    gesamt = 0
    try:
        with zipfile.ZipFile(io.BytesIO(daten)) as z:
            infos = z.infolist()
            if len(infos) > MAX_ZIP_EINTRAEGE:
                raise DownloadFehler(f"ZIP enthält zu viele Einträge ({len(infos)}).")
            for info in infos:
                if info.is_dir():
                    continue
                name = info.filename
                endung = Path(name).suffix.lower()
                if not DATEINAME_RE.fullmatch(name) or endung not in ERLAUBTE_ENDUNGEN:
                    print(f"  Übersprungen (unerwarteter Eintrag): {bereinige(name)}",
                          file=sys.stderr)
                    continue
                if name.lower() in gesehen:
                    raise DownloadFehler(f"ZIP enthält doppelte Dateinamen: {bereinige(name)}")
                gesehen.add(name.lower())
                # Nie dem Größenfeld im ZIP-Header trauen: tatsächlich gelesene Bytes zählen.
                with z.open(info) as f:
                    inhalt = f.read(MAX_ENTPACKT - gesamt + 1)
                gesamt += len(inhalt)
                if gesamt > MAX_ENTPACKT:
                    raise DownloadFehler(
                        f"Entpackte Daten überschreiten {MAX_ENTPACKT / MB:.0f} MB "
                        "(mögliche ZIP-Bombe).")
                dateien[name] = inhalt
    except (zipfile.BadZipFile, RuntimeError, NotImplementedError, EOFError,
            zlib.error, OverflowError) as e:
        raise DownloadFehler(f"ZIP-Datei defekt oder nicht unterstützt: {bereinige(str(e))}") from e
    if not any(n.lower().endswith(".xml") for n in dateien):
        raise DownloadFehler("ZIP enthält keine XML-Datei.")
    return dateien


def finde_pdf_url(kuerzel: str, zip_daten: bytes | None) -> str:
    seite = f"{BASE}{kuerzel}/"
    # 1. Weg: PDF-Link von der Übersichtsseite des Gesetzes lesen
    try:
        html = abrufen(seite + "index.html", MAX_HTML).decode("utf-8", errors="replace")
        for roh in re.findall(r"""href\s*=\s*["']([^"']+?\.pdf)["']""", html, re.I):
            try:
                return pruefe_url(urljoin(seite, roh.strip()), kuerzel, ".pdf")
            except DownloadFehler:
                continue  # Link zeigt woandershin: ignorieren
    except DownloadFehler as e:
        print(f"  Hinweis: Übersichtsseite nicht nutzbar ({e}), versuche Fallback.",
              file=sys.stderr)
    # 2. Weg (Fallback): Der PDF-Name entspricht der BJNR-Nummer der XML-Datei
    if zip_daten is None:
        zip_daten = abrufen(seite + "xml.zip", MAX_ZIP)
    try:
        with zipfile.ZipFile(io.BytesIO(zip_daten)) as z:
            for name in z.namelist():
                treffer = re.match(r"(BJNR\d+)", Path(name).stem)
                if treffer:
                    return pruefe_url(f"{seite}{treffer.group(1)}.pdf", kuerzel, ".pdf")
    except zipfile.BadZipFile as e:
        raise DownloadFehler(f"ZIP-Datei defekt: {e}") from e
    raise DownloadFehler("Kein PDF-Link gefunden.")


def lade_pdf(kuerzel: str, zip_daten: bytes | None) -> tuple[str, bytes]:
    url = finde_pdf_url(kuerzel, zip_daten)
    name = urlsplit(url).path.rsplit("/", 1)[-1]
    daten = abrufen(url, MAX_PDF)
    if not daten.startswith(b"%PDF-"):
        raise DownloadFehler("Die heruntergeladene Datei ist kein PDF.")
    if b"%%EOF" not in daten[-2048:]:
        print("  Warnung: PDF wirkt unvollständig (kein %%EOF-Marker am Ende).",
              file=sys.stderr)
    return name, daten


# --------------------------------------------------------------------------- Schreiben

def schreibe(ziel: Path, name: str, inhalt: bytes) -> Path:
    """Schreibt atomar: erst in <name>.part, dann umbenennen."""
    pfad = ziel / name
    tmp = ziel / (name + ".part")
    try:
        tmp.unlink(missing_ok=True)
        with open(tmp, "xb") as f:
            f.write(inhalt)
        os.replace(tmp, pfad)
    finally:
        tmp.unlink(missing_ok=True)
    return pfad


def groesse(n: int) -> str:
    return f"{n / 1024:.0f} KB" if n < MB else f"{n / MB:.1f} MB"


# --------------------------------------------------------------------------- Hauptprogramm

def _ausfuehren(args: argparse.Namespace, suche: str) -> int:
    treffer = finde(suche, inhaltsverzeichnis())
    if not treffer:
        print(f'Kein Gesetz zu "{bereinige(suche)}" gefunden.', file=sys.stderr)
        return 1
    if args.suche or len(treffer) > 1:
        for kuerzel, titel in treffer[:50]:
            print(f"{kuerzel:20} {titel}")
        if len(treffer) > 50:
            print(f"... und {len(treffer) - 50} weitere")
        if len(treffer) > 1 and not args.suche:
            print("\nMehrere Treffer – bitte das genaue Kürzel angeben.", file=sys.stderr)
            return 1
        return 0

    kuerzel, titel = treffer[0]
    basis = Path(args.out).expanduser().resolve()
    ziel = basis / kuerzel
    if ziel.is_symlink() or not ziel.resolve().is_relative_to(basis):
        raise DownloadFehler("Zielordner ist ein Symlink oder liegt außerhalb von --out.")
    print(f"{titel} ({kuerzel})")

    # 1. Alles herunterladen und prüfen – noch nichts auf die Platte schreiben.
    zip_daten: bytes | None = None
    xml_dateien: dict[str, bytes] = {}
    pdf: tuple[str, bytes] | None = None
    if args.nur != "pdf":
        zip_daten = abrufen(f"{BASE}{kuerzel}/xml.zip", MAX_ZIP)
        xml_dateien = entpacke_zip(zip_daten)
    if args.nur != "xml":
        pdf = lade_pdf(kuerzel, zip_daten)

    # 2. Konflikte mit vorhandenen Dateien prüfen.
    namen = list(xml_dateien) + ([pdf[0]] if pdf else [])
    vorhanden = [n for n in namen if (ziel / n).exists() or (ziel / n).is_symlink()]
    if vorhanden and not args.ueberschreiben:
        raise DownloadFehler(
            f"Datei(en) existieren bereits in {ziel}: {', '.join(vorhanden)}\n"
            "Mit --ueberschreiben ersetzen.")

    # 3. Schreiben.
    ziel.mkdir(parents=True, exist_ok=True)
    for name, inhalt in xml_dateien.items():
        schreibe(ziel, name, inhalt)
    if xml_dateien:
        print(f"  XML: {', '.join(xml_dateien)}  ->  {ziel}")
    if pdf:
        pfad = schreibe(ziel, pdf[0], pdf[1])
        print(f"  PDF: {pfad} ({groesse(len(pdf[1]))})")
    return 0


def main() -> int:
    for strom in (sys.stdout, sys.stderr):  # Umlaute auch in älteren Windows-Konsolen
        try:
            strom.reconfigure(encoding="utf-8", errors="replace")
        except AttributeError:
            pass

    p = argparse.ArgumentParser(description="Ein Gesetz von gesetze-im-internet.de laden")
    p.add_argument("gesetz", help='Kürzel (z. B. "bgb") oder Teil des Titels')
    p.add_argument("--out", default="gesetze", help="Zielordner (Standard: ./gesetze)")
    p.add_argument("--nur", choices=["xml", "pdf"], help="nur dieses Format laden")
    p.add_argument("--suche", action="store_true", help="nur Treffer anzeigen")
    p.add_argument("--ueberschreiben", action="store_true",
                   help="vorhandene Dateien ersetzen (Standard: abbrechen)")
    args = p.parse_args()

    suche = args.gesetz.strip()
    if not suche or len(suche) > 100:
        print("Bitte ein Kürzel oder einen Titelteil (max. 100 Zeichen) angeben.",
              file=sys.stderr)
        return 1

    try:
        return _ausfuehren(args, suche)
    except DownloadFehler as e:
        print(f"Fehler: {e}", file=sys.stderr)
    except OSError as e:
        print(f"Datei-/Netzwerkfehler: {bereinige(str(e))}", file=sys.stderr)
    except KeyboardInterrupt:
        print("\nAbgebrochen.", file=sys.stderr)
        return 130
    return 1


if __name__ == "__main__":
    sys.exit(main())