@echo off
title KartonBarato
cd /d "%~dp0"

where python >nul 2>&1
if errorlevel 1 (
  echo.
  echo   No encuentro Python. Instalalo desde https://www.python.org/downloads/
  echo   y marca la casilla "Add python.exe to PATH" al instalar.
  echo.
  pause
  exit /b 1
)

if not exist .venv\Scripts\python.exe (
  echo.
  echo   Primera vez: preparando el programa. Tarda un minuto y solo pasa una vez.
  echo.
  python -m venv .venv
  .venv\Scripts\python.exe -m pip install -q -r requirements.txt
  if errorlevel 1 (
    echo   Fallo la instalacion. Revisa tu conexion a internet y vuelve a abrir este archivo.
    pause
    exit /b 1
  )
)

echo.
echo   Abriendo el panel en tu navegador. Deja esta ventana abierta mientras quieras
echo   que vigile; para detenerlo, cierrala.
echo.
.venv\Scripts\python.exe -m flipwatch web
pause
