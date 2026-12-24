@echo off
title PolyVault 3D - Universal Multi-Drive 3D Model Library
cd /d "%~dp0"
if exist "C:\Python314\python.exe" (
    "C:\Python314\python.exe" "%~dp0polyvault.py" %*
) else (
    py -3 "%~dp0polyvault.py" %*
)
if errorlevel 1 pause
