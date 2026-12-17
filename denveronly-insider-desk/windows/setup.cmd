@echo off
cd /d "%~dp0"
if not exist .venv\Scripts\python.exe py -3.12 -m venv .venv
if not exist .venv\Scripts\python.exe (echo Install 64-bit Python 3.12 with py launcher first. & pause & exit /b 1)
.venv\Scripts\python.exe worker.py --setup
pause
