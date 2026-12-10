@echo off
chcp 65001 >nul
cd /d "%~dp0"
python -X utf8 launch.py accept-txt.sh
set "rc=%errorlevel%"
echo WSL_EXIT=%rc%
pause
exit /b %rc%
