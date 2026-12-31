@echo off
setlocal
cd /d "%~dp0"

where uv >nul 2>nul
if not errorlevel 1 goto use_uv

if exist ".venv\Scripts\python.exe" goto use_venv

where python >nul 2>nul
if not errorlevel 1 goto use_python

where py >nul 2>nul
if not errorlevel 1 goto use_py

echo 未找到 uv 或 Python。请先安装 uv 并在项目目录运行 uv sync。
pause
exit /b 1

:use_uv
uv run python -m app
exit /b %errorlevel%

:use_venv
".venv\Scripts\python.exe" -m app
exit /b %errorlevel%

:use_python
python -m app
exit /b %errorlevel%

:use_py
py -3 -m app
exit /b %errorlevel%
