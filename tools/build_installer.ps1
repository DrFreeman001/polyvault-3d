# Build dist/PolyVault3D-<version>-setup.exe via PyInstaller + Inno Setup 6.
param([switch]$SkipExe, [switch]$LiteNoOCP)
$ErrorActionPreference = 'Stop'

$root = Split-Path $PSScriptRoot -Parent
$py = 'C:\Python314\python.exe'
if (-not (Test-Path $py)) { $py = 'python' }

$version = (& $py -c "import backend; print(backend.__version__)").Trim()
if (-not $SkipExe) {
    if ($LiteNoOCP) {
        & "$PSScriptRoot\build_exe.ps1" -LiteNoOCP
    } else {
        & "$PSScriptRoot\build_exe.ps1"
    }
    if ($LASTEXITCODE -ne 0) { throw "build_exe.ps1 a échoué" }
}

$iscc = @(
    "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe",
    "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe",
    "$env:ProgramFiles\Inno Setup 6\ISCC.exe"
) | Where-Object { Test-Path $_ } | Select-Object -First 1

if (-not $iscc) {
    throw "Inno Setup 6 introuvable (winget install JRSoftware.InnoSetup --scope user)"
}

$isRadiology = Test-Path "$root\backend\dicom_engine.py"
if ($isRadiology) {
    $outBase = "PolyVault3D-Radiology-$version-setup"
    & $iscc /Qp "/DIsRadiology=1" "/DAppName=PolyVault 3D Radiology" "/DAppVersion=$version" "/DOutputBaseName=$outBase" "$PSScriptRoot\installer\polyvault.iss"
} else {
    $outBase = "PolyVault3D-$version-setup"
    & $iscc /Qp "/DAppVersion=$version" "/DOutputBaseName=$outBase" "$PSScriptRoot\installer\polyvault.iss"
}
if ($LASTEXITCODE -ne 0) { throw "Inno Setup a échoué (code $LASTEXITCODE)" }

Get-Item "$root\dist\$outBase.exe"
