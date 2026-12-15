"""
Очистка книг (TXT / FB2 / EPUB) от номеров стихов, номеров строк и сносок.
Подходит для Библии, «Илиады» и подобных текстов — например, под озвучку.
"""
import html.entities
import os
import re
import xml.etree.ElementTree as ET
import zipfile

# ───────────────────────── Настройки ─────────────────────────
# Максимум цифр в номере стиха/строки (Псалом 119 -> 176 стихов, «Илиада» -> до ~900 строк).
# Числа длиннее (годы: 1812) не трогаем.
MAX_DIGITS = 3

# Номера внутри строки после конца предложения: «...земля. 2 Земля же...».
# Выключено по умолчанию: может задеть «см. 5 Главу», «ст. 3 Закона».
STRIP_INLINE_VERSE_NUMBERS = False

# Номер в конце строки после ОДНОГО пробела: «...богов 5».
# Выключено: заденет «в 1941». Номера после табуляции / 2+ пробелов / nbsp снимаются всегда.
STRIP_TRAILING_AFTER_SINGLE_SPACE = False
# ─────────────────────────────────────────────────────────────

D = rf"\d{{1,{MAX_DIGITS}}}"

# Число в начале: «10 », «10. », «10) », «1:5 »
LEAD_RE = re.compile(rf"^\s*{D}(?::{D})?[.)]?(?:\s+|$)")
# Строка/абзац, состоящие только из номера
NUM_ONLY_RE = re.compile(rf"^\s*{D}(?::{D})?[.)]?\s*$")

# После числа идёт слово, из-за которого оно — часть текста, а не номер стиха:
# «2 апреля», «5 минут», «12 кг», «3 раза»
KEEP_PATTERN = (
    r"(?:января|февраля|марта|апреля|мая|июня|июля|августа|сентября|октября|"
    r"ноября|декабря|год\w*|г\.|лет\b|век\w*|%|процент\w*|раз\b|раза\b|"
    r"минут\w*|час\w*|дн\w*|секунд\w*|недел\w*|месяц\w*|км\b|м\b|кг\b|см\b|мм\b|"
    r"руб\w*|тыс\w*|млн|млрд|человек\w*)"
)
KEEP_RE = re.compile("^" + KEEP_PATTERN)

# Номер в конце строки (стиховая нумерация «Илиады»: 5, 10, 15...)
_trail_sep = r"[ \t\xa0]+" if STRIP_TRAILING_AFTER_SINGLE_SPACE else r"(?:\t+|[ \xa0]{2,}|\xa0)"
TRAIL_RE = re.compile(rf"{_trail_sep}{D}[ \t\xa0]*$")

# [1]  [12]  [1,2]  [3-5]  {4}  [*]  [†]  — вместе с одним пробелом перед ними
BRACKET_RE = re.compile(
    r"[ \t\xa0]?[\[{]\s*(?:\d{1,3}(?:\s*[,–-]\s*\d{1,3})*|[*†‡]+)\s*[\]}]"
)
# Надстрочные цифры (кроме м², см³ и т.п.)
SUPER_RE = re.compile(
    r"(?<=[а-яёА-ЯЁ.,;:!?…»”)])(?<![мМ])[\u00b2\u00b3\u00b9\u2070\u2074-\u2079]+"
)
DAGGER_RE = re.compile(r"(?<=[а-яёА-ЯЁ.,;:!?…»”)])[†‡]+")
# Цифры, приклеенные к русскому слову: «слово12»
GLUED_RE = re.compile(rf"(?<=[а-яё]){D}(?!\w)")
# Цифры, приклеенные к знаку препинания после слова: «сказал.12 Потом»
PUNCT_RE = re.compile(rf"(?<=[а-яёА-ЯЁa-zA-Z][.,;:!?…»”)]){D}(?=\s|$)")
# Номер стиха внутри строки после конца предложения (опционально)
INLINE_VERSE_RE = re.compile(rf"(?<=[.!?;:…»”])[ \xa0]+{D}[ \xa0]+(?=[А-ЯЁ«“\"—])")

# Заметка-ссылка: «1», «[1]», «(2)», «*», «†»
NOTE_MARK_RE = re.compile(
    r"^[\s\xa0]*[\[\({]?[\s\xa0]*(?:\d{1,3}|[*†‡]+)[\s\xa0]*[\]\)}]?[\s\xa0]*$"
)

NOTE_BODY_NAMES = {"notes", "comments", "footnotes", "endnotes"}
SKIP_TAGS = {"binary", "description", "head", "style", "script"}  # не трогаем вообще
PROTECTED_TAGS = {"title", "nav", "table", "pre", "h1", "h2", "h3", "h4", "h5", "h6"}
BLOCK_TAGS = {"p", "v", "div", "li"}


# ───────────────────────── Чтение файлов ─────────────────────────
def decode_bytes(raw):
    """Декодирует байты, возвращает (текст, кодировка)."""
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw[3:].decode("utf-8", errors="replace"), "utf-8-sig"

    header_match = re.search(rb'encoding=["\']([a-zA-Z0-9_-]+)["\']', raw[:250])
    if header_match:
        enc = header_match.group(1).decode("ascii", errors="ignore")
        try:
            return raw.decode(enc), enc
        except Exception:
            pass

    for enc in ("utf-8", "windows-1251", "cp1252"):
        try:
            return raw.decode(enc), enc
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace"), "utf-8"


def read_text_auto_encoding(file_path):
    with open(file_path, "rb") as f:
        return decode_bytes(f.read())


def xml_encoding(enc):
    return "utf-8" if enc.lower() == "utf-8-sig" else enc


def register_original_namespaces(xml_text):
    """Регистрирует xmlns из файла, чтобы не появлялись префиксы ns0:"""
    for match in re.finditer(
        r'xmlns(?::([a-zA-Z0-9_-]+))?=["\']([^"\']+)["\']', xml_text[:3000]
    ):
        try:
            ET.register_namespace(match.group(1) or "", match.group(2))
        except ValueError:
            pass


# ───────────────────────── Очистка строк ─────────────────────────
def strip_leading_number(text):
    """'10 Язву...' -> 'Язву...' (но '2 апреля' и '1812 год' остаются)"""
    if not text:
        return text
    m = LEAD_RE.match(text)
    if m and not KEEP_RE.match(text[m.end():]):
        return text[m.end():]
    return text


def strip_trailing_number(text):
    if not text:
        return text
    new = TRAIL_RE.sub("", text)
    return new.rstrip() if new != text else text


def clean_inline(text):
    """Сноски и цифры внутри текста."""
    if not text:
        return text
    text = BRACKET_RE.sub("", text)
    text = SUPER_RE.sub("", text)
    text = DAGGER_RE.sub("", text)
    text = GLUED_RE.sub("", text)
    text = PUNCT_RE.sub("", text)
    if STRIP_INLINE_VERSE_NUMBERS:
        text = INLINE_VERSE_RE.sub(" ", text)
    return text


def clean_plain_line(line):
    """Для TXT. Возвращает None, если строку нужно удалить целиком."""
    if NUM_ONLY_RE.match(line):
        return None
    line = strip_leading_number(line)
    line = strip_trailing_number(line)
    return clean_inline(line)


def process_txt(in_path, out_path):
    text, enc = read_text_auto_encoding(in_path)
    eol = "\r\n" if "\r\n" in text else "\n"
    ends_with_nl = text.endswith(("\n", "\r"))

    out = []
    for line in text.splitlines():
        cleaned = clean_plain_line(line)
        if cleaned is not None:
            out.append(cleaned)

    data = eol.join(out) + (eol if ends_with_nl else "")
    with open(out_path, "wb") as f:
        f.write(data.encode(enc, errors="replace"))


# ───────────────────────── XML (FB2 / XHTML) ─────────────────────────
def local(tag):
    return tag.split("}")[-1].lower()


def remove_child_keep_tail(parent, child):
    """Удаляет дочерний тег, сохраняя текст после него (tail)."""
    idx = list(parent).index(child)
    if child.tail:
        if idx == 0:
            parent.text = (parent.text or "") + child.tail
        else:
            prev = parent[idx - 1]
            prev.tail = (prev.tail or "") + child.tail
    parent.remove(child)


def is_note_ref(elem):
    """Ссылка на сноску: <a type="note">, <a>[1]</a>, <sup>1</sup>."""
    tag = local(elem.tag)
    if tag not in ("a", "sup"):
        return False
    if tag == "a":
        for key, value in elem.attrib.items():
            if local(key) == "type" and "note" in value.lower():
                return True
    return bool(NOTE_MARK_RE.match("".join(elem.itertext())))


def is_number_only_block(elem):
    return local(elem.tag) in ("p", "v") and bool(
        NUM_ONLY_RE.match("".join(elem.itertext()))
    )


def strip_block_start(elem):
    if elem.text and elem.text.strip():
        elem.text = strip_leading_number(elem.text)
        return
    if len(elem) == 0:
        return
    first = elem[0]
    first_text = "".join(first.itertext())
    tail = (first.tail or "").lstrip()
    if NUM_ONLY_RE.match(first_text):
        if not KEEP_RE.match(tail):
            elem.text = tail
            elem.remove(first)
    elif first.text:
        first.text = strip_leading_number(first.text)


def strip_block_end(elem):
    if len(elem) == 0:
        if elem.text:
            elem.text = strip_trailing_number(elem.text)
    else:
        last = elem[-1]
        if last.tail and last.tail.strip():
            last.tail = strip_trailing_number(last.tail)


def clean_element(elem, protected=False):
    tag = local(elem.tag)
    if tag in SKIP_TAGS:
        return
    protected = protected or tag in PROTECTED_TAGS

    # 1. Сноски и абзацы, состоящие только из номера
    for child in list(elem):
        if is_note_ref(child) or (not protected and is_number_only_block(child)):
            remove_child_keep_tail(elem, child)

    if not protected:
        # 2. Номера в начале / конце строки
        if tag in BLOCK_TAGS:
            strip_block_start(elem)
            strip_block_end(elem)
        # 3. Цифры внутри текста
        elem.text = clean_inline(elem.text)
        for child in elem:
            child.tail = clean_inline(child.tail)

    for child in elem:
        clean_element(child, protected)


def process_fb2(in_path, out_path):
    text, enc = read_text_auto_encoding(in_path)
    enc = xml_encoding(enc)
    text = text.lstrip("\ufeff")
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", text)
    register_original_namespaces(text)

    root = ET.fromstring(text)

    for body in list(root):
        if (
            local(body.tag) == "body"
            and body.attrib.get("name", "").lower() in NOTE_BODY_NAMES
        ):
            root.remove(body)

    clean_element(root)

    with open(out_path, "wb") as f:
        f.write(ET.tostring(root, encoding=enc, xml_declaration=True))


# ───────────────────────── EPUB ─────────────────────────
def fix_html_entities(text):
    """&nbsp; &mdash; и т.п. -> числовые, чтобы XML-парсер не падал."""
    def repl(m):
        name = m.group(1)
        if name in ("amp", "lt", "gt", "quot", "apos"):
            return m.group(0)
        code = html.entities.name2codepoint.get(name)
        return f"&#{code};" if code else m.group(0)

    return re.sub(r"&([a-zA-Z][a-zA-Z0-9]*);", repl, text)


def clean_html_fallback(text):
    """Запасной вариант на регулярках, если XHTML не разобрался как XML."""
    ws = r"(?:[\s\xa0]|&nbsp;|&#160;)"
    mark = r"[\[\(]?(?:\d{1,3}|[*†‡]+)[\]\)]?"
    flags = re.I

    text = re.sub(
        rf"<a\b[^>]*>\s*(?:<sup\b[^>]*>)?\s*{mark}\s*(?:</sup>)?\s*</a>", "", text, flags=flags
    )
    text = re.sub(rf"<sup\b[^>]*>\s*{mark}\s*</sup>", "", text, flags=flags)
    text = re.sub(
        rf"(<p\b[^>]*>\s*)<(span|b|i|strong|em)\b[^>]*>{ws}*{D}[.)]?{ws}*</\2>{ws}*",
        r"\1",
        text,
        flags=flags,
    )
    text = re.sub(
        rf"(<p\b[^>]*>{ws}*){D}[.)]?{ws}+(?!{KEEP_PATTERN})", r"\1", text, flags=flags
    )
    text = re.sub(r">([^<]+)<", lambda m: ">" + clean_inline(m.group(1)) + "<", text)
    return text


def looks_like_toc(name, text):
    base = os.path.basename(name).lower()
    if base.startswith(("nav", "toc")):
        return True
    return bool(re.search(r'epub:type\s*=\s*["\'][^"\']*\btoc\b', text))


def clean_epub_html(name, raw):
    text, enc = decode_bytes(raw)
    if looks_like_toc(name, text):
        return raw  # оглавление не трогаем

    enc = xml_encoding(enc)
    text = text.lstrip("\ufeff")
    try:
        text_safe = fix_html_entities(text)
        register_original_namespaces(text_safe)
        root = ET.fromstring(text_safe)
        clean_element(root)
        return ET.tostring(root, encoding=enc, xml_declaration=True)
    except ET.ParseError:
        return clean_html_fallback(text).encode(enc, errors="xmlcharrefreplace")


def process_epub(in_path, out_path):
    tmp_path = out_path + ".tmp"
    try:
        with zipfile.ZipFile(in_path, "r") as zin, zipfile.ZipFile(
            tmp_path, "w", zipfile.ZIP_DEFLATED
        ) as zout:
            for info in zin.infolist():
                data = zin.read(info.filename)
                if info.filename.lower().endswith((".xhtml", ".html", ".htm")):
                    data = clean_epub_html(info.filename, data)
                # info сохраняет порядок и способ сжатия (mimetype остаётся первым и без сжатия)
                zout.writestr(info, data, compress_type=info.compress_type)
        os.replace(tmp_path, out_path)
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)


# ───────────────────────── Интерфейс ─────────────────────────
PROCESSORS = {".txt": process_txt, ".fb2": process_fb2, ".epub": process_epub}


def main():
    import tkinter as tk
    from tkinter import filedialog, messagebox

    root = tk.Tk()
    root.withdraw()

    file_types = [
        ("Электронные книги", "*.fb2 *.epub *.txt"),
        ("FB2 книги", "*.fb2"),
        ("EPUB книги", "*.epub"),
        ("Текстовые файлы", "*.txt"),
        ("Все файлы", "*.*"),
    ]

    in_paths = filedialog.askopenfilenames(
        title="Шаг 1: Выберите одну или несколько книг для очистки",
        filetypes=file_types,
    )
    if not in_paths:
        return

    # Пары (исходный файл, куда сохранить)
    jobs = []
    if len(in_paths) == 1:
        in_path = in_paths[0]
        base_name = os.path.splitext(os.path.basename(in_path))[0]
        ext = os.path.splitext(in_path)[1].lower()
        out_path = filedialog.asksaveasfilename(
            title="Шаг 2: Сохранить очищенную книгу как...",
            defaultextension=ext,
            initialfile=f"{base_name}_clean{ext}",
            filetypes=[(f"Исходный формат (*{ext})", f"*{ext}"), ("Все файлы", "*.*")],
        )
        if not out_path:
            return
        jobs.append((in_path, out_path))
    else:
        out_dir = filedialog.askdirectory(
            title="Шаг 2: Папка для очищенных книг (отмена — рядом с оригиналами)"
        )
        for in_path in in_paths:
            base_name, ext = os.path.splitext(os.path.basename(in_path))
            folder = out_dir or os.path.dirname(in_path)
            jobs.append((in_path, os.path.join(folder, f"{base_name}_clean{ext.lower()}")))

    done, errors = [], []
    for in_path, out_path in jobs:
        ext = os.path.splitext(in_path)[1].lower()
        name = os.path.basename(in_path)
        processor = PROCESSORS.get(ext)
        if processor is None:
            errors.append(f"{name}: формат {ext} не поддерживается")
            continue
        try:
            processor(in_path, out_path)
            done.append(out_path)
        except Exception as e:
            errors.append(f"{name}: {e}")

    message = f"Очищено книг: {len(done)} из {len(jobs)}"
    if len(done) == 1:
        message += f"\n{done[0]}"
    elif done:
        message += f"\nПапка: {os.path.dirname(done[0])}"
    if errors:
        message += "\n\nОшибки:\n" + "\n".join(errors)
        messagebox.showwarning("Готово с ошибками", message)
    else:
        messagebox.showinfo("Готово!", message)


if __name__ == "__main__":
    main()
