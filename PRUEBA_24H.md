# Prueba real de 24 h — qué pasa si falla algo

## Importante: el Arduino (firmware V2) NO es autónomo
Todo el control (termostato, pH, dosificación, OD) corre en Python en la laptop. El Arduino solo ejecuta
lo que la PC le manda y, si pasan **10 s sin comandos**, apaga **todos los relés** (watchdog), aunque siga
con energía. Por eso, si la laptop se **suspende/duerme/apaga**: relés apagados, sin registro en la BD y
SCADA en OFFLINE a los ~25 s. Para la prueba, **la laptop no debe suspenderse nunca**.

## Comandos para que la laptop no se suspenda (CMD como administrador, conectada a corriente)
```
powercfg /change standby-timeout-ac 0
powercfg /change hibernate-timeout-ac 0
powercfg /change monitor-timeout-ac 15
powercfg /hibernate off
powercfg /setacvalueindex SCHEME_CURRENT SUB_BUTTONS LIDACTION 0
powercfg /setacvalueindex SCHEME_CURRENT 2a737441-1930-4402-8d77-b2bebba308a3 48e6b7a6-50f5-4782-a5d4-53bb8f07e226 0
powercfg /setactive SCHEME_CURRENT
```
(0 = nunca; cerrar la tapa no hace nada; USB sin suspensión selectiva.) Además: Administrador de dispositivos →
puerto COM → Administración de energía → desmarcar "Permitir que el equipo apague este dispositivo",
y pausar Windows Update para evitar reinicios automáticos.

## Lo que ya hace la app (v. de este commit)
- **Reconexión automática** del COM cada 5 s si se desconecta el cable / se reinicia el Arduino. Sin ventanas emergentes.
- **Eventos en el SCADA** (tabla `eventos`): "Serial perdido", "Serial reconectado", "Sin telemetría", "Telemetría restablecida".
- **Ya no guarda datos viejos como en vivo**: si pasan >15 s sin lectura nueva, no controla ni inserta en la BD (antes repetía la última lectura cada 5 s y el SCADA se veía "ONLINE" con valores congelados).
- **Si cae internet / la BD**: cada lectura va a `respaldo_bioreactor/pendientes.csv` y se sube sola, con su hora original, cuando la BD responde. Si la app se cierra con pendientes, se suben al abrirla de nuevo.
- **Evita que Windows suspenda** la laptop mientras la app corre.
- `3_iniciar_app.bat` reinicia la app si se cierra por error.

Protecciones agregadas en la versión 2026-11-29:
- Sensor de temperatura o pH desconectado (lectura 0.00): se apaga el calefactor / se bloquea el NaOH.
- Sin telemetría por más de 15 s: calefactor apagado.
- Los avisos automáticos ya no detienen el ciclo de control.

Con el ejecutable usa `escritorio/preparar_equipo_24h.bat` (incluye también los ajustes con batería).

## Preparación del equipo (una vez)
1. Conectar a la corriente; **UPS** recomendada.
2. Aplicar los comandos de arriba.
3. Arranque automático tras apagón: poner un acceso directo a `3_iniciar_app.bat` en `shell:startup`
   (la app pedirá login; el cultivo no se reanuda solo).

## Antes de dejarlo 24 h
- Dejar la ventana de la app a la vista y revisar `Diagnóstico del equipo` al inicio.
- Probar: desconectar el USB 30 s → debe aparecer "Serial perdido/reconectado" en eventos y seguir registrando.
- Probar: apagar el WiFi 2 min → al volver, la gráfica del SCADA no debe tener hueco.
- Respaldo adicional en un solo comando: `respaldo_bioreactor/` guarda lo pendiente; no se versiona en git.

## Pendiente (no implementado)
- Autonomía en firmware (termostato/agitador/aire que sigan si la PC falla): hoy V2 apaga todo a los 10 s. Opción futura con `#define` desactivado por defecto.

## Ejecutable de escritorio (Windows y macOS)
Pestaña **Actions** → "Compilar app de escritorio" → **Run workflow**. Al terminar (~5 min) descarga
`Bioreactor-Windows` o `Bioreactor-macOS` (macOS = Apple Silicon). Descomprime y, **junto al ejecutable**
(`Bioreactor.exe` / `Bioreactor.app`), crea tu `.env` a partir de `.env.example` (datos de la BD y `DB_SSL_CA=isrgrootx1.pem`).
`parametros_proceso.json` y `respaldo_bioreactor/` también se crean en esa carpeta.
- Windows: SmartScreen puede avisar ("más información → ejecutar de todos modos"). Driver USB del Arduino/CH340 si hace falta.
- macOS: sin firmar; la primera vez, clic derecho → Abrir (o `xattr -cr Bioreactor.app`).

## Reporte del cultivo (Excel + PDF)

Al terminar la cosecha (etapa `DONE`) la app genera sola `reportes/Reporte_cultivo_AAAAMMDD_HHMM.xlsx` y `.pdf`; el botón **Generar Reporte** lo hace en cualquier momento (con los datos hasta ese instante). Contiene resumen y evaluación (inducción, cosecha, % de tiempo en rango de temperatura y pH, huecos de datos, paros), gráficas con las etapas marcadas, datos completos, eventos, parámetros usados y calibración. Los datos salen de la BD (más lo pendiente en `respaldo_bioreactor`); si la BD no responde, el reporte lo indica. El registro del cultivo vive en `cultivo_actual.json`, así que el reporte se puede generar aunque la app se reinicie.
