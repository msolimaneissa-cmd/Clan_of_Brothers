@echo off
chcp 65001 >nul
cd /d "%~dp0"
title Bot - Clan of Brothers
python run.py
if errorlevel 1 (
    echo.
    echo لو "python" مش متعرف — جرّب "py run.py"
    py run.py
)
pause
