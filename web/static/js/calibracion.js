// Panel CALIBRACIÓN Y PRUEBAS. Igual que parametros.js: solo deja órdenes; la app de escritorio ejecuta.
// El DOM se arma UNA vez (para no borrar lo que estás escribiendo) y cada sondeo solo actualiza textos.
// Usa pEl() y enviarOrden() de parametros.js. Todo texto entra con textContent.

const CAL = { armado: false, el: {}, bombas: {} };
const CLAVES_CAL = /^(CAL_|BOMBA_|INICIAR_CULTIVO)/;

function calFila(padre) {
  const f = pEl("div", "cal-fila");
  padre.appendChild(f);
  return f;
}
function calInput(valor, ancho) {
  const i = pEl("input");
  i.type = "text"; i.inputMode = "decimal"; i.value = valor;
  if (ancho) i.style.width = ancho;
  return i;
}
function calBoton(texto, clase, accion) {
  const b = pEl("button", clase || "", texto);
  b.addEventListener("click", accion);
  return b;
}
function numOrNull(txt) {
  const t = String(txt).trim().replace(",", ".");
  if (t === "") return null;
  const n = Number(t);
  return Number.isFinite(n) ? n : NaN;
}

async function calOrden(comando, valor, confirmacion) {
  if (confirmacion && !confirm(confirmacion)) return;
  const r = await enviarOrden("/api/ordenes", valor === undefined ? { comando } : { comando, valor: String(valor) });
  if (!r.ok) { alert(r.error || "No se pudo enviar"); return; }
  cargarParametros(true);
}

function calBloque(titulo) {
  const b = pEl("div", "cal-bloque");
  b.appendChild(pEl("h3", null, titulo));
  CAL.el.cuerpo.appendChild(b);
  return b;
}

function armarCalibracion(c) {
  const cuerpo = document.getElementById("cal-cuerpo");
  cuerpo.replaceChildren();
  CAL.el = { cuerpo };

  // --- Cultivo
  let b = calBloque("Cultivo");
  CAL.el.etapa = pEl("div", "cal-vigente");
  b.appendChild(CAL.el.etapa);
  let f = calFila(b);
  CAL.el.btnIniciar = calBoton("INICIAR CULTIVO", "ok", () =>
    calOrden("INICIAR_CULTIVO", undefined,
      "Esto activa el cultivo (agitación y aeración) y reinicia los contadores de NaOH, IPTG y cosecha.\n\n¿Iniciar el cultivo?"));
  f.appendChild(CAL.el.btnIniciar);

  // --- pH
  b = calBloque("pH — calibración de 2 puntos");
  CAL.el.phVig = pEl("div", "cal-vigente"); b.appendChild(CAL.el.phVig);
  [1, 2].forEach((p) => {
    const fila = calFila(b);
    fila.appendChild(pEl("span", null, `Punto ${p} · buffer (pH):`));
    const inp = calInput(p === 1 ? "7.00" : "4.00");
    CAL.el["ph" + p + "In"] = inp;
    fila.appendChild(inp);
    const btn = calBoton("Leer voltaje", "", () => calOrden("CAL_LEER_PH", p));
    CAL.el["ph" + p + "Btn"] = btn;
    fila.appendChild(btn);
    CAL.el["ph" + p + "V"] = pEl("span", "cal-val", "Voltaje: ---");
    fila.appendChild(CAL.el["ph" + p + "V"]);
  });
  f = calFila(b);
  CAL.el.phAplicar = calBoton("Calcular y aplicar calibración de pH", "ok", () => {
    const y1 = numOrNull(CAL.el.ph1In.value), y2 = numOrNull(CAL.el.ph2In.value);
    if (y1 === null || y2 === null || Number.isNaN(y1) || Number.isNaN(y2)) { alert("Los buffers deben ser números."); return; }
    calOrden("CAL_APLICAR_PH", `${y1};${y2}`, `Aplicar calibración de pH con buffers ${y1} y ${y2}?\nCambia cómo el Arduino convierte el voltaje en pH.`);
  });
  f.appendChild(CAL.el.phAplicar);

  // --- OD
  b = calBloque("OD600 — blanco + punto de muestra");
  CAL.el.odVig = pEl("div", "cal-vigente"); b.appendChild(CAL.el.odVig);
  f = calFila(b);
  f.appendChild(pEl("span", null, "Punto 1 · blanco (medio SIN inóculo):"));
  CAL.el.odBtnBlanco = calBoton("Capturar blanco (OD:BLANK)", "", () =>
    calOrden("CAL_BLANCO_OD", undefined,
      "El blanco debe tomarse con el sensor en medio de cultivo SIN células.\n" +
      "Si el cultivo ya está creciendo, el blanco quedará mal y el OD600 saldrá incorrecto.\n\n¿Capturar el blanco ahora?"));
  f.appendChild(CAL.el.odBtnBlanco);
  CAL.el.odBlancoV = pEl("span", "cal-val", "V_blanco: ---");
  f.appendChild(CAL.el.odBlancoV);
  f = calFila(b);
  f.appendChild(pEl("span", null, "Punto 2 · OD600 conocido:"));
  CAL.el.od2In = calInput("1.00");
  f.appendChild(CAL.el.od2In);
  CAL.el.od2Btn = calBoton("Leer voltaje", "", () => calOrden("CAL_LEER_OD2"));
  f.appendChild(CAL.el.od2Btn);
  CAL.el.od2V = pEl("span", "cal-val", "Voltaje: ---");
  f.appendChild(CAL.el.od2V);
  f = calFila(b);
  CAL.el.odAplicar = calBoton("Calcular y aplicar calibración de OD600", "ok", () => {
    const o = numOrNull(CAL.el.od2In.value);
    if (o === null || Number.isNaN(o) || o <= 0) { alert("El OD600 conocido debe ser un número mayor que 0."); return; }
    calOrden("CAL_APLICAR_OD", o, `Aplicar calibración de OD600 con una muestra de OD ${o}?`);
  });
  f.appendChild(CAL.el.odAplicar);

  // --- Temperatura
  b = calBloque("Temperatura — offset");
  CAL.el.tpVig = pEl("div", "cal-vigente"); b.appendChild(CAL.el.tpVig);
  f = calFila(b);
  CAL.el.tpActual = pEl("span", "cal-val", "Lectura actual: ---");
  f.appendChild(CAL.el.tpActual);
  f = calFila(b);
  f.appendChild(pEl("span", null, "Termómetro de referencia (°C):"));
  CAL.el.tpIn = calInput("");
  f.appendChild(CAL.el.tpIn);
  CAL.el.tpBtn = calBoton("Calcular y aplicar offset", "ok", () => {
    const r = numOrNull(CAL.el.tpIn.value);
    if (r === null || Number.isNaN(r)) { alert("Escribe la temperatura de referencia."); return; }
    calOrden("CAL_APLICAR_TEMP", r, `Ajustar el offset para que la lectura coincida con ${r} °C?`);
  });
  f.appendChild(CAL.el.tpBtn);

  // --- Bombas
  b = calBloque("Bombas y sensor de flujo");
  CAL.el.flujoVig = pEl("div", "cal-vigente"); b.appendChild(CAL.el.flujoVig);
  b.appendChild(pEl("div", "cal-vigente",
    "Con agua y el cultivo detenido (etapa READY o DONE): pon la manguera de salida en una probeta, prueba la bomba, " +
    "escribe los mL que cayeron y aplica el caudal."));
  c.bombas.forEach((bm) => {
    const caja = pEl("div", "cal-bloque");
    caja.style.background = "#0b1c33";
    const titulo = pEl("div", null, "");
    titulo.style.fontWeight = "bold";
    caja.appendChild(titulo);
    const ui = { titulo };
    let fl = calFila(caja);
    fl.appendChild(pEl("span", null, "Tiempo de prueba (s):"));
    ui.seg = calInput(bm.con_sensor ? "30" : "10", "64px");
    fl.appendChild(ui.seg);
    ui.btnProbar = calBoton("▶ Probar bomba", "", () => {
      const s = numOrNull(ui.seg.value);
      if (s === null || Number.isNaN(s) || s < 1 || s > 120) { alert("El tiempo debe estar entre 1 y 120 s."); return; }
      calOrden("BOMBA_PROBAR", `${bm.num};${s}`, `Encender la bomba de ${bm.nombre} durante ${s} s?\nAsegura que la salida esté en una probeta.`);
    });
    fl.appendChild(ui.btnProbar);
    ui.estado = pEl("span", "cal-val", "");
    fl.appendChild(ui.estado);
    fl = calFila(caja);
    fl.appendChild(pEl("span", null, "Volumen en probeta (mL):"));
    ui.ml = calInput("", "72px");
    fl.appendChild(ui.ml);
    ui.sensor = pEl("span", "cal-val", bm.con_sensor ? "Sensor de flujo: ---" : "Sin sensor de flujo en esta línea");
    fl.appendChild(ui.sensor);
    fl = calFila(caja);
    ui.btnCaudal = calBoton("Aplicar caudal", "ok", () => {
      const ml = numOrNull(ui.ml.value);
      if (Number.isNaN(ml)) { alert("Los mL deben ser un número."); return; }
      if (ml !== null && ml <= 0) { alert("Los mL deben ser mayores que 0."); return; }
      calOrden("BOMBA_CAUDAL", `${bm.num};${ml === null ? "" : ml}`, `Aplicar el caudal medido a la bomba de ${bm.nombre}?`);
    });
    fl.appendChild(ui.btnCaudal);
    if (bm.con_sensor) {
      ui.btnK = calBoton("Calibrar K del sensor", "morado", () => {
        const ml = numOrNull(ui.ml.value);
        if (ml === null || Number.isNaN(ml) || ml <= 0) { alert("Escribe los mL de la probeta."); return; }
        calOrden("BOMBA_K", `${bm.num};${ml}`, "Recalcular los pulsos por litro del sensor de flujo con este volumen?");
      });
      fl.appendChild(ui.btnK);
    }
    CAL.bombas[bm.num] = ui;
    b.appendChild(caja);
  });

  CAL.el.msg = pEl("div", "cal-msg");
  CAL.el.ultimo = pEl("div", "cal-ultimo");
  cuerpo.appendChild(CAL.el.msg);
  cuerpo.appendChild(CAL.el.ultimo);
  CAL.armado = true;
}

function fmtV(v) { return v === null || v === undefined ? "---" : `${Number(v).toFixed(4)} V`; }
function fmtSI(v, dec) { return v === null || v === undefined ? "---" : Number(v).toFixed(dec); }

function pintarCalibracion(d) {
  const meta = document.getElementById("cal-estado");
  const cuerpo = document.getElementById("cal-cuerpo");
  const c = d.disponible ? d.calibracion : null;
  if (!d.ok || !d.disponible || !c) {
    cuerpo.hidden = true;
    meta.textContent = !d.ok ? (d.error || "No se pudo leer")
      : (!d.disponible ? d.motivo : "La app de escritorio publicó su estado pero aún no el de calibración: " +
          "usa la versión nueva de controlfisicoV2.py (2026-12-11).");
    return;
  }
  cuerpo.hidden = false;
  const viva = d.edad_s !== null && d.edad_s <= 60;
  meta.textContent = (viva ? "App de escritorio conectada" : "App de escritorio SIN respuesta") +
    ` · Arduino ${c.serial ? "conectado" : "DESCONECTADO"}` +
    (c.ventana_local ? " · ventana de calibración abierta en el laboratorio (no se puede calibrar desde aquí)" : "");
  meta.style.color = viva && c.serial ? "" : "#ff8a80";
  if (!CAL.armado) armarCalibracion(c);
  const e = CAL.el;

  e.etapa.textContent = `Etapa actual: ${d.etapa || "—"}` + (d.etapa === "READY" ? "" : " · solo se puede iniciar desde READY");
  e.btnIniciar.disabled = d.etapa !== "READY" || d.emergencia;

  const leyendo = !!c.lectura;
  const bloqueado = leyendo || !c.serial || c.ventana_local || d.emergencia;
  const [phS, phI] = c.vigente.ph, [odS, odI] = c.vigente.od;
  e.phVig.textContent = phS === null ? "Calibración vigente en Arduino: ---"
    : `Calibración vigente: slope=${Number(phS).toFixed(6)} intercept=${Number(phI).toFixed(6)}`;
  e.odVig.textContent = odS === null ? "Calibración vigente en Arduino: ---"
    : `Calibración vigente: slope=${Number(odS).toFixed(6)} intercept=${Number(odI).toFixed(6)}`;
  e.tpVig.textContent = c.vigente.temp === null ? "Offset vigente en Arduino: ---" : `Offset vigente: ${Number(c.vigente.temp).toFixed(4)} °C`;

  [1, 2].forEach((p) => {
    const trabajando = leyendo && c.lectura.que === "ph" + p;
    e["ph" + p + "V"].textContent = trabajando ? `Leyendo… ${c.lectura.hechas}/${c.lectura.total}` : `Voltaje: ${fmtV(c["ph" + p])}`;
    e["ph" + p + "Btn"].disabled = bloqueado;
  });
  e.phAplicar.disabled = bloqueado || c.ph1 === null || c.ph2 === null;

  e.odBlancoV.textContent = `V_blanco: ${fmtV(c.od_blank)}`;
  e.odBtnBlanco.disabled = bloqueado;
  e.od2V.textContent = leyendo && c.lectura.que === "od2" ? `Leyendo… ${c.lectura.hechas}/${c.lectura.total}` : `Voltaje: ${fmtV(c.od2)}`;
  e.od2Btn.disabled = bloqueado || c.od_blank === null;
  e.odAplicar.disabled = bloqueado || c.od_blank === null || c.od2 === null;

  e.tpActual.textContent = `Lectura actual del sensor: ${fmtSI(c.temp_actual, 2)} °C`;
  e.tpBtn.disabled = bloqueado || c.temp_actual === null;

  e.flujoVig.textContent = `Sensor de flujo: K = ${Number(c.flujo.k_pulsos_litro).toFixed(0)} pulsos/L ` +
    `(${c.flujo.pulsos_por_ml} pulsos/mL) · ${c.flujo.validado ? "validado ✓" : "sin validar"}`;
  const pr = c.prueba;
  const probando = pr && !pr.terminada;
  c.bombas.forEach((bm) => {
    const ui = CAL.bombas[bm.num];
    if (!ui) return;
    ui.titulo.textContent = `${bm.nombre} · caudal actual ${Number(bm.caudal).toFixed(3)} mL/s` + (bm.con_sensor ? " · con sensor de flujo" : "");
    const mia = pr && pr.num === bm.num;
    const libre = !bloqueado && !probando && ["READY", "DONE"].includes(d.etapa);
    ui.btnProbar.disabled = !libre;
    if (mia && probando) ui.estado.textContent = pr.restante > 0 ? `Bombeando… ${Math.ceil(pr.restante)} s` : "Contando pulsos…";
    else if (mia && pr.cancelada) ui.estado.textContent = "Prueba cancelada";
    else if (mia) ui.estado.textContent = "Prueba terminada";
    else ui.estado.textContent = "";
    if (bm.con_sensor && mia && pr.terminada && pr.pulsos !== null) {
      const ml = pr.pulsos / (c.flujo.pulsos_por_ml || 1);
      ui.sensor.textContent = `Sensor: ${pr.pulsos} pulsos ≈ ${ml.toFixed(2)} mL → ${(ml / pr.segundos).toFixed(3)} mL/s`;
    }
    const lista = mia && pr.terminada && !pr.cancelada;
    ui.btnCaudal.disabled = !lista;
    if (ui.btnK) ui.btnK.disabled = !lista;
  });

  e.msg.textContent = c.mensaje || "";
  const o = (d.ordenes || []).find((x) => CLAVES_CAL.test(x.clave));
  e.ultimo.className = "cal-ultimo " + (o ? o.estado : "");
  e.ultimo.textContent = o ? `Última orden (${o.clave}): ${o.estado}${o.respuesta ? " — " + o.respuesta : ""}` : "";
}
