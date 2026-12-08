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
:inicio
echo [%date% %time%] Iniciando Bioreactor.exe>> reinicios.log
start /wait "" "Bioreactor.exe"
echo [%date% %time%] La app se cerro (codigo %errorlevel%). Reinicio en 10 s>> reinicios.log
echo [%date% %time%] La app se cerro. Reiniciando en 10 s... (cierra esta ventana para detener)
timeout /t 10 /nobreak >nul
goto inicio
