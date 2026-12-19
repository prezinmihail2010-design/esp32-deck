#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""esp32-Deck — графический конфигуратор (customtkinter).

Строгий чёрно-белый минимализм:
    фон #0D0D0D, карточки #161616, рамки #2E2E2E,
    белый текст #FFFFFF, акцент — белая кнопка с чёрным текстом.

Возможности:
  * быстрый выбор/создание/удаление/сохранение пресетов;
  * независимые режимы 1/2/3 с сеткой 3×3 и тремя действиями энкодера;
  * редактор media / hotkey / f_key (F13..F24) / app;
  * статус фонового клиента, порт USB и кнопка перезапуска;
  * запись сочетания клавиш и выбор .exe через диалог.
"""

from __future__ import annotations

import bisect
import copy
import json
import logging
import math
import os
import queue
import subprocess
import sys
import threading
import time
import tkinter as tk
import uuid
import zlib
from pathlib import Path
from typing import Any, Callable, Optional
from tkinter import filedialog, messagebox

import customtkinter as ctk
import psutil

from config_store import (
    APP_DIR,
    BUTTON_KEYS,
    DEFAULT_BUTTON_ORDER,
    DEFAULT_MODE_NAMES,
    ENCODER_KEYS,
    F_KEYS,
    MEDIA_ACTIONS,
    MEDIA_ACTIONS_RU,
    MODE_SECTIONS,
    PRESETS_DIR,
    SCREENSAVER_MAX_FPS,
    SCREENSAVER_MAX_LOOP_SEC,
    SCREENSAVER_MAX_TIMEOUT_SEC,
    SCREENSAVER_MAX_VIDEO_BYTES,
    SCREENSAVER_MIN_FPS,
    SCREENSAVER_MIN_LOOP_SEC,
    SCREENSAVER_MIN_TIMEOUT_SEC,
    STATUS_PATH,
    UPLOAD_REQUEST_PATH,
    UPLOAD_SPOOL_PATH,
    UPLOAD_STATUS_PATH,
    ConfigError,
    action_detail,
    action_tag,
    action_title,
    default_presets,
    delete_preset,
    ensure_project_files,
    list_presets,
    load_config,
    load_preset,
    normalize_button_order,
    normalize_screensaver,
    read_json,
    resolve_active_preset_name,
    sanitize_preset_name,
    save_config,
    save_preset,
    set_active_preset,
    write_json_atomic,
)

# ---------------------------------------------------------------------------
#  Палитра и типографика
# ---------------------------------------------------------------------------
BG = "#0D0D0D"
CARD = "#161616"
CARD_ALT = "#1C1C1C"
BORDER = "#2E2E2E"
BORDER_SOFT = "#242424"
TEXT = "#FFFFFF"
MUTED = "#8C8C8C"
DIM = "#5A5A5A"
HOVER = "#222222"

TYPE_CHOICES = [
    ("media", "Медиа"),
    ("hotkey", "Комбинация клавиш"),
    ("f_key", "Клавиша F13–F24"),
    ("app", "Запуск приложения"),
    ("app_select", "Перебор приложений (MODE 2)"),
    ("none", "Нет действия"),
]
TYPE_LABEL = dict(TYPE_CHOICES)
LABEL_TYPE = {label: kind for kind, label in TYPE_CHOICES}

# Стартовый физический порядок хранится в config_store.DEFAULT_BUTTON_ORDER:
#   BTN 1   BTN 3   BTN 9
#   BTN 7   BTN 4   BTN 8
#   BTN 6   BTN 5   BTN 2
# Дальше порядок берётся из config.json["button_order"] и меняется мастером.

MEDIA_LABEL = dict(MEDIA_ACTIONS_RU)
MEDIA_ID_BY_LABEL = {label: key for key, label in MEDIA_LABEL.items()}


# ---------------------------------------------------------------------------
#  Подготовка видео-заставки для пульта: 320x240, настраиваемый FPS, JPEG 85
# ---------------------------------------------------------------------------
VIDEO_TARGET_WIDTH = 320
VIDEO_TARGET_HEIGHT = 240
VIDEO_TARGET_FPS = 10
VIDEO_JPEG_QUALITY = 85
SAVER_PHOTO_DURATION_SEC = 10
SAVER_PHOTO_FPS = 1
SAVER_IMAGE_SUFFIXES = frozenset({
    ".gif", ".webp", ".png", ".jpg", ".jpeg", ".bmp", ".tif", ".tiff",
})

# Угол хранится как поворот по часовой стрелке; 270° — это 90° против часовой.
VIDEO_ROTATION_CHOICES: tuple[tuple[int, str], ...] = (
    (0, "0° (Без поворота)"),
    (90, "90° по часовой"),
    (270, "90° против часовой"),
    (180, "180°"),
)
VIDEO_ROTATION_LABELS = {angle: label for angle, label in VIDEO_ROTATION_CHOICES}
VIDEO_ROTATION_BY_LABEL = {label: angle for angle, label in VIDEO_ROTATION_CHOICES}


def _normalize_video_rotation(value: Any) -> int:
    if isinstance(value, str):
        text = value.strip()
        if text in VIDEO_ROTATION_BY_LABEL:
            return VIDEO_ROTATION_BY_LABEL[text]
        value = text
    try:
        angle = int(value)
    except (TypeError, ValueError):
        return 0
    return angle if angle in VIDEO_ROTATION_LABELS else 0


def _rotate_video_frame(frame: Any, rotation: int) -> Any:
    """Повернуть исходный кадр до масштабирования и центральной обрезки."""
    import cv2

    if rotation == 0:
        return frame
    if rotation == 90:
        return cv2.rotate(frame, cv2.ROTATE_90_CLOCKWISE)
    if rotation == 180:
        return cv2.rotate(frame, cv2.ROTATE_180)
    if rotation == 270:
        return cv2.rotate(frame, cv2.ROTATE_90_COUNTERCLOCKWISE)
    raise ValueError(f"Неподдерживаемый поворот видео: {rotation}°")


def _prepare_video_frame(frame: Any, rotation: int) -> Any:
    """Повернуть, вписать по ширине/высоте без сплющивания и обрезать центр."""
    import cv2

    rotated = _rotate_video_frame(frame, rotation)
    if rotated is None or getattr(rotated, "size", 0) == 0:
        raise ValueError("Пустой кадр изображения")
    height, width = rotated.shape[:2]
    if width <= 0 or height <= 0:
        raise ValueError("Некорректный размер кадра изображения")

    # Масштаб "cover": меньшая сторона заполняет 320x240, вторая обрезается
    # по центру.  Пропорции исходного кадра сохраняются.
    scale = max(
        VIDEO_TARGET_WIDTH / float(width),
        VIDEO_TARGET_HEIGHT / float(height),
    )
    resized_width = max(VIDEO_TARGET_WIDTH, int(round(width * scale)))
    resized_height = max(VIDEO_TARGET_HEIGHT, int(round(height * scale)))
    resized = cv2.resize(
        rotated,
        (resized_width, resized_height),
        interpolation=cv2.INTER_LANCZOS4,
    )
    left = (resized_width - VIDEO_TARGET_WIDTH) // 2
    top = (resized_height - VIDEO_TARGET_HEIGHT) // 2
    return resized[
        top:top + VIDEO_TARGET_HEIGHT,
        left:left + VIDEO_TARGET_WIDTH,
    ].copy()


def _auto_saver_criteria_for_image(source: Path) -> tuple[int, int]:
    """Подобрать длительность и FPS для картинки или анимации.

    Обычное фото статично: повторяем кадр 10 секунд с частотой 1 кадр/с.
    У анимированного GIF/WebP берём длительность и темп из самого файла.
    """
    from PIL import Image

    with Image.open(source) as image:
        frame_count = int(getattr(image, "n_frames", 1) or 1)
        animated = bool(getattr(image, "is_animated", False)) and frame_count > 1
        if not animated:
            return SAVER_PHOTO_DURATION_SEC, SAVER_PHOTO_FPS

        total_ms = 0.0
        for index in range(frame_count):
            image.seek(index)
            try:
                duration_ms = float(image.info.get("duration", 100) or 100)
            except (TypeError, ValueError):
                duration_ms = 100.0
            if not math.isfinite(duration_ms) or duration_ms <= 0.0:
                duration_ms = 100.0
            total_ms += duration_ms

    duration_sec = total_ms / 1000.0 if total_ms > 0.0 else frame_count * 0.1
    loop_sec = max(
        SCREENSAVER_MIN_LOOP_SEC,
        min(SCREENSAVER_MAX_LOOP_SEC, int(round(duration_sec))),
    )
    fps = max(
        SCREENSAVER_MIN_FPS,
        min(SCREENSAVER_MAX_FPS, int(round(frame_count / max(duration_sec, 0.1)))),
    )
    return loop_sec, fps


def _iter_pillow_video_frames(
    cv2: Any,
    source_path: Path,
    total_frames: int,
    fps: int,
    rotation: int,
) -> Any:
    """Картинки, GIF и анимированные изображения через Pillow."""
    import numpy as np
    from PIL import Image, ImageOps, ImageSequence

    processed: list[Any] = []
    durations_ms: list[float] = []
    target_ms = total_frames * 1000.0 / float(fps)
    elapsed_ms = 0.0
    with Image.open(source_path) as image:
        for raw_frame in ImageSequence.Iterator(image):
            duration = raw_frame.info.get(
                "duration", image.info.get("duration", 100)
            )
            try:
                duration_ms = float(duration)
            except (TypeError, ValueError):
                duration_ms = 100.0
            if not math.isfinite(duration_ms) or duration_ms <= 0.0:
                duration_ms = 100.0
            rgb = ImageOps.exif_transpose(raw_frame).convert("RGB")
            bgr = cv2.cvtColor(np.asarray(rgb), cv2.COLOR_RGB2BGR)
            processed.append(_prepare_video_frame(bgr, rotation))
            durations_ms.append(duration_ms)
            elapsed_ms += duration_ms
            if elapsed_ms >= target_ms:
                break

    if not processed:
        raise ValueError(f"В файле нет кадров: {source_path.name}")

    ends_ms: list[float] = []
    total_ms = 0.0
    for duration_ms in durations_ms:
        total_ms += duration_ms
        ends_ms.append(total_ms)

    for out_index in range(total_frames):
        position_ms = (out_index * 1000.0 / float(fps)) % total_ms
        frame_index = bisect.bisect_right(ends_ms, position_ms)
        if frame_index >= len(processed):
            frame_index = len(processed) - 1
        yield out_index, processed[frame_index]


def _iter_opencv_video_frames(
    cv2: Any,
    source_path: Path,
    total_frames: int,
    fps: int,
    rotation: int,
) -> Any:
    """Видео через OpenCV: выбираем кадры по таймлайну и зацикливаем."""
    capture = cv2.VideoCapture(str(source_path))
    if not capture.isOpened():
        capture.release()
        raise ValueError(f"OpenCV не смог открыть видео: {source_path.name}")

    try:
        raw_fps = capture.get(cv2.CAP_PROP_FPS)
        source_fps = float(raw_fps) if raw_fps is not None else 0.0
        raw_count = capture.get(cv2.CAP_PROP_FRAME_COUNT)
        source_count = (
            int(round(float(raw_count)))
            if raw_count is not None and float(raw_count) > 0
            else 0
        )

        if (
            not math.isfinite(source_fps)
            or source_fps <= 0.01
            or source_fps > 1000.0
            or source_count <= 0
        ):
            # Контейнер не сообщил FPS/длительность: декодируем доступные кадры
            # и повторяем их, чтобы клип всегда занимал заданное время.
            fallback_frames: list[Any] = []
            while True:
                ok, frame = capture.read()
                if not ok:
                    break
                fallback_frames.append(_prepare_video_frame(frame, rotation))
            if not fallback_frames:
                raise ValueError(f"В видео нет читаемых кадров: {source_path.name}")
            for out_index in range(total_frames):
                yield out_index, fallback_frames[out_index % len(fallback_frames)]
            return

        source_ms = 1000.0 * source_count / source_fps
        current_index = 0
        for out_index in range(total_frames):
            # Каждый выходной кадр соответствует моменту out_index / fps.
            source_time_ms = (out_index * 1000.0 / float(fps)) % source_ms
            target_index = int(source_time_ms * source_fps / 1000.0 + 1e-6)
            if target_index >= source_count:
                target_index = source_count - 1
            if target_index < current_index:
                capture.release()
                capture = cv2.VideoCapture(str(source_path))
                if not capture.isOpened():
                    raise ValueError(
                        f"Не удалось переоткрыть видео: {source_path.name}"
                    )
                current_index = 0

            while current_index < target_index:
                if not capture.grab():
                    break
                current_index += 1

            ok, frame = capture.read()
            if not ok:
                # Некоторые контейнеры завышают CAP_PROP_FRAME_COUNT.  После
                # переоткрытия показываем последний реально прочитанный кадр.
                capture.release()
                capture = cv2.VideoCapture(str(source_path))
                if not capture.isOpened():
                    raise ValueError(
                        f"Не удалось переоткрыть видео: {source_path.name}"
                    )
                current_index = 0
                last_frame = None
                while current_index <= target_index:
                    ok, candidate = capture.read()
                    if not ok:
                        break
                    last_frame = candidate
                    current_index += 1
                if last_frame is None:
                    raise ValueError(
                        f"Не удалось прочитать кадр видео: {source_path.name}"
                    )
                frame = last_frame
            else:
                current_index += 1

            yield out_index, _prepare_video_frame(frame, rotation)
    finally:
        capture.release()


def convert_to_mjpeg(
    source: str | Path,
    output: str | Path,
    *,
    loop_sec: float = 10.0,
    fps: int = VIDEO_TARGET_FPS,
    rotation: int = 0,
    progress: Optional[Callable[[float, str], None]] = None,
) -> dict[str, Any]:
    """Сделать MJPEG 320x240 для /idle.mjpeg.

    Кадры поворачиваются до центральной обрезки, масштабируются Lanczos4,
    сжимаются OpenCV JPEG quality 85.  Число кадров равно
    loop_sec * fps. Статичная картинка повторяется на всю длительность.
    """
    import cv2

    source_path = Path(source)
    output_path = Path(output)
    if not source_path.is_file():
        raise FileNotFoundError(f"Файл не найден: {source_path}")

    fps_value = int(fps)
    if not (SCREENSAVER_MIN_FPS <= fps_value <= SCREENSAVER_MAX_FPS):
        raise ValueError(
            f"Частота кадров должна быть от {SCREENSAVER_MIN_FPS} "
            f"до {SCREENSAVER_MAX_FPS} FPS"
        )
    duration = float(loop_sec)
    if not math.isfinite(duration) or duration <= 0.0:
        raise ValueError("Длительность ролика должна быть положительной")
    total_frames = int(round(duration * fps_value))
    if total_frames <= 0:
        raise ValueError("Слишком короткий цикл видео")
    rotation_value = int(rotation)
    if rotation_value not in VIDEO_ROTATION_LABELS:
        raise ValueError(f"Неподдерживаемый поворот видео: {rotation_value}°")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = output_path.with_name(
        f".{output_path.name}.{uuid.uuid4().hex}.part"
    )
    max_bytes = int(SCREENSAVER_MAX_VIDEO_BYTES)
    written = 0
    crc = 0
    frames_written = 0

    if progress is not None:
        progress(0.0, "Подготовка кадров…")

    try:
        with open(temp_path, "wb") as handle:
            if source_path.suffix.lower() in SAVER_IMAGE_SUFFIXES:
                iterator = _iter_pillow_video_frames(
                    cv2, source_path, total_frames, fps_value, rotation_value
                )
            else:
                iterator = _iter_opencv_video_frames(
                    cv2, source_path, total_frames, fps_value, rotation_value
                )

            for _out_index, frame in iterator:
                ok, encoded = cv2.imencode(
                    ".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 85]
                )
                if not ok:
                    raise RuntimeError("OpenCV не смог сжать кадр в JPEG")
                data = encoded.tobytes()
                handle.write(data)
                written += len(data)
                frames_written += 1
                crc = zlib.crc32(data, crc) & 0xFFFFFFFF
                if written > max_bytes:
                    raise ValueError(
                        f"MJPEG занимает {written / (1024.0 * 1024.0):.2f} МБ "
                        f"при лимите {max_bytes / (1024.0 * 1024.0):.2f} МБ; "
                        "уменьшите длительность или частоту кадров, либо "
                        "упростите исходное видео или картинку"
                    )
                if progress is not None:
                    progress(
                        frames_written / float(total_frames),
                        f"{frames_written}/{total_frames} кадров",
                    )
            handle.flush()
            os.fsync(handle.fileno())

        if frames_written != total_frames:
            raise RuntimeError(
                f"Получено {frames_written} кадров вместо {total_frames}"
            )
        os.replace(temp_path, output_path)
    except Exception:
        try:
            temp_path.unlink()
        except OSError:
            pass
        raise

    return {
        "path": str(output_path),
        "bytes": written,
        "crc32": crc & 0xFFFFFFFF,
        "frames": frames_written,
        "fps": fps_value,
        "quality": 85,
        "width": VIDEO_TARGET_WIDTH,
        "height": VIDEO_TARGET_HEIGHT,
        "rotation": rotation_value,
    }


GUI_LOG = APP_DIR / "gui.log"


# ---------------------------------------------------------------------------
#  Логирование и фатальные ошибки
# ---------------------------------------------------------------------------
class _FlushingFileHandler(logging.FileHandler):
    def emit(self, record: logging.LogRecord) -> None:
        super().emit(record)
        try:
            self.flush()
        except Exception:  # noqa: BLE001
            pass


def setup_logging() -> None:
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    try:
        handler = _FlushingFileHandler(GUI_LOG, mode="a", encoding="utf-8")
    except OSError:
        handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter(
        "%(asctime)s %(levelname)-7s %(message)s", datefmt="%Y-%m-%d %H:%M:%S"
    ))
    root.addHandler(handler)


def install_excepthook() -> None:
    def hook(exc_type, exc, tb):  # type: ignore[no-untyped-def]
        logging.getLogger("gui").exception("Необработанная ошибка", exc_info=(exc_type, exc, tb))
        try:
            messagebox.showerror("esp32-Deck", f"Произошла ошибка:\n{exc}")
        except Exception:  # noqa: BLE001
            pass

    sys.excepthook = hook


# ---------------------------------------------------------------------------
#  Плитка действия
# ---------------------------------------------------------------------------
class ElementTile(ctk.CTkFrame):
    """Карточка одного элемента: код, тип, подпись и техническая деталь."""

    def __init__(self, master: Any, caption: str, fonts: dict[str, ctk.CTkFont],
                 on_click: Callable[[], None], height: int = 132,
                 wrap: int = 220) -> None:
        super().__init__(
            master,
            fg_color=CARD_ALT,
            corner_radius=8,
            border_width=1,
            border_color=BORDER,
            height=height,
        )
        self.grid_propagate(False)
        self._on_click = on_click
        self._selected = False

        self.head = ctk.CTkFrame(self, fg_color="transparent")
        self.head.pack(fill="x", padx=16, pady=(13, 0))
        self.code_label = ctk.CTkLabel(
            self.head, text=caption, font=fonts["tiny_bold"], text_color=MUTED,
            anchor="w",
        )
        self.code_label.pack(side="left")
        self.tag_label = ctk.CTkLabel(
            self.head, text="—", font=fonts["tiny_bold"], text_color=MUTED,
            anchor="e",
        )
        self.tag_label.pack(side="right")

        self.title_label = ctk.CTkLabel(
            self, text="Не назначено", font=fonts["tile"], text_color=TEXT,
            anchor="w", justify="left", wraplength=wrap, height=52,
        )

        self.detail_label = ctk.CTkLabel(
            self, text="NOT ASSIGNED", font=fonts["tiny"], text_color=MUTED,
            anchor="w",
        )
        # Деталь держим у нижнего края карточки: при большой высоте плитки
        # содержимое не собирается в верхний угол.
        self.detail_label.pack(side="bottom", fill="x", padx=16, pady=(0, 13))
        self.title_label.pack(fill="x", padx=16, pady=(6, 0))

        for widget in (
            self, self.head, self.code_label, self.tag_label,
            self.title_label, self.detail_label,
        ):
            try:
                widget.configure(cursor="hand2")
                widget.bind("<Button-1>", self._clicked)
            except Exception:  # noqa: BLE001
                pass

    def _clicked(self, _event: Any = None) -> None:
        self._on_click()

    def set_action(self, action: dict[str, Any]) -> None:
        self.tag_label.configure(text=action_tag(action))
        self.title_label.configure(text=action_title(action))
        self.detail_label.configure(text=action_detail(action))

    def set_selected(self, selected: bool) -> None:
        self._selected = bool(selected)
        if self._selected:
            self.configure(border_color=TEXT, fg_color="#1F1F1F")
            self.code_label.configure(text_color=TEXT)
            self.tag_label.configure(text_color=TEXT)
            self.detail_label.configure(text_color="#C8C8C8")
        else:
            self.configure(border_color=BORDER, fg_color=CARD_ALT)
            self.code_label.configure(text_color=MUTED)
            self.tag_label.configure(text_color=MUTED)
            self.detail_label.configure(text_color=MUTED)


# ---------------------------------------------------------------------------
#  Запись сочетания клавиш
# ---------------------------------------------------------------------------
_MODIFIER_KEYSYMS = {
    "Control_L", "Control_R", "Shift_L", "Shift_R",
    "Alt_L", "Alt_R", "Win_L", "Win_R", "Super_L", "Super_R",
    "Meta_L", "Meta_R", "Caps_Lock",
}

_SPECIAL_KEYS = {
    "Return": "enter",
    "BackSpace": "backspace",
    "Tab": "tab",
    "Delete": "delete",
    "Insert": "insert",
    "Home": "home",
    "End": "end",
    "Prior": "page up",
    "Next": "page down",
    "Up": "up",
    "Down": "down",
    "Left": "left",
    "Right": "right",
    "Print": "print screen",
    "space": "space",
}

_PUNCT_KEYS = {
    "minus": "-",
    "equal": "=",
    "plus": "+",
    "comma": ",",
    "period": ".",
    "slash": "/",
    "backslash": "\\",
    "semicolon": ";",
    "apostrophe": "'",
    "bracketleft": "[",
    "bracketright": "]",
    "grave": "`",
    "underscore": "_",
}


class HotkeyRecorder(ctk.CTkToplevel):
    def __init__(self, master: Any, fonts: dict[str, ctk.CTkFont],
                 initial: str, on_done: Callable[[str], None]) -> None:
        super().__init__(master)
        self.withdraw()
        self.title("Запись сочетания")
        self.configure(fg_color=BG)
        self.geometry(self._centered_geometry(master, 500, 270))
        self.resizable(False, False)
        self.transient(master)
        self._on_done = on_done
        self._done = False

        card = ctk.CTkFrame(self, fg_color=CARD, corner_radius=10,
                            border_width=1, border_color=BORDER)
        card.pack(fill="both", expand=True, padx=16, pady=16)

        ctk.CTkLabel(card, text="НАЖМИТЕ СОЧЕТАНИЕ", font=fonts["h2"],
                     text_color=TEXT).pack(anchor="w", padx=18, pady=(18, 2))
        ctk.CTkLabel(
            card,
            text="Например: Ctrl + Shift + M. Esc — отмена. Win-клавишу "
                 "введите вручную после записи.",
            font=fonts["small"], text_color=MUTED, justify="left",
            wraplength=430,
        ).pack(anchor="w", padx=18)

        self.preview = ctk.CTkLabel(
            card, text=initial or "…", font=fonts["mono"],
            text_color=TEXT, fg_color=CARD_ALT, corner_radius=6,
            height=48, width=430,
        )
        self.preview.pack(padx=18, pady=14)

        ctk.CTkButton(
            card, text="ОТМЕНА", command=self._cancel, width=130, height=36,
            fg_color="transparent", hover_color=HOVER, border_width=1,
            border_color=BORDER, text_color=TEXT, font=fonts["small_bold"],
        ).pack(anchor="e", padx=18, pady=(0, 14))

        self.bind("<KeyPress>", self._on_key)
        self.deiconify()
        self.lift()
        self.grab_set()
        self.after(80, self.focus_force)

    @staticmethod
    def _centered_geometry(master: Any, width: int, height: int) -> str:
        try:
            master.update_idletasks()
            x = master.winfo_rootx() + (master.winfo_width() - width) // 2
            y = master.winfo_rooty() + (master.winfo_height() - height) // 2
        except Exception:  # noqa: BLE001
            x, y = 400, 300
        return f"{width}x{height}+{max(0, x)}+{max(0, y)}"

    def _cancel(self) -> None:
        self._done = True
        try:
            self.grab_release()
        except Exception:  # noqa: BLE001
            pass
        self.destroy()

    def _on_key(self, event: tk.Event) -> str:
        if self._done:
            return "break"
        keysym = str(event.keysym)
        if keysym in _MODIFIER_KEYSYMS:
            return "break"
        if keysym == "Escape":
            self._cancel()
            return "break"

        state = int(event.state)
        mods: list[str] = []
        if state & 0x4:
            mods.append("ctrl")
        if state & 0x1:
            mods.append("shift")
        if state & (0x8 | 0x20000):
            mods.append("alt")
        if state & 0x40:
            mods.append("windows")

        key = self._keysym_to_key(keysym, event.char)
        if not key:
            self.preview.configure(text="Клавиша не поддерживается", text_color=MUTED)
            return "break"
        if not key.isascii():
            self.preview.configure(text="Переключите раскладку на английскую",
                                   text_color=MUTED)
            return "break"

        combo = "+".join(mods + [key])
        self.preview.configure(text=combo.upper(), text_color=TEXT)
        self._done = True
        try:
            self.grab_release()
        except Exception:  # noqa: BLE001
            pass
        self._on_done(combo)
        self.after(60, self.destroy)
        return "break"

    @staticmethod
    def _keysym_to_key(keysym: str, char: str) -> Optional[str]:
        if keysym in _SPECIAL_KEYS:
            return _SPECIAL_KEYS[keysym]
        if keysym.startswith("F") and keysym[1:].isdigit():
            return keysym.lower()
        if keysym in _PUNCT_KEYS:
            return _PUNCT_KEYS[keysym]
        if char and char != " ":
            low = char.lower()
            if low.isascii() and low.isprintable():
                return low
        if len(keysym) == 1 and keysym.isascii() and keysym.isprintable():
            return keysym.lower()
        return None


# ---------------------------------------------------------------------------
#  Мастер расстановки кнопок
# ---------------------------------------------------------------------------
POSITION_HINTS = (
    "верхний левый", "верхний центр", "верхний правый",
    "средний левый", "центр", "средний правый",
    "нижний левый", "нижний центр", "нижний правый",
)


class ButtonOrderWizard(ctk.CTkToplevel):
    """Пошаговое назначение физических кнопок позициям 1..9.

    GUI не имеет доступа к COM-порту, поэтому читает `runtime_status.json`.
    Демон в это время пишет `button_seq`/`last_button`, а действия кнопок
    подавляются флагом `ui.button_capture`.
    """

    POLL_MS = 120

    def __init__(
        self,
        master: Any,
        fonts: dict[str, ctk.CTkFont],
        status_provider: Callable[[], dict[str, Any]],
        on_save: Callable[[list[int]], bool],
        on_close: Callable[[], None],
    ) -> None:
        super().__init__(master)
        self.withdraw()
        self.title("Назначить кнопки")
        self.configure(fg_color=BG)
        self.geometry(self._centered_geometry(master, 680, 580))
        self.resizable(False, False)
        self.transient(master)

        self.fonts = fonts
        self._status_provider = status_provider
        self._on_save = on_save
        self._on_close = on_close
        self._assignments: list[Optional[int]] = [None] * 9
        self._position = 0
        self._pid: Optional[int] = None
        self._last_seq: Optional[int] = None
        self._cooldown_until = 0.0
        self._after_id: Optional[str] = None
        self._closed = False

        self._build()
        self.protocol("WM_DELETE_WINDOW", self._cancel)
        self.bind("<Escape>", lambda _e: self._cancel())
        self.deiconify()
        self.lift()
        self.grab_set()
        self.after(80, self.focus_force)
        self._after_id = self.after(200, self._poll)

    @staticmethod
    def _centered_geometry(master: Any, width: int, height: int) -> str:
        try:
            master.update_idletasks()
            x = master.winfo_rootx() + (master.winfo_width() - width) // 2
            y = master.winfo_rooty() + (master.winfo_height() - height) // 2
        except Exception:  # noqa: BLE001
            x, y = 320, 160
        return f"{width}x{height}+{max(0, x)}+{max(0, y)}"

    # --------------------------------------------------------------- layout --
    def _build(self) -> None:
        card = ctk.CTkFrame(self, fg_color=CARD, corner_radius=12,
                            border_width=1, border_color=BORDER)
        card.pack(fill="both", expand=True, padx=16, pady=16)

        head = ctk.CTkFrame(card, fg_color="transparent")
        head.pack(fill="x", padx=22, pady=(18, 2))
        ctk.CTkLabel(head, text="РАССТАНОВКА КНОПОК", font=self.fonts["h2"],
                     text_color=TEXT).pack(side="left")
        self.step_label = ctk.CTkLabel(
            head, text="ПОЗИЦИЯ 1 ИЗ 9", font=self.fonts["small_bold"],
            text_color=MUTED,
        )
        self.step_label.pack(side="right")

        self.prompt_label = ctk.CTkLabel(
            card,
            text="Нажмите на пульте кнопку, которая стоит в позиции 1 "
                 "(верхний левый угол).",
            font=self.fonts["body"], text_color=TEXT, justify="left",
            wraplength=560, anchor="w",
        )
        self.prompt_label.pack(fill="x", padx=22, pady=(8, 10))

        self.detected_label = ctk.CTkLabel(
            card, text="ОЖИДАНИЕ НАЖАТИЯ…", font=self.fonts["mono"],
            text_color=TEXT, fg_color=CARD_ALT, corner_radius=8,
            height=58, anchor="center",
        )
        self.detected_label.pack(fill="x", padx=22)

        grid = ctk.CTkFrame(card, fg_color="transparent")
        grid.pack(fill="x", padx=18, pady=(14, 6))
        for column in range(3):
            grid.grid_columnconfigure(column, weight=1, uniform="wizard")
        self.cells: list[dict[str, Any]] = []
        for index in range(9):
            cell = ctk.CTkFrame(
                grid, fg_color=CARD_ALT, corner_radius=6, border_width=1,
                border_color=BORDER, height=62,
            )
            cell.grid(row=index // 3, column=index % 3,
                      sticky="nsew", padx=4, pady=4)
            cell.grid_propagate(False)
            number_label = ctk.CTkLabel(
                cell, text=str(index + 1), font=self.fonts["tiny_bold"],
                text_color=MUTED, anchor="w",
            )
            number_label.pack(fill="x", padx=10, pady=(6, 0))
            value_label = ctk.CTkLabel(
                cell, text="—", font=self.fonts["h3"], text_color=MUTED,
                anchor="w",
            )
            value_label.pack(fill="x", padx=10, pady=(2, 4))
            self.cells.append({
                "frame": cell,
                "value": value_label,
            })

        self.connection_label = ctk.CTkLabel(
            card, text="Проверка связи с пультом…", font=self.fonts["tiny"],
            text_color=MUTED, anchor="w",
        )
        self.connection_label.pack(fill="x", padx=22, pady=(6, 10))

        footer = ctk.CTkFrame(card, fg_color="transparent")
        footer.pack(fill="x", padx=18, pady=(0, 16))
        for column in range(4):
            footer.grid_columnconfigure(column, weight=1)

        def outline(master: Any, text: str, command: Callable[[], None], column: int) -> None:
            ctk.CTkButton(
                master, text=text, command=command, height=34, corner_radius=6,
                fg_color="transparent", hover_color=HOVER, border_width=1,
                border_color=BORDER, text_color=TEXT, font=self.fonts["small_bold"],
            ).grid(row=0, column=column, sticky="ew",
                   padx=(0 if column == 0 else 6, 0))

        outline(footer, "НАЗАД", self._back, 0)
        outline(footer, "СБРОСИТЬ", self._reset, 1)
        outline(footer, "ОТМЕНА", self._cancel, 2)
        self.save_button = ctk.CTkButton(
            footer, text="СОХРАНИТЬ", command=self._save, height=34,
            corner_radius=6, fg_color="#2A2A2A", hover_color="#2A2A2A",
            text_color="#777777", text_color_disabled="#777777",
            font=self.fonts["small_bold"], state="disabled",
        )
        self.save_button.grid(row=0, column=3, sticky="ew", padx=(6, 0))

        self._refresh_grid()

    def _set_save_enabled(self, enabled: bool) -> None:
        self.save_button.configure(
            state="normal" if enabled else "disabled",
            fg_color=TEXT if enabled else "#2A2A2A",
            hover_color="#D9D9D9" if enabled else "#2A2A2A",
            text_color="#0D0D0D" if enabled else "#777777",
            text_color_disabled="#777777",
        )

    # --------------------------------------------------------------- status --
    def _poll(self) -> None:
        if self._closed:
            return
        try:
            status = self._status_provider() or {}
        except Exception:  # noqa: BLE001
            status = {}

        pid = status.get("pid")
        try:
            seq = int(status.get("button_seq") or 0)
        except (TypeError, ValueError):
            seq = 0
        online = bool(status.get("online"))
        port = status.get("port")
        has_capture_api = "button_seq" in status
        capture_on = bool(status.get("button_capture"))

        if pid is None:
            self.connection_label.configure(
                text="Фоновый клиент не запущен — нажмите ПЕРЕЗАПУСТИТЬ.",
                text_color=MUTED,
            )
        elif not has_capture_api:
            self.connection_label.configure(
                text="Демон не передаёт события кнопок — перезапустите main.py.",
                text_color=MUTED,
            )
        elif not online:
            self.connection_label.configure(
                text="Пульт не на связи — подключите USB, режим ждёт.",
                text_color=MUTED,
            )
        elif not capture_on and "button_capture" in status:
            self.connection_label.configure(
                text="Включаю режим назначения в демоне…",
                text_color=MUTED,
            )
        else:
            self.connection_label.configure(
                text=f"Пульт на связи · {port or 'USB'} · действия кнопок отключены",
                text_color=TEXT,
            )

        # Первый опрос и смена PID — только запоминаем позицию счётчика,
        # чтобы не поймать нажатие, сделанное до открытия мастера.
        if self._pid != pid:
            self._pid = int(pid) if pid is not None else None
            self._last_seq = seq
        elif seq != self._last_seq:
            self._last_seq = seq
            number = status.get("last_button")
            # Пока демон не подтвердил режим назначения, нажатие могло
            # выполнить обычное действие — не засчитываем его.
            if (has_capture_api and capture_on
                    and number is not None
                    and time.time() >= self._cooldown_until):
                try:
                    self._capture(int(number))
                except (TypeError, ValueError):
                    pass

        self._after_id = self.after(self.POLL_MS, self._poll)

    # ------------------------------------------------------------ assignment --
    def _capture(self, number: int) -> None:
        if self._position >= 9 or not 1 <= number <= 9:
            return
        if number in self._assignments[: self._position]:
            index = self._assignments.index(number) + 1
            self.detected_label.configure(
                text=f"BTN {number} уже назначена позиции {index}",
                text_color=MUTED,
            )
            self._cooldown_until = time.time() + 0.30
            return

        self._assignments[self._position] = number
        self._position += 1
        self._cooldown_until = time.time() + 0.35
        self._refresh_grid()

        if self._position >= 9:
            self._render_done()
        else:
            self._render_step(last=number)

    def _render_step(self, last: Optional[int] = None) -> None:
        position = self._position
        self.step_label.configure(text=f"ПОЗИЦИЯ {position + 1} ИЗ 9")
        self.prompt_label.configure(
            text=f"Нажмите на пульте кнопку, которая стоит в позиции "
                 f"{position + 1} ({POSITION_HINTS[position]})."
        )
        if last is not None:
            self.detected_label.configure(
                text=f"BTN {last} · принято. Ждём позицию {position + 1}…",
                text_color=TEXT,
            )
        else:
            self.detected_label.configure(
                text="ОЖИДАНИЕ НАЖАТИЯ…", text_color=TEXT
            )

    def _render_done(self) -> None:
        self.step_label.configure(text="ВСЕ 9 КНОПОК НАЗНАЧЕНЫ")
        self.prompt_label.configure(
            text="Проверьте порядок на схеме ниже. Если всё верно — нажмите "
                 "«СОХРАНИТЬ», порядок запишется в config.json."
        )
        self.detected_label.configure(text="ГОТОВО", text_color=TEXT)
        self._set_save_enabled(True)

    def _refresh_grid(self) -> None:
        for index, cell in enumerate(self.cells):
            value = self._assignments[index]
            is_current = index == self._position and self._position < 9
            if value is None:
                cell["value"].configure(text="—", text_color=MUTED)
            else:
                cell["value"].configure(text=f"BTN {value}", text_color=TEXT)
            cell["frame"].configure(
                border_color=TEXT if is_current else BORDER,
                fg_color="#1F1F1F" if is_current else CARD_ALT,
            )

    # ---------------------------------------------------------------- actions --
    def _back(self) -> None:
        if self._position <= 0:
            return
        self._position -= 1
        self._assignments[self._position] = None
        self._set_save_enabled(False)
        self._refresh_grid()
        self._render_step()

    def _reset(self) -> None:
        self._assignments = [None] * 9
        self._position = 0
        self._set_save_enabled(False)
        self._refresh_grid()
        self._render_step()
        self.detected_label.configure(text="ОЖИДАНИЕ НАЖАТИЯ…", text_color=TEXT)

    def _save(self) -> None:
        if any(value is None for value in self._assignments):
            return
        order = [int(value) for value in self._assignments if value is not None]
        if self._on_save(order):
            self._close()

    def _cancel(self) -> None:
        self._close()

    def _close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._after_id:
            try:
                self.after_cancel(self._after_id)
            except Exception:  # noqa: BLE001
                pass
            self._after_id = None
        try:
            self.grab_release()
        except Exception:  # noqa: BLE001
            pass
        try:
            self._on_close()
        except Exception:  # noqa: BLE001
            logging.getLogger("gui").debug("on_close wizard", exc_info=True)
        self.destroy()


# ---------------------------------------------------------------------------
#  Главное окно
# ---------------------------------------------------------------------------
class Configurator(ctk.CTk):
    def __init__(self) -> None:
        setup_logging()
        ctk.set_appearance_mode("dark")
        super().__init__(fg_color=BG)

        self.title("esp32-Deck — конфигуратор")
        self.geometry(self._initial_geometry(1360, 900))
        self.minsize(1220, 830)

        self.fonts = self._make_fonts()
        self._closing = False
        self._editor_loading = False
        self._dirty = False
        self._status_job: Optional[str] = None
        self._sync_job: Optional[str] = None
        self._daemon_pid: Optional[int] = None
        self._preset_mtime = 0.0
        self._last_note = ""
        self._saver_save_job: Optional[str] = None
        self._upload_poll_job: Optional[str] = None
        self._convert_running = False
        self._upload_token: Optional[str] = None
        self._upload_state = ""
        self._right_tab = "action"
        self._ui_calls: "queue.Queue[Callable[[], None]]" = queue.Queue()

        ensure_project_files()
        self.config: dict[str, Any] = load_config()
        self.preset_names: list[str] = list_presets() or ["Default"]
        self.active_name = resolve_active_preset_name(self.config)
        self.preset = self._read_preset_or_default(self.active_name)
        self._preset_mtime = self._active_mtime()

        self.mode = 1
        self.selection: Optional[tuple[str, str]] = ("button", "btn_1")
        self.button_order = normalize_button_order(self.config.get("button_order"))
        self._capture_active = False
        self._order_wizard: Optional["ButtonOrderWizard"] = None
        self._order_saved = False

        self._build_layout()
        self._render_all()
        self._init_screensaver_ui()
        self.after(80, self._drain_ui_calls)
        self._refresh_status()

        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(5000, self._sync_presets_from_disk)

    # ------------------------------------------------------------------ util --
    def _initial_geometry(self, width: int, height: int) -> str:
        try:
            screen_w = self.winfo_screenwidth()
            screen_h = self.winfo_screenheight()
            x = max(0, (screen_w - width) // 2)
            y = max(0, (screen_h - height) // 2)
        except Exception:  # noqa: BLE001
            x = y = 40
        return f"{width}x{height}+{x}+{y}"

    def _make_fonts(self) -> dict[str, ctk.CTkFont]:
        return {
            "brand": ctk.CTkFont(family="Segoe UI", size=32, weight="bold"),
            "brand_sub": ctk.CTkFont(family="Segoe UI", size=11),
            "h2": ctk.CTkFont(family="Segoe UI", size=24, weight="bold"),
            "h3": ctk.CTkFont(family="Segoe UI", size=16, weight="bold"),
            "body": ctk.CTkFont(family="Segoe UI", size=14),
            "small": ctk.CTkFont(family="Segoe UI", size=12),
            "small_bold": ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
            "tiny": ctk.CTkFont(family="Consolas", size=11),
            "tiny_bold": ctk.CTkFont(family="Consolas", size=11, weight="bold"),
            "mono": ctk.CTkFont(family="Consolas", size=16, weight="bold"),
            "tile": ctk.CTkFont(family="Segoe UI", size=20, weight="bold"),
            "button": ctk.CTkFont(family="Segoe UI", size=13, weight="bold"),
            "save": ctk.CTkFont(family="Segoe UI", size=16, weight="bold"),
            "mode": ctk.CTkFont(family="Segoe UI", size=15, weight="bold"),
        }

    def _read_preset_or_default(self, name: str) -> dict[str, Any]:
        try:
            return load_preset(name)
        except Exception as exc:  # noqa: BLE001
            logging.getLogger("gui").warning("Не удалось загрузить %s: %s", name, exc)
            fallback = default_presets()
            if name in fallback:
                return copy.deepcopy(fallback[name])
            return copy.deepcopy(fallback["Default"])

    def _active_mtime(self) -> float:
        try:
            return (PRESETS_DIR / f"{self.active_name}.json").stat().st_mtime
        except OSError:
            return 0.0

    def _mode_data(self) -> dict[str, Any]:
        section = MODE_SECTIONS[self.mode]
        data = self.preset.get(section)
        return data if isinstance(data, dict) else {}

    def _current_action(self) -> dict[str, Any]:
        if self.selection is None:
            return {"type": "none", "label": ""}
        section, key = self.selection
        mode = self._mode_data()
        if section == "button":
            action = mode.get("buttons", {}).get(key)
        else:
            action = mode.get("encoder", {}).get(key)
        return action if isinstance(action, dict) else {"type": "none", "label": ""}

    # --------------------------------------------------------------- layout --
    def _build_layout(self) -> None:
        self._build_header()
        self._build_footer()
        self._build_workspace()

    def _build_header(self) -> None:
        header = ctk.CTkFrame(self, fg_color=CARD, corner_radius=0, height=88)
        header.pack(fill="x", side="top")
        header.pack_propagate(False)

        brand = ctk.CTkFrame(header, fg_color="transparent")
        brand.pack(side="left", padx=(26, 28), pady=10)
        ctk.CTkLabel(brand, text="esp32-Deck", font=self.fonts["brand"],
                     text_color=TEXT).pack(anchor="w")
        ctk.CTkLabel(brand, text="КОНФИГУРАТОР ПУЛЬТА",
                     font=self.fonts["brand_sub"], text_color=MUTED).pack(anchor="w")

        controls = ctk.CTkFrame(header, fg_color="transparent")
        controls.pack(side="left", pady=16)

        ctk.CTkLabel(controls, text="ПРЕСЕТ", font=self.fonts["small_bold"],
                     text_color=MUTED).pack(side="left", padx=(0, 10))

        self.preset_var = ctk.StringVar(value=self.active_name)
        self.preset_menu = ctk.CTkOptionMenu(
            controls,
            values=self.preset_names,
            variable=self.preset_var,
            command=self._on_preset_selected,
            width=190,
            height=38,
            corner_radius=6,
            font=self.fonts["body"],
            fg_color=CARD_ALT,
            button_color=CARD_ALT,
            button_hover_color=HOVER,
            dropdown_fg_color=CARD,
            dropdown_hover_color=HOVER,
            dropdown_text_color=TEXT,
            text_color=TEXT,
        )
        self.preset_menu.pack(side="left", padx=(0, 12))

        ctk.CTkButton(
            controls, text="НОВЫЙ", command=self._new_preset,
            width=96, height=38, corner_radius=6,
            fg_color="transparent", hover_color=HOVER, border_width=1,
            border_color=BORDER, text_color=TEXT, font=self.fonts["button"],
        ).pack(side="left", padx=(0, 8))

        ctk.CTkButton(
            controls, text="УДАЛИТЬ", command=self._delete_preset,
            width=104, height=38, corner_radius=6,
            fg_color="transparent", hover_color=HOVER, border_width=1,
            border_color=BORDER, text_color=TEXT, font=self.fonts["button"],
        ).pack(side="left")

        status = ctk.CTkFrame(header, fg_color="transparent")
        status.pack(side="right", padx=(10, 24), pady=10)

        self.restart_button = ctk.CTkButton(
            status, text="ПЕРЕЗАПУСТИТЬ", command=self._restart_daemon,
            width=154, height=36, corner_radius=6,
            fg_color="transparent", hover_color=HOVER, border_width=1,
            border_color=BORDER, text_color=TEXT, font=self.fonts["small_bold"],
        )
        self.restart_button.pack(side="left", padx=(0, 16))

        self.status_dot = ctk.CTkLabel(status, text="●", font=self.fonts["body"],
                                       text_color=MUTED, width=18)
        self.status_dot.pack(side="left", padx=(0, 6))

        status_text = ctk.CTkFrame(status, fg_color="transparent")
        status_text.pack(side="left")
        self.status_title = ctk.CTkLabel(
            status_text, text="ПРОВЕРКА…", font=self.fonts["small_bold"],
            text_color=TEXT, anchor="w",
        )
        self.status_title.pack(anchor="w")
        self.status_detail = ctk.CTkLabel(
            status_text, text="", font=self.fonts["tiny"], text_color=MUTED,
            anchor="w",
        )
        self.status_detail.pack(anchor="w")

    def _build_mode_bar(self, parent: Any) -> None:
        bar = ctk.CTkFrame(parent, fg_color="transparent")
        self._mode_bar = bar
        for column in range(3):
            bar.grid_columnconfigure(column, weight=1, uniform="mode")

        self.mode_buttons: dict[int, ctk.CTkButton] = {}
        captions = {
            1: "РЕЖИМ 1 · MASTER",
            2: "РЕЖИМ 2 · APP SELECT",
            3: "РЕЖИМ 3 · CUSTOM",
        }
        for number in (1, 2, 3):
            button = ctk.CTkButton(
                bar, text=captions[number],
                command=lambda n=number: self._set_mode(n),
                height=44, corner_radius=6, border_width=1,
                fg_color=CARD, hover_color=HOVER, border_color=BORDER,
                text_color=MUTED, font=self.fonts["mode"],
            )
            button.grid(row=0, column=number - 1, sticky="ew", padx=4)
            self.mode_buttons[number] = button

    def _build_footer(self) -> None:
        footer = ctk.CTkFrame(self, fg_color=BG, height=30)
        footer.pack(fill="x", side="bottom", padx=24, pady=(4, 10))
        footer.pack_propagate(False)

        self.footer_path = ctk.CTkLabel(
            footer, text="", font=self.fonts["tiny"], text_color=DIM, anchor="w",
        )
        self.footer_path.pack(side="left")

        self.footer_note = ctk.CTkLabel(
            footer, text="", font=self.fonts["tiny"], text_color=MUTED, anchor="e",
        )
        self.footer_note.pack(side="right")

    def _build_workspace(self) -> None:
        content = ctk.CTkFrame(self, fg_color="transparent")
        content.pack(fill="both", expand=True, padx=24, pady=(14, 4))
        content.grid_columnconfigure(0, weight=1)
        content.grid_columnconfigure(1, weight=0, minsize=420)
        content.grid_rowconfigure(0, weight=1)

        left = ctk.CTkFrame(content, fg_color="transparent")
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 18))
        self._left_pane = left
        left.grid_columnconfigure(0, weight=1)
        left.grid_rowconfigure(1, weight=1)

        # Режимы выровнены ровно по трём столбцам кнопок и не заходят
        # на правую панель.
        self._build_mode_bar(left)
        self._mode_bar.grid(row=0, column=0, sticky="ew")

        grid = ctk.CTkFrame(left, fg_color="transparent")
        grid.grid(row=1, column=0, sticky="nsew", pady=(8, 10))
        self._button_grid = grid
        for column in range(3):
            grid.grid_columnconfigure(column, weight=1, uniform="tile")
        for row in range(3):
            grid.grid_rowconfigure(row, weight=1, uniform="tile")

        self.button_tiles: dict[str, ElementTile] = {}
        for number, key in enumerate(BUTTON_KEYS, start=1):
            tile = ElementTile(
                grid, f"BTN {number}", self.fonts,
                on_click=lambda k=key: self._select("button", k),
                height=140, wrap=220,
            )
            self.button_tiles[key] = tile
        self._apply_button_order(self.button_order)

        encoder_card = ctk.CTkFrame(left, fg_color=CARD, corner_radius=8,
                                    border_width=1, border_color=BORDER)
        encoder_card.grid(row=2, column=0, sticky="ew")
        encoder_card.grid_columnconfigure(0, weight=1)

        enc_head = ctk.CTkFrame(encoder_card, fg_color="transparent")
        enc_head.pack(fill="x", padx=16, pady=(10, 2))
        ctk.CTkLabel(enc_head, text="ЭНКОДЕР", font=self.fonts["h3"],
                     text_color=TEXT).pack(side="left")
        self.assign_buttons_button = ctk.CTkButton(
            enc_head, text="НАЗНАЧИТЬ КНОПКИ",
            command=self._open_button_order_wizard,
            width=184, height=34, corner_radius=6,
            fg_color="transparent", hover_color=HOVER, border_width=1,
            border_color=BORDER, text_color=TEXT, font=self.fonts["small_bold"],
        )
        self.assign_buttons_button.pack(side="right")

        enc_row = ctk.CTkFrame(encoder_card, fg_color="transparent")
        enc_row.pack(fill="x", padx=12, pady=(6, 12))
        for column in range(3):
            enc_row.grid_columnconfigure(column, weight=1, uniform="enc")

        self.encoder_tiles: dict[str, ElementTile] = {}
        captions = {"enc_left": "ENC ←", "enc_right": "ENC →", "enc_press": "ENC ●"}
        for column, key in enumerate(ENCODER_KEYS):
            tile = ElementTile(
                enc_row, captions[key], self.fonts,
                on_click=lambda k=key: self._select("encoder", k),
                height=112, wrap=230,
            )
            tile.grid(row=0, column=column, sticky="nsew",
                      padx=(0 if column == 0 else 7, 0))
            self.encoder_tiles[key] = tile

        self._build_editor(content)

    def _apply_button_order(self, order: Any) -> None:
        """Разложить плитки по позициям 1..9 согласно физическому порядку."""
        self.button_order = normalize_button_order(order)
        for position, number in enumerate(self.button_order):
            tile = self.button_tiles.get(f"btn_{number}")
            if tile is None:
                continue
            tile.grid(
                row=position // 3, column=position % 3,
                sticky="nsew", padx=5, pady=5,
            )

    # ----------------------------------------------------- button order wizard --
    def _set_button_capture(self, enabled: bool) -> bool:
        """Включить/выключить в демоне режим обучения кнопок."""
        if not enabled and not self._capture_active:
            return True
        try:
            config = load_config()
            ui = config.setdefault("ui", {})
            ui["button_capture"] = bool(enabled)
            ui["button_capture_until"] = time.time() + 300.0 if enabled else 0.0
            save_config(config)
            self.config = config
            self._capture_active = bool(enabled)
            return True
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror(
                "esp32-Deck", f"Не удалось включить режим назначения:\n{exc}",
                parent=self,
            )
            return False

    def _open_button_order_wizard(self) -> None:
        if self._order_wizard is not None:
            try:
                if self._order_wizard.winfo_exists():
                    self._order_wizard.lift()
                    self._order_wizard.focus_force()
                    return
            except Exception:  # noqa: BLE001
                pass
        if not self._set_button_capture(True):
            return
        self._order_saved = False
        self._set_note("Назначение кнопок: нажмите кнопки на пульте по порядку")
        self._order_wizard = ButtonOrderWizard(
            self,
            self.fonts,
            self._read_runtime_status,
            self._save_button_order,
            self._on_button_order_wizard_closed,
        )

    def _on_button_order_wizard_closed(self) -> None:
        self._order_wizard = None
        if self._capture_active:
            self._set_button_capture(False)
        if self._order_saved:
            self._order_saved = False
            self._set_note("Порядок кнопок сохранён в config.json")
        else:
            self._set_note("Режим назначения кнопок закрыт")

    def _save_button_order(self, order: list[int]) -> bool:
        normalized = normalize_button_order(order)
        try:
            config = load_config()
            config["button_order"] = normalized
            ui = config.setdefault("ui", {})
            ui["button_capture"] = False
            ui["button_capture_until"] = 0.0
            save_config(config)
            self.config = config
            self._capture_active = False
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror(
                "esp32-Deck", f"Не удалось сохранить порядок кнопок:\n{exc}",
                parent=self,
            )
            return False
        self._apply_button_order(normalized)
        self._render_tiles()
        self._order_saved = True
        self._set_note("Порядок кнопок сохранён в config.json")
        return True

    def _build_editor(self, parent: Any) -> None:
        # Жёсткий контейнер: ширина правой панели не зависит от длины
        # подписей и типа выбранного действия.
        holder = ctk.CTkFrame(parent, fg_color="transparent", width=420)
        holder.grid(row=0, column=1, sticky="nsew")
        holder.grid_propagate(False)
        holder.pack_propagate(False)
        holder.grid_columnconfigure(0, weight=1)
        holder.grid_rowconfigure(0, weight=0)
        holder.grid_rowconfigure(1, weight=1)

        tabs = ctk.CTkFrame(holder, fg_color="transparent")
        tabs.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        tabs.grid_columnconfigure(0, weight=1)
        tabs.grid_columnconfigure(1, weight=1)
        self._right_tab_buttons: dict[str, ctk.CTkButton] = {}
        for column, (key, caption) in enumerate((
            ("action", "ДЕЙСТВИЕ"),
            ("screensaver", "ЗАСТАВКА"),
        )):
            button = ctk.CTkButton(
                tabs, text=caption,
                command=lambda k=key: self._select_right_tab(k),
                height=44, corner_radius=6, border_width=1,
                font=self.fonts["mode"],
            )
            button.grid(row=0, column=column, sticky="ew",
                        padx=(0 if column == 0 else 6, 0))
            self._right_tab_buttons[key] = button

        panel = ctk.CTkFrame(holder, fg_color=CARD, corner_radius=10,
                             border_width=1, border_color=BORDER)
        panel.grid(row=1, column=0, sticky="nsew")
        panel.grid_propagate(False)
        panel.pack_propagate(False)
        panel.grid_columnconfigure(0, weight=1)
        panel.grid_rowconfigure(0, weight=1)

        self.editor_holder = holder
        self.editor_panel = panel
        body = ctk.CTkFrame(panel, fg_color="transparent")
        body.pack(fill="both", expand=True, padx=22, pady=20)

        ctk.CTkLabel(body, text="НАСТРОЙКА", font=self.fonts["small_bold"],
                     text_color=MUTED, anchor="w").pack(fill="x")
        self.element_title = ctk.CTkLabel(
            body, text="КНОПКА 1", font=self.fonts["h2"], text_color=TEXT,
            anchor="w",
        )
        self.element_title.pack(fill="x", pady=(2, 0))
        self.element_subtitle = ctk.CTkLabel(
            body, text="РЕЖИМ 1 · MASTER", font=self.fonts["small"],
            text_color=MUTED, anchor="w",
        )
        self.element_subtitle.pack(fill="x", pady=(0, 14))

        ctk.CTkFrame(body, fg_color=BORDER, height=1).pack(fill="x", pady=(0, 16))

        ctk.CTkLabel(body, text="НАЗВАНИЕ", font=self.fonts["small_bold"],
                     text_color=MUTED, anchor="w").pack(fill="x", pady=(0, 5))
        self.label_var = ctk.StringVar(value="")
        self.label_var.trace_add("write", self._on_label_changed)
        self.label_entry = ctk.CTkEntry(
            body, textvariable=self.label_var, height=42, corner_radius=6,
            fg_color=CARD_ALT, border_color=BORDER, border_width=1,
            text_color=TEXT, placeholder_text="Например: Микрофон Discord",
            placeholder_text_color=DIM, font=self.fonts["body"],
        )
        self.label_entry.pack(fill="x", pady=(0, 16))

        ctk.CTkLabel(body, text="ТИП ДЕЙСТВИЯ", font=self.fonts["small_bold"],
                     text_color=MUTED, anchor="w").pack(fill="x", pady=(0, 5))
        self.type_var = ctk.StringVar(value=TYPE_LABEL["media"])
        self.type_menu = ctk.CTkOptionMenu(
            body, values=[label for _kind, label in TYPE_CHOICES],
            variable=self.type_var, command=self._on_type_changed,
            height=42, corner_radius=6, font=self.fonts["body"],
            fg_color=CARD_ALT, button_color=CARD_ALT, button_hover_color=HOVER,
            dropdown_fg_color=CARD, dropdown_hover_color=HOVER,
            dropdown_text_color=TEXT, text_color=TEXT,
        )
        self.type_menu.pack(fill="x", pady=(0, 16))

        self.value_frame = ctk.CTkFrame(body, fg_color="transparent")
        self.value_frame.pack(fill="x", pady=(0, 8))

        self.editor_hint = ctk.CTkLabel(
            body, text="", font=self.fonts["tiny"], text_color=DIM,
            anchor="w", justify="left", wraplength=360,
        )
        self.editor_hint.pack(fill="x", pady=(0, 12))

        self.save_button = ctk.CTkButton(
            body, text="СОХРАНИТЬ", command=self._save_current,
            height=48, corner_radius=8, fg_color=TEXT, hover_color="#D9D9D9",
            text_color="#0D0D0D", font=self.fonts["save"],
        )
        self.save_button.pack(fill="x", pady=(2, 12))

        ctk.CTkButton(
            body, text="СБРОСИТЬ ЭЛЕМЕНТ", command=self._reset_element,
            height=40, corner_radius=6, fg_color="transparent",
            hover_color=HOVER, border_width=1, border_color=BORDER,
            text_color=MUTED, font=self.fonts["small_bold"],
        ).pack(fill="x", side="bottom")

        self.screensaver_panel = self._build_screensaver_panel(holder)
        self._select_right_tab("action")

    # -------------------------------------------------------- screensaver UI --
    def _build_screensaver_panel(self, holder: Any) -> ctk.CTkFrame:
        panel = ctk.CTkFrame(holder, fg_color=CARD, corner_radius=10,
                             border_width=1, border_color=BORDER)
        panel.grid(row=1, column=0, sticky="nsew")
        panel.grid_propagate(False)
        panel.pack_propagate(False)
        panel.grid_columnconfigure(0, weight=1)
        panel.grid_rowconfigure(0, weight=1)

        body = ctk.CTkFrame(panel, fg_color="transparent")
        body.pack(fill="both", expand=True, padx=22, pady=20)

        ctk.CTkLabel(body, text="ЭКРАН ПУЛЬТА", font=self.fonts["small_bold"],
                     text_color=MUTED, anchor="w").pack(fill="x")
        title_row = ctk.CTkFrame(body, fg_color="transparent")
        title_row.pack(fill="x", pady=(2, 0))
        ctk.CTkLabel(
            title_row, text="Заставка", font=self.fonts["h2"],
            text_color=TEXT, anchor="w",
        ).pack(side="left")
        self.saver_enabled_var = tk.BooleanVar(value=True)
        self.saver_enabled_switch = ctk.CTkSwitch(
            title_row, text="выключена", variable=self.saver_enabled_var,
            onvalue=True, offvalue=False, width=150, height=32,
            switch_width=44, switch_height=22, corner_radius=11,
            border_width=0, fg_color=MUTED, progress_color=TEXT,
            button_color=BG, button_hover_color=BG,
            text_color=MUTED, font=self.fonts["small_bold"],
        )
        self.saver_enabled_switch.pack(side="right")
        self.saver_enabled_var.trace_add("write", self._on_saver_text_changed)
        ctk.CTkLabel(
            body, text="Полноэкранный режим 320 × 240 (альбомная ориентация)",
            font=self.fonts["tiny"], text_color=MUTED, anchor="w",
        ).pack(fill="x", pady=(0, 14))
        ctk.CTkFrame(body, fg_color=BORDER, height=1).pack(fill="x", pady=(0, 16))

        fields = ctk.CTkFrame(body, fg_color="transparent")
        fields.pack(fill="x", pady=(2, 0))
        for column in range(3):
            fields.grid_columnconfigure(column, weight=1, uniform="saver_field")
        self.saver_timeout_var = ctk.StringVar(value="30")
        self.saver_loop_var = ctk.StringVar(value="10")
        self.saver_fps_var = ctk.StringVar(value=str(VIDEO_TARGET_FPS))
        field_specs = (
            ("Задержка (сек)", self.saver_timeout_var),
            ("Длительность (сек)", self.saver_loop_var),
            ("Кадров в секунду", self.saver_fps_var),
        )
        for column, (caption, variable) in enumerate(field_specs):
            cell = ctk.CTkFrame(fields, fg_color="transparent")
            if column == 0:
                padx = (0, 8)
            elif column == len(field_specs) - 1:
                padx = (8, 0)
            else:
                padx = (8, 8)
            cell.grid(row=0, column=column, sticky="ew", padx=padx)
            ctk.CTkLabel(
                cell, text=caption, font=self.fonts["small"],
                text_color=MUTED, anchor="w", justify="left", wraplength=110,
            ).pack(fill="x", pady=(0, 5))
            ctk.CTkEntry(
                cell, textvariable=variable, height=44, corner_radius=6,
                fg_color=CARD_ALT, border_color=BORDER, border_width=1,
                text_color=TEXT, justify="center", font=self.fonts["mono"],
            ).pack(fill="x")
        self.saver_timeout_var.trace_add("write", self._on_saver_text_changed)
        self.saver_loop_var.trace_add("write", self._on_saver_text_changed)
        self.saver_fps_var.trace_add("write", self._on_saver_text_changed)

        ctk.CTkLabel(
            body,
            text=f"Задержка появления — от {SCREENSAVER_MIN_TIMEOUT_SEC} до "
                 f"{SCREENSAVER_MAX_TIMEOUT_SEC} секунд. Для фото автоматически: "
                 "10 секунд и 1 кадр/с. Для анимации значения берутся из файла.",
            font=self.fonts["tiny"], text_color=MUTED, anchor="w",
            justify="left", wraplength=360,
        ).pack(fill="x", pady=(8, 4))

        self.saver_error_label = ctk.CTkLabel(
            body, text="", font=self.fonts["tiny"], text_color=TEXT,
            anchor="w", justify="left", wraplength=360,
        )
        self.saver_error_label.pack(fill="x", pady=(0, 4))

        ctk.CTkFrame(body, fg_color=BORDER, height=1).pack(fill="x", pady=(6, 12))
        ctk.CTkLabel(body, text="ВИДЕО ИЛИ КАРТИНКА", font=self.fonts["small_bold"],
                     text_color=MUTED, anchor="w").pack(fill="x")
        self.saver_file_label = ctk.CTkLabel(
            body, text="Файл не выбран — работает встроенная анимация",
            font=self.fonts["tiny"], text_color=MUTED, anchor="w",
            justify="left", wraplength=360,
        )
        self.saver_file_label.pack(fill="x", pady=(2, 8))

        self.saver_choose_button = ctk.CTkButton(
            body, text="Выбрать видео или картинку",
            command=self._choose_saver_file,
            height=44, corner_radius=6, fg_color=CARD_ALT, hover_color=HOVER,
            border_width=1, border_color=BORDER, text_color=TEXT,
            font=self.fonts["small_bold"],
        )
        self.saver_choose_button.pack(fill="x", pady=(0, 8))

        self.saver_upload_button = ctk.CTkButton(
            body, text="Загрузить в пульт",
            command=self._upload_selected_media,
            height=48, corner_radius=6, fg_color=TEXT, hover_color="#D9D9D9",
            text_color="#0D0D0D", font=self.fonts["small_bold"],
        )
        self.saver_upload_button.pack(fill="x", pady=(0, 12))

        self.saver_progress = ctk.CTkProgressBar(
            body, height=8, corner_radius=4, fg_color=BORDER, progress_color=TEXT,
        )
        self.saver_progress.set(0.0)
        self.saver_progress.pack(fill="x", pady=(0, 8))
        self.saver_progress_label = ctk.CTkLabel(
            body, text="Заставка ещё не загружена — работает встроенная анимация",
            font=self.fonts["tiny"], text_color=MUTED, anchor="w",
            justify="left", wraplength=360,
        )
        self.saver_progress_label.pack(fill="x")

        ctk.CTkLabel(
            body,
            text=(
                f"Кадр {VIDEO_TARGET_WIDTH}×{VIDEO_TARGET_HEIGHT}, JPEG 85. "
                f"Допустимая частота — {SCREENSAVER_MIN_FPS}–{SCREENSAVER_MAX_FPS} "
                "кадров/с. Длительность и FPS относятся к следующей загрузке, "
                "задержка появления действует сразу."
            ),
            font=self.fonts["tiny"], text_color=DIM, anchor="w",
            justify="left", wraplength=360,
        ).pack(fill="x", side="bottom", pady=(10, 0))
        return panel

    def _select_right_tab(self, tab: str) -> None:
        self._right_tab = tab
        for key, button in self._right_tab_buttons.items():
            if key == tab:
                button.configure(fg_color=TEXT, hover_color="#D9D9D9",
                                 border_color=TEXT, text_color="#0D0D0D")
            else:
                button.configure(fg_color=CARD, hover_color=HOVER,
                                 border_color=BORDER, text_color=MUTED)
        if tab == "screensaver":
            self.editor_panel.grid_remove()
            self.screensaver_panel.grid(row=1, column=0, sticky="nsew")
            self._refresh_upload_status()
            if self._convert_running or self._upload_state in ("queued", "uploading"):
                self._schedule_upload_poll(300)
        else:
            self.screensaver_panel.grid_remove()
            self.editor_panel.grid(row=1, column=0, sticky="nsew")

    def _init_screensaver_ui(self) -> None:
        saver = normalize_screensaver(self.config.get("screensaver", {}))
        self._saver_form_guard = True
        try:
            self.saver_enabled_var.set(bool(saver["enabled"]))
            self.saver_timeout_var.set(str(saver["timeout_sec"]))
            self.saver_loop_var.set(str(saver["loop_sec"]))
            self.saver_fps_var.set(str(saver["fps"]))
        finally:
            self._saver_form_guard = False
        self._update_saver_enabled_view()
        self._update_saver_file_label(str(saver.get("video_path") or ""))
        self._refresh_upload_status()
        if self._convert_running or self._upload_state in ("queued", "uploading"):
            self._schedule_upload_poll(300)

    def _set_saver_error(self, message: str) -> None:
        self.saver_error_label.configure(text=message)

    def _update_saver_file_label(self, video_path: str) -> None:
        if video_path:
            self.saver_file_label.configure(
                text=f"Выбранный файл: {Path(video_path).name}"
            )
        else:
            self.saver_file_label.configure(
                text="Файл не выбран — работает встроенная анимация"
            )

    def _update_saver_enabled_view(self) -> None:
        enabled = bool(self.saver_enabled_var.get())
        self.saver_enabled_switch.configure(
            text="включена" if enabled else "выключена",
            text_color=TEXT if enabled else MUTED,
        )

    def _on_saver_text_changed(self, *_args: Any) -> None:
        if self._saver_form_guard:
            return
        self._update_saver_enabled_view()
        if self._saver_save_job is not None:
            try:
                self.after_cancel(self._saver_save_job)
            except Exception:  # noqa: BLE001
                pass
        self._saver_save_job = self.after(600, self._save_saver_after_edit)

    def _save_saver_after_edit(self) -> None:
        self._saver_save_job = None
        self._save_screensaver_settings(show_note=True)

    def _read_saver_form(self) -> Optional[dict[str, Any]]:
        raw_timeout = self.saver_timeout_var.get().strip()
        raw_loop = self.saver_loop_var.get().strip()
        raw_fps = self.saver_fps_var.get().strip()
        try:
            timeout = int(raw_timeout)
        except ValueError:
            self._set_saver_error("Задержка появления: введите целое число секунд")
            return None
        if not (SCREENSAVER_MIN_TIMEOUT_SEC <= timeout <= SCREENSAVER_MAX_TIMEOUT_SEC):
            self._set_saver_error(
                f"Задержка появления: от {SCREENSAVER_MIN_TIMEOUT_SEC} "
                f"до {SCREENSAVER_MAX_TIMEOUT_SEC} секунд"
            )
            return None
        try:
            loop = int(raw_loop)
        except ValueError:
            self._set_saver_error("Длительность ролика: введите целое число секунд")
            return None
        try:
            fps = int(raw_fps)
        except ValueError:
            self._set_saver_error("Кадров/с: введите целое число")
            return None
        if not (SCREENSAVER_MIN_LOOP_SEC <= loop <= SCREENSAVER_MAX_LOOP_SEC):
            self._set_saver_error(
                f"Длительность ролика: от {SCREENSAVER_MIN_LOOP_SEC} "
                f"до {SCREENSAVER_MAX_LOOP_SEC} секунд"
            )
            return None
        if not (SCREENSAVER_MIN_FPS <= fps <= SCREENSAVER_MAX_FPS):
            self._set_saver_error(
                f"Кадров/с: от {SCREENSAVER_MIN_FPS} до {SCREENSAVER_MAX_FPS}"
            )
            return None
        self._set_saver_error("")
        return {
            "enabled": bool(self.saver_enabled_var.get()),
            "timeout_sec": timeout,
            "loop_sec": loop,
            "fps": fps,
        }

    def _save_screensaver_settings(self, show_note: bool = False) -> bool:
        if self._closing:
            return False
        values = self._read_saver_form()
        if values is None:
            return False
        try:
            config = load_config()
            saver = normalize_screensaver(config.get("screensaver", {}))
            saver.update(values)
            config["screensaver"] = saver
            save_config(config)
            self.config = config
        except Exception as exc:  # noqa: BLE001
            self._set_saver_error(f"Не удалось сохранить config.json: {exc}")
            return False
        if show_note:
            self._set_note(
                "Настройки заставки сохранены · задержка действует сразу, "
                "длительность и FPS — для новой загрузки"
            )
        return True

    def _set_video_source(self, path: str) -> None:
        try:
            config = load_config()
            saver = normalize_screensaver(config.get("screensaver", {}))
            saver["video_path"] = path
            config["screensaver"] = saver
            save_config(config)
            self.config = config
        except Exception as exc:  # noqa: BLE001
            logging.getLogger("gui").debug("Не удалось сохранить video_path: %s", exc)
        self._update_saver_file_label(path)

    # ---------------------------------------------------- video upload GUI --
    def _post_ui(self, callback: Callable[[], None]) -> None:
        try:
            self._ui_calls.put_nowait(callback)
        except Exception:  # noqa: BLE001
            pass

    def _drain_ui_calls(self) -> None:
        if self._closing:
            return
        while True:
            try:
                callback = self._ui_calls.get_nowait()
            except queue.Empty:
                break
            try:
                callback()
            except Exception:  # noqa: BLE001
                logging.getLogger("gui").exception("Ошибка UI-колбэка конвертации")
        if not self._closing:
            self.after(80, self._drain_ui_calls)

    def _update_upload_button_state(self) -> None:
        busy = self._convert_running or self._upload_state in ("queued", "uploading")
        source = str(self.config.get("screensaver", {}).get("video_path") or "").strip()
        has_file = bool(source) and Path(source).is_file()
        try:
            self.saver_choose_button.configure(state="disabled" if busy else "normal")
            self.saver_upload_button.configure(
                state="normal" if has_file and not busy else "disabled"
            )
        except Exception:  # noqa: BLE001
            pass

    def _choose_saver_file(self) -> None:
        if self._convert_running or self._upload_state in ("queued", "uploading"):
            return
        selected = filedialog.askopenfilename(
            parent=self,
            title="Видео или картинка для заставки",
            filetypes=[
                ("Видео и анимация", "*.mp4 *.mov *.mkv *.webm *.m4v *.avi *.gif *.webp"),
                ("Картинки", "*.png *.jpg *.jpeg *.bmp *.webp *.tif *.tiff"),
                ("Все файлы", "*.*"),
            ],
        )
        if not selected:
            return
        selected_path = Path(selected).resolve()
        self._set_video_source(str(selected_path))
        if selected_path.suffix.lower() in SAVER_IMAGE_SUFFIXES:
            try:
                loop, fps = _auto_saver_criteria_for_image(selected_path)
            except Exception as exc:  # noqa: BLE001
                self._set_saver_error(f"Не удалось прочитать изображение: {exc}")
                self._set_note("Не удалось прочитать изображение")
                self._update_upload_button_state()
                messagebox.showerror(
                    "esp32-Deck",
                    f"Не удалось прочитать изображение:\n{exc}",
                    parent=self,
                )
                return
            self.saver_loop_var.set(str(loop))
            self.saver_fps_var.set(str(fps))
            if self._saver_save_job is not None:
                try:
                    self.after_cancel(self._saver_save_job)
                except Exception:  # noqa: BLE001
                    pass
                self._saver_save_job = None
            if not self._save_screensaver_settings(show_note=False):
                self._set_note("Проверь поля заставки")
                return
            self._set_note(
                f"Подставлено для файла: {loop} с, {fps} FPS. "
                "Можно изменить и нажать «Загрузить в пульт»"
            )
        else:
            self._set_note(
                "Файл выбран. Проверь длительность и FPS и нажми «Загрузить в пульт»"
            )
        self._set_saver_error("")
        self._update_upload_button_state()

    def _upload_selected_media(self) -> None:
        if self._convert_running or self._upload_state in ("queued", "uploading"):
            return
        source = str(self.config.get("screensaver", {}).get("video_path") or "").strip()
        source_path = Path(source)
        if not source or not source_path.is_file():
            self._set_saver_error("Файл не найден — выбери его заново.")
            self._set_note("Файл заставки не найден")
            self._update_upload_button_state()
            return
        if not self._save_screensaver_settings(show_note=False):
            self._set_note("Исправь поля заставки перед загрузкой")
            return
        values = self._read_saver_form()
        if values is None:
            return
        selected_path = str(source_path)
        loop_sec = int(values["loop_sec"])
        fps = int(values["fps"])
        token = uuid.uuid4().hex
        self._upload_token = token
        self._upload_state = "converting"
        self._convert_running = True
        self._set_saver_error("")
        self.saver_progress.set(0.0)
        self.saver_progress_label.configure(text="Подготовка заставки… 0%")
        self._set_note("Подготовка заставки…")
        self._update_upload_button_state()

        def worker() -> None:
            last_percent = [-1]

            def progress(value: float, text: str) -> None:
                percent = int(round(max(0.0, min(1.0, value)) * 100))
                if percent == last_percent[0]:
                    return
                last_percent[0] = percent

                def apply(p: float = value, t: str = text) -> None:
                    if self._convert_running:
                        self.saver_progress.set(max(0.0, min(1.0, p)))
                        self.saver_progress_label.configure(
                            text=f"Подготовка заставки… {int(round(p * 100))}% · {t}"
                        )

                self._post_ui(apply)

            try:
                info = convert_to_mjpeg(
                    selected_path, UPLOAD_SPOOL_PATH,
                    loop_sec=loop_sec, fps=fps,
                    rotation=0, progress=progress,
                )
            except Exception as exc:  # noqa: BLE001
                self._post_ui(lambda message=str(exc): self._on_convert_failed(message))
                return
            self._post_ui(
                lambda: self._on_convert_finished(token, selected_path, info)
            )

        threading.Thread(
            target=worker, name="esp32-deck-media-convert", daemon=True
        ).start()

    def _on_convert_progress(self, value: float, text: str) -> None:
        if not self._convert_running:
            return
        self.saver_progress.set(max(0.0, min(1.0, value)))
        self.saver_progress_label.configure(
            text=f"Подготовка заставки… {int(round(value * 100))}% · {text}"
        )

    def _on_convert_failed(self, message: str) -> None:
        self._convert_running = False
        self._upload_state = "error"
        self._upload_token = None
        self.saver_progress.set(0.0)
        self.saver_progress_label.configure(text=f"Ошибка подготовки: {message}")
        self._set_note("Не удалось подготовить заставку")
        self._update_upload_button_state()
        try:
            messagebox.showerror(
                "esp32-Deck",
                f"Не удалось подготовить заставку:\n{message}",
                parent=self,
            )
        except Exception:  # noqa: BLE001
            pass

    def _on_convert_finished(self, token: str, source: str, info: dict[str, Any]) -> None:
        self._convert_running = False
        try:
            size = int(info["bytes"])
            crc = int(info["crc32"]) & 0xFFFFFFFF
            frames = int(info.get("frames") or 0)
            fps = int(info.get("fps") or VIDEO_TARGET_FPS)
            quality = int(info.get("quality") or 0)
            if size <= 0 or Path(str(info.get("path") or "")).resolve() != UPLOAD_SPOOL_PATH.resolve():
                raise ValueError("некорректный результат конвертации")
        except Exception as exc:  # noqa: BLE001
            self._on_convert_failed(f"Некорректный результат конвертации: {exc}")
            return

        source_name = Path(source).name
        queued_status = {
            "version": 1,
            "token": token,
            "state": "queued",
            "progress": 0.0,
            "bytes": 0,
            "total": size,
            "message": "Файл подготовлен · ожидание фонового клиента…",
            "source": source_name,
            "updated": time.time(),
        }
        request = {
            "version": 1,
            "token": token,
            "file": UPLOAD_SPOOL_PATH.name,
            "size": size,
            "crc32": crc,
            "frames": frames,
            "fps": fps,
            "quality": quality,
            "source": source_name,
            "created": time.time(),
        }
        try:
            # Сначала статус, затем запрос: фоновый клиент, увидев запрос,
            # сразу перезапишет статус на uploading и не будет затёрт нами.
            write_json_atomic(UPLOAD_STATUS_PATH, queued_status)
            write_json_atomic(UPLOAD_REQUEST_PATH, request)
        except Exception as exc:  # noqa: BLE001
            self._on_convert_failed(f"Не удалось передать задание загрузки: {exc}")
            return

        self._upload_token = token
        self._upload_state = "queued"
        self.saver_progress.set(0.0)
        self.saver_progress_label.configure(
            text=(
                f"MJPEG готов: {frames} кадров, {size / 1024.0:.0f} КБ, "
                f"JPEG {quality}% · ожидание пульта…"
            )
        )
        self._set_note("Заставка подготовлена · загрузка в пульт…")
        self._update_upload_button_state()
        self._schedule_upload_poll(150)

    def _schedule_upload_poll(self, delay: int = 300) -> None:
        if self._closing:
            return
        if self._upload_poll_job is None:
            try:
                self._upload_poll_job = self.after(delay, self._poll_upload_status)
            except Exception:  # noqa: BLE001
                self._upload_poll_job = None

    def _poll_upload_status(self) -> None:
        self._upload_poll_job = None
        if self._closing:
            return
        self._refresh_upload_status()
        if self._convert_running or self._upload_state in ("queued", "uploading"):
            self._schedule_upload_poll(300)

    def _read_upload_status(self) -> dict[str, Any]:
        try:
            status = read_json(UPLOAD_STATUS_PATH)
            return status if isinstance(status, dict) else {}
        except Exception:  # noqa: BLE001
            return {}

    def _refresh_upload_status(self) -> None:
        if self._convert_running:
            return
        status = self._read_upload_status()
        token = str(status.get("token") or "")
        if status and (self._upload_token is None or token == self._upload_token):
            state = str(status.get("state") or "")
            if state in ("queued", "uploading", "done", "error", "cancelled"):
                self._upload_state = state
                if token:
                    self._upload_token = token
                try:
                    progress = float(status.get("progress") or 0.0)
                except (TypeError, ValueError):
                    progress = 0.0
                progress = max(0.0, min(1.0, progress))
                message = str(status.get("message") or "")
                if state == "done":
                    self.saver_progress.set(1.0)
                    extras: list[str] = []
                    if status.get("fps"):
                        extras.append(f"{status.get('fps')} кадров/с")
                    if status.get("frames"):
                        extras.append(f"{status.get('frames')} кадров")
                    if status.get("quality"):
                        extras.append(f"JPEG {status.get('quality')}%")
                    text = "Заставка загружена в пульт"
                    if extras:
                        text += " · " + " · ".join(extras)
                elif state == "error":
                    self.saver_progress.set(progress)
                    text = f"Ошибка загрузки: {message}"
                elif state == "uploading":
                    self.saver_progress.set(progress)
                    text = f"Загрузка в пульт… {int(round(progress * 100))}%"
                    if message:
                        text += f" · {message}"
                elif state == "queued":
                    self.saver_progress.set(0.0)
                    text = "Файл готов · ожидание подключения пульта…"
                else:
                    self.saver_progress.set(progress)
                    text = message or "Загрузка отменена"
                self.saver_progress_label.configure(text=text)
                self._update_upload_button_state()
                return

        if self._upload_token is not None:
            if UPLOAD_REQUEST_PATH.exists():
                self._upload_state = "queued"
                self._update_upload_button_state()
                return
            if self._upload_state in ("queued", "uploading"):
                self._upload_token = None
                self._upload_state = ""

        self._upload_state = ""
        self.saver_progress.set(0.0)
        self._update_upload_button_state()
        runtime = self._read_runtime_status()
        info = runtime.get("idle_info")
        enabled = bool(info.get("enabled", True)) if isinstance(info, dict) else True
        if isinstance(info, dict) and info.get("has_video"):
            try:
                size_kb = float(info.get("file_size") or 0) / 1024.0
            except (TypeError, ValueError):
                size_kb = 0.0
            if enabled:
                self.saver_progress_label.configure(
                    text=(
                        f"В пульте загружена заставка ({size_kb:.0f} КБ). Она "
                        f"запустится через {info.get('timeout_sec', '?')} с бездействия."
                    )
                )
            else:
                self.saver_progress_label.configure(
                    text=(
                        f"В пульте загружена заставка ({size_kb:.0f} КБ). "
                        "Заставка выключена."
                    )
                )
        elif not enabled:
            self.saver_progress_label.configure(
                text="Заставка выключена — экран пульта не будет переключаться на неё."
            )
        else:
            self.saver_progress_label.configure(
                text="Заставка не загружена — на пульте работает встроенная процедурная анимация."
            )

    # --------------------------------------------------------------- render --
    def _render_all(self) -> None:
        self.preset_var.set(self.active_name)
        try:
            self.preset_menu.configure(values=self.preset_names)
        except Exception:  # noqa: BLE001
            pass
        self._style_mode_buttons()
        self._render_tiles()
        self._load_editor()
        self.footer_path.configure(
            text=f"pc_client/presets/{self.active_name}.json"
        )
        self._mark_dirty(self._dirty)

    def _style_mode_buttons(self) -> None:
        for number, button in self.mode_buttons.items():
            if number == self.mode:
                button.configure(fg_color=TEXT, hover_color="#D9D9D9",
                                 border_color=TEXT, text_color="#0D0D0D")
            else:
                button.configure(fg_color=CARD, hover_color=HOVER,
                                 border_color=BORDER, text_color=MUTED)

    def _render_tiles(self) -> None:
        mode = self._mode_data()
        buttons = mode.get("buttons", {})
        encoder = mode.get("encoder", {})
        for key, tile in self.button_tiles.items():
            tile.set_action(buttons.get(key, {"type": "none", "label": ""}))
            selected = self.selection == ("button", key)
            tile.set_selected(selected)
        for key, tile in self.encoder_tiles.items():
            tile.set_action(encoder.get(key, {"type": "none", "label": ""}))
            selected = self.selection == ("encoder", key)
            tile.set_selected(selected)

    def _select(self, section: str, key: str) -> None:
        self.selection = (section, key)
        self._render_tiles()
        self._load_editor()

    def _set_mode(self, number: int) -> None:
        if number == self.mode:
            return
        self.mode = number
        self._style_mode_buttons()
        self._render_tiles()
        self._load_editor()
        self._set_note(f"Режим {number} · {self._mode_data().get('name', '')}")

    # --------------------------------------------------------------- editor --
    def _load_editor(self) -> None:
        if self.selection is None:
            self.element_title.configure(text="ВЫБЕРИТЕ ЭЛЕМЕНТ")
            self.element_subtitle.configure(text="")
            return

        section, key = self.selection
        action = self._current_action()
        mode_name = self._mode_data().get("name", DEFAULT_MODE_NAMES[self.mode])

        if section == "button":
            title = f"КНОПКА {BUTTON_KEYS.index(key) + 1}"
        else:
            title = {
                "enc_left": "ЭНКОДЕР · ВЛЕВО",
                "enc_right": "ЭНКОДЕР · ВПРАВО",
                "enc_press": "ЭНКОДЕР · НАЖАТИЕ",
            }.get(key, "ЭНКОДЕР")
        self.element_title.configure(text=title)
        self.element_subtitle.configure(text=f"РЕЖИМ {self.mode} · {mode_name}")

        kind = str(action.get("type", "none"))
        if kind not in TYPE_LABEL:
            kind = "none"

        allow_app_select = (
            self.mode == 2
            and section == "encoder"
            and key in ("enc_left", "enc_right")
        )
        values = [label for item_kind, label in TYPE_CHOICES
                  if item_kind != "app_select" or allow_app_select]
        if kind == "app_select" and not allow_app_select:
            values.append(TYPE_LABEL["app_select"])
        self.type_menu.configure(values=values)

        self._editor_loading = True
        try:
            self.label_var.set(str(action.get("label", "") or ""))
            self.type_var.set(TYPE_LABEL[kind])
        finally:
            self._editor_loading = False

        self._render_value_editor(kind, action)

    def _render_value_editor(self, kind: str, action: dict[str, Any]) -> None:
        for child in self.value_frame.winfo_children():
            child.destroy()
        self.editor_hint.configure(text="")

        if kind == "media":
            ctk.CTkLabel(
                self.value_frame, text="МЕДИАДЕЙСТВИЕ",
                font=self.fonts["small_bold"], text_color=MUTED, anchor="w",
            ).pack(fill="x", pady=(0, 5))
            labels = [MEDIA_LABEL[key] for key in MEDIA_ACTIONS]
            current = MEDIA_LABEL.get(str(action.get("action")), labels[0])
            var = ctk.StringVar(value=current)
            menu = ctk.CTkOptionMenu(
                self.value_frame, values=labels, variable=var,
                command=self._on_media_changed, height=42, corner_radius=6,
                font=self.fonts["body"], fg_color=CARD_ALT,
                button_color=CARD_ALT, button_hover_color=HOVER,
                dropdown_fg_color=CARD, dropdown_hover_color=HOVER,
                dropdown_text_color=TEXT, text_color=TEXT,
            )
            menu.pack(fill="x")
            self._value_widget = menu

        elif kind == "hotkey":
            ctk.CTkLabel(
                self.value_frame, text="СОЧЕТАНИЕ",
                font=self.fonts["small_bold"], text_color=MUTED, anchor="w",
            ).pack(fill="x", pady=(0, 5))
            self.hotkey_var = ctk.StringVar(value=str(action.get("keys", "")))
            self.hotkey_var.trace_add("write", self._on_hotkey_changed)
            entry = ctk.CTkEntry(
                self.value_frame, textvariable=self.hotkey_var, height=42,
                corner_radius=6, fg_color=CARD_ALT, border_color=BORDER,
                border_width=1, text_color=TEXT,
                placeholder_text="ctrl+shift+m", placeholder_text_color=DIM,
                font=self.fonts["mono"],
            )
            entry.pack(fill="x", pady=(0, 8))
            ctk.CTkButton(
                self.value_frame, text="ЗАПИСАТЬ СОЧЕТАНИЕ",
                command=self._record_hotkey, height=40, corner_radius=6,
                fg_color=TEXT, hover_color="#D9D9D9", text_color="#0D0D0D",
                font=self.fonts["small_bold"],
            ).pack(fill="x")
            self._value_widget = entry
            self.editor_hint.configure(
                text="Синтаксис библиотеки keyboard: ctrl+shift+m, alt+tab, "
                     "windows+d. Win-клавишу можно ввести вручную."
            )

        elif kind == "f_key":
            ctk.CTkLabel(
                self.value_frame, text="ВИРТУАЛЬНАЯ КЛАВИША",
                font=self.fonts["small_bold"], text_color=MUTED, anchor="w",
            ).pack(fill="x", pady=(0, 5))
            current = str(action.get("key", "F13")).upper()
            if current not in F_KEYS:
                current = "F13"
            var = ctk.StringVar(value=current)
            menu = ctk.CTkOptionMenu(
                self.value_frame, values=list(F_KEYS), variable=var,
                command=self._on_fkey_changed, height=42, corner_radius=6,
                font=self.fonts["mono"], fg_color=CARD_ALT,
                button_color=CARD_ALT, button_hover_color=HOVER,
                dropdown_fg_color=CARD, dropdown_hover_color=HOVER,
                dropdown_text_color=TEXT, text_color=TEXT,
            )
            menu.pack(fill="x")
            self._value_widget = menu
            self.editor_hint.configure(
                text="F13–F24 отправляются через WinAPI (VK 0x7C..0x87) и не "
                     "конфликтуют с основной клавиатурой. Назначьте их в "
                     "REAPER / Blender / OBS."
            )

        elif kind == "app":
            ctk.CTkLabel(
                self.value_frame, text="ПУТЬ ИЛИ URL",
                font=self.fonts["small_bold"], text_color=MUTED, anchor="w",
            ).pack(fill="x", pady=(0, 5))
            self.app_var = ctk.StringVar(value=str(action.get("path", "")))
            self.app_var.trace_add("write", self._on_app_changed)
            entry = ctk.CTkEntry(
                self.value_frame, textvariable=self.app_var, height=42,
                corner_radius=6, fg_color=CARD_ALT, border_color=BORDER,
                border_width=1, text_color=TEXT,
                placeholder_text="C:\\Program Files\\App\\app.exe",
                placeholder_text_color=DIM, font=self.fonts["body"],
            )
            entry.pack(fill="x", pady=(0, 8))
            ctk.CTkButton(
                self.value_frame, text="ОБЗОР…", command=self._browse_app,
                height=40, corner_radius=6, fg_color="transparent",
                hover_color=HOVER, border_width=1, border_color=BORDER,
                text_color=TEXT, font=self.fonts["small_bold"],
            ).pack(fill="x")
            self._value_widget = entry
            self.editor_hint.configure(
                text="Можно указать .exe, .bat, .lnk или ссылку http(s)://."
            )

        elif kind == "app_select":
            ctk.CTkLabel(
                self.value_frame, text="ПЕРЕБОР ПРИЛОЖЕНИЙ",
                font=self.fonts["small_bold"], text_color=MUTED, anchor="w",
            ).pack(fill="x", pady=(0, 5))
            ctk.CTkLabel(
                self.value_frame,
                text="Вращение энкодера перебирает приложения, звучавшие "
                     "последние 5 минут. Текущий канал остаётся, пока вы не "
                     "переключите его сами.",
                font=self.fonts["small"], text_color=TEXT, justify="left",
                wraplength=360, anchor="w",
            ).pack(fill="x", pady=6)

        else:
            ctk.CTkLabel(
                self.value_frame,
                text="Действие отключено. Кнопка ничего не делает.",
                font=self.fonts["small"], text_color=MUTED, justify="left",
                wraplength=360, anchor="w",
            ).pack(fill="x", pady=8)

    # ---------------------------------------------------------- edit events --
    def _apply_action(self, action: dict[str, Any]) -> None:
        if self.selection is None:
            return
        section, key = self.selection
        mode = self._mode_data()
        if section == "button":
            mode.setdefault("buttons", {})[key] = action
            tile = self.button_tiles.get(key)
        else:
            mode.setdefault("encoder", {})[key] = action
            tile = self.encoder_tiles.get(key)
        if tile is not None:
            tile.set_action(action)
        self._mark_dirty(True)

    def _on_label_changed(self, *_args: Any) -> None:
        if self._editor_loading or self.selection is None:
            return
        action = dict(self._current_action())
        action["label"] = self.label_var.get().strip()
        self._apply_action(action)

    def _on_type_changed(self, value: str) -> None:
        if self._editor_loading or self.selection is None:
            return
        kind = LABEL_TYPE.get(value, "none")
        label = str(self._current_action().get("label", "") or "")
        action: dict[str, Any]
        if kind == "media":
            action = {"type": "media", "action": "play_pause", "label": label}
        elif kind == "hotkey":
            action = {"type": "hotkey", "keys": "", "label": label}
        elif kind == "f_key":
            action = {"type": "f_key", "key": "F13", "label": label}
        elif kind == "app":
            action = {"type": "app", "path": "", "args": [], "label": label}
        elif kind == "app_select":
            action = {"type": "app_select", "direction": 1, "label": label}
        else:
            action = {"type": "none", "label": label}
        self._apply_action(action)
        self._render_value_editor(kind, action)

    def _on_media_changed(self, label: str) -> None:
        if self._editor_loading:
            return
        action = dict(self._current_action())
        action["action"] = MEDIA_ID_BY_LABEL.get(label, "play_pause")
        self._apply_action(action)

    def _on_fkey_changed(self, value: str) -> None:
        if self._editor_loading:
            return
        action = dict(self._current_action())
        action["key"] = value
        self._apply_action(action)

    def _on_hotkey_changed(self, *_args: Any) -> None:
        if self._editor_loading or self.selection is None:
            return
        action = dict(self._current_action())
        if action.get("type") != "hotkey":
            return
        action["keys"] = self.hotkey_var.get().strip().lower()
        self._apply_action(action)

    def _on_app_changed(self, *_args: Any) -> None:
        if self._editor_loading or self.selection is None:
            return
        action = dict(self._current_action())
        if action.get("type") != "app":
            return
        action["path"] = self.app_var.get().strip()
        self._apply_action(action)

    def _record_hotkey(self) -> None:
        initial = str(self._current_action().get("keys", ""))
        HotkeyRecorder(self, self.fonts, initial, self._hotkey_recorded)

    def _hotkey_recorded(self, combo: str) -> None:
        if self.selection is None:
            return
        action = dict(self._current_action())
        if action.get("type") != "hotkey":
            return
        action["keys"] = combo
        self._apply_action(action)
        self._load_editor()
        self._set_note(f"Записано сочетание: {combo.upper()}")

    def _browse_app(self) -> None:
        path = filedialog.askopenfilename(
            parent=self,
            title="Выберите программу",
            filetypes=[
                ("Программы", "*.exe *.bat *.cmd *.lnk *.url"),
                ("Все файлы", "*.*"),
            ],
        )
        if path:
            self.app_var.set(path)
            self._set_note("Путь к приложению обновлён")

    def _reset_element(self) -> None:
        action = {"type": "none", "label": ""}
        self._apply_action(action)
        self._load_editor()
        self._set_note("Элемент сброшен")

    # ------------------------------------------------------------- presets --
    def _on_preset_selected(self, name: str) -> None:
        if not name or name == self.active_name:
            return
        if self._dirty:
            answer = messagebox.askyesnocancel(
                "Несохранённые изменения",
                f"Сохранить изменения в пресет «{self.active_name}»?",
                parent=self,
            )
            if answer is None:
                self.preset_var.set(self.active_name)
                return
            if answer and not self._save_current(show_message=False):
                self.preset_var.set(self.active_name)
                return

        if not self._apply_preset(name):
            self.preset_var.set(self.active_name)
            return
        self.active_name = name
        self.config = load_config()
        set_active_preset(self.config, name)
        try:
            save_config(self.config)
        except ConfigError as exc:
            messagebox.showerror("esp32-Deck", str(exc), parent=self)
        self._preset_mtime = self._active_mtime()
        self._render_all()
        self._set_note(f"Пресет «{name}» применён на пульте")

    def _apply_preset(self, name: str) -> bool:
        try:
            self.preset = load_preset(name)
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("esp32-Deck", f"Не удалось загрузить пресет:\n{exc}",
                                 parent=self)
            return False
        self._dirty = False
        return True

    def _save_current(self, show_message: bool = True) -> bool:
        self.preset["name"] = self.active_name
        try:
            path = save_preset(self.preset, self.active_name)
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("esp32-Deck", f"Не удалось сохранить пресет:\n{exc}",
                                 parent=self)
            return False

        try:
            self.config = load_config()
            set_active_preset(self.config, self.active_name)
            save_config(self.config)
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("esp32-Deck", f"Не удалось сохранить config.json:\n{exc}",
                                 parent=self)
            return False

        self._preset_mtime = self._active_mtime()
        self._mark_dirty(False)
        if show_message:
            self._set_note(f"Сохранено: {path.name} · {time.strftime('%H:%M:%S')}")
        else:
            self._set_note(f"Сохранено: {path.name}")
        return True

    def _new_preset(self) -> None:
        if self._dirty:
            answer = messagebox.askyesnocancel(
                "Новый пресет",
                "Включить текущие несохранённые изменения в новый пресет?",
                parent=self,
            )
            if answer is None:
                return
            if not answer:
                # Пользователь хочет взять сохранённую версию, а не правки.
                self.preset = self._read_preset_or_default(self.active_name)
                self._dirty = False
                self._render_tiles()
                self._load_editor()

        dialog = ctk.CTkInputDialog(
            title="Новый пресет",
            text="Имя нового пресета (латиница или кириллица):",
        )
        raw_name = dialog.get_input()
        if raw_name is None:
            return
        name = sanitize_preset_name(raw_name)
        if not name:
            messagebox.showwarning("esp32-Deck", "Имя пресета не может быть пустым.",
                                   parent=self)
            return
        existing = next(
            (item for item in self.preset_names if item.casefold() == name.casefold()),
            None,
        )
        if existing is not None:
            if not messagebox.askyesno(
                "esp32-Deck",
                f"Пресет «{existing}» уже существует. Заменить его?",
                parent=self,
            ):
                return
            name = existing

        new_preset = copy.deepcopy(self.preset)
        new_preset["name"] = name
        new_preset["description"] = (
            f"Создан на основе «{self.active_name}» "
            f"{time.strftime('%d.%m.%Y %H:%M')}"
        )
        try:
            save_preset(new_preset, name)
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("esp32-Deck", f"Не удалось создать пресет:\n{exc}",
                                 parent=self)
            return

        self.preset_names = list_presets()
        self.active_name = name
        self.preset = load_preset(name)
        self._dirty = False
        self.config = load_config()
        set_active_preset(self.config, name)
        try:
            save_config(self.config)
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("esp32-Deck", str(exc), parent=self)
        self._preset_mtime = self._active_mtime()
        self._render_all()
        self._set_note(f"Создан и активирован пресет «{name}»")

    def _delete_preset(self) -> None:
        if len(self.preset_names) <= 1:
            messagebox.showwarning(
                "esp32-Deck",
                "Нельзя удалить последний пресет. Создайте новый, затем удалите этот.",
                parent=self,
            )
            return
        name = self.active_name
        if not messagebox.askyesno(
            "Удаление пресета",
            f"Удалить пресет «{name}»? Действие необратимо.",
            parent=self,
        ):
            return
        try:
            delete_preset(name)
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("esp32-Deck", f"Не удалось удалить пресет:\n{exc}",
                                 parent=self)
            return

        self.preset_names = list_presets()
        next_name = "Default" if "Default" in self.preset_names else self.preset_names[0]
        self.active_name = next_name
        self.preset = self._read_preset_or_default(next_name)
        self._dirty = False
        self.config = load_config()
        set_active_preset(self.config, next_name)
        try:
            save_config(self.config)
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("esp32-Deck", str(exc), parent=self)
        self._preset_mtime = self._active_mtime()
        self._render_all()
        self._set_note(f"Пресет «{name}» удалён · активен «{next_name}»")

    def _sync_presets_from_disk(self) -> None:
        if self._closing:
            return
        try:
            names = list_presets()
            if names != self.preset_names:
                self.preset_names = names
                self.preset_menu.configure(values=names)
                if self.active_name not in names:
                    fallback = "Default" if "Default" in names else names[0]
                    self.active_name = fallback
                    self.preset = self._read_preset_or_default(fallback)
                    self.config = load_config()
                    set_active_preset(self.config, fallback)
                    try:
                        save_config(self.config)
                    except Exception:  # noqa: BLE001
                        pass
                    self._render_all()
                    self._set_note(f"Активный пресет исчез · выбран «{fallback}»")

            if not self._dirty and self.active_name in names:
                mtime = self._active_mtime()
                if mtime and mtime != self._preset_mtime:
                    try:
                        self.preset = load_preset(self.active_name)
                        self._preset_mtime = mtime
                        self._render_all()
                        self._set_note("Пресет обновлён на диске")
                    except Exception:  # noqa: BLE001
                        pass
        finally:
            if not self._closing:
                self._sync_job = self.after(5000, self._sync_presets_from_disk)

    # --------------------------------------------------------------- status --
    def _find_daemon_pid(self) -> Optional[int]:
        if self._daemon_pid:
            try:
                proc = psutil.Process(self._daemon_pid)
                cmdline = " ".join(proc.cmdline())
                if "main.py" in cmdline:
                    return self._daemon_pid
            except Exception:  # noqa: BLE001
                self._daemon_pid = None

        for proc in psutil.process_iter(["pid", "name", "cmdline", "cwd"]):
            try:
                name = str(proc.info.get("name") or "").lower()
                if name not in ("python.exe", "pythonw.exe"):
                    continue
                cmdline = proc.info.get("cmdline") or []
                joined = " ".join(str(part) for part in cmdline)
                if "main.py" not in joined:
                    continue
                cwd = proc.info.get("cwd")
                if "pc_client" in joined.replace("\\", "/"):
                    return int(proc.info["pid"])
                if cwd and Path(cwd).resolve() == APP_DIR:
                    return int(proc.info["pid"])
            except Exception:  # noqa: BLE001
                continue
        return None

    def _read_runtime_status(self) -> dict[str, Any]:
        try:
            data = read_json(STATUS_PATH)
            return data if isinstance(data, dict) else {}
        except Exception:  # noqa: BLE001
            return {}

    def _refresh_status(self) -> None:
        if self._closing:
            return
        try:
            status = self._read_runtime_status()
            pid = self._find_daemon_pid()
            if pid is None:
                status_pid = status.get("pid")
                if status_pid:
                    try:
                        proc = psutil.Process(int(status_pid))
                        if "main.py" in " ".join(proc.cmdline()):
                            pid = int(status_pid)
                            self._daemon_pid = pid
                    except Exception:  # noqa: BLE001
                        pid = None

            if pid is None:
                self.status_dot.configure(text_color=DIM)
                self.status_title.configure(text="КЛИЕНТ НЕ ЗАПУЩЕН",
                                            text_color=MUTED)
                self.status_detail.configure(
                    text="Фоновый main.py не найден · нажмите ЗАПУСТИТЬ"
                )
                self.restart_button.configure(text="ЗАПУСТИТЬ")
            else:
                self._daemon_pid = pid
                self.restart_button.configure(text="ПЕРЕЗАПУСТИТЬ")
                updated = float(status.get("updated") or 0)
                age = time.time() - updated if updated else 999.0
                if age > 12:
                    self.status_dot.configure(text_color="#B0B0B0")
                    self.status_title.configure(text="КЛИЕНТ ЗАПУЩЕН",
                                                text_color=TEXT)
                    self.status_detail.configure(
                        text=f"PID {pid} · нет свежих данных статуса"
                    )
                elif status.get("online"):
                    self.status_dot.configure(text_color=TEXT)
                    self.status_title.configure(text="ПУЛЬТ НА СВЯЗИ",
                                                text_color=TEXT)
                    self.status_detail.configure(
                        text=(
                            f"{status.get('port') or 'USB'} · MODE "
                            f"{status.get('mode', '?')} · "
                            f"{status.get('preset', '')}"
                        )
                    )
                else:
                    self.status_dot.configure(text_color="#B0B0B0")
                    self.status_title.configure(text="ОЖИДАНИЕ ПУЛЬТА",
                                                text_color=TEXT)
                    self.status_detail.configure(
                        text=f"PID {pid} · пресет {status.get('preset', self.active_name)}"
                    )
            if not self._convert_running and self._upload_state not in ("queued", "uploading"):
                self._refresh_upload_status()
        except Exception:  # noqa: BLE001
            logging.getLogger("gui").debug("Ошибка обновления статуса", exc_info=True)
        finally:
            if not self._closing:
                self._status_job = self.after(1500, self._refresh_status)

    def _restart_daemon(self) -> None:
        pids: list[int] = []
        if self._daemon_pid:
            pids.append(self._daemon_pid)
        pid = self._find_daemon_pid()
        if pid and pid not in pids:
            pids.append(pid)

        self._set_note("Перезапуск фонового клиента…")
        for process_id in pids:
            try:
                proc = psutil.Process(process_id)
                proc.terminate()
            except Exception:  # noqa: BLE001
                pass
        deadline = time.time() + 4.0
        while time.time() < deadline and pids:
            alive = []
            for process_id in pids:
                try:
                    proc = psutil.Process(process_id)
                    if proc.is_running() and proc.status() != psutil.STATUS_ZOMBIE:
                        alive.append(process_id)
                except Exception:  # noqa: BLE001
                    pass
            pids = alive
            if not pids:
                break
            time.sleep(0.2)
        for process_id in pids:
            try:
                psutil.Process(process_id).kill()
            except Exception:  # noqa: BLE001
                pass

        python = Path(sys.executable)
        pythonw = python.with_name("pythonw.exe")
        executable = pythonw if pythonw.exists() else python
        creationflags = 0
        if sys.platform == "win32":
            creationflags = (
                getattr(subprocess, "DETACHED_PROCESS", 0)
                | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            )
            if executable.name.lower() == "python.exe":
                creationflags |= getattr(subprocess, "CREATE_NO_WINDOW", 0)

        try:
            subprocess.Popen(
                [str(executable), str(APP_DIR / "main.py")],
                cwd=str(APP_DIR),
                creationflags=creationflags,
                close_fds=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            logging.getLogger("gui").info("Фоновый клиент перезапущен: %s", executable)
            self._daemon_pid = None
            self._set_note("Фоновый клиент запущен · ожидание USB")
        except Exception as exc:  # noqa: BLE001
            logging.getLogger("gui").exception("Не удалось запустить клиент")
            messagebox.showerror("esp32-Deck", f"Не удалось запустить main.py:\n{exc}",
                                 parent=self)
            self._set_note("Ошибка запуска клиента")

    # ----------------------------------------------------------------- misc --
    def _mark_dirty(self, dirty: bool) -> None:
        self._dirty = bool(dirty)
        if self._dirty:
            self.footer_note.configure(text="● ИЗМЕНЕНО · НЕ СОХРАНЕНО",
                                       text_color=TEXT)
        else:
            self.footer_note.configure(text="", text_color=MUTED)

    def _set_note(self, message: str) -> None:
        self._last_note = message
        self.footer_note.configure(text=message, text_color=MUTED)

    def _on_close(self) -> None:
        if self._dirty:
            answer = messagebox.askyesnocancel(
                "Выход",
                "Сохранить изменения перед закрытием?",
                parent=self,
            )
            if answer is None:
                return
            if answer and not self._save_current(show_message=False):
                return
        if self._saver_save_job is not None:
            try:
                self.after_cancel(self._saver_save_job)
            except Exception:  # noqa: BLE001
                pass
            self._saver_save_job = None
            self._save_screensaver_settings(show_note=False)
        self._closing = True
        if self._status_job:
            try:
                self.after_cancel(self._status_job)
            except Exception:  # noqa: BLE001
                pass
        if self._sync_job:
            try:
                self.after_cancel(self._sync_job)
            except Exception:  # noqa: BLE001
                pass
        if self._upload_poll_job is not None:
            try:
                self.after_cancel(self._upload_poll_job)
            except Exception:  # noqa: BLE001
                pass
            self._upload_poll_job = None
        self.destroy()


def main() -> int:
    install_excepthook()
    try:
        app = Configurator()
    except Exception as exc:  # noqa: BLE001
        logging.getLogger("gui").exception("Не удалось открыть конфигуратор")
        try:
            messagebox.showerror("esp32-Deck", f"Не удалось открыть конфигуратор:\n{exc}")
        except Exception:  # noqa: BLE001
            pass
        return 1
    app.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
