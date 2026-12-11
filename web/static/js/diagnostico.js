// Panel DIAGNÓSTICO REMOTO: solo lectura. Consulta /api/diagnostico cada 10 s y la bitácora
// filtrada cada 15 s. Todo el texto se inserta con textContent (nada de innerHTML con datos).

const ETAPAS = {
  READY: "READY (sin cultivo)", GROWING: "GROWING (crecimiento)", INDUCED: "INDUCED (con IPTG)",
  HARVEST: "HARVEST (cosechando)", DONE: "DONE (terminado)", EMERGENCIA: "EMERGENCIA",
};

function el(tag, clase, texto) {
  const e = document.createElement(tag);
  if (clase) e.className = clase;
  if (texto !== undefined && texto !== null) e.textContent = texto;
  return e;
}

function hace(seg) {
  if (seg === null || seg === undefined) return "—";
  if (seg < 90) return `hace ${seg} s`;
  if (seg < 5400) return `hace ${Math.round(seg / 60)} min`;
  return `hace ${(seg / 3600).toFixed(1)} h`;
}

function duracion(min) {
  if (min === null || min === undefined) return "—";
  return min < 90 ? `${min} min` : `${Math.floor(min / 60)} h ${min % 60} min`;
}

function fmt(v, d) {
  return v === null || v === undefined ? "—" : Number(v).toFixed(d);
}

function tarjeta(titulo, valor, detalles, estado) {
  const c = el("div", "diag-card " + (estado || "ok"));
  c.appendChild(el("h3", null, titulo));
  c.appendChild(el("div", "valor", valor));
  detalles.filter(Boolean).forEach((d) => c.appendChild(el("div", "detalle", d)));
  return c;
}

function pintarDiagnostico(d) {
  const meta = document.getElementById("diag-meta");
  const lista = document.getElementById("diag-alertas");
  const cards = document.getElementById("diag-cards");
  lista.replaceChildren();
  cards.replaceChildren();

  if (!d.ok) {
    meta.textContent = d.error || "No se pudo obtener el diagnóstico";
    return;
  }
  meta.textContent = `Última lectura ${hace(d.ultima_lectura_s)} · ` +
    (d.app_conectada ? "app de escritorio conectada" : "sin estado reciente de la app de escritorio") +
    ` · actualizado ${new Date().toLocaleTimeString("es-MX")}`;

  if (!d.alertas.length) {
    lista.appendChild(el("li", "ok", "Sin alertas: todo dentro de lo esperado."));
  }
  d.alertas.forEach((a) => lista.appendChild(el("li", a.nivel, a.texto)));

  const e = d.etapa;
  cards.appendChild(tarjeta(
    e.inferida ? "ETAPA (inferida)" : "ETAPA", ETAPAS[e.etapa] || e.etapa,
    [e.inicio_corrida ? `Corrida iniciada hace ${duracion(e.duracion_min)}` : "Sin corrida activa",
     `Pulsos de NaOH en la corrida: ${e.pulsos_naoh_corrida}`],
    e.etapa === "EMERGENCIA" ? "critico" : "ok"));

  const t = d.temperatura;
  cards.appendChild(tarjeta(
    "TEMPERATURA", `${fmt(t.valor, 1)} °C`,
    [t.resumen, `Calefactor: ${t.calefactor_on ? "encendido" : "apagado"}`,
     t.ultimo_corte_s !== null ? `Último corte del sensor ${hace(t.ultimo_corte_s)}` : null],
    t.estado));

  const p = d.ph;
  const cambios = (p.ultimos_cambios || []).slice(0, 3)
    .map((c) => `${c.antes.toFixed(2)}→${c.despues.toFixed(2)}`).join(" · ");
  cards.appendChild(tarjeta(
    "pH Y NaOH", fmt(p.valor, 2),
    [p.resumen, `Pulsos de NaOH en 1 h: ${p.pulsos_hora}`,
     p.ultimo_pulso_s !== null ? `Último pulso ${hace(p.ultimo_pulso_s)}` : "Sin pulsos de NaOH registrados",
     cambios ? `Efecto de los últimos pulsos: ${cambios}` : null,
     p.minutos_bajo !== null && p.bajo_continuo ? `Bajo el mínimo (${p.minimo}) al menos ${p.minutos_bajo} min` : null,
     p.naoh_total_ml !== null ? `NaOH total dosificado: ${p.naoh_total_ml} mL` : null,
     p.pulso_actual_ml !== null && p.pulso_actual_ml !== undefined ? `Volumen del pulso actual: ${p.pulso_actual_ml} mL` : null],
    p.estado));

  const o = d.od;
  cards.appendChild(tarjeta(
    "OD600 Y BOMBA DE OD", fmt(o.valor, 3),
    [o.resumen,
     `Verificaciones de flujo (30 min): ${o.sin_flujo} sin flujo de ${o.verificaciones}`,
     o.ultima_verificacion ? `Última ${hace(o.ultima_verificacion_s)}: ${o.ultima_verificacion}` : null,
     `Bomba de OD: ${o.bomba_on ? "encendida ahora" : "apagada ahora"}`,
     o.v_od !== null && o.v_od !== undefined
       ? `Voltaje crudo OD: ${fmt(o.v_od, 3)} V · blanco guardado V0: ${fmt(o.od_v0, 3)} V` +
         (o.cociente !== null && o.cociente !== undefined ? ` · V/V0 = ${fmt(o.cociente, 3)}` : "") +
         (o.raw_edad_s !== null && o.raw_edad_s !== undefined ? ` (${hace(o.raw_edad_s)})` : "")
       : null],
    o.estado));

  const cuerpo = document.querySelector("#diag-calibracion tbody");
  cuerpo.replaceChildren();
  d.calibracion.forEach((c) => {
    const tr = el("tr");
    if (!c.guardada) {
      tr.appendChild(el("td", null, c.sensor));
      const td = el("td", "alerta-celda", c.alerta);
      td.colSpan = 5;
      tr.appendChild(td);
    } else {
      tr.appendChild(el("td", null, c.sensor));
      tr.appendChild(el("td", c.alerta ? "alerta-celda" : null, fmt(c.slope, 4)));
      tr.appendChild(el("td", null, fmt(c.intercept, 4)));
      tr.appendChild(el("td", null, c.v_blanco !== null ? `${c.v_blanco} V` : "—"));
      tr.appendChild(el("td", null, c.fecha ? new Date(c.fecha).toLocaleString("es-MX") : "—"));
      tr.appendChild(el("td", c.alerta ? "alerta-celda" : null, c.alerta ? `${c.alerta} (${c.notas || ""})` : (c.notas || "")));
    }
    cuerpo.appendChild(tr);
  });
}

async function cargarDiagnostico() {
  try {
    const res = await fetch("/api/diagnostico");
    if (res.status === 401) { location.href = "/login"; return; }
    pintarDiagnostico(await res.json());
  } catch (err) {
    document.getElementById("diag-meta").textContent = "No se pudo contactar al servidor";
  }
}

// ---- Bitácora filtrada ----
let categoriaActual = "todos";
async function cargarEventosFiltrados() {
  try {
    const res = await fetch(`/api/eventos?categoria=${encodeURIComponent(categoriaActual)}&limite=150`);
    if (res.status === 401) { location.href = "/login"; return; }
    const data = await res.json();
    const cuerpo = document.querySelector("#eventos-filtrados tbody");
    cuerpo.replaceChildren();
    (data.eventos || []).forEach((ev) => {
      const tr = el("tr", (ev.etiquetas || []).map((x) => "ev-" + x).join(" "));
      tr.appendChild(el("td", null, ev.hora ? new Date(ev.hora).toLocaleString("es-MX") : ""));
      tr.appendChild(el("td", null, ev.descripcion));
      cuerpo.appendChild(tr);
    });
  } catch (err) { /* se reintenta en el siguiente ciclo */ }
}

document.querySelectorAll("#filtros-eventos button").forEach((b) => {
  b.addEventListener("click", () => {
    document.querySelectorAll("#filtros-eventos button").forEach((x) => x.classList.remove("activo"));
    b.classList.add("activo");
    categoriaActual = b.dataset.cat;
    cargarEventosFiltrados();
  });
});

cargarDiagnostico();
cargarEventosFiltrados();
setInterval(cargarDiagnostico, 10000);
setInterval(cargarEventosFiltrados, 15000);
