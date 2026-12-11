from fastapi import APIRouter, Request, Query
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse

import db
from deps import templates, requiere_login, usuario_logueado

router = APIRouter()


@router.get("/")
async def dashboard(request: Request):
    redir = requiere_login(request)
    if redir:
        return redir
    return templates.TemplateResponse(
        "dashboard.html", {"request": request, "username": usuario_logueado(request)}
    )


@router.post("/api/paro")
async def api_paro(request: Request):
    if not usuario_logueado(request):
        return JSONResponse({"ok": False, "error": "No autenticado"}, status_code=401)

    ok = await run_in_threadpool(db.activar_paro)
    if ok:
        await run_in_threadpool(
            db.registrar_evento,
            f"!!! PARO DE EMERGENCIA ENVIADO DESDE SCADA WEB por {usuario_logueado(request)} !!!",
        )
        return {"ok": True}
    return JSONResponse({"ok": False, "error": "No se pudo activar el paro"}, status_code=500)


@router.post("/api/reanudar")
async def api_reanudar(request: Request):
    if not usuario_logueado(request):
        return JSONResponse({"ok": False, "error": "No autenticado"}, status_code=401)

    ok = await run_in_threadpool(db.reanudar_sistema)
    if ok:
        await run_in_threadpool(
            db.registrar_evento,
            f">>> SOLICITUD DE REANUDACIÓN ENVIADA DESDE SCADA WEB por {usuario_logueado(request)} <<<",
        )
        return {"ok": True}
    return JSONResponse({"ok": False, "error": "No se pudo reanudar"}, status_code=500)


@router.post("/api/limpiar-datos")
async def api_limpiar_datos(request: Request):
    """Dispara manualmente la limpieza de retención (normalmente corre
    sola una vez al día). Útil para probarla sin esperar 24h."""
    if not usuario_logueado(request):
        return JSONResponse({"ok": False, "error": "No autenticado"}, status_code=401)

    resultado = await run_in_threadpool(db.limpiar_datos_antiguos)
    return resultado


@router.get("/api/diagnostico")
async def api_diagnostico(request: Request):
    """Panel de diagnóstico remoto (solo lectura)."""
    if not usuario_logueado(request):
        return JSONResponse({"ok": False, "error": "No autenticado"}, status_code=401)
    return await run_in_threadpool(db.obtener_diagnostico)


@router.get("/api/eventos")
async def api_eventos(request: Request, categoria: str = Query("todos"), limite: int = Query(100)):
    """Bitácora filtrada por categoría (todos, alarmas, ph, flujo, sensores, induccion, calibracion)."""
    if not usuario_logueado(request):
        return JSONResponse({"ok": False, "error": "No autenticado"}, status_code=401)
    eventos = await run_in_threadpool(db.obtener_eventos_filtrados, categoria, limite)
    return {"ok": True, "eventos": eventos}


# ---------------- Parámetros y órdenes remotas ----------------
async def _cuerpo_json(request: Request):
    """Solo acepta JSON: un formulario enviado desde otro sitio no puede mandar este tipo de contenido
    sin permiso del navegador, lo que evita que una página ajena dispare cambios con tu sesión."""
    if "application/json" not in request.headers.get("content-type", ""):
        return None
    try:
        data = await request.json()
    except Exception:
        return None
    return data if isinstance(data, dict) else None


@router.get("/api/parametros")
async def api_parametros(request: Request):
    if not usuario_logueado(request):
        return JSONResponse({"ok": False, "error": "No autenticado"}, status_code=401)
    return await run_in_threadpool(db.obtener_parametros)


@router.post("/api/parametros")
async def api_parametros_cambiar(request: Request):
    usuario = usuario_logueado(request)
    if not usuario:
        return JSONResponse({"ok": False, "error": "No autenticado"}, status_code=401)
    datos = await _cuerpo_json(request)
    if datos is None or "clave" not in datos or "valor" not in datos:
        return JSONResponse({"ok": False, "error": "Solicitud no válida"}, status_code=400)
    res = await run_in_threadpool(db.crear_orden, "PARAM", str(datos["clave"]), datos["valor"], usuario)
    return JSONResponse(res, status_code=200 if res.get("ok") else 400)


@router.post("/api/ordenes")
async def api_ordenes(request: Request):
    usuario = usuario_logueado(request)
    if not usuario:
        return JSONResponse({"ok": False, "error": "No autenticado"}, status_code=401)
    datos = await _cuerpo_json(request)
    if datos is None or "comando" not in datos:
        return JSONResponse({"ok": False, "error": "Solicitud no válida"}, status_code=400)
    res = await run_in_threadpool(db.crear_orden, "CMD", str(datos["comando"]), datos.get("valor"), usuario)
    return JSONResponse(res, status_code=200 if res.get("ok") else 400)
