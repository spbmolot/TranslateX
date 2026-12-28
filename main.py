"""
TranslateX — Перевод текста с экрана в реальном времени.
Точка входа: DPI, Qt, склейка компонентов.

Логика работы (как Bandicam):
1. Пользователь выбирает область через трей или настраиваемую горячую клавишу.
2. Выбирает область экрана (затемнённый fullscreen + drag)
3. Появляется рамка-фрейм с кнопками "Старт / Стоп / Закрыть"
4. Рамку можно перемещать и ресайзить
5. Нажатие "Старт" — начинается захват, OCR, перевод, overlay
6. Нажатие "Стоп" — перевод останавливается, рамка остаётся
7. Закрыть рамку — всё скрывается
"""
import configparser
import copy
import logging
import logging.handlers
import os
import sys
from pathlib import Path

from utils.win32_utils import monitor_bounds_at, request_existing_frame, set_dpi_awareness

set_dpi_awareness()

# A shortcut launched again can restore the running window before importing OCR.
if __name__ == "__main__" and request_existing_frame():
    sys.exit(0)

# Принудительная UTF-8 кодировка для stdout/stderr на Windows
# (иначе русский текст в логах падает с UnicodeEncodeError на cp1251).
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

# ── Подготовка окружения ДО импорта нативных библиотек ────────────────────
# KMP_DUPLICATE_LIB_OK=TRUE: разрешает одновременную загрузку нескольких
# копий OpenMP-рантайма (ctranslate2 приносит свой libiomp5md.dll).
os.environ["KMP_DUPLICATE_LIB_OK"] = "TRUE"
os.environ.setdefault("OMP_NUM_THREADS", "1")
os.environ.setdefault("MKL_NUM_THREADS", "1")


def _preload_bundled_crt() -> None:
    """
    В PyInstaller-сборке загружаем MSVC CRT из корня _internal/ ДО PyQt5.
    onnxruntime/ctranslate2 собраны новым MSVC; если первой загрузится
    более старая копия CRT, их DllMain падает с WinError 1114.
    torch в сборку больше не входит — его preload здесь не нужен.
    """
    if not getattr(sys, "frozen", False) or os.name != "nt":
        return

    import ctypes

    base = Path(sys.executable).parent
    internal = base / "_internal" if (base / "_internal").is_dir() else base
    try:
        os.add_dll_directory(str(internal))
    except (AttributeError, OSError) as e:
        print(f"[TranslateX] add_dll_directory({internal}) failed: {e}", file=sys.stderr)

    for name in ("vcruntime140.dll", "vcruntime140_1.dll", "msvcp140.dll",
                 "msvcp140_1.dll", "msvcp140_2.dll", "concrt140.dll"):
        path = internal / name
        if not path.exists():
            continue
        try:
            ctypes.WinDLL(str(path))
        except OSError as e:
            print(f"[TranslateX] preload {name} failed: {e}", file=sys.stderr)


_preload_bundled_crt()

from PyQt5.QtCore import QObject, QRect, Qt, pyqtSlot, QTimer
from PyQt5.QtWidgets import QApplication

from core.config_validator import validate_and_fix, log_issues
from core.hints import AUTO_LANGUAGE_HINT, AutoLanguageHint
from core.shortcuts import HOTKEY_DEFAULTS, migrate_hotkeys
from core.pipeline import AppController
from ui.overlay import TranslationOverlay
from ui.selector import RegionSelector
from ui.region_frame import RegionFrame
from ui.history_panel import HistoryPanel
from ui.settings_dialog import SettingsDialog
from ui.theme import apply_theme
from ui.tray import SystemTray
from ui.update_checker import UpdateChecker
from core import secret_store, updates
from core.paths import config_path, history_path, log_path, user_data_dir, ensure_user_config
from utils.dpi_geometry import logical_to_native

# Уровень логирования — переключается переменной окружения TRANSLATEX_LOG=DEBUG
_log_level_name = os.environ.get("TRANSLATEX_LOG", "INFO").upper()
_log_level = getattr(logging, _log_level_name, logging.INFO)

# Файл лога — в пользовательской папке (%APPDATA%\TranslateX), а не рядом с .exe:
# Program Files доступен только на чтение, и апдейт не должен затирать лог.
user_data_dir()  # гарантируем существование каталога до открытия лог-файла
_LOG_FILE = log_path()
_log_handlers = [logging.StreamHandler(sys.stdout)]
try:
    # Ротация вместо перезаписи: лог прошлого запуска (в т.ч. упавшего)
    # сохраняется — translatex.log + до 3 архивов по 2 МБ.
    _log_handlers.append(logging.handlers.RotatingFileHandler(
        str(_LOG_FILE), maxBytes=2 * 1024 * 1024, backupCount=3, encoding="utf-8"))
except Exception as _e:
    print(f"[TranslateX] cannot open log file: {_e}", file=sys.stderr)

logging.basicConfig(
    level=_log_level,
    format="%(asctime)s.%(msecs)03d [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    handlers=_log_handlers,
)
logger = logging.getLogger(__name__)
try:
    from core.__version__ import __version__ as _APP_VERSION
except Exception:  # pragma: no cover
    _APP_VERSION = "?"
logger.info(
    f"TranslateX v{_APP_VERSION} | logging={_log_level_name} | log={_LOG_FILE}"
)

# Пользовательский config.ini — в %APPDATA%\TranslateX. ensure_user_config()
# при первом запуске мигрирует config от прежней установки или создаёт его из
# дефолтного шаблона, вшитого в дистрибутив.
CONFIG_PATH = config_path()


def load_config() -> configparser.ConfigParser:
    ensure_user_config()
    config = configparser.ConfigParser()
    if CONFIG_PATH.exists():
        config.read(str(CONFIG_PATH), encoding="utf-8")
        # Ключ DeepL от прежних версий лежал открытым текстом — шифруем (DPAPI).
        secret_store.migrate_config_file(config, CONFIG_PATH)
    # Обучение показываем только на чистой установке, не после обновления.
    first_run = not config.has_section("general")
    migrate_hotkeys(config)
    defaults = {
        "general": {
            **HOTKEY_DEFAULTS,
            "capture_interval_ms": "1500",
            "cache_ttl_seconds": "3600",
            "cache_max_size": "500",
        },
        "languages": {"source_lang": "auto", "target_lang": "ru"},
        # provider: google | deepl | local_fast (OPUS-MT, CPU) |
        # local_llm (TranslateGemma через llama.cpp, GPU или CPU)
        "translation": {"provider": "google", "deepl_api_key": ""},
        "local": {
            # Где лежат скачанные модели; пусто = %LOCALAPPDATA%\\TranslateX\\models
            "models_dir": "",
            # auto — видеокарта, если подходит, иначе процессор | gpu | cpu
            "llm_device": "auto",
        },
        "overlay": {
            # inpaint: bbox заливается сэмплированным цветом фона, оригинал
            # полностью скрыт (стиль Google Lens). outline — прежний стиль:
            # текст с обводкой поверх оригинала.
            "style": "inpaint",
            # Исключать overlay из захвата экрана (WDA_EXCLUDEFROMCAPTURE,
            # Win10 2004+): перевод не мерцает при каждом кадре. false —
            # прежний hide/show (или если exclusion глючит на конкретной
            # машине — проверка: scripts/check_capture_exclusion.py).
            "exclude_from_capture": "true",
            "opacity": "0.0",  # для style=outline: прозрачный фон, текст с обводкой
            "font_size": "13",
            "auto_font": "true",
            "font_color": "#ffffff",
            "bg_color": "#1a1a2e",
            "min_confidence": "0.4",
        },
        "ocr": {
            # onnx (onnxruntime, без torch — по умолчанию) | easyocr (только
            # если пакет easyocr установлен; в дистрибутив не входит)
            "backend": "onnx",
            "gpu": "false",
            # Склейка OCR-строк в абзацы перед переводом (качество перевода)
            "group_paragraphs": "true",
            # PERF-002: даунсэмпл кадра перед OCR: auto | off | коэффициент 0..1
            "downscale": "auto",
            # PERF-007: пропуск детектора на стабильных кадрах (recognize-only
            # по кэшированным боксам, полный detect каждый 3-й прогон)
            "detector_skip": "true",
        },
        "ui": {
            "theme": "auto",  # auto | light | dark (U3)
            "onboarding_done": "false" if first_run else "true",
        },
        # Раз в сутки смотреть последний релиз на GitHub и показывать
        # «доступна версия X» в трее. false — не проверять.
        "updates": {"check": "true"},
    }
    for section, values in defaults.items():
        if not config.has_section(section):
            config.add_section(section)
        for key, value in values.items():
            if not config.has_option(section, key):
                config.set(section, key, value)

    # A2: валидация значений (типы/диапазоны/whitelist) после применения
    # дефолтов. Битые поля чинятся in-place — приложение всегда стартует
    # с рабочим config'ом. issues вернутся в main() для показа пользователю.
    config._validation_issues = validate_and_fix(config)  # type: ignore[attr-defined]
    log_issues(config._validation_issues)  # type: ignore[attr-defined]
    return config


class App(QObject):
    def __init__(self, qapp: QApplication, config: configparser.ConfigParser):
        super().__init__()
        self._config = config
        self._qapp = qapp
        self._fullscreen_screen = None
        self._selection_previous = None
        self._shutting_down = False
        self._workers_stopped = True
        qapp.screenRemoved.connect(self._on_screen_removed)

        # Компоненты
        self._controller = AppController(config)
        # Режим окна overlay зависит от стиля: inpaint → opaque+mask
        # (совместим с WDA-исключением из захвата, перевод не мерцает);
        # outline → translucent (hide/show fallback). Смена стиля в
        # настройках пересоздаёт overlay (_recreate_overlay_if_needed).
        self._overlay = TranslationOverlay(opaque_mode=self._overlay_opaque_mode(config))
        self._selector = RegionSelector()
        self._frame = RegionFrame()
        self._history = HistoryPanel(storage_path=history_path())
        self._auto_hint = AutoLanguageHint()
        self._tray = SystemTray()

        self._ocr_ready = False
        self._hotkeys = None  # utils.hotkeys.GlobalHotkeys, создаётся лениво

        # Сигналы контроллера
        self._controller.translation_ready.connect(self._on_translation_ready)
        # История переводов: пишет в HistoryPanel при каждом успешном переводе
        self._controller.translation_ready.connect(self._history.add_entries)
        self._controller.ocr_ready.connect(self._on_ocr_ready)
        # PERF-003: OCR грузится лениво при первом Старте — спиннер по сигналу
        self._controller.ocr_loading.connect(self._frame.set_ocr_loading)
        self._controller.ocr_loading.connect(self._tray.set_ocr_loading)
        self._controller.status_message.connect(self._tray.set_status)
        # Сбой/восстановление сервиса перевода — показываем явно, а не только в логе
        self._controller.translation_failed.connect(self._on_translation_failed)
        self._controller.translation_recovered.connect(self._on_translation_recovered)
        # Overlay не должен попадать в кадр захвата
        self._wire_overlay(self._overlay)
        # Счётчики в тулбаре фрейма
        self._controller.ocr_progress.connect(self._frame.on_capture_done)
        self._controller.ocr_progress.connect(self._on_ocr_progress)
        self._controller.translation_progress.connect(self._frame.on_translation_done)

        # Сигналы селектора → фрейм
        self._selector.region_selected.connect(self._on_region_selected)
        self._selector.cancelled.connect(self._on_selector_cancelled)

        # Сигналы фрейма
        self._frame.start_requested.connect(self._start_translation)
        self._frame.stop_requested.connect(self._stop_translation)
        self._frame.close_requested.connect(self._close_frame)
        self._frame.region_changed.connect(self._on_region_moved)
        self._frame.select_region_requested.connect(self._show_selector)
        # Пауза/возобновление перевода при перетаскивании или ресайзе рамки.
        self._frame.translation_pause_requested.connect(self._controller.pause)
        self._frame.translation_resume_requested.connect(self._controller.resume)
        self._frame.settings_requested.connect(self._show_settings)
        self._frame.history_requested.connect(self._show_history)
        self._frame.pause_toggle_requested.connect(self._controller.toggle_pause)
        # AppController «пингует» рамку, чтобы она показывала paused/resumed UI.
        self._controller.user_pause_changed.connect(self._frame.set_paused)
        self._controller.user_pause_changed.connect(self._tray.set_paused)

        # Сигналы трея
        self._tray.select_region_requested.connect(self._show_selector)
        self._tray.show_frame_requested.connect(self._restore_frame)
        self._tray.copy_requested.connect(self._copy_last_translation)
        self._tray.pause_toggle_requested.connect(self._controller.toggle_pause)
        self._tray.fullscreen_requested.connect(self._translate_fullscreen)
        self._tray.toggle_requested.connect(self._toggle_translation)
        self._tray.settings_requested.connect(self._show_settings)
        self._tray.quit_requested.connect(self._quit)

        # PERF-003: OCR не грузится при старте приложения — только при первом
        # запуске перевода. Трей показывает нейтральное «ожидание».
        self._update_shortcut_hints()
        self._tray.show()
        self._register_hotkeys()
        self._show_default_frame()
        self._qapp.aboutToQuit.connect(self._shutdown)

        self._update_checker = UpdateChecker(self)
        self._update_checker.update_available.connect(self._tray.set_update_available)
        if updates.is_enabled(config):
            self._update_checker.start()

        if not config.getboolean("ui", "onboarding_done", fallback=True):
            # После старта цикла событий: рамка уже на экране, диалог — поверх.
            QTimer.singleShot(0, self._show_onboarding)

    @pyqtSlot()
    def _show_onboarding(self) -> None:
        from ui.onboarding import OnboardingDialog
        from ui.settings_dialog import save_config
        keys = self._config["general"]
        dialog = OnboardingDialog(
            self._config.get("languages", "source_lang", fallback="auto"),
            self._config.get("languages", "target_lang", fallback="ru"),
            keys.get("hotkey_select", ""), keys.get("hotkey_toggle", ""))
        dialog.setWindowFlag(Qt.WindowStaysOnTopHint, True)
        config = copy.deepcopy(self._config)
        if dialog.exec_():
            config["languages"]["source_lang"], config["languages"]["target_lang"] = (
                dialog.languages())
        config["ui"]["onboarding_done"] = "true"
        try:
            save_config(config)
        except (OSError, ValueError, configparser.Error) as e:
            logger.warning(f"Не удалось сохранить config.ini: {e}")
        self._on_settings_saved(config)

    @pyqtSlot(int)
    def _on_ocr_progress(self, blocks: int) -> None:
        source = self._config.get("languages", "source_lang", fallback="auto")
        if self._auto_hint.observe(blocks, source):
            self._tray.notify(AUTO_LANGUAGE_HINT)
            if self._frame.isVisible():
                self._frame.show_toast("Текст не распознан — выберите исходный язык")

    # ── Overlay: режим окна и пересоздание ────────────────────────────

    @staticmethod
    def _overlay_opaque_mode(config: configparser.ConfigParser) -> bool:
        return config.get("overlay", "style", fallback="inpaint") == "inpaint"

    def _wire_overlay(self, overlay: TranslationOverlay) -> None:
        self._controller.capture_about_to_start.connect(overlay.hide_overlay_for_capture)
        self._controller.capture_finished.connect(overlay.restore_after_capture)

    def _recreate_overlay_if_needed(self) -> None:
        """WA_TranslucentBackground нельзя переключить у живого окна —
        при смене режима (inpaint↔outline) overlay пересоздаётся."""
        want_opaque = self._overlay_opaque_mode(self._config)
        if want_opaque == self._overlay._opaque_mode:
            return
        old = self._overlay
        try:
            self._controller.capture_about_to_start.disconnect(old.hide_overlay_for_capture)
            self._controller.capture_finished.disconnect(old.restore_after_capture)
        except TypeError:
            pass
        old.hide_overlay()
        old.deleteLater()
        self._overlay = TranslationOverlay(opaque_mode=want_opaque)
        self._wire_overlay(self._overlay)
        logger.info(f"Overlay пересоздан: opaque_mode={want_opaque}")

    # ── Горячие клавиши ──────────────────────────────────────────────

    def _update_shortcut_hints(self) -> None:
        keys = self._config["general"]
        self._tray.set_shortcuts(*(keys.get(key, HOTKEY_DEFAULTS[key]) for key in (
            "hotkey_select", "hotkey_toggle", "hotkey_fullscreen", "hotkey_copy")))
        self._frame.set_pause_shortcut(keys.get("hotkey_pause", ""))

    def _register_hotkeys(self) -> None:
        """Глобальные хоткеи через Win32 RegisterHotKey (utils/hotkeys.py).
        Занятые или неразобранные сочетания не блокируют остальные —
        о них сообщаем пользователю уведомлением из трея."""
        cfg = self._config
        bindings = [
            ("Выбор области",
             cfg.get("general", "hotkey_select", fallback=HOTKEY_DEFAULTS["hotkey_select"]),
             self._show_selector),
            ("Вкл/выкл перевод",
             cfg.get("general", "hotkey_toggle", fallback=""),
             self._toggle_translation),
            ("Пауза",
             cfg.get("general", "hotkey_pause", fallback=""),
             self._controller.toggle_pause),
            ("Скопировать перевод",
             cfg.get("general", "hotkey_copy", fallback=""),
             self._copy_last_translation),
            ("Перевести весь экран",
             cfg.get("general", "hotkey_fullscreen", fallback=""),
             self._translate_fullscreen),
        ]
        try:
            if self._hotkeys is None:
                from utils.hotkeys import GlobalHotkeys
                self._hotkeys = GlobalHotkeys(on_activate=self._restore_frame)
            self._hotkeys.unregister_all()
            problems = self._hotkeys.register_all(bindings)
        except Exception as e:
            logger.warning(f"Не удалось зарегистрировать горячие клавиши: {e}")
            return
        logger.info(
            "Горячие клавиши: " + ", ".join(f"{t}={h}" for t, h, _ in bindings if h)
        )
        if problems:
            for p in problems:
                logger.warning(f"Горячая клавиша не зарегистрирована: {p}")
            self._tray.notify(
                "Не работают горячие клавиши:\n" + "\n".join(problems) +
                "\nИзмените сочетания в Настройках.",
                warning=True,
            )

    # ── OCR готовность ───────────────────────────────────────────────

    @pyqtSlot()
    def _on_ocr_ready(self) -> None:
        self._ocr_ready = True
        self._tray.set_status("готов")
        # Скрываем индикатор «загрузка OCR…» в тулбаре рамки.
        self._frame.set_ocr_ready()
        logger.info("OCR-движок инициализирован")

    # ── Выбор области ────────────────────────────────────────────────

    @pyqtSlot()
    def _show_selector(self) -> None:
        if self._selection_previous is not None or QApplication.activeModalWidget():
            return
        self._selection_previous = (
            self._frame.isVisible(), self._controller._active,
            self._controller._user_paused, self._fullscreen_screen)
        if self._controller._active:
            self._stop_translation()
            self._frame.set_translating(False)
        self._frame.hide()
        self._selector.activate()

    @pyqtSlot()
    def _on_selector_cancelled(self) -> None:
        logger.info("Выбор области отменён")
        previous, self._selection_previous = self._selection_previous, None
        if previous is None:
            return
        was_visible, active, paused, screen = previous
        if was_visible:
            self._frame.show()
            self._frame.raise_()
        if active:
            if screen is not None and screen in self._qapp.screens():
                self._start_fullscreen(screen)
            elif was_visible:
                self._start_translation()
                self._frame.set_translating(True)
            if paused and self._controller._active:
                self._controller.toggle_pause()

    @pyqtSlot()
    def _restore_frame(self) -> None:
        if self._shutting_down:
            return
        modal = QApplication.activeModalWidget()
        if modal is not None:
            modal.raise_()
            modal.activateWindow()
            return
        if self._selection_previous is not None:
            self._selector.cancel()
        if self._fullscreen_screen is not None:
            self._stop_translation()
        self._frame.showNormal()
        self._frame.raise_()
        self._frame.activateWindow()

    def _show_default_frame(self) -> None:
        """Показываем рамку по центру ТОГО монитора, где сейчас курсор —
        чтобы на multi-monitor рамка всегда появлялась под рукой пользователя,
        а не на primary-экране в чужой части стола."""
        from PyQt5.QtGui import QCursor
        cursor_pos = QCursor.pos()
        screen = QApplication.screenAt(cursor_pos) or QApplication.primaryScreen()
        avail = screen.availableGeometry()
        w, h = min(640, avail.width() - 8), min(220, avail.height() - 80)
        rect = QRect(
            avail.x() + (avail.width() - w) // 2,
            avail.y() + (avail.height() - h) // 2,
            w, h,
        )
        # show_at сам эмитит region_changed → _on_region_moved → set_region
        self._frame.show_at(rect, screen)
        logger.info(
            f"Рамка захвата показана: {rect.width()}×{rect.height()} "
            f"на экране '{screen.name()}'"
        )

    @pyqtSlot(QRect)
    def _on_region_selected(self, region: QRect) -> None:
        """Область выбрана → показываем фрейм Bandicam-style."""
        self._selection_previous = None
        if self._fullscreen_screen is not None:
            self._stop_translation()
        # show_at сам эмитит region_changed → set_region
        self._frame.show_at(region, self._selector.selected_screen)
        logger.info(f"Область закреплена: {region.width()}×{region.height()}")

    @pyqtSlot(QRect)
    def _on_region_moved(self, region: QRect) -> None:
        """Фрейм перемещён/ресайзнут — обновляем область захвата."""
        if self._fullscreen_screen is None and self._frame.windowHandle() is not None:
            if self._controller.set_region(region, self._frame.capture_native_rect()):
                self._overlay.hide_overlay()

    # ── Старт / Стоп / Закрыть ───────────────────────────────────────

    @pyqtSlot()
    def _start_translation(self) -> None:
        # PERF-003: не блокируем запуск, пока OCR не готов — pipeline сам
        # лениво поднимет worker, покажет «Загрузка OCR…» и начнёт переводить,
        # как только Reader догрузится (клик второй раз не нужен).
        region = self._frame.capture_rect()
        self._on_region_moved(region)
        self._controller.start()
        self._tray.set_active(True)

    @pyqtSlot()
    def _stop_translation(self) -> None:
        screen = self._fullscreen_screen
        if screen is not None:
            screen.geometryChanged.disconnect(self._refresh_fullscreen_region)
            screen.logicalDotsPerInchChanged.disconnect(self._refresh_fullscreen_region)
            self._fullscreen_screen = None
        self._controller.stop()
        self._overlay.hide_overlay()
        self._tray.set_active(False)

    @pyqtSlot()
    def _close_frame(self) -> None:
        self._stop_translation()
        self._frame.hide()

    @pyqtSlot()
    def _toggle_translation(self) -> None:
        if self._selection_previous is not None:
            return
        if self._controller._active:
            self._stop_translation()
            self._frame.set_translating(False)
        else:
            if not self._frame.isVisible():
                self._restore_frame()
            if self._frame.isVisible():
                self._start_translation()
                self._frame.set_translating(True)

    # ── Результат перевода ───────────────────────────────────────────

    @pyqtSlot(object, QRect)
    def _on_translation_ready(self, blocks: list, region: QRect) -> None:
        self._overlay.apply_config(
            opacity=self._config.getfloat("overlay", "opacity", fallback=0.0),
            font_size=self._config.getint("overlay", "font_size", fallback=13),
            font_color=self._config.get("overlay", "font_color", fallback="#ffffff"),
            bg_color=self._config.get("overlay", "bg_color", fallback="#1a1a2e"),
            auto_font=self._config.getboolean("overlay", "auto_font", fallback=True),
            style=self._config.get("overlay", "style", fallback="inpaint"),
            exclude_from_capture=self._config.getboolean(
                "overlay", "exclude_from_capture", fallback=True),
        )
        screen = self._fullscreen_screen or self._frame.screen()
        self._overlay.update_blocks(blocks, region, screen, self._controller.native_region)

    @pyqtSlot(str)
    def _on_translation_failed(self, reason: str) -> None:
        self._tray.notify(
            f"Не удалось перевести: {reason}.\n"
            "Показан оригинал, попытки повторяются автоматически.",
            warning=True,
        )
        if self._frame.isVisible():
            self._frame.show_toast("Ошибка перевода")

    @pyqtSlot()
    def _on_translation_recovered(self) -> None:
        if self._frame.isVisible():
            self._frame.show_toast("Перевод восстановлен")

    # ── Полноэкранный перевод (как «перевести страницу» у Яндекса) ────

    @pyqtSlot()
    def _translate_fullscreen(self) -> None:
        """Переводит весь монитор под курсором одним действием — рамка не
        нужна. Остановить перевод можно из меню трея."""
        from PyQt5.QtGui import QCursor
        if self._selection_previous is not None or QApplication.activeModalWidget():
            return
        screen = QApplication.screenAt(QCursor.pos()) or QApplication.primaryScreen()
        self._start_fullscreen(screen)

    def _start_fullscreen(self, screen) -> None:
        self._stop_translation()
        self._frame.set_translating(False)
        self._frame.hide()
        self._fullscreen_screen = screen
        screen.geometryChanged.connect(self._refresh_fullscreen_region)
        screen.logicalDotsPerInchChanged.connect(self._refresh_fullscreen_region)
        self._refresh_fullscreen_region()
        self._controller.start()
        self._tray.set_active(True)
        logger.info(
            f"Полноэкранный перевод на экране '{screen.name()}'"
        )

    def _refresh_fullscreen_region(self, *_args) -> None:
        screen = self._fullscreen_screen
        if screen is None:
            return
        logical = screen.geometry()
        # Windows keeps monitor origins in physical pixels in Qt's desktop
        # layout. Use native bounds to include the last row/column at 125% etc.
        bounds = monitor_bounds_at(logical.x(), logical.y())
        native = QRect(*bounds) if bounds else logical_to_native(logical, screen)
        if self._controller.set_region(logical, native):
            self._overlay.hide_overlay()

    def _on_screen_removed(self, screen) -> None:
        if screen == self._fullscreen_screen:
            self._stop_translation()

    # ── Копирование перевода ────────────────────────────────────────

    @pyqtSlot()
    def _copy_last_translation(self) -> None:
        """Кладёт текст последнего перевода в буфер обмена. Overlay
        click-through и с него нельзя выделить текст — хоткей решает это."""
        text = self._controller.last_translation_text()
        if not text:
            self._tray.set_status("нет перевода для копирования")
            return
        QApplication.clipboard().setText(text)
        self._tray.set_status("перевод скопирован")
        if self._frame.isVisible():
            self._frame.show_toast("Скопировано")
        logger.info(f"Перевод скопирован в буфер ({len(text)} символов)")

    # ── Настройки ────────────────────────────────────────────────────

    @pyqtSlot()
    def _show_settings(self) -> None:
        dialog = SettingsDialog(self._config, self._frame if self._frame.isVisible() else None)
        dialog.settings_saved.connect(self._on_settings_saved)
        dialog.exec_()

    @pyqtSlot()
    def _show_history(self) -> None:
        """Открывает (или поднимает) non-modal окно истории переводов."""
        self._history.show()
        self._history.raise_()
        self._history.activateWindow()

    @pyqtSlot(object)
    def _on_settings_saved(self, config: configparser.ConfigParser) -> None:
        self._config = config
        self._controller.reload_config(config)
        self._recreate_overlay_if_needed()
        # U3: реаплай темы (вдруг пользователь переключил light↔dark в Настройках).
        apply_theme(self._qapp, config.get("ui", "theme", fallback="auto"))
        # Перекрасить кастомную рамку (тулбар/бордюр рисуются вручную, не через QSS).
        self._frame.refresh_theme()
        self._update_shortcut_hints()
        self._register_hotkeys()
        self._auto_hint.reset()

    # ── Выход ────────────────────────────────────────────────────────

    @pyqtSlot()
    def _quit(self) -> None:
        self._shutdown()
        self._qapp.quit()

    @pyqtSlot()
    def _shutdown(self) -> None:
        if self._shutting_down:
            return
        self._shutting_down = True
        logger.info("Завершение TranslateX")
        self._close_frame()
        self._overlay.hide()
        self._history.hide()
        self._history.flush()
        if self._hotkeys is not None:
            self._hotkeys.close()
        self._workers_stopped = self._controller.shutdown()


def _install_excepthook() -> None:
    """
    Ставит глобальный sys.excepthook и threading.excepthook, чтобы ЛЮБОЕ
    необработанное исключение (в т.ч. из Qt-слота) попадало в translatex.log
    с полным traceback. Без этого PyQt5 просто роняет Qt5Core с 0xc0000409
    и мы не видим Python-причину.
    """
    import threading as _threading
    _orig_excepthook = sys.excepthook

    import time as _time
    _dialog_state = {"open": False, "last_ts": 0.0}

    def _show_crash_dialog(exc_type, exc_value) -> None:
        """Сообщает пользователю о сбое. Только из GUI-потока, не чаще раза
        в 30 с и не поверх уже открытого диалога (ошибка в таймере иначе
        засыпала бы экран окнами)."""
        if QApplication.instance() is None:
            return
        if _threading.current_thread() is not _threading.main_thread():
            return
        now = _time.monotonic()
        if _dialog_state["open"] or (
            _dialog_state["last_ts"] and now - _dialog_state["last_ts"] < 30
        ):
            return
        _dialog_state["open"] = True
        try:
            from PyQt5.QtWidgets import QMessageBox
            QMessageBox.critical(
                None,
                "TranslateX — ошибка",
                "Произошла непредвиденная ошибка:\n\n"
                f"{exc_type.__name__}: {exc_value}\n\n"
                "Приложение продолжит работу, но может вести себя нестабильно. "
                f"Подробности записаны в лог:\n{_LOG_FILE}",
            )
        finally:
            _dialog_state["open"] = False
            _dialog_state["last_ts"] = _time.monotonic()

    def _hook(exc_type, exc_value, exc_tb):
        try:
            logger.critical(
                "UNCAUGHT EXCEPTION",
                exc_info=(exc_type, exc_value, exc_tb),
            )
        except Exception:
            pass
        _orig_excepthook(exc_type, exc_value, exc_tb)
        if not issubclass(exc_type, KeyboardInterrupt):
            try:
                _show_crash_dialog(exc_type, exc_value)
            except Exception:
                pass

    def _thread_hook(args):
        logger.critical(
            f"UNCAUGHT EXCEPTION in thread {args.thread.name}",
            exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
        )

    sys.excepthook = _hook
    _threading.excepthook = _thread_hook


def create_qapplication(argv) -> QApplication:
    QApplication.setAttribute(Qt.AA_EnableHighDpiScaling)
    QApplication.setAttribute(Qt.AA_UseHighDpiPixmaps)
    QApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
    return QApplication(argv)


def main() -> None:
    _install_excepthook()
    qapp = create_qapplication(sys.argv)
    qapp.setApplicationName("TranslateX")
    qapp.setQuitOnLastWindowClosed(False)

    # Второй экземпляр дал бы два трея, двойные хоткеи и два overlay
    # друг на друге — не запускаемся. Handle держим до конца процесса.
    from utils.win32_utils import acquire_single_instance
    instance_lock = acquire_single_instance("TranslateX.SingleInstance")
    if instance_lock is None:
        # Simultaneous launches: allow the first process to create its receiver.
        import time
        for _ in range(40):
            if request_existing_frame():
                return
            time.sleep(0.05)
        from PyQt5.QtWidgets import QMessageBox
        logger.info("TranslateX уже запущен — второй экземпляр завершается")
        QMessageBox.information(
            None,
            "TranslateX",
            "TranslateX уже запущен — значок находится в области уведомлений (трее).",
        )
        sys.exit(0)
    qapp._instance_lock = instance_lock  # type: ignore[attr-defined]

    config = load_config()

    # U3: применение темы оформления (auto/light/dark) ДО создания виджетов.
    apply_theme(qapp, config.get("ui", "theme", fallback="auto"))

    app = App(qapp, config)
    # A2: если при валидации config'а нашлись проблемы — показываем
    # неблокирующий QMessageBox.warning со списком (и тем, что починили).
    issues = getattr(config, "_validation_issues", []) or []
    if issues:
        from PyQt5.QtWidgets import QMessageBox
        details = "\n".join(f"• {m}" for m in issues)
        QMessageBox.warning(
            None,
            "TranslateX — config.ini",
            "Некоторые значения в config.ini были неверны и заменены на "
            "значения по умолчанию:\n\n" + details +
            "\n\nИсправленный конфиг сохранится при следующем 'Сохранить' в Настройках.",
        )

    result = qapp.exec_()
    if app._workers_stopped is False:
        # Cache and child-process cleanup have finished. An uninterruptible
        # native OCR call must not outlive its QThread during Qt destruction.
        logger.warning("Завершение процесса после тайм-аута остановки фоновой задачи")
        logging.shutdown()
        os._exit(result)
    sys.exit(result)


if __name__ == "__main__":
    main()
