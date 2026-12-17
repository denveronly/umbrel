@echo off
cd /d "%~dp0"
.venv\Scripts\python.exe -m pip install defusedxml==0.7.1
if errorlevel 1 exit /b 1
.venv\Scripts\python.exe worker.py --news
pause
