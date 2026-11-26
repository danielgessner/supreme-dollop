#!/usr/bin/env python3
"""Konvertiert eine gesetze-im-internet.de-XML (gii-norm DTD) in Markdown für Obsidian."""
import re
import sys
import xml.etree.ElementTree as ET
from collections import Counter

SRC = sys.argv[1]
OUT = sys.argv[2]

WS = re.compile(r'[ \t\r\n]+')          # bewusst ohne \xa0 (geschützte Leerzeichen bleiben erhalten)
INDENT = '    '                          # 4 Spaces = Obsidian-Standard für Einrückung


def clean(s):
    return WS.sub(' ', s).strip(' ')


# --------------------------------------------------------------------------
# Inline-/Blockzerlegung von <P> und <LA> (gemischter Inhalt: Text + <DL> + Resttext)
# --------------------------------------------------------------------------
def inline_piece(el):
    """Text eines Inline-Elements (SUB, B, ...) ohne Tail."""
    if el.tag == 'SUB':
        return '<sub>' + clean(''.join(el.itertext())) + '</sub>'
    if el.tag == 'BR':
        return ' '
    return ''.join(el.itertext())


def split_blocks(el):
    """Zerlegt ein Element in eine Liste aus ('text', str) und ('dl', Element)."""
    blocks, buf = [], el.text or ''

    def flush():
        nonlocal buf
        t = clean(buf)
        if t:
            blocks.append(('text', t))
        buf = ''

    for ch in el:
        if ch.tag == 'DL':
            flush()
            blocks.append(('dl', ch))
            buf = ch.tail or ''
        else:
            buf += inline_piece(ch) + (ch.tail or '')
    flush()
    return blocks


# --------------------------------------------------------------------------
# Listen (<DL><DT>label</DT><DD><LA>…</LA></DD>…)
# --------------------------------------------------------------------------
def render_dl(dl):
    dts = [clean(''.join(c.itertext())) for c in dl if c.tag == 'DT']
    dds = [c for c in dl if c.tag == 'DD']
    assert len(dts) == len(dds), 'DT/DD passen nicht zusammen'

    # Echte Markdown-Nummerierung nur, wenn Labels "1." "2." "3." … lückenlos sind
    nums = [re.fullmatch(r'(\d+)\.', l) for l in dts]
    ordered = all(nums) and all(int(nums[i + 1].group(1)) == int(nums[i].group(1)) + 1
                                for i in range(len(nums) - 1))

    lines = []
    for label, dd in zip(dts, dds):
        la = dd.find('LA')
        blocks = split_blocks(la if la is not None else dd)
        # Im Bullet-Fallback "3." als Text erhalten (sonst würde Markdown eine verschachtelte Nummernliste daraus machen)
        lab = re.sub(r'^(\d+)\.$', r'\1\\.', label)
        marker = f'{label} ' if ordered else f'- {lab} '
        first = True
        for kind, val in blocks:
            if first:
                if kind == 'text':
                    lines.append(marker + val)
                else:                                # Item beginnt direkt mit Unterliste
                    lines.append(marker.rstrip())
                    lines.extend(INDENT + l for l in render_dl(val))
                first = False
            elif kind == 'dl':
                lines.extend(INDENT + l for l in render_dl(val))
            else:                                    # Resttext nach einer Unterliste
                lines.append('')
                lines.append(INDENT + val)
        if first:                                    # leeres Item
            lines.append(marker.rstrip())
    return lines


def render_p(p):
    """<P> → Liste von Zeilen (Absätze durch Leerzeilen getrennt)."""
    out = []
    for kind, val in split_blocks(p):
        if out:
            out.append('')
        if kind == 'text':
            out.append(val)
        else:
            out.extend(render_dl(val))
    return out


def render_body(text_el):
    out = []
    if text_el is None:
        return out
    content = text_el.find('Content')
    if content is None:
        return out
    for p in content.findall('P'):
        lines = render_p(p)
        if lines:
            if out:
                out.append('')
            out.extend(lines)
    return out


# --------------------------------------------------------------------------
# Fußnoten → Obsidian-Callouts
# --------------------------------------------------------------------------
def br_lines(el):
    """Text mit <BR/> als Zeilenumbruch → Liste von Zeilen (Whitespace innerhalb pre bleibt erhalten)."""
    s = el.text or ''
    for ch in el:
        s += '\n' if ch.tag == 'BR' else ''.join(ch.itertext())
        s += ch.tail or ''
    return [l.rstrip() for l in s.split('\n')]


def callout(kind, title, body_lines, fold=''):
    out = [f'> [!{kind}]{fold} {title}'.rstrip()]
    out += [('> ' + l) if l.strip() else '>' for l in body_lines]
    return out


def render_footnotes(fn_el):
    if fn_el is None or len(fn_el) == 0:
        return []
    content = fn_el.find('Content')
    if content is None:
        return []
    note_lines, pre_blocks = [], []
    for p in content.findall('P'):
        pre = p.find('pre')
        if pre is not None:
            ls = br_lines(pre)
            while ls and not ls[0].strip():
                ls.pop(0)
            while ls and not ls[-1].strip():
                ls.pop()
            ls = [l for i, l in enumerate(ls) if l.strip() or (i and ls[i - 1].strip())]
            pre_blocks.append(ls)
        else:
            note_lines += [clean(l) for l in br_lines(p) if clean(l)]
    out = []
    if note_lines:
        body = [l + '  ' for l in note_lines[:-1]] + [note_lines[-1]]      # harter Zeilenumbruch
        out += callout('info', 'Hinweis', body)
    for ls in pre_blocks:
        if out:
            out.append('')
        out += callout('info', 'Hinweise zum Textnachweis und zur Umsetzung von EU-Recht',
                       ['```text'] + ls + ['```'], fold='-')
    return out


# --------------------------------------------------------------------------
# Hauptprogramm
# --------------------------------------------------------------------------
root = ET.parse(SRC).getroot()
norms = root.findall('norm')
meta0 = norms[0].find('metadaten')

jurabk = meta0.findtext('jurabk')
langue = meta0.findtext('langue')
datum = meta0.findtext('ausfertigung-datum')
fund = meta0.find('fundstelle')
fundstelle = f"{fund.findtext('periodikum')} {fund.findtext('zitstelle')}" if fund is not None else ''
y, m, d = datum.split('-')
datum_de = f'{d}.{m}.{y}'
build = root.get('builddate', '')
build_de = f'{build[6:8]}.{build[4:6]}.{build[0:4]}' if len(build) >= 8 else ''

STANDTYP = {'Neuf': 'Neufassung', 'Stand': 'Stand', 'Sonst': 'Sonstiges', 'Hist': 'Historie'}


def norm_enbez(e):
    return re.sub(r'^\(XXXX\)\s*', '', e).strip()


# Überschriften vorab bestimmen (für Inhaltsübersicht-Links)
heading_for_enbez = {}     # '§ 1' -> '§ 1 Verbot …'
gl_headings = []           # [(bez, headingtext)] in Dokumentreihenfolge
for n in norms[1:]:
    mt = n.find('metadaten')
    ge = mt.find('gliederungseinheit')
    if ge is not None:
        bez, tit = ge.findtext('gliederungsbez'), ge.findtext('gliederungstitel')
        gl_headings.append((bez.strip(), f'{bez.strip()} – {clean(tit)}'))
    elif mt.findtext('enbez') and mt.findtext('enbez') != 'Inhaltsübersicht':
        e = norm_enbez(mt.findtext('enbez'))
        t = clean(mt.findtext('titel') or '')
        heading_for_enbez[e] = f'{e} {t}'.strip()

dups = [h for h, c in Counter([h for _, h in gl_headings] + list(heading_for_enbez.values())).items() if c > 1]
if dups:
    print('WARNUNG: doppelte Überschriften:', dups, file=sys.stderr)

out = []

# ---- Frontmatter + Titel + Metadaten ---------------------------------------
out += ['---',
        f'kurztitel: {jurabk}',
        f'titel: {langue}',
        f'ausfertigung: {datum}',
        f'fundstelle: {fundstelle}',
        f'xml-stand: {build[0:4]}-{build[4:6]}-{build[6:8]}',
        'quelle: gesetze-im-internet.de',
        f'tags: [gesetz, {jurabk.lower()}]',
        '---', '',
        f'# {langue} ({jurabk})', '']

meta_lines = [f'**Ausfertigung:** {datum_de}  ', f'**Fundstelle:** {fundstelle}  ']
for sa in meta0.findall('standangabe'):
    typ = STANDTYP.get(sa.findtext('standtyp'), sa.findtext('standtyp'))
    meta_lines.append(f"**{typ}:** {clean(sa.findtext('standkommentar') or '')}  ")
meta_lines[-1] = meta_lines[-1].rstrip()
out += callout('abstract', 'Stand', meta_lines) + ['']

fn0 = render_footnotes(norms[0].find('textdaten/fussnoten'))
if fn0:
    out += fn0 + ['']

# ---- Normen ---------------------------------------------------------------
gl_level = 1                # aktuelle Gliederungsebene (Überschriftenlevel)
gl_iter = iter(gl_headings)
stats = Counter()

for n in norms[1:]:
    mt = n.find('metadaten')
    td = n.find('textdaten')
    enbez = mt.findtext('enbez')
    ge = mt.find('gliederungseinheit')

    if enbez == 'Inhaltsübersicht':
        out += ['## Inhaltsübersicht', '']
        rows = td.find('.//table').iter('row')
        pending = None
        toc = []                     # (tiefe, text, linkziel|None)
        depth_of = {'Teil': 0, 'Kapitel': 1, 'Abschnitt': 2, 'Unterabschnitt': 3}
        cur = -1
        gl_toc = iter(gl_headings)
        for row in rows:
            ents = row.findall('entry')
            # In der Inhaltsübersicht sind geschützte Leerzeichen nur Layout-Füllung
            txt = [clean(''.join(e.itertext()).replace('\xa0', ' ')) for e in ents]
            if len(ents) == 1:
                t = txt[0]
                if not t:
                    continue
                mm = re.match(r'^(Teil|Kapitel|Abschnitt|Unterabschnitt)\b', t)
                if mm and re.fullmatch(r'\S+ \S+', t):      # z. B. "Kapitel 2"
                    pending = t
                elif pending:
                    bez, head = next(gl_toc)
                    assert bez == pending, (bez, pending)
                    cur = depth_of[bez.split()[0]]
                    toc.append((cur, head, head))
                    pending = None
                else:
                    raise SystemExit(f'Unerwartete Inhaltsübersicht-Zeile: {t!r}')
            elif len(ents) == 2:
                num, tit = txt
                key = norm_enbez(num)
                head = heading_for_enbez.get(key)
                if head is None:
                    print(f'WARNUNG: kein Link-Ziel für {num!r}', file=sys.stderr)
                toc.append((cur + 1, f'{num} {tit}'.strip(), head))
        for depth, text, target in toc:
            link = f'[[#{target}]]' if target else text
            out.append(f'{INDENT * depth}- {link}')
        out.append('')
        stats['toc'] = len(toc)
        continue

    if ge is not None:
        bez, head = next(gl_iter)
        level = len(ge.findtext('gliederungskennzahl')) // 3 + 1
        gl_level = level
        out += [f"{'#' * min(level, 6)} {head}", '']
        stats['gliederung'] += 1
    elif enbez:
        e = norm_enbez(enbez)
        level = min(gl_level + 1, 6)
        out += [f"{'#' * level} {heading_for_enbez[e]}", '']
        stats['paragraph'] += 1
    else:
        raise SystemExit('Norm ohne enbez/gliederung gefunden')

    fn = render_footnotes(td.find('fussnoten')) if td is not None else []
    if fn:
        out += fn + ['']
        stats['fussnote'] += 1
    body = render_body(td.find('text')) if td is not None else []
    if body:
        out += body + ['']

# überzählige Leerzeilen entfernen
md = '\n'.join(out)
md = re.sub(r'\n{3,}', '\n\n', md).rstrip('\n') + '\n'

with open(OUT, 'w', encoding='utf-8') as f:
    f.write(md)

print(dict(stats), f'{len(md):,} Zeichen, {md.count(chr(10)):,} Zeilen', file=sys.stderr)