@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0pc_client"

if not exist "gui.py" (
    echo [esp32-Deck] gui.py не найден рядом со скриптом.
    pause
    exit /b 1
)

set "PY=python.exe"
set "PYW=pythonw.exe"
if exist ".venv\Scripts\python.exe" set "PY=.venv\Scripts\python.exe"
if exist ".venv\Scripts\pythonw.exe" set "PYW=.venv\Scripts\pythonw.exe"

"%PY%" -c "import customtkinter, psutil" >nul 2>&1
if errorlevel 1 (
    echo [esp32-Deck] Не установлены зависимости для конфигуратора.
    echo        Выполните:
    echo        "%PY%" -m pip install -r requirements.txt
    pause
    exit /b 1
)

start "" "%PYW%" "gui.py"
echo [esp32-Deck] Конфигуратор запущен. Журнал: pc_client\gui.log
exit /b 0
