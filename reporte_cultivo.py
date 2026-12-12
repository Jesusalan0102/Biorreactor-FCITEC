"""
reporte_cultivo.py - Reporte completo de un cultivo en Excel (.xlsx) y PDF.

No depende de Tkinter ni de la base de datos: recibe los datos ya leídos y escribe los archivos.
Lo usa controlfisicoV2.py (botón "Generar Reporte" y de forma automática al terminar la cosecha).

    generar_reporte(carpeta, meta, lecturas, eventos, calibraciones, parametros, hitos)
        -> {"xlsx": ruta, "pdf": ruta, "resumen": dict}

Entradas
  meta          dict: inicio, fin (datetime), version, usuario, fuente, completo (bool)
  lecturas      lista de dicts con fecha_hora (datetime o "YYYY-MM-DD HH:MM:SS"), temperatura, ph, od600,
                rele1..rele7, flujo_litros_acum, ...
  eventos       lista de (datetime, texto)
  calibraciones lista de dicts: sensor, slope, intercept, fecha_calibracion, notas
  parametros    dict ruta -> valor (la misma que parametros_proceso.json)
  hitos         lista de (datetime, etapa) en orden: GROWING, INDUCED, HARVEST, DONE, EMERGENCIA...
"""

import io
import os
from bisect import bisect_right
from datetime import datetime, timedelta

# Rangos de validez de los sensores (mismos criterios que usa la app para ignorar lecturas basura)
try:
    from control_limites import temperatura_valida, ph_valido
except Exception:  # pragma: no cover - el módulo siempre va junto
    def temperatura_valida(t):
        return t is not None and 1 < t < 100

    def ph_valido(p):
        return p is not None and 0.5 < p < 13.5

ETAPAS_ORDEN = ["READY", "GROWING", "INDUCED", "HARVEST", "DONE"]
NOMBRES_RELES = {
    1: "Calefactor", 2: "Bomba pH (NaOH)", 3: "Bomba IPTG", 4: "Bomba cosecha",
    5: "Agitador", 6: "Bomba de aire", 7: "Bomba de OD",
}
PUNTOS_MAX_GRAFICA = 2500


# ----------------------------------------------------------------------------------------- utilidades
def _dt(valor):
    if isinstance(valor, datetime):
        return valor.replace(tzinfo=None)
    if valor is None:
        return None
    texto = str(valor).strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(texto, fmt)
        except ValueError:
            continue
    return None


def _num(valor):
    try:
        if valor is None or valor == "":
            return None
        return float(valor)
    except (TypeError, ValueError):
        return None


def _fmt_duracion(segundos):
    if segundos is None:
        return "—"
    segundos = int(max(0, segundos))
    h, r = divmod(segundos, 3600)
    m, s = divmod(r, 60)
    return f"{h} h {m:02d} min {s:02d} s"


def _fmt_fecha(d):
    return d.strftime("%Y-%m-%d %H:%M:%S") if d else "—"


def _fmt(v, dec=2, unidad=""):
    if v is None:
        return "—"
    return f"{v:.{dec}f}{unidad}"


def _decimar(seq, maximo=PUNTOS_MAX_GRAFICA):
    if len(seq) <= maximo:
        return seq
    paso = len(seq) / maximo
    return [seq[int(i * paso)] for i in range(maximo)]


def _con_cortes(puntos, umbral_s=90.0):
    """Recibe [(datetime, valor)] ya ordenado y mete un (datetime, None) donde hay un hueco mayor que
    umbral_s, para que la gráfica corte la línea en vez de unir con una recta dos tramos separados."""
    salida = []
    for i, (t, v) in enumerate(puntos):
        if i and (t - puntos[i - 1][0]).total_seconds() > umbral_s:
            salida.append((puntos[i - 1][0] + timedelta(seconds=1), None))
        salida.append((t, v))
    return salida


def _normalizar(lecturas):
    """Convierte fechas/números, descarta filas sin fecha y ordena por hora (sin duplicados exactos)."""
    vistos, filas = set(), []
    for l in lecturas:
        t = _dt(l.get("fecha_hora"))
        if t is None or t in vistos:
            continue
        vistos.add(t)
        fila = dict(l)
        fila["fecha_hora"] = t
        for k in ("temperatura", "ph", "od600", "flujo_litros_acum"):
            fila[k] = _num(l.get(k))
        for n in range(1, 8):
            fila[f"rele{n}"] = 1 if _num(l.get(f"rele{n}")) else 0
        filas.append(fila)
    filas.sort(key=lambda f: f["fecha_hora"])
    return filas


def _etapa_en(hitos_t, hitos_e, t):
    """Etapa vigente en el instante t, ignorando EMERGENCIA (se reporta aparte)."""
    i = bisect_right(hitos_t, t) - 1
    while i >= 0 and hitos_e[i] == "EMERGENCIA":
        i -= 1
    return hitos_e[i] if i >= 0 else "READY"


def _transiciones(filas, clave):
    """Cuántas veces pasó de apagado a encendido (= pulsos) y fracción de muestras encendido."""
    prev, n, on = 0, 0, 0
    for f in filas:
        v = f[clave]
        if v and not prev:
            n += 1
        on += v
        prev = v
    return n, (on / len(filas) if filas else 0.0)


def _tiempo_encendido(filas, clave, tope_hueco=120.0):
    """Segundos con el relé encendido (integra entre muestras; huecos > tope_hueco no suman)."""
    total = 0.0
    for a, b in zip(filas, filas[1:]):
        dt = (b["fecha_hora"] - a["fecha_hora"]).total_seconds()
        if a[clave] and dt <= tope_hueco:
            total += dt
    return total


def _huecos(filas, umbral_s=60.0):
    lista = []
    for a, b in zip(filas, filas[1:]):
        dt = (b["fecha_hora"] - a["fecha_hora"]).total_seconds()
        if dt > umbral_s:
            lista.append((a["fecha_hora"], b["fecha_hora"], dt))
    return lista


def _param(parametros, ruta, defecto):
    v = parametros.get(ruta, defecto)
    return defecto if v is None else v


# ----------------------------------------------------------------------------------------- análisis
def analizar(meta, lecturas, eventos, parametros, hitos):
    filas = _normalizar(lecturas)
    hitos = sorted([(_dt(t), e) for t, e in hitos if _dt(t)], key=lambda x: x[0])
    hitos_t = [t for t, _ in hitos]
    hitos_e = [e for _, e in hitos]
    for f in filas:
        f["etapa"] = _etapa_en(hitos_t, hitos_e, f["fecha_hora"])

    inicio = _dt(meta.get("inicio")) or (filas[0]["fecha_hora"] if filas else None)
    fin = _dt(meta.get("fin")) or (filas[-1]["fecha_hora"] if filas else None)
    r = {"filas": filas, "hitos": hitos, "inicio": inicio, "fin": fin}
    r["duracion_s"] = (fin - inicio).total_seconds() if inicio and fin else None
    r["n_lecturas"] = len(filas)

    t_min = _param(parametros, "rango_control.temperatura.min", 36.5)
    t_max = _param(parametros, "rango_control.temperatura.max", 37.5)
    ph_min = _param(parametros, "rango_control.ph.min", 6.8)
    ph_max = _param(parametros, "rango_control.ph.max", 7.2)
    od_ind = _param(parametros, "rango_control.od600_induccion", 0.7)
    od_cos = _param(parametros, "rango_control.od600_cosecha", 2.0)
    r.update(rng_t_min=t_min, rng_t_max=t_max, rng_ph_min=ph_min, rng_ph_max=ph_max, od_ind=od_ind, od_cos=od_cos)

    # Solo etapas de cultivo activo para "tiempo en rango" (no cuenta READY/DONE: el vaso está vacío o parado)
    activas = [f for f in filas if f["etapa"] in ("GROWING", "INDUCED", "HARVEST")]
    for nombre, clave, valido, lo, hi in (
            ("temp", "temperatura", temperatura_valida, t_min, t_max),
            ("ph", "ph", ph_valido, ph_min, ph_max)):
        todas = [f[clave] for f in filas if f[clave] is not None and valido(f[clave])]
        act = [f[clave] for f in activas if f[clave] is not None and valido(f[clave])]
        r[f"{nombre}_n_invalidas"] = sum(1 for f in filas if f[clave] is None or not valido(f[clave]))
        r[f"{nombre}_min"] = min(todas) if todas else None
        r[f"{nombre}_max"] = max(todas) if todas else None
        r[f"{nombre}_prom"] = sum(todas) / len(todas) if todas else None
        r[f"{nombre}_pct_rango"] = (100.0 * sum(1 for v in act if lo <= v <= hi) / len(act)) if act else None
        r[f"{nombre}_pct_activas"] = len(act)

    od = [f["od600"] for f in filas if f["od600"] is not None]
    r["od_ini"] = od[0] if od else None
    r["od_fin"] = od[-1] if od else None
    r["od_max"] = max(od) if od else None

    def _primero(etapa):
        for t, e in hitos:
            if e == etapa:
                return t
        return None

    def _od_en(t):
        if t is None or not filas:
            return None
        i = min(bisect_right([f["fecha_hora"] for f in filas], t), len(filas) - 1)
        return filas[i]["od600"]

    r["t_inicio_cultivo"] = _primero("GROWING")
    r["t_induccion"] = _primero("INDUCED")
    r["t_cosecha"] = _primero("HARVEST")
    r["t_done"] = _primero("DONE")
    r["od_induccion"] = _od_en(r["t_induccion"])
    r["od_cosecha"] = _od_en(r["t_cosecha"])
    base = r["t_inicio_cultivo"] or inicio

    def _desde_inicio(t):
        return (t - base).total_seconds() if t and base else None

    r["dur_a_induccion_s"] = _desde_inicio(r["t_induccion"])
    r["dur_a_cosecha_s"] = _desde_inicio(r["t_cosecha"])
    r["dur_induccion_a_cosecha_s"] = ((r["t_cosecha"] - r["t_induccion"]).total_seconds()
                                      if r["t_cosecha"] and r["t_induccion"] else None)
    r["dur_cosecha_s"] = ((r["t_done"] - r["t_cosecha"]).total_seconds()
                          if r["t_done"] and r["t_cosecha"] else None)

    # Actuadores
    r["actuadores"] = {}
    for n in range(1, 8):
        pulsos, frac = _transiciones(filas, f"rele{n}")
        r["actuadores"][n] = {"pulsos": pulsos, "pct_on": 100 * frac,
                              "seg_on": _tiempo_encendido(filas, f"rele{n}")}

    ev_iptg = sum(1 for _, d in eventos if str(d).startswith("Pulso de IPTG") and "completado" in str(d))
    if ev_iptg:
        r["actuadores"][3]["pulsos"] = max(r["actuadores"][3]["pulsos"], ev_iptg)
        r["actuadores"][3]["nota"] = "según eventos (el pulso dura menos que el intervalo de muestreo)"

    # Calefactor en etapas donde no debería estar
    r["calefactor_en_cosecha"] = sum(1 for f in filas if f["etapa"] in ("HARVEST", "DONE") and f["rele1"])

    # Continuidad del registro
    huecos = _huecos(filas)
    r["huecos"] = huecos
    r["tiempo_sin_datos_s"] = sum(h[2] for h in huecos)

    # Eventos
    ev = sorted([(_dt(t), str(d)) for t, d in eventos if _dt(t)], key=lambda x: x[0])
    r["eventos"] = ev
    low = [(t, d) for t, d in ev]
    r["alarmas"] = [(t, d) for t, d in low if any(k in d.upper() for k in ("ALARMA", "FALLA", "EMERGENCIA", "ERROR"))]
    r["hubo_emergencia"] = any(e == "EMERGENCIA" for _, e in hitos) or any("EMERGENCIA" in d.upper() for _, d in ev)
    # Tiempo por encima del máximo y temperatura máxima durante el cultivo activo
    sobre = 0.0
    for a, b in zip(filas, filas[1:]):
        dt = (b["fecha_hora"] - a["fecha_hora"]).total_seconds()
        if (a["etapa"] in ("GROWING", "INDUCED", "HARVEST") and a["temperatura"] is not None
                and temperatura_valida(a["temperatura"]) and a["temperatura"] > t_max and dt <= 120):
            sobre += dt
    r["seg_sobre_tmax"] = sobre
    r["flujo_total_l"] = max([f["flujo_litros_acum"] for f in filas if f["flujo_litros_acum"] is not None] or [0.0])

    r["evaluacion"] = _evaluar(r, meta)
    return r


def _evaluar(r, meta):
    """Lista de (estado, comprobación, detalle). estado: OK / ATENCIÓN / FALLA."""
    out = []

    def add(ok, titulo, detalle, grave=True):
        out.append(("OK" if ok else ("FALLA" if grave else "ATENCIÓN"), titulo, detalle))

    add(r["t_induccion"] is not None, "Inducción realizada",
        f"OD600 al inducir: {_fmt(r['od_induccion'], 3)} (umbral {r['od_ind']})" if r["t_induccion"]
        else "El cultivo no llegó a la etapa de inducción.")
    od_c = r["od_cosecha"]
    add(r["t_cosecha"] is not None, "Cosecha iniciada",
        f"OD600 al cosechar: {_fmt(od_c, 3)} (umbral {r['od_cos']})" if r["t_cosecha"]
        else "No se alcanzó el OD de cosecha.")
    add(r["t_done"] is not None, "Cosecha completada (etapa DONE)",
        f"Duración de la cosecha: {_fmt_duracion(r['dur_cosecha_s'])}" if r["t_done"]
        else "El cultivo no terminó la cosecha.")
    if r["dur_induccion_a_cosecha_s"] is not None:
        h = r["dur_induccion_a_cosecha_s"] / 3600
        add(h >= 1.0, "Tiempo de expresión tras la inducción",
            f"{_fmt_duracion(r['dur_induccion_a_cosecha_s'])} entre IPTG y cosecha"
            + ("" if h >= 1.0 else " (menos de 1 h: posible lectura de OD errónea)"), grave=False)
    tmax = r["temp_max"]
    if tmax is not None:
        add(tmax <= r["rng_t_max"] + 0.5 and r["seg_sobre_tmax"] < 300, "Sin sobrecalentamiento",
            f"Máxima {tmax:.1f} °C; {_fmt_duracion(r['seg_sobre_tmax'])} por encima de {r['rng_t_max']} °C"
            + ("" if tmax <= 40 else " (arriba de 40 °C el cultivo sufre estrés térmico)"), grave=tmax > 40)
    for nombre, etiqueta, unidad in (("temp", "Temperatura", "°C"), ("ph", "pH", "")):
        pct = r[f"{nombre}_pct_rango"]
        if pct is None:
            add(False, f"{etiqueta} dentro de rango", "Sin lecturas válidas durante el cultivo activo.")
        else:
            lo = r["rng_t_min"] if nombre == "temp" else r["rng_ph_min"]
            hi = r["rng_t_max"] if nombre == "temp" else r["rng_ph_max"]
            add(pct >= 90, f"{etiqueta} dentro de rango ({lo}–{hi}{(' ' + unidad) if unidad else ''})",
                f"{pct:.1f} % del tiempo de cultivo activo", grave=pct < 70)
        inval = r[f"{nombre}_n_invalidas"]
        add(inval == 0, f"Lecturas válidas de {etiqueta.lower()}",
            "Todas las lecturas fueron válidas." if inval == 0 else f"{inval} lectura(s) inválida(s) (sensor desconectado o en 0).",
            grave=False)
    add(r["calefactor_en_cosecha"] == 0, "Calefactor apagado durante/después de la cosecha",
        "Sí." if r["calefactor_en_cosecha"] == 0 else f"{r['calefactor_en_cosecha']} muestras con el calefactor encendido.",
        grave=False)
    add(not r["hubo_emergencia"], "Sin paros de emergencia",
        "No hubo." if not r["hubo_emergencia"] else "Hubo al menos un paro de emergencia (ver eventos).", grave=False)
    mins = r["tiempo_sin_datos_s"] / 60
    add(mins < 5, "Registro continuo de datos",
        "Sin huecos relevantes." if mins < 5 else f"{len(r['huecos'])} huecos, {mins:.1f} min sin datos en total.",
        grave=False)
    if meta.get("fuente_incompleta"):
        add(False, "Fuente de los datos", "La base de datos no respondió: el reporte usa el respaldo local y "
            "puede estar incompleto.", grave=False)
    return out


# ----------------------------------------------------------------------------------------- Excel
def _escribir_excel(ruta, meta, r, eventos, calibraciones, parametros):
    import xlsxwriter

    wb = xlsxwriter.Workbook(ruta, {"remove_timezone": True, "constant_memory": False})
    f_tit = wb.add_format({"bold": True, "font_size": 16, "font_color": "#0d47a1"})
    f_h = wb.add_format({"bold": True, "bg_color": "#0d47a1", "font_color": "#ffffff", "border": 1,
                         "align": "center", "valign": "vcenter", "text_wrap": True})
    f_b = wb.add_format({"bold": True})
    f_t = wb.add_format({"num_format": "yyyy-mm-dd hh:mm:ss"})
    f_2 = wb.add_format({"num_format": "0.00"})
    f_3 = wb.add_format({"num_format": "0.000"})
    f_wrap = wb.add_format({"text_wrap": True, "valign": "top"})
    f_ok = wb.add_format({"bg_color": "#c8e6c9", "font_color": "#1b5e20", "bold": True, "align": "center"})
    f_at = wb.add_format({"bg_color": "#fff9c4", "font_color": "#795548", "bold": True, "align": "center"})
    f_fa = wb.add_format({"bg_color": "#ffcdd2", "font_color": "#b71c1c", "bold": True, "align": "center"})

    # ---- Resumen
    ws = wb.add_worksheet("Resumen")
    ws.set_column(0, 0, 44)
    ws.set_column(1, 1, 34)
    ws.set_column(2, 2, 70)
    ws.write(0, 0, "Reporte de cultivo — Biorreactor FCITEC", f_tit)
    filas = [
        ("Inicio del registro", _fmt_fecha(r["inicio"])),
        ("Fin del registro", _fmt_fecha(r["fin"])),
        ("Duración total", _fmt_duracion(r["duracion_s"])),
        ("Inicio del cultivo (GROWING)", _fmt_fecha(r["t_inicio_cultivo"])),
        ("Inducción con IPTG", _fmt_fecha(r["t_induccion"])),
        ("   OD600 al inducir", _fmt(r["od_induccion"], 3)),
        ("   Tiempo desde el inicio del cultivo", _fmt_duracion(r["dur_a_induccion_s"])),
        ("Inicio de cosecha", _fmt_fecha(r["t_cosecha"])),
        ("   OD600 al cosechar", _fmt(r["od_cosecha"], 3)),
        ("   Tiempo de expresión (IPTG → cosecha)", _fmt_duracion(r["dur_induccion_a_cosecha_s"])),
        ("Cosecha completada (DONE)", _fmt_fecha(r["t_done"])),
        ("   Duración de la cosecha", _fmt_duracion(r["dur_cosecha_s"])),
        ("OD600 inicial / final / máximo", f"{_fmt(r['od_ini'], 3)} / {_fmt(r['od_fin'], 3)} / {_fmt(r['od_max'], 3)}"),
        ("Temperatura mín / prom / máx (°C)",
         f"{_fmt(r['temp_min'])} / {_fmt(r['temp_prom'])} / {_fmt(r['temp_max'])}"),
        ("   % del cultivo activo en rango", _fmt(r["temp_pct_rango"], 1, " %")),
        ("pH mín / prom / máx", f"{_fmt(r['ph_min'])} / {_fmt(r['ph_prom'])} / {_fmt(r['ph_max'])}"),
        ("   % del cultivo activo en rango", _fmt(r["ph_pct_rango"], 1, " %")),
        ("Lecturas registradas", str(r["n_lecturas"])),
        ("Tiempo sin datos (huecos > 60 s)", f"{_fmt_duracion(r['tiempo_sin_datos_s'])} en {len(r['huecos'])} huecos"),
        ("Paros de emergencia / alarmas en eventos", f"{'sí' if r['hubo_emergencia'] else 'no'} / {len(r['alarmas'])}"),
        ("Versión de la app", str(meta.get("version", "—"))),
        ("Usuario", str(meta.get("usuario", "—"))),
        ("Fuente de los datos", str(meta.get("fuente", "Base de datos"))),
        ("Reporte generado", _fmt_fecha(datetime.now())),
    ]
    row = 2
    for k, v in filas:
        ws.write(row, 0, k, f_b)
        ws.write(row, 1, v)
        row += 1
    row += 1
    ws.write(row, 0, "Evaluación del cultivo", f_tit)
    row += 1
    for c, h in enumerate(("Comprobación", "Estado", "Detalle")):
        ws.write(row, c, h, f_h)
    row += 1
    for estado, titulo, detalle in r["evaluacion"]:
        ws.write(row, 0, titulo, f_wrap)
        ws.write(row, 1, estado, {"OK": f_ok, "ATENCIÓN": f_at, "FALLA": f_fa}[estado])
        ws.write(row, 2, detalle, f_wrap)
        row += 1
    row += 1
    ws.write(row, 0, "Actuadores", f_tit)
    row += 1
    for c, h in enumerate(("Actuador", "Activaciones", "Tiempo encendido")):
        ws.write(row, c, h, f_h)
    row += 1
    for n, a in r["actuadores"].items():
        ws.write(row, 0, f"Relé {n} · {NOMBRES_RELES[n]}")
        ws.write(row, 1, a["pulsos"])
        ws.write(row, 2, f"{_fmt_duracion(a['seg_on'])}  ({a['pct_on']:.1f} % de las muestras)"
                 + (f"  · activaciones {a['nota']}" if a.get("nota") else ""))
        row += 1

    # ---- Datos
    wd = wb.add_worksheet("Datos")
    cols = ["Fecha y hora", "Etapa", "Temperatura (°C)", "pH", "OD600"] + \
           [f"Relé {n} {NOMBRES_RELES[n]}" for n in range(1, 8)] + ["Flujo acum. (L)"]
    for c, h in enumerate(cols):
        wd.write(0, c, h, f_h)
    wd.set_row(0, 32)
    wd.set_column(0, 0, 20)
    wd.set_column(1, 1, 11)
    wd.set_column(2, 4, 12)
    wd.set_column(5, 11, 13)
    wd.set_column(12, 12, 13)
    for i, f in enumerate(r["filas"], start=1):
        wd.write_datetime(i, 0, f["fecha_hora"], f_t)
        wd.write(i, 1, f["etapa"])
        for c, k, fmt in ((2, "temperatura", f_2), (3, "ph", f_2), (4, "od600", f_3)):
            if f[k] is not None:
                wd.write_number(i, c, f[k], fmt)
        for n in range(1, 8):
            wd.write_number(i, 4 + n, f[f"rele{n}"])
        if f["flujo_litros_acum"] is not None:
            wd.write_number(i, 12, f["flujo_litros_acum"], f_3)
    wd.freeze_panes(1, 0)
    if r["filas"]:
        wd.autofilter(0, 0, len(r["filas"]), len(cols) - 1)

    # ---- Eventos
    we = wb.add_worksheet("Eventos")
    we.set_column(0, 0, 20)
    we.set_column(1, 1, 120)
    we.write(0, 0, "Hora", f_h)
    we.write(0, 1, "Descripción", f_h)
    for i, (t, d) in enumerate(eventos, start=1):
        we.write_datetime(i, 0, t, f_t)
        we.write(i, 1, d)
    we.freeze_panes(1, 0)

    # ---- Hitos de etapa
    wh = wb.add_worksheet("Etapas")
    wh.set_column(0, 0, 20)
    wh.set_column(1, 1, 16)
    wh.write(0, 0, "Hora", f_h)
    wh.write(0, 1, "Etapa", f_h)
    for i, (t, e) in enumerate(r["hitos"], start=1):
        wh.write_datetime(i, 0, t, f_t)
        wh.write(i, 1, e)

    # ---- Parámetros
    wp = wb.add_worksheet("Parámetros")
    wp.set_column(0, 0, 52)
    wp.set_column(1, 1, 24)
    wp.write(0, 0, "Parámetro", f_h)
    wp.write(0, 1, "Valor", f_h)
    for i, (k, v) in enumerate(sorted(parametros.items()), start=1):
        wp.write(i, 0, k)
        wp.write(i, 1, str(v) if isinstance(v, (list, dict)) else v)

    # ---- Calibración
    wc = wb.add_worksheet("Calibración")
    for c, (h, w) in enumerate((("Sensor", 14), ("Pendiente", 14), ("Ordenada", 14), ("Fecha", 20), ("Notas", 50))):
        wc.write(0, c, h, f_h)
        wc.set_column(c, c, w)
    for i, c in enumerate(calibraciones, start=1):
        wc.write(i, 0, c.get("sensor"))
        wc.write(i, 1, _num(c.get("slope")))
        wc.write(i, 2, _num(c.get("intercept")))
        fc = _dt(c.get("fecha_calibracion"))
        if fc:
            wc.write_datetime(i, 3, fc, f_t)
        wc.write(i, 4, c.get("notas") or "")

    # ---- Gráficas (con una tabla reducida para que Excel no se ponga lento con 24 h de datos)
    wg = wb.add_worksheet("Gráficas")
    red = []
    for i, f in enumerate(_decimar(r["filas"], 1500)):
        if red and (f["fecha_hora"] - red[-1]["fecha_hora"]).total_seconds() > 90:
            red.append({"fecha_hora": red[-1]["fecha_hora"] + timedelta(seconds=1), "temperatura": None,
                        "ph": None, "od600": None})
        red.append(f)
    wg.write(0, 0, "Hora", f_h)
    wg.write(0, 1, "Temp (°C)", f_h)
    wg.write(0, 2, "pH", f_h)
    wg.write(0, 3, "OD600", f_h)
    wg.set_column(0, 0, 20)
    for i, f in enumerate(red, start=1):
        wg.write_datetime(i, 0, f["fecha_hora"], f_t)
        if f["temperatura"] is not None and temperatura_valida(f["temperatura"]):
            wg.write_number(i, 1, f["temperatura"])
        if f["ph"] is not None and ph_valido(f["ph"]):
            wg.write_number(i, 2, f["ph"])
        if f["od600"] is not None:
            wg.write_number(i, 3, f["od600"])
    n = len(red)
    if n:
        for idx, (col, titulo, eje, ymin, ymax, color) in enumerate((
                (1, "Temperatura", "°C", r["rng_t_min"] - 2, r["rng_t_max"] + 2, "#d32f2f"),
                (2, "pH", "pH", min(r["rng_ph_min"] - 1, 5.0), max(r["rng_ph_max"] + 1, 8.0), "#2e7d32"),
                (3, "OD600", "OD600", 0, None, "#1565c0"))):
            ch = wb.add_chart({"type": "scatter", "subtype": "straight"})
            ch.add_series({"name": titulo,
                           "categories": ["Gráficas", 1, 0, n, 0],
                           "values": ["Gráficas", 1, col, n, col],
                           "line": {"color": color, "width": 1.25}})
            ch.set_title({"name": titulo})
            ch.set_x_axis({"date_axis": True, "num_format": "dd/mm hh:mm", "major_gridlines": {"visible": False}})
            y = {"name": eje, "min": ymin}
            if ymax is not None:
                y["max"] = ymax
            ch.set_y_axis(y)
            ch.set_legend({"none": True})
            ch.show_blanks_as("gap")
            ch.set_size({"width": 900, "height": 300})
            wg.insert_chart(1 + idx * 16, 5, ch)
    wb.close()


# ----------------------------------------------------------------------------------------- PDF
def _decimar_con_cortes(pts, maximo=PUNTOS_MAX_GRAFICA):
    """Reduce la cantidad de puntos sin perder los cortes (None) que marcan los huecos."""
    if len(pts) <= maximo:
        return pts
    paso = len(pts) / maximo
    salida, ult_corte = [], -1
    for i, p in enumerate(pts):
        if p[1] is None:
            salida.append(p)
            ult_corte = i
        elif int(i / paso) != int((i - 1) / paso) or i == 0 or ult_corte == i - 1:
            salida.append(p)
    return salida


def _grafica_png(r, clave, titulo, ylabel, color, banda=None, ylim=None, valido=None):
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.figure import Figure
    import matplotlib.dates as mdates

    fig = Figure(figsize=(10, 3.0), dpi=130)
    FigureCanvasAgg(fig)
    ax = fig.add_subplot(111)
    pts = [(f["fecha_hora"], f[clave]) for f in r["filas"]
           if f[clave] is not None and (valido is None or valido(f[clave]))]
    # El umbral de hueco se calcula con los puntos completos (no con los decimados)
    pts = _con_cortes(pts, 90.0)
    pts = _decimar_con_cortes(pts)
    if pts:
        ax.plot([p[0] for p in pts], [float("nan") if p[1] is None else p[1] for p in pts], color=color, lw=1.1)
    if banda:
        ax.axhspan(banda[0], banda[1], color="#4caf50", alpha=0.12, label="Rango objetivo")
    for t, e in r["hitos"]:
        if e in ("INDUCED", "HARVEST", "DONE", "EMERGENCIA"):
            ax.axvline(t, color="#555555", ls="--", lw=0.8)
            ax.annotate(e, (t, 1.0), xycoords=("data", "axes fraction"), rotation=90, fontsize=7,
                        va="top", ha="right", color="#333333")
    if clave == "od600":
        ax.axhline(r["od_ind"], color="#ef6c00", ls=":", lw=0.9)
        ax.axhline(r["od_cos"], color="#6a1b9a", ls=":", lw=0.9)
    if ylim:
        ax.set_ylim(*ylim)
    ax.set_title(titulo, fontsize=10, loc="left")
    ax.set_ylabel(ylabel, fontsize=8)
    ax.grid(alpha=0.25)
    ax.tick_params(labelsize=7)
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%d/%m %H:%M"))
    fig.autofmt_xdate(rotation=0, ha="center")
    fig.tight_layout()
    buf = io.BytesIO()
    fig.savefig(buf, format="png")
    buf.seek(0)
    return buf


def _escribir_pdf(ruta, meta, r, eventos, calibraciones, parametros):
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import cm
    from reportlab.platypus import (Image, KeepTogether, PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table,
                                    TableStyle)

    est = getSampleStyleSheet()
    h1 = ParagraphStyle("h1", parent=est["Title"], fontSize=20, textColor=colors.HexColor("#0d47a1"), alignment=0)
    h2 = ParagraphStyle("h2", parent=est["Heading2"], textColor=colors.HexColor("#0d47a1"), spaceBefore=10)
    nor = ParagraphStyle("nor", parent=est["BodyText"], fontSize=9, leading=12)
    peq = ParagraphStyle("peq", parent=nor, fontSize=7.5, leading=9.5)

    def tabla(datos, anchos, cabecera=True, estilo_extra=None):
        t = Table(datos, colWidths=anchos, repeatRows=1 if cabecera else 0)
        base = [("FONTSIZE", (0, 0), (-1, -1), 8), ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("GRID", (0, 0), (-1, -1), 0.25, colors.HexColor("#b0bec5")),
                ("ROWBACKGROUNDS", (0, 1 if cabecera else 0), (-1, -1), [colors.white, colors.HexColor("#f5f7fa")])]
        if cabecera:
            base += [("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#0d47a1")),
                     ("TEXTCOLOR", (0, 0), (-1, 0), colors.white), ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold")]
        t.setStyle(TableStyle(base + (estilo_extra or [])))
        return t

    def P(txt, st=peq):
        return Paragraph(str(txt).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"), st)

    def pie(canvas, doc):
        canvas.saveState()
        canvas.setFont("Helvetica", 7)
        canvas.setFillColor(colors.HexColor("#607d8b"))
        canvas.drawString(1.5 * cm, 1.0 * cm, f"Biorreactor FCITEC · app {meta.get('version', '')} · "
                          f"generado {datetime.now():%Y-%m-%d %H:%M}")
        canvas.drawRightString(A4[0] - 1.5 * cm, 1.0 * cm, f"Página {doc.page}")
        canvas.restoreState()

    doc = SimpleDocTemplate(ruta, pagesize=A4, leftMargin=1.5 * cm, rightMargin=1.5 * cm,
                            topMargin=1.5 * cm, bottomMargin=1.8 * cm,
                            title="Reporte de cultivo — Biorreactor FCITEC", author="Biorreactor FCITEC")
    ancho = A4[0] - 3 * cm
    el = [Paragraph("Reporte de cultivo", h1),
          Paragraph("Biorreactor FCITEC — E. coli, inducción con IPTG y cosecha", nor), Spacer(1, 8)]

    # Veredicto
    graves = [e for e in r["evaluacion"] if e[0] == "FALLA"]
    atencion = [e for e in r["evaluacion"] if e[0] == "ATENCIÓN"]
    if graves:
        veredicto, col = "CULTIVO NO COMPLETADO / CON FALLAS", "#b71c1c"
    elif atencion:
        veredicto, col = "CULTIVO COMPLETADO CON OBSERVACIONES", "#ef6c00"
    else:
        veredicto, col = "CULTIVO COMPLETADO SIN INCIDENCIAS", "#1b5e20"
    el.append(Paragraph(f'<font color="{col}"><b>{veredicto}</b></font>', ParagraphStyle(
        "v", parent=nor, fontSize=13, leading=16)))
    el.append(Spacer(1, 6))

    el.append(Paragraph("Resumen del proceso", h2))
    datos = [
        ["Inicio del registro", _fmt_fecha(r["inicio"]), "Fin del registro", _fmt_fecha(r["fin"])],
        ["Duración total", _fmt_duracion(r["duracion_s"]), "Lecturas", str(r["n_lecturas"])],
        ["Inducción (IPTG)", _fmt_fecha(r["t_induccion"]), "OD600 al inducir", _fmt(r["od_induccion"], 3)],
        ["Inicio de cosecha", _fmt_fecha(r["t_cosecha"]), "OD600 al cosechar", _fmt(r["od_cosecha"], 3)],
        ["Expresión (IPTG→cosecha)", _fmt_duracion(r["dur_induccion_a_cosecha_s"]),
         "Duración cosecha", _fmt_duracion(r["dur_cosecha_s"])],
        ["OD600 ini / fin / máx", f"{_fmt(r['od_ini'], 3)} / {_fmt(r['od_fin'], 3)} / {_fmt(r['od_max'], 3)}",
         "Cosecha completada", _fmt_fecha(r["t_done"])],
        ["Temp mín / prom / máx", f"{_fmt(r['temp_min'])} / {_fmt(r['temp_prom'])} / {_fmt(r['temp_max'])} °C",
         "Temp en rango", _fmt(r["temp_pct_rango"], 1, " %")],
        ["pH mín / prom / máx", f"{_fmt(r['ph_min'])} / {_fmt(r['ph_prom'])} / {_fmt(r['ph_max'])}",
         "pH en rango", _fmt(r["ph_pct_rango"], 1, " %")],
        ["Usuario", str(meta.get("usuario", "—")), "Fuente de datos", str(meta.get("fuente", "Base de datos"))],
    ]
    datos = [[P(c, peq) for c in fila] for fila in datos]
    t = tabla(datos, [3.6 * cm, 5.1 * cm, 3.6 * cm, 5.7 * cm], cabecera=False,
              estilo_extra=[("BACKGROUND", (0, 0), (0, -1), colors.HexColor("#e3f2fd")),
                            ("BACKGROUND", (2, 0), (2, -1), colors.HexColor("#e3f2fd"))])
    el.append(t)

    el.append(Paragraph("Evaluación", h2))
    colores = {"OK": "#c8e6c9", "ATENCIÓN": "#fff9c4", "FALLA": "#ffcdd2"}
    filas = [["Estado", "Comprobación", "Detalle"]]
    extra = []
    for i, (estado, titulo, detalle) in enumerate(r["evaluacion"], start=1):
        filas.append([estado, P(titulo), P(detalle)])
        extra.append(("BACKGROUND", (0, i), (0, i), colors.HexColor(colores[estado])))
    el.append(tabla(filas, [2.0 * cm, 6.4 * cm, 9.6 * cm], estilo_extra=extra))

    el.append(PageBreak())
    el.append(Paragraph("Gráficas del proceso", h2))
    el.append(Paragraph("Líneas punteadas verticales: cambios de etapa. Banda verde: rango objetivo.", peq))
    for clave, titulo, yl, color, banda, ylim, val in (
            ("temperatura", "Temperatura", "°C", "#d32f2f", (r["rng_t_min"], r["rng_t_max"]),
             (max(0, r["rng_t_min"] - 4), r["rng_t_max"] + 4), temperatura_valida),
            ("ph", "pH", "pH", "#2e7d32", (r["rng_ph_min"], r["rng_ph_max"]), (4.5, 8.5), ph_valido),
            ("od600", "OD600 (naranja: umbral de inducción, morado: umbral de cosecha)", "OD600",
             "#1565c0", None, None, None)):
        el.append(Spacer(1, 4))
        el.append(Image(_grafica_png(r, clave, titulo, yl, color, banda, ylim, val), width=ancho,
                        height=ancho * 0.3))

    el.append(PageBreak())
    el.append(Paragraph("Actuadores", h2))
    filas = [["Actuador", "Activaciones", "Tiempo encendido", "% de muestras"]]
    for n, a in r["actuadores"].items():
        filas.append([f"Relé {n} · {NOMBRES_RELES[n]}", str(a["pulsos"]) + (" *" if a.get("nota") else ""),
                      _fmt_duracion(a["seg_on"]), f"{a['pct_on']:.1f} %"])
    el.append(tabla(filas, [6.5 * cm, 3 * cm, 5 * cm, 3.5 * cm]))
    if r["actuadores"][3].get("nota"):
        el.append(Paragraph("* Activaciones de la bomba de IPTG contadas desde los eventos: el pulso dura menos "
                            "que el intervalo de muestreo.", peq))

    el.append(Paragraph("Cambios de etapa", h2))
    filas = [["Hora", "Etapa"]] + [[_fmt_fecha(t), e] for t, e in r["hitos"]]
    el.append(tabla(filas, [5 * cm, 5 * cm]))

    if r["huecos"]:
        el.append(Paragraph("Huecos en el registro (> 60 s)", h2))
        filas = [["Desde", "Hasta", "Duración"]] + [[_fmt_fecha(a), _fmt_fecha(b), _fmt_duracion(d)]
                                                    for a, b, d in r["huecos"][:25]]
        if len(r["huecos"]) > 25:
            filas.append(["…", f"{len(r['huecos']) - 25} huecos más (ver hoja Datos del Excel)", ""])
        el.append(tabla(filas, [5 * cm, 5 * cm, 5 * cm]))

    el.append(Paragraph("Eventos y alarmas", h2))
    importantes = r["alarmas"] if r["alarmas"] else []
    otros = [e for e in eventos if e not in importantes]
    lista = (importantes[:60] + otros[: max(0, 80 - len(importantes[:60]))])
    lista.sort(key=lambda x: x[0])
    filas = [["Hora", "Descripción"]] + [[_fmt_fecha(t), P(d)] for t, d in lista]
    if len(lista) < len(eventos):
        filas.append(["…", P(f"{len(eventos) - len(lista)} eventos más: ver hoja Eventos del Excel.")])
    if len(filas) == 1:
        filas.append(["—", "Sin eventos registrados en el periodo."])
    el.append(tabla(filas, [4 * cm, 14 * cm]))

    el.append(PageBreak())
    el.append(Paragraph("Parámetros del proceso usados", h2))
    filas = [["Parámetro", "Valor"]] + [[P(k), P(v)] for k, v in sorted(parametros.items())]
    el.append(tabla(filas, [11 * cm, 7 * cm]))
    el.append(Paragraph("Calibración de sensores (última de cada sensor)", h2))
    ult = {}
    for c in calibraciones:
        s = c.get("sensor")
        fc = _dt(c.get("fecha_calibracion"))
        if s not in ult or (fc and (_dt(ult[s].get("fecha_calibracion")) or datetime.min) < fc):
            ult[s] = c
    filas = [["Sensor", "Pendiente", "Ordenada", "Fecha", "Notas"]]
    for s, c in sorted(ult.items(), key=lambda kv: str(kv[0])):
        filas.append([str(s), _fmt(_num(c.get("slope")), 4), _fmt(_num(c.get("intercept")), 4),
                      _fmt_fecha(_dt(c.get("fecha_calibracion"))), P(c.get("notas") or "")])
    if len(filas) == 1:
        filas.append(["—", "", "", "", "Sin calibraciones registradas"])
    el.append(tabla(filas, [3 * cm, 3 * cm, 3 * cm, 4 * cm, 5 * cm]))
    doc.build(el, onFirstPage=pie, onLaterPages=pie)


# ----------------------------------------------------------------------------------------- API
def generar_reporte(carpeta, meta, lecturas, eventos, calibraciones, parametros, hitos):
    os.makedirs(carpeta, exist_ok=True)
    r = analizar(meta, lecturas, eventos, parametros, hitos)
    ev = sorted([(_dt(t), str(d)) for t, d in eventos if _dt(t)], key=lambda x: x[0])
    sello = (r["inicio"] or datetime.now()).strftime("%Y%m%d_%H%M")
    base = os.path.join(carpeta, f"Reporte_cultivo_{sello}")
    xlsx, pdf = base + ".xlsx", base + ".pdf"
    _escribir_excel(xlsx, meta, r, ev, calibraciones, parametros)
    _escribir_pdf(pdf, meta, r, ev, calibraciones, parametros)
    resumen = {k: r[k] for k in ("inicio", "fin", "n_lecturas", "t_induccion", "t_cosecha", "t_done",
                                 "temp_pct_rango", "ph_pct_rango")}
    resumen["evaluacion"] = r["evaluacion"]
    return {"xlsx": xlsx, "pdf": pdf, "resumen": resumen}
