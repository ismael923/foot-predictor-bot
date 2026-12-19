$ErrorActionPreference = "Stop"

Write-Host "[1/3] Recherche d'un compilateur C++17 (g++ / clang++)..."
$gpp = Get-Command g++ -ErrorAction SilentlyContinue
if (-not $gpp) {
    $candidates = @(
        "C:\msys64\ucrt64\bin\g++.exe",
        "C:\msys64\mingw64\bin\g++.exe",
        "C:\mingw64\bin\g++.exe",
        "$env:LOCALAPPDATA\Microsoft\WinGet\Links\g++.exe"
    )
    foreach ($c in $candidates) {
        if (Test-Path $c) { $gpp = Get-Item $c; break }
    }
}

if (-not $gpp) {
    Write-Host " -> g++ introuvable. Installation rapide de WinLibs MinGW-w64 (GCC/G++) via winget..."
    winget install -e --id BrechtSanders.WinLibs.POSIX.UCRT --accept-source-agreements --accept-package-agreements
    $env:PATH = "$env:LOCALAPPDATA\Microsoft\WinGet\Links;$env:PATH"
    $gpp = Get-Command g++ -ErrorAction SilentlyContinue
    if (-not $gpp) {
        $found = Get-ChildItem "$env:LOCALAPPDATA\Microsoft\WinGet\Packages" -Recurse -Filter "g++.exe" -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($found) { $gpp = $found }
    }
}

if (-not $gpp) {
    Write-Host "[INFO] g++ n'est pas encore dans le PATH. Rouvrez un terminal PowerShell puis relancez .\build_cpp.ps1."
    exit 1
}

$gppPath = if ($gpp.Source) { $gpp.Source } else { $gpp.FullName }
Write-Host " -> Compilateur detecte : $gppPath"

Write-Host "[2/3] Compilation de cpp_core\oryx_cpp_engine.cpp (-O3 -std=c++17)..."
New-Item -ItemType Directory -Force -Path ".\cpp_core\build" | Out-Null
& $gppPath -O3 -std=c++17 -shared -static-libgcc -static-libstdc++ -o ".\cpp_core\build\oryx_cpp_engine.dll" ".\cpp_core\oryx_cpp_engine.cpp"
if ($LASTEXITCODE -ne 0) {
    throw "Echec de compilation C++17 (code $LASTEXITCODE)"
}

Write-Host "[3/3] Verification FFI C++17 et benchmark Dixon-Coles via Python..."
.\.venv\Scripts\python.exe -c "from oryx_cpp_bridge import run_cpp_benchmark, dixon_coles_match; print('BENCHMARK C++:', run_cpp_benchmark(5000)); print('DIXON-COLES 1.85 vs 1.15:', dixon_coles_match(1.85, 1.15))"
Write-Host "[OK] Noyau natif C++17 pret."
