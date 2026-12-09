@echo off
chcp 65001 >nul
title Database Restore Tool - Masar ERP
color 0E
cd /d %~dp0

if exist "venv\Scripts\python.exe" (
    "%~dp0venv\Scripts\python.exe" manage.py db_backup --restore
) else (
    echo [ERROR] Virtual environment 'venv' not found!
    echo Please run setup_venv.bat first.
)

echo.
pause
