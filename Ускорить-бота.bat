@echo off
chcp 65001 >nul
cd /d "%~dp0"
python -X utf8 launch.py gpu-check.sh
set "rc=%errorlevel%"
echo GPU_CHECK_EXIT=%rc%
pause
exit /b %rc%
