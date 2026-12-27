@echo off
rem Wrapper: run run_all_in_one.bat with live console output mirrored to _allinone_run.log
cd /d "%~dp0"
powershell -NoProfile -Command "cmd /d /c run_all_in_one.bat 2>&1 | Tee-Object -FilePath '.\_allinone_run.log'"
pause
