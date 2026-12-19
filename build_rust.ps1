# Script de compilation du noyau natif Rust ORYX (chaîne GNU autonome sans Visual Studio)
$ErrorActionPreference = "Continue"

$env:PATH = "$env:USERPROFILE\.cargo\bin;$env:PATH"
$env:RUSTUP_CONCURRENT_DOWNLOADS = "1"

if (-not (Get-Command rustup -ErrorAction SilentlyContinue)) {
    Write-Host "[ERREUR] rustup est introuvable dans $env:USERPROFILE\.cargo\bin." -ForegroundColor Red
    exit 1
}

Write-Host "[1/4] Installation de la chaîne Rust GNU minimale (sans clippy ni docs)..." -ForegroundColor Cyan
$installed = $false
for ($attempt = 1; $attempt -le 3; $attempt++) {
    Write-Host " -> Tentative $attempt / 3..."
    rustup toolchain install stable-x86_64-pc-windows-gnu --profile minimal --force
    if ($LASTEXITCODE -eq 0) {
        $installed = $true
        break
    }
    if ($attempt -lt 3) {
        Write-Host "    Verrou temporaire détecté, nouvelle tentative dans 3 secondes..." -ForegroundColor Yellow
        Start-Sleep -Seconds 3
    }
}

if (-not $installed) {
    Write-Host "[ERREUR] Échec de l'installation de stable-x86_64-pc-windows-gnu après 3 tentatives." -ForegroundColor Red
    exit 1
}

Write-Host "[2/4] Activation de stable-x86_64-pc-windows-gnu par défaut..." -ForegroundColor Cyan
rustup default stable-x86_64-pc-windows-gnu
if ($LASTEXITCODE -ne 0) {
    Write-Host "[ERREUR] Impossible de définir la chaîne GNU par défaut." -ForegroundColor Red
    exit 1
}

Write-Host "[3/4] Compilation de native_core (oryx_rust_engine.dll)..." -ForegroundColor Cyan
cargo build --release --manifest-path native_core\Cargo.toml
if ($LASTEXITCODE -ne 0) {
    Write-Host "[ERREUR] Échec de la compilation Cargo." -ForegroundColor Red
    exit 1
}

Write-Host "[4/4] Vérification et benchmark FFI via Python..." -ForegroundColor Cyan
.\.venv\Scripts\python.exe -c "from oryx_native_bridge import run_benchmark; print(run_benchmark(5000))"
if ($LASTEXITCODE -ne 0) {
    Write-Host "[ERREUR] Le benchmark Python a échoué." -ForegroundColor Red
    exit 1
}

Write-Host "[OK] Noyau natif Rust prêt." -ForegroundColor Green
