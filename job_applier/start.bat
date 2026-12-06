@echo off
cd /d "%~dp0.."
set "PYTHON=python"
if exist "%~dp0..\.venv\Scripts\python.exe" set "PYTHON=%~dp0..\.venv\Scripts\python.exe"
if exist "%~dp0..\.tools\cpython311\python.exe" set "PYTHON=%~dp0..\.tools\cpython311\python.exe"
"%PYTHON%" job_applier\main.py
pause
