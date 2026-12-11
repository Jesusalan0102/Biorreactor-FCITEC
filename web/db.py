"""
Capa de acceso a datos para el SCADA web del biorreactor.

Reutiliza el mismo esquema de MySQL que ya usan monitoreoV2.py y
controlfisicoV2.py (tablas: usuarios, datos_bioreactor, sistema_control,
eventos). Todas las funciones de este módulo son SINCRONAS (bloqueantes)
a propósito: los endpoints async las llaman envueltas en
starlette.concurrency.run_in_threadpool para no bloquear el event loop
(mismo patrón que ya usas en carrier-transicold).
"""
import os
import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pymysql
import pymysql.cursors
import bcrypt

import diagnostico

TZ_TIJUANA = ZoneInfo("America/Tijuana")

DB_HOST = os.environ.get("DB_HOST", "")
DB_USER = os.environ.get("DB_USER", "")
DB_PASSWORD = os.environ.get("DB_PASSWORD", "")
DB_NAME = os.environ.get("DB_NAME", "")
DB_PORT = int(os.environ.get("DB_PORT", "3306"))

# Segundos sin datos nuevos antes de considerar el sistema "OFFLINE"
VENTANA_ONLINE_SEG = 25


def ahora_tijuana() -> datetime:
    return datetime.now(TZ_TIJUANA)


def _ssl_kwargs():
    """SSL opcional para proveedores que lo exigen (Aiven, TiDB Cloud, etc.).
    DB_SSL_CA=ruta/al/ca.pem  → verifica el certificado del servidor.
    DB_SSL=true               → conexión cifrada sin CA propia."""
    ca = os.getenv("DB_SSL_CA")
    if ca:
        if not os.path.isabs(ca):   # ruta relativa: se busca junto a este archivo (p. ej. isrgrootx1.pem)
            ca = os.path.join(os.path.dirname(os.path.abspath(__file__)), ca)
        return {"ssl_ca": ca}
    if os.getenv("DB_SSL", "").strip().lower() in ("1", "true", "yes", "si", "sí"):
        return {"ssl_verify_cert": True}
    return {}


def conectar():
    """Conexión bloqueante a MySQL. Devuelve None si falla (nunca lanza)."""
    try:
        return pymysql.connect(
            host=DB_HOST,
            user=DB_USER,
            password=DB_PASSWORD,
            database=DB_NAME,
            port=DB_PORT,
            connect_timeout=10,
            cursorclass=pymysql.cursors.DictCursor,
            **_ssl_kwargs(),
        )
    except Exception as e:
        print(f"[DB] ERROR al conectar: {e}")
        return None


def validar_usuario(username: str, password: str) -> bool:
    """Valida contra la tabla usuarios (username + hash bcrypt), igual que
    carrier-transicold. Si encuentra una fila vieja con contraseña en texto
    plano (de antes de la migración), valida por comparación directa esa
    única vez y de inmediato la re-guarda como hash bcrypt, para que quede
    migrada sin necesitar intervención manual."""
    conn = conectar()
    if not conn:
        return False
    try:
        with conn.cursor(pymysql.cursors.DictCursor) as cur:
            cur.execute(
                "SELECT id, password FROM usuarios WHERE username = %s",
                (username,),
            )
            row = cur.fetchone()
            if not row:
                return False

            stored = row["password"] or ""
            pwd_bytes = password.encode("utf-8")

            # Hash bcrypt válido: siempre empieza con $2b$ / $2a$ / $2y$
            if stored.startswith(("$2a$", "$2b$", "$2y$")):
                return bcrypt.checkpw(pwd_bytes, stored.encode("utf-8"))

            # Fila vieja en texto plano: comparar directo y migrar a hash
            if stored == password:
                nuevo_hash = bcrypt.hashpw(pwd_bytes, bcrypt.gensalt()).decode("utf-8")
                cur.execute(
                    "UPDATE usuarios SET password = %s WHERE id = %s",
                    (nuevo_hash, row["id"]),
                )
                conn.commit()
                return True
            return False
    except Exception as e:
        print(f"[DB] Error validando usuario: {e}")
        return False
    finally:
        conn.close()


def obtener_estado_actual(limit: int = 20) -> dict:
    """Devuelve el paquete completo que consume el dashboard: últimas N
    lecturas (orden cronológico ascendente), bandera de emergencia y
    estado online/offline calculado con hora de Tijuana."""
    conn = conectar()
    if not conn:
        return {"ok": False, "status": "ERROR_BD", "rows": [], "emergencia": False}

    try:
        with conn.cursor() as cur:
            _sql = """
                SELECT temperatura, ph, od600, fecha_hora,
                       IFNULL(rele1, 0) AS rele1,
                       IFNULL(rele2, 0) AS rele2,
                       IFNULL(rele3, 0) AS rele3,
                       IFNULL(rele4, 0) AS rele4,
                       IFNULL(rele5, 0) AS rele5,
                       IFNULL(rele6, 0) AS rele6,
                       __RELE7__
                FROM datos_bioreactor
                ORDER BY fecha_hora DESC
                LIMIT %s
                """
            try:
                cur.execute(_sql.replace("__RELE7__", "IFNULL(rele7, 0) AS rele7"), (limit,))
            except pymysql.MySQLError as e:
                # Base creada con la versión anterior (6 relés): se lee sin esa columna.
                if not (e.args and e.args[0] == 1054 and "rele7" in str(e)):
                    raise
                print("[DB] Aviso: la tabla datos_bioreactor no tiene la columna rele7. "
                      "Ejecuta inicializar_bd.py (o migracion_rele7.sql) para agregarla.")
                cur.execute(_sql.replace("__RELE7__", "0 AS rele7"), (limit,))
            rows = cur.fetchall()[::-1]  # cronológico ascendente

            cur.execute("SELECT emergencia, comando_reanudar FROM sistema_control WHERE id = 1")
            em_row = cur.fetchone()
            emergencia = bool(em_row["emergencia"]) if em_row else False
            # True mientras la orden de reanudar espera a que la PC de control la ejecute
            reanudar_pendiente = bool(em_row["comando_reanudar"]) if em_row else False

        if not rows:
            return {"ok": True, "status": "SIN_DATOS", "rows": [], "emergencia": emergencia,
                    "reanudar_pendiente": reanudar_pendiente}

        ultimo = rows[-1]
        fh = ultimo["fecha_hora"]
        esta_vivo = False
        if fh is not None:
            if fh.tzinfo is None:
                fh = fh.replace(tzinfo=TZ_TIJUANA)
            esta_vivo = (ahora_tijuana() - fh).total_seconds() < VENTANA_ONLINE_SEG
            print(f"[DEBUG TZ] fh_ajustado={fh} | ahora_tijuana={ahora_tijuana()} | "
                  f"diff_seg={(ahora_tijuana() - fh).total_seconds()}")

        if emergencia:
            status = "EMERGENCIA"
        elif esta_vivo:
            status = "ONLINE"
        else:
            status = "OFFLINE"

        # Serializar fechas a ISO para JSON / websocket
        for r in rows:
            if r.get("fecha_hora") is not None:
                r["fecha_hora"] = r["fecha_hora"].isoformat()

        return {"ok": True, "status": status, "rows": rows, "emergencia": emergencia,
                "reanudar_pendiente": reanudar_pendiente}
    except Exception as e:
        print(f"[DB] Error obteniendo estado: {e}")
        return {"ok": False, "status": "ERROR_BD", "rows": [], "emergencia": False}
    finally:
        conn.close()


def obtener_eventos(limit: int = 15) -> list:
    conn = conectar()
    if not conn:
        return []
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT hora, descripcion FROM eventos ORDER BY hora DESC LIMIT %s",
                (limit,),
            )
            rows = cur.fetchall()
            for r in rows:
                if hasattr(r.get("hora"), "isoformat"):
                    r["hora"] = r["hora"].isoformat()
            return rows
    except Exception as e:
        print(f"[DB] Error obteniendo eventos: {e}")
        return []
    finally:
        conn.close()


def registrar_evento(mensaje: str) -> bool:
    conn = conectar()
    if not conn:
        return False
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO eventos (hora, descripcion) VALUES (%s, %s)",
                (ahora_tijuana().strftime("%Y-%m-%d %H:%M:%S"), mensaje),
            )
        conn.commit()
        return True
    except Exception as e:
        print(f"[DB] Error registrando evento: {e}")
        return False
    finally:
        conn.close()


def activar_paro() -> bool:
    conn = conectar()
    if not conn:
        return False
    try:
        with conn.cursor() as cur:
            sql = """UPDATE sistema_control
                   SET emergencia = 1, comando_reanudar = 0,
                       rele1 = 0, rele2 = 0, rele3 = 0,
                       rele4 = 0, rele5 = 0, rele6 = 0__R7__
                   WHERE id = 1"""
            try:
                cur.execute(sql.replace("__R7__", ", rele7 = 0"))
            except pymysql.MySQLError as e:
                if not (e.args and e.args[0] == 1054 and "rele7" in str(e)):
                    raise
                cur.execute(sql.replace("__R7__", ""))   # base sin la columna rele7
        conn.commit()
        return True
    except Exception as e:
        print(f"[DB] Error activando paro: {e}")
        return False
    finally:
        conn.close()


def reanudar_sistema() -> bool:
    """Solo deja la ORDEN de reanudar. 'emergencia' NO se borra aquí: la borra la PC de control
    cuando de verdad reanuda. Antes se ponía emergencia=0 al instante, el panel web mostraba
    'ONLINE' aunque la PC no hubiera hecho nada, y si la orden no se ejecutaba nadie se enteraba."""
    conn = conectar()
    if not conn:
        return False
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE sistema_control SET comando_reanudar = 1 WHERE id = 1"
            )
        conn.commit()
        return True
    except Exception as e:
        print(f"[DB] Error reanudando sistema: {e}")
        return False
    finally:
        conn.close()


def limpiar_datos_antiguos(dias_datos: int = 30, dias_eventos: int = 90) -> dict:
    """Borra filas viejas de datos_bioreactor y eventos para que el addon
    MySQL (plan DEV, espacio limitado) no se llene con el tiempo. Se llama
    sola, una vez al día, desde una tarea en segundo plano en main.py -
    no depende de ningún cron externo de Clever Cloud."""
    conn = conectar()
    if not conn:
        return {"ok": False, "error": "sin conexión a BD"}
    resultado = {"ok": True, "filas_datos_borradas": 0, "filas_eventos_borradas": 0}
    try:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM datos_bioreactor WHERE fecha_hora < NOW() - INTERVAL %s DAY",
                (dias_datos,),
            )
            resultado["filas_datos_borradas"] = cur.rowcount

            cur.execute(
                "DELETE FROM eventos WHERE hora < NOW() - INTERVAL %s DAY",
                (dias_eventos,),
            )
            resultado["filas_eventos_borradas"] = cur.rowcount
        conn.commit()
        print(f"[DB] Limpieza de retención: {resultado}")
    except Exception as e:
        print(f"[DB] Error en limpieza de retención: {e}")
        resultado = {"ok": False, "error": str(e)}
    finally:
        conn.close()
    return resultado


# ---------------------------------------------------------------------------
# Diagnóstico remoto (panel DIAGNÓSTICO del SCADA). Solo LEE; no modifica nada.
# ---------------------------------------------------------------------------
def _sin_tz(dt):
    return dt.replace(tzinfo=None) if dt is not None else None


def obtener_diagnostico() -> dict:
    """Lee de la base lo necesario y devuelve el análisis de diagnostico.construir_diagnostico().
    Las horas de la base están en hora de Tijuana sin zona, así que 'ahora' se calcula igual
    (no se usa NOW() de MySQL, que suele ir en UTC)."""
    conn = conectar()
    if not conn:
        return {"ok": False, "error": "Sin conexión a la base de datos"}
    try:
        ahora = _sin_tz(ahora_tijuana())
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM datos_bioreactor ORDER BY fecha_hora DESC LIMIT 1")
            ultima = cur.fetchone()

            cur.execute(
                "SELECT * FROM datos_bioreactor WHERE fecha_hora >= %s ORDER BY fecha_hora ASC LIMIT 800",
                (ahora - timedelta(minutes=diagnostico.VENTANA_DATOS_MIN),),
            )
            filas = cur.fetchall()

            cur.execute("SELECT emergencia FROM sistema_control WHERE id = 1")
            em = cur.fetchone()
            emergencia = bool(em["emergencia"]) if em else False

            # Inicio de la corrida: un instante por minuto con el agitador encendido (7 días)
            cur.execute(
                "SELECT MIN(fecha_hora) AS t FROM datos_bioreactor "
                "WHERE rele5 = 1 AND fecha_hora >= %s "
                "GROUP BY DATE_FORMAT(fecha_hora, '%%Y-%%m-%%d %%H:%%i') ORDER BY t DESC",
                (ahora - timedelta(days=7),),
            )
            minutos = [r["t"] for r in cur.fetchall() if r["t"] is not None]
            inicio = diagnostico.inicio_de_corrida(ahora, minutos)
            desde_corrida = inicio or (ahora - timedelta(hours=12))

            cur.execute(
                "SELECT hora, descripcion FROM eventos WHERE hora >= %s "
                "ORDER BY hora DESC LIMIT 2500",
                (ahora - timedelta(hours=6),),
            )
            eventos = cur.fetchall()

            cur.execute(
                "SELECT hora, descripcion FROM eventos WHERE hora >= %s AND "
                "(descripcion LIKE 'Inducción iniciada%%' OR descripcion LIKE 'Cosecha iniciada%%' "
                "OR descripcion LIKE 'Cosecha completada%%') ORDER BY hora DESC LIMIT 10",
                (desde_corrida,),
            )
            eventos_etapa = cur.fetchall()

            cur.execute(
                "SELECT hora, descripcion FROM eventos WHERE hora >= %s AND "
                "descripcion LIKE 'Feedback NaOH%%' ORDER BY hora DESC LIMIT 12",
                (desde_corrida,),
            )
            eventos_naoh = cur.fetchall()

            cur.execute(
                "SELECT COUNT(*) AS n FROM eventos WHERE hora >= %s AND descripcion LIKE 'Feedback NaOH%%'",
                (desde_corrida,),
            )
            pulsos_corrida = int(cur.fetchone()["n"])

            try:
                cur.execute(
                    "SELECT sensor, slope, intercept, fecha_calibracion, notas "
                    "FROM calibracion_sensores ORDER BY fecha_calibracion DESC, id DESC LIMIT 60"
                )
                calibraciones = cur.fetchall()
            except pymysql.MySQLError as e:
                print(f"[DB] No se pudo leer calibracion_sensores: {e}")
                calibraciones = []

        estado_proceso = _leer_estado_proceso(conn)
        res = diagnostico.construir_diagnostico(
            ahora, ultima, filas, eventos, eventos_etapa, eventos_naoh,
            pulsos_corrida, calibraciones, emergencia, inicio, estado_proceso,
        )
        res["ok"] = True
        return res
    except Exception as e:
        print(f"[DB] Error obteniendo diagnóstico: {e}")
        return {"ok": False, "error": "Error al consultar la base de datos"}
    finally:
        conn.close()


def obtener_eventos_filtrados(categoria: str = "todos", limite: int = 100) -> list:
    """Eventos recientes de una categoría (ver diagnostico.CATEGORIAS), con sus etiquetas."""
    patrones = diagnostico.CATEGORIAS.get(categoria)
    if patrones is None:
        patrones = []
    limite = max(1, min(int(limite), 500))
    conn = conectar()
    if not conn:
        return []
    try:
        with conn.cursor() as cur:
            if patrones:
                donde = " OR ".join(["descripcion LIKE %s"] * len(patrones))
                cur.execute(
                    f"SELECT hora, descripcion FROM eventos WHERE {donde} ORDER BY hora DESC LIMIT %s",
                    (*patrones, limite),
                )
            else:
                cur.execute("SELECT hora, descripcion FROM eventos ORDER BY hora DESC LIMIT %s", (limite,))
            rows = cur.fetchall()
        for r in rows:
            r["etiquetas"] = diagnostico.etiquetas(r.get("descripcion"))
            if hasattr(r.get("hora"), "isoformat"):
                r["hora"] = r["hora"].isoformat()
        return rows
    except Exception as e:
        print(f"[DB] Error obteniendo eventos filtrados: {e}")
        return []
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Parámetros y órdenes remotas. La web NO toca el equipo: deja una orden en la tabla
# ordenes_remotas y la app de escritorio la valida con sus propios rangos y la aplica.
# ---------------------------------------------------------------------------
# Comando -> forma del valor: None = sin valor, o la cantidad de campos numéricos separados por ';'
# y cuáles pueden ir vacíos. La app de escritorio vuelve a validar todo.
COMANDOS_PERMITIDOS = {
    "DESBLOQUEAR_NAOH": None,
    "INICIAR_CULTIVO": None,
    "CAL_BLANCO_OD": None,
    "CAL_LEER_OD2": None,
    "CAL_LEER_PH": (1, ()),
    "CAL_APLICAR_PH": (2, ()),
    "CAL_APLICAR_OD": (1, ()),
    "CAL_APLICAR_TEMP": (1, ()),
    "BOMBA_PROBAR": (2, ()),
    "BOMBA_CAUDAL": (2, (1,)),
    "BOMBA_K": (2, (1,)),
}


def _valor_comando(clave, valor):
    """Normaliza el valor de un comando. Devuelve (texto, error)."""
    forma = COMANDOS_PERMITIDOS[clave]
    if forma is None:
        return None, None
    cuantos, vacios = forma
    trozos = str(valor if valor is not None else "").split(";")
    if len(trozos) != cuantos:
        return None, "Faltan datos"
    limpios = []
    for i, t in enumerate(trozos):
        t = t.strip().replace(",", ".")
        if t == "" and i in vacios:
            limpios.append("")
            continue
        try:
            n = float(t)
        except ValueError:
            return None, "Los valores deben ser números"
        if n != n or n in (float("inf"), float("-inf")):
            return None, "Los valores deben ser números finitos"
        limpios.append(repr(n))
    return ";".join(limpios), None
MAX_ORDENES_PENDIENTES = 20


def _leer_estado_proceso(conn):
    """Fila de estado_proceso (lo que publica la app) o None si aún no existe la tabla o la fila."""
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM estado_proceso WHERE id = 1")
            return cur.fetchone()
    except pymysql.MySQLError as e:
        if not (e.args and e.args[0] == 1146):
            print(f"[DB] No se pudo leer estado_proceso: {e}")
        return None


def obtener_parametros() -> dict:
    """Estado de la app + lista de parámetros editables + últimas órdenes, para el formulario."""
    conn = conectar()
    if not conn:
        return {"ok": False, "error": "Sin conexión a la base de datos"}
    try:
        ahora = _sin_tz(ahora_tijuana())
        fila = _leer_estado_proceso(conn)
        ordenes = []
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT id, tipo, clave, valor, usuario, creada, estado, respuesta, procesada "
                    "FROM ordenes_remotas ORDER BY id DESC LIMIT 15")
                ordenes = cur.fetchall()
        except pymysql.MySQLError as e:
            if not (e.args and e.args[0] == 1146):
                raise
        for o in ordenes:
            for k in ("creada", "procesada"):
                if hasattr(o.get(k), "isoformat"):
                    o[k] = o[k].isoformat()

        if not fila:
            return {"ok": True, "disponible": False, "ordenes": ordenes,
                    "motivo": "La app de escritorio todavía no ha publicado su estado. Abre la versión nueva "
                              "de controlfisicoV2.py en la PC del laboratorio."}
        parametros = []
        try:
            parametros = json.loads(fila.get("parametros") or "[]")
        except ValueError:
            pass
        try:
            calibracion = json.loads(fila.get("calibracion") or "null")
        except ValueError:
            calibracion = None
        act = fila.get("actualizado")
        edad = int((ahora - act).total_seconds()) if act else None
        return {
            "ok": True, "disponible": True, "edad_s": edad,
            "version": fila.get("version_app"),
            "etapa": fila.get("etapa"), "emergencia": bool(fila.get("emergencia")),
            "naoh": {
                "bloqueada": bool(fila.get("naoh_bloqueada")),
                "total_ml": fila.get("naoh_total_ml"), "pulso_ml": fila.get("naoh_pulso_ml"),
                "pulsos_seguidos": fila.get("naoh_pulsos_seguidos"),
            },
            "parametros": parametros, "ordenes": ordenes, "calibracion": calibracion,
        }
    except Exception as e:
        print(f"[DB] Error obteniendo parámetros: {e}")
        return {"ok": False, "error": "Error al consultar la base de datos"}
    finally:
        conn.close()


def crear_orden(tipo: str, clave: str, valor, usuario: str) -> dict:
    """Deja una orden pendiente. Valida aquí (defensa en profundidad) y la app vuelve a validar."""
    if tipo not in ("PARAM", "CMD"):
        return {"ok": False, "error": "Tipo de orden no válido"}
    conn = conectar()
    if not conn:
        return {"ok": False, "error": "Sin conexión a la base de datos"}
    try:
        if tipo == "CMD":
            if clave not in COMANDOS_PERMITIDOS:
                return {"ok": False, "error": "Comando no permitido"}
            valor_txt, error = _valor_comando(clave, valor)
            if error:
                return {"ok": False, "error": error}
        else:
            fila = _leer_estado_proceso(conn)
            try:
                lista = json.loads((fila or {}).get("parametros") or "[]")
            except ValueError:
                lista = []
            p = next((x for x in lista if x.get("clave") == clave), None)
            if p is None:
                return {"ok": False, "error": "Parámetro desconocido (la app aún no publicó su lista)"}
            try:
                num = float(str(valor).strip().replace(",", "."))
            except (TypeError, ValueError):
                return {"ok": False, "error": "El valor debe ser un número"}
            if num != num or num in (float("inf"), float("-inf")):
                return {"ok": False, "error": "El valor debe ser un número finito"}
            if p.get("entero") and num != int(num):
                return {"ok": False, "error": "El valor debe ser un número entero"}
            if not (p["min"] <= num <= p["max"]):
                return {"ok": False, "error": f"Debe estar entre {p['min']:g} y {p['max']:g} {p.get('unidad', '')}"}
            valor_txt = repr(int(num)) if p.get("entero") else repr(float(num))

        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) AS n FROM ordenes_remotas WHERE estado = 'pendiente'")
            if int(cur.fetchone()["n"]) >= MAX_ORDENES_PENDIENTES:
                return {"ok": False, "error": "Hay demasiadas órdenes pendientes: la app de escritorio no las está leyendo"}
            # Una orden nueva sobre el mismo parámetro reemplaza a la pendiente anterior.
            cur.execute(
                "UPDATE ordenes_remotas SET estado = 'sustituida', procesada = %s "
                "WHERE estado = 'pendiente' AND tipo = %s AND clave = %s",
                (ahora_tijuana().strftime("%Y-%m-%d %H:%M:%S"), tipo, clave))
            cur.execute(
                "INSERT INTO ordenes_remotas (tipo, clave, valor, usuario, creada) VALUES (%s, %s, %s, %s, %s)",
                (tipo, clave, valor_txt, (usuario or "web")[:50], ahora_tijuana().strftime("%Y-%m-%d %H:%M:%S")))
            orden_id = cur.lastrowid
        conn.commit()
        return {"ok": True, "id": orden_id}
    except pymysql.MySQLError as e:
        if e.args and e.args[0] == 1146:
            return {"ok": False, "error": "Faltan las tablas del control remoto: abre la app de escritorio nueva una vez"}
        print(f"[DB] Error creando orden: {e}")
        return {"ok": False, "error": "No se pudo guardar la orden"}
    except Exception as e:
        print(f"[DB] Error creando orden: {e}")
        return {"ok": False, "error": "No se pudo guardar la orden"}
    finally:
        conn.close()
