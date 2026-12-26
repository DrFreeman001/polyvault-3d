# Compile PolyVaultThumbProvider.dll (x64 native Win32 COM IThumbnailProvider)
# Builds in $env:TEMP so zero workspace paths are embedded into the output DLL.
$ErrorActionPreference = 'Stop'

$root = Split-Path $PSScriptRoot -Parent
$src = Join-Path $root 'windows\thumb_provider.cpp'
if (-not (Test-Path $src)) {
    throw "Source introuvable : $src"
}

$vcvarsCandidates = @(
    'C:\Program Files (x86)\Microsoft Visual Studio\18\BuildTools\VC\Auxiliary\Build\vcvars64.bat',
    'C:\Program Files\Microsoft Visual Studio\2022\BuildTools\VC\Auxiliary\Build\vcvars64.bat',
    'C:\Program Files\Microsoft Visual Studio\2022\Community\VC\Auxiliary\Build\vcvars64.bat',
    'C:\Program Files (x86)\Microsoft Visual Studio\2022\BuildTools\VC\Auxiliary\Build\vcvars64.bat'
)
$vcvars = $vcvarsCandidates | Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $vcvars) {
    throw "MSVC vcvars64.bat introuvable. Installez Visual Studio Build Tools C++."
}

$tempBuild = Join-Path $env:TEMP 'pv_thumb_build'
New-Item -ItemType Directory -Force $tempBuild | Out-Null
Copy-Item -Force $src (Join-Path $tempBuild 'thumb_provider.cpp')

$cmdScript = Join-Path $tempBuild 'compile.cmd'
@"
@echo off
call "$vcvars" >nul
if errorlevel 1 exit /b 1
cd /d "$tempBuild"
cl.exe /nologo /O2 /EHsc /LD /Brepro /DUNICODE /D_UNICODE thumb_provider.cpp /link /PDB:NONE ole32.lib shell32.lib gdiplus.lib user32.lib gdi32.lib advapi32.lib shlwapi.lib /OUT:PolyVaultThumbProvider.dll
"@ | Set-Content -Path $cmdScript -Encoding ASCII

& cmd.exe /c $cmdScript
if ($LASTEXITCODE -ne 0) {
    throw "Échec de compilation MSVC pour PolyVaultThumbProvider.dll (code $LASTEXITCODE)"
}

$outDir = Join-Path $root 'build\win_thumb'
New-Item -ItemType Directory -Force $outDir | Out-Null
$outDll = Join-Path $outDir 'PolyVaultThumbProvider.dll'
Copy-Item -Force (Join-Path $tempBuild 'PolyVaultThumbProvider.dll') $outDll

Get-Item $outDll
