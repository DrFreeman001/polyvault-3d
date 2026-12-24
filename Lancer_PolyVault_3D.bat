@echo off
title PolyVault 3D - Bibliotheque 3D Multi-Disques
cd /d "%~dp0"
if exist "C:\Python314\python.exe" (
    "C:\Python314\python.exe" "%~dp0polyvault.py" %*
) else (
    py -3 "%~dp0polyvault.py" %*
)
if errorlevel 1 pause
