@echo off
chcp 65001 > nul
title نظام المشتريات الصيدلانية - Egyptian Pharma Procurement Optimizer
echo ========================================================
echo جاري تشغيل نظام المشتريات الصيدلانية v2.7.5...
echo Starting Egyptian Pharma Procurement Optimizer v2.7.5...
echo ========================================================
where py >nul 2>nul
if %ERRORLEVEL% EQU 0 (
    py app_gui.py
) else (
    python app_gui.py
)
if %ERRORLEVEL% NEQ 0 (
    echo.
    echo حدث خطأ أثناء تشغيل البرنامج. يرجى التأكد من تثبيت بايثون.
    echo An error occurred. Press any key to exit...
    pause > nul
)
