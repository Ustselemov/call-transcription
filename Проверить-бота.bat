@echo off
chcp 65001 >nul
cd /d "%~dp0"
if not exist state mkdir state
echo START > state\transcription-check.log
python -X utf8 launch.py verify.sh                               
echo WSL_EXIT=%errorlevel% >> state\transcription-check.log
pause
