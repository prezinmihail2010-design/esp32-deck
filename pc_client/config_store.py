#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Хранилище конфигурации и пресетов esp32-Deck.

Модуль общий для фонового клиента (:mod:`main`) и графического
конфигуратора (:mod:`gui`).  Он отвечает за:

* ``config.json`` — общие настройки (serial/audio/mic/ui) и имя активного
  пресета;
* ``presets/*.json`` — по одному читаемому файлу на пресет;
* трёхрежимную схему ``mode_1`` / ``mode_2`` / ``mode_3`` (9 кнопок +
  3 действия энкодера в каждом режиме);
* атомарную запись JSON (GUI и демон никогда не читают полузаписанный файл);
* миграцию старого ``config.json`` с секцией ``modes``;
* подпись файлов для hot-reload в демоне.

Схема действия::

    {"type": "media",  "action": "play_pause", "label": "Плей / Пауза"}
    {"type": "hotkey", "keys": "ctrl+shift+m", "label": "Микрофон"}
    {"type": "f_key",  "key": "F13",           "label": "REAPER: Play"}
    {"type": "app",    "path": "C:/app.exe", "args": [], "label": "Запуск"}
    {"type": "app_select", "direction": 1, "label": "Следующее приложение"}
    {"type": "none",   "label": ""}
"""

from __future__ import annotations

import copy
import json
import os
import re
import tempfile
import time
from pathlib import Path
from typing import Any, Iterable, Optional

APP_DIR = Path(__file__).resolve().parent
CONFIG_PATH = APP_DIR / "config.json"
PRESETS_DIR = APP_DIR / "presets"
STATUS_PATH = APP_DIR / "runtime_status.json"
UPLOAD_REQUEST_PATH = APP_DIR / "idle_upload_request.json"
UPLOAD_STATUS_PATH = APP_DIR / "idle_upload_status.json"
UPLOAD_SPOOL_NAME = "idle_upload.mjpeg"
UPLOAD_SPOOL_PATH = APP_DIR / UPLOAD_SPOOL_NAME

SCREENSAVER_MIN_TIMEOUT_SEC = 3
SCREENSAVER_MAX_TIMEOUT_SEC = 3600
SCREENSAVER_MIN_LOOP_SEC = 2
SCREENSAVER_MAX_LOOP_SEC = 300
SCREENSAVER_MIN_FPS = 1
SCREENSAVER_MAX_FPS = 30
SCREENSAVER_MAX_VIDEO_BYTES = 3_400_000

CURRENT_VERSION = 2

MODE_NUMBERS = (1, 2, 3)
MODE_SECTIONS = {1: "mode_1", 2: "mode_2", 3: "mode_3"}
DEFAULT_MODE_NAMES = {1: "MASTER", 2: "APP SELECT", 3: "CUSTOM"}

# Соответствие визуальных позиций 3×3 физическим номерам кнопок (BTN:1..9),
# которые присылает прошивка.  Порядок задан слева направо, сверху вниз.
DEFAULT_BUTTON_ORDER: tuple[int, ...] = (1, 3, 9, 7, 4, 8, 6, 5, 2)

BUTTON_KEYS = tuple(f"btn_{i}" for i in range(1, 10))
ENCODER_KEYS = ("enc_left", "enc_right", "enc_press")

ACTION_TYPES = ("none", "media", "hotkey", "f_key", "app", "app_select")

MEDIA_ACTIONS = {
    "play_pause": "Play / Pause",
    "next_track": "Next track",
    "prev_track": "Previous track",
    "stop": "Stop",
    "volume_up": "Volume up",
    "volume_down": "Volume down",
    "volume_mute": "Volume mute",
}

MEDIA_ACTIONS_RU = {
    "play_pause": "Плей / Пауза",
    "next_track": "Следующий трек",
    "prev_track": "Предыдущий трек",
    "stop": "Стоп",
    "volume_up": "Громче",
    "volume_down": "Тише",
    "volume_mute": "Выключить звук",
}

# Виртуальные клавиши F13..F24: VK 0x7C..0x87.  Их не занимает обычная
# клавиатура, поэтому они идеальны для биндов в REAPER, Blender и OBS.
F_KEYS = tuple(f"F{i}" for i in range(13, 25))
F_KEY_VK = {f"F{i}": 0x7B + (i - 12) for i in range(13, 25)}

HOTKEY_ALIASES = {
    "win": "windows",
    "cmd": "windows",
    "super": "windows",
    "control": "ctrl",
    "option": "alt",
    "esc": "escape",
    "return": "enter",
    "del": "delete",
    "ins": "insert",
    "pgup": "page up",
    "pgdn": "page down",
    "spacebar": "space",
}

DEFAULT_CONFIG: dict[str, Any] = {
    "version": CURRENT_VERSION,
    "active_preset": "Default",
    "button_order": list(DEFAULT_BUTTON_ORDER),
    "serial": {
        "port": "auto",
        "baud": 115200,
        "reconnect_seconds": 1.0,
        "handshake_timeout_seconds": 3.0,
        "heartbeat_seconds": 2.0,
        "probe_all_ports": True,
    },
    "audio": {
        "mode1": {"target": "master"},
        "mode2": {"target": "encoder_select", "fallback_to_master": True},
        "mode3": {
            "target": "app",
            "app": "Spotify.exe",
            "fallback_app": "firefox.exe",
            "fallback_to_master": True,
        },
    },
    "mic": {"enabled": True},
    "screensaver": {
        "enabled": True,
        "timeout_sec": 30,
        "loop_sec": 10,
        "fps": 10,
        "video_path": "",
    },
    "ui": {
        "status_log_seconds": 30.0,
        "activity_window_seconds": 300.0,
        "peak_threshold": 0.0005,
        "button_capture": False,
        "button_capture_until": 0.0,
    },
}


class ConfigError(RuntimeError):
    """Ошибка чтения/проверки config.json или файла пресета."""


# ---------------------------------------------------------------------------
#  Низкоуровневое чтение/запись
# ---------------------------------------------------------------------------
def read_json(path: Path) -> Any:
    try:
        with path.open("r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError as exc:
        raise ConfigError(f"Файл не найден: {path}") from exc
    except json.JSONDecodeError as exc:
        raise ConfigError(
            f"Ошибка JSON в {path.name}: строка {exc.lineno}, {exc.msg}"
        ) from exc
    except OSError as exc:
        raise ConfigError(f"Не удалось прочитать {path}: {exc}") from exc


def write_json_atomic(path: Path, data: Any) -> None:
    """Записать JSON через временный файл и ``os.replace``.

    GUI и демон работают одновременно: без атомарной замены hot-reload мог бы
    прочитать файл в момент, когда он ещё не дописан.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    last_error: Optional[OSError] = None
    for attempt in range(5):
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
                f.write(payload)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_name, path)
            return
        except OSError as exc:
            last_error = exc
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            time.sleep(0.05 * (attempt + 1))
    raise ConfigError(f"Не удалось записать {path}: {last_error}")


# ---------------------------------------------------------------------------
#  Действия
# ---------------------------------------------------------------------------
def empty_action() -> dict[str, Any]:
    return {"type": "none", "label": ""}


def normalize_hotkey(keys: Any) -> str:
    parts: list[str] = []
    for raw in re.split(r"\s*\+\s*", str(keys or "").strip()):
        if not raw:
            continue
        low = re.sub(r"\s+", " ", raw.strip().lower())
        parts.append(HOTKEY_ALIASES.get(low, low))
    return "+".join(parts)


def make_action(kind: str, **kwargs: Any) -> dict[str, Any]:
    action: dict[str, Any] = {"type": kind}
    action.update(kwargs)
    return normalize_action(action)


def normalize_action(raw: Any) -> dict[str, Any]:
    """Привести действие к актуальной схеме (и мигрировать старые типы)."""
    if not isinstance(raw, dict):
        return empty_action()

    source = dict(raw)
    kind = str(source.get("type", "none") or "none").strip().lower()
    label = str(source.get("label", "") or "").strip()

    # --- старые типы из config.json версии 1 -------------------------------
    if kind == "launch":
        kind = "app"
        source.setdefault("path", source.get("program", ""))
        source.setdefault("args", source.get("args", []))
    elif kind == "url":
        kind = "app"
        source.setdefault("path", source.get("url", ""))
    elif kind == "system":
        kind = _system_to_new_type(source, label)

    if kind == "media":
        media = str(source.get("action", "") or "").strip().lower()
        if media == "mute":
            media = "volume_mute"
        if media not in MEDIA_ACTIONS:
            media = "play_pause"
        return {"type": "media", "action": media, "label": label}

    if kind == "hotkey":
        keys = normalize_hotkey(source.get("keys", ""))
        return {"type": "hotkey", "keys": keys, "label": label}

    if kind == "f_key":
        key = str(source.get("key", source.get("keys", "")) or "").strip().upper()
        if key not in F_KEYS:
            key = "F13"
        return {"type": "f_key", "key": key, "label": label}

    if kind == "app":
        path = str(
            source.get("path")
            or source.get("target")
            or source.get("program")
            or source.get("url")
            or ""
        ).strip()
        args = source.get("args", [])
        if isinstance(args, str):
            args = [args]
        if not isinstance(args, list):
            args = [str(args)]
        action = {"type": "app", "path": path, "args": [str(a) for a in args], "label": label}
        return action

    if kind == "app_select":
        try:
            direction = int(source.get("direction", 1))
        except (TypeError, ValueError):
            direction = 1
        return {
            "type": "app_select",
            "direction": 1 if direction >= 0 else -1,
            "label": label,
        }

    return {"type": "none", "label": label}


def _system_to_new_type(source: dict[str, Any], label: str) -> str:
    """Сконвертировать legacy ``system`` в media/hotkey/app/none.

    Функция меняет ``source`` на месте, чтобы :func:`normalize_action`
    использовал уже новые поля.
    """
    action = str(source.get("action", "") or "").strip().lower()
    hotkeys = {
        "lock": "windows+l",
        "screenshot": "windows+shift+s",
        "show_desktop": "windows+d",
        "task_manager": "ctrl+shift+escape",
        "task_view": "windows+tab",
        "settings": "windows+i",
        "notification_center": "windows+a",
        "mic_mute": "ctrl+shift+m",
    }
    if action in ("volume_up", "volume_down", "volume_mute"):
        source["action"] = action
        return "media"
    if action in ("volume_mute", "mute"):
        source["action"] = "volume_mute"
        return "media"
    if action in hotkeys:
        source["keys"] = hotkeys[action]
        return "hotkey"
    if action == "explorer":
        source["path"] = "explorer.exe"
        return "app"
    source["type"] = "none"
    return "none"


def action_tag(action: Any) -> str:
    kind = action.get("type", "none") if isinstance(action, dict) else "none"
    return {
        "media": "MEDIA",
        "hotkey": "HOTKEY",
        "f_key": "F-KEY",
        "app": "APP",
        "app_select": "SELECT",
        "none": "—",
    }.get(kind, "—")


def action_title(action: Any) -> str:
    """Короткая подпись для плитки GUI."""
    if not isinstance(action, dict):
        return "Не назначено"
    kind = action.get("type", "none")
    if kind == "none":
        return "Не назначено"
    if action.get("label"):
        return str(action["label"])
    if kind == "media":
        return MEDIA_ACTIONS_RU.get(str(action.get("action")), "Медиа")
    if kind == "hotkey":
        return str(action.get("keys", "")).upper() or "Комбинация"
    if kind == "f_key":
        return str(action.get("key", "F13"))
    if kind == "app":
        path = str(action.get("path", ""))
        return os.path.basename(path.rstrip("/\\")) or path or "Приложение"
    if kind == "app_select":
        return "Перебор приложений"
    return "Не назначено"


def action_detail(action: Any) -> str:
    """Техническая деталь для плитки GUI."""
    if not isinstance(action, dict):
        return "NOT ASSIGNED"
    kind = action.get("type", "none")
    if kind == "media":
        return str(action.get("action", "")).upper()
    if kind == "hotkey":
        return str(action.get("keys", "")).upper() or "НЕ ЗАДАНА"
    if kind == "f_key":
        return str(action.get("key", ""))
    if kind == "app":
        path = str(action.get("path", ""))
        if path.startswith(("http://", "https://")):
            return path.split("//", 1)[-1].split("/", 1)[0].upper()
        return (os.path.basename(path.rstrip("/\\")) or path or "НЕ ЗАДАН").upper()
    if kind == "app_select":
        return "5 MIN ACTIVITY"
    return "NOT ASSIGNED"


def describe_action(action: Any) -> str:
    if not isinstance(action, dict):
        return "нет действия"
    kind = action.get("type", "none")
    if kind == "media":
        return f"медиа: {MEDIA_ACTIONS.get(str(action.get('action')), '?')}"
    if kind == "hotkey":
        return f"hotkey: {action.get('keys') or '?'}"
    if kind == "f_key":
        return f"клавиша {action.get('key', '?')}"
    if kind == "app":
        return f"запуск: {action.get('path') or '?'}"
    if kind == "app_select":
        return "перебор аудиоприложений"
    return "нет действия"


# ---------------------------------------------------------------------------
#  Пресеты
# ---------------------------------------------------------------------------
def sanitize_preset_name(name: Any) -> str:
    text = str(name or "").strip()
    text = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", text)
    text = text.replace(".", " ")
    text = re.sub(r"\s+", " ", text).strip(" .")
    return text[:40]


def preset_path(name: str) -> Path:
    clean = sanitize_preset_name(name) or "Preset"
    return PRESETS_DIR / f"{clean}.json"


def normalize_preset(raw: Any, name: str = "") -> dict[str, Any]:
    raw = raw if isinstance(raw, dict) else {}
    preset_name = sanitize_preset_name(raw.get("name") or name) or "Preset"
    preset: dict[str, Any] = {
        "version": CURRENT_VERSION,
        "name": preset_name,
        "description": str(raw.get("description", "") or ""),
    }

    for number in MODE_NUMBERS:
        section = MODE_SECTIONS[number]
        raw_mode = raw.get(section)
        if not isinstance(raw_mode, dict):
            legacy_modes = raw.get("modes")
            if isinstance(legacy_modes, dict):
                raw_mode = legacy_modes.get(str(number), {})
        if not isinstance(raw_mode, dict):
            raw_mode = {}

        raw_buttons = raw_mode.get("buttons")
        if not isinstance(raw_buttons, dict):
            raw_buttons = {}

        buttons: dict[str, Any] = {}
        for index, key in enumerate(BUTTON_KEYS, start=1):
            candidate = raw_buttons.get(key)
            if candidate is None:
                candidate = raw_buttons.get(str(index), raw_buttons.get(index))
            buttons[key] = normalize_action(candidate)

        raw_encoder = raw_mode.get("encoder")
        if not isinstance(raw_encoder, dict):
            raw_encoder = {}

        encoder = {
            "enc_left": normalize_action(
                raw_encoder.get("enc_left", raw_encoder.get("rotate_ccw"))
            ),
            "enc_right": normalize_action(
                raw_encoder.get("enc_right", raw_encoder.get("rotate_cw"))
            ),
            "enc_press": normalize_action(
                raw_encoder.get("enc_press", raw_encoder.get("press"))
            ),
        }

        # APP SELECT — осмысленное действие только в MODE 2 и только на
        # вращении энкодера. На кнопках клиент его не исполняет, поэтому
        # сбрасываем такое действие, даже если оно пришло из старого JSON.
        for key in BUTTON_KEYS:
            if buttons[key].get("type") == "app_select":
                buttons[key] = empty_action()
        if number != 2:
            for key in ("enc_left", "enc_right"):
                if encoder[key].get("type") == "app_select":
                    encoder[key] = empty_action()
        for key in ("enc_left", "enc_right", "enc_press"):
            if encoder[key].get("type") == "app_select" and key == "enc_press":
                encoder[key] = empty_action()

        preset[section] = {
            "name": str(raw_mode.get("name") or DEFAULT_MODE_NAMES[number]),
            "buttons": buttons,
            "encoder": encoder,
        }
    return preset


def validate_preset(preset: dict[str, Any]) -> None:
    if not isinstance(preset, dict):
        raise ConfigError("Пресет должен быть объектом JSON")
    if not sanitize_preset_name(preset.get("name")):
        raise ConfigError("У пресета должно быть имя")
    for number in MODE_NUMBERS:
        section = MODE_SECTIONS[number]
        mode = preset.get(section)
        if not isinstance(mode, dict):
            raise ConfigError(f"В пресете отсутствует секция {section}")
        buttons = mode.get("buttons")
        encoder = mode.get("encoder")
        if not isinstance(buttons, dict) or not isinstance(encoder, dict):
            raise ConfigError(f"{section}: нужны объекты buttons и encoder")
        for key in BUTTON_KEYS:
            _validate_action(buttons.get(key), f"{section}.buttons.{key}")
        for key in ENCODER_KEYS:
            _validate_action(encoder.get(key), f"{section}.encoder.{key}")


def _validate_action(action: Any, where: str) -> None:
    if not isinstance(action, dict):
        raise ConfigError(f"{where}: действие должно быть объектом")
    kind = action.get("type", "none")
    if kind not in ACTION_TYPES:
        raise ConfigError(f"{where}: неизвестный тип действия '{kind}'")
    if kind == "media" and action.get("action") not in MEDIA_ACTIONS:
        raise ConfigError(f"{where}: недопустимое медиадействие")
    if kind == "hotkey" and not normalize_hotkey(action.get("keys", "")):
        raise ConfigError(f"{where}: пустая комбинация клавиш")
    if kind == "f_key" and action.get("key") not in F_KEYS:
        raise ConfigError(f"{where}: клавиша должна быть F13..F24")
    if kind == "app" and not str(action.get("path", "")).strip():
        raise ConfigError(f"{where}: не указан путь или URL приложения")


def list_presets() -> list[str]:
    PRESETS_DIR.mkdir(parents=True, exist_ok=True)
    names = []
    for path in PRESETS_DIR.glob("*.json"):
        if path.name.startswith("."):
            continue
        if path.stem:
            names.append(path.stem)
    names.sort(key=str.casefold)
    return names


def load_preset(name: str) -> dict[str, Any]:
    path = preset_path(name)
    raw = read_json(path)
    preset = normalize_preset(raw, path.stem)
    validate_preset(preset)
    return preset


def save_preset(preset: dict[str, Any], name: Optional[str] = None) -> Path:
    clean_name = sanitize_preset_name(name or preset.get("name", ""))
    if not clean_name:
        raise ConfigError("Не задано имя пресета")
    # Windows не различает регистр имён файлов: «default» и «Default» — один
    # и тот же пресет.  Не создаём невидимый дубликат.
    for existing in list_presets():
        if existing.casefold() == clean_name.casefold():
            clean_name = existing
            break
    data = copy.deepcopy(preset)
    data["name"] = clean_name
    data["version"] = CURRENT_VERSION
    data = normalize_preset(data, clean_name)
    validate_preset(data)
    path = PRESETS_DIR / f"{clean_name}.json"
    write_json_atomic(path, data)
    return path


def delete_preset(name: str) -> None:
    names = list_presets()
    if len(names) <= 1:
        raise ConfigError("Нельзя удалить последний пресет")
    path = preset_path(name)
    if not path.exists():
        raise ConfigError(f"Пресет не найден: {name}")
    path.unlink()


# ---------------------------------------------------------------------------
#  config.json
# ---------------------------------------------------------------------------
def normalize_button_order(value: Any) -> list[int]:
    """Проверить порядок кнопок: ровно 9 уникальных номеров 1..9.

    Значение — номера, которые присылает прошивка (`BTN:N`), в порядке
    визуальных позиций 1..9.  При любой ошибке возвращается стартовый порядок.
    """
    if not isinstance(value, (list, tuple)):
        return list(DEFAULT_BUTTON_ORDER)
    try:
        items = [int(item) for item in value]
    except (TypeError, ValueError):
        return list(DEFAULT_BUTTON_ORDER)
    if len(items) != 9 or sorted(items) != list(range(1, 10)):
        return list(DEFAULT_BUTTON_ORDER)
    return items


def _coerce_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def normalize_screensaver(raw: Any) -> dict[str, Any]:
    """Привести секцию screensaver к допустимым значениям прошивки."""
    source = raw if isinstance(raw, dict) else {}
    enabled = source.get("enabled", True)
    if isinstance(enabled, str):
        enabled = enabled.strip().lower() in ("1", "true", "yes", "on")
    else:
        enabled = bool(enabled)
    timeout = _coerce_int(source.get("timeout_sec", 30), 30)
    loop = _coerce_int(source.get("loop_sec", 10), 10)
    fps = _coerce_int(source.get("fps", 10), 10)
    timeout = max(SCREENSAVER_MIN_TIMEOUT_SEC, min(SCREENSAVER_MAX_TIMEOUT_SEC, timeout))
    loop = max(SCREENSAVER_MIN_LOOP_SEC, min(SCREENSAVER_MAX_LOOP_SEC, loop))
    fps = max(SCREENSAVER_MIN_FPS, min(SCREENSAVER_MAX_FPS, fps))
    video_path = str(source.get("video_path", "") or "").strip()
    return {
        "enabled": bool(enabled),
        "timeout_sec": timeout,
        "loop_sec": loop,
        "fps": fps,
        "video_path": video_path,
    }


def screensaver_command(config_or_saver: dict[str, Any]) -> str:
    """Строка протокола IDLE_CFG для прошивки."""
    source = config_or_saver.get("screensaver", config_or_saver)
    saver = normalize_screensaver(source)
    return "IDLE_CFG:{},{},{}".format(
        1 if saver["enabled"] else 0,
        int(saver["timeout_sec"]),
        int(saver["loop_sec"]),
    )


def _merge_defaults(raw: dict[str, Any]) -> dict[str, Any]:
    config = copy.deepcopy(DEFAULT_CONFIG)
    for key, value in raw.items():
        if key in ("serial", "audio", "mic", "ui") and isinstance(value, dict):
            merged = dict(DEFAULT_CONFIG.get(key, {}))
            merged.update(value)
            config[key] = merged
        elif key == "screensaver" and isinstance(value, dict):
            merged = dict(DEFAULT_CONFIG["screensaver"])
            merged.update(value)
            config["screensaver"] = normalize_screensaver(merged)
        elif key == "button_order":
            config["button_order"] = normalize_button_order(value)
        elif key in ("version", "active_preset"):
            config[key] = value
    if not isinstance(config.get("active_preset"), str):
        config["active_preset"] = "Default"
    config["version"] = CURRENT_VERSION
    return config


def _migrate_legacy_config(raw: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    preset = normalize_preset(raw, "Default")
    config = _merge_defaults(
        {k: v for k, v in raw.items()
         if k in ("serial", "audio", "mic", "ui", "button_order", "screensaver")}
    )
    config["active_preset"] = "Default"
    return config, preset


def load_config(path: Optional[Path] = None) -> dict[str, Any]:
    path = Path(path) if path else CONFIG_PATH
    if not path.exists():
        return copy.deepcopy(DEFAULT_CONFIG)
    raw = read_json(path)
    if not isinstance(raw, dict):
        raise ConfigError("Корень config.json должен быть объектом JSON")
    config = _merge_defaults(raw)
    audio = config.get("audio")
    if not isinstance(audio, dict):
        raise ConfigError("'audio' должен быть объектом")
    for number in MODE_NUMBERS:
        if not isinstance(audio.get(f"mode{number}"), dict):
            audio[f"mode{number}"] = copy.deepcopy(
                DEFAULT_CONFIG["audio"][f"mode{number}"]
            )
    try:
        baud = int(config.get("serial", {}).get("baud", 115200))
    except (TypeError, ValueError) as exc:
        raise ConfigError("serial.baud должен быть целым числом") from exc
    if baud <= 0:
        raise ConfigError("serial.baud должен быть положительным")
    return config


def save_config(config: dict[str, Any], path: Optional[Path] = None) -> Path:
    path = Path(path) if path else CONFIG_PATH
    data = _merge_defaults(config)
    write_json_atomic(path, data)
    return path


def set_active_preset(config: dict[str, Any], name: str) -> dict[str, Any]:
    config["active_preset"] = sanitize_preset_name(name) or "Default"
    return config


def resolve_active_preset_name(config: dict[str, Any]) -> str:
    names = list_presets()
    wanted = sanitize_preset_name(config.get("active_preset", ""))
    if wanted and wanted in names:
        return wanted
    if "Default" in names:
        return "Default"
    return names[0] if names else "Default"


def load_active_preset(config: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    name = resolve_active_preset_name(config)
    try:
        return name, load_preset(name)
    except ConfigError:
        # Битая/удалённая раскладка не должна оставлять демон без действий.
        defaults = default_presets()
        name = "Default"
        return name, copy.deepcopy(defaults["Default"])


# ---------------------------------------------------------------------------
#  Стартовые пресеты
# ---------------------------------------------------------------------------
def _media(action: str, label: str) -> dict[str, Any]:
    return {"type": "media", "action": action, "label": label}


def _hotkey(keys: str, label: str) -> dict[str, Any]:
    return {"type": "hotkey", "keys": keys, "label": label}


def _fkey(key: str, label: str) -> dict[str, Any]:
    return {"type": "f_key", "key": key, "label": label}


def _app(path: str, label: str) -> dict[str, Any]:
    return {"type": "app", "path": path, "args": [], "label": label}


def _select(direction: int, label: str) -> dict[str, Any]:
    return {"type": "app_select", "direction": direction, "label": label}


def _mode(
    name: str,
    buttons: Iterable[dict[str, Any]],
    enc_left: dict[str, Any],
    enc_right: dict[str, Any],
    enc_press: dict[str, Any],
) -> dict[str, Any]:
    button_list = list(buttons)
    if len(button_list) != 9:
        raise ValueError("Нужно ровно 9 кнопок")
    return {
        "name": name,
        "buttons": {key: copy.deepcopy(button_list[i]) for i, key in enumerate(BUTTON_KEYS)},
        "encoder": {
            "enc_left": copy.deepcopy(enc_left),
            "enc_right": copy.deepcopy(enc_right),
            "enc_press": copy.deepcopy(enc_press),
        },
    }


def default_presets() -> dict[str, dict[str, Any]]:
    presets: dict[str, dict[str, Any]] = {}

    presets["Default"] = {
        "version": CURRENT_VERSION,
        "name": "Default",
        "description": "Базовая раскладка: медиа, громкость, скриншоты и запуск ссылок.",
        "mode_1": _mode(
            "MASTER",
            [
                _media("play_pause", "Плей / Пауза"),
                _media("prev_track", "Предыдущий трек"),
                _media("next_track", "Следующий трек"),
                _media("volume_down", "Тише"),
                _media("volume_up", "Громче"),
                _media("volume_mute", "Выключить звук"),
                _hotkey("windows+shift+s", "Скриншот"),
                _hotkey("windows+d", "Рабочий стол"),
                _hotkey("windows+l", "Блокировка"),
            ],
            _media("volume_down", "Тише"),
            _media("volume_up", "Громче"),
            _media("volume_mute", "Mute"),
        ),
        "mode_2": _mode(
            "APP SELECT",
            [
                _hotkey("ctrl+shift+m", "Discord: микрофон"),
                _hotkey("ctrl+shift+d", "Discord: звук"),
                _hotkey("alt+tab", "Alt+Tab"),
                _hotkey("alt+shift+tab", "Alt+Shift+Tab"),
                _media("play_pause", "Плей / Пауза"),
                _media("next_track", "Следующий трек"),
                _media("prev_track", "Предыдущий трек"),
                _hotkey("windows+shift+s", "Скриншот"),
                _hotkey("windows+d", "Рабочий стол"),
            ],
            _select(-1, "Предыдущее приложение"),
            _select(1, "Следующее приложение"),
            _media("play_pause", "Плей / Пауза"),
        ),
        "mode_3": _mode(
            "CUSTOM",
            [
                _hotkey("ctrl+z", "Отменить"),
                _hotkey("ctrl+shift+z", "Повторить"),
                _hotkey("ctrl+s", "Сохранить"),
                _fkey("F13", "Действие 1"),
                _fkey("F14", "Действие 2"),
                _fkey("F15", "Действие 3"),
                _hotkey("space", "Пробел"),
                _media("volume_mute", "Mute"),
                _app("https://open.spotify.com", "Spotify Web"),
            ],
            _hotkey("ctrl+minus", "Масштаб −"),
            _hotkey("ctrl+plus", "Масштаб +"),
            _hotkey("ctrl+0", "Масштаб 100%"),
        ),
    }

    presets["REAPER"] = {
        "version": CURRENT_VERSION,
        "name": "REAPER",
        "description": (
            "REAPER: транспорт, маркеры и микшер на F13–F24. Назначьте эти "
            "виртуальные клавиши действиям в REAPER (Actions → Add shortcut)."
        ),
        "mode_1": _mode(
            "MASTER",
            [
                _fkey("F13", "Play / Stop"),
                _fkey("F14", "Record"),
                _fkey("F15", "Rewind"),
                _fkey("F16", "Forward"),
                _fkey("F17", "В начало"),
                _fkey("F18", "В конец"),
                _fkey("F19", "Loop"),
                _fkey("F20", "Metronome"),
                _fkey("F21", "Save project"),
            ],
            _media("volume_down", "Мониторы −"),
            _media("volume_up", "Мониторы +"),
            _media("volume_mute", "Mute мониторов"),
        ),
        "mode_2": _mode(
            "APP SELECT",
            [
                _hotkey("ctrl+shift+m", "Discord: микрофон"),
                _hotkey("ctrl+shift+d", "Discord: звук"),
                _fkey("F22", "REAPER: Undo"),
                _fkey("F23", "REAPER: Redo"),
                _media("play_pause", "Плей / Пауза"),
                _media("next_track", "Следующий трек"),
                _media("prev_track", "Предыдущий трек"),
                _fkey("F24", "REAPER: Save"),
                _hotkey("alt+tab", "Alt+Tab"),
            ],
            _select(-1, "Предыдущее приложение"),
            _select(1, "Следующее приложение"),
            _fkey("F13", "Play / Stop"),
        ),
        "mode_3": _mode(
            "CUSTOM",
            [
                _fkey("F13", "Track 1: Mute"),
                _fkey("F14", "Track 2: Mute"),
                _fkey("F15", "Track 3: Mute"),
                _fkey("F16", "Track 4: Mute"),
                _fkey("F17", "Track 5: Mute"),
                _fkey("F18", "Track 6: Mute"),
                _fkey("F19", "Solo selected"),
                _fkey("F20", "Arm selected"),
                _fkey("F21", "Normalize"),
            ],
            _fkey("F22", "Previous marker"),
            _fkey("F23", "Next marker"),
            _fkey("F24", "Play / Stop"),
        ),
    }

    presets["Blender"] = {
        "version": CURRENT_VERSION,
        "name": "Blender",
        "description": (
            "Blender: трансформации, режимы и рендер. F13–F24 оставлены под "
            "аддоны и внешние инструменты (OBS, скрипты)."
        ),
        "mode_1": _mode(
            "MASTER",
            [
                _hotkey("g", "Move"),
                _hotkey("r", "Rotate"),
                _hotkey("s", "Scale"),
                _hotkey("tab", "Edit / Object"),
                _hotkey("ctrl+z", "Undo"),
                _hotkey("ctrl+shift+z", "Redo"),
                _hotkey("shift+a", "Add"),
                _hotkey("ctrl+s", "Save"),
                _hotkey("f12", "Render"),
            ],
            _media("volume_down", "Тише"),
            _media("volume_up", "Громче"),
            _media("volume_mute", "Mute"),
        ),
        "mode_2": _mode(
            "APP SELECT",
            [
                _hotkey("ctrl+shift+m", "Discord: микрофон"),
                _hotkey("ctrl+shift+d", "Discord: звук"),
                _hotkey("ctrl+tab", "Следующая вкладка"),
                _hotkey("ctrl+shift+tab", "Предыдущая вкладка"),
                _media("play_pause", "Плей / Пауза"),
                _media("next_track", "Следующий трек"),
                _media("prev_track", "Предыдущий трек"),
                _hotkey("windows+shift+s", "Скриншот"),
                _hotkey("alt+tab", "Alt+Tab"),
            ],
            _select(-1, "Предыдущее приложение"),
            _select(1, "Следующее приложение"),
            _media("play_pause", "Плей / Пауза"),
        ),
        "mode_3": _mode(
            "CUSTOM",
            [
                _fkey("F13", "Аддон: действие 1"),
                _fkey("F14", "Аддон: действие 2"),
                _fkey("F15", "Аддон: действие 3"),
                _fkey("F16", "Аддон: действие 4"),
                _fkey("F17", "Аддон: действие 5"),
                _fkey("F18", "Аддон: действие 6"),
                _hotkey("ctrl+space", "Вид: манипулятор"),
                _hotkey("home", "Вид: всё"),
                _hotkey("ctrl+s", "Сохранить"),
            ],
            _hotkey("ctrl+minus", "Вид: ближе"),
            _hotkey("ctrl+plus", "Вид: дальше"),
            _hotkey("home", "Вид: всё"),
        ),
    }

    # Нормализуем на случай будущих правок литералов.
    return {name: normalize_preset(preset, name) for name, preset in presets.items()}


def ensure_project_files() -> None:
    """Создать presets/, стартовые пресеты и мигрировать старый config.json."""
    PRESETS_DIR.mkdir(parents=True, exist_ok=True)
    had_config = CONFIG_PATH.exists()
    had_presets = bool(list(PRESETS_DIR.glob("*.json")))
    raw: dict[str, Any] = {}

    if had_config:
        try:
            loaded = read_json(CONFIG_PATH)
            raw = loaded if isinstance(loaded, dict) else {}
        except ConfigError:
            raw = {}

    legacy = isinstance(raw.get("modes"), dict) and "active_preset" not in raw
    if legacy:
        config, migrated = _migrate_legacy_config(raw)
        default_path = PRESETS_DIR / "Default.json"
        if not default_path.exists():
            write_json_atomic(default_path, migrated)
        write_json_atomic(CONFIG_PATH, config)
    elif not had_config:
        write_json_atomic(CONFIG_PATH, copy.deepcopy(DEFAULT_CONFIG))

    # Стартовые пресеты создаются при первой установке (или миграции), но НЕ
    # воскрешаются после того, как пользователь осознанно их удалил.
    if legacy or not had_config or not had_presets:
        for name, preset in default_presets().items():
            path = PRESETS_DIR / f"{name}.json"
            if not path.exists():
                write_json_atomic(path, preset)

    # Активный пресет должен существовать; иначе откатываемся на Default.
    try:
        config = load_config()
    except ConfigError:
        config = copy.deepcopy(DEFAULT_CONFIG)
    names = list_presets()
    active = sanitize_preset_name(config.get("active_preset", ""))
    if not active or active not in names:
        config["active_preset"] = "Default" if "Default" in names else (names[0] if names else "Default")
        write_json_atomic(CONFIG_PATH, config)


def config_signature() -> tuple[tuple[str, int, int], ...]:
    """Подпись config.json + всех пресетов для hot-reload."""
    items: list[tuple[str, int, int]] = []

    def add(path: Path) -> None:
        try:
            # Именно mtime: GUI пишет файл атомарно, а демон сравнивает
            # подпись раз в 0.4 с и мгновенно применяет изменения.
            mtime = os.path.getmtime(path)
            size = os.path.getsize(path)
            items.append((path.name, int(mtime * 1_000_000_000), size))
        except OSError:
            items.append((path.name, 0, 0))

    add(CONFIG_PATH)
    if PRESETS_DIR.exists():
        for path in sorted(PRESETS_DIR.glob("*.json")):
            add(path)
    return tuple(items)
