@echo off
title Probar llaves de eBay
setlocal enabledelayedexpansion
cd /d "%~dp0"

if not exist .env (
  echo.
  echo   No encuentro el archivo .env.
  echo   Abre KartonBarato.bat, guarda tus llaves en Ajustes, y vuelve aqui.
  echo.
  pause
  exit /b 1
)

for /f "usebackq eol=# tokens=1,* delims==" %%A in (".env") do (
  if /i "%%A"=="EBAY_CLIENT_ID" set "APPID=%%B"
  if /i "%%A"=="EBAY_CLIENT_SECRET" set "CERT=%%B"
)

if "!APPID!"=="" goto faltan
if "!CERT!"=="" goto faltan

echo.
echo   Preguntandole a eBay directamente, sin pasar por KartonBarato.
echo   App ID: !APPID!
echo.
curl -s -X POST https://api.ebay.com/identity/v1/oauth2/token -u "!APPID!:!CERT!" -H "Content-Type: application/x-www-form-urlencoded" -d "grant_type=client_credentials" -d "scope=https://api.ebay.com/oauth/api_scope" > respuesta_ebay.txt

findstr /C:"access_token" respuesta_ebay.txt >nul
if not errorlevel 1 (
  echo   RESULTADO: las llaves SIRVEN. eBay entrego un token.
  echo   Si KartonBarato aun las rechaza, cierra y vuelve a abrir KartonBarato.bat.
  goto fin
)
findstr /C:"invalid_client" respuesta_ebay.txt >nul
if not errorlevel 1 (
  echo   RESULTADO: eBay rechaza las llaves ^(invalid_client^).
  echo   No es problema del programa: es la cuenta o el keyset.
  echo   Revisa en developer.ebay.com que el keyset de produccion
  echo   este habilitado y que el Cert ID sea el vigente.
  goto fin
)
echo   RESULTADO: respuesta inesperada. Esto dijo eBay:
type respuesta_ebay.txt
goto fin

:faltan
echo.
echo   Faltan llaves en .env. Abre KartonBarato.bat y guardalas en Ajustes.

:fin
echo.
echo   ^(El detalle quedo en respuesta_ebay.txt, borralo cuando termines.^)
echo.
pause
