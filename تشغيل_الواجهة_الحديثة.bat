@echo off
chcp 65001 > nul
title نظام المشتريات الصيدلانية - Modern UI
cd /d "%~dp0"
where py >nul 2>nul
if %ERRORLEVEL% EQU 0 (
    py web_app.py
) else (
    python web_app.py
)
if %ERRORLEVEL% NEQ 0 (
    echo.
    echo تعذر تشغيل الواجهة الحديثة. ثبّت المتطلبات ثم حاول مرة أخرى:
    echo py -m pip install -r requirements.txt
    pause
)
