"""
Конвертер книг: TXT / FB2 / EPUB / HTML / DOCX  <->  друг в друга.
Можно выбрать сразу несколько файлов и сразу несколько форматов результата.

Работает на чистом Python (без установки пакетов).
Если установлена Calibre (ebook-convert), дополнительно становятся доступны
MOBI, AZW3, PDF, RTF как на выходе, так и на входе.

Сохраняется структура: заголовки, абзацы, стихотворные строки.
Не сохраняются: картинки, обложка, жирный/курсив, сноски как ссылки.
"""
import datetime
import os
import posixpath
import re
import shutil
import subprocess
import tempfile
import uuid
import zipfile
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from urllib.parse import unquote
from xml.sax.saxutils import escape

# ───────────────────────── Настройки ─────────────────────────
TXT_ENCODING = "utf-8"        # можно поставить "windows-1251" для старых читалок
POEM_CHUNK = 40               # длинные стихи режутся на «строфы» по N строк (кроме TXT)
MAX_EPUB_FILE_CHARS = 150_000  # большие главы в EPUB делятся на несколько файлов
# ─────────────────────────────────────────────────────────────

# Блоки книги:
#   ("h", уровень, "текст")   — заголовок
#   ("p", "текст")            — абзац
#   ("v", ["строка", ...])    — стихотворные строки


class Book:
    def __init__(self):
        self.title = ""
        self.author = ""
        self.lang = ""
        self.blocks = []


WS_RE = re.compile(r"[\s\xa0]+")
CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def norm(text):
    return WS_RE.sub(" ", text or "").strip()


def esc(text):
    return escape(CTRL_RE.sub("", text or ""))


def local(tag):
    return tag.split("}")[-1].lower() if isinstance(tag, str) else ""


def guess_lang(book):
    sample = ""
    for b in book.blocks:
        sample += b[2] if b[0] == "h" else (b[1] if b[0] == "p" else " ".join(b[1]))
        if len(sample) > 3000:
            break
    cyr = len(re.findall(r"[а-яё]", sample, re.I))
    lat = len(re.findall(r"[a-z]", sample, re.I))
    return "ru" if cyr >= lat else "en"


def chunks(lst, n):
    for i in range(0, len(lst), n):
        yield lst[i:i + n]


# ───────────────────────── Чтение: кодировки ─────────────────────────
def decode_bytes(raw):
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw[3:].decode("utf-8", errors="replace")
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", errors="replace")

    m = re.search(rb'encoding=["\']([a-zA-Z0-9_-]+)["\']', raw[:250]) or re.search(
        rb'<meta[^>]+charset=["\']?([a-zA-Z0-9_-]+)', raw[:2000], re.I
    )
    if m:
        try:
            return raw.decode(m.group(1).decode("ascii", errors="ignore"))
        except Exception:
            pass
    for enc in ("utf-8", "windows-1251", "cp1252"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


# ───────────────────────── Чтение: TXT ─────────────────────────
HEADING_RE = re.compile(
    r"^(?:глава|книга|песнь|песня|часть|раздел|chapter|part|book|canto)\s+"
    r"(?:\d+|[IVXLCDM]+|[а-яё]+(?:ая|ья|ой|ий|ый))\b.{0,40}$",
    re.I,
)
SINGLE_HEADING_RE = re.compile(
    r"^(?:пролог|эпилог|предисловие|послесловие|введение|заключение|"
    r"prologue|epilogue|preface|introduction)\b.{0,30}$",
    re.I,
)
END_PUNCT = ".!?…»”\"':;)"


def looks_like_heading(line):
    if len(line) > 60:
        return False
    if HEADING_RE.match(line) or SINGLE_HEADING_RE.match(line):
        return True
    letters = re.sub(r"[^A-Za-zА-Яа-яЁё]", "", line)
    return (
        len(letters) >= 3
        and line.isupper()
        and len(line.split()) <= 8
        and not line.endswith((".", ","))
    )


def classify_txt_block(lines, out):
    if looks_like_heading(lines[0]):
        out.append(("h", 1, lines[0]))
        lines = lines[1:]
        if not lines:
            return
    if len(lines) == 1:
        out.append(("p", lines[0]))
        return
    if max(len(l) for l in lines) <= 65:
        out.append(("v", lines))
        return
    ended = sum(1 for l in lines if l[-1] in END_PUNCT) / len(lines)
    if ended >= 0.6:
        out.extend(("p", l) for l in lines)  # каждая строка — абзац
    else:
        out.append(("p", " ".join(lines)))  # перенос строк по ширине


def parse_txt_text(text):
    raw_blocks, cur = [], []
    for line in text.splitlines():
        if line.strip():
            cur.append(norm(line))
        elif cur:
            raw_blocks.append(cur)
            cur = []
    if cur:
        raw_blocks.append(cur)
    blocks = []
    for blk in raw_blocks:
        classify_txt_block(blk, blocks)
    return blocks


def read_txt(path):
    with open(path, "rb") as f:
        text = decode_bytes(f.read())
    book = Book()
    book.blocks = parse_txt_text(text.lstrip("\ufeff"))
    return book


# ───────────────────────── Чтение: FB2 ─────────────────────────
def person_name(author_el):
    parts = {local(c.tag): norm("".join(c.itertext())) for c in author_el}
    name = " ".join(
        p for p in (parts.get("first-name"), parts.get("middle-name"), parts.get("last-name")) if p
    )
    return name or parts.get("nickname", "")


def walk_fb2(elem, depth, blocks):
    for child in elem:
        t = local(child.tag)
        if t == "title":
            level = min(max(depth, 1), 3)
            lines = [norm("".join(p.itertext())) for p in child]
            lines = [l for l in lines if l] or [norm("".join(child.itertext()))]
            blocks.extend(("h", level, l) for l in lines if l)
        elif t == "section":
            walk_fb2(child, depth + 1, blocks)
        elif t == "subtitle":
            text = norm("".join(child.itertext()))
            if text:
                blocks.append(("h", 3, text))
        elif t in ("p", "text-author", "date"):
            text = norm("".join(child.itertext()))
            if text:
                blocks.append(("p", text))
        elif t == "stanza":
            lines = [norm("".join(v.itertext())) for v in child if local(v.tag) == "v"]
            lines = [l for l in lines if l]
            if lines:
                blocks.append(("v", lines))
        elif t == "table":
            text = norm("".join(child.itertext()))
            if text:
                blocks.append(("p", text))
        elif t in ("poem", "epigraph", "cite", "annotation", "history"):
            walk_fb2(child, depth, blocks)


def parse_fb2_bytes(raw):
    text = CTRL_RE.sub("", decode_bytes(raw).lstrip("\ufeff"))
    root = ET.fromstring(text)
    book = Book()
    for el in root.iter():
        if local(el.tag) == "title-info":
            for c in el:
                t = local(c.tag)
                if t == "book-title" and not book.title:
                    book.title = norm("".join(c.itertext()))
                elif t == "author" and not book.author:
                    book.author = person_name(c)
                elif t == "lang" and not book.lang:
                    book.lang = norm("".join(c.itertext()))
            break
    for body in root:
        if local(body.tag) == "body":
            walk_fb2(body, 0, book.blocks)
    return book


def read_fb2(path):
    with open(path, "rb") as f:
        return parse_fb2_bytes(f.read())


def read_fb2_zip(path):
    with zipfile.ZipFile(path) as z:
        for name in z.namelist():
            if name.lower().endswith(".fb2"):
                return parse_fb2_bytes(z.read(name))
    raise ValueError("В архиве нет файла .fb2")


# ───────────────────────── Чтение: HTML / EPUB ─────────────────────────
BLOCK_TAGS = {
    "p", "div", "li", "blockquote", "section", "article", "tr", "td", "th", "pre",
    "ul", "ol", "table", "body", "aside", "header", "footer", "figure",
    "figcaption", "dd", "dt", "dl", "center", "h1", "h2", "h3", "h4", "h5", "h6",
}
SKIP_TAGS = {"script", "style", "nav", "noscript"}


class HtmlBlocks(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.blocks = []
        self.title = ""
        self._kind = ("p",)
        self._lines = [""]
        self._skip = 0
        self._in_title = False

    def flush(self):
        lines = [norm(l) for l in self._lines]
        lines = [l for l in lines if l]
        self._lines = [""]
        if not lines:
            return
        if self._kind[0] == "h":
            self.blocks.append(("h", self._kind[1], " ".join(lines)))
        elif len(lines) == 1:
            self.blocks.append(("p", lines[0]))
        else:
            self.blocks.append(("v", lines))

    def handle_starttag(self, tag, attrs):
        if tag in SKIP_TAGS:
            self._skip += 1
        elif tag == "title":
            self._in_title = True
        elif tag == "br":
            self._lines.append("")
        elif tag in BLOCK_TAGS:
            self.flush()
            self._kind = ("h", int(tag[1])) if re.fullmatch(r"h[1-6]", tag) else ("p",)

    def handle_endtag(self, tag):
        if tag in SKIP_TAGS:
            self._skip = max(0, self._skip - 1)
        elif tag == "title":
            self._in_title = False
        elif tag in BLOCK_TAGS:
            self.flush()
            self._kind = ("p",)

    def handle_data(self, data):
        if self._in_title:
            self.title += data
        elif not self._skip:
            self._lines[-1] += data

    def close(self):
        super().close()
        self.flush()


def parse_html_text(text):
    parser = HtmlBlocks()
    parser.feed(text)
    parser.close()
    return parser.blocks, norm(parser.title)


def read_html(path):
    with open(path, "rb") as f:
        text = decode_bytes(f.read())
    book = Book()
    book.blocks, book.title = parse_html_text(text.lstrip("\ufeff"))
    return book


def read_epub(path):
    book = Book()
    with zipfile.ZipFile(path) as z:
        names = z.namelist()
        order = []
        try:
            container = ET.fromstring(z.read("META-INF/container.xml"))
            opf_path = next(
                el.get("full-path") for el in container.iter() if local(el.tag) == "rootfile"
            )
            opf = ET.fromstring(z.read(opf_path))
            base = posixpath.dirname(opf_path)

            manifest = {}
            for el in opf.iter():
                t = local(el.tag)
                if t == "title" and not book.title:
                    book.title = norm("".join(el.itertext()))
                elif t == "creator" and not book.author:
                    book.author = norm("".join(el.itertext()))
                elif t == "language" and not book.lang:
                    book.lang = norm("".join(el.itertext()))
                elif t == "item":
                    manifest[el.get("id")] = (
                        el.get("href", ""),
                        el.get("media-type", ""),
                        el.get("properties", ""),
                    )
            for el in opf.iter():
                if local(el.tag) == "itemref" and el.get("idref") in manifest:
                    href, media, props = manifest[el.get("idref")]
                    if "html" in media and "nav" not in props.split():
                        order.append(posixpath.normpath(posixpath.join(base, unquote(href))))
        except Exception:
            order = []
        if not order:
            order = sorted(n for n in names if n.lower().endswith((".xhtml", ".html", ".htm")))

        for name in order:
            if name not in names:
                continue
            blocks, _ = parse_html_text(decode_bytes(z.read(name)).lstrip("\ufeff"))
            book.blocks.extend(blocks)
    return book


# ───────────────────────── Чтение: DOCX ─────────────────────────
W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def read_docx(path):
    book = Book()
    with zipfile.ZipFile(path) as z:
        styles = {}
        if "word/styles.xml" in z.namelist():
            for st in ET.fromstring(z.read("word/styles.xml")).iter(W + "style"):
                name_el = st.find(W + "name")
                if name_el is not None:
                    styles[st.get(W + "styleId")] = (name_el.get(W + "val") or "").lower()
        if "docProps/core.xml" in z.namelist():
            for el in ET.fromstring(z.read("docProps/core.xml")):
                if local(el.tag) == "title":
                    book.title = norm(el.text)
                elif local(el.tag) == "creator":
                    book.author = norm(el.text)
        body = ET.fromstring(z.read("word/document.xml")).find(W + "body")

    for p in body.iter(W + "p"):
        level = 0
        ppr = p.find(W + "pPr")
        if ppr is not None:
            ps = ppr.find(W + "pStyle")
            if ps is not None:
                sid = ps.get(W + "val") or ""
                name = styles.get(sid, sid).lower()
                m = re.match(r"(?:heading|заголовок)\s*(\d)", name)
                if m:
                    level = int(m.group(1))
                elif name == "title":
                    level = 1
            ol = ppr.find(W + "outlineLvl")
            if not level and ol is not None and (ol.get(W + "val") or "").isdigit():
                level = int(ol.get(W + "val")) + 1
        lines, cur = [], ""
        for node in p.iter():
            if node.tag == W + "t":
                cur += node.text or ""
            elif node.tag == W + "tab":
                cur += " "
            elif node.tag in (W + "br", W + "cr"):
                lines.append(cur)
                cur = ""
        lines.append(cur)
        lines = [norm(l) for l in lines if norm(l)]
        if not lines:
            continue
        if level:
            book.blocks.append(("h", level, " ".join(lines)))
        elif len(lines) == 1:
            book.blocks.append(("p", lines[0]))
        else:
            book.blocks.append(("v", lines))
    return book


# ───────────────────────── Общие помощники для записи ─────────────────────────
def split_chapters(blocks):
    """[(название главы или None, [блоки])]. Новая глава — заголовок уровня 1–2."""
    chapters, title, cur = [], None, []
    for b in blocks:
        is_ch = b[0] == "h" and b[1] <= 2
        if is_ch and any(x[0] != "h" for x in cur):
            chapters.append((title, cur))
            cur, title = [], None
        if is_ch and not cur:
            title = b[2]
        elif is_ch and title:
            title = f"{title}. {b[2]}"
        cur.append(b)
    if cur:
        chapters.append((title, cur))
    return chapters


def block_size(b):
    if b[0] == "v":
        return sum(len(l) + 1 for l in b[1])
    return len(b[2] if b[0] == "h" else b[1])


def render_blocks(blocks):
    parts = []
    for b in blocks:
        if b[0] == "h":
            lvl = min(max(b[1], 1), 6)
            parts.append(f"<h{lvl}>{esc(b[2])}</h{lvl}>")
        elif b[0] == "p":
            parts.append(f"<p>{esc(b[1])}</p>")
        else:
            for part in chunks(b[1], POEM_CHUNK):
                parts.append('<p class="v">' + "<br/>\n".join(esc(l) for l in part) + "</p>")
    return "\n".join(parts)


CSS = """body { font-family: serif; line-height: 1.4; }
h1, h2, h3 { text-align: center; margin: 1.5em 0 0.8em 0; }
p { margin: 0 0 0.5em 0; text-indent: 1.2em; text-align: justify; }
p.v { text-indent: 0; margin: 0 0 1em 2em; text-align: left; }
"""


# ───────────────────────── Запись: TXT ─────────────────────────
def write_txt(book, path):
    parts = []
    for b in book.blocks:
        if b[0] == "h":
            parts.append(b[2])
        elif b[0] == "p":
            parts.append(b[1])
        else:
            parts.append("\n".join(b[1]))
    data = "\n\n".join(parts) + "\n"
    with open(path, "wb") as f:
        f.write(data.encode(TXT_ENCODING, errors="replace"))


# ───────────────────────── Запись: HTML ─────────────────────────
def write_html(book, path):
    doc = (
        "<!DOCTYPE html>\n"
        f'<html lang="{book.lang}">\n<head>\n<meta charset="utf-8">\n'
        f"<title>{esc(book.title)}</title>\n"
        "<style>\nbody { max-width: 40em; margin: 2em auto; padding: 0 1em; }\n"
        f"{CSS}</style>\n</head>\n<body>\n{render_blocks(book.blocks)}\n</body>\n</html>\n"
    )
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(doc)


# ───────────────────────── Запись: FB2 ─────────────────────────
def write_fb2(book, path):
    author = norm(book.author)
    tokens = author.split()
    if len(tokens) >= 2:
        author_xml = (
            f"<first-name>{esc(' '.join(tokens[:-1]))}</first-name>"
            f"<last-name>{esc(tokens[-1])}</last-name>"
        )
    else:
        author_xml = f"<nickname>{esc(author or 'Неизвестный автор')}</nickname>"
    today = datetime.date.today().isoformat()

    body = []
    for title, blocks in split_chapters(book.blocks):
        i = 0
        sec = ["<section>"]
        if title is not None:
            heads = []
            while i < len(blocks) and blocks[i][0] == "h":
                heads.append(blocks[i][2])
                i += 1
            sec.append("<title>" + "".join(f"<p>{esc(h)}</p>" for h in heads) + "</title>")
        content = 0
        for b in blocks[i:]:
            if b[0] == "h":
                sec.append(f"<subtitle>{esc(b[2])}</subtitle>")
            elif b[0] == "p":
                sec.append(f"<p>{esc(b[1])}</p>")
            else:
                stanzas = "".join(
                    "<stanza>" + "".join(f"<v>{esc(l)}</v>" for l in part) + "</stanza>"
                    for part in chunks(b[1], POEM_CHUNK)
                )
                sec.append(f"<poem>{stanzas}</poem>")
            content += 1
        if content == 0:
            sec.append("<empty-line/>")
        sec.append("</section>")
        body.append("\n".join(sec))
    if not body:
        body.append("<section><empty-line/></section>")

    doc = f"""<?xml version="1.0" encoding="utf-8"?>
<FictionBook xmlns="http://www.gribuser.ru/xml/fictionbook/2.0" xmlns:l="http://www.w3.org/1999/xlink">
<description>
<title-info>
<genre>prose_classic</genre>
<author>{author_xml}</author>
<book-title>{esc(book.title)}</book-title>
<lang>{esc(book.lang)}</lang>
</title-info>
<document-info>
<author><nickname>konvertor_knig</nickname></author>
<date value="{today}">{today}</date>
<id>{uuid.uuid4()}</id>
<version>1.0</version>
</document-info>
</description>
<body>
{chr(10).join(body)}
</body>
</FictionBook>
"""
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(doc)


# ───────────────────────── Запись: EPUB ─────────────────────────
def xhtml_page(title, body, lang):
    return f"""<?xml version="1.0" encoding="utf-8"?>
<!DOCTYPE html>
<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" lang="{lang}" xml:lang="{lang}">
<head>
<meta charset="utf-8"/>
<title>{esc(title)}</title>
<link rel="stylesheet" type="text/css" href="style.css"/>
</head>
<body>
{body}
</body>
</html>
"""


def write_epub(book, path):
    files = []  # (название для оглавления или None, блоки)
    for title, blocks in split_chapters(book.blocks):
        chunk, size, first = [], 0, True
        for b in blocks:
            s = block_size(b)
            if chunk and size + s > MAX_EPUB_FILE_CHARS:
                files.append((title if first else None, chunk))
                chunk, size, first = [], 0, False
            chunk.append(b)
            size += s
        if chunk:
            files.append((title if first else None, chunk))
    if not files:
        files = [(None, [])]

    names = [f"chapter_{i:04d}.xhtml" for i in range(1, len(files) + 1)]
    toc = [(names[i], t) for i, (t, _) in enumerate(files) if t]
    if not toc:
        toc = [(names[0], book.title or "Текст")]

    uid = f"urn:uuid:{uuid.uuid4()}"
    modified = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    creator = f"<dc:creator>{esc(book.author)}</dc:creator>" if book.author else ""

    manifest = "\n".join(
        f'<item id="c{i}" href="{n}" media-type="application/xhtml+xml"/>'
        for i, n in enumerate(names, 1)
    )
    spine = "\n".join(f'<itemref idref="c{i}"/>' for i in range(1, len(names) + 1))
    opf = f"""<?xml version="1.0" encoding="utf-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="bookid" xml:lang="{book.lang}">
<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
<dc:identifier id="bookid">{uid}</dc:identifier>
<dc:title>{esc(book.title)}</dc:title>
<dc:language>{esc(book.lang)}</dc:language>
{creator}
<meta property="dcterms:modified">{modified}</meta>
</metadata>
<manifest>
<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>
<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>
<item id="css" href="style.css" media-type="text/css"/>
{manifest}
</manifest>
<spine toc="ncx">
{spine}
</spine>
</package>
"""
    nav_items = "\n".join(f'<li><a href="{h}">{esc(t)}</a></li>' for h, t in toc)
    nav = xhtml_page(
        "Содержание" if book.lang == "ru" else "Contents",
        f'<nav epub:type="toc" id="toc">\n<h1>{"Содержание" if book.lang == "ru" else "Contents"}</h1>\n<ol>\n{nav_items}\n</ol>\n</nav>',
        book.lang,
    )
    points = "\n".join(
        f'<navPoint id="n{i}" playOrder="{i}"><navLabel><text>{esc(t)}</text></navLabel>'
        f'<content src="{h}"/></navPoint>'
        for i, (h, t) in enumerate(toc, 1)
    )
    ncx = f"""<?xml version="1.0" encoding="utf-8"?>
<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">
<head>
<meta name="dtb:uid" content="{uid}"/>
<meta name="dtb:depth" content="1"/>
<meta name="dtb:totalPageCount" content="0"/>
<meta name="dtb:maxPageNumber" content="0"/>
</head>
<docTitle><text>{esc(book.title)}</text></docTitle>
<navMap>
{points}
</navMap>
</ncx>
"""
    container = """<?xml version="1.0" encoding="utf-8"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles>
</container>
"""
    with zipfile.ZipFile(path, "w") as z:
        z.writestr(zipfile.ZipInfo("mimetype"), "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        deflate = zipfile.ZIP_DEFLATED
        z.writestr("META-INF/container.xml", container, compress_type=deflate)
        z.writestr("OEBPS/content.opf", opf, compress_type=deflate)
        z.writestr("OEBPS/nav.xhtml", nav, compress_type=deflate)
        z.writestr("OEBPS/toc.ncx", ncx, compress_type=deflate)
        z.writestr("OEBPS/style.css", CSS, compress_type=deflate)
        for name, (t, blocks) in zip(names, files):
            page = xhtml_page(t or book.title, render_blocks(blocks), book.lang)
            z.writestr("OEBPS/" + name, page, compress_type=deflate)


# ───────────────────────── Запись: DOCX ─────────────────────────
W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def docx_styles(lang):
    def heading(n, size, before):
        return (
            f'<w:style w:type="paragraph" w:styleId="Heading{n}"><w:name w:val="heading {n}"/>'
            '<w:basedOn w:val="Normal"/><w:next w:val="Normal"/><w:qFormat/>'
            f'<w:pPr><w:keepNext/><w:spacing w:before="{before}" w:after="120"/>'
            f'<w:outlineLvl w:val="{n - 1}"/></w:pPr><w:rPr><w:b/><w:sz w:val="{size}"/>'
            f'<w:szCs w:val="{size}"/></w:rPr></w:style>'
        )

    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<w:styles xmlns:w="{W_NS}"><w:docDefaults><w:rPrDefault><w:rPr>'
        '<w:rFonts w:ascii="Times New Roman" w:hAnsi="Times New Roman" '
        'w:eastAsia="Times New Roman" w:cs="Times New Roman"/>'
        f'<w:sz w:val="24"/><w:szCs w:val="24"/><w:lang w:val="{esc(lang)}"/></w:rPr></w:rPrDefault>'
        '<w:pPrDefault><w:pPr><w:spacing w:after="120" w:line="276" w:lineRule="auto"/></w:pPr>'
        '</w:pPrDefault></w:docDefaults>'
        '<w:style w:type="paragraph" w:default="1" w:styleId="Normal"><w:name w:val="Normal"/>'
        "<w:qFormat/></w:style>"
        + heading(1, 36, 360)
        + heading(2, 30, 280)
        + heading(3, 26, 200)
        + "</w:styles>"
    )


def write_docx(book, path):
    paras = []
    for b in book.blocks:
        if b[0] == "h":
            lvl = min(max(b[1], 1), 3)
            paras.append(
                f'<w:p><w:pPr><w:pStyle w:val="Heading{lvl}"/></w:pPr>'
                f'<w:r><w:t xml:space="preserve">{esc(b[2])}</w:t></w:r></w:p>'
            )
        elif b[0] == "p":
            paras.append(
                f'<w:p><w:pPr><w:ind w:firstLine="567"/><w:jc w:val="both"/></w:pPr>'
                f'<w:r><w:t xml:space="preserve">{esc(b[1])}</w:t></w:r></w:p>'
            )
        else:
            for part in chunks(b[1], POEM_CHUNK):
                runs = "<w:br/>".join(
                    f'<w:t xml:space="preserve">{esc(l)}</w:t>' for l in part
                )
                paras.append(
                    '<w:p><w:pPr><w:ind w:left="567"/></w:pPr>'
                    f"<w:r>{runs}</w:r></w:p>"
                )
    document = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<w:document xmlns:w="{W_NS}"><w:body>{"".join(paras)}'
        '<w:sectPr><w:pgSz w:w="11906" w:h="16838"/>'
        '<w:pgMar w:top="1134" w:right="1134" w:bottom="1134" w:left="1134" '
        'w:header="709" w:footer="709" w:gutter="0"/></w:sectPr></w:body></w:document>'
    )
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        '<Override PartName="/word/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>'
        '<Override PartName="/docProps/core.xml" ContentType="application/vnd.openxmlformats-package.core-properties+xml"/>'
        "</Types>"
    )
    rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
        '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties" Target="docProps/core.xml"/>'
        "</Relationships>"
    )
    doc_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
        "</Relationships>"
    )
    core = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/">'
        f"<dc:title>{esc(book.title)}</dc:title><dc:creator>{esc(book.author)}</dc:creator>"
        "</cp:coreProperties>"
    )
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", content_types)
        z.writestr("_rels/.rels", rels)
        z.writestr("word/document.xml", document)
        z.writestr("word/_rels/document.xml.rels", doc_rels)
        z.writestr("word/styles.xml", docx_styles(book.lang))
        z.writestr("docProps/core.xml", core)


# ───────────────────────── Calibre (необязательно) ─────────────────────────
CALIBRE_IN = {"mobi", "azw", "azw3", "pdf", "rtf", "doc", "odt"}
CALIBRE_OUT = [
    ("mobi", "MOBI (Kindle, старый формат)"),
    ("azw3", "AZW3 (Kindle)"),
    ("pdf", "PDF"),
    ("rtf", "RTF"),
]


def find_calibre():
    exe = shutil.which("ebook-convert")
    if exe:
        return exe
    for p in (
        r"C:\Program Files\Calibre2\ebook-convert.exe",
        r"C:\Program Files (x86)\Calibre2\ebook-convert.exe",
        "/Applications/calibre.app/Contents/MacOS/ebook-convert",
    ):
        if os.path.exists(p):
            return p
    return None


def calibre_convert(exe, src, dst):
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    result = subprocess.run(
        [exe, src, dst], capture_output=True, text=True, creationflags=flags
    )
    if result.returncode != 0 or not os.path.exists(dst):
        tail = (result.stderr or result.stdout or "").strip().splitlines()[-3:]
        raise RuntimeError("Calibre не смогла конвертировать: " + " ".join(tail))


# ───────────────────────── Диспетчер ─────────────────────────
NATIVE_OUT = [
    ("fb2", "FB2"),
    ("epub", "EPUB"),
    ("txt", "TXT"),
    ("html", "HTML"),
    ("docx", "DOCX (Word)"),
]
WRITERS = {
    "fb2": write_fb2,
    "epub": write_epub,
    "txt": write_txt,
    "html": write_html,
    "docx": write_docx,
}
READERS = {
    "txt": read_txt,
    "fb2": read_fb2,
    "zip": read_fb2_zip,
    "epub": read_epub,
    "html": read_html,
    "docx": read_docx,
}


def split_name(path):
    """(имя без расширения, формат). 'book.fb2.zip' -> ('book', 'zip')."""
    base, ext = os.path.splitext(os.path.basename(path))
    ext = ext.lower().lstrip(".")
    if ext in ("htm", "xhtml"):
        ext = "html"
    if ext == "zip":
        base = re.sub(r"\.fb2$", "", base, flags=re.I)
    return base, ext


def read_book(path, calibre=None):
    base, ext = split_name(path)
    if ext in READERS:
        book = READERS[ext](path)
    elif ext in CALIBRE_IN and calibre:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_epub = os.path.join(tmp, "in.epub")
            calibre_convert(calibre, path, tmp_epub)
            book = read_epub(tmp_epub)
    else:
        raise ValueError(f"формат .{ext} не поддерживается")
    book.title = book.title or base
    book.lang = book.lang or guess_lang(book)
    return book


def write_book(book, fmt, out_path, calibre=None):
    if fmt in WRITERS:
        WRITERS[fmt](book, out_path)
    elif calibre:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_epub = os.path.join(tmp, "out.epub")
            write_epub(book, tmp_epub)
            calibre_convert(calibre, tmp_epub, out_path)
    else:
        raise ValueError(f"формат .{fmt} недоступен")


def unique_path(folder, base, fmt):
    path = os.path.join(folder, f"{base}.{fmt}")
    n = 1
    while os.path.exists(path):
        path = os.path.join(folder, f"{base} ({n}).{fmt}")
        n += 1
    return path


def convert_files(paths, formats, out_dir=None, calibre=None):
    """Возвращает (список созданных файлов, список ошибок/пропусков)."""
    done, problems = [], []
    for src in paths:
        base, ext = split_name(src)
        name = os.path.basename(src)
        targets = [f for f in formats if f != ext]
        for f in formats:
            if f == ext:
                problems.append(f"{name}: уже в формате {f.upper()} — пропущено")
        if not targets:
            continue
        try:
            book = read_book(src, calibre)
        except Exception as e:
            problems.append(f"{name}: не удалось прочитать ({e})")
            continue
        folder = out_dir or os.path.dirname(src)
        os.makedirs(folder, exist_ok=True)
        for fmt in targets:
            out_path = unique_path(folder, base, fmt)
            try:
                write_book(book, fmt, out_path, calibre)
                done.append(out_path)
            except Exception as e:
                problems.append(f"{name} → {fmt.upper()}: {e}")
                if os.path.exists(out_path):
                    os.remove(out_path)
    return done, problems


# ───────────────────────── Интерфейс ─────────────────────────
def ask_formats(root, tk, messagebox, options):
    root.deiconify()
    root.title("Конвертер книг")
    root.attributes("-topmost", True)
    root.resizable(False, False)
    frame = tk.Frame(root, padx=24, pady=16)
    frame.pack()
    tk.Label(
        frame, text="Во что конвертировать?\n(можно отметить несколько форматов)", justify="left"
    ).pack(anchor="w", pady=(0, 8))

    variables = {}
    for ext, label in options:
        var = tk.BooleanVar(value=False)
        tk.Checkbutton(frame, text=label, variable=var).pack(anchor="w")
        variables[ext] = var

    done = tk.StringVar(value="")

    def on_ok():
        if not any(v.get() for v in variables.values()):
            messagebox.showwarning("Конвертер книг", "Отметьте хотя бы один формат.", parent=root)
            return
        done.set("ok")

    buttons = tk.Frame(frame)
    buttons.pack(pady=(14, 0))
    tk.Button(buttons, text="Конвертировать", command=on_ok).pack(side="left", padx=6)
    tk.Button(buttons, text="Отмена", command=lambda: done.set("cancel")).pack(side="left", padx=6)
    root.protocol("WM_DELETE_WINDOW", lambda: done.set("cancel"))

    root.wait_variable(done)
    chosen = [e for e, v in variables.items() if v.get()] if done.get() == "ok" else []
    frame.destroy()
    root.withdraw()
    return chosen


def main():
    import tkinter as tk
    from tkinter import filedialog, messagebox

    calibre = find_calibre()
    root = tk.Tk()
    root.withdraw()

    patterns = "*.fb2 *.epub *.txt *.html *.htm *.docx *.zip"
    if calibre:
        patterns += " " + " ".join(f"*.{e}" for e in sorted(CALIBRE_IN))
    paths = filedialog.askopenfilenames(
        title="Шаг 1: Выберите одну или несколько книг",
        filetypes=[("Книги", patterns), ("Все файлы", "*.*")],
    )
    if not paths:
        return

    options = NATIVE_OUT + (CALIBRE_OUT if calibre else [])
    formats = ask_formats(root, tk, messagebox, options)
    if not formats:
        return

    out_dir = filedialog.askdirectory(
        title="Шаг 3: Папка для результата (отмена — рядом с оригиналами)"
    )

    done, problems = convert_files(list(paths), formats, out_dir or None, calibre)

    message = f"Создано файлов: {len(done)}"
    if done:
        message += f"\nПапка: {os.path.dirname(done[0])}"
    if problems:
        message += "\n\nПримечания:\n" + "\n".join(problems)
        messagebox.showwarning("Готово", message)
    else:
        messagebox.showinfo("Готово!", message)


if __name__ == "__main__":
    main()
