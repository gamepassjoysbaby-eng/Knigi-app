"""
Файлы на Android: выбор книг через системный проводник (SAF) и сохранение
результата в папку «Загрузки». На компьютере работает упрощённая замена,
чтобы приложение можно было запускать и проверять без телефона.
"""
import os
import re
import shutil
import threading

try:
    from jnius import autoclass
    from android import activity as _android_activity

    ANDROID = True
except Exception:  # не Android
    ANDROID = False

REQUEST_PICK = 4242
RESULT_OK = -1

_MIME = {
    "txt": "text/plain",
    "html": "text/html",
    "htm": "text/html",
    "epub": "application/epub+zip",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
}
_state = {"dest": None, "done": None, "bound": False}


def mime_for(name):
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    return _MIME.get(ext, "application/octet-stream")


def safe_filename(name):
    name = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", name or "").strip(" .")
    return name or "book"


def unique_file(folder, name):
    path = os.path.join(folder, name)
    base, ext = os.path.splitext(name)
    n = 1
    while os.path.exists(path):
        path = os.path.join(folder, f"{base} ({n}){ext}")
        n += 1
    return path


def _activity():
    return autoclass("org.kivy.android.PythonActivity").mActivity


def _sdk_int():
    return autoclass("android.os.Build$VERSION").SDK_INT


def ensure_permissions():
    """На Android 9 и старше для записи в «Загрузки» нужно разрешение."""
    if not ANDROID:
        return
    try:
        if _sdk_int() < 29:
            from android.permissions import Permission, request_permissions

            request_permissions([Permission.WRITE_EXTERNAL_STORAGE])
    except Exception:
        pass


# ───────────────────────── Выбор файлов ─────────────────────────
def pick_files(dest_dir, on_done):
    """
    Открывает выбор файлов (можно несколько). Выбранное копируется в dest_dir.
    on_done(список_путей, текст_ошибки_или_None) вызывается из другого потока.
    """
    os.makedirs(dest_dir, exist_ok=True)
    if not ANDROID:
        _pick_desktop(dest_dir, on_done)
        return
    if not _state["bound"]:
        _android_activity.bind(on_activity_result=_on_result)
        _state["bound"] = True
    _state["dest"], _state["done"] = dest_dir, on_done

    Intent = autoclass("android.content.Intent")
    intent = Intent(Intent.ACTION_OPEN_DOCUMENT)
    intent.addCategory(Intent.CATEGORY_OPENABLE)
    intent.setType("*/*")
    intent.putExtra(Intent.EXTRA_ALLOW_MULTIPLE, True)
    _activity().startActivityForResult(intent, REQUEST_PICK)


def _on_result(request_code, result_code, data):
    if request_code != REQUEST_PICK:
        return
    done, dest = _state["done"], _state["dest"]
    if result_code != RESULT_OK or data is None:
        done([], None)
        return

    uris = []
    clip = data.getClipData()
    if clip is not None:
        for i in range(clip.getItemCount()):
            uris.append(clip.getItemAt(i).getUri())
    elif data.getData() is not None:
        uris.append(data.getData())

    def work():
        paths, errors = [], []
        resolver = _activity().getContentResolver()
        for uri in uris:
            try:
                paths.append(_copy_uri(resolver, uri, dest))
            except Exception as e:
                errors.append(str(e))
        done(paths, "; ".join(errors) or None)

    threading.Thread(target=work, daemon=True).start()


def _display_name(resolver, uri):
    cursor = resolver.query(uri, None, None, None, None)
    try:
        if cursor is not None and cursor.moveToFirst():
            idx = cursor.getColumnIndex("_display_name")
            if idx >= 0:
                return cursor.getString(idx)
    finally:
        if cursor is not None:
            cursor.close()
    return None


def _copy_uri(resolver, uri, dest_dir):
    name = safe_filename(_display_name(resolver, uri) or "book")
    dest = unique_file(dest_dir, name)
    pfd = resolver.openFileDescriptor(uri, "r")
    fd = pfd.detachFd()  # владение дескриптором переходит к Python
    with os.fdopen(fd, "rb") as src, open(dest, "wb") as out:
        shutil.copyfileobj(src, out, 1 << 20)
    return dest


def _pick_desktop(dest_dir, on_done):
    try:
        import tkinter as tk
        from tkinter import filedialog

        root = tk.Tk()
        root.withdraw()
        chosen = filedialog.askopenfilenames(title="Выберите книги")
        root.destroy()
        paths = []
        for src in chosen:
            dest = unique_file(dest_dir, safe_filename(os.path.basename(src)))
            shutil.copy(src, dest)
            paths.append(dest)
        on_done(paths, None)
    except Exception as e:
        on_done([], f"Выбор файлов недоступен: {e}")


# ───────────────────────── Сохранение ─────────────────────────
def publish(path, rel_dir):
    """Кладёт готовый файл в «Загрузки/<rel_dir>». Возвращает путь для показа."""
    name = os.path.basename(path)
    rel_dir = rel_dir.strip("/\\")
    if ANDROID and _sdk_int() >= 29:
        _publish_mediastore(path, name, rel_dir)
        return f"Загрузки/{rel_dir}/{name}"

    if ANDROID:
        env = autoclass("android.os.Environment")
        base = env.getExternalStoragePublicDirectory(
            env.DIRECTORY_DOWNLOADS
        ).getAbsolutePath()
    else:
        base = os.path.join(os.path.expanduser("~"), "Downloads")
    folder = os.path.join(base, rel_dir)
    os.makedirs(folder, exist_ok=True)
    dest = unique_file(folder, name)
    shutil.copyfile(path, dest)
    return dest


def _publish_mediastore(path, name, rel_dir):
    """Android 10+: запись через MediaStore, разрешения не нужны."""
    resolver = _activity().getContentResolver()
    ContentValues = autoclass("android.content.ContentValues")
    Downloads = autoclass("android.provider.MediaStore$Downloads")

    values = ContentValues()
    values.put("_display_name", name)
    values.put("mime_type", mime_for(name))
    values.put("relative_path", "Download/" + rel_dir)
    uri = resolver.insert(Downloads.EXTERNAL_CONTENT_URI, values)
    if uri is None:
        raise OSError("Не удалось создать файл в «Загрузках»")
    pfd = resolver.openFileDescriptor(uri, "w")
    fd = pfd.detachFd()
    with open(path, "rb") as src, os.fdopen(fd, "wb") as out:
        shutil.copyfileobj(src, out, 1 << 20)
