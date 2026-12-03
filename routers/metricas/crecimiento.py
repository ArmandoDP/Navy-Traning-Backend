"""routers/metricas/crecimiento.py — pantalla Crecimiento: altas, bajas, retención por mes de alta,
renovación, clase muestra por sucursal y paquetes. Los cálculos viven en metricas.sql."""
from fastapi import APIRouter, Request
from .base import periodo, quien, rpc, semaforo, variacion, METAS

router = APIRouter()


def _pct(a, b):
  return round(100.0 * float(a) / float(b), 1) if a is not None and b else None


@router.get("/crecimiento")
async def crecimiento(request: Request, sucursal_id: str | None = None,
                      desde: str | None = None, hasta: str | None = None, fresco: bool = False):
  """?periodo=hoy|7d|30d (default)|mes|mes_anterior|3m|anio (o desde/hasta) &sucursal_id= (vacío = toda la red)"""
  quien(request, sucursal_id)
  d1, d2, a1, a2 = periodo(request.query_params.get("periodo") or "30d", desde, hasta)
  data, generado = rpc("metricas_crecimiento", fresco=fresco, p_desde=d1.isoformat(), p_hasta=d2.isoformat(),
                       p_suc=sucursal_id, p_ant_desde=a1.isoformat(), p_ant_hasta=a2.isoformat())
  data = dict(data or {})
  data["generado"] = generado
  r = data.get("resumen") or {}

  ret = data.get("retencion") or {}
  ret["pct"] = _pct(ret.get("siguen"), ret.get("entraron"))
  ret["semaforo"] = semaforo("retencion_90", ret["pct"])

  ren = data.get("renovacion") or {}
  ren["pct"] = _pct(ren.get("renovaron"), ren.get("vencieron"))
  ant = data.get("renovacion_ant")
  ren["variacion"] = ({"tipo": "puntos", "valor": round(ren["pct"] - float(ant), 1)}
                      if ren["pct"] is not None and ant is not None else {"tipo": "sin_dato"})

  conv_ant = data.get("conversion_ant")
  data["semaforos"] = {
    "churn": semaforo("churn", r.get("churn")),
    "conversion": semaforo("conversion", r.get("conversion")),
  }
  data["variaciones"] = {
    "nuevos": variacion(r.get("nuevos"), data.get("nuevos_ant"), minimo=5),
    "conversion": ({"tipo": "puntos", "valor": round(float(r["conversion"]) - float(conv_ant), 1)}
                   if r.get("conversion") is not None and conv_ant is not None else {"tipo": "sin_dato"}),
  }
  for s in data.get("muestras_sucursales") or []:
    s["semaforo"] = semaforo("conversion", s.get("conversion"))
  data["metas"] = METAS
  return data
