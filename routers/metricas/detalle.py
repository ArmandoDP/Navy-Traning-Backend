"""routers/metricas/detalle.py — la lista que hay detrás de cada número (el panel al dar clic).
Usa exactamente la misma definición que el número: el 23 de la tarjeta y los 23 de la lista siempre coinciden."""
from fastapi import APIRouter, HTTPException, Request
from .base import periodo, quien, rpc

router = APIRouter()

LISTAS = {
  "miembros":       "Miembros activos",
  "nuevos":         "Clientes nuevos",
  "regresaron":     "Regresaron",
  "bajas":          "Se fueron",
  "riesgo":         "Clientes en riesgo",
  "vencen":         "Membresías que vencen",
  "clases_vacias":  "Clases de hoy y mañana vacías",
  "pagos_fallidos": "Pagos fallidos",
  "muestras":       "Clases muestra",
  "visitas":        "Visitas",
  "ingresos":       "Ingresos",
  "cohorte":        "Entraron ese mes",
  "renovaciones":   "Planes que terminaron",
  "paquete":        "Quién lo compró",
  # Operación y Finanzas (metricas_operacion_finanzas.sql)
  "clases":            "Clases del periodo",
  "no_show":           "No llegaron",
  "coach":             "Clases del coach",
  "sin_checar":        "Clases sin checar",
  "pagos_metodo":      "Pagos",
  "galley_pendientes": "Cobros a tarjeta sin confirmar",
  "proximos_cobros":   "Planes que terminan en 30 días",
}
EXTRA = {"clases", "no_show", "coach", "sin_checar", "pagos_metodo", "galley_pendientes", "proximos_cobros"}


@router.get("/detalle/{lista}")
async def detalle(lista: str, request: Request, sucursal_id: str | None = None, extra: str | None = None,
                  desde: str | None = None, hasta: str | None = None):
  if lista not in LISTAS:
    raise HTTPException(status_code=404, detail="Esa lista no existe.")
  quien(request, sucursal_id)
  d1, d2, _, _ = periodo(request.query_params.get("periodo") or "30d", desde, hasta)
  filas, _ = rpc("metricas_detalle_extra" if lista in EXTRA else "metricas_detalle", p_lista=lista, p_desde=d1.isoformat(), p_hasta=d2.isoformat(),
                 p_suc=sucursal_id, p_extra=extra)
  filas = filas or []
  return {"lista": lista, "titulo": LISTAS[lista], "desde": d1.isoformat(), "hasta": d2.isoformat(),
          "total": len(filas), "filas": filas}