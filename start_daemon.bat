@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0pc_client"

if not exist "main.py" (
    echo [esp32-Deck] main.py не найден рядом со скриптом.
    pause
    exit /b 1
)

set "PYW="
if exist ".venv\Scripts\pythonw.exe" set "PYW=.venv\Scripts\pythonw.exe"
if not defined PYW (
    where pythonw.exe >nul 2>&1 && set "PYW=pythonw.exe"
)
if not defined PYW (
    where pyw.exe >nul 2>&1 && set "PYW=pyw.exe"
)
if not defined PYW (
    echo [esp32-Deck] pythonw.exe не найден. Установите Python 3.11 и зависимости:
    echo        python -m pip install -r pc_client\requirements.txt
    pause
    exit /b 1
)

rem Тихий фоновый запуск: pythonw не открывает консоль.
start "" "%PYW%" "main.py"
echo [esp32-Deck] Фоновый клиент запущен. Журнал: pc_client\client.log
exit /b 0
