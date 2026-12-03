"""routers/metricas/dashboard.py — todo el Dashboard en una llamada."""
from fastapi import APIRouter, Request
from .base import periodo, quien, rpc, semaforo, variacion, METAS

router = APIRouter()


def _con_semaforos(r: dict) -> dict:
  """Agrega a un resumen (red o sucursal) sus semáforos y su variación contra el periodo anterior."""
  r["semaforo"] = {k: semaforo(k, r.get(k)) for k in ("churn", "ocupacion", "conversion", "nomina_pct", "no_show")}
  r["variacion"] = {
    "ingresos":  variacion(r.get("ingresos"), r.get("ingresos_ant"), minimo=1000),
    "miembros":  {"tipo": "cantidad", "valor": (r.get("miembros") or 0) - (r.get("miembros_ant") or 0)},
    "ocupacion": ({"tipo": "puntos", "valor": round(float(r["ocupacion"]) - float(r["ocupacion_ant"]), 1)}
                  if r.get("ocupacion") is not None and r.get("ocupacion_ant") is not None else {"tipo": "sin_dato"}),
  }
  return r


@router.get("/dashboard")
async def dashboard(request: Request, sucursal_id: str | None = None,
                    desde: str | None = None, hasta: str | None = None, fresco: bool = False):
  """?periodo=hoy|7d|30d (default)|mes|mes_anterior|3m|anio (o desde/hasta) &sucursal_id= (vacío = toda la red)"""
  quien(request, sucursal_id)
  d1, d2, a1, a2 = periodo(request.query_params.get("periodo") or "30d", desde, hasta)
  data, generado = rpc("metricas_dashboard", fresco=fresco, p_desde=d1.isoformat(), p_hasta=d2.isoformat(),
                       p_suc=sucursal_id, p_ant_desde=a1.isoformat(), p_ant_hasta=a2.isoformat())
  data = dict(data or {})
  data["generado"] = generado

  _con_semaforos(data.get("resumen") or {})
  for s in data.get("sucursales") or []:
    _con_semaforos(s)
  cl = data.get("clientes") or {}
  cl["semaforo_retencion"] = semaforo("retencion_90", cl.get("retencion_90"))
  data["metas"] = METAS
  return data
