param(
    [switch]$WakeWordOnly,
    [switch]$InstallVoiceLibs
)

$ErrorActionPreference = "Continue"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $Root
$Py = Join-Path $Root ".venv\Scripts\python.exe"
if (-not (Test-Path $Py)) { $Py = "python" }

Write-Host "=====================================================" -ForegroundColor Cyan
Write-Host "  ORYX AI - Agent Vocal PC Mains Libres (Windows)    " -ForegroundColor Cyan
Write-Host "=====================================================" -ForegroundColor Cyan

if ($InstallVoiceLibs) {
    Write-Host "[1/2] Installation de SpeechRecognition + PyAudio..." -ForegroundColor Yellow
    & $Py -m pip install -q SpeechRecognition pyaudio
}

Write-Host "[*] Verification de la syntaxe..." -ForegroundColor Gray
& $Py -m py_compile oryx_pc_voice_agent.py
if ($LASTEXITCODE -ne 0) {
    Write-Host "[ERREUR] Syntaxe invalide dans oryx_pc_voice_agent.py" -ForegroundColor Red
    exit 1
}

if ($WakeWordOnly) {
    Write-Host "[*] Demarrage en mode MOT-CLE ('ORYX' suivi de votre question)." -ForegroundColor Green
    Write-Host "    Dites 'Stop ORYX' ou appuyez sur Ctrl+C pour arreter." -ForegroundColor Gray
    & $Py oryx_pc_voice_agent.py --wake-word
} else {
    Write-Host "[*] Demarrage en ECOUTE DIRECTE CONTINUE : parlez, ORYX vous repond !" -ForegroundColor Green
    Write-Host "    Dites 'Stop ORYX' ou appuyez sur Ctrl+C pour arreter." -ForegroundColor Gray
    & $Py oryx_pc_voice_agent.py
}
