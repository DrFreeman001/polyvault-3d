# Build standalone dist/PolyVault3D/PolyVault3D.exe (+ CLI & native Explorer Thumbnail DLL).
param([switch]$LiteNoOCP)
$ErrorActionPreference = 'Stop'

$root = Split-Path $PSScriptRoot -Parent
$py = 'C:\Python314\python.exe'
if (-not (Test-Path $py)) { $py = 'python' }

& $py "$PSScriptRoot\ui_assets.py"
if ($LASTEXITCODE -ne 0) { throw "Échec génération icône" }

& $py -c "from pathlib import Path; from tools.extract_vendor import extract_three_vendor; extract_three_vendor(Path(r'$root'))"
if ($LASTEXITCODE -ne 0) { throw "Échec extraction vendor Three.js" }

if (Test-Path "$PSScriptRoot\build_thumb_provider.ps1") {
    & "$PSScriptRoot\build_thumb_provider.ps1"
    if ($LASTEXITCODE -ne 0) { Write-Warning "Thumbnail DLL non compilée (MSVC requis)" }
}

if ($LiteNoOCP) {
    $env:POLYVAULT_LITE_NO_OCP = '1'
} else {
    Remove-Item Env:POLYVAULT_LITE_NO_OCP -ErrorAction SilentlyContinue
}

& $py -m PyInstaller --noconfirm --distpath "$root\dist" --workpath "$root\build\pyinstaller" "$PSScriptRoot\polyvault.spec"
if ($LASTEXITCODE -ne 0) { throw "PyInstaller a échoué (code $LASTEXITCODE)" }

Get-Item "$root\dist\PolyVault3D\PolyVault3D.exe"
