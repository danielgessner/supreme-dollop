#!/usr/bin/env python3
"""Lädt EIN Bundesgesetz von gesetze-im-internet.de als XML und PDF herunter.

Beispiele:
    python gesetz_download.py bgb
    python gesetz_download.py stgb --out ./gesetze
    python gesetz_download.py bgb --nur xml
    python gesetz_download.py "Bürgerliches Gesetzbuch"
    python gesetz_download.py arbeitszeit --suche      # nur suchen, nichts laden

Keine Zusatzpakete nötig (nur Python-Standardbibliothek, ab Python 3.9).
"""
import argparse
import io
import re
import sys
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from urllib.parse import urljoin

BASE = "https://www.gesetze-im-internet.de/"
TOC_URL = BASE + "gii-toc.xml"  # tagesaktuelles Inhaltsverzeichnis aller Gesetze
HEADERS = {"User-Agent": "gesetz-download-script/1.0 (privater Gebrauch)"}


def abrufen(url: str) -> bytes:
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=60) as antwort:
        return antwort.read()


def inhaltsverzeichnis() -> list[tuple[str, str]]:
    """Liefert (kürzel_im_url, titel) für alle Gesetze."""
    wurzel = ET.fromstring(abrufen(TOC_URL))
    gesetze = []
    for item in wurzel.iter("item"):
        titel = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        treffer = re.search(r"/([^/]+)/xml\.zip$", link)
        if treffer:
            gesetze.append((treffer.group(1), titel))
    return gesetze


def finde(suche: str, gesetze: list[tuple[str, str]]) -> list[tuple[str, str]]:
    s = suche.strip().lower()
    exakt = [g for g in gesetze if g[0].lower() == s]
    if exakt:
        return exakt
    return [g for g in gesetze if s in g[0].lower() or s in g[1].lower()]


def lade_xml(kuerzel: str, ziel: Path) -> list[str]:
    daten = abrufen(f"{BASE}{kuerzel}/xml.zip")
    with zipfile.ZipFile(io.BytesIO(daten)) as z:
        z.extractall(ziel)
        return z.namelist()


def finde_pdf_url(kuerzel: str) -> str | None:
    seite = f"{BASE}{kuerzel}/"
    # 1. Weg: PDF-Link von der Übersichtsseite des Gesetzes lesen
    try:
        html = abrufen(seite + "index.html").decode("utf-8", errors="replace")
        treffer = re.search(r'href="([^"]+\.pdf)"', html, re.I)
        if treffer:
            return urljoin(seite, treffer.group(1))
    except urllib.error.URLError:
        pass
    # 2. Weg (Fallback): Der PDF-Name entspricht der BJNR-Nummer der XML-Datei
    try:
        with zipfile.ZipFile(io.BytesIO(abrufen(seite + "xml.zip"))) as z:
            for name in z.namelist():
                treffer = re.match(r"(BJNR\d+)", Path(name).stem)
                if treffer:
                    return f"{seite}{treffer.group(1)}.pdf"
    except urllib.error.URLError:
        pass
    return None


def main() -> int:
    p = argparse.ArgumentParser(description="Ein Gesetz von gesetze-im-internet.de laden")
    p.add_argument("gesetz", help='Kürzel (z. B. "bgb") oder Teil des Titels')
    p.add_argument("--out", default="gesetze", help="Zielordner (Standard: ./gesetze)")
    p.add_argument("--nur", choices=["xml", "pdf"], help="nur dieses Format laden")
    p.add_argument("--suche", action="store_true", help="nur Treffer anzeigen")
    args = p.parse_args()

    try:
        treffer = finde(args.gesetz, inhaltsverzeichnis())
    except urllib.error.URLError as e:
        print(f"Inhaltsverzeichnis nicht erreichbar: {e}", file=sys.stderr)
        return 1

    if not treffer:
        print(f'Kein Gesetz zu "{args.gesetz}" gefunden.', file=sys.stderr)
        return 1
    if args.suche or len(treffer) > 1:
        for kuerzel, titel in treffer[:50]:
            print(f"{kuerzel:20} {titel}")
        if len(treffer) > 1 and not args.suche:
            print("\nMehrere Treffer – bitte das genaue Kürzel angeben.", file=sys.stderr)
            return 1
        return 0

    kuerzel, titel = treffer[0]
    ziel = Path(args.out) / kuerzel
    ziel.mkdir(parents=True, exist_ok=True)
    print(f"{titel} ({kuerzel})")

    try:
        if args.nur != "pdf":
            dateien = lade_xml(kuerzel, ziel)
            print(f"  XML: {', '.join(dateien)}  ->  {ziel}")
        if args.nur != "xml":
            url = finde_pdf_url(kuerzel)
            if not url:
                print("  PDF: kein Link gefunden", file=sys.stderr)
                return 1
            pdf_pfad = ziel / Path(url).name
            pdf_pfad.write_bytes(abrufen(url))
            print(f"  PDF: {pdf_pfad}")
    except (urllib.error.URLError, zipfile.BadZipFile) as e:
        print(f"Download fehlgeschlagen: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())