@echo off
rem Inicia Bioreactor.exe y lo REINICIA solo si se cierra o falla (prueba de 24 h).
rem Para detenerlo de verdad: cierra esta ventana negra.
cd /d "%~dp0"
if not exist "Bioreactor.exe" (
    echo No encuentro Bioreactor.exe junto a este archivo.
    pause
    exit /b 1
)
if not exist ".env" (
    echo Falta el archivo .env junto al ejecutable. Copia .env.example como .env y rellenalo.
    pause
    exit /b 1
)
echo Bioreactor en marcha. NO cierres esta ventana ni hagas clic dentro de ella.
echo (Si la app se cierra sola, se vuelve a abrir en 10 s. El detalle esta en reinicios.log y bioreactor.log)
:inicio
echo [%date% %time%] Iniciando Bioreactor.exe>> reinicios.log
start /wait "" "Bioreactor.exe"
set CODIGO=%errorlevel%
if "%CODIGO%"=="3" (
    echo [%date% %time%] Ya habia otra copia abierta. Esta ventana se cierra.>> reinicios.log
    echo Ya hay otra copia del Bioreactor abierta. Esta ventana se cierra.
    timeout /t 5 /nobreak >nul
    exit /b 0
)
echo [%date% %time%] La app se cerro (codigo %CODIGO%). Reinicio en 10 s>> reinicios.log
echo [%date% %time%] La app se cerro. Reiniciando en 10 s... (cierra esta ventana para detener)
timeout /t 10 /nobreak >nul
goto inicio
