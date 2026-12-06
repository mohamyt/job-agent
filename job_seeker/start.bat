@echo off
cd /d "%~dp0.."
echo For Discord commands and notifications plus the CLI, run start.bat from this project root.
set "PYTHON=python"
if exist "%~dp0..\.venv\Scripts\python.exe" set "PYTHON=%~dp0..\.venv\Scripts\python.exe"
if exist "%~dp0..\.tools\cpython311\python.exe" set "PYTHON=%~dp0..\.tools\cpython311\python.exe"
"%PYTHON%" searcher.py
pause
