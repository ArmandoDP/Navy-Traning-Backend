"""
routers/web_reservas.py — Reservas desde la página web (navytrainingcenter.com).  Prefijo /web

  GET  /web/horario?sucursal=Lomas Studio&dias=7     clases con lugar (público, sin datos de clientes)
  GET  /web/clase/{id}/lugares                      el mapa del salón y qué lugares están ocupados (para elegir lugar)
  POST /web/clase-muestra                           reserva la clase muestra de alguien que no es cliente
  POST /web/acceso/codigo     {email, nuevo?}       le manda su código para entrar (igual que la app); nuevo=true: cuenta nueva (Membresías)
  POST /web/acceso/verificar  {email, codigo, registro?}  revisa el código y regresa la sesión (token); con registro crea su cuenta
  GET  /web/mi-cuenta                               (con sesión) nombre, plan y clases que ya tiene reservadas
  POST /web/reservar                                (con sesión) reserva de un cliente Navy con su plan

Clientes Navy: entran con su correo y el código que les llega (la misma cuenta de la app). La reserva usa las
MISMAS reglas que la app (plan vigente, pausa, sucursal y room permitidos, clases restantes, empalmes, cupo),
pero revisadas aquí en el backend para que nadie se las pueda saltar desde el navegador.

Clase muestra: gratis, a cualquier clase, una por persona (por correo o por celular, contando también las que
se registraron en recepción). Queda como reserva normal de la clase con es_clase_muestra = true y origen "Web",
así recepción la ve en la lista y el checador, Wellhub y TotalPass cuentan el lugar como ocupado.

Registrar en main.py:
  from routers import web_reservas
  app.include_router(web_reservas.router, prefix="/web")
y en CORS (allow_origins) agregar el dominio de la página: "http://localhost:4321" y el de Vercel / navytrainingcenter.com.
"""
import os
import re
import time
import httpx
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from fastapi import APIRouter, BackgroundTasks, HTTPException, Request
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool
from services.supabase import supabase
from routers.sincronizacion import sincronizar_cupos
from routers.confirmar_reserva import enviar_correo_reserva, confirmar_notificacion_reserva
from services.auth_app import email_de_sesion

router = APIRouter()

ORIGEN = "Web"
DIAS_MAX = 14                      # hasta cuántos días adelante se puede ver el horario
MIN_ANTES_MUESTRA = 30             # la clase muestra se reserva con al menos 30 min de anticipación (para que recepción se entere)
CDMX = timezone(timedelta(hours=-6))
DIAS_SEMANA = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]
MESES = ["enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto", "septiembre", "octubre", "noviembre", "diciembre"]


# ── Utilidades ────────────────────────────────────────────────────────────────
def _dt(iso: str) -> datetime:
  return datetime.fromisoformat(str(iso).replace("Z", "+00:00"))


def _cuando(iso: str) -> str:
  """'jueves 18 de diciembre a las 7:00 pm' en hora de CDMX"""
  d = _dt(iso).astimezone(CDMX)
  hora = d.strftime("%I:%M %p").lstrip("0").lower()
  return f"{DIAS_SEMANA[d.weekday()]} {d.day} de {MESES[d.month - 1]} a las {hora}"


def _cel(tel: str | None) -> str:
  """Los últimos 10 dígitos (así '+52 1 55…' y '55…' son el mismo celular)"""
  d = re.sub(r"\D", "", tel or "")
  return d[-10:] if len(d) >= 10 else d


# Límite sencillo por IP para que nadie llene clases con reservas falsas
_intentos: dict[str, deque] = defaultdict(deque)
def _limite(request: Request, maximo: int = 6, ventana_seg: int = 3600):
  ip = (request.headers.get("x-forwarded-for") or (request.client.host if request.client else "?")).split(",")[0].strip()
  ahora = time.time()
  q = _intentos[ip]
  while q and ahora - q[0] > ventana_seg:
    q.popleft()
  if len(q) >= maximo:
    raise HTTPException(status_code=429, detail="Hiciste muchos intentos seguidos. Intenta de nuevo en un rato o escríbenos por WhatsApp.")
  q.append(ahora)


# ── Horario público ───────────────────────────────────────────────────────────
def _horario(sucursal: str, dias: int) -> dict:
  suc = supabase.table("sucursales").select("id, nombre").ilike("nombre", sucursal.strip()).limit(1).execute().data
  if not suc:
    raise HTTPException(status_code=404, detail="No encontramos esa sucursal.")
  suc = suc[0]
  ahora = datetime.now(timezone.utc)
  hasta = ahora + timedelta(days=max(1, min(dias, DIAS_MAX)))
  clases = supabase.table("clases")\
    .select("id, nombre_clase, horario, duracion_minutos, capacidad_max, estado, room_id, staff(nombre)")\
    .eq("sucursal_id", suc["id"]).gte("horario", ahora.isoformat()).lte("horario", hasta.isoformat())\
    .order("horario").execute().data or []
  clases = [c for c in clases if (c.get("estado") or "Activa") == "Activa"]

  # Lugares ocupados de todas las clases en una sola consulta
  ocupados: dict[str, int] = defaultdict(int)
  ids = [c["id"] for c in clases]
  for i in range(0, len(ids), 150):
    filas = supabase.table("reservas").select("clase_id, lista_espera").in_("clase_id", ids[i:i + 150])\
      .neq("estatus", "Cancelada").execute().data or []
    for r in filas:
      if not r.get("lista_espera"):
        ocupados[r["clase_id"]] += 1

  return {
    "sucursal": suc["nombre"],
    "clases": [{
      "id": c["id"],
      "nombre": (c.get("nombre_clase") or "").strip(),
      "horario": c["horario"],
      "duracion": c.get("duracion_minutos") or 60,
      "coach": ((c.get("staff") or {}).get("nombre") or "").strip() or None,
      "capacidad": c.get("capacidad_max") or 0,
      "libres": max(0, (c.get("capacidad_max") or 0) - ocupados[c["id"]]),
    } for c in clases],
  }


@router.get("/horario")
async def horario(sucursal: str, dias: int = 7):
  return await run_in_threadpool(_horario, sucursal, dias)


# ── Clase muestra ─────────────────────────────────────────────────────────────
class MuestraIn(BaseModel):
  clase_id: str
  spot_id: str | None = None
  nombre: str
  apellidos: str = ""
  email: str
  telefono: str


def _muestra_anterior(cliente_ids: list[str]) -> dict | None:
  """La clase muestra que ya tomó (reservada desde la web/app o registrada en recepción)."""
  if not cliente_ids:
    return None
  r = supabase.table("reservas").select("id, created_at, clases(nombre_clase, horario, sucursales(nombre))")\
    .in_("cliente_id", cliente_ids).eq("es_clase_muestra", True).neq("estatus", "Cancelada")\
    .order("created_at", desc=True).limit(1).execute().data
  if r:
    c = r[0].get("clases") or {}
    return {"clase": (c.get("nombre_clase") or "").strip(), "horario": c.get("horario"),
            "sucursal": (c.get("sucursales") or {}).get("nombre")}
  try:
    a = supabase.table("asistencias").select("*").in_("cliente_id", cliente_ids).eq("es_clase_muestra", True)\
      .order("created_at", desc=True).limit(1).execute().data
  except Exception:
    a = None
  if a:
    return {"clase": "Clase muestra", "horario": a[0].get("fecha_hora") or a[0].get("created_at"), "sucursal": None}
  return None


def _num(x) -> int:
  d = re.sub(r"\D", "", str(x.get("numero") or ""))
  return int(d) if d else 0


_pool = ThreadPoolExecutor(max_workers=6)
_salones: dict[str, tuple[float, list, list]] = {}    # room_id → (cuándo, layout, room_spots): el plano casi nunca cambia
SALON_SEG = 600


def _salon(room_id: str) -> tuple[list, list]:
  guardado = _salones.get(room_id)
  if guardado and time.time() - guardado[0] < SALON_SEG:
    return guardado[1], guardado[2]
  room = supabase.table("rooms").select("layout, room_spots(id, numero, tipo, fila, columna, bloqueado)")\
    .eq("id", room_id).limit(1).execute().data
  layout = (room[0].get("layout") if room else None) or []
  spots = (room[0].get("room_spots") if room else None) or []
  layout = layout if isinstance(layout, list) else []
  _salones[room_id] = (time.time(), layout, spots)
  return layout, spots


def _mapa(clase: dict) -> tuple[list[dict], list[dict], set]:
  """(layout, room_spots, ids ocupados) del salón de la clase. Sin salón: listas vacías.
  El plano sale de memoria (10 min) y las reservas y los lugares del CRM se piden al mismo tiempo."""
  if not clase.get("room_id"):
    return [], [], set()

  def reservas():
    return supabase.table("reservas").select("spot_id").eq("clase_id", clase["id"])\
      .not_.in_("estatus", ["Cancelada", "Cancelado"]).execute().data or []

  def del_crm():
    # Lugares que el CRM guardó en la tabla spots (reservas viejas hechas desde recepción)
    try:
      return supabase.table("spots").select("numero").eq("clase_id", clase["id"]).execute().data or []
    except Exception:
      return []

  f_salon, f_res, f_crm = _pool.submit(_salon, clase["room_id"]), _pool.submit(reservas), _pool.submit(del_crm)
  layout, spots = f_salon.result()
  ocupados = {r["spot_id"] for r in f_res.result() if r.get("spot_id")}
  numeros_crm = {str(x["numero"]) for x in f_crm.result()}
  ocupados |= {sp["id"] for sp in spots if str(sp.get("numero")) in numeros_crm}
  return layout, spots, ocupados


def _lugar(clase: dict, spot_id: str | None) -> tuple[str | None, str | None]:
  """El lugar de la reserva: el que eligió (si sigue libre) o, si no eligió, el primero libre.
  Clases sin mapa: sin lugar. Regresa (spot_id, numero)."""
  _, spots, ocupados = _mapa(clase)
  if not spots:
    return None, None
  if spot_id:
    sp = next((x for x in spots if x["id"] == spot_id), None)
    if not sp or sp.get("bloqueado"):
      _error(400, "spot_invalido", "Ese lugar no está disponible. Elige otro en el mapa.")
    if spot_id in ocupados:
      _error(409, "spot_ocupado", "Alguien acaba de ganar ese lugar. Elige otro en el mapa.")
    return sp["id"], str(sp["numero"])
  for sp in sorted(spots, key=_num):
    if not sp.get("bloqueado") and sp["id"] not in ocupados:
      return sp["id"], str(sp["numero"])
  _error(409, "clase_llena", "Esa clase se acaba de llenar. Elige otro horario.")


def _lugares(clase_id: str) -> dict:
  c = supabase.table("clases").select("id, capacidad_max, estado, room_id").eq("id", clase_id).limit(1).execute().data
  if not c or (c[0].get("estado") or "Activa") != "Activa":
    _error(404, "no_disponible", "Esa clase ya no está disponible.")
  layout, spots, ocupados = _mapa(c[0])
  return {
    "layout": [{"fila": x.get("fila"), "columna": x.get("columna"), "tipo": x.get("tipo")} for x in layout],
    "spots": [{"id": x["id"], "numero": str(x.get("numero") or ""), "fila": x.get("fila"), "columna": x.get("columna"),
               "libre": not x.get("bloqueado") and x["id"] not in ocupados} for x in spots],
  }


@router.get("/clase/{clase_id}/lugares")
async def lugares(clase_id: str):
  return await run_in_threadpool(_lugares, clase_id)


def _reservar_muestra(b: MuestraIn) -> dict:
  nombre = " ".join(f"{b.nombre} {b.apellidos}".split())
  email = (b.email or "").strip().lower()
  cel = _cel(b.telefono)
  if len(nombre) < 3:
    raise HTTPException(status_code=400, detail="Escribe tu nombre completo.")
  if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
    raise HTTPException(status_code=400, detail="Revisa tu correo.")
  if len(cel) != 10:
    raise HTTPException(status_code=400, detail="Revisa tu celular: deben ser 10 dígitos.")

  clase = supabase.table("clases").select("id, nombre_clase, horario, duracion_minutos, capacidad_max, estado, sucursal_id, room_id, sucursales(nombre)")\
    .eq("id", b.clase_id).limit(1).execute().data
  if not clase or (clase[0].get("estado") or "Activa") != "Activa":
    raise HTTPException(status_code=404, detail="Esa clase ya no está disponible. Elige otro horario.")
  clase = clase[0]
  if _dt(clase["horario"]) - datetime.now(timezone.utc) < timedelta(minutes=MIN_ANTES_MUESTRA):
    raise HTTPException(status_code=400, detail=f"La clase muestra se reserva con al menos {MIN_ANTES_MUESTRA} minutos de anticipación. Elige otro horario.")

  # ¿Ya existe? (por correo o por celular)
  por_email = supabase.table("clientes").select("id, nombre_completo, email, telefono").ilike("email", email).execute().data or []
  candidatos = supabase.table("clientes").select("id, nombre_completo, email, telefono").ilike("telefono", f"%{cel[-8:]}%").execute().data or []
  por_cel = [c for c in candidatos if _cel(c.get("telefono")) == cel]
  ids = list({c["id"] for c in por_email + por_cel})

  # Ya es cliente con plan: que entre con su cuenta y reserve normal
  if ids and supabase.table("membresias").select("id").in_("cliente_id", ids).in_("estatus", ["Activa", "Pausada", "En fila"]).limit(1).execute().data:
    raise HTTPException(status_code=409, detail={
      "codigo": "es_cliente",
      "mensaje": "Ya eres cliente Navy. Entra con tu correo para reservar con tu plan.",
    })

  # Una clase muestra por persona
  anterior = _muestra_anterior(ids)
  if anterior:
    cuando = _cuando(anterior["horario"]) if anterior.get("horario") else None
    raise HTTPException(status_code=409, detail={
      "codigo": "ya_tuvo_muestra",
      "mensaje": "Ya tomaste tu clase muestra" + (f" el {cuando}" if cuando else "")
                 + (f" en {anterior['clase']}" if anterior.get("clase") and anterior["clase"] != "Clase muestra" else "")
                 + (f", {anterior['sucursal']}" if anterior.get("sucursal") else "") + ".",
      "clase": anterior.get("clase"), "horario": anterior.get("horario"), "sucursal": anterior.get("sucursal"),
    })

  # Lugar: hay cupo (sin contar lista de espera) y, si la clase tiene mapa, el primer lugar libre
  activas = supabase.table("reservas").select("id, lista_espera").eq("clase_id", clase["id"]).neq("estatus", "Cancelada").execute().data or []
  if (clase.get("capacidad_max") or 0) - len([r for r in activas if not r.get("lista_espera")]) < 1:
    raise HTTPException(status_code=409, detail="Esa clase ya está llena. Elige otro horario.")
  spot_id, spot_num = _lugar(clase, b.spot_id)

  # Cliente: el que ya existe (sin plan) o uno nuevo
  if por_email:
    cliente_id = por_email[0]["id"]
    if not _cel(por_email[0].get("telefono")):
      supabase.table("clientes").update({"telefono": cel}).eq("id", cliente_id).execute()
  elif por_cel:
    cliente_id = por_cel[0]["id"]
  else:
    nuevo = supabase.table("clientes").insert({
      "nombre_completo": nombre, "email": email, "telefono": cel,
      "origen": ORIGEN, "sucursal_id": clase["sucursal_id"],
    }).execute().data
    cliente_id = nuevo[0]["id"]

  reserva = supabase.table("reservas").insert({
    "clase_id": clase["id"], "cliente_id": cliente_id, "estatus": "Confirmada", "origen": ORIGEN,
    "es_clase_muestra": True, "spot_id": spot_id,
  }).execute().data[0]

  sucursal = (clase.get("sucursales") or {}).get("nombre") or "Navy Training Center"
  try:
    supabase.table("actividad_log").insert({
      "tipo": "clase_muestra_web", "tabla": "reservas", "accion": "INSERT", "sucursal_id": clase["sucursal_id"],
      "descripcion": f"{nombre} reservó su clase muestra desde la web: {(clase.get('nombre_clase') or '').strip()}, {_cuando(clase['horario'])}",
      "metadata": {"reserva_id": reserva["id"], "clase_id": clase["id"], "cliente_id": cliente_id, "email": email, "telefono": cel},
    }).execute()
  except Exception as e:
    print("actividad_log clase muestra:", e)

  return {"reserva_id": reserva["id"], "cliente_id": cliente_id, "clase": clase, "sucursal": sucursal,
          "spot": spot_num, "nombre": nombre, "email": email}


@router.post("/clase-muestra")
async def clase_muestra(body: MuestraIn, request: Request):
  _limite(request)
  r = await run_in_threadpool(_reservar_muestra, body)
  try:
    await sincronizar_cupos(r["clase"]["id"])        # Wellhub y TotalPass ven un lugar menos
  except Exception as e:
    print("sync cupos clase muestra:", e)
  try:
    await enviar_correo_reserva(email=r["email"], nombre=r["nombre"], reserva_id=r["reserva_id"],
                                clase=r["clase"], sucursal=r["sucursal"], spot_numero=r["spot"])
  except Exception as e:
    print("correo clase muestra:", e)
  c = r["clase"]
  return {"ok": True, "reserva_id": r["reserva_id"], "clase": (c.get("nombre_clase") or "").strip(),
          "horario": c["horario"], "cuando": _cuando(c["horario"]), "sucursal": r["sucursal"], "lugar": r["spot"]}


# ── Acceso de clientes Navy: código por correo (la misma cuenta que la app) ──
# Se llama directo al servicio de Auth de Supabase y NO con el cliente compartido del backend: iniciar sesión con
# ese cliente cambiaría su llave por la del usuario y todas las demás consultas del backend dejarían de funcionar.
AUTH_URL = f"{(os.getenv('SUPABASE_URL') or os.getenv('NEXT_PUBLIC_SUPABASE_URL') or '').rstrip('/')}/auth/v1"
AUTH_KEY = os.getenv("SUPABASE_ANON_KEY") or os.getenv("SUPABASE_SERVICE_ROLE_KEY") or os.getenv("SUPABASE_KEY") or ""


class CodigoIn(BaseModel):
  email: str
  nuevo: bool = False          # Membresías: alguien sin cuenta que va a comprar (su cuenta se crea al verificar el código)


class Registro(BaseModel):
  nombre: str
  apellidos: str
  telefono: str


class VerificarIn(BaseModel):
  email: str
  codigo: str
  registro: Registro | None = None


@router.post("/acceso/codigo")
async def acceso_codigo(body: CodigoIn, request: Request):
  _limite(request, maximo=8)
  email = (body.email or "").strip().lower()
  if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
    _error(400, "correo", "Revisa tu correo.")
  existe = await run_in_threadpool(lambda: supabase.table("clientes").select("id").ilike("email", email).limit(1).execute().data)
  if not existe and not body.nuevo:
    _error(404, "sin_cuenta", "No encontramos una cuenta Navy con ese correo. Si es tu primera vez, reserva tu clase muestra gratis.")
  async with httpx.AsyncClient(timeout=15.0) as c:
    r = await c.post(f"{AUTH_URL}/otp", headers={"apikey": AUTH_KEY}, json={"email": email, "create_user": True})
  if r.status_code == 429:
    _error(429, "espera", "Ya te mandamos un código hace un momento. Espera un minuto y vuelve a intentar.")
  if r.status_code >= 300:
    print("OTP web:", r.status_code, r.text[:200])
    _error(502, "error", "No pudimos mandarte el código. Intenta de nuevo en un momento.")
  return {"ok": True}


@router.post("/acceso/verificar")
async def acceso_verificar(body: VerificarIn, request: Request):
  _limite(request, maximo=12)
  email = (body.email or "").strip().lower()
  codigo = re.sub(r"\D", "", body.codigo or "")
  async with httpx.AsyncClient(timeout=15.0) as c:
    r = await c.post(f"{AUTH_URL}/verify", headers={"apikey": AUTH_KEY}, json={"type": "email", "email": email, "token": codigo})
  if r.status_code >= 300:
    _error(400, "codigo", "El código no es correcto o ya expiró. Revisa tu correo o pide uno nuevo.")
  d = r.json()
  if body.registro:
    await run_in_threadpool(_crear_cuenta, email, body.registro, (d.get("user") or {}).get("id"))
  return {"token": d.get("access_token"), "expira_en": d.get("expires_in"), "email": email}


def _crear_cuenta(email: str, reg: Registro, uid: str | None):
  """Cuenta nueva desde Membresías: el mismo correo con el que entra a la app (no hay contraseñas).
  La sucursal se pone al comprar (stripe_service la toma de la compra si el cliente no tiene)."""
  if supabase.table("clientes").select("id").ilike("email", email).limit(1).execute().data:
    return                                              # ya existía (p. ej. lo dieron de alta en recepción mientras tanto)
  nombre = re.sub(r"\s+", " ", f"{reg.nombre} {reg.apellidos}").strip()[:120]
  cel = _cel(reg.telefono)
  if not nombre or len(cel) != 10:
    _error(400, "datos", "Revisa tu nombre y tu celular (10 dígitos).")
  supabase.table("clientes").insert({
    "nombre_completo": nombre, "email": email, "telefono": cel, "origen": ORIGEN,
    "supabase_user_id": uid, "acepto_terminos": True, "acepto_privacidad": True,
  }).execute()


# ── Clientes Navy (con sesión) ────────────────────────────────────────────────
def _error(status: int, codigo: str, mensaje: str):
  raise HTTPException(status_code=status, detail={"codigo": codigo, "mensaje": mensaje})


def _cliente_de(request: Request) -> dict:
  email = email_de_sesion(request)
  c = supabase.table("clientes").select("id, nombre_completo, email, sucursal_id").ilike("email", email).limit(1).execute().data
  if not c:
    _error(404, "sin_cuenta", "No encontramos una cuenta Navy con ese correo. Si es tu primera vez, reserva tu clase muestra gratis.")
  return c[0]


def _hoy() -> str:
  return datetime.now(CDMX).date().isoformat()


def _estatus(m: dict) -> str:
  return str(m.get("estatus") or "").strip().lower()


def _vigente(m: dict) -> bool:
  """Activa, que ya empezó (o espera su 1ª reserva) y que no ha terminado — igual que la app."""
  hoy = _hoy()
  return _estatus(m) == "activa" and (bool(m.get("activacion_pendiente")) or (
    (m.get("fecha_inicio") or "") <= hoy and (not m.get("fecha_fin") or m["fecha_fin"] >= hoy)))


def _membresias(cliente_id: str) -> list[dict]:
  return supabase.table("membresias").select("*, paquetes(id, nombre, clases_incluidas)")\
    .eq("cliente_id", cliente_id).neq("estatus", "Cancelada").execute().data or []


def _elegir(lista: list[dict]) -> dict | None:
  """La membresía que cuenta: vigente (la que ya corre y vence más tarde) · en pausa · la última que terminó."""
  hoy = _hoy()
  vig = sorted([m for m in lista if _vigente(m)], key=lambda m: m.get("fecha_fin") or "", reverse=True)   # la que vence más tarde
  vig.sort(key=lambda m: 0 if (m.get("fecha_inicio") or "") <= hoy else 1)                               # primero la que ya corre
  if vig:
    return vig[0]
  pausada = next((m for m in lista if _estatus(m).startswith("pausad")), None)
  if pausada:
    return pausada
  return sorted(lista, key=lambda m: m.get("fecha_fin") or "", reverse=True)[0] if lista else None


def _usadas(cliente_id: str, membresia_id: str) -> int:
  """Reservas que cuentan contra el paquete (cancelar tarde también cuenta)."""
  return supabase.table("reservas").select("id", count="exact").eq("cliente_id", cliente_id).eq("membresia_id", membresia_id)\
    .or_('estatus.not.in.("Cancelada","Cancelado"),clase_consumida.eq.true').execute().count or 0


def _plan_para(cliente_id: str, clase: dict) -> dict:
  """Mismas reglas que validarAcceso() de la app. Regresa la membresía con la que se reserva."""
  lista = _membresias(cliente_id)
  memb = _elegir(lista)
  fila = sorted([m for m in lista if _estatus(m) == "en fila"], key=lambda m: m.get("created_at") or "")
  if not memb and not fila:
    _error(403, "sin_plan", "No tienes un plan activo. Compra tu membresía o, si es tu primera vez, toma tu clase muestra gratis.")
  if memb and _estatus(memb).startswith("pausad"):
    _error(403, "membresia_pausada", "Tu membresía está en pausa, así que por ahora no puedes reservar. Reanúdala desde la app o en recepción y vuelve a intentarlo.")
  if (not memb or not _vigente(memb)) and not fila:
    _error(403, "plan_vencido", "Tu plan ya venció. Renuévalo desde la app o en recepción para reservar.")

  vigentes = sorted([m for m in lista if _vigente(m)], key=lambda m: m.get("fecha_fin") or "9999", reverse=True) + fila
  ids = list({m["paquetes"]["id"] for m in vigentes if (m.get("paquetes") or {}).get("id")})
  rms = supabase.table("paquete_rooms").select("paquete_id, room_id").in_("paquete_id", ids).execute().data or [] if ids else []
  sps = supabase.table("paquete_accesos_sucursales").select("paquete_id, sucursal_id").in_("paquete_id", ids).execute().data or [] if ids else []

  def permite(pid: str) -> bool:
    sucs = [x["sucursal_id"] for x in sps if x["paquete_id"] == pid]
    rooms = [x["room_id"] for x in rms if x["paquete_id"] == pid]
    if sucs and clase.get("sucursal_id") and clase["sucursal_id"] not in sucs:
      return False
    if clase.get("sucursal_id") in sucs:
      return True                                   # acceso a toda la sucursal
    return not rooms or not clase.get("room_id") or clase["room_id"] in rooms

  con_acceso = [m for m in vigentes if (m.get("paquetes") or {}).get("id") and permite(m["paquetes"]["id"])]
  if not con_acceso:
    _error(403, "room_no_permitido", "Tu plan no incluye esta clase o esta sucursal. Elige otra clase o cambia tu plan.")
  for m in con_acceso:
    limite = m.get("clases_restantes") if m.get("clases_restantes") is not None else (m.get("paquetes") or {}).get("clases_incluidas")
    if limite is None or int(limite) - _usadas(cliente_id, m["id"]) > 0:
      return m
  _error(403, "sin_clases", "Ya usaste todas las clases de tu paquete. Compra otro para seguir reservando.")


def _mi_cuenta(request: Request) -> dict:
  cli = _cliente_de(request)
  memb = _elegir(_membresias(cli["id"]))
  reservadas = supabase.table("reservas").select("clase_id, clases!inner(horario)").eq("cliente_id", cli["id"])\
    .neq("estatus", "Cancelada").gte("clases.horario", datetime.now(timezone.utc).isoformat()).execute().data or []
  return {
    "nombre": (cli.get("nombre_completo") or "").strip(),
    "plan": ((memb or {}).get("paquetes") or {}).get("nombre") if memb and (_vigente(memb) or _estatus(memb).startswith("pausad")) else None,
    "pausada": bool(memb and _estatus(memb).startswith("pausad")),
    "reservadas": [r["clase_id"] for r in reservadas],
  }


@router.get("/mi-cuenta")
async def mi_cuenta(request: Request):
  return await run_in_threadpool(_mi_cuenta, request)


class ReservarIn(BaseModel):
  clase_id: str
  spot_id: str | None = None


def _reservar(request: Request, b: ReservarIn) -> dict:
  cli = _cliente_de(request)
  clase = supabase.table("clases").select("id, nombre_clase, horario, duracion_minutos, capacidad_max, estado, sucursal_id, room_id, sucursales(nombre)")\
    .eq("id", b.clase_id).limit(1).execute().data
  if not clase or (clase[0].get("estado") or "Activa") != "Activa":
    _error(404, "no_disponible", "Esa clase ya no está disponible. Elige otro horario.")
  clase = clase[0]
  ini = _dt(clase["horario"])
  if ini + timedelta(minutes=clase.get("duracion_minutos") or 60) < datetime.now(timezone.utc):
    _error(400, "ya_paso", "Esa clase ya terminó. Elige otro horario.")

  if supabase.table("reservas").select("id").eq("cliente_id", cli["id"]).eq("clase_id", clase["id"]).neq("estatus", "Cancelada").limit(1).execute().data:
    _error(409, "ya_reservada", "Ya tienes reservada esta clase. Te mandamos tu confirmación por correo.")

  # No-show pendiente: igual que en la app, primero se paga (el popup ofrece pagarlo ahí mismo)
  pen = supabase.table("penalizaciones_noshow").select("id, monto").eq("cliente_id", cli["id"]).eq("estatus", "Pendiente")\
    .limit(1).execute().data
  if pen:
    raise HTTPException(status_code=402, detail={
      "codigo": "penalizacion_pendiente", "penalizacion_id": pen[0]["id"], "monto": float(pen[0]["monto"] or 0),
      "mensaje": f"Tienes una penalización por no asistir a una clase de ${float(pen[0]['monto'] or 0):,.0f}. Págala para volver a reservar.",
    })

  memb = _plan_para(cli["id"], clase)

  # ¿Se empalma con otra clase que ya reservó?
  fin = ini + timedelta(minutes=clase.get("duracion_minutos") or 60)
  mias = supabase.table("reservas").select("clase_id, clases(nombre_clase, horario, duracion_minutos)").eq("cliente_id", cli["id"])\
    .not_.in_("estatus", ["Cancelada", "Cancelado"]).neq("clase_id", clase["id"]).execute().data or []
  for r in mias:
    c = r.get("clases") or {}
    if not c.get("horario"):
      continue
    ci = _dt(c["horario"]); cf = ci + timedelta(minutes=c.get("duracion_minutos") or 60)
    if ci < fin and cf > ini:
      _error(409, "empalme", f"Ya tienes {(c.get('nombre_clase') or '').strip()} a la misma hora ({_cuando(c['horario'])}). Cancela esa reserva en la app si prefieres esta.")

  activas = supabase.table("reservas").select("id, lista_espera").eq("clase_id", clase["id"]).neq("estatus", "Cancelada").execute().data or []
  if (clase.get("capacidad_max") or 0) - len([r for r in activas if not r.get("lista_espera")]) < 1:
    _error(409, "clase_llena", "Esa clase ya está llena. Puedes entrar a la lista de espera desde la app o elegir otro horario.")

  # Lugar automático (el primero libre) y la reserva; si alguien gana el lugar en ese instante, se intenta con otro
  reserva = None
  for _ in range(3):
    spot_id, spot_num = _lugar(clase, b.spot_id)
    try:
      reserva = supabase.table("reservas").insert({
        "cliente_id": cli["id"], "clase_id": clase["id"], "room_id": clase.get("room_id"), "spot_id": spot_id,
        "estatus": "Confirmada", "origen": ORIGEN, "membresia_id": memb["id"],
      }).execute().data[0]
      break
    except Exception as e:
      msg = str(e)
      if "SPOT_OCUPADO" in msg:
        if b.spot_id:
          _error(409, "spot_ocupado", "Alguien acaba de ganar ese lugar. Elige otro en el mapa.")
        continue
      if "CLASE_LLENA" in msg:
        _error(409, "clase_llena", "Esa clase se acaba de llenar. Elige otro horario.")
      if "SIN_CLASES" in msg:
        _error(403, "sin_clases", "Ya usaste todas las clases de tu paquete. Compra otro para seguir reservando.")
      if "EMPALME" in msg:
        _error(409, "empalme", "Ya tienes otra clase reservada a esa misma hora.")
      print("Reserva web:", msg)
      _error(500, "error", "No se pudo reservar. Intenta de nuevo o escríbenos por WhatsApp.")
  if not reserva:
    _error(409, "clase_llena", "Esa clase se acaba de llenar. Elige otro horario.")

  # Paquete por clases que se acaba de terminar: igual que la app, se marca vencido y se actualiza la ficha
  limite = memb.get("clases_restantes") if memb.get("clases_restantes") is not None else (memb.get("paquetes") or {}).get("clases_incluidas")
  if limite is not None and _usadas(cli["id"], memb["id"]) >= int(limite):
    supabase.table("membresias").update({"estatus": "Vencida"}).eq("id", memb["id"]).execute()
    try:
      from services.estado_clientes import sincronizar_cliente
      sincronizar_cliente(cli["id"])
    except Exception as e:
      print("sincronizar cliente (web):", e)

  return {"reserva_id": reserva["id"], "cliente_id": cli["id"], "clase": clase, "spot": spot_num,
          "sucursal": (clase.get("sucursales") or {}).get("nombre") or "Navy Training Center"}


async def _despues_de_reservar(clase_id: str, reserva_id: str, cliente_id: str):
  """Cupos en Wellhub/TotalPass y la confirmación (push + correo con QR), sin hacer esperar a la persona."""
  try:
    await sincronizar_cupos(clase_id)
  except Exception as e:
    print("sync cupos web:", e)
  try:
    await confirmar_notificacion_reserva({"reserva_id": reserva_id, "cliente_id": cliente_id, "clase_id": clase_id})
  except Exception as e:
    print("confirmación web:", e)


@router.post("/reservar")
async def reservar(body: ReservarIn, request: Request, tareas: BackgroundTasks):
  r = await run_in_threadpool(_reservar, request, body)
  tareas.add_task(_despues_de_reservar, r["clase"]["id"], r["reserva_id"], r["cliente_id"])
  c = r["clase"]
  return {"ok": True, "reserva_id": r["reserva_id"], "clase": (c.get("nombre_clase") or "").strip(),
          "horario": c["horario"], "cuando": _cuando(c["horario"]), "sucursal": r["sucursal"], "lugar": r["spot"]}