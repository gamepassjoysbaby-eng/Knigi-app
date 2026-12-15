"""
Запуск трёх инструментов без привязки к интерфейсу:
очистка от номеров, конвертер, нарезка на главы.
Результат сначала собирается в рабочей папке, затем отдаётся функции publish.
"""
import os
import shutil

import konvertor_knig as converter
import ochistka_ot_nomerov as cleaner
import razdel_na_glavy as splitter

CLEAN_PROCESSORS = {
    ".txt": cleaner.process_txt,
    ".fb2": cleaner.process_fb2,
    ".epub": cleaner.process_epub,
}
ROOT_FOLDER = "Книги"  # «Загрузки/Книги/...»


def _free_name(folder, name):
    path = os.path.join(folder, name)
    base, ext = os.path.splitext(name)
    n = 1
    while os.path.exists(path):
        path = os.path.join(folder, f"{base} ({n}){ext}")
        n += 1
    return path


def run_clean(files, out_root, log):
    out_dir = os.path.join(out_root, "Очистка")
    os.makedirs(out_dir, exist_ok=True)
    for path in files:
        name = os.path.basename(path)
        base, ext = os.path.splitext(name)
        processor = CLEAN_PROCESSORS.get(ext.lower())
        if processor is None:
            log(f"Пропущено {name}: очистка работает с TXT, FB2 и EPUB")
            continue
        out = _free_name(out_dir, f"{base}_clean{ext.lower()}")
        try:
            processor(path, out)
            log(f"Готово: {os.path.basename(out)}")
        except Exception as e:
            log(f"Ошибка {name}: {e}")


def run_convert(files, formats, out_root, log):
    out_dir = os.path.join(out_root, "Конвертер")
    for path in files:
        done, problems = converter.convert_files([path], formats, out_dir, None)
        for p in done:
            log(f"Готово: {os.path.basename(p)}")
        for text in problems:
            log(text)


def run_split(files, mode, params, fmt, out_root, log):
    out_dir = os.path.join(out_root, "Главы")
    for path in files:
        name = os.path.basename(path)
        notes = []
        try:
            _, count = splitter.convert(path, mode, params, fmt, out_dir, log=notes.append)
            if count:
                log(f"Готово: {name} — частей: {count}")
            else:
                log(f"Не разделилось {name}: " + (notes[-1].strip() if notes else "нет глав"))
        except Exception as e:
            log(f"Ошибка {name}: {e}")


def publish_tree(root, publish, log):
    count = 0
    for dirpath, _, names in sorted(os.walk(root)):
        rel = os.path.relpath(dirpath, root)
        rel_dir = ROOT_FOLDER if rel == "." else f"{ROOT_FOLDER}/{rel.replace(os.sep, '/')}"
        for name in sorted(names):
            try:
                publish(os.path.join(dirpath, name), rel_dir)
                count += 1
            except Exception as e:
                log(f"Не удалось сохранить {name}: {e}")
    return count


def execute(tool, files, options, work_dir, publish, log):
    """Возвращает число сохранённых файлов."""
    job = os.path.join(work_dir, "job")
    shutil.rmtree(job, ignore_errors=True)
    os.makedirs(job)
    try:
        if tool == "clean":
            run_clean(files, job, log)
        elif tool == "convert":
            run_convert(files, options["formats"], job, log)
        elif tool == "split":
            run_split(files, options["mode"], options["params"], options["fmt"], job, log)
        else:
            raise ValueError(f"Неизвестный инструмент: {tool}")
        log("Сохраняю в «Загрузки»…")
        return publish_tree(job, publish, log)
    finally:
        shutil.rmtree(job, ignore_errors=True)
