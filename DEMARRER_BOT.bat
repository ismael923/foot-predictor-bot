@echo off
title Terminat-AI - Foot Predictor Bot
cls

echo ===================================================================
echo     DEMARRAGE DU BOT ET DU SERVEUR WEB TERMINAT-AI
echo ===================================================================
echo.

:: 1. Trouver l'environnement virtuel
set "VENV_PYTHON=%~dp0.venv\Scripts\python.exe"
set "PYTHON_CMD=python"
if exist "%VENV_PYTHON%" set "PYTHON_CMD=%VENV_PYTHON%"
if "%PYTHON_CMD%"=="python" echo [*] Utilisation du Python systeme...
if not "%PYTHON_CMD%"=="python" echo [*] Environnement virtuel detecte (.venv).

:: 2. Verifier que le dashboard n'est pas deja lance
echo [*] Verification du port 8080...
netstat -ano | findstr /R /C:":8080 .*LISTENING" >nul
if not errorlevel 1 (
    echo [ERREUR] Le port 8080 est deja utilise. Arretez uniquement le service concerne puis relancez.
    pause
    exit /b 1
)

:: 3. Verifier et demarrer Ollama si necessaire
where ollama >nul 2>nul
if errorlevel 1 (
    echo [ERREUR] Ollama n'est pas installe ou absent du PATH.
    echo Installez Ollama puis relancez ce script.
    pause
    exit /b 1
)

curl.exe -fsS --max-time 3 http://127.0.0.1:11434/api/tags >nul 2>nul
if errorlevel 1 (
    echo [*] Demarrage du service Ollama local...
    start "" /min ollama serve
    set "OLLAMA_WAIT=0"
    goto wait_ollama
)
goto ollama_ready

:wait_ollama
curl.exe -fsS --max-time 3 http://127.0.0.1:11434/api/tags >nul 2>nul
if not errorlevel 1 goto ollama_ready
set /a OLLAMA_WAIT+=1
if %OLLAMA_WAIT% GEQ 180 goto ollama_failed
timeout /t 1 /nobreak >nul
goto wait_ollama

:ollama_failed
echo [ERREUR] Ollama ne repond pas sur http://127.0.0.1:11434.
pause
exit /b 1

:ollama_ready
echo [*] Lancement du Bot et du Serveur Web...
echo [*] Dashboard accessible sur : http://localhost:8080
echo.
echo Appuyez sur Ctrl+C a tout moment pour arreter le bot.
echo ===================================================================
echo.

cd /d "%~dp0"
"%PYTHON_CMD%" run_all.py

pause
