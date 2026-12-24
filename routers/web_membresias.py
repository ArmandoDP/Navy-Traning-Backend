"""
routers/web_membresias.py — Membresías y compra desde la página web.  Prefijo /web (igual que web_reservas)

  GET  /web/paquetes?sucursal=Condesa Gym          planes en línea de esa sucursal, con precio y promoción vigente (público)
  POST /web/comprar/previa   {paquete_id, sucursal}  (con sesión) lo que se cobra hoy y los avisos antes de comprar:
                                                     plan actual / cola, cambio de sucursal principal, membresía en pausa
  POST /web/comprar          {paquete_id, sucursal, lang, acepto}   (con sesión) abre Stripe Checkout y regresa a la web
  POST /web/penalizacion/pagar {penalizacion_id, lang}               (con sesión) pagar un no-show pendiente en Stripe

El cobro es EXACTAMENTE el de la app: stripe_service.checkout_paquete (misma cuenta de Stripe por sucursal, mismo precio
de paquete_precios, misma promoción, misma cola sin cobro doble). Al terminar, Stripe regresa a la web:
  /membresias?pago=ok  ·  /reservar?pago=ok (penalización)   (o /en/... si compró en inglés)
y el webhook de siempre activa el plan, guarda el pago y manda el comprobante.

Registrar en main.py (junto a web_reservas):
  from routers import web_membresias
  app.include_router(web_membresias.router, prefix="/web")
Variable de entorno en Railway: WEB_URL=https://navytrainingcenter.com (o la de Vercel mientras se prueba)
"""
import os, time, threading
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from fastapi import APIRouter, Request, Response
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool
from services.supabase import supabase
from services import stripe_service as ss
from services import promociones as promos
from services.stripe_activacion import membresia_activa
from routers.web_reservas import _error, _cliente_de, _membresias, _elegir, _estatus, _limite, CDMX

router = APIRouter()

WEB_URL = (os.getenv("WEB_URL") or "https://navytrainingcenter.com").rstrip("/")
PAGINAS = {  # a dónde regresa Stripe, en cada idioma
  "membresias": {"es": "/membresias", "en": "/en/memberships"},
  "reservar":   {"es": "/reservar",   "en": "/en/book"},
}


# ── Utilidades ────────────────────────────────────────────────────────────────
def _sucursal(nombre: str) -> dict:
  s = supabase.table("sucursales").select("id, nombre").ilike("nombre", (nombre or "").strip()).limit(1).execute().data
  if not s:
    _error(404, "sucursal", "No encontramos esa sucursal.")
  return s[0]


def _fecha(iso: str | None) -> str | None:
  """'2026-12-24' (la web la escribe en el idioma de la página)"""
  return str(iso)[:10] if iso else None


def _nombres_sucursales(ids: list[str]) -> dict[str, str]:
  if not ids:
    return {}
  return {s["id"]: s["nombre"] for s in supabase.table("sucursales").select("id, nombre").in_("id", ids).execute().data or []}


def _promo(cliente_id: str | None, paq: dict, suc_id: str, monto: float) -> dict | None:
  """La promoción vigente (la misma función que usa el cobro). Si falla, el plan se muestra sin promoción."""
  try:
    p = promos.mejor_promocion(cliente_id, "paquete", paq["id"], suc_id, monto, recurrente=bool(paq.get("es_recurrente")))
  except Exception as e:
    print("promo web:", e)
    return None
  if not p or p.get("precio_final") is None or float(p["precio_final"]) >= monto:
    return None
  return {"precio_final": float(p["precio_final"]), "precio_original": monto, "texto": p.get("texto")}


# ── Planes de una sucursal (público) ──────────────────────────────────────────
COLS_PAQ = "id, nombre, precio, vigencia_dias, duracion, clases_incluidas, es_recurrente, estatus, visible_en_app, bio, codigo_interno, sucursal_id"


_pool = ThreadPoolExecutor(max_workers=8)


def _paquetes(sucursal: str) -> dict:
  suc = _sucursal(sucursal)
  # Precio por sucursal (paquete_precios, igual que stripe_service.precio_paquete) y los paquetes propios de la sucursal: en paralelo
  f_precios = _pool.submit(lambda: supabase.table("paquete_precios").select("paquete_id, precio_app")
                           .eq("sucursal_id", suc["id"]).eq("activo", True).execute().data or [])
  f_propios = _pool.submit(lambda: supabase.table("paquetes").select(COLS_PAQ).eq("sucursal_id", suc["id"]).execute().data or [])
  precio_de = {p["paquete_id"]: float(p["precio_app"]) for p in f_precios.result() if p.get("precio_app")}
  ids = list(precio_de)
  paqs = supabase.table("paquetes").select(COLS_PAQ).in_("id", ids).execute().data or [] if ids else []
  propios = f_propios.result()
  vistos = {p["id"] for p in paqs}
  paqs += [p for p in propios if p["id"] not in vistos and float(p.get("precio") or 0) > 0]
  paqs = [p for p in paqs if (p.get("estatus") or "Activo") == "Activo" and p.get("visible_en_app") is not False]

  # Salones de ESTA sucursal a los que da acceso cada paquete
  rooms: dict[str, list[str]] = {}
  if paqs:
    filas = supabase.table("paquete_rooms").select("paquete_id, rooms(nombre, sucursal_id)").in_("paquete_id", [p["id"] for p in paqs]).execute().data or []
    for f in filas:
      r = f.get("rooms") or {}
      if r.get("sucursal_id") == suc["id"] and r.get("nombre"):
        lista = rooms.setdefault(f["paquete_id"], [])
        if r["nombre"].strip() not in lista:
          lista.append(r["nombre"].strip())

  # Promociones de todos los planes a la vez (antes era una tras otra y era lo que más tardaba)
  montos = {p["id"]: precio_de.get(p["id"]) or float(p.get("precio") or 0) for p in paqs}
  paqs = [p for p in paqs if montos[p["id"]] > 0]
  promo_de = dict(zip([p["id"] for p in paqs], _pool.map(lambda p: _promo(None, p, suc["id"], montos[p["id"]]), paqs)))

  out = []
  for p in paqs:
    monto = montos[p["id"]]
    out.append({
      "id": p["id"], "nombre": (p.get("nombre") or "").strip(), "precio": monto,
      "es_recurrente": bool(p.get("es_recurrente")), "vigencia_dias": p.get("vigencia_dias") or p.get("duracion") or 30,
      "clases_incluidas": p.get("clases_incluidas"), "bio": p.get("bio"), "rooms": rooms.get(p["id"], []),
      "msi": "MSI" in (p.get("codigo_interno") or "").upper(), "recomendado": "flex" in (p.get("nombre") or "").lower(),
      "promo": promo_de.get(p["id"]),
    })
  return {"sucursal": suc["nombre"], "paquetes": out}


# Respuesta guardada por sucursal: se contesta al instante y, si ya tiene más de 2 min, se refresca por detrás
# (el siguiente que entre ya ve los precios nuevos). Un cambio de precio en el CRM se ve en la web en ~2 min.
_cache: dict[str, tuple[float, dict]] = {}
_refrescando: set[str] = set()
FRESCO, MAXIMO = 120, 1800


def _refrescar(k: str, sucursal: str):
  try:
    _cache[k] = (time.time(), _paquetes(sucursal))
  except Exception as e:
    print("paquetes web:", repr(e))
  finally:
    _refrescando.discard(k)


@router.get("/paquetes")
async def paquetes(sucursal: str, response: Response):
  response.headers["Cache-Control"] = "public, max-age=60"
  k = sucursal.strip().lower()
  guardado = _cache.get(k)
  if guardado and time.time() - guardado[0] < MAXIMO:
    if time.time() - guardado[0] > FRESCO and k not in _refrescando:
      _refrescando.add(k)
      threading.Thread(target=_refrescar, args=(k, sucursal), daemon=True).start()
    return guardado[1]
  d = await run_in_threadpool(_paquetes, sucursal)
  _cache[k] = (time.time(), d)
  return d


# ── Antes de comprar: precio de hoy y avisos (las mismas reglas que FlujoPlan de la app) ──
class CompraIn(BaseModel):
  paquete_id: str
  sucursal: str
  lang: str | None = "es"
  acepto: bool | None = None


def _paquete_vendible(paquete_id: str) -> dict:
  paq = supabase.table("paquetes").select(COLS_PAQ).eq("id", paquete_id).limit(1).execute().data
  if not paq or (paq[0].get("estatus") or "Activo") != "Activo" or paq[0].get("visible_en_app") is False:
    _error(404, "no_disponible", "Este plan ya no está disponible en línea. Escríbenos por WhatsApp y te ayudamos.")
  return paq[0]


def _previa(request: Request, b: CompraIn) -> dict:
  cli = _cliente_de(request)
  paq = _paquete_vendible(b.paquete_id)
  suc = _sucursal(b.sucursal)

  # Precio: el de la sucursal; si renueva el MISMO plan recurrente, se respeta el precio que ya paga (igual que el cobro)
  monto = ss.precio_paquete(paq, suc["id"])
  if monto <= 0:
    _error(400, "sin_precio", "Este plan no tiene precio en esta sucursal.")
  memb_act = membresia_activa(cli["id"])
  renueva_mismo = bool(paq.get("es_recurrente") and memb_act and memb_act.get("paquete_id") == paq["id"] and memb_act.get("precio_pagado"))
  if renueva_mismo:
    monto = float(memb_act["precio_pagado"])
  promo = None if renueva_mismo else _promo(cli["id"], paq, suc["id"], monto)
  monto_hoy = promo["precio_final"] if promo else monto

  # Recurrente con plan activo: el primer cobro cae cuando termina el actual (sin cobro doble), igual que checkout_paquete
  cobro_en = None
  if paq.get("es_recurrente") and memb_act and memb_act.get("fecha_fin"):
    arranque = datetime.combine(date.fromisoformat(memb_act["fecha_fin"]), datetime.min.time(), tzinfo=CDMX)
    if arranque - datetime.now(timezone.utc) > timedelta(hours=49):
      cobro_en = _fecha(memb_act["fecha_fin"])

  # Avisos: plan actual / cola y cambio de sucursal principal (los paquetes por clases no cambian ni plan ni sucursal)
  avisos = {"plan_actual": None, "cambio_sucursal": None, "pausada": None}
  lista = [m for m in _membresias(cli["id"]) if _estatus(m) in ("activa", "pausada", "en fila")]
  actual = _elegir(lista) or next((m for m in sorted(lista, key=lambda m: m.get("created_at") or "") if _estatus(m) == "en fila"), None)
  por_clases = lambda m: bool((m.get("paquetes") or {}).get("clases_incluidas"))
  if actual and _estatus(actual).startswith("pausad"):
    avisos["pausada"] = {"nombre": ((actual.get("paquetes") or {}).get("nombre") or "tu plan").strip(),
                         "hasta": _fecha(actual.get("fecha_fin_pausa") or actual.get("pausa_hasta"))}
  if not paq.get("clases_incluidas"):
    if actual and not por_clases(actual) and actual.get("paquete_id") != paq["id"]:
      pendiente = bool(actual.get("activacion_pendiente")) or _estatus(actual) == "en fila"
      avisos["plan_actual"] = {
        "nombre": ((actual.get("paquetes") or {}).get("nombre") or "tu plan").strip(),
        "fecha_fin": _fecha(actual.get("fecha_fin")) if not pendiente else None,
        "renueva": bool(actual.get("stripe_subscription_id")),
        "pendiente": pendiente,
      }
    if cli.get("sucursal_id") and cli["sucursal_id"] != suc["id"]:
      acc = supabase.table("paquete_accesos_sucursales").select("sucursal_id").eq("paquete_id", paq["id"]).execute().data or []
      marcadas = [a["sucursal_id"] for a in acc if a.get("sucursal_id")]
      if not marcadas:
        rms = supabase.table("paquete_rooms").select("rooms(sucursal_id)").eq("paquete_id", paq["id"]).execute().data or []
        marcadas = [(r.get("rooms") or {}).get("sucursal_id") for r in rms if (r.get("rooms") or {}).get("sucursal_id")]
      ids = list(dict.fromkeys([suc["id"], *marcadas]))
      nombres = _nombres_sucursales(ids + [cli["sucursal_id"]])
      avisos["cambio_sucursal"] = {
        "actual": nombres.get(cli["sucursal_id"]), "destino": suc["nombre"],
        "accesos": [nombres[i] for i in ids if i in nombres],
        "pierde": nombres.get(cli["sucursal_id"]) if cli["sucursal_id"] not in ids else None,
      }

  return {"monto_hoy": 0 if cobro_en else monto_hoy, "precio": monto, "primer_cobro": monto_hoy if cobro_en else None,
          "cobro_en": cobro_en, "promo": promo, "avisos": avisos}


@router.post("/comprar/previa")
async def comprar_previa(body: CompraIn, request: Request):
  return await run_in_threadpool(_previa, request, body)


def _retorno(pagina: str, lang: str | None) -> str:
  return f"{WEB_URL}{PAGINAS[pagina]['en' if lang == 'en' else 'es']}"


def _comprar(request: Request, b: CompraIn) -> dict:
  if not b.acepto:
    _error(400, "terminos", "Para comprar acepta los términos y el aviso de privacidad.")
  cli = _cliente_de(request)
  _paquete_vendible(b.paquete_id)
  suc = _sucursal(b.sucursal)
  # Si debe un no-show, primero se paga (igual que para reservar)
  pen = supabase.table("penalizaciones_noshow").select("id, monto").eq("cliente_id", cli["id"]).eq("estatus", "Pendiente").limit(1).execute().data
  if pen:
    _error(402, "penalizacion_pendiente", f"Tienes una penalización por no asistir pendiente de ${float(pen[0]['monto']):,.0f}. Págala para continuar.")
  supabase.table("clientes").update({"acepto_terminos": True, "acepto_privacidad": True}).eq("id", cli["id"]).execute()
  marca = ss.retorno_web.set(_retorno("membresias", b.lang))
  try:
    r = ss.checkout_paquete(cli["id"], b.paquete_id, suc["id"], "web")
  except ValueError as e:
    _error(400, "no_disponible", str(e))
  except Exception as e:
    print("checkout web:", repr(e))
    _error(500, "error", "No pudimos abrir el pago. Intenta de nuevo en un momento.")
  finally:
    ss.retorno_web.reset(marca)
  return {"url": r["url"]}


@router.post("/comprar")
async def comprar(body: CompraIn, request: Request):
  _limite(request, maximo=20)
  return await run_in_threadpool(_comprar, request, body)


# ── Pagar una penalización de no-show (la pide Reservar antes de dejar reservar) ──
class PenalizacionIn(BaseModel):
  penalizacion_id: str
  lang: str | None = "es"


def _pagar_penalizacion(request: Request, b: PenalizacionIn) -> dict:
  cli = _cliente_de(request)
  pen = supabase.table("penalizaciones_noshow").select("id, cliente_id, estatus").eq("id", b.penalizacion_id).limit(1).execute().data
  if not pen or pen[0]["cliente_id"] != cli["id"]:
    _error(404, "no_encontrada", "No encontramos esa penalización.")
  if pen[0].get("estatus") != "Pendiente":
    _error(409, "ya_pagada", "Esa penalización ya está pagada. Ya puedes reservar.")
  marca = ss.retorno_web.set(_retorno("reservar", b.lang))
  try:
    r = ss.checkout_penalizacion(b.penalizacion_id, "web")
  except Exception as e:
    print("penalización web:", repr(e))
    _error(500, "error", "No pudimos abrir el pago. Intenta de nuevo en un momento.")
  finally:
    ss.retorno_web.reset(marca)
  return {"url": r["url"]}


@router.post("/penalizacion/pagar")
async def pagar_penalizacion(body: PenalizacionIn, request: Request):
  return await run_in_threadpool(_pagar_penalizacion, request, body)