"""
ordenes_remotas.py - Órdenes que llegan desde el SCADA web y estado que la app publica para él.

Sin dependencias de Tkinter: la app de escritorio (controlfisicoV2.py) llama a estas funciones y las
pruebas las ejecutan con una "app" simulada. Todo el acceso a la base recibe la conexión ya abierta.

Flujo:
  1. La app publica cada ~5 s su estado en la tabla estado_proceso (etapa, NaOH, voltaje crudo de OD,
     blanco guardado en el Arduino, y la lista de parámetros editables con su valor actual y su rango).
  2. El SCADA web lee esa fila y arma el formulario con ella; al enviar un cambio inserta una fila en
     ordenes_remotas (tipo PARAM o CMD, estado 'pendiente').
  3. La app lee las órdenes pendientes cada ~3 s, las valida OTRA VEZ con sus propios rangos (no confía
     en la web), las aplica y las marca 'aplicada' o 'rechazada' con el motivo.
"""
import json
import time
from datetime import datetime, timedelta

# Una orden más vieja que esto no se ejecuta (la app estuvo apagada o sin internet): evita que un
# cambio pedido hace horas se aplique por sorpresa al reconectar.
EDAD_MAX_ORDEN_S = 15 * 60

COMANDOS = {
    "DESBLOQUEAR_NAOH": "Rehabilitar la dosificación de NaOH tras rellenar el depósito",
    "INICIAR_CULTIVO": "Iniciar el cultivo (etapa READY → GROWING)",
    "CAL_LEER_PH": "Leer el voltaje del sensor de pH en el buffer 1 o 2",
    "CAL_BLANCO_OD": "Capturar el blanco del OD600 (OD:BLANK)",
    "CAL_LEER_OD2": "Leer el voltaje del OD600 con la muestra de referencia",
    "CAL_APLICAR_PH": "Calcular y aplicar la calibración de pH de 2 puntos",
    "CAL_APLICAR_OD": "Calcular y aplicar la calibración de OD600",
    "CAL_APLICAR_TEMP": "Calcular y aplicar el offset de temperatura",
    "BOMBA_PROBAR": "Probar una bomba durante N segundos",
    "BOMBA_CAUDAL": "Aplicar el caudal medido de una bomba",
    "BOMBA_K": "Calibrar K (pulsos por litro) del sensor de flujo",
}

# Mismos umbrales que la ventana de calibración de la app de escritorio (y que el firmware).
VOLTAJE_MIN_SEPARACION = 0.05
SLOPE_SOSPECHOSO = 50.0
OFFSET_TEMP_SOSPECHOSO = 10.0
MUESTRAS_POR_PUNTO = 6
INTERVALO_MUESTRA_MS = 400

DDL_ESTADO = """
CREATE TABLE IF NOT EXISTS estado_proceso (
  id                  INT PRIMARY KEY,
  actualizado         DATETIME NOT NULL,
  etapa               VARCHAR(20) NULL,
  emergencia          TINYINT(1) NOT NULL DEFAULT 0,
  naoh_total_ml       FLOAT NULL,
  naoh_bloqueada      TINYINT(1) NOT NULL DEFAULT 0,
  naoh_pulso_ml       FLOAT NULL,
  naoh_pulsos_seguidos INT NULL,
  iptg_total_ml       FLOAT NULL,
  iptg_completado     TINYINT(1) NOT NULL DEFAULT 0,
  v_ph                FLOAT NULL,
  v_od                FLOAT NULL,
  raw_ts              DATETIME NULL,
  od_v0               FLOAT NULL,
  blanco_ts           DATETIME NULL,
  version_app         VARCHAR(60) NULL,
  parametros          MEDIUMTEXT NULL,
  calibracion         MEDIUMTEXT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
"""

DDL_ORDENES = """
CREATE TABLE IF NOT EXISTS ordenes_remotas (
  id          INT AUTO_INCREMENT PRIMARY KEY,
  tipo        VARCHAR(10)  NOT NULL,
  clave       VARCHAR(100) NOT NULL,
  valor       VARCHAR(100) NULL,
  usuario     VARCHAR(50)  NULL,
  creada      DATETIME     NOT NULL,
  estado      VARCHAR(12)  NOT NULL DEFAULT 'pendiente',
  respuesta   VARCHAR(255) NULL,
  procesada   DATETIME     NULL,
  INDEX idx_ordenes_estado (estado, id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
"""


def asegurar_tablas(conn):
    """Crea las dos tablas si no existen (seguro de repetir)."""
    with conn.cursor() as cur:
        cur.execute(DDL_ESTADO)
        cur.execute(DDL_ORDENES)
        # Instalaciones anteriores: la tabla ya existía sin la columna de calibración.
        try:
            cur.execute("ALTER TABLE estado_proceso ADD COLUMN calibracion MEDIUMTEXT NULL")
        except Exception as e:
            if not (getattr(e, "args", None) and e.args[0] == 1060):      # 1060 = la columna ya existe
                raise
    conn.commit()


# --------------------------------------------------------------------------- estado publicado
def lista_parametros(app, esquema):
    """Parámetros editables con su valor actual, para que la web arme el formulario.
    El esquema (rangos, unidades, etiquetas) sale de ESQUEMA_PARAMETROS de la app: una sola fuente."""
    salida = []
    for pestana, grupo, etiqueta, unidad, ruta, minimo, maximo, entero in esquema:
        try:
            valor = app._get_param(ruta)
        except Exception:
            continue
        salida.append({
            "clave": ruta, "pestana": pestana, "grupo": grupo, "etiqueta": etiqueta,
            "unidad": unidad, "min": minimo, "max": maximo, "entero": bool(entero), "valor": valor,
        })
    return salida


def _a_fecha(ts):
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S") if ts else None


def construir_estado(app, esquema, ahora_tijuana, version=None, bombas=None):
    """Foto del estado de la app. Se arma en el hilo de la GUI (lee dicts que ella misma modifica)."""
    ph = app._ph_estado
    ip = app._iptg_estado
    with app.raw_lock:
        raw = app.ultimo_raw
        blanco = app.ultimo_blank_od
    estado = {
        "actualizado": ahora_tijuana.strftime("%Y-%m-%d %H:%M:%S"),
        "etapa": app.etapa,
        "emergencia": 1 if app.emergencia else 0,
        "naoh_total_ml": round(float(ph.get("total_naoh_ml", 0.0)), 3),
        "naoh_bloqueada": 1 if ph.get("bloqueado") else 0,
        "naoh_pulso_ml": round(float(ph.get("volumen_actual_ml", 0.0)), 3),
        "naoh_pulsos_seguidos": int(ph.get("dosis_consecutivas", 0)),
        "iptg_total_ml": round(float(ip.get("total_ml", 0.0)), 3),
        "iptg_completado": 1 if ip.get("completado") else 0,
        "v_ph": raw[0] if raw else None,
        "v_od": raw[1] if raw else None,
        "raw_ts": _a_fecha(raw[2]) if raw else None,
        "od_v0": blanco[0] if blanco else None,
        "blanco_ts": _a_fecha(blanco[1]) if blanco else None,
        "version_app": version,
        "calibracion": json.dumps(construir_calibracion(app, bombas or {}), ensure_ascii=False),
    }
    return estado


def firma_parametros(parametros):
    return json.dumps(parametros, sort_keys=True, ensure_ascii=False)


def publicar_estado(conn, estado, parametros_json=None):
    """UPSERT de la fila única id = 1. 'parametros_json' solo se escribe cuando cambió (o cada
    cierto tiempo): son ~8 KB y no vale la pena mandarlos cada 5 s."""
    columnas = [k for k in estado]
    valores = [estado[k] for k in columnas]
    if parametros_json is not None:
        columnas.append("parametros")
        valores.append(parametros_json)
    nombres = ", ".join(f"`{c}`" for c in columnas)
    marcas = ", ".join(["%s"] * len(columnas))
    actualiza = ", ".join(f"`{c}` = VALUES(`{c}`)" for c in columnas)
    with conn.cursor() as cur:
        cur.execute(
            f"INSERT INTO estado_proceso (id, {nombres}) VALUES (1, {marcas}) "
            f"ON DUPLICATE KEY UPDATE {actualiza}",
            valores,
        )
    conn.commit()


# --------------------------------------------------------------------------- órdenes
def leer_pendientes(conn, limite=10):
    with conn.cursor() as cur:
        cur.execute(
            "SELECT id, tipo, clave, valor, usuario, creada FROM ordenes_remotas "
            "WHERE estado = 'pendiente' ORDER BY id ASC LIMIT %s", (limite,))
        filas = cur.fetchall()
    # Las filas pueden venir como dict (DictCursor) o como tupla (cursor por defecto).
    salida = []
    for f in filas:
        if isinstance(f, dict):
            salida.append(f)
        else:
            salida.append(dict(zip(("id", "tipo", "clave", "valor", "usuario", "creada"), f)))
    return salida


def marcar(conn, resultados, ahora_tijuana):
    """resultados: lista de (id, estado, respuesta)."""
    if not resultados:
        return
    sello = ahora_tijuana.strftime("%Y-%m-%d %H:%M:%S")
    with conn.cursor() as cur:
        for oid, estado, respuesta in resultados:
            cur.execute(
                "UPDATE ordenes_remotas SET estado = %s, respuesta = %s, procesada = %s WHERE id = %s",
                (estado, (respuesta or "")[:250], sello, oid))
    conn.commit()


def _convertir(texto, entero):
    texto = str(texto).strip().replace(",", ".")
    val = float(texto)
    if val != val or val in (float("inf"), float("-inf")):
        raise ValueError("no finito")
    if entero:
        if val != int(val):
            raise ValueError("debe ser entero")
        return int(val)
    return val


# --------------------------------------------------------------------------- calibración remota
def _cal(app):
    """Estado de la calibración hecha desde la web (voltajes leídos, lectura en curso, último mensaje)."""
    if not hasattr(app, "_cal_remota"):
        app._cal_remota = {"ph1": None, "ph2": None, "od_blank": None, "od2": None,
                           "lectura": None, "mensaje": ""}
    return app._cal_remota


def hay_actividad(app):
    """True mientras haya una lectura de voltaje o una prueba de bomba en curso (se publica más seguido)."""
    c = _cal(app)
    p = getattr(app, "_prueba_bomba", None)
    return bool(c["lectura"]) or bool(p and not p.get("terminada"))


def construir_calibracion(app, bombas):
    """Lo que la web necesita para su panel de calibración (JSON chico, se publica en cada ciclo)."""
    c = _cal(app)
    vig = app.calibracion_actual
    with app.datos_lock:
        temp = app.ultimos_datos[0] if app.ultimos_datos else None
    p = getattr(app, "_prueba_bomba", None)
    prueba = None
    if p:
        prueba = {
            "num": p["num"], "segundos": p["segundos"],
            "restante": round(max(0.0, (p["fin"] or 0) - time.time()), 1) if p["fin"] else 0,
            "terminada": bool(p["terminada"]), "cancelada": bool(p["cancelada"]), "pulsos": p["pulsos"],
        }
    cfg = app.flujo_cfg
    k_ml = cfg["pulsos_por_litro"] / 1000.0
    lista = []
    for num, (nombre, cfg_attr, _) in bombas.items():
        lista.append({"num": num, "nombre": nombre,
                      "caudal": round(float(getattr(app, cfg_attr)["flujo_bomba_ml_s"]), 4),
                      "con_sensor": num in cfg["bombas_con_sensor"]})
    ph, od, tp = vig.get("ph", {}), vig.get("od", {}), vig.get("temp", {})
    return {
        "serial": bool(app.serial and app.serial.is_open),
        "ventana_local": bool(app._calibracion_abierta()),
        "temp_actual": temp,
        "vigente": {"ph": [ph.get("slope"), ph.get("intercept")],
                    "od": [od.get("slope"), od.get("intercept")], "temp": tp.get("offset")},
        "ph1": c["ph1"], "ph2": c["ph2"], "od_blank": c["od_blank"], "od2": c["od2"],
        "lectura": c["lectura"], "mensaje": c["mensaje"],
        "flujo": {"k_pulsos_litro": cfg["pulsos_por_litro"], "pulsos_por_ml": round(k_ml, 3),
                  "validado": bool(cfg["sensor_validado"])},
        "bombas": lista, "prueba": prueba,
    }


def cerrar_prueba(app, bombas):
    """Cuando termina una prueba de bomba hecha desde la web, valida el sensor de flujo igual que la
    ventana de calibración (que solo corre si está abierta). Seguro de repetir."""
    p = getattr(app, "_prueba_bomba", None)
    if not p or not p["terminada"] or p["cancelada"] or p.get("_cerrada") or app._calibracion_abierta():
        return
    p["_cerrada"] = True
    cfg = app.flujo_cfg
    if p["num"] in cfg["bombas_con_sensor"] and p["pulsos"] is not None:
        cfg["sensor_validado"] = p["pulsos"] >= cfg["min_pulsos_validacion"]
        app.guardar_parametros()


def _muestrear(app, destino, canal, texto):
    """Promedia MUESTRAS_POR_PUNTO lecturas de voltaje crudo SIN bloquear la GUI (cadena de after)."""
    c = _cal(app)
    muestras = []
    c["lectura"] = {"que": destino, "hechas": 0, "total": MUESTRAS_POR_PUNTO}

    def pedir(restantes):
        try:
            app.solicitar_raw()
            app.after(INTERVALO_MUESTRA_MS, lambda: revisar(restantes))
        except Exception:
            c["lectura"] = None

    def revisar(restantes):
        try:
            with app.raw_lock:
                raw = app.ultimo_raw
            if raw and time.time() - raw[2] < 1.5:
                muestras.append(raw[canal])
            c["lectura"]["hechas"] += 1
            if restantes > 1:
                pedir(restantes - 1)
                return
            c["lectura"] = None
            if muestras:
                c[destino] = sum(muestras) / len(muestras)
                c["mensaje"] = f"{texto}: {c[destino]:.4f} V (promedio de {len(muestras)} lecturas)"
            else:
                c["mensaje"] = f"{texto}: SIN DATOS, el Arduino no respondió. Verifica la conexión."
            app._publicar_estado_ahora()
        except Exception:
            c["lectura"] = None

    pedir(MUESTRAS_POR_PUNTO)


def _comprobar_calibracion(app, texto):
    """Rechazo común a las órdenes de calibración que usan el Arduino. None si todo bien."""
    if app.emergencia:
        return "Hay un paro de emergencia activo."
    if not (app.serial and app.serial.is_open):
        return "El Arduino no está conectado en la app de escritorio."
    if app._calibracion_abierta():
        return "La ventana de calibración está abierta en la PC del laboratorio: ciérrala para calibrar desde la web."
    if _cal(app)["lectura"]:
        return "Hay una lectura de voltaje en curso; espera unos segundos."
    return None


def _numeros(valor, cuantos, vacio_ok=()):
    """Parte 'a;b' en números. Un campo vacío es None solo si su posición está en vacio_ok."""
    trozos = str(valor if valor is not None else "").split(";")
    if len(trozos) != cuantos:
        raise ValueError("faltan datos")
    salida = []
    for i, t in enumerate(trozos):
        t = t.strip().replace(",", ".")
        if t == "" and i in vacio_ok:
            salida.append(None)
            continue
        v = float(t)
        if v != v or v in (float("inf"), float("-inf")):
            raise ValueError("no finito")
        salida.append(v)
    return salida


def _guardar_cal(app, sensor, slope, intercept, notas):
    app._en_hilo_bd(app.guardar_calibracion_bd, sensor, slope, intercept, notas=notas)
    app.after(500, app.solicitar_calibracion_actual)


def _comando_calibracion(app, clave, valor, usuario, bombas):
    """Órdenes CMD de calibración, pruebas de bomba e inicio de cultivo. Devuelve (estado, respuesta, evento)."""
    import math
    c = _cal(app)
    rech = lambda t: ("rechazada", t, None)
    web = f"(orden de {usuario} desde el SCADA web)"

    if clave == "INICIAR_CULTIVO":
        if app.emergencia:
            return rech("Hay un paro de emergencia activo.")
        if app.etapa != "READY":
            return rech(f"Solo se puede iniciar con la etapa en READY (ahora: {app.etapa}).")
        app.iniciar_cultivo(silencioso=True)
        return ("aplicada", "Cultivo iniciado: etapa GROWING.", f"Cultivo iniciado {web}")

    if clave in ("CAL_LEER_PH", "CAL_LEER_OD2", "CAL_BLANCO_OD", "CAL_APLICAR_PH", "CAL_APLICAR_OD", "CAL_APLICAR_TEMP"):
        error = _comprobar_calibracion(app, clave)
        if error:
            return rech(error)

    if clave == "CAL_LEER_PH":
        try:
            (punto,) = _numeros(valor, 1)
        except ValueError:
            return rech("Punto de pH no válido.")
        if punto not in (1, 2):
            return rech("El punto de pH debe ser 1 o 2.")
        _muestrear(app, f"ph{int(punto)}", 0, f"Voltaje de pH, buffer {int(punto)}")
        return ("aplicada", f"Leyendo el voltaje del buffer {int(punto)}…", None)

    if clave == "CAL_LEER_OD2":
        if c["od_blank"] is None:
            return rech("Primero captura el blanco de OD600 (Punto 1).")
        _muestrear(app, "od2", 1, "Voltaje de OD600 de la muestra")
        return ("aplicada", "Leyendo el voltaje de la muestra de OD600…", None)

    if clave == "CAL_BLANCO_OD":
        with app.raw_lock:
            app.ultimo_blank_od = None
        if not app.enviar_comando("OD:BLANK"):
            return rech("No se pudo enviar OD:BLANK al Arduino.")
        c["mensaje"] = "Capturando el blanco de OD600…"

        def revisar():
            with app.raw_lock:
                blank = app.ultimo_blank_od
            if blank:
                c["od_blank"] = blank[0]
                c["od2"] = None            # un blanco nuevo invalida la lectura de la muestra anterior
                c["mensaje"] = f"Blanco de OD600 capturado: V0 = {blank[0]:.4f} V"
            else:
                c["mensaje"] = "Blanco de OD600: el Arduino no confirmó. Verifica la conexión."
            app._publicar_estado_ahora()
        app.after(700, revisar)
        return ("aplicada", "Capturando el blanco…", f"Blanco de OD600 solicitado {web}")

    if clave == "CAL_APLICAR_PH":
        if c["ph1"] is None or c["ph2"] is None:
            return rech("Lee los voltajes de ambos buffers antes de calcular.")
        try:
            y1, y2 = _numeros(valor, 2)
        except ValueError:
            return rech("Los valores de buffer deben ser numéricos.")
        if not (0 <= y1 <= 14 and 0 <= y2 <= 14) or y1 == y2:
            return rech("Los buffers deben estar entre 0 y 14 y ser distintos.")
        v1, v2 = c["ph1"], c["ph2"]
        if abs(v1 - v2) < VOLTAJE_MIN_SEPARACION:
            return rech(f"Los dos voltajes son casi idénticos ({v1:.4f} V vs {v2:.4f} V): el sensor no está "
                        "en dos buffers distintos o está desconectado.")
        slope = (y2 - y1) / (v2 - v1)
        intercept = y1 - slope * v1
        if abs(slope) > SLOPE_SOSPECHOSO:
            return rech(f"Slope inusualmente grande ({slope:.2f}); el Arduino lo rechazaría. Revisa los buffers y repite.")
        if not app.enviar_comando(f"CAL:PH:{slope:.6f},{intercept:.6f}"):
            return rech("No se pudo enviar al Arduino.")
        _guardar_cal(app, "ph", slope, intercept, f"buffers {y1:g}/{y2:g} (SCADA web)")
        texto = f"Calibración de pH aplicada: slope={slope:.6f} intercept={intercept:.6f}"
        return ("aplicada", texto, f"{texto} {web}")

    if clave == "CAL_APLICAR_OD":
        if c["od_blank"] is None or c["od2"] is None:
            return rech("Captura el blanco y lee el voltaje de la muestra antes de calcular.")
        try:
            (od_conocido,) = _numeros(valor, 1)
        except ValueError:
            return rech("El OD600 conocido debe ser numérico.")
        if not 0 < od_conocido <= 10:
            return rech("El OD600 conocido debe ser mayor que 0 y no pasar de 10.")
        v0, v2 = c["od_blank"], c["od2"]
        if abs(v2 - v0) < VOLTAJE_MIN_SEPARACION:
            return rech(f"El voltaje de la muestra ({v2:.4f} V) es casi igual al blanco ({v0:.4f} V): "
                        "es ruido, no turbidez. Revisa la muestra y el sensor óptico.")
        if v2 <= 0 or v0 <= 0:
            return rech("Voltaje inválido para calcular el logaritmo (¿sensor desconectado?).")
        log_ratio = -math.log10(v2 / v0)
        if abs(log_ratio) < 1e-3:
            return rech("La razón V/V_blanco es prácticamente 1; no hay señal suficiente para calibrar.")
        slope = od_conocido / log_ratio
        if abs(slope) > SLOPE_SOSPECHOSO:
            return rech(f"Slope inusualmente grande ({slope:.2f}); el Arduino lo rechazaría. "
                        "Revisa la muestra y vuelve a capturar el blanco.")
        if not app.enviar_comando(f"CAL:OD:{slope:.6f},0.000000"):
            return rech("No se pudo enviar al Arduino.")
        _guardar_cal(app, "od", slope, 0.0, f"V_blanco={v0:.4f}V, punto2 OD={od_conocido:g} @ {v2:.4f}V (SCADA web)")
        texto = f"Calibración de OD600 aplicada: slope={slope:.6f} (V0={v0:.4f} V)"
        return ("aplicada", texto, f"{texto} {web}")

    if clave == "CAL_APLICAR_TEMP":
        try:
            (ref,) = _numeros(valor, 1)
        except ValueError:
            return rech("La temperatura de referencia debe ser numérica.")
        if not 0 <= ref <= 100:
            return rech("La temperatura de referencia debe estar entre 0 y 100 °C.")
        with app.datos_lock:
            actual = app.ultimos_datos[0] if app.ultimos_datos else None
        if actual is None:
            return rech("Aún no hay lectura de temperatura del sensor.")
        previo = app.calibracion_actual.get("temp", {}).get("offset") or 0.0
        nuevo = ref - (actual - previo)
        if abs(nuevo) > OFFSET_TEMP_SOSPECHOSO:
            return rech(f"Offset de {nuevo:.2f} °C: un DS18B20 casi nunca se desvía tanto; suele ser un problema "
                        "de hardware (mal contacto, cable suelto). Si es real, aplícalo desde la app de escritorio.")
        if not app.enviar_comando(f"CAL:TEMP:{nuevo:.4f}"):
            return rech("No se pudo enviar al Arduino.")
        _guardar_cal(app, "temp", 1.0, nuevo, f"ref={ref:g} (SCADA web)")
        texto = f"Offset de temperatura aplicado: {nuevo:.4f} °C"
        return ("aplicada", texto, f"{texto} {web}")

    # ----- bombas
    try:
        if clave == "BOMBA_PROBAR":
            num, seg = _numeros(valor, 2)
            ml = None
        else:
            num, ml = _numeros(valor, 2, vacio_ok=(1,))
    except ValueError:
        return rech("Datos de bomba no válidos.")
    num = int(num)
    if num not in bombas:
        return rech(f"Bomba desconocida: {num}")
    nombre, cfg_attr, _ = bombas[num]

    if clave == "BOMBA_PROBAR":
        if not 1 <= seg <= 120:
            return rech("El tiempo de prueba debe estar entre 1 y 120 s.")
        error = app.iniciar_prueba_bomba(num, seg)
        if error:
            return rech(error)
        return ("aplicada", f"Probando la bomba de {nombre} durante {seg:g} s.",
                f"Prueba de bomba {nombre} {seg:g} s {web}")

    p = getattr(app, "_prueba_bomba", None)
    if not p or p["num"] != num or not p["terminada"] or p["cancelada"]:
        return rech("Primero corre una prueba de esta bomba y espera a que termine.")
    k_ml = app.flujo_cfg["pulsos_por_litro"] / 1000.0
    con_sensor = num in app.flujo_cfg["bombas_con_sensor"]

    if clave == "BOMBA_CAUDAL":
        if ml is None:
            if con_sensor and p["pulsos"]:
                ml = p["pulsos"] / k_ml
            else:
                return rech("Escribe los mL de la probeta (esta línea no tiene sensor de flujo o no contó pulsos).")
        if ml <= 0:
            return rech("El volumen debe ser mayor que cero.")
        caudal = ml / p["segundos"]
        if caudal > 100:
            return rech(f"Caudal de {caudal:.1f} mL/s: no es creíble. Revisa los mL escritos.")
        cfg = getattr(app, cfg_attr)
        anterior = cfg["flujo_bomba_ml_s"]
        cfg["flujo_bomba_ml_s"] = caudal
        app.guardar_parametros()
        texto = f"Calibración de bomba {nombre}: {anterior:.3f} → {caudal:.3f} mL/s ({ml:.2f} mL en {p['segundos']:.0f} s)"
        return ("aplicada", texto, f"{texto} {web}")

    if clave == "BOMBA_K":
        if not con_sensor:
            return rech("Esta bomba no tiene sensor de flujo.")
        if ml is None or ml <= 0 or not p["pulsos"]:
            return rech(f"Escribe los mL de la probeta y verifica que el sensor contó pulsos (contó {p['pulsos']}).")
        k = p["pulsos"] / ml * 1000.0
        if not 10 <= k <= 100000:
            return rech(f"K = {k:.0f} pulsos/L no es creíble. Revisa los mL escritos.")
        anterior = app.flujo_cfg["pulsos_por_litro"]
        app.flujo_cfg["pulsos_por_litro"] = k
        app.guardar_parametros()
        texto = f"Calibración del sensor de flujo: K {anterior:.0f} → {k:.0f} pulsos/L ({p['pulsos']} pulsos con {ml:.2f} mL)"
        return ("aplicada", texto, f"{texto} {web}")

    return rech(f"Comando desconocido: {clave}")


def procesar_orden(app, orden, esquema, ahora_tijuana, bombas=None):
    """Ejecuta UNA orden en el hilo de la GUI. Devuelve (estado, respuesta, evento).
    'evento' es el texto para la bitácora (o None)."""
    usuario = orden.get("usuario") or "web"
    creada = orden.get("creada")
    if isinstance(creada, datetime):
        edad = (ahora_tijuana.replace(tzinfo=None) - creada).total_seconds()
        if edad > EDAD_MAX_ORDEN_S:
            return ("caducada", f"La orden tenía {int(edad // 60)} min de antigüedad; no se aplicó.", None)

    tipo, clave = orden.get("tipo"), orden.get("clave")

    if tipo == "CMD":
        if clave == "DESBLOQUEAR_NAOH":
            if app.emergencia:
                return ("rechazada", "Hay un paro de emergencia activo; reanuda primero.", None)
            texto = app.desbloquear_naoh()
            return ("aplicada", texto, f"{texto} (orden de {usuario} desde el SCADA web)")
        if clave in COMANDOS:
            return _comando_calibracion(app, clave, orden.get("valor"), usuario, bombas or {})
        return ("rechazada", f"Comando desconocido: {clave}", None)

    if tipo == "PARAM":
        fila = next((e for e in esquema if e[4] == clave), None)
        if fila is None:
            return ("rechazada", f"Parámetro desconocido: {clave}", None)
        _, _, etiqueta, unidad, _, minimo, maximo, entero = fila
        try:
            nuevo = _convertir(orden.get("valor"), entero)
        except (TypeError, ValueError):
            return ("rechazada", f"'{etiqueta}': valor no válido ({orden.get('valor')})", None)
        if not minimo <= nuevo <= maximo:
            return ("rechazada", f"'{etiqueta}': debe estar entre {minimo:g} y {maximo:g} {unidad}", None)
        error = app.validar_parametros({clave: nuevo})
        if error:
            return ("rechazada", error, None)
        anterior = app._get_param(clave)
        if anterior == nuevo:
            return ("aplicada", f"Sin cambio: '{etiqueta}' ya valía {nuevo:g} {unidad}", None)
        app.aplicar_parametros({clave: nuevo}, registrar=False)
        resumen = f"'{etiqueta}' {anterior:g} → {nuevo:g} {unidad}"
        return ("aplicada", resumen, f"Parámetro modificado desde el SCADA web por {usuario}: {resumen}")

    return ("rechazada", f"Tipo de orden desconocido: {tipo}", None)
