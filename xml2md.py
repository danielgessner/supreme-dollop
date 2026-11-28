#!/usr/bin/env python3
"""Konvertiert XML von gesetze-im-internet.de (GiI-Norm.dtd) in Markdown für Obsidian.

Aufruf:
    python3 gii2md.py EINGABE.xml AUSGABE.md [--toc full|gliederung|none]

--toc full         Inhaltsübersicht mit Gliederung und allen Paragraphen (Standard)
--toc gliederung   Inhaltsübersicht nur mit Gliederungsebenen (sinnvoll bei sehr großen Gesetzen wie dem BGB)
--toc none         keine Inhaltsübersicht (Obsidian zeigt die Struktur ohnehin in der Gliederungsansicht)

Die Inhaltsübersicht wird aus den tatsächlichen Überschriften erzeugt und nicht aus der XML-Tabelle bzw.
dem TOC-Element der Quelle übernommen. Dadurch ist sie unabhängig vom Aufbau der jeweiligen Datei
und alle Wikilinks sind garantiert gültig.
"""
import argparse
import json
import re
import sys
import xml.etree.ElementTree as ET
from collections import Counter

INDENT = '    '                     # 4 Spaces = Obsidian-Standard für Einrückung
SEP = '\u2028'                      # interner Marker für <BR/> im Fließtext (wird zu hartem Zeilenumbruch)
WS = re.compile(r'[ \t\r\n]+')      # bewusst ohne \xa0: geschützte Leerzeichen bleiben erhalten
UNKNOWN = Counter()                 # unbekannte Elemente werden gezählt und am Ende gemeldet
TOP_LEVEL = re.compile(r'^(Anlage|Anhang|Schlussformel|Unterschrift)', re.I)
STANDTYP = {'Neuf': 'Neufassung', 'Stand': 'Stand', 'Sonst': 'Sonstiges', 'Hist': 'Historie'}


# --------------------------------------------------------------------------
# Text-Helfer
# --------------------------------------------------------------------------
def clean(s):
    return WS.sub(' ', s).strip(' ')


def esc(s):
    """Markdown-/Obsidian-Sonderzeichen in Rohtext entschärfen (im GWB kommen keine vor)."""
    s = re.sub(r'([\\`*_\[\]$~])', r'\\\1', s)
    s = s.replace('<', '&lt;')
    s = re.sub(r'(?<!\S)#(?=\S)', r'\\#', s)          # #wort wäre in Obsidian ein Tag
    return s.replace('==', r'\=\=').replace('%%', r'\%\%')


def protect_start(t):
    """Absatzanfänge, die Markdown als Liste/Zitat/Überschrift deuten würde, schützen."""
    m = re.match(r'^(\d+)([.)])(\s|$)', t)
    if m:
        return t[:len(m.group(1))] + '\\' + t[len(m.group(1)):]
    if t[:1] in '-+>' or re.match(r'#{1,6}(\s|$)', t):
        return '\\' + t
    return t


def plain(el):
    """Reiner Text eines Elements (BR = Leerzeichen), ohne Markdown-Auszeichnung."""
    if el is None:
        return ''
    parts = []

    def walk(e):
        parts.append(e.text or '')
        for c in e:
            parts.append(' ' if c.tag == 'BR' else '')
            if c.tag != 'BR':
                walk(c)
            parts.append(c.tail or '')

    walk(el)
    return clean(''.join(parts))


def wrap(op, cl, inner):
    """Auszeichnung um inner legen; Leerzeichen am Rand bleiben außerhalb (sonst ungültiges Markdown)."""
    core = inner.strip(' ')
    if not core:
        return inner
    return inner[:len(inner) - len(inner.lstrip(' '))] + op + core + cl + inner[len(inner.rstrip(' ')):]


def yq(s):
    """YAML-Wert, nur bei Bedarf in Anführungszeichen."""
    if (s == '' or s.lower() in ('null', 'true', 'false', 'yes', 'no', '~')
            or re.search(r':(\s|$)|\s#|^[-?:,\[\]{}#&*!|>\'"%@`]|^\s|\s$', s)):
        return json.dumps(s, ensure_ascii=False)
    return s


def norm_enbez(e):
    return re.sub(r'^\(XXXX\)\s*', '', e).strip()


# --------------------------------------------------------------------------
# Inline-Elemente
# --------------------------------------------------------------------------
def inline_text(el):
    parts = [esc(el.text or '')]
    for ch in el:
        parts.append(inline_child(ch))
        parts.append(esc(ch.tail or ''))
    return ''.join(parts)


def inline_child(ch):
    t = ch.tag
    if t == 'B':
        return wrap('**', '**', inline_text(ch))
    if t in ('I', 'SP'):
        return wrap('*', '*', inline_text(ch))
    if t == 'U':
        return wrap('<u>', '</u>', inline_text(ch))
    if t in ('SUB', 'SUP'):
        return f'<{t.lower()}>' + esc(plain(ch)) + f'</{t.lower()}>'
    if t == 'BR':
        return SEP
    if t == 'FnR':
        return f"[^{ch.get('ID')}]"
    if t == 'QuoteL':
        return '„'
    if t == 'QuoteR':
        return '“'
    if t in ('IMG', 'FILE'):
        UNKNOWN[f'{t} (nur als Platzhalter)'] += 1
        return f"*[{'Abbildung' if t == 'IMG' else 'Datei'}: {esc(ch.get('SRC', ''))}]*"
    if t in ('Split', 'ABWFORMAT', 'FnArea', 'AttArea', 'Accolade'):
        return ''
    if t in ('F', 'small', 'NB', 'noindex', 'Citation', 'kommentar'):
        return inline_text(ch)
    if t in ('DL', 'table', 'pre', 'P', 'Content', 'TOC', 'Revision'):
        UNKNOWN[f'Blockelement {t} in Inline-Element (als Text)'] += 1
        return esc(plain(ch))
    UNKNOWN[t] += 1
    return inline_text(ch)


# --------------------------------------------------------------------------
# Blockstruktur: Element → [('text', str) | ('dl'|'table'|'pre', Element)]
# --------------------------------------------------------------------------
BLOCKS = {'DL': 'dl', 'table': 'table', 'pre': 'pre'}
CONTAINERS = {'P', 'Content', 'TOC', 'Revision', 'Title', 'Subtitle', 'Ident'}


def blocks_of(el):
    blocks, buf = [], []

    def flush():
        t = norm_sep(clean(''.join(buf)))
        buf.clear()
        if t:
            blocks.append(('text', t))

    def feed(e):
        buf.append(esc(e.text or ''))
        for ch in e:
            if ch.tag in BLOCKS:
                flush()
                blocks.append((BLOCKS[ch.tag], ch))
            elif ch.tag == 'noindex':                    # reiner Suchindex-Marker: Inhalt (auch Listen) durchreichen
                feed(ch)
            elif ch.tag in CONTAINERS:
                flush()
                sub = blocks_of(ch)
                if ch.tag in ('Title', 'Subtitle', 'Ident'):
                    sub = [(k, wrap('**', '**', v)) if k == 'text' else (k, v) for k, v in sub]
                blocks.extend(sub)
            else:
                buf.append(inline_child(ch))
            buf.append(esc(ch.tail or ''))

    feed(el)
    flush()
    return blocks


def norm_sep(t):
    """Leerraum um Zeilenumbrüche entfernen, führende/nachgestellte Umbrüche streichen, Mehrfachumbrüche auf einen Absatzwechsel reduzieren."""
    if SEP not in t:
        return t
    segs = [x.strip(' ') for x in t.split(SEP)]
    while segs and not segs[0]:
        segs.pop(0)
    while segs and not segs[-1]:
        segs.pop()
    segs = [x for i, x in enumerate(segs) if x or (i and segs[i - 1])]
    return SEP.join(segs)


def text_lines(val):
    """Text mit Umbruch-Markern → Markdown-Zeilen (harter Umbruch = zwei Leerzeichen am Zeilenende)."""
    segs = val.split(SEP)
    return [x + ('  ' if x and i < len(segs) - 1 and segs[i + 1] else '') for i, x in enumerate(segs)]


def ind(lines):
    return [(INDENT + l) if l else '' for l in lines]


def block_lines(kind, el):
    if kind == 'dl':
        return render_dl(el)
    if kind == 'table':
        return render_table(el)
    if kind == 'note':
        return render_note(el)
    return ['```text'] + pre_lines(el) + ['```']


def render_blocks(blocks):
    out = []
    for kind, val in blocks:
        if out:
            out.append('')
        if kind == 'text':
            ls = text_lines(val)
            out += [protect_start(ls[0])] + ls[1:]
        else:
            out += block_lines(kind, val)
    return out


# --------------------------------------------------------------------------
# Listen (<DL><DT>label</DT><DD><LA>…</LA></DD>…)
# --------------------------------------------------------------------------
def render_item(marker, blocks):
    if not blocks:
        return [marker.rstrip()]
    lines, first = [], True
    for kind, val in blocks:
        if first:
            first = False
            if kind == 'text':
                ls = text_lines(val)
                lines.append(marker + ls[0])
                lines += ind(ls[1:])
            else:                                    # Item beginnt direkt mit Unterliste/Tabelle/Code
                lines.append(marker.rstrip())
                if kind != 'dl':
                    lines.append('')
                lines += ind(block_lines(kind, val))
        elif kind == 'text':                         # Resttext nach einer Unterliste
            lines += [''] + ind(text_lines(val))
        elif kind == 'dl':
            lines += ind(block_lines(kind, val))
        else:
            lines += [''] + ind(block_lines(kind, val))
    return lines


def render_dl(dl):
    dts = [plain(c) for c in dl if c.tag == 'DT']
    dds = [c for c in dl if c.tag == 'DD']
    if len(dts) != len(dds):
        UNKNOWN['DT/DD-Paare passen nicht zusammen'] += 1

    # Echte Markdown-Nummerierung nur, wenn Labels "1." "2." "3." … lückenlos sind
    nums = [re.fullmatch(r'(\d+)\.', l) for l in dts]
    ordered = bool(nums) and all(nums) and all(
        int(nums[i + 1].group(1)) == int(nums[i].group(1)) + 1 for i in range(len(nums) - 1))

    lines = []
    for label, dd in zip(dts, dds):
        blocks = []
        for c in dd:
            if c.tag in ('LA', 'Revision'):
                blocks += blocks_of(c)
        if ordered:
            marker = f'{label} '
        else:
            # "3." bzw. "1)" als Text erhalten (sonst würde Markdown eine verschachtelte Nummernliste daraus machen)
            lab = re.sub(r'^(\d+)([.)])$', r'\1\\\2', label) if re.fullmatch(r'\d+[.)]', label) else esc(label)
            marker = '- ' + (lab + ' ' if lab else '')
        lines += render_item(marker, blocks)
    return lines


def flatten_dl(dl):
    dts = [plain(c) for c in dl if c.tag == 'DT']
    out = []
    for label, dd in zip(dts, [c for c in dl if c.tag == 'DD']):
        txt = []
        for c in dd:
            for k, v in blocks_of(c):
                txt.append(v.replace(SEP, '<br>') if k == 'text' else flatten_dl(v) if k == 'dl' else esc(plain(v)))
        out.append((esc(label) + ' ' + ' '.join(txt)).strip())
    return '<br>'.join(out)


# --------------------------------------------------------------------------
# Tabellen (CALS) → Markdown-Tabellen
# --------------------------------------------------------------------------
def table_cell(entry):
    parts = []
    for kind, val in blocks_of(entry):
        if kind == 'text':
            parts.append(val.replace(SEP, '<br>'))
        elif kind == 'dl':
            parts.append(flatten_dl(val))
        else:
            parts.append(esc(plain(val)))
    return '<br>'.join(parts).replace('|', '\\|')


def render_table(tbl):
    out = []
    title = tbl.find('Title')
    if title is not None and plain(title):
        out += [wrap('**', '**', esc(plain(title))), '']
    for tg in tbl.findall('tgroup'):
        colspecs = tg.findall('colspec')
        names = {(cs.get('colname') or f'col{i + 1}'): i for i, cs in enumerate(colspecs)}
        spans = {s.get('spanname'): (s.get('namest'), s.get('nameend')) for s in tg.findall('spanspec')}
        ncols = int(tg.get('cols') or 0) or len(colspecs)
        occupied = {}                                  # Spalte -> Zeilen, die noch von morerows belegt sind

        def idx(nm):
            if nm in names:
                return names[nm]
            m = re.search(r'(\d+)$', nm or '')
            return int(m.group(1)) - 1 if m else 0

        def rows_of(sec):
            res = []
            for row in sec.findall('row'):
                skip = {c for c, v in occupied.items() if v > 0}
                for c in skip:
                    occupied[c] -= 1
                grid, col = {}, 0
                for e in row.findall('entry'):
                    while col in skip:
                        grid[col] = ''
                        col += 1
                    st = en = None
                    if e.get('spanname') in spans:
                        st, en = spans[e.get('spanname')]
                    elif e.get('namest') and e.get('nameend'):
                        st, en = e.get('namest'), e.get('nameend')
                    elif e.get('colname'):
                        st = en = e.get('colname')
                    span = 1
                    if st is not None:
                        col = max(col, idx(st))
                        span = max(1, idx(en) - idx(st) + 1)
                    txt = table_cell(e)
                    for c in range(col, col + span):
                        grid[c] = txt if c == col else ''
                    mr = int(e.get('morerows') or 0)
                    if mr:
                        for c in range(col, col + span):
                            occupied[c] = mr
                    col += span
                for c in skip:
                    grid.setdefault(c, '')
                width = max(ncols, (max(grid) + 1) if grid else 0)
                res.append([grid.get(c, '') for c in range(width)])
            return res

        head, body = [], []
        for sec in tg:
            if sec.tag == 'thead':
                head += rows_of(sec)
            elif sec.tag in ('tbody', 'tfoot'):
                body += rows_of(sec)
        rows = head + body
        if not rows:
            continue
        w = max(len(r) for r in rows)
        rows = [r + [''] * (w - len(r)) for r in rows]

        def line(cells):
            return '| ' + ' | '.join(c or ' ' for c in cells) + ' |'

        # Markdown braucht eine Kopfzeile: thead, sonst die erste Zeile
        out += [line(rows[0]), '| ' + ' | '.join(['---'] * w) + ' |'] + [line(r) for r in rows[1:]] + ['']
    while out and not out[-1]:
        out.pop()
    return out


# --------------------------------------------------------------------------
# vorformatierter Text, Callouts, Fußnoten
# --------------------------------------------------------------------------
def br_lines(el):
    """Text mit <BR/> als Zeilenumbruch → Zeilen (Whitespace innerhalb pre bleibt erhalten)."""
    s = el.text or ''
    for ch in el:
        s += '\n' if ch.tag == 'BR' else ''.join(ch.itertext())
        s += ch.tail or ''
    return [l.rstrip() for l in s.split('\n')]


def pre_lines(pre):
    ls = br_lines(pre)
    while ls and not ls[0].strip():
        ls.pop(0)
    while ls and not ls[-1].strip():
        ls.pop()
    return [l for i, l in enumerate(ls) if l.strip() or (i and ls[i - 1].strip())]


def callout(kind, title, body_lines, fold=''):
    out = [f'> [!{kind}]{fold} {title}'.rstrip()]
    out += [('> ' + l) if l.strip() else '>' for l in body_lines]
    return out


def render_footnotes(fn_el):
    """<fussnoten> (Hinweise zur Anwendung, EU-Recht, …) → Callouts."""
    if fn_el is None or len(fn_el) == 0:
        return []
    content = fn_el.find('Content')
    if content is None:
        return []
    note_lines, pre_blocks = [], []
    for p in content.findall('P'):
        if p.find('pre') is not None:
            # Vorformatierter Block UND der Text davor/danach (z. B. Hinweis zum Inkrafttreten), in Dokumentreihenfolge
            parts = []

            def add_text(t):
                t = clean(t or '')
                if t:
                    parts.append(('text', esc(t)))

            add_text(p.text)
            for ch in p:
                if ch.tag == 'pre':
                    parts.append(('code', pre_lines(ch)))
                elif ch.tag != 'BR':
                    add_text(''.join(ch.itertext()))
                add_text(ch.tail)
            pre_blocks.append(parts)
        else:
            note_lines += [esc(clean(l)) for l in br_lines(p) if clean(l)]
    out = []
    if note_lines:
        body = [l + '  ' for l in note_lines[:-1]] + [note_lines[-1]]      # harter Zeilenumbruch
        out += callout('info', 'Hinweis', body)
    for parts in pre_blocks:
        lines = []
        for kind, val in parts:
            lines += ['```text'] + val + ['```'] if kind == 'code' else [val]
        if out:
            out.append('')
        out += callout('info', 'Hinweise zum Textnachweis und zur Umsetzung von EU-Recht', lines, fold='-')
    return out


def render_note(fn):
    """<Footnote> (z. B. "Amtlicher Hinweis: Diese Vorschrift dient der Umsetzung …") → Callout."""
    blocks = blocks_of(fn)
    title = 'Hinweis'
    if blocks and blocks[0][0] == 'text':
        m = re.match(r'\*\*([^*]{3,40}?):?\*\*\s*', blocks[0][1])    # fetter Vorspann wird zum Callout-Titel
        if m:
            title = m.group(1)
            rest = blocks[0][1][m.end():]
            blocks = ([('text', rest)] if rest else []) + blocks[1:]
    return callout('info', title, render_blocks(blocks))


FNREF = re.compile(r'\[\^([^\]]+)\]')


def render_body(text_el):
    if text_el is None:
        return []
    blocks = []
    for ch in text_el:
        if ch.tag in ('Content', 'TOC'):
            blocks += blocks_of(ch)
    fns = text_el.find('Footnotes')
    fmap = {f.get('ID'): f for f in fns.findall('Footnote')} if fns is not None else {}

    # Absatz, der nur aus Fußnotenverweis(en) besteht → Hinweis-Callout an dieser Stelle;
    # Verweis mitten im Text → Markdown-Fußnote; nicht referenzierte Fußnote (z. B. Verweis im Gliederungstitel) → Callout vorweg
    seen, inline_ids, out_blocks = set(), [], []
    for kind, val in blocks:
        if kind == 'text':
            ids = FNREF.findall(val)
            seen.update(ids)
            if ids and re.fullmatch(r'(\[\^[^\]]+\])+', val) and all(i in fmap for i in ids):
                out_blocks += [('note', fmap[i]) for i in ids]
                continue
            inline_ids += [i for i in ids if i in fmap]
        out_blocks.append((kind, val))
    lead = [('note', f) for i, f in fmap.items() if i not in seen]
    lines = render_blocks(lead + out_blocks)

    defs = []
    for i in dict.fromkeys(inline_ids):
        txt = ' '.join(v.replace(SEP, ' ') if k == 'text' else esc(plain(v)) for k, v in blocks_of(fmap[i]))
        defs.append(f'[^{i}]: {txt}')
    if defs:
        lines += ([''] if lines else []) + defs
    return lines


# --------------------------------------------------------------------------
# Überschriften, Gliederung, Inhaltsübersicht
# --------------------------------------------------------------------------
def linkable(t):
    """Obsidian ersetzt # | ^ : % [ ] in Überschrift-Links durch Leerzeichen."""
    return clean(re.sub(r'[#|^:%\[\]]', ' ', t))


def analyse(norms, toc_mode, doc_title):
    """Erste Runde mit H1-Titel (top=2). Reichen sechs Ebenen nicht, entfällt der H1-Titel (top=1)."""
    for top in (2, 1):
        heads, n_dups, too_deep = _analyse(norms, toc_mode, doc_title, top)
        if too_deep == 0:
            break
    return heads, n_dups, too_deep, top


def _analyse(norms, toc_mode, doc_title, top):
    heads, gl_stack, too_deep = [], [], 0
    for n in norms[1:]:
        mt = n.find('metadaten')
        enbez = norm_enbez(plain(mt.find('enbez')))
        ge = mt.find('gliederungseinheit')
        h = {'norm': n, 'kind': 'plain', 'text': '', 'level': top, 'indent': 0}
        if enbez.lower() == 'inhaltsübersicht':
            h.update(kind='toc', text='Inhaltsübersicht')
        elif ge is not None:
            kz = plain(ge.find('gliederungskennzahl'))
            while gl_stack and not (kz.startswith(gl_stack[-1]) and len(kz) > len(gl_stack[-1])):
                gl_stack.pop()
            gl_stack.append(kz)
            depth = len(gl_stack)
            text = ' – '.join(x for x in (plain(ge.find('gliederungsbez')), plain(ge.find('gliederungstitel'))) if x)
            too_deep += depth + top - 1 > 6
            h.update(kind='gl', text=text or kz, level=min(depth + top - 1, 6), indent=depth - 1)
        else:
            text = ' '.join(x for x in (enbez, plain(mt.find('titel'))) if x)
            if text:
                if TOP_LEVEL.match(enbez):
                    gl_stack.clear()
                too_deep += len(gl_stack) + top > 6
                h.update(kind='norm', text=text, level=min(len(gl_stack) + top, 6), indent=len(gl_stack))
        heads.append(h)

    # Überschriftenbaum wie in Obsidian nachbilden, um doppelte Überschriften per Pfad eindeutig zu verlinken
    stack = [(1, doc_title)] if top == 2 else []
    for h in heads:
        if h['kind'] == 'plain' or (h['kind'] == 'toc' and toc_mode == 'none'):
            continue
        while stack and stack[-1][0] >= h['level']:
            stack.pop()
        h['anc'] = [linkable(t) for _, t in stack]
        h['link'] = linkable(h['text'])
        stack.append((h['level'], h['text']))
    linked = [h for h in heads if 'link' in h]
    cnt = Counter(h['link'] for h in linked)
    for h in linked:
        s = h['link']
        if cnt[s] == 1:
            h['wikilink'] = f"[[#{s}]]" if s == h['text'] else f"[[#{s}|{h['text']}]]"
            continue
        group = [x for x in linked if x['link'] == s]
        path = h['anc'] + [s]
        for k in range(1, len(h['anc']) + 1):
            if sum(1 for x in group if x['anc'][-k:] == h['anc'][-k:]) == 1:
                path = h['anc'][-k:] + [s]
                break
        h['wikilink'] = '[[#' + '#'.join(path) + '|' + h['text'] + ']]'
    return heads, sum(1 for c in cnt.values() if c > 1), too_deep


def build_toc(heads, mode):
    sel = [h for h in heads if h['kind'] in ('gl', 'norm')]
    if mode == 'gliederung' and any(h['kind'] == 'gl' for h in sel):
        sel = [h for h in sel if h['kind'] == 'gl']
    return [f"{INDENT * h['indent']}- {h['wikilink']}" for h in sel]


# --------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('src')
    ap.add_argument('out')
    ap.add_argument('--toc', choices=['full', 'gliederung', 'none'], default='full')
    args = ap.parse_args()

    root = ET.parse(args.src).getroot()
    norms = root.findall('norm')
    if not norms:
        sys.exit('Keine <norm>-Elemente gefunden – ist das eine GiI-Norm-XML?')
    n0 = norms[0]
    meta0 = n0.find('metadaten')

    jurabk = plain(meta0.find('jurabk'))
    langue = plain(meta0.find('langue')) or plain(meta0.find('kurzue')) or jurabk
    doc_title = f'{langue} ({jurabk})' if jurabk and jurabk != langue else langue

    datum = plain(meta0.find('ausfertigung-datum'))
    m = re.fullmatch(r'(\d{4})-(\d{2})-(\d{2})', datum)
    datum_de = f'{m.group(3)}.{m.group(2)}.{m.group(1)}' if m else datum
    fundstellen = [f"{plain(f.find('periodikum'))} {plain(f.find('zitstelle'))}".strip()
                   for f in meta0.findall('fundstelle')]
    fundstelle = '; '.join(x for x in fundstellen if x)
    build = root.get('builddate') or n0.get('builddate') or ''

    heads, n_dups, too_deep, top = analyse(norms, args.toc, doc_title)

    out = ['---']
    out.append(f'kurztitel: {yq(jurabk)}')
    out.append(f'titel: {yq(langue)}')
    if datum:
        out.append(f'ausfertigung: {yq(datum)}')
    if fundstelle:
        out.append(f'fundstelle: {yq(fundstelle)}')
    if len(build) >= 8:
        out.append(f'xml-stand: {build[0:4]}-{build[4:6]}-{build[6:8]}')
    out.append('quelle: gesetze-im-internet.de')
    tag = re.sub(r'[^a-z0-9_-]+', '-', jurabk.lower()).strip('-')
    out.append(f"tags: [gesetz{', ' + tag if tag else ''}]")
    out += ['---', ''] + ([f'# {esc(doc_title)}', ''] if top == 2 else [])

    meta_lines = []
    if datum_de:
        meta_lines.append(f'**Ausfertigung:** {datum_de}  ')
    if fundstelle:
        meta_lines.append(f'**Fundstelle:** {esc(fundstelle)}  ')
    for sa in meta0.findall('standangabe'):
        typ = plain(sa.find('standtyp'))
        meta_lines.append(f"**{STANDTYP.get(typ, typ)}:** {esc(plain(sa.find('standkommentar')))}  ")
    if meta_lines:
        meta_lines[-1] = meta_lines[-1].rstrip()
        out += callout('abstract', 'Stand' if top == 2 else f'{esc(doc_title)} – Stand', meta_lines) + ['']

    td0 = n0.find('textdaten')
    if td0 is not None:
        fn0 = render_footnotes(td0.find('fussnoten'))
        if fn0:
            out += fn0 + ['']
        body0 = render_body(td0.find('text'))
        if body0:
            out += body0 + ['']

    stats = Counter()
    for h in heads:
        n, kind = h['norm'], h['kind']
        td = n.find('textdaten')
        if kind == 'toc':
            if args.toc != 'none':
                out += [f"{'#' * h['level']} {h['text']}", ''] + build_toc(heads, args.toc) + ['']
                stats['toc'] = len(build_toc(heads, args.toc))
            continue
        if kind != 'plain':
            out += [f"{'#' * h['level']} {esc(h['text'])}", '']
            stats['gliederung' if kind == 'gl' else 'paragraph'] += 1
        if td is None:
            continue
        fn = render_footnotes(td.find('fussnoten'))
        if fn:
            out += fn + ['']
            stats['fussnote'] += 1
        body = render_body(td.find('text'))
        if body:
            out += body + ['']

    md = re.sub(r'\n{3,}', '\n\n', '\n'.join(out)).rstrip('\n') + '\n'
    with open(args.out, 'w', encoding='utf-8') as f:
        f.write(md)

    print(dict(stats), f'{len(md):,} Zeichen, {md.count(chr(10)):,} Zeilen', file=sys.stderr)
    if n_dups:
        print(f'Info: {n_dups} Überschriftentexte kommen mehrfach vor – Links dafür nutzen den Überschriftenpfad '
              f'([[#Eltern#Überschrift|Anzeigetext]]).', file=sys.stderr)
    if top == 1:
        print('Info: Die Gliederung ist zu tief für sechs Überschriftenebenen plus Titel – die H1-Titelzeile entfällt, '
              'die oberste Gliederungsebene ist H1 (der Titel steht im Stand-Callout und im Frontmatter).', file=sys.stderr)
    if too_deep:
        print(f'Hinweis: {too_deep} Überschriften liegen tiefer als Ebene 6 und wurden auf H6 begrenzt '
              f'(Markdown kennt nur sechs Ebenen).', file=sys.stderr)
    if UNKNOWN:
        print('Hinweis, besondere Elemente:', dict(UNKNOWN), file=sys.stderr)


if __name__ == '__main__':
    main()