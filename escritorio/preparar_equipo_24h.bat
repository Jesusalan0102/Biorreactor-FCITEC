@echo off
rem Prepara ESTE equipo para la prueba de 24 h: que no se suspenda, no hiberne, no apague el USB
rem y limita los reinicios por Windows Update. Ejecutar UNA vez, con clic derecho > Ejecutar como administrador.
net session >nul 2>&1
if errorlevel 1 (
    echo Este script necesita permisos de administrador.
    echo Clic derecho sobre el archivo ^> Ejecutar como administrador.
    pause
    exit /b 1
)
echo.
echo === Energia (con corriente y con bateria) ===
set FALLOS=0
rem Nunca suspender ni hibernar. "ac" = con corriente, "dc" = con bateria (si se va la luz o se
rem desconecta el cargador). En equipos de escritorio los ajustes "dc" no tienen efecto.
for %%M in (ac dc) do (
    powercfg /change standby-timeout-%%M 0 || set FALLOS=1
    powercfg /change hibernate-timeout-%%M 0 || set FALLOS=1
    powercfg /change disk-timeout-%%M 0 || set FALLOS=1
    powercfg /change monitor-timeout-%%M 15 || set FALLOS=1
)
powercfg /hibernate off
rem Tapa, boton de encendido y de suspension: no hacer nada. USB sin suspension selectiva.
for %%V in (setacvalueindex setdcvalueindex) do (
    powercfg /%%V SCHEME_CURRENT SUB_BUTTONS LIDACTION 0
    powercfg /%%V SCHEME_CURRENT SUB_BUTTONS PBUTTONACTION 0
    powercfg /%%V SCHEME_CURRENT SUB_BUTTONS SBUTTONACTION 0
    powercfg /%%V SCHEME_CURRENT 2a737441-1930-4402-8d77-b2bebba308a3 48e6b7a6-50f5-4782-a5d4-53bb8f07e226 0
)
powercfg /setactive SCHEME_CURRENT || set FALLOS=1
if "%FALLOS%"=="1" (
    echo.
    echo ATENCION: algun comando de energia fallo. Revisa los mensajes de arriba.
) else (
    echo Energia configurada.
)
echo.
echo Comprobacion de suspension: los dos ultimos valores deben ser 0x00000000
powercfg /query SCHEME_CURRENT SUB_SLEEP STANDBYIDLE
echo.
echo === Windows Update: no reiniciar solo con una sesion abierta ===
reg add "HKLM\SOFTWARE\Policies\Microsoft\Windows\WindowsUpdate\AU" /v NoAutoRebootWithLoggedOnUsers /t REG_DWORD /d 1 /f >nul
echo.
choice /c SN /m "Iniciar el Bioreactor automaticamente al abrir sesion en este equipo"
if errorlevel 2 goto fin
powershell -NoProfile -Command "$s=(New-Object -ComObject WScript.Shell).CreateShortcut([Environment]::GetFolderPath('Startup')+'\Bioreactor.lnk'); $s.TargetPath='%~dp0iniciar_bioreactor.bat'; $s.WorkingDirectory='%~dp0'; $s.Save()"
echo Acceso directo creado en la carpeta de inicio.
:fin
echo.
echo Listo. Pendiente a mano: Administrador de dispositivos ^> Puertos COM ^> tu Arduino ^>
echo Administracion de energia ^> desmarcar "Permitir que el equipo apague este dispositivo".
echo Recomendado: UPS y no cerrar sesion de Windows.
echo.
echo IMPORTANTE: el ajuste anterior NO garantiza que Windows Update no reinicie.
echo En la ventana que se abre ahora, elige "Pausar actualizaciones" por 1 semana
echo e instala antes cualquier reinicio pendiente.
start ms-settings:windowsupdate
pause
