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
}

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
  parametros          MEDIUMTEXT NULL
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


def construir_estado(app, esquema, ahora_tijuana, version=None):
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


def procesar_orden(app, orden, esquema, ahora_tijuana):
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
