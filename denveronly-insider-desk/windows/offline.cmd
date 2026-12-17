@echo off
cd /d "%~dp0"
if "%~1"=="" (echo Drag lab-data.json onto offline.cmd & pause & exit /b 1)
if not exist .venv\Scripts\python.exe py -3.12 -m venv .venv
if not exist .venv\Scripts\python.exe (echo Install Python 3.12 with py launcher first & pause & exit /b 1)
.venv\Scripts\python.exe -m pip install catboost==1.2.10
if errorlevel 1 exit /b 1
.venv\Scripts\python.exe worker.py --offline "%~1" --device AUTO
pause
