@echo off
title Terminat-AI · Foot Predictor Bot
chcp 65001 >nul
cls

echo ===================================================================
echo     🚀 DEMARRAGE DU BOT & DU SERVEUR WEB TERMINAT-AI
echo ===================================================================
echo.

:: 1. Verifier le port sans arreter les autres processus Python
echo [*] Verification du port 8080...
powershell -NoProfile -Command "$listener = Get-NetTCPConnection -LocalPort 8080 -State Listen -ErrorAction SilentlyContinue; if ($listener) { exit 1 }"
if errorlevel 1 (
    echo [ERREUR] Le port 8080 est deja utilise. Arretez uniquement le service concerne puis relancez.
    pause
    exit /b 1
)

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
