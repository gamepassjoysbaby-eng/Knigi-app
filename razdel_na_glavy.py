# -*- coding: utf-8 -*-
"""
Нарезка книг на главы / песни / части или на куски по числу символов.
Pydroid 3 (Android). Только стандартная библиотека Python.

Читает:   txt, md, fb2, fb2.zip, epub, docx, html/htm, pdf (нужен pip install pypdf)
Пишет:    txt, fb2, epub, docx, html, md

Как работает конвертация: книга читается в простую «нейтральную» модель
(заголовки + абзацы текста), её режем и записываем в любой формат.
Курсив/жирный/картинки при этом не переносятся — только текст и заголовки.
"""
import os
import re
import sys
import time
import uuid
import zipfile
import posixpath
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from html.parser import HTMLParser
from urllib.parse import unquote
from xml.sax.saxutils import escape

# ----------------------------------------------------------------------------
# Модель книги
# ----------------------------------------------------------------------------


@dataclass
class Block:
    kind: str          # 'h' — заголовок, 'p' — абзац (пустой text = пустая строка)
    text: str
    level: int = 1     # уровень заголовка (1 — самый крупный)


@dataclass
class Book:
    title: str = ""
    author: str = ""
    lang: str = "ru"
    blocks: list = field(default_factory=list)
    raw_lines: bool = False   # True: абзац = строка исходного txt/pdf


BOOK_EXTS = ('.txt', '.md', '.fb2', '.zip', '.epub', '.docx',
             '.html', '.htm', '.xhtml', '.pdf')

_BAD_XML = re.compile('[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]')


def x(s):
    """Экранирование текста для XML/HTML."""
    return escape(_BAD_XML.sub('', s))


def is_book(name):
    return name.lower().endswith(BOOK_EXTS) and not name.startswith('.')


def stem_of(path):
    name = os.path.basename(path)
    low = name.lower()
    if low.endswith('.fb2.zip'):
        return name[:-8]
    return os.path.splitext(name)[0]


# ----------------------------------------------------------------------------
# Чтение форматов
# ----------------------------------------------------------------------------

def decode_bytes(data):
    if data.startswith((b'\xff\xfe', b'\xfe\xff')):
        return data.decode('utf-16', errors='replace')
    try:
        return data.decode('utf-8-sig')
    except UnicodeDecodeError:
        pass
    try:
        return data.decode('cp1251')
    except UnicodeDecodeError:
        return data.decode('cp1251', errors='replace')


def _local(tag):
    return tag.rsplit('}', 1)[-1] if isinstance(tag, str) else ''


def _text(el):
    return ' '.join(''.join(el.itertext()).split())


def read_text_file(path, markdown=False):
    text = decode_bytes(open(path, 'rb').read())
    book = Book(title=stem_of(path), raw_lines=True)
    for ln in text.replace('\r\n', '\n').replace('\r', '\n').split('\n'):
        ln = ln.strip()
        m = re.match(r'^(#{1,6})\s+(.+)$', ln) if markdown else None
        if m:
            book.blocks.append(Block('h', m.group(2).strip(), len(m.group(1))))
        else:
            book.blocks.append(Block('p', ln))
    return book


def read_fb2_bytes(data):
    try:
        root = ET.fromstring(data)
    except ET.ParseError:
        s = re.sub(r'^\s*<\?xml[^>]*\?>', '', decode_bytes(data))
        s = re.sub(r'&(?!(?:amp|lt|gt|quot|apos|#\d+|#x[0-9a-fA-F]+);)', '&amp;', s)
        root = ET.fromstring(s)

    book = Book()
    for ti in root.iter():
        if _local(ti.tag) == 'title-info':
            for ch in ti:
                n = _local(ch.tag)
                if n == 'book-title':
                    book.title = _text(ch)
                elif n == 'lang':
                    book.lang = _text(ch) or 'ru'
                elif n == 'author' and not book.author:
                    parts = [_text(a) for a in ch
                             if _local(a.tag) in ('first-name', 'middle-name', 'last-name')
                             and _text(a)]
                    book.author = ' '.join(parts)
            break

    def walk(el, depth, inner):
        for ch in el:
            n = _local(ch.tag)
            if n == 'section':
                walk(ch, depth + 1, False)
            elif n == 'title':
                lines = [_text(p) for p in ch if _text(p)] or ([_text(ch)] if _text(ch) else [])
                if lines:
                    t = ' '.join(lines)
                    if inner:
                        book.blocks.append(Block('p', t))
                    else:
                        book.blocks.append(Block('h', t, max(depth, 1)))
            elif n in ('p', 'subtitle', 'text-author', 'v'):
                t = _text(ch)
                if t:
                    book.blocks.append(Block('p', t))
            elif n in ('epigraph', 'cite', 'poem', 'stanza', 'annotation'):
                walk(ch, depth, True)

    for body in root:
        if _local(body.tag) == 'body' and body.get('name') not in ('notes', 'comments'):
            walk(body, 0, False)
    return book


class _HTMLBlocks(HTMLParser):
    BLOCK = {'p', 'div', 'br', 'li', 'tr', 'blockquote', 'section', 'article',
             'pre', 'table', 'ul', 'ol', 'dd', 'dt', 'hr', 'body'}
    HEADS = {'h1', 'h2', 'h3', 'h4', 'h5', 'h6'}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.blocks, self.buf = [], []
        self.skip, self.level = 0, 0
        self.title, self.in_title = '', False

    def handle_starttag(self, tag, attrs):
        if tag in ('script', 'style'):
            self.skip += 1
        elif tag == 'title':
            self.in_title = True
        elif tag in self.HEADS:
            self.flush()
            self.level = int(tag[1])
        elif tag in self.BLOCK:
            self.flush()

    def handle_endtag(self, tag):
        if tag in ('script', 'style'):
            self.skip = max(0, self.skip - 1)
        elif tag == 'title':
            self.in_title = False
        elif tag in self.HEADS:
            self.flush()
            self.level = 0
        elif tag in self.BLOCK:
            self.flush()

    def handle_data(self, d):
        if self.skip:
            return
        if self.in_title:
            self.title += d
        else:
            self.buf.append(d)

    def flush(self):
        t = ' '.join(''.join(self.buf).split())
        self.buf = []
        if t:
            self.blocks.append(Block('h', t, self.level) if self.level else Block('p', t))


def html_to_blocks(text):
    p = _HTMLBlocks()
    p.feed(text)
    p.close()
    p.flush()
    return p.blocks, ' '.join(p.title.split())


def read_html(path):
    blocks, title = html_to_blocks(decode_bytes(open(path, 'rb').read()))
    return Book(title=title or stem_of(path), blocks=blocks)


def read_epub(path):
    z = zipfile.ZipFile(path)
    names = set(z.namelist())
    cont = ET.fromstring(z.read('META-INF/container.xml'))
    opf_path = next(e.get('full-path') for e in cont.iter() if _local(e.tag) == 'rootfile')
    opf = ET.fromstring(z.read(opf_path))
    base = posixpath.dirname(opf_path)

    book = Book()
    manifest = {}
    for e in opf.iter():
        n = _local(e.tag)
        if n == 'item':
            manifest[e.get('id')] = (e.get('href') or '', e.get('media-type') or '',
                                     e.get('properties') or '')
        elif n == 'title' and not book.title:
            book.title = _text(e)
        elif n == 'creator' and not book.author:
            book.author = _text(e)
        elif n == 'language' and _text(e):
            book.lang = _text(e)

    count = 0
    for e in opf.iter():
        if _local(e.tag) != 'itemref':
            continue
        href, mt, props = manifest.get(e.get('idref'), ('', '', ''))
        if not href or 'html' not in mt or 'nav' in props.split():
            continue
        full = posixpath.normpath(posixpath.join(base, unquote(href.split('#')[0])))
        if full not in names:
            continue
        blocks, title = html_to_blocks(decode_bytes(z.read(full)))
        size = sum(len(b.text) for b in blocks)
        if not any(b.kind == 'h' for b in blocks) and size >= 200:
            count += 1
            blocks.insert(0, Block('h', title or f"Раздел {count}", 1))
        book.blocks.extend(blocks)
    return book


def read_docx(path):
    W = '{http://schemas.openxmlformats.org/wordprocessingml/2006/main}'
    z = zipfile.ZipFile(path)
    root = ET.fromstring(z.read('word/document.xml'))
    book = Book(title=stem_of(path))
    try:
        for e in ET.fromstring(z.read('docProps/core.xml')).iter():
            if _local(e.tag) == 'title' and _text(e):
                book.title = _text(e)
            elif _local(e.tag) == 'creator' and _text(e):
                book.author = _text(e)
    except Exception:
        pass
    for p in root.iter(W + 'p'):
        t = ''.join((e.text or '') if e.tag == W + 't'
                    else (' ' if e.tag in (W + 'tab', W + 'br') else '')
                    for e in p.iter())
        t = ' '.join(t.split())
        level = 0
        ppr = p.find(W + 'pPr')
        if ppr is not None:
            st = ppr.find(W + 'pStyle')
            style = st.get(W + 'val') if st is not None else ''
            m = re.match(r'(?i)(heading|заголовок)\s*(\d)', style or '')
            if m:
                level = int(m.group(2))
            else:
                ol = ppr.find(W + 'outlineLvl')
                if ol is not None and (ol.get(W + 'val') or '').isdigit():
                    level = int(ol.get(W + 'val')) + 1
        if t and level:
            book.blocks.append(Block('h', t, level))
        else:
            book.blocks.append(Block('p', t))
    return book


def read_pdf(path):
    try:
        from pypdf import PdfReader
    except ImportError:
        try:
            from PyPDF2 import PdfReader
        except ImportError:
            raise RuntimeError("Для PDF нужна библиотека pypdf: Pydroid -> меню Pip -> pypdf")
    book = Book(title=stem_of(path), raw_lines=True)
    for page in PdfReader(path).pages:
        for ln in (page.extract_text() or '').splitlines():
            book.blocks.append(Block('p', ln.strip()))
    return book


def trim_blank(blocks):
    s, e = 0, len(blocks)
    while s < e and blocks[s].kind == 'p' and not blocks[s].text:
        s += 1
    while e > s and blocks[e - 1].kind == 'p' and not blocks[e - 1].text:
        e -= 1
    return blocks[s:e]


def tidy(book):
    out = []
    for b in book.blocks:
        if b.kind == 'p' and not b.text:
            if out and not (out[-1].kind == 'p' and not out[-1].text):
                out.append(b)
            continue
        out.append(b)
    book.blocks = trim_blank(out)
    return book


def load_book(path):
    low = path.lower()
    if low.endswith('.zip'):
        with zipfile.ZipFile(path) as z:
            name = next((n for n in z.namelist() if n.lower().endswith('.fb2')), None)
            if not name:
                raise ValueError("В zip-архиве нет .fb2 файла")
            book = read_fb2_bytes(z.read(name))
    elif low.endswith('.fb2'):
        book = read_fb2_bytes(open(path, 'rb').read())
    elif low.endswith('.epub'):
        book = read_epub(path)
    elif low.endswith('.docx'):
        book = read_docx(path)
    elif low.endswith(('.html', '.htm', '.xhtml')):
        book = read_html(path)
    elif low.endswith('.pdf'):
        book = read_pdf(path)
    elif low.endswith('.md'):
        book = read_text_file(path, markdown=True)
    elif low.endswith('.txt'):
        book = read_text_file(path)
    else:
        raise ValueError("Формат не поддерживается")
    if not book.title:
        book.title = stem_of(path)
    return tidy(book)


# ----------------------------------------------------------------------------
# Поиск заголовков по ключевым словам
# ----------------------------------------------------------------------------

DEFAULT_WORDS = [
    'глава', 'песнь', 'песня', 'рапсодия', 'часть', 'раздел', 'книга', 'том',
    'пролог', 'эпилог', 'действие', 'акт', 'явление', 'сцена',
    'chapter', 'part', 'book', 'canto', 'song', 'act', 'scene', 'prologue', 'epilogue',
]
ROMAN_LINE = re.compile(r'^[IVXLCDM]{1,8}[.)]?$')
ORDINALS = re.compile(
    r'(перв|втор|трет|четв|пят|шест|седьм|восьм|девят|десят|одиннадцат|двенадцат|'
    r'one|two|three|four|five|six|seven|eight|nine|ten|first|second|third)', re.I)


def make_kw_regex(words):
    alt = '|'.join(re.escape(w) for w in words if w)
    return re.compile(r'^\s*(?:%s)\b' % alt, re.I)


def looks_like_heading(t, kw):
    if not t or len(t) > 70:
        return False
    if ROMAN_LINE.match(t):
        return True
    m = kw.match(t)
    if not m:
        return False
    rest = t[m.end():].strip()
    return (rest == '' or rest[0].isdigit() or rest[0] in '.:—–-№#'
            or bool(re.match(r'[IVXLCDM]+\b', rest)) or bool(ORDINALS.match(rest))
            or t.isupper())


def mark_keywords(blocks, words):
    kw = make_kw_regex(words)
    out = []
    for b in blocks:
        if looks_like_heading(b.text, kw):
            out.append(Block('h', b.text, 1))
        else:
            out.append(Block('p', b.text))
    return out


# ----------------------------------------------------------------------------
# Деление
# ----------------------------------------------------------------------------

def _has_text(blocks):
    return any(b.kind == 'p' and b.text for b in blocks)


def split_by_headings(blocks, max_level=None):
    chunks, title, cur = [], None, []
    for b in blocks:
        is_boundary = b.kind == 'h' and (max_level is None or b.level <= max_level)
        if not is_boundary:
            cur.append(b)
            continue
        size = sum(len(c.text) for c in cur)
        if _has_text(cur) and not (title is None and size < 300):
            chunks.append((title or 'Начало', cur))
            cur, title = [b], b.text
        else:
            # только заголовки подряд (часть -> глава) или крошечное вступление
            if title is None:
                title = b.text
            cur.append(b)
    if cur:
        if _has_text(cur) or not chunks:
            chunks.append((title or 'Начало', cur))
        else:
            chunks[-1][1].extend(cur)
    return chunks


def explode(b, limit):
    t = b.text
    if len(t) <= limit:
        return [b]
    pieces, cur = [], ''
    for s in re.split(r'(?<=[.!?…»"])\s+', t):
        while len(s) > limit:
            cut = s.rfind(' ', 0, limit)
            if cut < limit // 2:
                cut = limit
            if cur:
                pieces.append(cur)
                cur = ''
            pieces.append(s[:cut].strip())
            s = s[cut:].strip()
        if not s:
            continue
        if cur and len(cur) + 1 + len(s) > limit:
            pieces.append(cur)
            cur = s
        else:
            cur = (cur + ' ' + s).strip()
    if cur:
        pieces.append(cur)
    return [Block(b.kind, p, b.level) for p in pieces if p]


def split_by_chars(blocks, limit):
    chunks, cur, size = [], [], 0
    for b in blocks:
        for piece in explode(b, limit):
            n = len(piece.text) + 1
            if cur and size + n > limit:
                carry = []
                while cur and cur[-1].kind == 'h':   # заголовок не оставляем «висеть» в конце
                    carry.insert(0, cur.pop())
                if _has_text(cur):
                    chunks.append(cur)
                else:
                    carry = cur + carry
                cur = carry
                size = sum(len(c.text) + 1 for c in cur)
            cur.append(piece)
            size += n
    if cur:
        chunks.append(cur)
    return [(f"Часть {i}", c) for i, c in enumerate(chunks, 1)]


def make_chunks(book, mode, p):
    """Возвращает (список (название, блоки), пояснение)."""
    blocks, note = book.blocks, ''
    if mode == 'headings':
        lvl = p.get('level')
        native = [b for b in blocks if b.kind == 'h' and (lvl is None or b.level <= lvl)]
        if len(native) >= 2:
            return split_by_headings(blocks, lvl), note
        note = 'явных заголовков в файле нет — искал по ключевым словам'
        mode = 'words'
    if mode == 'words':
        flat = [Block('p', b.text) for b in blocks]
        return split_by_headings(mark_keywords(flat, p.get('words') or DEFAULT_WORDS)), note
    return split_by_chars(blocks, p['limit']), note


# ----------------------------------------------------------------------------
# Запись форматов
# ----------------------------------------------------------------------------

def split_title(title, blocks):
    """Заголовки в самом начале куска («Часть 1», «Глава 1») склеиваются в одно название."""
    i = 0
    while i < len(blocks) and blocks[i].kind == 'h':
        i += 1
    if i:
        return ' — '.join(b.text for b in blocks[:i]), blocks[i:]
    return title, blocks


def doc_title(book, t):
    if book.title and t.lower() not in book.title.lower():
        return f"{book.title} — {t}"
    return t


def w_txt(path, book, title, blocks):
    t, rest = split_title(title, blocks)
    texts = [b.text for b in rest]
    if book.raw_lines:
        data = '\n'.join([t, ''] + texts)
    else:
        data = '\n\n'.join([t] + [s for s in texts if s])
    with open(path, 'w', encoding='utf-8') as f:
        f.write(data.strip() + '\n')


def w_md(path, book, title, blocks):
    t, rest = split_title(title, blocks)
    out = [f"# {t}"]
    for b in rest:
        if b.kind == 'h':
            out.append(f"## {b.text}")
        elif b.text:
            out.append(b.text)
    with open(path, 'w', encoding='utf-8') as f:
        f.write('\n\n'.join(out) + '\n')


def _body_html(t, rest):
    out = [f"<h1>{x(t)}</h1>"]
    for b in rest:
        if b.kind == 'h':
            out.append(f"<h2>{x(b.text)}</h2>")
        elif b.text:
            out.append(f"<p>{x(b.text)}</p>")
    return '\n'.join(out)


def _xhtml(title, lang, body, style=''):
    st = f"<style>{style}</style>" if style else ''
    return ('<?xml version="1.0" encoding="utf-8"?>\n<!DOCTYPE html>\n'
            f'<html xmlns="http://www.w3.org/1999/xhtml" xml:lang="{x(lang)}" lang="{x(lang)}">\n'
            f'<head><meta charset="utf-8"/><title>{x(title)}</title>{st}</head>\n'
            f'<body>\n{body}\n</body>\n</html>\n')


def w_html(path, book, title, blocks):
    t, rest = split_title(title, blocks)
    style = ("body{font-family:serif;line-height:1.5;margin:5%;max-width:40em}"
             "p{margin:.4em 0;text-indent:1.2em}")
    with open(path, 'w', encoding='utf-8') as f:
        f.write(_xhtml(doc_title(book, t), book.lang, _body_html(t, rest), style))


def w_fb2(path, book, title, blocks):
    t, rest = split_title(title, blocks)
    parts = book.author.split()
    if len(parts) >= 2:
        mid = f"<middle-name>{x(' '.join(parts[1:-1]))}</middle-name>" if len(parts) > 2 else ''
        author = (f"<first-name>{x(parts[0])}</first-name>{mid}"
                  f"<last-name>{x(parts[-1])}</last-name>")
    else:
        author = f"<nickname>{x(parts[0] if parts else 'Неизвестный автор')}</nickname>"
    body = []
    for b in rest:
        if b.kind == 'h':
            body.append(f"<subtitle>{x(b.text)}</subtitle>")
        elif b.text:
            body.append(f"<p>{x(b.text)}</p>")
        elif body and body[-1] != '<empty-line/>':
            body.append('<empty-line/>')
    data = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<FictionBook xmlns="http://www.gribuser.ru/xml/fictionbook/2.0" '
        'xmlns:l="http://www.w3.org/1999/xlink">\n'
        '<description>\n<title-info><genre>prose</genre>'
        f'<author>{author}</author><book-title>{x(doc_title(book, t))}</book-title>'
        f'<lang>{x(book.lang)}</lang></title-info>\n'
        '<document-info><author><nickname>razdel_na_glavy</nickname></author>'
        f'<date value="{time.strftime("%Y-%m-%d")}">{time.strftime("%Y-%m-%d")}</date>'
        f'<id>{uuid.uuid4()}</id><version>1.0</version></document-info>\n'
        '</description>\n'
        f'<body>\n<section>\n<title><p>{x(t)}</p></title>\n' + '\n'.join(body) +
        '\n</section>\n</body>\n</FictionBook>\n')
    with open(path, 'w', encoding='utf-8') as f:
        f.write(data)


def w_epub(path, book, title, blocks):
    t, rest = split_title(title, blocks)
    dt = doc_title(book, t)
    uid = 'urn:uuid:' + str(uuid.uuid4())
    creator = f"<dc:creator>{x(book.author)}</dc:creator>" if book.author else ''
    mod = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
    chapter = _xhtml(dt, book.lang, _body_html(t, rest))
    container = ('<?xml version="1.0"?>\n<container version="1.0" '
                 'xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles>'
                 '<rootfile full-path="OEBPS/content.opf" '
                 'media-type="application/oebps-package+xml"/></rootfiles></container>')
    opf = ('<?xml version="1.0" encoding="utf-8"?>\n'
           '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="uid">\n'
           '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
           f'<dc:identifier id="uid">{uid}</dc:identifier><dc:title>{x(dt)}</dc:title>{creator}'
           f'<dc:language>{x(book.lang)}</dc:language>'
           f'<meta property="dcterms:modified">{mod}</meta></metadata>\n'
           '<manifest>'
           '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>'
           '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>'
           '<item id="c1" href="chapter.xhtml" media-type="application/xhtml+xml"/>'
           '</manifest>\n<spine toc="ncx"><itemref idref="c1"/></spine>\n</package>')
    nav = ('<?xml version="1.0" encoding="utf-8"?>\n<!DOCTYPE html>\n'
           '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">'
           '<head><title>Оглавление</title></head><body><nav epub:type="toc"><ol>'
           f'<li><a href="chapter.xhtml">{x(t)}</a></li></ol></nav></body></html>')
    ncx = ('<?xml version="1.0" encoding="utf-8"?>\n'
           '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">'
           f'<head><meta name="dtb:uid" content="{uid}"/></head>'
           f'<docTitle><text>{x(dt)}</text></docTitle><navMap>'
           '<navPoint id="n1" playOrder="1">'
           f'<navLabel><text>{x(t)}</text></navLabel><content src="chapter.xhtml"/>'
           '</navPoint></navMap></ncx>')
    with zipfile.ZipFile(path, 'w') as z:
        z.writestr('mimetype', 'application/epub+zip', compress_type=zipfile.ZIP_STORED)
        z.writestr('META-INF/container.xml', container, compress_type=zipfile.ZIP_DEFLATED)
        for name, data in (('OEBPS/content.opf', opf), ('OEBPS/nav.xhtml', nav),
                           ('OEBPS/toc.ncx', ncx), ('OEBPS/chapter.xhtml', chapter)):
            z.writestr(name, data, compress_type=zipfile.ZIP_DEFLATED)


_WNS = 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'


def _heading_style(sid, name, size, lvl):
    return (f'<w:style w:type="paragraph" w:styleId="{sid}"><w:name w:val="{name}"/>'
            '<w:basedOn w:val="Normal"/><w:next w:val="Normal"/><w:qFormat/>'
            f'<w:pPr><w:keepNext/><w:spacing w:before="240" w:after="240"/>'
            f'<w:outlineLvl w:val="{lvl}"/></w:pPr><w:rPr><w:b/><w:sz w:val="{size}"/></w:rPr>'
            '</w:style>')


def w_docx(path, book, title, blocks):
    t, rest = split_title(title, blocks)

    def para(text, style=None):
        ppr = f'<w:pPr><w:pStyle w:val="{style}"/></w:pPr>' if style else ''
        return f'<w:p>{ppr}<w:r><w:t xml:space="preserve">{x(text)}</w:t></w:r></w:p>'

    paras = [para(t, 'Heading1')]
    for b in rest:
        if b.kind == 'h':
            paras.append(para(b.text, 'Heading2'))
        elif b.text:
            paras.append(para(b.text))
    document = (f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
                f'<w:document xmlns:w="{_WNS}"><w:body>' + ''.join(paras) +
                '<w:sectPr><w:pgSz w:w="11906" w:h="16838"/>'
                '<w:pgMar w:top="1134" w:right="1134" w:bottom="1134" w:left="1134"/>'
                '</w:sectPr></w:body></w:document>')
    styles = (f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
              f'<w:styles xmlns:w="{_WNS}"><w:docDefaults><w:rPrDefault><w:rPr>'
              '<w:rFonts w:ascii="Times New Roman" w:hAnsi="Times New Roman" w:cs="Times New Roman"/>'
              '<w:sz w:val="28"/></w:rPr></w:rPrDefault><w:pPrDefault><w:pPr>'
              '<w:spacing w:after="120" w:line="300" w:lineRule="auto"/></w:pPr></w:pPrDefault>'
              '</w:docDefaults>'
              '<w:style w:type="paragraph" w:default="1" w:styleId="Normal"><w:name w:val="Normal"/></w:style>'
              + _heading_style('Heading1', 'heading 1', 36, 0)
              + _heading_style('Heading2', 'heading 2', 30, 1) + '</w:styles>')
    ctypes = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
              '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
              '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
              '<Default Extension="xml" ContentType="application/xml"/>'
              '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
              '<Override PartName="/word/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>'
              '<Override PartName="/docProps/core.xml" ContentType="application/vnd.openxmlformats-package.core-properties+xml"/>'
              '</Types>')
    rels = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
            '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties" Target="docProps/core.xml"/>'
            '</Relationships>')
    drels = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
             '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
             '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
             '</Relationships>')
    core = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            '<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" '
            'xmlns:dc="http://purl.org/dc/elements/1.1/">'
            f'<dc:title>{x(doc_title(book, t))}</dc:title><dc:creator>{x(book.author)}</dc:creator>'
            '</cp:coreProperties>')
    with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as z:
        z.writestr('[Content_Types].xml', ctypes)
        z.writestr('_rels/.rels', rels)
        z.writestr('word/document.xml', document)
        z.writestr('word/styles.xml', styles)
        z.writestr('word/_rels/document.xml.rels', drels)
        z.writestr('docProps/core.xml', core)


WRITERS = {'txt': w_txt, 'fb2': w_fb2, 'epub': w_epub, 'docx': w_docx,
           'html': w_html, 'md': w_md}
SAME_FORMAT = {'.txt': 'txt', '.md': 'md', '.fb2': 'fb2', '.zip': 'fb2', '.epub': 'epub',
               '.docx': 'docx', '.html': 'html', '.htm': 'html', '.xhtml': 'html',
               '.pdf': 'txt'}


def safe_name(s, n=50):
    s = re.sub(r'[\\/*?:"<>|\r\n\t]+', ' ', s)
    s = re.sub(r'\s+', ' ', s).strip(' .')
    return s[:n].strip(' .') or 'часть'


def convert(path, mode, params, fmt, out_root, log=print):
    """Режет одну книгу. fmt=None — формат как у исходной. Возвращает (папка, число частей)."""
    book = load_book(path)
    headings = sum(1 for b in book.blocks if b.kind == 'h')
    chars = sum(len(b.text) for b in book.blocks)
    chunks, note = make_chunks(book, mode, params)
    chunks = [(t, trim_blank(bl)) for t, bl in chunks]
    chunks = [(t, bl) for t, bl in chunks if bl]
    if note:
        log(f"   ({note})")
    if len(chunks) < 2:
        total = f"{chars:,}".replace(',', ' ')
        if mode == 'chars':
            log(f"   Не удалось разделить: в книге {total} символов — меньше лимита одной части.")
        else:
            log(f"   Не удалось разделить: заголовков {headings}, символов {total}. "
                f"Попробуйте режим «по символам».")
        return None, 0
    ext = fmt or SAME_FORMAT.get(os.path.splitext(path)[1].lower(), 'txt')
    out_dir = os.path.join(out_root, safe_name(stem_of(path), 80) + '_разделы')
    k = 2
    base_dir = out_dir
    while os.path.exists(out_dir):
        out_dir = f"{base_dir}_{k}"
        k += 1
    os.makedirs(out_dir)
    width = max(3, len(str(len(chunks))))
    for i, (t, bl) in enumerate(chunks, 1):
        eff, _ = split_title(t, bl)
        name = f"{i:0{width}d}_{safe_name(eff)}.{ext}"
        WRITERS[ext](os.path.join(out_dir, name), book, t, bl)
    return out_dir, len(chunks)


# ----------------------------------------------------------------------------
# Меню (консоль Pydroid)
# ----------------------------------------------------------------------------

PAGE = 20


def ask(prompt, default=''):
    try:
        s = input(prompt).strip()
    except EOFError:
        sys.exit(0)
    return s if s else default


def browse_folder(title, start=None):
    """Простой обзор папок. Enter — выбрать текущую, '..' — вверх, 'q' — отмена."""
    cands = [start, '/storage/emulated/0', '/sdcard', os.path.expanduser('~'), os.getcwd()]
    cur = next((d for d in cands if d and os.path.isdir(d)), '/')
    page = 0
    while True:
        try:
            names = os.listdir(cur)
        except OSError as e:
            print("Нет доступа:", e)
            cur, page = os.path.dirname(cur) or '/', 0
            continue
        dirs = sorted((n for n in names if not n.startswith('.')
                       and os.path.isdir(os.path.join(cur, n))), key=str.lower)
        nbooks = sum(1 for n in names if is_book(n) and os.path.isfile(os.path.join(cur, n)))
        pages = max(1, (len(dirs) + PAGE - 1) // PAGE)
        page = min(page, pages - 1)
        print(f"\n=== {title}\nПапка: {cur}\nКниг в ней: {nbooks}")
        for i in range(page * PAGE, min(len(dirs), (page + 1) * PAGE)):
            print(f"  {i + 1:>3}. {dirs[i]}/")
        if pages > 1:
            print(f"  (страница {page + 1}/{pages}: n — дальше, p — назад)")
        cmd = ask("Номер папки | Enter = выбрать эту | .. вверх | путь | q отмена: ")
        if cmd == '':
            return cur
        if cmd.lower() == 'q':
            return None
        if cmd == '..':
            cur, page = os.path.dirname(cur.rstrip('/')) or '/', 0
        elif cmd.lower() == 'n':
            page = (page + 1) % pages
        elif cmd.lower() == 'p':
            page = (page - 1) % pages
        elif cmd.isdigit() and 1 <= int(cmd) <= len(dirs):
            cur, page = os.path.join(cur, dirs[int(cmd) - 1]), 0
        elif cmd.startswith('/'):
            if os.path.isdir(cmd):
                cur, page = cmd.rstrip('/') or '/', 0
            elif ask(f"Папки нет. Создать {cmd}? (Enter — да, n — нет): ").lower() != 'n':
                try:
                    os.makedirs(cmd)
                    cur, page = cmd, 0
                except OSError as e:
                    print("Не удалось создать:", e)
        else:
            print("Не понял команду.")


def choose_books(folder):
    files = sorted((n for n in os.listdir(folder)
                    if is_book(n) and os.path.isfile(os.path.join(folder, n))), key=str.lower)
    if not files:
        print("В этой папке нет книг (txt, fb2, epub, docx, html, pdf, md, fb2.zip).")
        return []
    page = 0
    pages = (len(files) + PAGE - 1) // PAGE
    while True:
        print(f"\n--- Книги ({len(files)}) ---")
        for i in range(page * PAGE, min(len(files), (page + 1) * PAGE)):
            print(f"  {i + 1:>3}. {files[i]}")
        if pages > 1:
            print(f"  (страница {page + 1}/{pages}: n — дальше, p — назад)")
        cmd = ask("Номер, номера через запятую, диапазон 1-5, «все» | q назад: ").lower()
        if cmd == 'q':
            return []
        if cmd == 'n':
            page = (page + 1) % pages
            continue
        if cmd == 'p':
            page = (page - 1) % pages
            continue
        if cmd in ('все', 'all', 'a', '*'):
            return [os.path.join(folder, f) for f in files]
        picked = []
        try:
            for tok in re.split(r'[,\s]+', cmd):
                if not tok:
                    continue
                if '-' in tok:
                    a, b = tok.split('-', 1)
                    picked += range(int(a), int(b) + 1)
                else:
                    picked.append(int(tok))
            if picked and all(1 <= n <= len(files) for n in picked):
                return [os.path.join(folder, files[n - 1]) for n in picked]
        except ValueError:
            pass
        print("Не понял выбор.")


def choose_mode():
    print("\n=== ШАГ 2. Как делить?")
    print("  1 — по заголовкам книги (главы, разделы, песни…)")
    print("  2 — по ключевым словам в тексте (Глава, Песнь, Часть, Canto…)")
    print("  3 — по числу символов")
    while True:
        c = ask("Выбор [1]: ", '1')
        if c == '1':
            lv = ask("До какого уровня делить? Enter — все уровни, 1 — только самые крупные: ")
            return 'headings', {'level': int(lv) if lv.isdigit() and int(lv) > 0 else None}
        if c == '2':
            w = ask("Свои слова через запятую (Enter — стандартные): ")
            words = [s.strip() for s in w.split(',') if s.strip()] or DEFAULT_WORDS
            return 'words', {'words': words}
        if c == '3':
            while True:
                n = ask("Символов в одной части (не меньше 500), например 20000: ").replace(' ', '')
                if n.isdigit() and int(n) >= 500:
                    return 'chars', {'limit': int(n)}
                print("Нужно число не меньше 500.")


def choose_format():
    fmts = ['txt', 'fb2', 'epub', 'docx', 'html', 'md']
    print("\n=== ШАГ 3. Формат результата")
    print("  Enter — как у исходной книги")
    for i, f in enumerate(fmts, 1):
        print(f"  {i} — {f}")
    while True:
        c = ask("Выбор [как у исходной]: ")
        if c == '':
            return None
        if c.isdigit() and 1 <= int(c) <= len(fmts):
            return fmts[int(c) - 1]
        if c.lower() in fmts:
            return c.lower()
        print("Не понял выбор.")


def main_console():
    print("Нарезка книг на главы / части")
    print("(если папок не видно — дайте Pydroid 3 доступ к памяти в настройках Android)")
    src = dst = None
    while True:
        src = browse_folder("ШАГ 1. Папка с книгами", src)
        if not src:
            break
        books = choose_books(src)
        if not books:
            continue
        mode, params = choose_mode()
        fmt = choose_format()
        dst = browse_folder("ШАГ 3. Папка для сохранения", dst or src)
        if not dst:
            continue
        print()
        total = 0
        for p in books:
            print(f"> {os.path.basename(p)}")
            try:
                out_dir, n = convert(p, mode, params, fmt, dst)
                if n:
                    total += n
                    print(f"   готово: {n} частей -> {out_dir}")
            except Exception as e:
                print(f"   ОШИБКА: {e}")
        print(f"\nИтого создано файлов: {total}")
        if ask("Ещё одну? Enter — да, q — выход: ").lower() == 'q':
            break
    print("Пока!")


# ----------------------------------------------------------------------------
# Окна (tkinter) — основной интерфейс
# ----------------------------------------------------------------------------

START_DIR = '/storage/emulated/0'
FORMAT_CHOICES = [("Как у исходной книги", 'same'), ("TXT", 'txt'), ("FB2", 'fb2'),
                  ("EPUB", 'epub'), ("DOCX (Word)", 'docx'), ("HTML", 'html'),
                  ("MD (Markdown)", 'md')]


def run_gui(root):
    import tkinter as tk
    from tkinter import filedialog, messagebox

    root.title("Нарезка книг")
    state = {'src': None, 'dst': None, 'frame': None}

    def new_frame():
        if state['frame'] is not None:
            state['frame'].destroy()
        f = tk.Frame(root, padx=14, pady=14)
        f.pack(fill='both', expand=True)
        state['frame'] = f
        return f

    def wrap():
        root.update_idletasks()
        return max(300, root.winfo_width() - 40)

    def show_start():
        f = new_frame()
        tk.Label(f, text="Нарезка книг на главы и части", anchor='w').pack(fill='x')
        tk.Label(f, text="\nШаг 1. Нажмите кнопку и откройте папку с книгами.\n\n"
                         "В окне выбора папки видны только папки, файлов в нём не будет — "
                         "это нормально. Зайдите в нужную папку и нажмите OK. "
                         "Список книг покажу на следующем экране.",
                 justify='left', anchor='w', wraplength=wrap()).pack(fill='x')
        tk.Button(f, text="Выбрать папку с книгами…", command=pick_source,
                  pady=14).pack(fill='x', pady=16)

    def pick_source():
        start = state['src'] if state['src'] and os.path.isdir(state['src']) else START_DIR
        d = filedialog.askdirectory(parent=root, initialdir=start,
                                    title="Откройте папку с книгами и нажмите OK")
        if not d:
            show_start()
            return
        state['src'] = d
        show_books()

    def show_books():
        src = state['src']
        try:
            files = sorted((n for n in os.listdir(src)
                            if is_book(n) and os.path.isfile(os.path.join(src, n))), key=str.lower)
        except OSError as e:
            messagebox.showerror("Ошибка", str(e))
            root.after(50, show_start)
            return
        if not files:
            others = {}
            try:
                for n in os.listdir(src):
                    if os.path.isfile(os.path.join(src, n)) and not n.startswith('.'):
                        e = os.path.splitext(n)[1].lower() or '(без расширения)'
                        others[e] = others.get(e, 0) + 1
            except OSError:
                pass
            if others:
                found = "Нашёл файлы: " + ", ".join(f"{e} — {c}" for e, c in sorted(others.items())[:8])
            else:
                found = "В этой папке нет файлов (возможно, книги лежат во вложенных папках)."
            messagebox.showwarning(
                "Нет подходящих книг",
                f"{src}\n\n{found}\n\nПоддерживаются: txt, fb2, fb2.zip, epub, docx, html, md, pdf.\n"
                "Откройте другую папку.")
            root.after(50, show_start)
            return
        f = new_frame()
        tk.Label(f, text=f"Шаг 1. Отметьте книги ({len(files)}):\n{src}", justify='left',
                 anchor='w', wraplength=wrap()).pack(fill='x')
        box = tk.Frame(f)
        box.pack(fill='both', expand=True, pady=8)
        sb = tk.Scrollbar(box, width=30)
        sb.pack(side='right', fill='y')
        lb = tk.Listbox(box, selectmode='multiple', exportselection=False,
                        activestyle='none', yscrollcommand=sb.set)
        lb.pack(side='left', fill='both', expand=True)
        sb.config(command=lb.yview)
        for n in files:
            lb.insert('end', n)
        if len(files) == 1:
            lb.selection_set(0)

        row = tk.Frame(f)
        row.pack(fill='x')
        tk.Button(row, text="Выбрать все",
                  command=lambda: lb.selection_set(0, 'end')).pack(side='left', expand=True, fill='x')
        tk.Button(row, text="Снять выбор",
                  command=lambda: lb.selection_clear(0, 'end')).pack(side='left', expand=True, fill='x')
        tk.Button(row, text="Другая папка",
                  command=pick_source).pack(side='left', expand=True, fill='x')

        def nxt():
            sel = lb.curselection()
            if not sel:
                messagebox.showinfo("Выбор", "Отметьте хотя бы одну книгу.")
                return
            show_settings([os.path.join(src, files[i]) for i in sel])

        tk.Button(f, text="Далее  →", command=nxt, pady=10).pack(fill='x', pady=(8, 0))

    def show_settings(books):
        f = new_frame()
        mode = tk.StringVar(value='auto')
        limit = tk.StringVar(value='20000')
        fmt = tk.StringVar(value='same')

        tk.Label(f, text=f"Шаг 2. Как резать? (книг: {len(books)})",
                 anchor='w').pack(fill='x')
        tk.Radiobutton(f, text="По устройству книги\n(главы, разделы, песни — найду сам)",
                       variable=mode, value='auto', justify='left',
                       anchor='w').pack(fill='x')
        row = tk.Frame(f)
        row.pack(fill='x')
        tk.Radiobutton(row, text="По числу символов:", variable=mode,
                       value='chars').pack(side='left')
        ent = tk.Entry(row, textvariable=limit, width=9)
        ent.pack(side='left', padx=6)
        ent.bind('<FocusIn>', lambda e: mode.set('chars'))

        tk.Label(f, text="Шаг 3. В каком формате сохранить?",
                 anchor='w').pack(fill='x', pady=(14, 0))
        for text, val in FORMAT_CHOICES:
            tk.Radiobutton(f, text=text, variable=fmt, value=val,
                           anchor='w').pack(fill='x')

        def go():
            params, m = {}, 'headings'
            if mode.get() == 'chars':
                n = limit.get().replace(' ', '')
                if not n.isdigit() or int(n) < 500:
                    messagebox.showwarning("Символы", "Введите число не меньше 500,\nнапример 20000.")
                    return
                m, params = 'chars', {'limit': int(n)}
            start = state['dst'] if state['dst'] and os.path.isdir(state['dst']) else state['src']
            d = filedialog.askdirectory(parent=root, initialdir=start,
                                        title="Шаг 3: куда сохранить результат")
            if not d:
                return
            state['dst'] = d
            run(books, m, params, None if fmt.get() == 'same' else fmt.get(), d)

        btns = tk.Frame(f)
        btns.pack(fill='x', pady=(12, 0))
        tk.Button(btns, text="←  Назад", command=show_books,
                  pady=10).pack(side='left', expand=True, fill='x')
        tk.Button(btns, text="Нарезать", command=go,
                  pady=10).pack(side='left', expand=True, fill='x')

    def run(books, mode, params, fmt, dst):
        f = new_frame()
        lbl = tk.Label(f, text="Идёт нарезка…", justify='left', wraplength=wrap())
        lbl.pack(fill='x')
        lines, total = [], 0
        for i, p in enumerate(books, 1):
            lbl.config(text=f"Идёт нарезка… {i}/{len(books)}\n{os.path.basename(p)}")
            root.update()
            logs = []
            try:
                out_dir, n = convert(p, mode, params, fmt, dst, log=logs.append)
                if n:
                    total += n
                    lines.append(f"✔ {os.path.basename(p)}: {n} частей")
                else:
                    lines.append(f"✘ {os.path.basename(p)}: " +
                                 (logs[-1].strip() if logs else "не разделилась"))
            except Exception as e:
                lines.append(f"✘ {os.path.basename(p)}: ошибка — {e}")
        shown = lines[:15] + ([f"… и ещё {len(lines) - 15}"] if len(lines) > 15 else [])
        messagebox.showinfo("Готово", f"Создано файлов: {total}\nПапка: {dst}\n\n" + "\n".join(shown))
        if messagebox.askyesno("Ещё?", "Нарезать ещё книги?"):
            show_books()
        else:
            root.destroy()

    root.after(100, show_start)
    root.mainloop()


def main():
    try:
        import tkinter as tk
        root = tk.Tk()
    except Exception:
        print("Окна (tkinter) недоступны — работаю в текстовом режиме.")
        main_console()
        return
    run_gui(root)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nПрервано.")
