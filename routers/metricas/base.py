"""routers/metricas/base.py — lo común: quién puede ver qué, el periodo, las metas y la llamada a la base."""
import threading
import time
from datetime import date, datetime, timedelta, timezone
from fastapi import HTTPException, Request
from services.supabase import supabase
from routers.checador import _staff, _es_admin

CDMX = timezone(timedelta(hours=-6))

# Periodos del selector de arriba
PERIODOS = {"hoy", "7d", "30d", "mes", "mes_anterior", "3m", "anio"}   # default: 30d

# Metas del semáforo (verde / amarillo / rojo). Iniciales sugeridas; Navy las ajusta después.
#   menor = True → mientras más bajo, mejor (churn, no-show, nómina)
METAS = {
  "churn":      {"verde": 6,  "rojo": 8,  "menor": True},
  "ocupacion":  {"verde": 50, "rojo": 30, "menor": False},
  "conversion": {"verde": 35, "rojo": 25, "menor": False},
  "retencion_90": {"verde": 75, "rojo": 65, "menor": False},
  "nomina_pct": {"verde": 35, "rojo": 45, "menor": True},
  "no_show":    {"verde": 6,  "rojo": 10, "menor": True},
  "checaron":   {"verde": 95, "rojo": 80, "menor": False},   # % de clases en que el coach sí checó
  "margen":     {"verde": 40, "rojo": 25, "menor": False},   # resultado ÷ ingresos (sin renta ni servicios)
}


def hoy() -> date:
  return datetime.now(CDMX).date()


def _restar_meses(d: date, n: int) -> date:
  m = d.month - n
  y = d.year + (m - 1) // 12
  m = (m - 1) % 12 + 1
  ultimo = (date(y + (m == 12), m % 12 + 1, 1) - timedelta(days=1)).day
  return date(y, m, min(d.day, ultimo))


def periodo(clave: str, desde: str | None = None, hasta: str | None = None) -> tuple[date, date, date, date]:
  """Fechas (en CDMX) del periodo elegido y contra qué se compara: (desde, hasta, ant_desde, ant_hasta).
  Este mes → mismos días del mes anterior · Mes anterior → el mes de antes · Este año → mismos días del año pasado ·
  Hoy / 7 / 30 días / 3 meses / fechas a mano → el periodo anterior del mismo tamaño."""
  h = hoy()
  if desde and hasta:
    try:
      d1, d2 = date.fromisoformat(desde), date.fromisoformat(hasta)
    except ValueError:
      raise HTTPException(status_code=400, detail="Fechas inválidas.")
    if d2 < d1:
      raise HTTPException(status_code=400, detail="La fecha final es antes de la inicial.")
    if (d2 - d1).days > 731:
      raise HTTPException(status_code=400, detail="El periodo no puede ser mayor a 2 años.")
  elif clave == "hoy":
    d1, d2 = h, h
  elif clave == "7d":
    d1, d2 = h - timedelta(days=6), h
  elif clave == "mes":
    d1, d2 = h.replace(day=1), h
    return d1, d2, _restar_meses(d1, 1), _restar_meses(d2, 1)
  elif clave == "mes_anterior":
    d2 = h.replace(day=1) - timedelta(days=1)
    d1 = d2.replace(day=1)
    a2 = d1 - timedelta(days=1)
    return d1, d2, a2.replace(day=1), a2
  elif clave == "3m":
    d1, d2 = h - timedelta(days=89), h
  elif clave == "anio":
    d1, d2 = h.replace(month=1, day=1), h
    return d1, d2, _restar_meses(d1, 12), _restar_meses(d2, 12)
  else:                                                  # "30d" (default)
    d1, d2 = h - timedelta(days=29), h
  dias = (d2 - d1).days + 1
  return d1, d2, d1 - timedelta(days=dias), d1 - timedelta(days=1)


def quien(request: Request, sucursal_id: str | None) -> dict:
  """Dirección ve toda la red y cualquier sucursal. Gerencia solo sus sucursales (y no la red completa)."""
  s = _staff(request)
  if _es_admin(s):
    return s
  if (s.get("rol") or "").lower() != "gerente":
    raise HTTPException(status_code=403, detail="Los tableros son solo para Dirección y Gerencia.")
  if not sucursal_id:
    raise HTTPException(status_code=403, detail="Elige una de tus sucursales arriba.")
  ids = {x["sucursal_id"] for x in supabase.table("staff_sucursales").select("sucursal_id")
         .eq("staff_id", s["id"]).execute().data or []}
  if s.get("sucursal_asignada_id"):
    ids.add(s["sucursal_asignada_id"])
  if sucursal_id not in ids:
    raise HTTPException(status_code=403, detail="No tienes acceso a esa sucursal.")
  return s


# Cada resultado se guarda 5 min. Los tableros en Global (lo que más tarda en calcularse) se recalculan
# solos cada 4 min en segundo plano, así que la primera persona que los abre ya no espera.
# Las rutas son "def" (no "async def"): FastAPI las corre aparte y el backend no se traba mientras calcula.
CACHE_SEG = 300
CALENTAR_CADA = 240
_cache: dict[tuple, tuple[float, str, object]] = {}


def rpc(funcion: str, fresco: bool = False, **params) -> tuple[object, str]:
  """Llama a una función de metricas.sql (solo el backend tiene permiso). Guarda el resultado 60 s para que
  varias personas abriendo el mismo tablero no recalculen todo. Regresa (datos, hora en que se calculó)."""
  clave = (funcion, tuple(sorted(params.items())))
  hit = _cache.get(clave)
  if hit and not fresco and time.time() - hit[0] < CACHE_SEG:
    return hit[2], hit[1]
  try:
    datos = supabase.rpc(funcion, params).execute().data
  except Exception as e:
    print(f"💥 métricas {funcion}: {e}")
    raise HTTPException(status_code=500, detail="No se pudieron calcular los números. Intenta de nuevo.")
  generado = datetime.now(timezone.utc).isoformat()
  if len(_cache) > 300:
    _cache.clear()
  _cache[clave] = (time.time(), generado, datos)
  return datos, generado


def semaforo(metrica: str, valor) -> str | None:
  """'verde' · 'amarillo' · 'rojo' (o None si no hay dato o meta)."""
  m = METAS.get(metrica)
  if not m or valor is None:
    return None
  v = float(valor)
  if m["menor"]:
    return "verde" if v < m["verde"] else ("rojo" if v > m["rojo"] else "amarillo")
  return "verde" if v >= m["verde"] else ("rojo" if v < m["rojo"] else "amarillo")


def variacion(actual, anterior, minimo: float = 10) -> dict:
  """Cambio contra el periodo anterior. Si antes casi no había datos → 'nuevo' (en lugar de +5,999%)."""
  if actual is None or anterior is None:
    return {"tipo": "sin_dato"}
  a, b = float(actual), float(anterior)
  if b < minimo:
    return {"tipo": "nuevo"} if a > 0 else {"tipo": "sin_dato"}
  return {"tipo": "pct", "valor": round((a - b) / b * 100, 1)}


# ── Precalentar: Dashboard, Crecimiento, Operación y Finanzas en Global, periodo por default (30 días) ──
def _calentar():
  time.sleep(20)                                         # dejar que arranque el servidor
  while True:
    try:
      d1, d2, a1, a2 = periodo("30d")
      for f in ("metricas_dashboard", "metricas_operacion", "metricas_crecimiento", "metricas_finanzas"):
        try:
          rpc(f, fresco=True, p_desde=d1.isoformat(), p_hasta=d2.isoformat(),
              p_suc=None, p_ant_desde=a1.isoformat(), p_ant_hasta=a2.isoformat())
        except Exception as e:
          print(f"⚠️ precalentar {f}: {e}")
    except Exception as e:
      print(f"⚠️ precalentar métricas: {e}")
    time.sleep(CALENTAR_CADA)


threading.Thread(target=_calentar, daemon=True, name="calentar-metricas").start()