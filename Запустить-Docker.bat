@echo off
chcp 65001 >nul
cd /d "%~dp0"
python -X utf8 launch.py start.sh                               
set "rc=%errorlevel%"
if not "%rc%"=="0" echo Запуск не завершён. Проверьте сообщение выше.
pause
exit /b %rc%
