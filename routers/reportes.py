# routers/reportes.py  →  prefijo /reportes
# Módulo de Reportes del CRM. Los cálculos viven en la base (reporte_*.sql); aquí solo se validan
# permisos (los mismos de los tableros), se arma el periodo y se llama a la función.
#
#   GET /reportes/transacciones?periodo=mes | desde=&hasta=  &sucursal_id=&origen=&metodo=&estatus=&q=&offset=&todo=
#
# Registrar en main.py:
#   from routers.reportes import router as reportes_router
#   app.include_router(reportes_router, prefix="/reportes")
from fastapi import APIRouter, HTTPException, Request
from services.supabase import supabase
from routers.metricas.base import periodo, quien

router = APIRouter(tags=["Reportes"])

POR_PAGINA = 50
MAX_TODO = 50_000          # una descarga no puede pasar de aquí (un año de una red grande cabe de sobra)


def _llamar(funcion: str, **params):
  try:
    return supabase.rpc(funcion, params).execute().data or {}
  except Exception as e:
    print(f"💥 reporte {funcion}: {e}")
    raise HTTPException(status_code=500, detail="No se pudo generar el reporte. Intenta de nuevo.")


# "def" (no "async def"): FastAPI la corre aparte y el backend no se traba mientras la base calcula
@router.get("/transacciones")
def transacciones(request: Request, sucursal_id: str | None = None, desde: str | None = None, hasta: str | None = None,
                  origen: str = "", metodo: str = "", estatus: str = "", q: str = "", offset: int = 0, todo: bool = False):
  """Cada cobro del periodo (membresías, paquetes y The Galley) con método, comisión y neto.
  todo=true → todas las filas, para descargar el Excel/CSV."""
  quien(request, sucursal_id)
  d1, d2, _, _ = periodo(request.query_params.get("periodo") or "mes", desde, hasta)
  datos = _llamar("reporte_transacciones",
                  p_desde=d1.isoformat(), p_hasta=d2.isoformat(), p_suc=sucursal_id or None,
                  p_origen=origen, p_metodo=metodo, p_estatus=estatus, p_q=q[:80],
                  p_offset=0 if todo else max(offset, 0), p_limit=MAX_TODO if todo else POR_PAGINA)
  datos["por_pagina"] = POR_PAGINA
  return datos