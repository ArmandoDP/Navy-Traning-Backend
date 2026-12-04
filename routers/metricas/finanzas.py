"""routers/metricas/finanzas.py — pantalla Finanzas: ingresos, nómina, comisiones, resultado, de dónde viene el
dinero, cada sucursal como negocio, The Galley, pagos fallidos y cobros que vienen.
Resultado = ingresos − nómina − comisiones − insumos Galley (sin renta ni servicios: no están en el sistema).
Los cálculos viven en metricas_operacion_finanzas.sql."""
from fastapi import APIRouter, Request
from .base import periodo, quien, rpc, semaforo, variacion, METAS

router = APIRouter()


@router.get("/finanzas")
async def finanzas(request: Request, sucursal_id: str | None = None,
                   desde: str | None = None, hasta: str | None = None, fresco: bool = False):
  """?periodo=hoy|7d|30d (default)|mes|mes_anterior|3m|anio (o desde/hasta) &sucursal_id= (vacío = toda la red)"""
  quien(request, sucursal_id)
  d1, d2, a1, a2 = periodo(request.query_params.get("periodo") or "30d", desde, hasta)
  data, generado = rpc("metricas_finanzas", fresco=fresco, p_desde=d1.isoformat(), p_hasta=d2.isoformat(),
                       p_suc=sucursal_id, p_ant_desde=a1.isoformat(), p_ant_hasta=a2.isoformat())
  data = dict(data or {})
  data["generado"] = generado
  k = data.get("kpis") or {}
  # Números de la base llegan como texto o decimal: todo a float para que el CRM sume sin sorpresas
  for c in ("ingresos", "ingresos_ant", "membresias", "galley", "nomina", "comisiones", "costo_galley",
            "resultado", "resultado_ant", "proximos_30", "proximos_auto"):
    k[c] = float(k.get(c) or 0)
  k["var_ingresos"] = variacion(k["ingresos"], k["ingresos_ant"], minimo=1000)
  k["var_resultado"] = variacion(k["resultado"], k["resultado_ant"], minimo=1000) if k["resultado_ant"] > 0 else {"tipo": "sin_dato"}
  k["semaforo_nomina"] = semaforo("nomina_pct", k.get("nomina_pct"))
  k["semaforo_margen"] = semaforo("margen", k.get("margen"))
  for s in data.get("sucursales") or []:
    for c in ("ingresos", "nomina", "comisiones", "costo_galley", "resultado"):
      s[c] = float(s.get(c) or 0)
    s["semaforo"] = semaforo("margen", s.get("margen"))
  for lista in ("serie", "origen", "metodos", "proximos"):
    for f in data.get(lista) or []:
      for c, v in list(f.items()):
        if c not in ("inicio", "nombre", "metodo") and v is not None:
          f[c] = float(v)
  g = data.get("galley") or {}
  for c in ("ventas", "costo", "pendientes_monto"):
    g[c] = float(g.get(c) or 0)
  for t in g.get("top") or []:
    t["monto"] = float(t.get("monto") or 0); t["piezas"] = float(t.get("piezas") or 0)
  fa = data.get("fallidos") or {}
  for c in ("monto", "recuperado_monto"):
    fa[c] = float(fa.get(c) or 0)
  data["metas"] = METAS
  return data