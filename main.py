"""Приложение «Книги»: очистка от номеров, конвертер форматов, нарезка на главы."""
import os
import shutil
import threading
import traceback

from kivy.app import App
from kivy.clock import Clock
from kivy.core.window import Window
from kivy.metrics import dp, sp
from kivy.uix.boxlayout import BoxLayout
from kivy.uix.button import Button
from kivy.uix.checkbox import CheckBox
from kivy.uix.gridlayout import GridLayout
from kivy.uix.label import Label
from kivy.uix.scrollview import ScrollView
from kivy.uix.spinner import Spinner
from kivy.uix.textinput import TextInput
from kivy.uix.togglebutton import ToggleButton

import androidio
import jobs

Window.clearcolor = (0.11, 0.12, 0.14, 1)
Window.softinput_mode = "below_target"

TOOLS = [("clean", "Очистка"), ("convert", "Конвертер"), ("split", "Главы")]
DESCRIPTIONS = {
    "clean": "Убирает номера стихов и строк и сноски из TXT, FB2 и EPUB. "
    "Формат файла не меняется, к имени добавляется _clean.",
    "convert": "Переводит книги из одного формата в другой. "
    "Можно отметить сразу несколько форматов.",
    "split": "Режет книгу на главы, песни и части по заголовкам "
    "или на куски заданного размера.",
}
CONVERT_FORMATS = [
    ("fb2", "FB2"),
    ("epub", "EPUB"),
    ("txt", "TXT"),
    ("html", "HTML"),
    ("docx", "DOCX (Word)"),
]
SPLIT_FORMATS = [
    ("Как у исходной книги", None),
    ("TXT", "txt"),
    ("FB2", "fb2"),
    ("EPUB", "epub"),
    ("DOCX (Word)", "docx"),
    ("HTML", "html"),
    ("MD (Markdown)", "md"),
]
ACCENT = (0.20, 0.55, 0.95, 1)


class WrapLabel(Label):
    """Подпись, которая переносит строки и подстраивает высоту."""

    def __init__(self, **kw):
        kw.setdefault("size_hint_y", None)
        kw.setdefault("halign", "left")
        kw.setdefault("valign", "top")
        super().__init__(**kw)
        self.bind(width=self._fit, texture_size=self._fit)

    def _fit(self, *_):
        self.text_size = (self.width, None)
        self.height = self.texture_size[1] + dp(4)


def vbox():
    grid = GridLayout(cols=1, size_hint_y=None, spacing=dp(8))
    grid.bind(minimum_height=grid.setter("height"))
    return grid


class Root(BoxLayout):
    def __init__(self, work_dir, **kw):
        super().__init__(orientation="vertical", padding=dp(10), spacing=dp(8), **kw)
        self.work_dir = work_dir
        self.inputs_dir = os.path.join(work_dir, "inputs")
        self.files = []
        self.busy = False
        self.tool = "clean"
        self.pick_no = 0

        self.add_widget(
            Label(
                text="[b]Книги[/b]",
                markup=True,
                font_size=sp(22),
                size_hint_y=None,
                height=dp(40),
            )
        )

        tabs = BoxLayout(size_hint_y=None, height=dp(48), spacing=dp(4))
        for key, title in TOOLS:
            btn = ToggleButton(
                text=title,
                group="tool",
                allow_no_selection=False,
                state="down" if key == self.tool else "normal",
                font_size=sp(16),
            )
            btn.bind(on_press=lambda _w, k=key: self.set_tool(k))
            tabs.add_widget(btn)
        self.add_widget(tabs)

        self.scroll = ScrollView(do_scroll_x=False)
        self.content = vbox()
        self.scroll.add_widget(self.content)
        self.add_widget(self.scroll)

        self.desc = WrapLabel(font_size=sp(14), color=(0.8, 0.82, 0.86, 1))
        self.content.add_widget(self.desc)

        self.pick_btn = Button(
            text="Выбрать книги…",
            size_hint_y=None,
            height=dp(52),
            font_size=sp(16),
            background_color=ACCENT,
        )
        self.pick_btn.bind(on_release=lambda *_: self.on_pick())
        self.content.add_widget(self.pick_btn)

        self.files_label = WrapLabel(font_size=sp(13))
        self.content.add_widget(self.files_label)

        self.options = vbox()
        self.content.add_widget(self.options)
        self._build_panels()

        self.run_btn = Button(
            text="Запустить",
            size_hint_y=None,
            height=dp(56),
            font_size=sp(17),
            background_color=(0.15, 0.65, 0.35, 1),
        )
        self.run_btn.bind(on_release=lambda *_: self.on_run())
        self.content.add_widget(self.run_btn)

        self.log = WrapLabel(font_size=sp(13), color=(0.85, 0.85, 0.85, 1))
        self.content.add_widget(self.log)

        self.set_tool("clean")
        self.refresh_files()

    # ───────── панели настроек ─────────
    def _build_panels(self):
        self.panels = {"clean": vbox(), "convert": vbox(), "split": vbox()}

        # конвертер: галочки форматов
        panel = self.panels["convert"]
        panel.add_widget(WrapLabel(text="Во что конвертировать:", font_size=sp(15)))
        self.convert_checks = {}
        for code, title in CONVERT_FORMATS:
            row = BoxLayout(size_hint_y=None, height=dp(44))
            check = CheckBox(size_hint_x=None, width=dp(48), active=(code == "epub"))
            label = Label(text=title, halign="left", valign="middle", font_size=sp(16))
            label.bind(size=lambda w, s: setattr(w, "text_size", s))
            row.add_widget(check)
            row.add_widget(label)
            panel.add_widget(row)
            self.convert_checks[code] = check

        # главы: режим, лимит и формат
        panel = self.panels["split"]
        panel.add_widget(WrapLabel(text="Как резать:", font_size=sp(15)))
        self.mode_headings = ToggleButton(
            text="По устройству книги (главы, песни, части)",
            group="splitmode",
            allow_no_selection=False,
            state="down",
            size_hint_y=None,
            height=dp(46),
        )
        self.mode_chars = ToggleButton(
            text="По числу символов",
            group="splitmode",
            allow_no_selection=False,
            size_hint_y=None,
            height=dp(46),
        )
        self.limit = TextInput(
            text="20000",
            input_filter="int",
            multiline=False,
            size_hint_y=None,
            height=dp(44),
            hint_text="Символов в одной части (от 500)",
        )
        self.limit.bind(focus=lambda _w, f: f and setattr(self.mode_chars, "state", "down"))
        panel.add_widget(self.mode_headings)
        panel.add_widget(self.mode_chars)
        panel.add_widget(self.limit)
        panel.add_widget(WrapLabel(text="Формат результата:", font_size=sp(15)))
        self.split_format = Spinner(
            text=SPLIT_FORMATS[0][0],
            values=[t for t, _ in SPLIT_FORMATS],
            size_hint_y=None,
            height=dp(46),
        )
        panel.add_widget(self.split_format)

    def set_tool(self, key):
        self.tool = key
        self.desc.text = DESCRIPTIONS[key]
        self.options.clear_widgets()
        self.options.add_widget(self.panels[key])
        self.scroll.scroll_y = 1

    # ───────── файлы ─────────
    def refresh_files(self):
        if not self.files:
            self.files_label.text = "Книги не выбраны."
            return
        names = [os.path.basename(p) for p in self.files]
        lines = [f"Выбрано книг: {len(names)}"] + [f"• {n}" for n in names[:8]]
        if len(names) > 8:
            lines.append(f"… и ещё {len(names) - 8}")
        self.files_label.text = "\n".join(lines)

    def on_pick(self):
        if self.busy:
            return
        self.pick_no += 1
        dest = os.path.join(self.inputs_dir, str(self.pick_no))
        try:
            androidio.pick_files(
                dest,
                lambda paths, err: Clock.schedule_once(lambda _dt: self._picked(dest, paths, err)),
            )
        except Exception as e:
            self.say(f"Не удалось открыть выбор файлов: {e}")

    def _picked(self, dest, paths, err):
        if err:
            self.say(err)
        if paths:
            # новая подборка заменяет прежнюю
            for name in os.listdir(self.inputs_dir):
                if os.path.join(self.inputs_dir, name) != dest:
                    shutil.rmtree(os.path.join(self.inputs_dir, name), ignore_errors=True)
            self.files = sorted(paths, key=lambda p: os.path.basename(p).lower())
            self.refresh_files()
        else:
            shutil.rmtree(dest, ignore_errors=True)

    # ───────── запуск ─────────
    def say(self, text):
        self.log.text = (self.log.text + "\n" + text).strip()
        Clock.schedule_once(lambda _dt: setattr(self.scroll, "scroll_y", 0), 0.1)

    def collect_options(self):
        if self.tool == "clean":
            return {}
        if self.tool == "convert":
            formats = [code for code, c in self.convert_checks.items() if c.active]
            if not formats:
                self.say("Отметьте хотя бы один формат.")
                return None
            return {"formats": formats}
        mode, params = "headings", {}
        if self.mode_chars.state == "down":
            digits = self.limit.text.replace(" ", "")
            if not digits.isdigit() or int(digits) < 500:
                self.say("Введите число символов не меньше 500, например 20000.")
                return None
            mode, params = "chars", {"limit": int(digits)}
        fmt = dict(SPLIT_FORMATS)[self.split_format.text]
        return {"mode": mode, "params": params, "fmt": fmt}

    def on_run(self):
        if self.busy:
            return
        if not self.files:
            self.say("Сначала выберите книги.")
            return
        options = self.collect_options()
        if options is None:
            return
        self.busy = True
        self.run_btn.disabled = True
        self.pick_btn.disabled = True
        self.run_btn.text = "Работаю…"
        self.log.text = ""
        threading.Thread(
            target=self._worker, args=(self.tool, list(self.files), options), daemon=True
        ).start()

    def _worker(self, tool, files, options):
        def log(msg):
            Clock.schedule_once(lambda _dt: self.say(msg))

        count = None
        try:
            count = jobs.execute(
                tool, files, options, self.work_dir, androidio.publish, log
            )
        except Exception:
            log("Ошибка:\n" + traceback.format_exc(limit=3))
        Clock.schedule_once(lambda _dt: self._finish(count))

    def _finish(self, count):
        self.busy = False
        self.run_btn.disabled = False
        self.pick_btn.disabled = False
        self.run_btn.text = "Запустить"
        if count:
            self.say(f"\nСохранено файлов: {count}.\nИщите в «Загрузки» → «Книги».")
        elif count == 0:
            self.say("\nНичего не сохранилось.")


class KnigiApp(App):
    title = "Книги"

    def build(self):
        work = os.path.join(self.user_data_dir, "work")
        os.makedirs(work, exist_ok=True)
        return Root(work)

    def on_start(self):
        androidio.ensure_permissions()

    def on_pause(self):
        return True  # приложение не перезапускается, пока открыт выбор файлов


if __name__ == "__main__":
    KnigiApp().run()
