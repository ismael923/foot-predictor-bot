@echo off
title Terminat-AI · Foot Predictor Bot
chcp 65001 >nul
cls

echo ===================================================================
echo     🚀 DEMARRAGE DU BOT & DU SERVEUR WEB TERMINAT-AI
echo ===================================================================
echo.

:: 1. Liberer le port 8080 si un ancien processus est reste bloque
echo [*] Verification et nettoyage du port 8080...
taskkill /F /FI "IMAGENAME eq python.exe" 2>nul
timeout /t 1 /nobreak >nul

:: 2. Trouver l'environnement virtuel
set "VENV_PYTHON=%~dp0.venv\Scripts\python.exe"

if exist "%VENV_PYTHON%" (
    echo [*] Environnement virtuel detecte (.venv).
    set "PYTHON_CMD=%VENV_PYTHON%"
) else (
    echo [*] Utilisation du Python systeme...
    set "PYTHON_CMD=python"
)

echo [*] Lancement du Bot et du Serveur Web...
echo [*] Dashboard accessible sur : http://localhost:8080
echo.
echo Appuyez sur Ctrl+C a tout moment pour arreter le bot.
echo ===================================================================
echo.

cd /d "%~dp0"
"%PYTHON_CMD%" run_all.py

pause
