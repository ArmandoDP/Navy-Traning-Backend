# routers/reportes.py  →  prefijo /reportes
# Módulo de Reportes del CRM. Los cálculos viven en la base (reporte_*.sql); aquí solo se validan
# permisos (los mismos de los tableros), se arma el periodo y se llama a la función.
#
#   GET /reportes/transacciones?periodo=mes | desde=&hasta=  &sucursal_id=&origen=&metodo=&estatus=&q=&offset=&todo=
#   GET /reportes/{corte|planes|galley|clientes|fallidos|clases|plataformas|nomina}?desde=&hasta=&sucursal_id=&q=&offset=&todo=&<filtro>=
#
# Registrar en main.py:
#   from routers.reportes import router as reportes_router
#   app.include_router(reportes_router, prefix="/reportes")
import json
import time
from datetime import datetime, timezone
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel
from services.supabase import supabase
from routers.metricas.base import periodo, quien
from routers.checador import _es_admin, _staff

router = APIRouter(tags=["Reportes"])

POR_PAGINA = 50
MAX_TODO = 50_000          # una descarga no puede pasar de aquí (un año de una red grande cabe de sobra)

# Cada resultado se guarda 2 min: volver a una página, cambiar de filtro y regresar, o que dos personas
# abran el mismo reporte, ya no le pregunta otra vez a la base. "Actualizar" (fresco=true) lo recalcula.
CACHE_SEG = 120
_cache: dict[tuple, tuple[float, dict]] = {}


def _llamar(funcion: str, fresco: bool = False, **params) -> dict:
  clave = (funcion, tuple(sorted(params.items())))
  hit = _cache.get(clave)
  if hit and not fresco and time.time() - hit[0] < CACHE_SEG:
    return hit[1]
  try:
    datos = supabase.rpc(funcion, params).execute().data or {}
  except Exception as e:
    print(f"💥 reporte {funcion}: {e}")
    raise HTTPException(status_code=500, detail="No se pudo generar el reporte. Intenta de nuevo.")
  if len(_cache) > 200:
    _cache.clear()
  _cache[clave] = (time.time(), datos)
  return datos


# "def" (no "async def"): FastAPI la corre aparte y el backend no se traba mientras la base calcula
@router.get("/transacciones")
def transacciones(request: Request, sucursal_id: str | None = None, desde: str | None = None, hasta: str | None = None,
                  origen: str = "", metodo: str = "", estatus: str = "", q: str = "", offset: int = 0, todo: bool = False,
                  fresco: bool = False):
  """Cada cobro del periodo (membresías, paquetes y The Galley) con método, comisión y neto.
  todo=true → todas las filas, para descargar el Excel/CSV."""
  quien(request, sucursal_id)
  d1, d2, _, _ = periodo(request.query_params.get("periodo") or "mes", desde, hasta)
  datos = _llamar("reporte_transacciones", fresco=fresco,
                  p_desde=d1.isoformat(), p_hasta=d2.isoformat(), p_suc=sucursal_id or None,
                  p_origen=origen, p_metodo=metodo, p_estatus=estatus, p_q=q[:80],
                  p_offset=0 if todo else max(offset, 0), p_limit=MAX_TODO if todo else POR_PAGINA)
  return {**datos, "por_pagina": POR_PAGINA}


# ── Calificaciones: panel interactivo (resumen, coaches, bajas por atender, comentarios) ──────────────────
#   GET  /reportes/calificaciones/panel?desde=&hasta=&sucursal_id=
#   GET  /reportes/calificaciones/coach/{staff_id}?desde=&hasta=&sucursal_id=
#   POST /reportes/calificaciones/{resena_id}/atender   {nota?, deshacer?}
@router.get("/calificaciones/panel")
def calificaciones_panel(request: Request, sucursal_id: str | None = None, desde: str | None = None,
                         hasta: str | None = None, fresco: bool = False):
  quien(request, sucursal_id)
  d1, d2, a1, a2 = periodo(request.query_params.get("periodo") or "mes", desde, hasta)
  datos = _llamar("panel_calificaciones", fresco=fresco, p_desde=d1.isoformat(), p_hasta=d2.isoformat(),
                  p_suc=sucursal_id or None, p_ant_desde=a1.isoformat(), p_ant_hasta=a2.isoformat())
  return {**datos, "periodo": {"desde": d1.isoformat(), "hasta": d2.isoformat(),
                               "ant_desde": a1.isoformat(), "ant_hasta": a2.isoformat()}}


@router.get("/calificaciones/coach/{staff_id}")
def calificaciones_coach(staff_id: str, request: Request, sucursal_id: str | None = None, desde: str | None = None,
                         hasta: str | None = None, fresco: bool = False):
  quien(request, sucursal_id)
  d1, d2, _, _ = periodo(request.query_params.get("periodo") or "mes", desde, hasta)
  return _llamar("panel_calificaciones_coach", fresco=fresco, p_coach=staff_id,
                 p_desde=d1.isoformat(), p_hasta=d2.isoformat(), p_suc=sucursal_id or None)


class Atencion(BaseModel):
  nota: str | None = None
  deshacer: bool = False


@router.post("/calificaciones/{resena_id}/atender")
def atender_calificacion(resena_id: str, body: Atencion, request: Request):
  """Marca una calificación baja como atendida (quién, cuándo y una nota), o la regresa a pendiente."""
  s = _staff(request)
  if not _es_admin(s) and (s.get("rol") or "").lower() != "gerente":
    raise HTTPException(status_code=403, detail="Solo Dirección y Gerencia pueden atender calificaciones.")
  if body.deshacer:
    cambios = {"atendida_at": None, "atendida_por": None, "nota_atencion": None}
  else:
    cambios = {"atendida_at": datetime.now(timezone.utc).isoformat(), "atendida_por": s["id"],
               "nota_atencion": (body.nota or "").strip()[:500] or None}
  r = supabase.table("reseñas").update(cambios).eq("id", resena_id).execute()
  if not r.data:
    raise HTTPException(status_code=404, detail="No encontré esa calificación.")
  # Que el panel y el detalle del coach muestren el cambio al momento
  for k in [k for k in _cache if str(k[0]).startswith("panel_calificaciones")]:
    _cache.pop(k, None)
  atendio = f"{s.get('nombre') or ''} {s.get('primer_apellido') or ''}".strip()
  return {"ok": True, "atendida_at": cambios["atendida_at"], "atendio": None if body.deshacer else atendio,
          "nota": cambios["nota_atencion"]}


# ── Los demás reportes: una sola función en la base, reporte(), con la misma forma de respuesta ────────────
# Por reporte: qué filtros acepta (se pasan como ?campo=valor) y si es solo para Dirección.
REPORTES = {
  "corte":       {"filtros": []},
  "planes":      {"filtros": ["tipo", "canal"]},
  "galley":      {"filtros": ["metodo", "estatus"]},
  "clientes":    {"filtros": ["movimiento"]},
  "fallidos":    {"filtros": ["estado"]},
  "clases":      {"filtros": ["coach"]},
  "plataformas": {"filtros": ["plataforma"]},
  "calificaciones": {"filtros": ["coach", "estrellas"]},
  "nomina":      {"filtros": ["estado"], "solo_direccion": True},
}


@router.get("/{reporte}")
def reporte(reporte: str, request: Request, sucursal_id: str | None = None, desde: str | None = None, hasta: str | None = None,
            q: str = "", offset: int = 0, todo: bool = False, fresco: bool = False):
  cfg = REPORTES.get(reporte)
  if not cfg:
    raise HTTPException(status_code=404, detail="Ese reporte no existe.")
  s = quien(request, sucursal_id)
  if cfg.get("solo_direccion") and not _es_admin(s):
    raise HTTPException(status_code=403, detail="Este reporte es solo para Dirección.")
  d1, d2, _, _ = periodo(request.query_params.get("periodo") or "mes", desde, hasta)
  filtro = {k: request.query_params[k][:80] for k in cfg["filtros"] if request.query_params.get(k)}
  datos = _llamar("reporte", fresco=fresco,
                  p_reporte=reporte, p_desde=d1.isoformat(), p_hasta=d2.isoformat(), p_suc=sucursal_id or None,
                  p_filtro=json.dumps(filtro, sort_keys=True), p_q=q[:80],
                  p_offset=0 if todo else max(offset, 0), p_limit=MAX_TODO if todo else POR_PAGINA)
  return {**datos, "por_pagina": POR_PAGINA}