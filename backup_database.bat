@echo off
chcp 65001 >nul
title Database Backup Tool - Masar ERP
color 0B
cd /d %~dp0

if exist "venv\Scripts\python.exe" (
    "%~dp0venv\Scripts\python.exe" manage.py db_backup
) else (
    echo [ERROR] Virtual environment 'venv' not found!
    echo Please run setup_venv.bat first.
)

echo.
pause
