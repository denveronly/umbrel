@echo off
cd /d "%~dp0"
.venv\Scripts\python.exe -m pip install catboost==1.2.10
if errorlevel 1 exit /b 1
.venv\Scripts\python.exe worker.py --train
pause
