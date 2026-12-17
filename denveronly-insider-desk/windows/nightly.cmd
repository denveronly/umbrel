@echo off
cd /d "%~dp0"
.venv\Scripts\python.exe -c "import catboost" 2>nul && .venv\Scripts\python.exe worker.py --train >> nightly.log 2>&1
.venv\Scripts\python.exe worker.py --news >> nightly.log 2>&1
