# Biorreactor FCITEC

Sistema de control y monitoreo para un biorreactor de mesa, inspirado
metodológicamente en Marinescu & Popescu (2018), *"Open-Source
bioreactor controller for bacterial protein expression"*
(PeerJ Preprints, doi:10.7287/peerj.preprints.27150v1), con mejoras de
autonomía, seguridad y trazabilidad descritas en `MEJORAS.md`.

## Arquitectura

```
[Arduino Mega/Uno]  <--serial-->  [controlfisicoV2.py]  <--MySQL-->  [monitoreoV2.py + web SCADA]
  codigotesisV3.ino      Dashboard de escritorio            Clever Cloud    Monitoreo remoto
  (control autónomo)     (CustomTkinter, login, P&ID)                       (FastAPI/Starlette)
```

- **Firmware (`codigotesisV3.ino`)**: lee pH, OD600 y temperatura;
  controla 6 relés (calefactor, bomba de pH, bomba de IPTG, bomba de
  cosecha, agitador, bomba de aire); ejecuta la máquina de etapas del
  cultivo de forma autónoma (no depende de que la PC esté conectada).
- **Control físico (`controlfisicoV2.py`)**: aplicación de escritorio
  con login (bcrypt + MySQL), diagrama P&ID animado, gráficas en vivo,
  calibración de sensores y paro de emergencia.
- **Monitoreo web (`monitoreoV2.py`)**: capa de acceso a datos para un
  SCADA web remoto sobre la misma base MySQL.

## Qué firmware usar

| Firmware | Compatible con `controlfisicoV2.py` | Notas |
|---|---|---|
| `codigotesisV2.ino` | **Sí — es el que debes cargar** | OD600 por Beer-Lambert (`-log10(V/V0)`, como el paper), blanco con `OD:BLANK`, sensor de flujo FL1 (`FLOW`, `WARNING:BOMBA_SIN_FLUJO`) y watchdog: apaga los relés si pasan 10 s sin comandos de la PC. |
| `codigotesisV3.ino` | **No (todavía)** | Pensado para control autónomo en el Arduino, pero la app de escritorio no le manda `START`, usa comandos que V3 ya no tiene (`OD:BLANK`, `FLOW`), V3 quita el watchdog y el sensor de flujo, y su telemetría de OD vuelve a la calibración lineal (el log está solo en `ODLOGGET`). Además la app y el firmware se estorbarían: la app reenvía los relés cada 5 s como override manual. Se puede adoptar cuando la app integre `START/STOP/STAGEGET` y V3 recupere esas funciones. |

## Control en la app de escritorio (cambios recientes)

- **Pulsos de bomba exactos:** una vigilancia cada 200 ms apaga las bombas de NaOH, IPTG y cosecha al cumplirse su tiempo (antes el apagado se revisaba cada 5 s y un pulso de ~1 s duraba hasta 5 s).
- **Filtro de 10 lecturas consecutivas** por encima del umbral antes de inducir con IPTG o cosechar (como el paper).
- **Clave maestra:** si `CLAVE_MAESTRA` no está definida, el acceso maestro queda deshabilitado; la contraseña ya no se imprime en consola.

## Mapeo de relés

| Relé | Pin Arduino | Actuador |
|---|---|---|
| 1 | 2 | Calefactor (HT1) |
| 2 | 3 | Bomba de pH (NaOH) |
| 3 | 4 | Bomba de IPTG |
| 4 | 5 | Bomba de cosecha |
| 5 | 6 | Agitador (M2) |
| 6 | 7 | Bomba de aire |

Otros pines: bus OneWire (temperatura) en el pin 8, pH en A1, OD600 en
A2. No hay botón de paro de emergencia físico cableado; el paro de
emergencia es por software (`STOP`/`RESUME` vía serial).

## Protocolo serial (9600 baudios)

### Telemetría automática (cada 1 s, sin solicitarla)
```
TEMP,PH,OD600
```
Ejemplo: `37.02,7.05,0.842`

### Comandos que ya existían (V2)
| Comando | Efecto |
|---|---|
| `RELE:n,ON` / `RELE:n,OFF` | Fuerza el relé n (1-6). Ahora es temporal: revierte a control automático a los 60 s. |
| `RAW` | Devuelve voltaje crudo de pH y OD600. |
| `CALGET` | Devuelve la calibración lineal actual (pH, OD, offset de temp). |
| `CAL:PH:slope,intercept` | Calibra pH: `pH = slope*V + intercept`. |
| `CAL:OD:slope,intercept` | Calibra OD600 lineal: `OD = slope*V + intercept`. |
| `CAL:TEMP:offset` | Offset aditivo de temperatura. |

### Comandos nuevos (V3)
| Comando | Efecto |
|---|---|
| `START` | Pasa de READY a GROWING; captura el blanco de OD600 (L0). |
| `STOP` | Paro de emergencia por software: apaga todo de inmediato. |
| `RESUME` | Reanuda tras un `STOP`. |
| `RESET` | Vuelve a READY para un nuevo lote (solo si no está en emergencia). |
| `BLANK` | Recaptura el blanco (L0) de OD600 sin reiniciar el lote. |
| `PING` | Heartbeat simple; responde `PONG`. |
| `STAGEGET` | Devuelve etapa actual, si ya se indujo con IPTG, y estado de emergencia. |
| `DOSISGET` | Devuelve el volumen total de NaOH dosificado (mL) en el lote actual. |
| `ODLOGGET` | Devuelve OD600 calculado por razón logarítmica (Beer-Lambert). |
| `CONFIGGET` | Devuelve todos los parámetros de proceso configurables. |
| `CONFIG:TEMP:x` | Setpoint de temperatura (°C). |
| `CONFIG:PHMIN:x` / `CONFIG:PHMAX:x` | Rango de pH objetivo. |
| `CONFIG:ODIND:x` | OD600 al que se dispara la inducción con IPTG (default 0.7, igual que el paper). |
| `CONFIG:ODCOS:x` | OD600 al que se dispara la cosecha (default 2.0, igual que el paper). |
| `CONFIG:DOSISUL:x` | Volumen inicial de cada dosis de NaOH (µL). |
| `CONFIG:IPTGMS:x` | Duración del pulso de la bomba de IPTG (ms). |
| `CONFIG:HARVESTMIN:x` | Duración de la bomba de cosecha (minutos). |
| `CONFIG:FLOWPH:x` | Caudal calibrado de la bomba de pH (µL/s). |

## Seguridad

- **Paro de emergencia por software**: el comando `STOP` apaga todo de
  inmediato y bloquea el control automático hasta un `RESUME`. No hay
  botón físico cableado en este montaje.
- **Failsafe de override manual**: cualquier `RELE:n,ON/OFF` expira a
  los 60 segundos y el relé vuelve a control automático, para que una
  prueba manual olvidada (o una PC que se cuelga a media prueba) no
  deje una bomba o el calefactor encendidos indefinidamente.
- **Autonomía**: el ciclo completo del cultivo (calentamiento,
  dosificación de pH, inducción, cosecha) corre en el Arduino. Si se
  pierde la conexión serial/PC/BD, el cultivo sigue controlado.

## Ver también

- `MEJORAS.md` — bitácora de mejoras, priorizadas, con estado de cada
  una y pasos pendientes.
- `respaldo_local.py` — respaldo local en CSV cuando MySQL no responde.
- `migraciones.sql` — cambios de esquema para registrar etapa y dosis.

## Límites de sensores y reanudación remota

**Un límite excedido ya no apaga el equipo.** Antes, superar la temperatura máxima disparaba un paro de
emergencia que apagaba todos los relés. Ahora (`control_limites.py`) cada límite es una alarma ON/OFF con
histéresis que solo inhibe el actuador asociado; agitación, aireación y bombas siguen funcionando:

| Límite | Acción mientras está excedido | Se libera cuando |
|---|---|---|
| Temperatura máxima | Calefactor (relé 1) apagado | temperatura ≤ máximo − rearme |
| pH máximo | Pulso de NaOH en curso cortado | pH ≤ máximo − rearme |

El LED **ALARMA** se enciende, la etapa muestra `⚠ TEMP ALTA` / `⚠ pH ALTO` y se registra **un** evento al
activarse y **uno** al liberarse (visible también en el SCADA web). Los rearmes se ajustan en
*Parámetros → Control*. El paro de emergencia (botón local o SCADA web) sigue funcionando igual.

**Calefactor: ON/OFF o PID digital.** *Parámetros → Control → Calefactor*, modo `0` = ON/OFF con
histéresis (valor por defecto, comportamiento de siempre) o `1` = PID digital con salida proporcional en
el tiempo. Las ganancias por defecto son solo un punto de partida: **sintonízalas con agua antes de un
cultivo**. Con relé mecánico usa una ventana larga (≥ 60 s) para no desgastarlo.

**Reanudar desde el SCADA web.** La orden viaja por la BD (`comando_reanudar`) y la PC la ejecuta en ≤ 3 s;
mientras tanto el panel muestra `EMERGENCIA · REANUDANDO…` y deja de decir `EMERGENCIA` solo cuando la PC
confirma. Las órdenes remotas ya no abren ventanas emergentes en la PC (eran modales y congelaban la cola
que procesa las órdenes de la BD hasta que alguien pulsara «Aceptar»).

## Diagnóstico y control remoto desde el SCADA web

La app de escritorio publica cada ~5 s su estado en la tabla `estado_proceso` (etapa, NaOH dosificado,
voltaje crudo de pH y OD, blanco de OD guardado en el Arduino y la lista de parámetros con su rango) y lee
cada ~3 s las órdenes pendientes de `ordenes_remotas`. Las dos tablas se crean solas al abrir la app
(`ordenes_remotas.py`) y también están en `schema_bd.sql`.

Desde el SCADA (`/`) puedes:
- **Ver** el diagnóstico: alertas, etapa, pH/NaOH, bomba de OD y flujo, sensor de temperatura, calibración vigente y bitácora filtrada.
- **Cambiar parámetros** de dosificación, control y flujo. La web solo deja la orden; la app la valida con sus
  propios rangos (`ESQUEMA_PARAMETROS`), la aplica y la guarda en `parametros_proceso.json` de esa PC. Una orden
  que no se ejecuta en 15 min caduca.
- **Rehabilitar la dosificación de NaOH** tras rellenar el depósito (si no, una vez bloqueada solo se levantaba cuando el pH subía solo).

Quien tenga sesión en el SCADA puede cambiar estos parámetros. El paro de emergencia sigue funcionando igual.
La app hace un `RAW` cada 15 s y un `CALGET` cada 60 s al Arduino para poder mostrar el voltaje de OD y el blanco
(no lo hace con la ventana de calibración abierta).

### Calibración y pruebas desde el SCADA web

El panel «CALIBRACIÓN Y PRUEBAS» repite lo que hace la ventana «Calibración de Sensores» y «Iniciar Cultivo» de la
app de escritorio: pH de 2 puntos, OD600 (blanco + muestra), offset de temperatura, prueba de bombas, caudal y K del
sensor de flujo. La web solo deja órdenes en `ordenes_remotas`; la app lee el voltaje, calcula con los mismos límites
que la ventana (separación mínima de voltaje, slope máximo 50, offset máximo 10 °C) y aplica. Sigue siendo necesario
que alguien ponga físicamente el sensor en cada buffer o muestra. La conexión del puerto COM es local y no se controla
desde la web.
