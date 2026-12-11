"""
Diagnóstico remoto del biorreactor para el SCADA web.

Todo lo que se calcula aquí sale de lo que la app de escritorio YA guarda en la base
(tablas datos_bioreactor, eventos y calibracion_sensores). No necesita cambios en la PC
del laboratorio ni en el Arduino. Las funciones son puras (reciben filas ya leídas) para
poder probarlas sin base de datos; las consultas SQL están en db.obtener_diagnostico().

Lo que NO se puede ver desde aquí, porque la app no lo sube a la base:
  - el voltaje crudo del sensor de OD y el blanco (V0) que vive en la EEPROM del Arduino,
  - los parámetros de dosificación (están en parametros_proceso.json de la PC),
  - el volumen total de NaOH (solo aparece en el evento de alarma "el pH no responde").
La etapa del cultivo se INFIERE de los eventos y del estado de los relés.
"""
import re
from datetime import datetime, timedelta

# Rangos por defecto de la app de escritorio (controlfisicoV2.py). Si los cambias en la
# ventana de parámetros de la PC, ajústalos también aquí.
T_MIN, T_MAX = 36.5, 37.5
PH_MIN, PH_MAX = 6.8, 7.2

VENTANA_DATOS_MIN = 15      # minutos de lecturas que se analizan
VENTANA_FLUJO_MIN = 30      # verificaciones de flujo de la bomba de OD
VENTANA_SENSOR_MIN = 60     # cortes del sensor de temperatura / pH
VENTANA_NAOH_MIN = 60       # pulsos de NaOH
HOLGURA_CORRIDA_MIN = 120   # hueco máximo (paro, apagón) que no parte una corrida en dos

# Filtros de la tabla de eventos: categoría -> patrones LIKE (MySQL no distingue mayúsculas).
CATEGORIAS = {
    "todos": [],
    "alarmas": ["%alarma%", "%falla%", "%emergencia%"],
    "ph": ["%naoh%", "%ph%"],
    "flujo": ["%flujo%"],
    "sensores": ["%sensor%", "%telemetr%"],
    "induccion": ["%iptg%", "%inducci%", "%cosecha%"],
    "calibracion": ["%calibr%"],
}

_RE_FEEDBACK_PH = re.compile(r"pH\s*(-?\d+(?:\.\d+)?)\s*→\s*(-?\d+(?:\.\d+)?)")
_RE_NAOH_TOTAL = re.compile(r"\(([\d.]+)\s*mL de NaOH")
_RE_V_BLANCO = re.compile(r"V_blanco\s*=\s*([\d.]+)")


# --------------------------------------------------------------------------- utilidades
def etiquetas(descripcion: str) -> list:
    """Categorías a las que pertenece un evento (para colorearlo en la tabla)."""
    d = (descripcion or "").lower()
    res = []
    if "alarma" in d or "falla" in d or "emergencia" in d:
        res.append("alarmas")
    if "naoh" in d or "ph" in d:
        res.append("ph")
    if "flujo" in d:
        res.append("flujo")
    if "sensor" in d or "telemetr" in d:
        res.append("sensores")
    if "iptg" in d or "inducci" in d or "cosecha" in d:
        res.append("induccion")
    if "calibr" in d:
        res.append("calibracion")
    return res


def _seg(ahora, t):
    if t is None:
        return None
    return max(0, int((ahora - t).total_seconds()))


def _iso(t):
    return t.isoformat() if hasattr(t, "isoformat") else t


def _f(v, default=None):
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def inicio_de_corrida(ahora, minutos_con_agitador):
    """Inicio de la corrida actual. 'minutos_con_agitador' son instantes (uno por minuto) en
    los que el agitador estuvo encendido, del más nuevo al más viejo. Un hueco menor a
    HOLGURA_CORRIDA_MIN (paro de emergencia, reinicio de la app) no parte la corrida.
    Devuelve None si el agitador lleva más de esa holgura apagado (no hay corrida activa)."""
    if not minutos_con_agitador:
        return None
    holgura = timedelta(minutes=HOLGURA_CORRIDA_MIN)
    if ahora - minutos_con_agitador[0] > holgura:
        return None
    inicio = minutos_con_agitador[0]
    for t in minutos_con_agitador[1:]:
        if inicio - t <= holgura:
            inicio = t
        else:
            break
    return inicio


def inferir_etapa(emergencia, eventos_etapa, ultima_fila, inicio):
    """Etapa del cultivo, deducida (la app no la guarda en la base).
    'eventos_etapa': eventos de inducción/cosecha de la corrida, del más nuevo al más viejo."""
    if emergencia:
        return "EMERGENCIA"
    for ev in eventos_etapa:
        d = (ev.get("descripcion") or "").lower()
        if d.startswith("cosecha completada"):
            return "DONE"
        if d.startswith("cosecha iniciada"):
            return "HARVEST"
        if d.startswith("inducción iniciada") or d.startswith("induccion iniciada"):
            return "INDUCED"
    if ultima_fila and ultima_fila.get("rele5") and ultima_fila.get("rele6"):
        return "GROWING"
    return "READY" if inicio is None else "GROWING"


# --------------------------------------------------------------------------- análisis
def _analizar_calibracion(calibraciones):
    """calibraciones: filas de calibracion_sensores, de la más nueva a la más vieja."""
    ultimas = {}
    for c in calibraciones:
        ultimas.setdefault(c.get("sensor"), c)
    salida, alertas = [], []

    for sensor, titulo in (("ph", "pH"), ("od", "OD600"), ("temp", "Temperatura")):
        c = ultimas.get(sensor)
        if not c:
            salida.append({"sensor": titulo, "guardada": False,
                           "alerta": "Sin calibración guardada en la base"})
            continue
        slope, inter = _f(c.get("slope")), _f(c.get("intercept"))
        alerta = None
        if sensor == "od":
            if slope is None or slope <= 0:
                alerta = ("Pendiente de OD600 ≤ 0: calibración inválida, el OD600 siempre dará 0. "
                          "Suele pasar si el blanco se capturó con el cultivo adentro.")
            elif abs(slope) > 50:
                alerta = "Pendiente de OD600 fuera de rango físico (> 50)."
        elif sensor == "ph":
            if slope is None or abs(slope) > 50 or slope == 0:
                alerta = "Pendiente de pH fuera de rango (0 o > 50)."
        elif sensor == "temp":
            if inter is not None and abs(inter) > 10:
                alerta = "Offset de temperatura > 10 °C: revisa el sensor."
        notas = c.get("notas") or ""
        m = _RE_V_BLANCO.search(notas)
        fila = {
            "sensor": titulo, "guardada": True,
            "slope": slope, "intercept": inter,
            "fecha": _iso(c.get("fecha_calibracion")), "notas": notas,
            "v_blanco": float(m.group(1)) if m else None,
            "alerta": alerta,
        }
        salida.append(fila)
        if alerta:
            alertas.append({"nivel": "aviso", "texto": f"Calibración de {titulo}: {alerta}"})

    historial_od = [
        {"fecha": _iso(c.get("fecha_calibracion")), "slope": _f(c.get("slope")),
         "intercept": _f(c.get("intercept")), "notas": c.get("notas") or ""}
        for c in calibraciones if c.get("sensor") == "od"
    ][:5]
    return salida, historial_od, alertas


def construir_diagnostico(ahora, ultima_fila, filas, eventos, eventos_etapa, eventos_naoh,
                          pulsos_corrida, calibraciones, emergencia, inicio, estado_proceso=None):
    """Arma el paquete completo del panel de diagnóstico.

    ahora            datetime ingenuo en hora de Tijuana (como se guarda en la base)
    ultima_fila      última fila de datos_bioreactor (o None)
    filas            filas de los últimos VENTANA_DATOS_MIN minutos, ascendentes
    eventos          eventos de las últimas 6 h, del más nuevo al más viejo
    eventos_etapa    eventos de inducción/cosecha de la corrida, nuevo -> viejo
    eventos_naoh     últimos eventos 'Feedback NaOH' (nuevo -> viejo)
    pulsos_corrida   cuántos pulsos de NaOH hubo en la corrida
    calibraciones    filas de calibracion_sensores, nueva -> vieja
    estado_proceso   fila de estado_proceso (lo que publica la app de escritorio) o None. Si tiene
                     menos de 60 s se usa en lugar de inferir: etapa real, NaOH real, voltaje de OD.
    """
    alertas = []

    def alerta(nivel, texto):
        alertas.append({"nivel": nivel, "texto": texto})

    # ---- datos / conexión
    t_ultima = ultima_fila.get("fecha_hora") if ultima_fila else None
    edad = _seg(ahora, t_ultima)
    if ultima_fila is None:
        alerta("aviso", "La base no tiene lecturas todavía.")
    elif edad is not None and edad > 120:
        alerta("critico", f"Sin datos nuevos hace {edad // 60} min {edad % 60} s: la PC de control o su "
                          "internet están caídos. El Arduino apaga los relés a los 10 s sin comandos.")
    elif edad is not None and edad > 25:
        alerta("aviso", f"Última lectura hace {edad} s (el sistema se marca OFFLINE después de 25 s).")
    if emergencia:
        alerta("critico", "PARO DE EMERGENCIA activo: calefactor, bombas, agitador y aire están apagados.")

    valor_t = _f(ultima_fila.get("temperatura")) if ultima_fila else None
    valor_ph = _f(ultima_fila.get("ph")) if ultima_fila else None
    valor_od = _f(ultima_fila.get("od600")) if ultima_fila else None

    # ---- estado publicado por la app (si está fresco)
    ep = None
    edad_ep = _seg(ahora, estado_proceso.get("actualizado")) if estado_proceso else None
    if estado_proceso and edad_ep is not None and edad_ep <= 60:
        ep = estado_proceso
    elif estado_proceso and edad_ep is not None and ultima_fila is not None and edad is not None and edad <= 25:
        alerta("aviso", f"La app de escritorio no publica su estado desde hace {edad_ep // 60} min "
                        f"({edad_ep % 60} s): las órdenes desde el SCADA quedarían pendientes.")

    # ---- etapa
    if ep and ep.get("etapa"):
        etapa, etapa_inferida = ep["etapa"], False
    else:
        etapa, etapa_inferida = inferir_etapa(emergencia, eventos_etapa, ultima_fila, inicio), True
    etapa_info = {
        "etapa": etapa, "inferida": etapa_inferida,
        "inicio_corrida": _iso(inicio),
        "duracion_min": int((ahora - inicio).total_seconds() // 60) if inicio else None,
        "pulsos_naoh_corrida": pulsos_corrida,
    }

    def en_ventana(minutos, prefijo):
        corte = ahora - timedelta(minutes=minutos)
        return [e for e in eventos
                if e.get("hora") and e["hora"] >= corte
                and (e.get("descripcion") or "").lower().startswith(prefijo.lower())]

    # ---- temperatura
    cortes_t = en_ventana(VENTANA_SENSOR_MIN, "FALLA: sensor de temperatura")
    calef = bool(ultima_fila.get("rele1")) if ultima_fila else False
    estado_t = "ok"
    resumen_t = "Dentro del rango"
    if valor_t is None:
        estado_t, resumen_t = "aviso", "Sin lectura"
    elif valor_t <= 1:
        estado_t, resumen_t = "aviso", "Lectura inválida (sensor desconectado)"
        alerta("aviso", f"Temperatura {valor_t:.2f} °C: sensor desconectado o lectura inválida.")
    elif valor_t > T_MAX + 0.5:
        estado_t, resumen_t = "critico", f"Alta ({valor_t:.1f} °C)"
        alerta("critico", f"Temperatura alta: {valor_t:.1f} °C (máximo {T_MAX} °C).")
    elif valor_t < T_MIN - 1.0:
        estado_t, resumen_t = "aviso", f"Baja ({valor_t:.1f} °C)"
        alerta("aviso", f"Temperatura baja: {valor_t:.1f} °C (mínimo {T_MIN} °C)"
                        f"{' y el calefactor está apagado' if not calef else ''}.")
    elif valor_t < T_MIN:
        estado_t, resumen_t = "info", f"Un poco baja ({valor_t:.1f} °C)"
    if len(cortes_t) >= 3:
        estado_t = "aviso" if estado_t in ("ok", "info") else estado_t
        resumen_t += f" · {len(cortes_t)} cortes del sensor en {VENTANA_SENSOR_MIN} min"
        alerta("aviso", f"El sensor de temperatura se cortó {len(cortes_t)} veces en la última hora "
                        "(lectura 0.00 por unos segundos). Revisa conectores, resistencia pull-up de "
                        "4.7 kΩ y que el cable no corra junto a los de las bombas.")
    elif cortes_t:
        resumen_t += f" · {len(cortes_t)} corte(s) del sensor en {VENTANA_SENSOR_MIN} min"
        alerta("info", f"{len(cortes_t)} corte(s) del sensor de temperatura en la última hora.")
    temperatura = {
        "valor": valor_t, "calefactor_on": calef,
        "cortes_sensor": len(cortes_t),
        "ultimo_corte_s": _seg(ahora, cortes_t[0]["hora"]) if cortes_t else None,
        "estado": estado_t, "resumen": resumen_t,
    }

    # ---- pH y NaOH
    n_filas = len(filas)
    ph_filas = [_f(r.get("ph")) for r in filas]
    ph_filas = [p for p in ph_filas if p is not None]
    bajo_siempre = (n_filas >= 20 and len(ph_filas) >= 20
                    and all(0.5 < p < PH_MIN for p in ph_filas))
    minutos_bajo = None
    if bajo_siempre and len(filas) >= 2:
        minutos_bajo = int((filas[-1]["fecha_hora"] - filas[0]["fecha_hora"]).total_seconds() // 60)

    pulsos_hora = en_ventana(VENTANA_NAOH_MIN, "Feedback NaOH")
    cambios = []
    for e in eventos_naoh[:6]:
        m = _RE_FEEDBACK_PH.search(e.get("descripcion") or "")
        if m:
            a, b = float(m.group(1)), float(m.group(2))
            cambios.append({"hora": _iso(e.get("hora")), "antes": a, "despues": b,
                            "delta": round(b - a, 2)})
    sin_efecto = (len(cambios) >= 4 and all(c["delta"] < 0.05 for c in cambios[:4])
                  and valor_ph is not None and valor_ph < PH_MIN)

    bloqueada, naoh_total = False, None
    for e in eventos:                      # el más nuevo de los dos eventos decide
        d = (e.get("descripcion") or "")
        if "el pH no responde a la dosificación" in d:
            bloqueada = True
            m = _RE_NAOH_TOTAL.search(d)
            naoh_total = float(m.group(1)) if m else None
            break
        if d.startswith("Dosificación de NaOH rehabilitada"):
            break

    if ep:                                  # lo que la app dice ahora manda sobre lo deducido de eventos
        bloqueada = bool(ep.get("naoh_bloqueada"))
        if ep.get("naoh_total_ml") is not None:
            naoh_total = float(ep["naoh_total_ml"])
    ultimo_pulso_s = _seg(ahora, eventos_naoh[0]["hora"]) if eventos_naoh else None
    estado_ph, resumen_ph = "ok", "En rango"
    if valor_ph is None:
        estado_ph, resumen_ph = "aviso", "Sin lectura"
    elif valor_ph <= 0.5:
        estado_ph, resumen_ph = "aviso", "Lectura inválida (sonda desconectada)"
        alerta("aviso", f"pH {valor_ph:.2f}: sonda desconectada o lectura inválida (NaOH bloqueado).")
    elif valor_ph > PH_MAX:
        estado_ph, resumen_ph = "aviso", f"Alto ({valor_ph:.2f})"
        alerta("aviso", f"pH alto: {valor_ph:.2f} (máximo {PH_MAX}). La bomba de NaOH queda bloqueada; "
                        "el sistema no tiene ácido para bajarlo.")
    elif valor_ph < PH_MIN:
        estado_ph, resumen_ph = "aviso", f"Bajo ({valor_ph:.2f})"

    if bloqueada:
        estado_ph = "critico"
        resumen_ph = "Dosificación de NaOH detenida: el pH no responde"
        total = f" (total dosificado: {naoh_total:.1f} mL)" if naoh_total is not None else ""
        alerta("critico", f"Dosificación de NaOH detenida{total}: el pH no responde. Causas probables: "
                          "depósito de NaOH vacío, línea sin cebar o sonda de pH desviada.")
    elif sin_efecto:
        estado_ph = "critico"
        resumen_ph = f"NaOH sin efecto (últimos {len(cambios[:4])} pulsos: pH sin cambio)"
        alerta("critico", f"Los últimos {len(cambios[:4])} pulsos de NaOH no movieron el pH "
                          f"({cambios[0]['antes']:.2f}→{cambios[0]['despues']:.2f}). Probable depósito "
                          "vacío, línea sin cebar o sonda desviada. El pH seguirá bajando mientras el "
                          "cultivo acidifique el medio.")
    elif bajo_siempre and (ultimo_pulso_s is None or ultimo_pulso_s > 600):
        estado_ph = "critico"
        resumen_ph = "pH bajo y sin pulsos de NaOH en los últimos 10 min"
        alerta("critico", f"pH bajo ({valor_ph:.2f} < {PH_MIN}) durante {minutos_bajo or '≥ 2'} min y sin "
                          "pulsos de NaOH recientes: revisa la bomba y el estado de la app.")
    elif valor_ph is not None and 0.5 < valor_ph < PH_MIN:
        resumen_ph = f"Bajo ({valor_ph:.2f}) · dosificando NaOH"
        alerta("info", f"pH bajo ({valor_ph:.2f}); la app está dosificando NaOH.")
    ph = {
        "valor": valor_ph, "minimo": PH_MIN, "bajo_continuo": bajo_siempre,
        "minutos_bajo": minutos_bajo,
        "pulsos_hora": len(pulsos_hora), "ultimo_pulso_s": ultimo_pulso_s,
        "ultimos_cambios": cambios, "bloqueada": bloqueada, "naoh_total_ml": naoh_total,
        "pulso_actual_ml": _f(ep.get("naoh_pulso_ml")) if ep else None,
        "sin_efecto": sin_efecto, "estado": estado_ph, "resumen": resumen_ph,
    }

    # ---- OD600 y bomba de OD
    verif = en_ventana(VENTANA_FLUJO_MIN, "Verificación de flujo OD")
    sin_flujo = [e for e in verif if "SIN FLUJO" in (e.get("descripcion") or "")]
    od_filas = [_f(r.get("od600")) for r in filas]
    od_filas = [o for o in od_filas if o is not None]
    cero_constante = len(od_filas) >= 20 and all(o <= 0.0005 for o in od_filas)
    estado_od, resumen_od = "ok", "Lectura presente"
    if valor_od is None:
        estado_od, resumen_od = "aviso", "Sin lectura"
    if cero_constante:
        estado_od, resumen_od = "aviso", "OD600 en 0.000 de forma constante: lectura inválida"
        alerta("aviso", "OD600 en 0.000 de forma constante: la lectura no es válida (sin blanco guardado, "
                        "calibración incorrecta o sin líquido en el módulo óptico). No significa que "
                        "el cultivo no crezca: mide el OD a mano.")
    if verif and len(sin_flujo) >= 2 and len(sin_flujo) == len(verif):
        estado_od = "aviso"
        resumen_od += f" · bomba de OD sin flujo en {len(sin_flujo)} de {len(verif)} verificaciones"
        alerta("aviso", f"La bomba de OD no mueve líquido: SIN FLUJO en {len(sin_flujo)} de {len(verif)} "
                        f"verificaciones de los últimos {VENTANA_FLUJO_MIN} min. Revisa manguera, relé 7 "
                        "y cableado del sensor de flujo; mientras tanto el OD600 no es confiable.")
    elif sin_flujo:
        resumen_od += f" · {len(sin_flujo)} verificación(es) sin flujo en {VENTANA_FLUJO_MIN} min"
        alerta("info", f"{len(sin_flujo)} de {len(verif)} verificaciones de flujo de OD sin flujo.")
    # voltaje crudo y blanco (solo si la app los publica)
    v_od = _f(ep.get("v_od")) if ep else None
    v_ph_crudo = _f(ep.get("v_ph")) if ep else None
    v0 = _f(ep.get("od_v0")) if ep else None
    cociente = (v_od / v0) if (v_od is not None and v0 and v0 > 0) else None
    if ep:
        if v0 is not None and v0 <= 0:
            estado_od = "aviso"
            resumen_od += " · sin blanco guardado en el Arduino"
            alerta("aviso", "El Arduino no tiene blanco de OD guardado (V0 = 0): el OD600 marcará 0. Captura el "
                            "blanco con medio estéril, sin células, en el módulo óptico.")
        if v_od is not None and not (0.05 <= v_od <= 4.95):
            estado_od = "aviso"
            resumen_od += f" · voltaje de OD fuera de rango ({v_od:.2f} V)"
            alerta("aviso", f"El sensor de OD mide {v_od:.2f} V, fuera de 0.05 a 4.95 V: desconectado, sin "
                            "luz o saturado.")
        elif cociente is not None and cero_constante and cociente >= 1:
            alerta("aviso", f"V = {v_od:.3f} V es igual o mayor al blanco V0 = {v0:.3f} V, así que el OD calculado "
                            "sale en 0. Suele significar que el blanco se tomó con el cultivo adentro, o que el "
                            "módulo óptico no tiene líquido (aire o muestra estancada).")
    od = {
        "v_od": v_od, "v_ph_crudo": v_ph_crudo, "od_v0": v0, "cociente": cociente,
        "raw_edad_s": _seg(ahora, ep.get("raw_ts")) if ep and ep.get("raw_ts") else None,
        "valor": valor_od, "cero_constante": cero_constante,
        "verificaciones": len(verif), "sin_flujo": len(sin_flujo),
        "ultima_verificacion": verif[0]["descripcion"] if verif else None,
        "ultima_verificacion_s": _seg(ahora, verif[0]["hora"]) if verif else None,
        "bomba_on": bool(ultima_fila.get("rele7")) if ultima_fila else False,
        "estado": estado_od, "resumen": resumen_od,
    }

    # ---- calibración vigente
    cal, hist_od, alertas_cal = _analizar_calibracion(calibraciones)
    alertas.extend(alertas_cal)

    orden = {"critico": 0, "aviso": 1, "info": 2}
    alertas.sort(key=lambda a: orden.get(a["nivel"], 3))

    return {
        "generado": _iso(ahora),
        "ultima_lectura": _iso(t_ultima),
        "ultima_lectura_s": edad,
        "emergencia": bool(emergencia),
        "app": ({"edad_s": edad_ep, "version": estado_proceso.get("version_app")}
                if estado_proceso else None),
        "app_conectada": ep is not None,
        "etapa": etapa_info,
        "temperatura": temperatura,
        "ph": ph,
        "od": od,
        "calibracion": cal,
        "calibracion_od_historial": hist_od,
        "alertas": alertas,
        "limites": {"t_min": T_MIN, "t_max": T_MAX, "ph_min": PH_MIN, "ph_max": PH_MAX},
    }
