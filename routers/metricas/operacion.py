"""routers/metricas/operacion.py — pantalla Operación: ocupación, no-show, mapa día × hora, rooms, clases,
horarios flojos y coaches. Los cálculos viven en metricas_operacion_finanzas.sql."""
from fastapi import APIRouter, Request
from .base import periodo, quien, rpc, semaforo, METAS

router = APIRouter()


def _puntos(a, b):
  return {"tipo": "puntos", "valor": round(float(a) - float(b), 1)} if a is not None and b is not None else {"tipo": "sin_dato"}


@router.get("/operacion")
async def operacion(request: Request, sucursal_id: str | None = None,
                    desde: str | None = None, hasta: str | None = None, fresco: bool = False):
  """?periodo=hoy|7d|30d (default)|mes|mes_anterior|3m|anio (o desde/hasta) &sucursal_id= (vacío = toda la red)"""
  quien(request, sucursal_id)
  d1, d2, a1, a2 = periodo(request.query_params.get("periodo") or "30d", desde, hasta)
  data, generado = rpc("metricas_operacion", fresco=fresco, p_desde=d1.isoformat(), p_hasta=d2.isoformat(),
                       p_suc=sucursal_id, p_ant_desde=a1.isoformat(), p_ant_hasta=a2.isoformat())
  data = dict(data or {})
  data["generado"] = generado
  k = data.get("kpis") or {}
  k["semaforo_ocupacion"] = semaforo("ocupacion", k.get("ocupacion"))
  k["semaforo_no_show"] = semaforo("no_show", k.get("no_show"))
  k["semaforo_checaron"] = semaforo("checaron", k.get("checaron"))
  k["var_ocupacion"] = _puntos(k.get("ocupacion"), k.get("ocupacion_ant"))
  k["var_no_show"] = _puntos(k.get("no_show"), k.get("no_show_ant"))
  data["metas"] = METAS
  return data