@echo off
chcp 65001 >nul
setlocal
set "PY=py -3"
where py >nul 2>nul
if errorlevel 1 set "PY=python"
%PY% "%~dp0patch_mozaic.py" restore %*
echo.
if "%NO_PAUSE%"=="" pause
endlocal
