// Panel PARÁMETROS Y CONTROL REMOTO. La web solo deja órdenes en la base; la app de escritorio
// las valida y las aplica. Todo el texto se inserta con textContent.

const AVISOS_RIESGO = {
  "ph_dosificacion.volumen_base_ml": "Con NaOH concentrado, un pulso grande puede subir el pH de golpe.",
  "ph_dosificacion.volumen_max_ml": "Es el tope al que llega la duplicación automática del pulso de NaOH.",
  "pid_temp.activo": "El modo PID no está sintonizado; pruébalo primero con agua.",
  "rango_control.temperatura.max": "Sobre este valor se apaga el calefactor.",
  "rango_control.temperatura.min": "Bajo este valor se enciende el calefactor.",
  "od_bomba.activa": "Con 0 se deja de muestrear OD (el OD600 ya no se actualiza con líquido nuevo).",
  "rango_control.od600_cosecha": "Al llegar a este OD (10 lecturas seguidas) la app cosecha sola.",
  "cosecha_dosificacion.volumen_cultivo_ml": "Define cuántos minutos corre la bomba de cosecha (volumen ÷ caudal).",
};

let parDatos = null;
let parPestana = null;
let parEditando = false;     // no se redibuja mientras escribes un valor

function pEl(tag, clase, texto) {
  const e = document.createElement(tag);
  if (clase) e.className = clase;
  if (texto !== undefined && texto !== null) e.textContent = texto;
  return e;
}

function numFmt(v) {
  const n = Number(v);
  return Number.isInteger(n) ? String(n) : String(Number(n.toPrecision(6)));
}

function estadoOrdenPorClave(clave) {
  const o = (parDatos.ordenes || []).find((x) => x.clave === clave);
  return o || null;
}

async function enviarOrden(url, cuerpo) {
  const res = await fetch(url, {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(cuerpo),
  });
  if (res.status === 401) { location.href = "/login"; return { ok: false }; }
  return res.json();
}

function pintarNaoh(d) {
  const caja = document.getElementById("par-naoh");
  caja.replaceChildren();
  const n = d.naoh;
  caja.className = "par-naoh" + (n.bloqueada ? " bloqueada" : "");
  const texto = pEl("div");
  texto.appendChild(pEl("strong", null, n.bloqueada ? "Dosificación de NaOH BLOQUEADA" : "Dosificación de NaOH activa"));
  texto.appendChild(pEl("div", null,
    `Total dosificado: ${n.total_ml ?? "—"} mL · pulso actual: ${n.pulso_ml ?? "—"} mL · ` +
    `pulsos seguidos sin recuperar el pH: ${n.pulsos_seguidos ?? "—"}`));
  caja.appendChild(texto);
  const btn = pEl("button", "btn-success", "REHABILITAR DOSIFICACIÓN DE NaOH");
  btn.addEventListener("click", async () => {
    if (!confirm("Úsalo DESPUÉS de rellenar el depósito de NaOH y cebar la línea.\n\n" +
        "Revisa antes que el volumen del pulso sea pequeño para tu concentración de NaOH.\n\n¿Rehabilitar la dosificación?")) return;
    const r = await enviarOrden("/api/ordenes", { comando: "DESBLOQUEAR_NAOH" });
    alert(r.ok ? "Orden enviada. La app de escritorio la ejecutará en unos segundos." : (r.error || "No se pudo enviar"));
    cargarParametros(true);
  });
  caja.appendChild(btn);
}

function pintarFilas(d) {
  const cuerpo = document.getElementById("par-cuerpo");
  cuerpo.replaceChildren();
  const enPestana = d.parametros.filter((p) => p.pestana === parPestana);
  let grupo = null;
  enPestana.forEach((p) => {
    if (p.grupo !== grupo) {
      grupo = p.grupo;
      cuerpo.appendChild(pEl("div", "par-grupo", grupo));
    }
    const fila = pEl("div", "par-fila");
    fila.appendChild(pEl("div", null, p.etiqueta));
    const input = pEl("input");
    input.type = "text"; input.inputMode = "decimal"; input.value = numFmt(p.valor);
    input.dataset.original = numFmt(p.valor);
    fila.appendChild(input);
    fila.appendChild(pEl("div", "unidad", p.unidad));
    fila.appendChild(pEl("div", "rango", `${numFmt(p.min)} – ${numFmt(p.max)}`));
    const btn = pEl("button", null, "Enviar");
    btn.disabled = true;
    fila.appendChild(btn);
    const o = estadoOrdenPorClave(p.clave);
    const est = pEl("div", "estado " + (o ? o.estado : ""), o ? `${o.estado}` : "");
    if (o && o.respuesta) est.title = o.respuesta;
    fila.appendChild(est);

    input.addEventListener("input", () => {
      const cambio = input.value.trim() !== input.dataset.original;
      input.classList.toggle("cambiado", cambio);
      btn.disabled = !cambio;
      parEditando = cuerpo.querySelector("input.cambiado") !== null;
    });
    btn.addEventListener("click", async () => {
      const nuevo = input.value.trim().replace(",", ".");
      const n = Number(nuevo);
      if (nuevo === "" || !Number.isFinite(n)) { alert("Escribe un número válido."); return; }
      if (n < p.min || n > p.max) { alert(`Debe estar entre ${numFmt(p.min)} y ${numFmt(p.max)} ${p.unidad}.`); return; }
      if (p.entero && !Number.isInteger(n)) { alert("Debe ser un número entero."); return; }
      const aviso = AVISOS_RIESGO[p.clave] ? `\n\n${AVISOS_RIESGO[p.clave]}` : "";
      if (!confirm(`¿Cambiar «${p.etiqueta}»?\n\n${numFmt(p.valor)} → ${numFmt(n)} ${p.unidad}${aviso}`)) return;
      btn.disabled = true;
      const r = await enviarOrden("/api/parametros", { clave: p.clave, valor: nuevo });
      if (!r.ok) { alert(r.error || "No se pudo enviar"); btn.disabled = false; return; }
      input.classList.remove("cambiado");
      parEditando = cuerpo.querySelector("input.cambiado") !== null;
      cargarParametros(true);
    });
    cuerpo.appendChild(fila);
  });
}

function pintarOrdenes(d) {
  const cuerpo = document.querySelector("#par-ordenes tbody");
  cuerpo.replaceChildren();
  (d.ordenes || []).forEach((o) => {
    const tr = pEl("tr");
    tr.appendChild(pEl("td", null, o.creada ? new Date(o.creada).toLocaleTimeString("es-MX") : ""));
    tr.appendChild(pEl("td", null, o.usuario || ""));
    tr.appendChild(pEl("td", null, o.tipo === "CMD" ? o.clave : `${o.clave} = ${o.valor}`));
    tr.appendChild(pEl("td", "ord-" + o.estado, o.estado));
    tr.appendChild(pEl("td", null, o.respuesta || ""));
    cuerpo.appendChild(tr);
  });
}

function pintarParametros(d, forzar) {
  const meta = document.getElementById("par-estado");
  if (!d.ok) { meta.textContent = d.error || "No se pudo leer"; return; }
  parDatos = d;
  pintarOrdenes(d);
  if (window.pintarCalibracion) pintarCalibracion(d);
  if (!d.disponible) {
    meta.textContent = d.motivo;
    document.getElementById("par-naoh").replaceChildren();
    document.getElementById("par-tabs").replaceChildren();
    document.getElementById("par-cuerpo").replaceChildren();
    return;
  }
  const viva = d.edad_s !== null && d.edad_s <= 60;
  meta.textContent = viva
    ? `App de escritorio conectada (estado de hace ${d.edad_s} s) · versión ${d.version || "—"} · etapa ${d.etapa || "—"}`
    : `Sin respuesta de la app de escritorio desde hace ${Math.round((d.edad_s || 0) / 60)} min: las órdenes quedarán pendientes y caducan a los 15 min.`;
  meta.style.color = viva ? "" : "#ff8a80";

  pintarNaoh(d);

  const pestanas = [...new Set(d.parametros.map((p) => p.pestana))];
  if (!parPestana || !pestanas.includes(parPestana)) parPestana = pestanas[0];
  const tabs = document.getElementById("par-tabs");
  tabs.replaceChildren();
  pestanas.forEach((nombre) => {
    const b = pEl("button", nombre === parPestana ? "activo" : "", nombre);
    b.addEventListener("click", () => { parPestana = nombre; parEditando = false; pintarParametros(parDatos, true); });
    tabs.appendChild(b);
  });
  if (forzar || !parEditando) pintarFilas(d);
}

async function cargarParametros(forzar) {
  try {
    const res = await fetch("/api/parametros");
    if (res.status === 401) { location.href = "/login"; return; }
    pintarParametros(await res.json(), !!forzar);
  } catch (err) {
    document.getElementById("par-estado").textContent = "No se pudo contactar al servidor";
  }
}

cargarParametros(true);
setInterval(() => cargarParametros(false), 3000);
