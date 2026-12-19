#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
esp32-Deck — фоновый клиент Windows для модульного контроллера на ESP32.

Возможности:
  * автоматический поиск ESP32 (CP2102/CH340) и handshake PING/PONG;
  * фоновое автопереподключение при выдёргивании USB;
  * три независимых режима тумблера: MASTER, APP SELECT, CUSTOM;
  * 9 макрокнопок и 3 действия энкодера в каждом режиме;
  * действия media / hotkey / f_key (F13..F24) / app;
  * MODE 2: в список попадают только приложения, звучавшие последние
    5 минут, плюс текущий выбранный канал;
  * корректное имя YANDEX MUSIC для десктопного клиента (app.exe);
  * hot-reload config.json и presets/*.json без разрыва USB;
  * двусторонняя синхронизация моторизованного фейдера и микрофона.

Запуск:
    python main.py
    python main.py --port COM5
    python main.py --check-config
    python main.py --dry-run
    python main.py --list-ports
    python main.py --list-presets

Только Windows (pycaw + Core Audio). Проверка конфигурации работает и без
Windows.
"""

from __future__ import annotations

import argparse
import ctypes
import json
import logging
import os
import queue
import re
import subprocess
import sys
import threading
import time
import webbrowser
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

from config_store import (
    APP_DIR,
    CONFIG_PATH,
    F_KEY_VK,
    MODE_SECTIONS,
    SCREENSAVER_MAX_FPS,
    SCREENSAVER_MAX_VIDEO_BYTES,
    SCREENSAVER_MIN_FPS,
    STATUS_PATH,
    UPLOAD_REQUEST_PATH,
    UPLOAD_SPOOL_NAME,
    UPLOAD_STATUS_PATH,
    ConfigError,
    config_signature,
    describe_action,
    ensure_project_files,
    list_presets,
    load_active_preset,
    load_config,
    load_preset,
    normalize_hotkey,
    screensaver_command,
    write_json_atomic,
)

# pyserial импортируется мягко: --check-config работает без зависимостей.
try:
    import serial
    from serial.tools import list_ports
except ImportError:  # pragma: no cover - проверяется в runtime
    serial = None
    list_ports = None

LOG = logging.getLogger("fader")

CP210X_VID = 0x10C4
CH340_VID = 0x1A86
ESP32_NATIVE_VID = 0x303A

# Протокол: ПК шлёт "PING\n" каждые 2 с, ESP32 отвечает "PONG\n". Старые
# прошивки добавляли ":1" (PONG:1 / READY:1) — принимаем оба варианта.
PING_LINE = "PING"

# Пакетная загрузка /idle.mjpeg в LittleFS.  Каждый пакет подтверждается
# прошивкой (IDLE_GO -> сырые байты -> IDLE_ACK), поэтому поток можно
# безопасно приостановить и возобновить без потери смещения.
UPLOAD_CHUNK_BYTES = 1024
UPLOAD_BEGIN_TIMEOUT_S = 10.0
UPLOAD_GO_TIMEOUT_S = 6.0
UPLOAD_ACK_TIMEOUT_S = 10.0
UPLOAD_END_TIMEOUT_S = 20.0

SESSION_ACTIVE = 1
NO_ACTIVE_APPS_LABEL = "NO ACTIVE APPS"

MEDIA_KEYS = {
    "play_pause": "play/pause media",
    "next_track": "next track",
    "prev_track": "previous track",
    "stop": "stop media",
    "volume_up": "volume up",
    "volume_down": "volume down",
    "volume_mute": "volume mute",
}

# app.exe / electron.exe / ApplicationFrameHost.exe — универсальные имена,
# за которыми может скрываться что угодно (в частности Яндекс Музыка).
GENERIC_LAUNCHERS = {"app.exe", "electron.exe", "applicationframehost.exe"}
YANDEX_KEY = "yandex_music"
YANDEX_DISPLAY = "YANDEX MUSIC"
YANDEX_MARKERS = ("yandexmusic", "yandex music", "яндекс музыка", "яндекс.музыка", "яндексмузыка")


def _is_handshake_reply(text: str) -> bool:
    token = text.strip().upper()
    return (
        token in ("PONG", "PONG:1", "READY", "READY:1")
        or token.startswith("PONG:")
        or token.startswith("READY:")
    )


def _configure_console() -> None:
    """UTF-8 output on Windows, including redirected DSH/PowerShell output."""
    if sys.platform == "win32":
        try:
            ctypes.windll.kernel32.SetConsoleOutputCP(65001)
            ctypes.windll.kernel32.SetConsoleCP(65001)
        except Exception:  # noqa: BLE001
            pass
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            pass


# ============================================================================
#  Имена приложений и Windows API
# ============================================================================
def _normalise_app(name: str) -> str:
    """Сравнение имён процессов без регистра, пути и расширения .exe."""
    base = os.path.basename(str(name)).strip().lower()
    if base.endswith(".exe"):
        base = base[:-4]
    return base


def _clean_display(text: str, fallback: str = "APP") -> str:
    """Чистое ASCII-имя для экрана пульта (не более 14 символов)."""
    base = os.path.basename(str(text).strip().strip('"'))
    if base.lower().endswith(".exe"):
        base = base[:-4]
    base = re.sub(r"\s+", " ", base).strip()
    clean = "".join(ch for ch in base if 32 <= ord(ch) <= 126).strip().upper()
    clean = clean[:14].strip()
    if not clean:
        clean = fallback
    return clean


def _looks_like_yandex(*texts: Any) -> bool:
    for text in texts:
        low = str(text or "").lower()
        compact = re.sub(r"[\s._\-]+", "", low)
        if "yandexmusic" in low or "yandexmusic" in compact:
            return True
        if "яндексмузыка" in compact:
            return True
        for marker in YANDEX_MARKERS:
            if marker in low or re.sub(r"[\s._\-]+", "", marker) in compact:
                return True
    return False


def _file_version_strings(path: str) -> list[str]:
    """ProductName / FileDescription из ресурсов exe (pywin32, мягко)."""
    if not path or sys.platform != "win32":
        return []
    try:
        import win32api
    except Exception:  # noqa: BLE001 - pywin32 может отсутствовать
        return []

    result: list[str] = []
    try:
        translations = win32api.GetFileVersionInfo(path, r"\VarFileInfo\Translation")
    except Exception:  # noqa: BLE001 - нет ресурсов версии
        translations = []

    for item in translations or []:
        try:
            lang, codepage = item
        except (TypeError, ValueError):
            continue
        base = rf"\StringFileInfo\{int(lang):04X}{int(codepage):04X}"
        for key in ("ProductName", "FileDescription", "CompanyName"):
            try:
                value = win32api.GetFileVersionInfo(path, base + "\\" + key)
            except Exception:  # noqa: BLE001
                continue
            if isinstance(value, bytes):
                for encoding in ("utf-8", "mbcs"):
                    try:
                        value = value.decode(encoding)
                        break
                    except Exception:  # noqa: BLE001
                        continue
            text = str(value or "").strip()
            if text and text not in result:
                result.append(text)
    return result


def _window_titles_for_pid(pid: int) -> list[str]:
    """Заголовки видимых окон процесса — последний шанс распознать app.exe."""
    if sys.platform != "win32" or not pid:
        return []
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
    except Exception:  # noqa: BLE001
        return []

    titles: list[str] = []
    enum_proc = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

    def callback(hwnd, _lparam):  # type: ignore[no-untyped-def]
        try:
            owner = ctypes.c_ulong()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
            if owner.value != pid or not user32.IsWindowVisible(hwnd):
                return True
            length = user32.GetWindowTextLengthW(hwnd)
            if length <= 0:
                return True
            buffer = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buffer, length + 1)
            title = buffer.value.strip()
            if title:
                titles.append(title)
        except Exception:  # noqa: BLE001 - окно могло закрыться
            pass
        return True

    try:
        user32.EnumWindows(enum_proc(callback), 0)
    except Exception:  # noqa: BLE001
        return []
    return titles[:5]


@dataclass(frozen=True)
class AppInfo:
    """Стабильная идентичность аудиоприложения.

    ``key`` — то, по чему группируются аудиосессии и запоминается выбор.
    Для обычных программ это имя процесса без .exe, для универсальных
    лаунчеров — путь к exe, а для Яндекс Музыки — единый ключ
    ``yandex_music``, чтобы громкость применялась ко всем её сессиям.
    """

    key: str
    display: str
    process: str = ""
    exe: str = ""


_PROC_CACHE: dict[int, tuple[float, float, AppInfo]] = {}
_PROC_CACHE_LOCK = threading.Lock()


def resolve_app_identity(proc: Any) -> AppInfo:
    """Определить ключ и отображаемое имя приложения по psutil.Process."""
    try:
        pid = int(proc.pid)
    except Exception:  # noqa: BLE001
        return AppInfo("unknown", "APP", "", "")

    try:
        created = float(proc.create_time())
    except Exception:  # noqa: BLE001
        created = 0.0
    now = time.monotonic()

    with _PROC_CACHE_LOCK:
        cached = _PROC_CACHE.get(pid)
        if cached and cached[0] == created and now - cached[1] < 15.0:
            return cached[2]

    try:
        name = str(proc.name())
    except Exception:  # noqa: BLE001 - процесс мог завершиться
        name = ""
    try:
        exe = str(proc.exe() or "")
    except Exception:  # noqa: BLE001 - доступ запрещён / процесс завершился
        exe = ""

    low_name = name.lower()
    is_generic = low_name in GENERIC_LAUNCHERS
    products = _file_version_strings(exe) if is_generic else []
    titles = _window_titles_for_pid(pid) if is_generic else []

    # Яндекс Музыка может называться app.exe, electron.exe или даже
    # «Яндекс Музыка.exe» — проверяем все доступные подсказки.
    if _looks_like_yandex(low_name, exe, *products, *titles):
        info = AppInfo(YANDEX_KEY, YANDEX_DISPLAY, name or "app.exe", exe)
    elif is_generic:
        product = ""
        for candidate in products:
            if candidate.strip().lower() not in ("", "app", "electron", "application frame host"):
                product = candidate
                break
        if product:
            display = _clean_display(product)
        elif titles:
            display = _clean_display(titles[0])
        else:
            display = _clean_display(name)

        if exe:
            key = "path:" + os.path.normcase(os.path.abspath(exe))
        else:
            key = f"pid:{pid}"
        info = AppInfo(key, display, name or "app.exe", exe)
    else:
        key = _normalise_app(name) or f"pid:{pid}"
        info = AppInfo(key, _clean_display(name), name, exe)

    with _PROC_CACHE_LOCK:
        if len(_PROC_CACHE) > 512:
            _PROC_CACHE.clear()
        _PROC_CACHE[pid] = (created, now, info)
    return info


def resolve_app_display_name(proc: Any) -> str:
    """Публичный помощник: чистое имя приложения для экрана пульта.

    Для ``app.exe`` / ``electron.exe`` / ``applicationframehost.exe``
    проверяются путь, ProductName и заголовок окна.  Яндекс Музыка всегда
    называется ``YANDEX MUSIC``; остальные имена обрезаются до 14 символов.
    """
    try:
        return resolve_app_identity(proc).display
    except Exception:  # noqa: BLE001
        try:
            return _clean_display(str(proc.name()))
        except Exception:  # noqa: BLE001
            return "APP"


# ============================================================================
#  Windows Core Audio
# ============================================================================
@dataclass
class AudioTarget:
    kind: str                 # "master" | "app"
    app: str = ""             # AppInfo.key
    label: str = "SYSTEM"

    @property
    def key(self) -> tuple[str, str]:
        return (self.kind, self.app if self.kind == "app" else "")


class DryRunAudio:
    """Имитация аудио для отладки без изменения громкости Windows."""

    def __init__(self) -> None:
        self.master = 0.45
        self.apps: dict[str, AppInfo] = {
            "firefox": AppInfo("firefox", "FIREFOX", "firefox.exe"),
            "spotify": AppInfo("spotify", "SPOTIFY", "Spotify.exe"),
            YANDEX_KEY: AppInfo(
                YANDEX_KEY,
                YANDEX_DISPLAY,
                "app.exe",
                r"C:\Users\User\AppData\Local\Programs\YandexMusic\app.exe",
            ),
            "discord": AppInfo("discord", "DISCORD", "Discord.exe"),
        }
        self.volumes = {
            "firefox": 0.50,
            "spotify": 0.35,
            YANDEX_KEY: 0.60,
            "discord": 0.65,
        }
        now = time.time()
        self.last_audio_time = {key: now for key in self.apps}
        self.known_apps = dict(self.apps)
        self.peak_threshold = 0.0005

    def ensure_com(self) -> None:
        return None

    def reset_cache(self) -> None:
        return None

    def master_volume(self) -> float:
        return self.master

    def set_master_volume(self, value: float) -> None:
        self.master = max(0.0, min(1.0, value))

    def poll_activity(self) -> dict[str, AppInfo]:
        now = time.time()
        for key in self.apps:
            self.last_audio_time[key] = now
        self.known_apps = dict(self.apps)
        return self.known_apps

    def list_apps(self) -> list[AppInfo]:
        return sorted(self.known_apps.values(), key=lambda a: a.display)

    def find_app(self, query: str) -> Optional[AppInfo]:
        text = str(query or "").strip()
        if not text:
            return None
        if text in self.known_apps:
            return self.known_apps[text]
        wanted = _normalise_app(text)
        for info in self.known_apps.values():
            if (
                _normalise_app(info.process) == wanted
                or info.display.lower() == text.lower()
                or (info.exe and os.path.normcase(info.exe) == os.path.normcase(text))
            ):
                return info
        return None

    def has_app(self, key: str) -> bool:
        return bool(key and self.find_app(key))

    def app_volume(self, key: str) -> Optional[float]:
        info = self.find_app(key)
        if info is None:
            return None
        return self.volumes.get(info.key)

    def set_app_volume(self, key: str, value: float) -> int:
        info = self.find_app(key)
        if info is None:
            return 0
        self.volumes[info.key] = max(0.0, min(1.0, value))
        return 1

    def get_target_volume(self, target: AudioTarget) -> Optional[float]:
        if target.kind == "master":
            return self.master_volume()
        return self.app_volume(target.app)

    def set_target_volume(self, target: AudioTarget, value: float) -> bool:
        if target.kind == "master":
            self.set_master_volume(value)
            return True
        return self.set_app_volume(target.app, value) > 0

    def close(self) -> None:
        pass


class WindowsAudio:
    """pycaw / Core Audio: master endpoint и per-process сессии.

    Все COM-вызовы выполняются в том потоке, который создал объект.  Перед
    первым обращением (и повторно после каждого переподключения USB) клиент
    вызывает :meth:`ensure_com`, поэтому COM инициализируется в нужном
    апартаменте и не «глохнет» после смены устройства или перезапуска.
    """

    SESSION_CACHE_SECONDS = 0.25

    def __init__(self, peak_threshold: float = 0.0005) -> None:
        if sys.platform != "win32":
            raise RuntimeError("Windows Core Audio доступен только в Windows")

        import comtypes
        from comtypes import CLSCTX_ALL, POINTER, cast
        import psutil  # noqa: F401 - нужен pycaw для Process
        from pycaw.pycaw import (
            AudioUtilities,
            IAudioEndpointVolume,
            IAudioMeterInformation,
        )

        self._comtypes = comtypes
        self._CLSCTX_ALL = CLSCTX_ALL
        self._POINTER = POINTER
        self._cast = cast
        self._AudioUtilities = AudioUtilities
        self._IAudioEndpointVolume = IAudioEndpointVolume
        self._IAudioMeterInformation = IAudioMeterInformation

        self.peak_threshold = max(0.0, float(peak_threshold))
        self.last_audio_time: dict[str, float] = {}
        self.known_apps: dict[str, AppInfo] = {}

        self._com_ready = False
        self._com_owned = False
        self.ensure_com()

        self._sessions: list[Any] = []
        self._sessions_at = 0.0
        self._last_poll_at = 0.0
        self._master_endpoint = None

    def ensure_com(self) -> None:
        """CoInitialize() для текущего потока (идемпотентно)."""
        if self._com_ready:
            return
        try:
            self._comtypes.CoInitialize()
            self._com_owned = True
        except OSError:
            # S_FALSE / RPC_E_CHANGED_MODE: COM уже инициализирован в этом
            # потоке (возможно, другой библиотекой).  Это не ошибка.
            self._com_owned = False
        except Exception as exc:  # noqa: BLE001
            LOG.warning("CoInitialize (audio): %s", exc)
            self._com_owned = False
            return
        self._com_ready = True

    # --------------------------------------------------------------- master --
    def reset_cache(self) -> None:
        """Сбросить endpoint/сессии после переподключения USB-адаптера."""
        self._master_endpoint = None
        self._sessions = []
        self._sessions_at = 0.0
        self._last_poll_at = 0.0

    def _get_master_endpoint(self):
        if self._master_endpoint is not None:
            return self._master_endpoint

        device = self._AudioUtilities.GetSpeakers()
        if device is None:
            raise RuntimeError("Не найдено устройство воспроизведения по умолчанию")

        # pycaw 2023+ возвращает AudioDevice с готовым EndpointVolume;
        # старые версии требуют Activate(); совсем новые могут вернуть сам
        # IAudioEndpointVolume.
        if hasattr(device, "EndpointVolume"):
            endpoint = device.EndpointVolume
        elif hasattr(device, "Activate"):
            iface = device.Activate(
                self._IAudioEndpointVolume._iid_, self._CLSCTX_ALL, None
            )
            endpoint = self._cast(iface, self._POINTER(self._IAudioEndpointVolume))
        else:
            endpoint = device

        self._master_endpoint = endpoint
        return endpoint

    def master_volume(self) -> float:
        try:
            return float(self._get_master_endpoint().GetMasterVolumeLevelScalar())
        except Exception as exc:  # noqa: BLE001 - COM может упасть при смене устройства
            self._master_endpoint = None
            raise RuntimeError(f"Не удалось прочитать системную громкость: {exc}") from exc

    def set_master_volume(self, value: float) -> None:
        value = max(0.0, min(1.0, float(value)))
        try:
            self._get_master_endpoint().SetMasterVolumeLevelScalar(value, None)
            LOG.debug("Master Volume: Windows <- %.0f%%", value * 100.0)
        except Exception:
            # Устройство могло быть переключено/извлечено — пересоздадим endpoint
            # при следующем обращении.
            self._master_endpoint = None
            LOG.exception("Не удалось записать Master Volume")
            raise

    # -------------------------------------------------------------- sessions --
    def _refresh_sessions(self, force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - self._sessions_at < self.SESSION_CACHE_SECONDS:
            return
        try:
            self._sessions = list(self._AudioUtilities.GetAllSessions())
        except Exception as exc:  # noqa: BLE001 - смена устройства/апартамента
            LOG.warning("Не удалось перечислить аудиосессии: %s", exc)
            self._sessions = []
        self._sessions_at = now

    @staticmethod
    def _session_process_name(session: Any) -> Optional[str]:
        try:
            proc = session.Process
            if proc is None:
                return None
            return str(proc.name())
        except Exception:  # noqa: BLE001 - процесс мог завершиться
            return None

    @staticmethod
    def _session_alive(session: Any) -> bool:
        """Отбрасываем только «протухшие» сессии (AudioSessionStateExpired=2)."""
        try:
            return int(session.State) != 2
        except Exception:  # noqa: BLE001
            return True

    def _session_info(self, session: Any) -> Optional[AppInfo]:
        try:
            proc = session.Process
        except Exception:  # noqa: BLE001
            return None
        if proc is None:
            return None
        try:
            return resolve_app_identity(proc)
        except Exception:  # noqa: BLE001
            return None

    @staticmethod
    def _session_volume(session: Any) -> Optional[float]:
        try:
            # ISimpleAudioVolume has GetMasterVolume/SetMasterVolume (not
            # GetVolume, despite the name of the Windows mixer slider).
            return float(session.SimpleAudioVolume.GetMasterVolume())
        except Exception:  # noqa: BLE001
            return None

    def _session_peak(self, session: Any) -> float:
        """Пиковый уровень сессии через IAudioMeterInformation."""
        try:
            meter = session._ctl.QueryInterface(self._IAudioMeterInformation)
            return float(meter.GetPeakValue())
        except Exception:  # noqa: BLE001 - сессия могла закрыться
            return 0.0

    def poll_activity(self) -> dict[str, AppInfo]:
        """Обновить known_apps и last_audio_time по реальному звуку.

        Активной считается сессия в состоянии ``AudioSessionStateActive``
        (State == 1) с пиковым уровнем выше ``peak_threshold`` (0.0005).
        """
        self._refresh_sessions(force=True)
        known: dict[str, AppInfo] = {}
        now = time.time()
        for session in self._sessions:
            try:
                if not self._session_alive(session):
                    continue
                info = self._session_info(session)
                if info is None:
                    continue
                known.setdefault(info.key, info)
                if int(session.State) != SESSION_ACTIVE:
                    continue
                if self._session_peak(session) > self.peak_threshold:
                    self.last_audio_time[info.key] = now
            except Exception:  # noqa: BLE001 - одна сессия не должна ломать опрос
                continue

        self.known_apps = known
        self._last_poll_at = time.monotonic()

        # Не держим в памяти вечные записи о давно закрытых приложениях.
        cutoff = now - 3600.0
        for key, stamp in list(self.last_audio_time.items()):
            if stamp < cutoff and key not in known:
                del self.last_audio_time[key]
        return known

    def list_apps(self) -> list[AppInfo]:
        if not self.known_apps:
            self.poll_activity()
        return sorted(self.known_apps.values(), key=lambda a: a.display)

    def find_app(self, query: str) -> Optional[AppInfo]:
        text = str(query or "").strip()
        if not text:
            return None

        def lookup() -> Optional[AppInfo]:
            if text in self.known_apps:
                return self.known_apps[text]
            wanted = _normalise_app(text)
            for info in self.known_apps.values():
                if (
                    _normalise_app(info.process) == wanted
                    or info.display.lower() == text.lower()
                    or (info.exe and os.path.normcase(info.exe) == os.path.normcase(text))
                ):
                    return info
            return None

        found = lookup()
        if found is not None:
            return found
        # Приложение могло только что запуститься: один внеплановый опрос,
        # но не чаще раза в секунду.
        if time.monotonic() - self._last_poll_at >= 1.0:
            self.poll_activity()
            return lookup()
        return None

    def _matching_sessions(self, key: str) -> list[Any]:
        wanted = str(key or "")
        if not wanted:
            return []

        def collect() -> list[Any]:
            result = []
            for session in self._sessions:
                if not self._session_alive(session):
                    continue
                info = self._session_info(session)
                if info is not None and info.key == wanted:
                    result.append(session)
            return result

        self._refresh_sessions()
        sessions = collect()
        if not sessions:
            self._refresh_sessions(force=True)
            sessions = collect()
        return sessions

    def has_app(self, key: str) -> bool:
        if not key:
            return False
        return bool(self._matching_sessions(key))

    def app_volume(self, key: str) -> Optional[float]:
        values = []
        for session in self._matching_sessions(key):
            value = self._session_volume(session)
            if value is not None:
                values.append(value)
        if not values:
            return None
        return sum(values) / len(values)

    def set_app_volume(self, key: str, value: float) -> int:
        """Громкость ВСЕХ сессий приложения (например, всех вкладок chrome)."""
        value = max(0.0, min(1.0, float(value)))
        changed = 0
        for session in self._matching_sessions(key):
            try:
                session.SimpleAudioVolume.SetMasterVolume(value, None)
                changed += 1
            except Exception as exc:  # noqa: BLE001
                LOG.debug("Сессия %s: %s", key, exc)
                continue
        return changed

    # ------------------------------------------------------------- interface --
    def get_target_volume(self, target: AudioTarget) -> Optional[float]:
        if target.kind == "master":
            return self.master_volume()
        return self.app_volume(target.app)

    def set_target_volume(self, target: AudioTarget, value: float) -> bool:
        if target.kind == "master":
            self.set_master_volume(value)
            return True
        return self.set_app_volume(target.app, value) > 0

    def close(self) -> None:
        if self._com_owned:
            try:
                self._comtypes.CoUninitialize()
            except Exception:  # noqa: BLE001
                pass
        self._com_owned = False
        self._com_ready = False


class DryRunMic:
    def __init__(self) -> None:
        self.muted = False

    def ensure_com(self) -> None:
        return None

    def reset_cache(self) -> None:
        return None

    def get_muted(self) -> Optional[bool]:
        return self.muted

    def set_muted(self, muted: bool) -> bool:
        self.muted = bool(muted)
        return True

    def close(self) -> None:
        pass


class WindowsMic:
    """Микрофон по умолчанию (eCapture) через IAudioEndpointVolume.

    Устройство ищется лениво: если микрофон появится позже (USB-гарнитура),
    следующий вызов get_muted()/set_muted() подключит его без перезапуска.
    """

    def __init__(self) -> None:
        if sys.platform != "win32":
            raise RuntimeError("Микрофон доступен только в Windows")

        import comtypes
        from comtypes import CLSCTX_ALL, POINTER, cast
        from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume

        self._comtypes = comtypes
        self._CLSCTX_ALL = CLSCTX_ALL
        self._POINTER = POINTER
        self._cast = cast
        self._AudioUtilities = AudioUtilities
        self._IAudioEndpointVolume = IAudioEndpointVolume

        self._com_ready = False
        self._com_owned = False
        self.ensure_com()

        self._endpoint = None

    def ensure_com(self) -> None:
        if self._com_ready:
            return
        try:
            self._comtypes.CoInitialize()
            self._com_owned = True
        except OSError:
            self._com_owned = False
        except Exception as exc:  # noqa: BLE001
            LOG.warning("CoInitialize (mic): %s", exc)
            self._com_owned = False
            return
        self._com_ready = True

    def reset_cache(self) -> None:
        """Заново найти микрофон по умолчанию после переподключения."""
        self._endpoint = None

    def _resolve_endpoint(self):
        if self._endpoint is not None:
            return self._endpoint
        if not hasattr(self._AudioUtilities, "GetMicrophone"):
            raise RuntimeError("pycaw не поддерживает GetMicrophone")

        device = self._AudioUtilities.GetMicrophone()
        if device is None:
            raise RuntimeError("Микрофон по умолчанию не найден")
        if hasattr(device, "EndpointVolume"):
            endpoint = device.EndpointVolume
        elif hasattr(device, "Activate"):
            iface = device.Activate(
                self._IAudioEndpointVolume._iid_, self._CLSCTX_ALL, None
            )
            endpoint = self._cast(iface, self._POINTER(self._IAudioEndpointVolume))
        else:
            endpoint = device
        self._endpoint = endpoint
        return endpoint

    def get_muted(self) -> Optional[bool]:
        try:
            return bool(self._resolve_endpoint().GetMute())
        except Exception as exc:  # noqa: BLE001
            LOG.debug("Микрофон: %s", exc)
            self._endpoint = None
            return None

    def set_muted(self, muted: bool) -> bool:
        try:
            self._resolve_endpoint().SetMute(1 if muted else 0, None)
            return True
        except Exception as exc:  # noqa: BLE001
            LOG.warning("Не удалось переключить микрофон: %s", exc)
            self._endpoint = None
            return False

    def close(self) -> None:
        if self._com_owned:
            try:
                self._comtypes.CoUninitialize()
            except Exception:  # noqa: BLE001
                pass
        self._com_owned = False
        self._com_ready = False


# ============================================================================
#  Макросы
# ============================================================================
class MacroEngine:
    """Выполнение действий из активного пресета."""

    def __init__(self, dry_run: bool = False,
                 mic_toggle: Optional[Callable[[], None]] = None) -> None:
        self.dry_run = dry_run
        self.mic_toggle = mic_toggle
        self._keyboard = None
        self._user32 = None

        if not dry_run:
            try:
                import keyboard
                self._keyboard = keyboard
            except Exception as exc:  # noqa: BLE001
                LOG.error("Библиотека keyboard недоступна: %s", exc)
            if sys.platform == "win32":
                self._user32 = ctypes.WinDLL("user32", use_last_error=True)

    def execute(self, action: Any, context: str = "") -> None:
        if not isinstance(action, dict):
            return
        kind = action.get("type", "none")
        if kind == "none":
            return

        label = f"{context}: {kind}" if context else kind
        if self.dry_run:
            LOG.info("[dry-run] %s %s", label, action)
            return

        try:
            if kind == "hotkey":
                keys = normalize_hotkey(str(action.get("keys", "")))
                if keys and self._keyboard:
                    self._keyboard.send(keys)
                    LOG.info("Горячие клавиши: %s", keys)
            elif kind == "media":
                media = str(action.get("action", ""))
                key = MEDIA_KEYS.get(media)
                if key and self._keyboard:
                    self._keyboard.send(key)
                    LOG.info("Медиа: %s", media)
            elif kind == "f_key":
                key = str(action.get("key", "")).upper()
                vk = F_KEY_VK.get(key)
                if vk is None:
                    LOG.warning("Неизвестная F-клавиша: %s", key)
                else:
                    self._send_f_key(vk)
                    LOG.info("Виртуальная клавиша: %s (VK 0x%02X)", key, vk)
            elif kind == "app":
                self._launch(action)
            elif kind == "app_select":
                LOG.debug("APP SELECT обрабатывается контроллером")
            else:
                LOG.warning("Неизвестное действие: %s", kind)
        except Exception as exc:  # noqa: BLE001 - макрос не должен ронять клиент
            LOG.error("Ошибка макроса %s: %s", label, exc)

    def _send_f_key(self, vk: int) -> None:
        """F13..F24 через WinAPI keybd_event (VK 0x7C..0x87)."""
        if not self._user32:
            return
        keyeventf_keyup = 0x0002
        self._user32.keybd_event(vk, 0, 0, 0)
        time.sleep(0.012)
        self._user32.keybd_event(vk, 0, keyeventf_keyup, 0)

    def _launch(self, action: dict[str, Any]) -> None:
        program = os.path.expandvars(os.path.expanduser(str(action.get("path", "")).strip()))
        if not program:
            LOG.warning("Действие app: не указан путь")
            return

        if program.lower().startswith(("http://", "https://")):
            webbrowser.open(program)
            LOG.info("Открыт URL: %s", program)
            return

        args = action.get("args", [])
        if isinstance(args, str):
            args = [args]
        if not isinstance(args, list):
            args = [str(args)]

        suffix = Path(program).suffix.lower()
        if suffix in {".bat", ".cmd", ".lnk", ".url"}:
            os.startfile(program)  # type: ignore[attr-defined]
            LOG.info("Запуск через ShellExecute: %s", program)
            return

        creationflags = 0
        if sys.platform == "win32":
            creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        cwd = None
        if os.path.dirname(program):
            candidate = os.path.dirname(os.path.abspath(program))
            if os.path.isdir(candidate):
                cwd = candidate
        subprocess.Popen(
            [program, *[str(a) for a in args]],
            cwd=cwd,
            creationflags=creationflags,
            close_fds=True,
        )
        LOG.info("Запуск: %s %s", program, args)


# ============================================================================
#  Serial worker
# ============================================================================
class SerialWorker(threading.Thread):
    """Единственный владелец COM-порта: поиск, handshake, чтение, запись.

    Супервизор работает вечно: при выдёргивании кабеля, перезагрузке ESP32 или
    любой ошибке ввода-вывода порт закрывается и цикл поиска повторяется
    каждую секунду.  После успешного открытия выдерживается 1.5 с загрузки
    контроллера, входной буфер очищается и сразу отправляется текущее
    состояние MODE/APP/VOL/MIC.
    """

    RETRY_SECONDS = 1.0
    BOOT_WAIT_S = 1.5
    PROBE_BOOT_WAIT_S = 0.2

    def __init__(self, cfg: dict[str, Any], events: "queue.Queue[tuple]",
                 stop_event: threading.Event, port_override: Optional[str] = None,
                 verbose: bool = False,
                 snapshot_provider: Optional[Callable[[], list[str]]] = None) -> None:
        super().__init__(name="esp32-serial", daemon=True)
        self.cfg = cfg
        self.events = events
        self.stop_event = stop_event
        self.port_override = port_override
        self.verbose = verbose
        self.snapshot_provider = snapshot_provider

        serial_cfg = cfg.get("serial", {})
        self.baud = int(serial_cfg.get("baud", 115200))
        # ТЗ требует повтор каждые 1.0 с; конфиг может только увеличить паузу.
        self.reconnect_s = max(self.RETRY_SECONDS,
                               float(serial_cfg.get("reconnect_seconds", 1.0)))
        self.handshake_s = float(serial_cfg.get("handshake_timeout_seconds", 3.0))
        # ТЗ: ПК отправляет PING каждые 2 с; ESP32 сбрасывает "USB" в "--"
        # после 5 с тишины, поэтому 2 с даёт двукратный запас.
        self.heartbeat_s = float(serial_cfg.get("heartbeat_seconds", 2.0))
        self.probe_all = bool(serial_cfg.get("probe_all_ports", True))
        self.link_timeout_s = max(6.0, self.heartbeat_s * 4.0)

        self._outq: "queue.Queue[str]" = queue.Queue(maxsize=200)
        self._serial: Any = None
        self._connected = threading.Event()
        self._last_port: Optional[str] = None
        self._last_error = ""
        self._upload_lock = threading.Lock()
        self._upload_job: Optional[dict[str, Any]] = None

    @property
    def connected(self) -> bool:
        return self._connected.is_set()

    def send(self, line: str) -> None:
        if not line or not self._connected.is_set():
            return
        try:
            self._outq.put_nowait(line.rstrip("\r\n"))
        except queue.Full:
            try:
                self._outq.get_nowait()
            except queue.Empty:
                pass
            try:
                self._outq.put_nowait(line.rstrip("\r\n"))
            except queue.Full:
                pass

    def stop(self) -> None:
        self.stop_event.set()

    # --------------------------------------------------------- upload queue --
    def offer_upload(self, job: dict[str, Any]) -> bool:
        """Передать видео на загрузку потоку-владельцу COM-порта."""
        if not self._connected.is_set():
            return False
        with self._upload_lock:
            if self._upload_job is not None:
                return False
            self._upload_job = dict(job)
        return True

    def _take_upload_job(self) -> Optional[dict[str, Any]]:
        with self._upload_lock:
            job = self._upload_job
            self._upload_job = None
            return job

    def _discard_upload_job(self) -> Optional[dict[str, Any]]:
        with self._upload_lock:
            job = self._upload_job
            self._upload_job = None
            return job

    def _emit_upload(self, job: dict[str, Any], state: str, progress: float,
                     message: str, sent: Optional[int] = None,
                     extra: Optional[dict[str, Any]] = None) -> None:
        total = int(job.get("size", 0) or 0)
        data: dict[str, Any] = {
            "version": 1,
            "token": str(job.get("token", "")),
            "state": state,
            "progress": max(0.0, min(1.0, float(progress))),
            "bytes": int(sent if sent is not None else 0),
            "total": total,
            "message": message,
            "source": str(job.get("source") or Path(str(job.get("path", ""))).name),
            "updated": time.time(),
        }
        if extra:
            data.update(extra)
        try:
            self.events.put(("upload_status", data), timeout=1.0)
        except queue.Full:
            LOG.warning("Очередь событий переполнена: статус загрузки потерян")

    # ------------------------------------------------------------------ run --
    def run(self) -> None:
        if serial is None:
            LOG.error("pyserial не установлен. Выполните: pip install -r requirements.txt")
            return

        override = self.port_override or self.cfg.get("serial", {}).get("port", "auto")
        fixed_port = str(override) if str(override).lower() != "auto" else None

        while not self.stop_event.is_set():
            opened: Optional[tuple[Any, list[str]]] = None
            port: Optional[str] = None

            try:
                if fixed_port:
                    port = fixed_port
                    opened = self._open_and_handshake(port, primary=True)
                else:
                    found = self._scan_and_open()
                    if found is not None:
                        port, opened = found
            except Exception as exc:  # noqa: BLE001 - супервизор не должен падать
                LOG.warning("Ошибка поиска COM-порта: %s", exc)
                opened = None

            if opened is None or port is None:
                self._wait(self.reconnect_s)
                continue

            ser, preamble = opened
            self._serial = ser
            self._connected.set()
            self._last_port = port
            LOG.info("Подключено: %s @ %d", port, self.baud)
            self.events.put(("connected", port))
            for line in preamble:
                self.events.put(("line", line))

            try:
                self._read_loop(ser)
            except (serial.SerialException, OSError) as exc:  # type: ignore[union-attr]
                if not self.stop_event.is_set():
                    LOG.warning("Связь потеряна (%s): %s", port, exc)
            except RuntimeError as exc:
                if not self.stop_event.is_set():
                    LOG.warning("Связь потеряна (%s): %s", port, exc)
            except Exception as exc:  # noqa: BLE001 - любая ошибка = переподключение
                if not self.stop_event.is_set():
                    LOG.warning("Связь потеряна (%s): %s", port, exc)
            finally:
                self._connected.clear()
                pending_job = self._discard_upload_job()
                if pending_job is not None:
                    self._emit_upload(
                        pending_job, "error", 0.0,
                        "Связь потеряна до начала загрузки видео",
                    )
                try:
                    ser.close()
                except Exception:  # noqa: BLE001
                    pass
                self._serial = None
                self._drain_output()
                self.events.put(("disconnected", port))
                LOG.info("Порт %s закрыт; повтор подключения", port)
                self._wait(self.reconnect_s)

    def _wait(self, seconds: float) -> None:
        self.stop_event.wait(max(0.05, seconds))

    # ----------------------------------------------------------- port scan --
    def _candidate_ports(self) -> list[str]:
        assert list_ports is not None
        try:
            ports = list(list_ports.comports())
        except Exception as exc:  # noqa: BLE001 - драйвер/реестр может сбоить
            LOG.warning("Не удалось перечислить COM-порты: %s", exc)
            return []
        primary: list[str] = []
        secondary: list[str] = []

        for p in ports:
            desc = f"{p.description or ''} {p.hwid or ''}".lower()
            if "bluetooth" in desc or "bth" in desc:
                continue
            if p.vid in (CP210X_VID, CH340_VID, ESP32_NATIVE_VID):
                primary.append(p.device)
            else:
                secondary.append(p.device)

        # Ранее работавший порт проверяем первым.
        if self._last_port:
            if self._last_port in primary:
                primary.remove(self._last_port)
            if self._last_port in secondary:
                secondary.remove(self._last_port)
            primary.insert(0, self._last_port)

        result = primary
        if self.probe_all:
            result = primary + secondary
        return result

    def _scan_and_open(self) -> Optional[tuple[str, tuple[Any, list[str]]]]:
        candidates = self._candidate_ports()
        if not candidates:
            if self._last_error != "no-ports":
                LOG.info("COM-порты ESP32 не найдены, жду подключения...")
                self._last_error = "no-ports"
            return None

        self._last_error = ""
        for port in candidates:
            if self.stop_event.is_set():
                return None
            primary = self._is_primary(port)
            LOG.debug("Проверка порта %s%s", port, "" if primary else " (probe)")
            opened = self._open_and_handshake(port, primary=primary)
            if opened:
                self._last_port = port
                LOG.info("Найден контроллер: %s", port)
                return port, opened

        if self._last_error != "no-answer":
            LOG.info("Ни один порт не ответил на handshake; повтор через %.1f с",
                     self.reconnect_s)
            self._last_error = "no-answer"
        return None

    @staticmethod
    def _is_primary(port: str) -> bool:
        assert list_ports is not None
        try:
            ports = list(list_ports.comports())
        except Exception:  # noqa: BLE001
            return False
        for p in ports:
            if p.device == port:
                if p.vid in (CP210X_VID, CH340_VID, ESP32_NATIVE_VID):
                    return True
        return False

    # ----------------------------------------------------------- handshake --
    def _open_and_handshake(self, port: str, primary: bool = True) -> Optional[tuple[Any, list[str]]]:
        """Open the port, wait for boot, reset the RX buffer and identify the ESP32.

        DTR/RTS are forced inactive immediately after open so the ESP32 is not
        held in reset or in the bootloader.  The 1.5 s wait covers a board that
        was reset by the DTR pulse when the port was opened.
        """
        assert serial is not None
        timeout = self.handshake_s if primary else 1.5
        boot_wait = self.BOOT_WAIT_S if primary else self.PROBE_BOOT_WAIT_S
        ser = None
        try:
            ser = serial.Serial(
                port=port,
                baudrate=self.baud,
                timeout=0.10,
                write_timeout=0.50,
                dsrdtr=False,
                rtscts=False,
            )
            try:
                ser.dtr = False
                ser.rts = False
            except Exception:  # noqa: BLE001 - некоторые адаптеры не умеют
                pass

            # Даём ESP32 завершить загрузку (или перезагрузку от DTR).
            if self.stop_event.wait(boot_wait):
                raise RuntimeError("остановлено")

            try:
                ser.reset_input_buffer()
            except Exception:  # noqa: BLE001
                pass

            deadline = time.monotonic() + timeout
            next_ping = 0.0
            preamble: list[str] = []

            while time.monotonic() < deadline and not self.stop_event.is_set():
                now = time.monotonic()
                if now >= next_ping:
                    ser.write((PING_LINE + "\n").encode("ascii"))
                    try:
                        ser.flush()
                    except Exception:  # noqa: BLE001
                        pass
                    next_ping = now + 0.35

                raw = ser.readline()
                if not raw:
                    continue
                text = raw.decode("ascii", "replace").strip()
                if not text:
                    continue

                if _is_handshake_reply(text):
                    preamble.append(text)
                    # Забираем MODE/POWER, которые прошивка отправляет сразу
                    # после PONG/READY.
                    drain_until = time.monotonic() + 0.20
                    while time.monotonic() < drain_until:
                        extra = ser.readline()
                        if not extra:
                            continue
                        extra_text = extra.decode("ascii", "replace").strip()
                        if extra_text:
                            preamble.append(extra_text)
                    # Немедленная синхронизация состояния пульта.
                    LOG.info("Handshake с ESP32 на %s: %s", port, text)
                    self._send_snapshot(ser)
                    return ser, preamble

                if self.verbose:
                    LOG.debug("%s: %r", port, text)
        except Exception as exc:  # noqa: BLE001 - порт занят/не наш
            LOG.debug("%s: %s", port, exc)
            if ser is not None:
                try:
                    ser.close()
                except Exception:  # noqa: BLE001
                    pass
            return None

        if ser is not None:
            try:
                ser.close()
            except Exception:  # noqa: BLE001
                pass
        return None

    def _snapshot_lines(self) -> list[str]:
        if self.snapshot_provider is None:
            return []
        try:
            raw = self.snapshot_provider()
        except Exception as exc:  # noqa: BLE001
            LOG.warning("Не удалось получить состояние для ESP32: %s", exc)
            return []
        lines: list[str] = []
        for item in raw:
            text = str(item).strip()
            if text and ":" in text:
                lines.append(text)
        return lines[:8]

    def _send_snapshot(self, ser: Any) -> None:
        lines = self._snapshot_lines()
        for line in lines:
            ser.write((line + "\n").encode("ascii", "ignore"))
        try:
            ser.flush()
        except Exception:  # noqa: BLE001
            pass
        if lines:
            LOG.debug("Начальное состояние -> ESP32: %s", ", ".join(lines))

    # ------------------------------------------------------- video upload --
    def _upload_wait_reply(self, ser: Any, timeout: float) -> Optional[str]:
        """Прочитать ответ протокола загрузки, попутно отдавая обычные строки."""
        deadline = time.monotonic() + timeout
        prefixes = (
            "IDLE_READY:", "IDLE_GO:", "IDLE_ACK:", "IDLE_NACK:",
            "IDLE_ERR:", "IDLE_OK:",
        )
        while not self.stop_event.is_set() and time.monotonic() < deadline:
            raw = ser.readline()
            if not raw:
                continue
            text = raw.decode("ascii", "replace").strip()
            if not text:
                continue
            if text.startswith(prefixes):
                return text
            # BTN/FADER/MODE/IDLE_INFO и прочие строки не теряем.
            self.events.put(("line", text))
        return None

    def _do_upload(self, ser: Any, job: dict[str, Any]) -> None:
        """Передать MJPEG в /idle.mjpeg, подтверждая каждый пакет.

        Обычный PING не отправляется, пока идёт передача; строки,
        поставленные в _outq во время загрузки, уйдут после её завершения.
        """
        total = int(job.get("size") or 0)
        crc = int(job.get("crc32") or 0) & 0xFFFFFFFF
        fps = int(job.get("fps") or 0)
        path = Path(str(job.get("path") or ""))
        offset = 0
        LOG.info(
            "Загрузка видео-заставки: %s (%d байт, CRC32 %08X)",
            job.get("source") or path.name, total, crc,
        )
        self._emit_upload(
            job, "uploading", 0.0, "Подготовка пульта к приёму видео…", sent=0
        )
        try:
            handle = path.open("rb")
        except OSError as exc:
            self._emit_upload(
                job, "error", 0.0,
                f"Не удалось открыть подготовленный файл: {exc}", sent=0,
            )
            return

        def fail(message: str) -> None:
            self._emit_upload(
                job, "error", (offset / total) if total else 0.0,
                message, sent=offset,
            )
            try:
                self._write_raw(ser, "IDLE_ABORT")
            except Exception:  # noqa: BLE001
                pass
            LOG.error("Загрузка видео: %s", message)

        with handle:
            try:
                # Частота кадров — часть формата загруженного клипа. Прошивка
                # сохранит её в маркере рядом с /idle.mjpeg.
                self._write_raw(ser, f"IDLE_BEGIN:{total},{crc},{fps}")
                reply = self._upload_wait_reply(ser, UPLOAD_BEGIN_TIMEOUT_S)
                if self.stop_event.is_set():
                    fail("Загрузка отменена")
                    return
                if reply is None:
                    fail("Пульт не ответил на начало загрузки")
                    return
                if reply.startswith("IDLE_ERR:"):
                    fail(f"Пульт отклонил загрузку: {reply.split(':', 1)[1]}")
                    return
                if not reply.startswith("IDLE_READY:"):
                    fail(f"Неожиданный ответ пульта: {reply}")
                    return

                last_emit = 0.0
                while offset < total:
                    if self.stop_event.is_set():
                        fail("Загрузка отменена")
                        return
                    handle.seek(offset)
                    chunk = handle.read(min(UPLOAD_CHUNK_BYTES, total - offset))
                    if not chunk:
                        fail("Подготовленный MJPEG-файл неожиданно закончился")
                        return
                    chunk_len = len(chunk)
                    ack_next: Optional[int] = None
                    for _attempt in range(5):
                        if self.stop_event.is_set():
                            fail("Загрузка отменена")
                            return
                        self._write_raw(ser, f"IDLE_DATA:{offset},{chunk_len}")
                        reply = self._upload_wait_reply(ser, UPLOAD_GO_TIMEOUT_S)
                        if self.stop_event.is_set():
                            fail("Загрузка отменена")
                            return
                        if reply is None:
                            continue
                        if reply.startswith("IDLE_ERR:"):
                            fail(f"Пульт отклонил пакет: {reply.split(':', 1)[1]}")
                            return
                        if reply.startswith(("IDLE_ACK:", "IDLE_NACK:")):
                            try:
                                ack_next = int(reply.split(":", 1)[1].strip())
                            except ValueError:
                                fail(f"Некорректный ответ пульта: {reply}")
                                return
                            break
                        if not reply.startswith("IDLE_GO:"):
                            fail(f"Неожиданный ответ пульта: {reply}")
                            return
                        try:
                            go_len = int(reply.split(":", 1)[1].strip())
                        except ValueError:
                            fail(f"Некорректный ответ пульта: {reply}")
                            return
                        if go_len != chunk_len:
                            fail(f"Пульт ожидает {go_len} байт вместо {chunk_len}")
                            return
                        ser.write(chunk)
                        ser.flush()
                        reply = self._upload_wait_reply(ser, UPLOAD_ACK_TIMEOUT_S)
                        if self.stop_event.is_set():
                            fail("Загрузка отменена")
                            return
                        if reply is None:
                            # ACK потерян. Повторяем заголовок: если прошивка
                            # уже приняла пакет, она вернёт актуальный IDLE_ACK.
                            continue
                        if reply.startswith("IDLE_ERR:"):
                            fail(f"Пульт прервал приём: {reply.split(':', 1)[1]}")
                            return
                        if reply.startswith(("IDLE_ACK:", "IDLE_NACK:")):
                            try:
                                ack_next = int(reply.split(":", 1)[1].strip())
                            except ValueError:
                                fail(f"Некорректный ответ пульта: {reply}")
                                return
                            break
                        fail(f"Неожиданный ответ пульта: {reply}")
                        return

                    if ack_next is None:
                        fail("Пульт не подтвердил пакет данных")
                        return
                    if ack_next < 0 or ack_next > total or ack_next > offset + chunk_len:
                        fail(f"Некорректное подтверждение смещения: {ack_next}")
                        return
                    if ack_next == offset:
                        # Пакет не принят: повторяем его с тем же смещением.
                        continue
                    offset = ack_next
                    now = time.monotonic()
                    if now - last_emit >= 0.20 or offset >= total:
                        last_emit = now
                        self._emit_upload(
                            job, "uploading", offset / total,
                            f"Передача видео… {offset} / {total} байт",
                            sent=offset,
                        )

                self._emit_upload(
                    job, "uploading", 0.99,
                    "Проверка CRC и сохранение видео…", sent=offset,
                )
                final_ok = False
                for _attempt in range(3):
                    if self.stop_event.is_set():
                        fail("Загрузка отменена")
                        return
                    self._write_raw(ser, f"IDLE_END:{total},{crc}")
                    reply = self._upload_wait_reply(ser, UPLOAD_END_TIMEOUT_S)
                    if self.stop_event.is_set():
                        fail("Загрузка отменена")
                        return
                    if reply is None:
                        continue
                    if reply.startswith("IDLE_OK:"):
                        try:
                            ok_size = int(reply.split(":", 1)[1].strip())
                        except ValueError:
                            ok_size = -1
                        if ok_size == total:
                            final_ok = True
                            break
                        fail(f"Пульт сохранил неполный файл: {ok_size} из {total}")
                        return
                    if reply.startswith("IDLE_ERR:"):
                        fail(f"Пульт не сохранил видео: {reply.split(':', 1)[1]}")
                        return
                    fail(f"Неожиданный ответ пульта: {reply}")
                    return

                if not final_ok:
                    fail("Пульт не подтвердил сохранение видео")
                    return
                self._emit_upload(
                    job, "done", 1.0, "Заставка загружена в пульт",
                    sent=total,
                    extra={
                        "frames": job.get("frames"),
                        "fps": job.get("fps"),
                        "quality": job.get("quality"),
                    },
                )
                LOG.info(
                    "Видео-заставка загружена в пульт: %d байт, %s кадров",
                    total, job.get("frames"),
                )
            except Exception as exc:  # noqa: BLE001
                self._emit_upload(
                    job, "error", (offset / total) if total else 0.0,
                    f"Ошибка связи во время загрузки: {exc}", sent=offset,
                )
                LOG.warning("Ошибка связи во время загрузки видео: %s", exc)
                raise RuntimeError(f"ошибка загрузки видео: {exc}") from exc

    # ------------------------------------------------------------- read loop --
    def _read_loop(self, ser: Any) -> None:
        next_ping = 0.0
        last_rx = time.monotonic()
        while not self.stop_event.is_set():
            job = self._take_upload_job()
            if job is not None:
                try:
                    self._do_upload(ser, job)
                except RuntimeError as exc:
                    LOG.warning("Загрузка видео прервана: %s", exc)
                    raise
                # Сразу возвращаем пульсу обычный ритм PING после загрузки.
                last_rx = time.monotonic()
                next_ping = 0.0
                continue

            now = time.monotonic()

            if now >= next_ping:
                self._write_raw(ser, PING_LINE)
                next_ping = now + self.heartbeat_s

            self._flush_output(ser)

            raw = ser.readline()
            if raw:
                last_rx = time.monotonic()
                text = raw.decode("ascii", "replace").strip()
                if text:
                    self.events.put(("line", text))

            if time.monotonic() - last_rx > self.link_timeout_s:
                raise RuntimeError("нет ответа от контроллера")

    @staticmethod
    def _write_raw(ser: Any, line: str) -> None:
        try:
            ser.write((line.rstrip("\r\n") + "\n").encode("ascii", "ignore"))
            ser.flush()
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(f"ошибка записи: {exc}") from exc

    def _flush_output(self, ser: Any) -> None:
        for _ in range(32):
            try:
                line = self._outq.get_nowait()
            except queue.Empty:
                return
            self._write_raw(ser, line)

    def _drain_output(self) -> None:
        while True:
            try:
                self._outq.get_nowait()
            except queue.Empty:
                return


# ============================================================================
#  Controller
# ============================================================================
class Controller:
    def __init__(self, config: dict[str, Any], preset: dict[str, Any],
                 preset_name: str = "Default", dry_run: bool = False,
                 port_override: Optional[str] = None, verbose: bool = False) -> None:
        self.config = config
        self.preset = preset
        self.preset_name = preset_name
        self.dry_run = dry_run
        self.verbose = verbose
        self.stop_event = threading.Event()
        self.events: "queue.Queue[tuple]" = queue.Queue(maxsize=2000)

        self.online = False
        self.port: Optional[str] = None
        self.mode = 1
        self.mode_known = False
        self.esp_sleeping = False
        self.power_known = False

        self.target: Optional[AudioTarget] = None
        self.selected_app_key: Optional[str] = None
        self.selected_app_label: Optional[str] = None
        self.app_list: list[AppInfo] = []

        self.last_sent_vol: Optional[int] = None
        self.cached_vol: Optional[int] = None
        self.cached_app: Optional[str] = "SYSTEM MASTER"
        self.cached_mic: Optional[bool] = None

        self.suppress_until = 0.0
        self.last_fader_log = 0.0
        self.sync_due = 0.0
        self.next_target_check = 0.0
        self.last_mic_sent: Optional[bool] = None
        self.last_climate: Optional[tuple[int, float, float]] = None
        self.last_climate_log = 0.0
        self.last_status_log = 0.0
        self._mic_retry_at = 0.0

        self._no_apps_sent = False
        self._last_activity_poll = 0.0
        self._last_config_check = 0.0
        self._last_status_write = 0.0
        self._config_sig = config_signature()
        self.idle_info: Optional[dict[str, Any]] = None
        self.uploading = False
        self._upload_token: Optional[str] = None
        self._last_upload_check = 0.0

        # Обучение расположения кнопок: GUI читает эти поля из
        # runtime_status.json и связывает физическое нажатие с позицией 1..9.
        self.button_seq = 0
        self.last_button: Optional[int] = None
        self.last_button_at = 0.0

        peak = float(config.get("ui", {}).get("peak_threshold", 0.0005))
        self.audio: Any = DryRunAudio() if dry_run else WindowsAudio(peak_threshold=peak)
        try:
            self.mic: Any = DryRunMic() if dry_run else WindowsMic()
        except Exception as exc:  # noqa: BLE001
            LOG.warning("Микрофон недоступен: %s", exc)
            self.mic = None

        self.macros = MacroEngine(dry_run=dry_run, mic_toggle=self.toggle_mic)
        self.worker = SerialWorker(
            config, self.events, self.stop_event,
            port_override=port_override, verbose=verbose,
            snapshot_provider=self._state_snapshot,
        )

        self.status_period = float(config.get("ui", {}).get("status_log_seconds", 30.0))

    # ------------------------------------------------------------------ send --
    def send(self, line: str) -> None:
        if self.online:
            self.worker.send(line)

    # ------------------------------------------------------------------- run --
    def run(self) -> None:
        LOG.info("Клиент запущен%s", " (dry-run)" if self.dry_run else "")
        # COM инициализируется в этом (главном) потоке до старта супервизора;
        # ensure_com() повторно вызывается после каждого переподключения USB.
        try:
            self.audio.ensure_com()
        except Exception as exc:  # noqa: BLE001
            LOG.warning("CoInitialize (audio): %s", exc)
        if self.mic is not None:
            try:
                self.mic.ensure_com()
            except Exception as exc:  # noqa: BLE001
                LOG.warning("CoInitialize (mic): %s", exc)
        self._prime_cached_state()
        self._write_status(force=True)

        self.worker.start()
        last_poll = 0.0
        last_mic_poll = 0.0

        try:
            while not self.stop_event.is_set():
                handled = 0
                while handled < 100:
                    try:
                        event = self.events.get_nowait()
                    except queue.Empty:
                        break
                    self._handle_event(event)
                    handled += 1
                if handled == 0:
                    try:
                        event = self.events.get(timeout=0.02)
                        self._handle_event(event)
                    except queue.Empty:
                        pass

                now = time.monotonic()
                if now - self._last_upload_check >= 0.25:
                    self._last_upload_check = now
                    self._poll_upload_request()
                # На время передачи видео обычный опрос и синхронизация
                # приостановлены: COM-портом монопольно пользуется _do_upload.
                if not self.uploading:
                    if now - last_poll >= 0.10:
                        last_poll = now
                        self._poll_audio(now)
                    if now - last_mic_poll >= 0.50:
                        last_mic_poll = now
                        self._poll_mic()
                    if now - self._last_config_check >= 0.40:
                        self._last_config_check = now
                        self._poll_config(now)
                self._write_status()
                if self.status_period > 0 and now - self.last_status_log >= self.status_period:
                    self.last_status_log = now
                    self._log_status()
        finally:
            self.stop()

    def _prime_cached_state(self) -> None:
        """Заполнить MODE/APP/VOL/MIC ещё до первого подключения."""
        try:
            master = AudioTarget("master", label="SYSTEM MASTER")
            volume = self.audio.get_target_volume(master)
            if volume is not None:
                self.cached_vol = _volume_to_percent(volume)
        except Exception as exc:  # noqa: BLE001
            LOG.debug("Стартовая громкость недоступна: %s", exc)
        if self.mic is not None:
            try:
                muted = self.mic.get_muted()
                if muted is not None:
                    self.cached_mic = bool(muted)
            except Exception as exc:  # noqa: BLE001
                LOG.debug("Стартовое состояние микрофона недоступно: %s", exc)

    def _state_snapshot(self) -> list[str]:
        """Снимок состояния для немедленной отправки при подключении.

        Вызывается из потока SerialWorker, поэтому здесь нет ни одного COM-
        вызова: только заранее закэшированные значения.
        """
        lines = [f"MODE:{self.mode if self.mode in (1, 2, 3) else 1}"]

        label = self.target.label if self.target is not None else self.cached_app
        if label:
            lines.append(f"APP:{_sanitise_protocol_text(label, 31)}")

        if self.cached_vol is not None:
            lines.append(f"VOL:{int(self.cached_vol)}")
        if self.cached_mic is not None:
            lines.append(f"MIC:{1 if self.cached_mic else 0}")
        lines.append(screensaver_command(self.config))
        return lines

    def stop(self) -> None:
        if self.stop_event.is_set():
            return
        self.stop_event.set()
        try:
            self.worker.stop()
            self.worker.join(timeout=2.0)
        except Exception:  # noqa: BLE001
            pass
        try:
            self.audio.close()
        except Exception:  # noqa: BLE001
            pass
        try:
            if self.mic:
                self.mic.close()
        except Exception:  # noqa: BLE001
            pass
        try:
            self._write_status(force=True)
        except Exception:  # noqa: BLE001
            pass
        LOG.info("Клиент остановлен")

    # --------------------------------------------------------------- events --
    def _handle_event(self, event: tuple) -> None:
        kind = event[0]
        if kind == "connected":
            self._on_connected(str(event[1]))
        elif kind == "disconnected":
            self._on_disconnected(str(event[1]))
        elif kind == "line":
            self._on_line(str(event[1]))
        elif kind == "upload_status":
            if len(event) > 1 and isinstance(event[1], dict):
                self._on_upload_status(event[1])
        else:
            LOG.debug("Неизвестное событие: %r", event)

    def _on_connected(self, port: str) -> None:
        self.online = True
        self.port = port
        self.target = None
        self.mode_known = False
        self.esp_sleeping = False
        self.power_known = False
        self.last_sent_vol = None
        self.last_mic_sent = None
        self.suppress_until = 0.0
        self._no_apps_sent = False
        self.idle_info = None
        # Повторная инициализация COM после переподключения USB: адаптер мог
        # сменить устройство по умолчанию, а квартира COM — остаться прежней.
        try:
            self.audio.ensure_com()
            self.audio.reset_cache()
        except Exception as exc:  # noqa: BLE001
            LOG.warning("CoInitialize (audio): %s", exc)
        if self.mic is not None:
            try:
                self.mic.ensure_com()
                self.mic.reset_cache()
            except Exception as exc:  # noqa: BLE001
                LOG.warning("CoInitialize (mic): %s", exc)
        # Даём прошивке прислать MODE/POWER в ответ на handshake PING.  Если
        # MODE потеряется, через 0.6 с сработает безопасный fallback (MODE 1).
        self.sync_due = time.monotonic() + 0.60
        self.next_target_check = 0.0
        self.last_status_log = time.monotonic()
        LOG.info("Контроллер на связи (%s). Синхронизация...", port)
        self.send(PING_LINE)
        self.send(screensaver_command(self.config))
        self._write_status(force=True)

    def _on_disconnected(self, port: str) -> None:
        self.online = False
        self.port = None
        self.target = None
        self.mode_known = False
        self.esp_sleeping = False
        self.power_known = False
        self.last_sent_vol = None
        self.last_mic_sent = None
        self.idle_info = None
        if self.uploading:
            self.uploading = False
            self._upload_token = None
        LOG.warning("Контроллер отключён (%s); жду переподключения", port)
        self._write_status(force=True)

    def _on_line(self, line: str) -> None:
        if not line:
            return
        if line.startswith("PONG:") or line.startswith("READY:") or line in ("PONG", "READY"):
            return

        head, _, value = line.partition(":")
        head = head.upper().strip()

        try:
            if head == "FADER":
                self._on_fader(int(value))
            elif head == "BTN":
                self._on_button(int(value))
            elif head == "ENC":
                self._on_encoder(int(value))
            elif head == "ENC_SW":
                self._on_encoder_press()
            elif head == "MODE":
                self._on_mode(int(value))
            elif head == "POWER":
                self._on_power(int(value))
            elif head == "MIC_TOGGLE":
                self.toggle_mic()
            elif head == "CLIMATE":
                self._on_climate(value)
            elif head == "IDLE_INFO":
                self._on_idle_info(value)
            elif head == "IDLE_ERR":
                LOG.warning("Пульт сообщил об ошибке заставки: %s", value)
            elif head in ("IDLE_CFG", "IDLE_OK", "IDLE_ACK", "IDLE_GO",
                          "IDLE_READY", "IDLE_NACK"):
                if self.verbose:
                    LOG.debug("ESP32: %r", line)
            elif self.verbose:
                LOG.debug("Неизвестная строка от ESP32: %r", line)
        except (TypeError, ValueError):
            if self.verbose:
                LOG.debug("Некорректная строка от ESP32: %r", line)

    def _on_idle_info(self, value: str) -> None:
        parts = [part.strip() for part in value.split(",")]
        if len(parts) != 5:
            return
        try:
            enabled = int(parts[0]) != 0
            timeout_sec = int(parts[1])
            loop_sec = int(parts[2])
            has_video = int(parts[3]) != 0
            file_size = int(parts[4])
        except ValueError:
            return
        previous = self.idle_info
        info = {
            "enabled": enabled,
            "timeout_sec": timeout_sec,
            "loop_sec": loop_sec,
            "has_video": has_video,
            "file_size": file_size,
        }
        self.idle_info = info
        if previous != info or self.verbose:
            LOG.info(
                "Заставка пульта: %s, через %d с, цикл %d с, видео: %s (%d байт)",
                "вкл" if enabled else "выкл", timeout_sec, loop_sec,
                "загружено" if has_video else "нет — процедурная анимация",
                file_size,
            )

    # ---------------------------------------------------------------- audio --
    def _audio_mode_cfg(self, mode: int) -> dict[str, Any]:
        return self.config.get("audio", {}).get(f"mode{mode}", {})

    @staticmethod
    def _master_target() -> AudioTarget:
        return AudioTarget("master", label="SYSTEM MASTER")

    def _app_target(self, info: AppInfo) -> AudioTarget:
        return AudioTarget("app", info.key, info.display)

    def _recent_apps(self) -> list[AppInfo]:
        window = float(self.config.get("ui", {}).get("activity_window_seconds", 300.0))
        now = time.time()
        apps = [
            info
            for info in self.audio.known_apps.values()
            if now - self.audio.last_audio_time.get(info.key, 0.0) <= window
        ]
        return sorted(apps, key=lambda a: a.display)

    def _refresh_app_list(self) -> list[AppInfo]:
        active = self._recent_apps()
        if self.selected_app_key:
            info = self.audio.find_app(self.selected_app_key)
            if info is not None and all(a.key != info.key for a in active):
                # Текущий канал остаётся в списке, пока пользователь сам не
                # переключит его энкодером (требование ТЗ).
                active.append(info)
        self.app_list = active
        return active

    def _resolve_target(self) -> AudioTarget:
        if self.mode == 1:
            return self._master_target()

        if self.mode == 2:
            if self.selected_app_key:
                info = self.audio.find_app(self.selected_app_key)
                if info is not None:
                    return self._app_target(info)
            return self._master_target()

        # MODE 3: выбранный второстепенный канал из config.json.
        mode_cfg = self._audio_mode_cfg(3)
        if str(mode_cfg.get("target", "app")).lower() == "master":
            return self._master_target()
        configured = str(mode_cfg.get("app") or "").strip()
        if configured:
            info = self.audio.find_app(configured)
            if info is not None:
                return self._app_target(info)
        fallback = str(mode_cfg.get("fallback_app") or "").strip()
        if fallback:
            info = self.audio.find_app(fallback)
            if info is not None:
                return self._app_target(info)
        return self._master_target()

    def _apply_app(self, info: AppInfo, announce: bool = True) -> None:
        now = time.monotonic()
        self.selected_app_key = info.key
        self.selected_app_label = info.display
        self.target = self._app_target(info)
        self.cached_app = info.display
        self.last_sent_vol = None
        self.next_target_check = now + 1.0
        self._no_apps_sent = False

        if announce:
            self.send(f"APP:{_sanitise_protocol_text(info.display, 31)}")

        try:
            volume = self.audio.get_target_volume(self.target)
        except Exception as exc:  # noqa: BLE001
            LOG.warning("Не удалось прочитать громкость '%s': %s", info.display, exc)
            volume = None
        if volume is not None:
            q = _volume_to_percent(volume)
            self.send(f"VOL:{q}")
            self.last_sent_vol = q
            self.cached_vol = q

        active = self._recent_apps()
        index = next((i for i, app in enumerate(active) if app.key == info.key), -1)
        if index >= 0:
            LOG.info(
                "APP SELECT [%d/%d]: %s (%s)",
                index + 1,
                len(active),
                info.display,
                f"{_volume_to_percent(volume)}%" if volume is not None else "--",
            )
        else:
            LOG.info("APP SELECT: %s (%s)", info.display,
                     f"{_volume_to_percent(volume)}%" if volume is not None else "--")

    def _set_no_active_apps(self, clear_selection: bool = False) -> None:
        if clear_selection:
            self.selected_app_key = None
            self.selected_app_label = None
        # Иначе ключ выбранного канала сохраняется: если звук вернётся, клиент
        # снова покажет это приложение, пока пользователь не переключил его.
        self.selected_app_label = NO_ACTIVE_APPS_LABEL
        self.target = self._master_target()
        self.next_target_check = time.monotonic() + 1.0
        self.cached_app = NO_ACTIVE_APPS_LABEL
        if self._no_apps_sent:
            return
        self._no_apps_sent = True
        self.last_sent_vol = None
        self.send(f"APP:{NO_ACTIVE_APPS_LABEL}")
        try:
            volume = self.audio.get_target_volume(self.target)
        except Exception:  # noqa: BLE001
            volume = None
        if volume is not None:
            q = _volume_to_percent(volume)
            self.send(f"VOL:{q}")
            self.last_sent_vol = q
            self.cached_vol = q
        window = float(self.config.get("ui", {}).get("activity_window_seconds", 300.0))
        LOG.info(
            "APP SELECT: нет приложений со звуком за %.0f мин -> %s",
            window / 60.0,
            NO_ACTIVE_APPS_LABEL,
        )

    def _select_app(self, direction: int = 0, initial: bool = False) -> bool:
        """Выбрать приложение энкодером (по кругу) и синхронизировать фейдер.

        Список — только приложения, звучавшие последние 5 минут.  Текущий
        выбранный канал сохраняется, пока пользователь сам не повернёт
        энкодер; после переключения «тихие» приложения выпадают из списка.
        """
        active = self._recent_apps()
        selected_info = (
            self.audio.find_app(self.selected_app_key) if self.selected_app_key else None
        )

        if not active:
            # За последние 5 минут не было звука ни у кого — экран должен
            # показать NO ACTIVE APPS.  При первом входе в режим/синхронизации
            # запоминаем прежний выбор, чтобы вернуть его, когда звук появится.
            self._set_no_active_apps(clear_selection=not initial)
            return False

        if initial and selected_info is not None:
            # Не сбрасываем текущий канал при входе в MODE 2 / hot-reload.
            self._apply_app(selected_info, announce=True)
            return True

        keys = [info.key for info in active]
        if selected_info is not None and selected_info.key in keys:
            index = keys.index(selected_info.key)
            if direction == 0 and initial:
                self._apply_app(active[index], announce=True)
                return True
            index = (index + direction) % len(keys)
        elif direction < 0:
            index = len(active) - 1
        else:
            index = 0

        self._apply_app(active[index], announce=True)
        return True

    def _sync_target(self, now: float, force: bool = False) -> None:
        try:
            new_target = self._resolve_target()
        except Exception as exc:  # noqa: BLE001
            LOG.warning("Не удалось определить аудиоцель: %s", exc)
            return

        changed = self.target is None or new_target.key != self.target.key
        self.target = new_target
        self.cached_app = new_target.label

        if changed or force:
            self.send(f"APP:{_sanitise_protocol_text(new_target.label, 31)}")
            self.last_sent_vol = None
            LOG.info("Источник громкости: %s", new_target.label)

        try:
            volume = self.audio.get_target_volume(new_target)
        except Exception as exc:  # noqa: BLE001
            LOG.warning("Не удалось прочитать громкость '%s': %s", new_target.label, exc)
            return
        if volume is None:
            return
        q = _volume_to_percent(volume)
        self.cached_vol = q
        if force or changed or q != self.last_sent_vol:
            self.send(f"VOL:{q}")
            self.last_sent_vol = q

    def _poll_app_mode(self, now: float) -> None:
        """MODE 2: выбранный канал, 5-минутная активность и NO ACTIVE APPS."""
        if now >= self.next_target_check:
            self.next_target_check = now + 1.0
            self._refresh_app_list()
            active = self._recent_apps()
            selected_info = (
                self.audio.find_app(self.selected_app_key) if self.selected_app_key else None
            )

            if self.selected_app_key and selected_info is None:
                LOG.info("Выбранное приложение закрылось; выбираю заново")
                self.selected_app_key = None
                self.selected_app_label = None
                self._no_apps_sent = False
                self._select_app(0, initial=False)
                return

            if self.selected_app_key is None:
                if active:
                    self._select_app(0, initial=True)
                else:
                    self._set_no_active_apps()
                return

            if selected_info is not None:
                if not active:
                    # Все замолчали: экран NO ACTIVE APPS, но выбор сохранён
                    # и вернётся, как только приложение снова зазвучит.
                    self._set_no_active_apps(clear_selection=False)
                    return
                if self.target is None or self.target.kind == "master":
                    self._apply_app(selected_info, announce=True)
                    return

            if selected_info is not None and selected_info.display != self.selected_app_label:
                # Имя могло уточниться (например, app.exe -> YANDEX MUSIC).
                self.selected_app_label = selected_info.display
                self.cached_app = selected_info.display
                self.target = self._app_target(selected_info)
                self.send(f"APP:{_sanitise_protocol_text(selected_info.display, 31)}")
                self.last_sent_vol = None

        if self.target is None:
            self._select_app(0, initial=True)
            return
        if now < self.suppress_until:
            return

        try:
            volume = self.audio.get_target_volume(self.target)
        except Exception as exc:  # noqa: BLE001
            LOG.debug("Не удалось прочитать громкость приложения: %s", exc)
            return
        if volume is None:
            return
        q = _volume_to_percent(volume)
        if q != self.last_sent_vol:
            self.send(f"VOL:{q}")
            self.last_sent_vol = q
            self.cached_vol = q
            LOG.debug("Громкость приложения %s%% -> ESP32", q)

    def _poll_audio(self, now: float) -> None:
        # Активность сессий нужна всегда, даже когда пульт отключён или спит:
        # к моменту входа в MODE 2 список уже должен быть готов.
        if now - self._last_activity_poll >= 0.50:
            self._last_activity_poll = now
            try:
                self.audio.poll_activity()
            except Exception as exc:  # noqa: BLE001
                LOG.debug("Опрос аудиоактивности: %s", exc)

        if not self.online or self.esp_sleeping:
            return
        if not self.mode_known:
            # Первую синхронизацию делаем только после MODE, иначе можно
            # отправить VOL дважды и сбросить 800-мс таймаут мотора.
            if self.sync_due and now >= self.sync_due:
                self.sync_due = 0.0
                # Прошивка не прислала MODE — безопасно считаем MODE 1.
                self.mode_known = True
                if self.mode == 2:
                    self._select_app(0, initial=True)
                else:
                    self._sync_target(now, force=True)
            return
        if self.sync_due and now >= self.sync_due:
            self.sync_due = 0.0
            self.power_known = True   # совместимость с прошивкой без POWER
            if self.mode == 2:
                self._select_app(0, initial=True)
            else:
                self._sync_target(now, force=True)
            self.next_target_check = now + 0.5
            return

        if self.mode == 2:
            self._poll_app_mode(now)
            return

        # MODE 1 / MODE 3: цель может смениться только при смене режима или
        # появлении/исчезновении приложения из конфига.
        if now >= self.next_target_check:
            self.next_target_check = now + 0.5
            try:
                new_target = self._resolve_target()
            except Exception as exc:  # noqa: BLE001
                LOG.debug("Ошибка выбора аудиоцели: %s", exc)
                new_target = self.target
            if new_target is not None and (
                self.target is None or new_target.key != self.target.key
            ):
                self._sync_target(now, force=True)
                return

        if self.target is None:
            self._sync_target(now, force=True)
            return

        # Защита от эха: после FADER от пульта 250 мс не отправляем VOL.
        if now < self.suppress_until:
            return

        try:
            volume = self.audio.get_target_volume(self.target)
        except Exception as exc:  # noqa: BLE001
            LOG.debug("Не удалось прочитать громкость: %s", exc)
            return
        if volume is None:
            return
        q = _volume_to_percent(volume)
        if q != self.last_sent_vol:
            self.send(f"VOL:{q}")
            self.last_sent_vol = q
            self.cached_vol = q
            LOG.debug("Внешняя громкость %s%% -> ESP32", q)

    def _on_fader(self, value: int) -> None:
        value = max(0, min(100, int(value)))
        if self.esp_sleeping:
            return
        now = time.monotonic()
        if self.target is None:
            self.target = self._resolve_target()

        target = self.target
        self.suppress_until = now + 0.25
        try:
            ok = self.audio.set_target_volume(target, value / 100.0)
        except Exception as exc:  # noqa: BLE001
            LOG.error("Не удалось изменить громкость: %s", exc)
            self.last_sent_vol = value
            return

        if not ok:
            LOG.warning("Аудиосессия '%s' исчезла", target.label)
            self.target = None
            self.next_target_check = 0.0
            return

        self.last_sent_vol = value
        self.cached_vol = value

        # Не спамим консоль на 25 Гц; показываем не чаще 4 раз/с.
        if now - self.last_fader_log >= 0.25:
            self.last_fader_log = now
            LOG.info("FADER %d%% -> %s", value, target.label)

    def _mode_name(self, mode: int) -> str:
        section = MODE_SECTIONS.get(mode, "mode_1")
        return str(self.preset.get(section, {}).get("name", f"MODE {mode}"))

    def _on_mode(self, mode: int) -> None:
        if mode not in (1, 2, 3):
            return
        changed = (mode != self.mode) or not self.mode_known
        self.mode = mode
        self.mode_known = True
        if changed:
            LOG.info("Режим %d: %s", mode, self._mode_name(mode))
            self.target = None
            self.last_sent_vol = None
            self.sync_due = 0.0
            self.next_target_check = time.monotonic() + 0.5
            self._no_apps_sent = False
            if self.power_known and not self.esp_sleeping:
                if mode == 2:
                    self._select_app(0, initial=True)
                else:
                    self._sync_target(time.monotonic(), force=True)
            self._write_status(force=True)

    def _on_power(self, power: int) -> None:
        """ESP32 сообщает POWER:0 при уходе в сон и POWER:1 при пробуждении."""
        sleeping = (power == 0)
        was_sleeping = self.esp_sleeping
        was_known = self.power_known
        self.esp_sleeping = sleeping
        self.power_known = True
        if sleeping:
            self.target = None
            self.last_sent_vol = None
            if not was_sleeping:
                LOG.info("Пульт переведён в режим ожидания")
            self._write_status(force=True)
            return

        if was_sleeping or (not was_known and self.mode_known):
            LOG.info("Пульт на связи: синхронизация громкости")
            self.target = None
            self.last_sent_vol = None
            self.sync_due = 0.0
            self.next_target_check = 0.0
            self._no_apps_sent = False
            if self.mode == 2:
                self._select_app(0, initial=True)
            else:
                self._sync_target(time.monotonic(), force=True)
        self._write_status(force=True)

    # ------------------------------------------------------------------ mic --
    def _ensure_mic(self) -> bool:
        if not bool(self.config.get("mic", {}).get("enabled", True)):
            return False
        if self.mic is not None:
            return True
        if self.dry_run:
            self.mic = DryRunMic()
            return True
        now = time.monotonic()
        if now < self._mic_retry_at:
            return False
        self._mic_retry_at = now + 10.0
        try:
            self.mic = WindowsMic()
            self.mic.ensure_com()
            LOG.info("Микрофон по умолчанию подключён")
            return True
        except Exception as exc:  # noqa: BLE001
            LOG.debug("Микрофон пока недоступен: %s", exc)
            self.mic = None
            return False

    def _poll_mic(self) -> None:
        if not self.online:
            return
        if not self._ensure_mic():
            return
        self.mic.ensure_com()
        muted = self.mic.get_muted()
        if muted is None:
            return
        muted = bool(muted)
        self.cached_mic = muted
        if self.last_mic_sent is None or muted != self.last_mic_sent:
            self.last_mic_sent = muted
            self.send(f"MIC:{1 if muted else 0}")
            LOG.info("Микрофон: %s", "MUTED" if muted else "ON")

    def toggle_mic(self) -> None:
        if not self._ensure_mic():
            LOG.warning("Микрофон недоступен")
            return
        self.mic.ensure_com()
        current = self.mic.get_muted()
        if current is None:
            LOG.warning("Не удалось прочитать состояние микрофона")
            return
        new_state = not bool(current)
        if not self.mic.set_muted(new_state):
            LOG.warning("Не удалось переключить микрофон")
            return
        self.cached_mic = new_state
        self.last_mic_sent = new_state
        self.send(f"MIC:{1 if new_state else 0}")
        LOG.info("Микрофон: %s", "MUTED" if new_state else "ON")

    # -------------------------------------------------------------- buttons --
    def _mode_cfg(self) -> dict[str, Any]:
        section = MODE_SECTIONS.get(self.mode, "mode_1")
        mode = self.preset.get(section)
        return mode if isinstance(mode, dict) else {}

    def _action(self, section: str, key: str) -> Any:
        mode_cfg = self._mode_cfg()
        if section == "button":
            return mode_cfg.get("buttons", {}).get(str(key))
        return mode_cfg.get("encoder", {}).get(key)

    def _button_capture_enabled(self) -> bool:
        """Открыт ли в GUI мастер расстановки кнопок.

        На время обучения действия кнопок не выполняются, но нажатия
        записываются в runtime_status.json для конфигуратора.
        """
        ui = self.config.get("ui", {})
        if not isinstance(ui, dict) or not bool(ui.get("button_capture")):
            return False
        try:
            until = float(ui.get("button_capture_until", 0.0) or 0.0)
        except (TypeError, ValueError):
            until = 0.0
        return until <= 0.0 or time.time() <= until

    def _on_button(self, number: int) -> None:
        if not 1 <= number <= 9:
            return
        # Фиксируем событие для мастера «НАЗНАЧИТЬ КНОПКИ» до выполнения
        # макроса: GUI опрашивает runtime_status.json.
        self.button_seq += 1
        self.last_button = number
        self.last_button_at = time.time()
        self._write_status(force=True)

        LOG.info("BTN %d (MODE %d, пресет %s)", number, self.mode, self.preset_name)
        if self._button_capture_enabled():
            LOG.info("BTN %d: режим назначения — действие не выполняется", number)
            return
        action = self._action("button", f"btn_{number}")
        self.macros.execute(action, f"BTN{number}/MODE{self.mode}")

    def _on_encoder(self, direction: int) -> None:
        # MODE 2 по умолчанию — APP SELECT. Если пользователь явно назначил
        # другое действие на вращение, выполняем его.
        key = "enc_right" if direction > 0 else "enc_left"
        action = self._action("encoder", key)
        if self.mode == 2:
            kind = action.get("type") if isinstance(action, dict) else "none"
            if kind in ("app_select", "none") or not isinstance(action, dict):
                if self.esp_sleeping:
                    return
                step = 1 if direction > 0 else -1
                LOG.info("APP SELECT: %+d", step)
                self._select_app(step)
                return
        self.macros.execute(action, f"ENC{'+' if direction > 0 else '-'}/MODE{self.mode}")

    def _on_encoder_press(self) -> None:
        action = self._action("encoder", "enc_press")
        LOG.info("ENC SW (MODE %d, пресет %s)", self.mode, self.preset_name)
        self.macros.execute(action, f"ENC_SW/MODE{self.mode}")

    # --------------------------------------------------------------- climate --
    def _on_climate(self, value: str) -> None:
        parts = value.split(",")
        if len(parts) != 3:
            return
        try:
            co2 = int(float(parts[0]))
            temperature = float(parts[1])
            humidity = float(parts[2])
        except ValueError:
            return
        if not (0 <= co2 <= 40000 and -40.0 <= temperature <= 85.0 and 0.0 <= humidity <= 100.0):
            return
        self.last_climate = (co2, temperature, humidity)
        now = time.monotonic()
        if now - self.last_climate_log >= 30.0:
            self.last_climate_log = now
            LOG.info(
                "Микроклимат: CO2 %d ppm, %.1f C, %.1f %%",
                co2, temperature, humidity,
            )

    # ----------------------------------------------------------- hot-reload --
    def _poll_config(self, now: float) -> None:
        """Подхватить изменения config.json и presets/*.json без рестарта."""
        signature = config_signature()
        if signature == self._config_sig:
            return
        try:
            config = load_config()
            name, preset = load_active_preset(config)
        except Exception as exc:  # noqa: BLE001 - неверный JSON не должен убивать клиент
            self._config_sig = signature
            LOG.error("Hot-reload: %s", exc)
            return

        old_name = self.preset_name
        self.config = config
        self.preset = preset
        self.preset_name = name
        self._config_sig = signature
        self.status_period = float(config.get("ui", {}).get("status_log_seconds", 30.0))
        try:
            self.audio.peak_threshold = float(
                config.get("ui", {}).get("peak_threshold", 0.0005)
            )
        except Exception:  # noqa: BLE001
            pass

        if name != old_name:
            LOG.info("Hot-reload: активный пресет -> «%s»", name)
        else:
            LOG.info("Hot-reload: пресет «%s» перезагружен", name)
        if self.online:
            # Требование ТЗ: после любого изменения config.json отправляем
            # актуальную конфигурацию заставки (прошивка сохранит её в NVS).
            self.send(screensaver_command(self.config))
        self.next_target_check = 0.0
        self._no_apps_sent = False

        if self.online and self.mode_known and not self.esp_sleeping:
            if self.mode == 2:
                self._select_app(0, initial=True)
            else:
                self._sync_target(time.monotonic(), force=True)
        self._write_status(force=True)

    # ------------------------------------------------------ screensaver io --
    def _store_upload_status(self, data: dict[str, Any]) -> None:
        try:
            write_json_atomic(UPLOAD_STATUS_PATH, data)
        except Exception as exc:  # noqa: BLE001 - статус не должен ронять клиент
            LOG.debug("Не удалось записать статус загрузки: %s", exc)

    def _unlink_upload_request(self, token: str) -> None:
        """Удалить запрос GUI, только если он всё ещё относится к token."""
        try:
            request = json.loads(UPLOAD_REQUEST_PATH.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except Exception as exc:  # noqa: BLE001
            LOG.debug("Не удалось прочитать запрос загрузки: %s", exc)
            return
        if isinstance(request, dict) and token and str(request.get("token", "")) != token:
            return  # GUI уже положил более новый запрос
        try:
            UPLOAD_REQUEST_PATH.unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            LOG.debug("Не удалось удалить запрос загрузки: %s", exc)

    def _reject_upload_request(self, request: dict[str, Any], message: str) -> None:
        token = str(request.get("token") or "")
        total = int(request.get("size") or 0) if str(request.get("size") or "").isdigit() else 0
        self._store_upload_status({
            "version": 1,
            "token": token,
            "state": "error",
            "progress": 0.0,
            "bytes": 0,
            "total": total,
            "message": message,
            "source": str(request.get("source") or ""),
            "updated": time.time(),
        })
        self._unlink_upload_request(token)
        LOG.error("Загрузка видео отклонена: %s", message)

    def _poll_upload_request(self) -> None:
        """Подхватить запрос GUI на загрузку /idle.mjpeg.

        GUI конвертирует клип в pc_client/idle_upload.mjpeg и атомарно пишет
        idle_upload_request.json.  Фоновый клиент — единственный владелец COM-
        порта, поэтому саму передачу выполняет SerialWorker в своём потоке.
        """
        if self.uploading:
            return
        try:
            raw = UPLOAD_REQUEST_PATH.read_text(encoding="utf-8")
        except FileNotFoundError:
            return
        except OSError as exc:
            LOG.debug("Запрос загрузки пока не читается: %s", exc)
            return
        try:
            request = json.loads(raw)
        except (ValueError, TypeError):
            LOG.debug("Повреждённый idle_upload_request.json проигнорирован")
            return
        if not isinstance(request, dict):
            return
        token = str(request.get("token") or "").strip()
        if not token:
            return
        if not self.online:
            # Запрос остаётся на диске и будет подхвачен после подключения
            # пульта (или после перезапуска фонового клиента).
            return

        file_name = str(request.get("file") or "")
        if file_name != UPLOAD_SPOOL_NAME or Path(file_name).name != file_name:
            self._reject_upload_request(request, "Некорректное имя подготовленного файла")
            return
        try:
            size = int(request.get("size") or 0)
            crc = int(request.get("crc32") or 0) & 0xFFFFFFFF
            frames = int(request.get("frames") or 0)
            fps = int(request.get("fps") or 0)
            quality = int(request.get("quality") or 0)
        except (TypeError, ValueError):
            self._reject_upload_request(request, "Некорректные параметры запроса загрузки")
            return
        spool_path = (APP_DIR / UPLOAD_SPOOL_NAME).resolve()
        try:
            actual_size = spool_path.stat().st_size
        except OSError:
            self._reject_upload_request(request, "Подготовленный MJPEG-файл не найден")
            return
        if size <= 0 or size > SCREENSAVER_MAX_VIDEO_BYTES or actual_size != size:
            self._reject_upload_request(
                request,
                f"Размер подготовленного файла недопустим ({actual_size} байт, лимит {SCREENSAVER_MAX_VIDEO_BYTES})",
            )
            return
        if not (SCREENSAVER_MIN_FPS <= fps <= SCREENSAVER_MAX_FPS) or frames <= 0:
            self._reject_upload_request(
                request,
                f"Некорректный формат заставки: {frames} кадров, {fps} FPS "
                f"(допустимо {SCREENSAVER_MIN_FPS}–{SCREENSAVER_MAX_FPS} FPS)",
            )
            return

        source = str(request.get("source") or UPLOAD_SPOOL_NAME)
        job = {
            "token": token,
            "path": str(spool_path),
            "size": size,
            "crc32": crc,
            "source": source,
            "frames": frames,
            "fps": fps,
            "quality": quality,
        }
        if not self.worker.offer_upload(job):
            return
        self.uploading = True
        self._upload_token = token
        self._store_upload_status({
            "version": 1,
            "token": token,
            "state": "uploading",
            "progress": 0.0,
            "bytes": 0,
            "total": size,
            "message": "Передача начинается…",
            "source": source,
            "updated": time.time(),
        })
        LOG.info(
            "Запрос из конфигуратора: загрузка «%s» (%d байт, %d кадров, %d FPS)",
            source, size, frames, fps,
        )

    def _on_upload_status(self, status: dict[str, Any]) -> None:
        token = str(status.get("token") or "")
        if self._upload_token and token and token != self._upload_token:
            return
        self._store_upload_status(status)
        state = str(status.get("state") or "")
        if state == "uploading":
            self.uploading = True
            if token:
                self._upload_token = token
            return
        if state in ("done", "error", "cancelled"):
            if state == "done":
                LOG.info("Видео-заставка загружена: %s", status.get("message") or "")
            elif state == "error":
                LOG.error("Загрузка видео не удалась: %s", status.get("message") or "")
            else:
                LOG.warning("Загрузка видео отменена: %s", status.get("message") or "")
            self._unlink_upload_request(token)
            self.uploading = False
            self._upload_token = None
            # Возобновляем обычный опрос и hot-reload с чистого листа.
            self._last_config_check = 0.0
            self._last_upload_check = 0.0
            self.next_target_check = 0.0
            self.sync_due = time.monotonic() + 0.3
            self._write_status(force=True)

    # ---------------------------------------------------------------- status --
    def _write_status(self, force: bool = False) -> None:
        now = time.time()
        if not force and now - self._last_status_write < 2.0:
            return
        self._last_status_write = now
        data = {
            "version": 2,
            "pid": os.getpid(),
            "updated": now,
            "online": bool(self.online),
            "port": self.port,
            "mode": int(self.mode),
            "preset": self.preset_name,
            "target": self.target.label if self.target else self.cached_app,
            "volume": self.cached_vol,
            "mic_muted": self.cached_mic,
            "sleeping": bool(self.esp_sleeping),
            "apps": len(self.app_list),
            "dry_run": bool(self.dry_run),
            "button_seq": int(self.button_seq),
            "last_button": self.last_button,
            "last_button_at": self.last_button_at,
            "button_capture": self._button_capture_enabled(),
            "uploading": bool(self.uploading),
            "idle_info": self.idle_info,
        }
        try:
            write_json_atomic(STATUS_PATH, data)
        except Exception as exc:  # noqa: BLE001 - статус не критичен
            LOG.debug("Не удалось записать runtime_status.json: %s", exc)

    def _log_status(self) -> None:
        if not self.online:
            LOG.info("Статус: OFFLINE, пресет %s, жду контроллер", self.preset_name)
            return
        label = self.target.label if self.target else (self.cached_app or "?")
        vol_text = f"{self.cached_vol}%" if self.cached_vol is not None else "--"
        climate = ""
        if self.last_climate:
            climate = f", CO2 {self.last_climate[0]} ppm"
        power = "SLEEP" if self.esp_sleeping else "ON"
        extra = ""
        if self.mode == 2:
            extra = f", приложений за 5 мин: {len(self.app_list)}"
        LOG.info(
            "Статус: %s, MODE %d, %s, пресет %s, громкость %s%s%s",
            power, self.mode, label, self.preset_name, vol_text, climate, extra,
        )


# ============================================================================
#  Helpers
# ============================================================================
def _volume_to_percent(value: float) -> int:
    return max(0, min(100, int(round(float(value) * 100.0))))


def _sanitise_protocol_text(text: str, limit: int) -> str:
    clean = "".join(ch for ch in str(text) if 32 <= ord(ch) <= 126)
    return clean[:limit] if clean else "SYSTEM"


# ============================================================================
#  CLI
# ============================================================================
CLIENT_LOG = APP_DIR / "client.log"


class _FlushingFileHandler(logging.FileHandler):
    """FileHandler, который сбрасывает буфер после каждой записи.

    Клиент работает отсоединённым (pythonw) и может быть завершён в любой
    момент; строка в буфере была бы потеряна.
    """

    def emit(self, record: logging.LogRecord) -> None:
        super().emit(record)
        try:
            self.flush()
        except Exception:  # noqa: BLE001 - журнал не должен ронять клиент
            pass


def _setup_logging(verbose: bool) -> None:
    fmt = logging.Formatter(
        "%(asctime)s %(levelname)-7s %(threadName)s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    root = logging.getLogger()
    root.setLevel(logging.DEBUG)

    console = logging.StreamHandler()
    console.setLevel(logging.DEBUG if verbose else logging.INFO)
    console.setFormatter(fmt)
    root.addHandler(console)

    try:
        file_handler = _FlushingFileHandler(
            CLIENT_LOG, mode="a", encoding="utf-8", delay=False
        )
    except OSError as exc:
        root.warning("Не удалось открыть %s: %s", CLIENT_LOG, exc)
        return
    # Полный DEBUG в файл: даже если консоль закрыта (pythonw), ни одно
    # событие COM, pycaw или протокола не теряется.
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(fmt)
    root.addHandler(file_handler)
    # comtypes печатает каждый Release() COM-указателя на DEBUG — это
    # десятки строк в секунду и они полностью забивают полезный журнал.
    logging.getLogger("comtypes").setLevel(logging.WARNING)
    logging.getLogger("fader").info("Журнал: %s", CLIENT_LOG)


def _list_serial_ports() -> int:
    if list_ports is None:
        print("pyserial не установлен.")
        return 2
    any_ports = False
    for p in list_ports.comports():
        any_ports = True
        vid = f"{p.vid:04X}" if p.vid is not None else "----"
        pid = f"{p.pid:04X}" if p.pid is not None else "----"
        mark = ""
        if p.vid in (CP210X_VID, CH340_VID, ESP32_NATIVE_VID):
            mark = "  <-- вероятный ESP32"
        print(f"{p.device:8s} VID:PID={vid}:{pid}  {p.description}{mark}")
    if not any_ports:
        print("COM-порты не найдены.")
    return 0


def _print_presets() -> int:
    names = list_presets()
    if not names:
        print("Пресеты не найдены.")
        return 1
    for name in names:
        try:
            preset = load_preset(name)
            modes = ", ".join(
                str(preset[MODE_SECTIONS[n]].get("name", "")) for n in (1, 2, 3)
            )
            print(f"{name:16s} {modes}")
        except Exception as exc:  # noqa: BLE001
            print(f"{name:16s} ОШИБКА: {exc}")
    return 0


def config_summary(config: dict[str, Any], preset_name: str,
                   preset: dict[str, Any]) -> str:
    lines = ["Конфигурация корректна.", f"  Активный пресет: {preset_name}"]
    serial_cfg = config.get("serial", {})
    lines.append(
        f"  Порт: {serial_cfg.get('port', 'auto')} @ {serial_cfg.get('baud', 115200)}"
    )
    window = float(config.get("ui", {}).get("activity_window_seconds", 300.0))
    lines.append(f"  Окно активности MODE 2: {window / 60.0:.0f} мин")
    saver = config.get("screensaver", {})
    lines.append(
        "  Заставка: {} · запуск через {} с · цикл {} с · видео: {}".format(
            "вкл" if saver.get("enabled", True) else "выкл",
            saver.get("timeout_sec", 30),
            saver.get("loop_sec", 10),
            saver.get("video_path") or "встроенная анимация",
        )
    )

    for number in (1, 2, 3):
        mode = preset[MODE_SECTIONS[number]]
        lines.append(f"  MODE {number} — {mode.get('name', '')}")
        for index, key in enumerate((f"btn_{i}" for i in range(1, 10)), start=1):
            action = mode["buttons"][key]
            lines.append(f"    BTN {index}: {describe_action(action)}")
        enc = mode["encoder"]
        lines.append(f"    ENC LEFT:  {describe_action(enc['enc_left'])}")
        lines.append(f"    ENC RIGHT: {describe_action(enc['enc_right'])}")
        lines.append(f"    ENC PRESS: {describe_action(enc['enc_press'])}")
    return "\n".join(lines)


_MUTEX_HANDLE: Any = None


def _acquire_single_instance() -> bool:
    """Не дать запустить второй фоновый клиент (он будет драться за COM)."""
    global _MUTEX_HANDLE
    if sys.platform != "win32":
        return True
    try:
        kernel32 = ctypes.windll.kernel32
        # Имя мьютекса оставил прежним, чтобы обновлённый клиент увидел уже
        # запущенный старый экземпляр и не открыл COM-порт второй раз.
        handle = kernel32.CreateMutexW(None, False, "Local\\PultDaemon_v2")
        if not handle:
            return True
        _MUTEX_HANDLE = handle
        return int(kernel32.GetLastError()) != 183  # ERROR_ALREADY_EXISTS
    except Exception:  # noqa: BLE001
        return True


def main(argv: Optional[list[str]] = None) -> int:
    _configure_console()
    parser = argparse.ArgumentParser(
        description="Windows-клиент модульного контроллера ESP32 (esp32-Deck)",
    )
    parser.add_argument("--config", type=Path, default=CONFIG_PATH,
                        help="путь к config.json")
    parser.add_argument("--port", default=None,
                        help="COM-порт (например COM5); по умолчанию автопоиск")
    parser.add_argument("--dry-run", action="store_true",
                        help="не менять громкость/микрофон и не нажимать клавиши")
    parser.add_argument("--check-config", action="store_true",
                        help="проверить config.json и пресеты и выйти")
    parser.add_argument("--list-ports", action="store_true",
                        help="показать COM-порты и выйти")
    parser.add_argument("--list-presets", action="store_true",
                        help="показать пресеты и выйти")
    parser.add_argument("--verbose", "-v", action="store_true",
                        help="подробный журнал")
    args = parser.parse_args(argv)

    _setup_logging(args.verbose)

    if args.list_ports:
        return _list_serial_ports()

    try:
        ensure_project_files()
    except Exception as exc:  # noqa: BLE001
        print(f"Не удалось подготовить файлы проекта: {exc}", file=sys.stderr)
        return 2

    if args.list_presets:
        return _print_presets()

    try:
        config = load_config(args.config)
        preset_name, preset = load_active_preset(config)
    except ConfigError as exc:
        print(f"Ошибка конфигурации: {exc}", file=sys.stderr)
        return 2

    if args.check_config:
        try:
            for name in list_presets():
                load_preset(name)
        except ConfigError as exc:
            print(f"Ошибка пресета: {exc}", file=sys.stderr)
            return 2
        print(config_summary(config, preset_name, preset))
        return 0

    if sys.platform != "win32" and not args.dry_run:
        print("Этот клиент предназначен для Windows. Для проверки используйте --dry-run.",
              file=sys.stderr)
        return 2

    if serial is None:
        print("pyserial не установлен. Выполните: pip install -r requirements.txt",
              file=sys.stderr)
        return 2

    if not _acquire_single_instance():
        LOG.warning("Фоновый клиент уже запущен; второй экземпляр не требуется")
        return 0

    try:
        controller = Controller(
            config,
            preset,
            preset_name=preset_name,
            dry_run=args.dry_run,
            port_override=args.port,
            verbose=args.verbose,
        )
    except Exception as exc:  # noqa: BLE001
        LOG.error("Не удалось инициализировать клиент: %s", exc)
        return 3

    LOG.info("Пресет: %s; режимы: 1=%s, 2=%s, 3=%s",
             preset_name,
             preset["mode_1"].get("name", ""),
             preset["mode_2"].get("name", ""),
             preset["mode_3"].get("name", ""))
    if args.dry_run:
        LOG.info("DRY-RUN: громкость, микрофон и макросы не изменяются")

    try:
        controller.run()
    except KeyboardInterrupt:
        LOG.info("Остановка по Ctrl+C")
    except Exception as exc:  # noqa: BLE001
        LOG.exception("Критическая ошибка клиента: %s", exc)
        return 1
    finally:
        controller.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
