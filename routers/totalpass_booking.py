from fastapi               import APIRouter, Request, HTTPException
from services.supabase     import supabase
from routers.sincronizacion import sincronizar_cupos
from datetime              import datetime, timedelta, timezone
import asyncio
import httpx
import os

router = APIRouter()

PARTNER_API_KEY  = os.getenv("TOTALPASS_PARTNER_API_KEY")
BOOKING_BASE_URL = "https://booking-api.totalpass.com"


def get_place_api_key(sucursal_id: str) -> str:
  res = supabase.table("sucursales").select("totalpass_place_api_key").eq("id", sucursal_id).single().execute()
  if not res.data or not res.data.get("totalpass_place_api_key"):
    raise HTTPException(status_code=404, detail=f"No hay TotalPass place_api_key para sucursal {sucursal_id}")
  return res.data["totalpass_place_api_key"]


async def get_booking_token(place_api_key: str, intentos: int = 3, espera: float = 15.0) -> str:
  """Token de TotalPass con reintentos: una falla momentánea ya no deja la reserva a medias."""
  ultimo = None
  for i in range(intentos):
    try:
      async with httpx.AsyncClient(timeout=espera) as client:
        res = await client.post(
          f"{BOOKING_BASE_URL}/partner/auth",
          json={
            "partner_api_key": PARTNER_API_KEY,
            "place_api_key":   place_api_key,
          }
        )
      print("TotalPass auth status:", res.status_code)
      if res.status_code < 300:
        return res.json()["token"]
      ultimo = f"{res.status_code} {res.text[:120]}"
      if res.status_code in (400, 401, 403):
        break                                     # credenciales malas: reintentar no sirve
    except Exception as e:
      ultimo = str(e)
    await asyncio.sleep(1.5 * (i + 1))
  raise RuntimeError(f"Auth TotalPass falló: {ultimo}")


async def confirmar_slot(slot_id: str, token: str, state: str, reason: str = "reason_not_provided",
                         intentos: int = 3) -> bool:
  """Confirma o rechaza el lugar en TotalPass. Regresa True si TotalPass lo aceptó."""
  for i in range(intentos):
    try:
      async with httpx.AsyncClient(timeout=15.0) as client:
        res = await client.put(
          f"{BOOKING_BASE_URL}/partner/slot/confirmSlot/{slot_id}",
          headers={ "Authorization": f"Bearer {token}" },
          json={ "state": state, "reason": reason }
        )
      print(f"confirmar_slot ({state}): {res.status_code} {res.text[:100]}")
      if res.status_code < 300:
        return True
      # Sucursal con confirmación automática en TotalPass: el lugar ya está confirmado de su lado.
      # Para "confirmed" eso es éxito; para "denied" no (la persona conserva su lugar → se registra sobrecupo).
      if "doesn't allow slot confirmation" in (res.text or "").lower():
        return state == "confirmed"
      if 400 <= res.status_code < 500 and res.status_code != 429:
        return False                              # TotalPass lo rechazó (ya confirmado, vencido…): no reintentar
    except Exception as e:
      print(f"confirmar_slot error: {e}")
    await asyncio.sleep(1.5 * (i + 1))
  return False


VENTANA_CANCELACION_MIN = int(os.getenv("CANCELACION_MIN", "720"))   # 12 h: cancelar después = cancelación tardía (alerta)


async def _cancelar_booking_totalpass(slot_id: str, body: dict, por_usuario: bool = False, estado: str = ""):
  """El usuario canceló en TotalPass: liberar su lugar en Navy."""
  bk = supabase.table("totalpass_bookings")\
    .select("id, clase_id, cliente_id, reserva_id, estatus, email, occurrence_uuid, principal")\
    .eq("slot_id", slot_id).limit(1).execute()
  if not bk.data:
    print(f"Cancelación TotalPass de slot desconocido {slot_id}")
    return {"received": True, "cancelado": False}
  b = bk.data[0]

  # Si cancelaron con el ID del aviso "alias", se busca la reserva principal
  if b.get("principal") is False and b.get("email"):
    pr = supabase.table("totalpass_bookings")\
      .select("id, clase_id, cliente_id, reserva_id, estatus, email, occurrence_uuid, principal")\
      .eq("occurrence_uuid", b["occurrence_uuid"]).ilike("email", b["email"])\
      .eq("principal", True).neq("estatus", "Cancelado").limit(1).execute()
    if pr.data:
      b = pr.data[0]

  if b.get("estatus") == "Cancelado":
    return {"received": True, "duplicado": True}

  # Marcar como cancelados la principal y sus alias
  supabase.table("totalpass_bookings").update({"estatus": "Cancelado"}).eq("id", b["id"]).execute()
  if b.get("email"):
    supabase.table("totalpass_bookings").update({"estatus": "Cancelado"})\
      .eq("occurrence_uuid", b["occurrence_uuid"]).ilike("email", b["email"]).eq("principal", False).execute()
  # Guardar qué mandó TotalPass (cancelled / expired / rejected…) para poder rastrear por qué se canceló
  try:
    supabase.table("totalpass_bookings").update({"error": f"TotalPass avisó: {estado or 'cancelación'}"})\
      .eq("id", b["id"]).execute()
  except Exception:
    pass

  cl = []
  if b.get("clase_id"):
    cl = supabase.table("clases").select("horario, estado").eq("id", b["clase_id"]).limit(1).execute().data or []
  faltan = None
  if cl and cl[0].get("horario"):
    faltan = datetime.fromisoformat(cl[0]["horario"].replace("Z", "+00:00")) - datetime.now(timezone.utc)

  # La clase ya empezó o ya pasó: TotalPass solo está cerrando el lugar ("expired" etc.).
  # No se toca la reserva: así no se borra un "Asistió" ni se libera un lugar que ya no sirve.
  if faltan is not None and faltan <= timedelta(0):
    print(f"TotalPass {estado} del slot {slot_id} después de iniciar la clase — la reserva no se toca")
    return {"received": True, "cancelado": False, "clase_ya_empezo": True}

  # Cancelación tardía (menos de 12 h): el lugar se libera igual y la lista de espera corre igual, pero la reserva
  # queda marcada como consumida y el CRM la muestra como No Show. Solo si canceló el usuario y la clase sigue activa.
  cambios = {"estatus": "Cancelada"}
  if por_usuario and cl and (cl[0].get("estado") or "Activa") == "Activa" and faltan is not None:
    if timedelta(0) < faltan < timedelta(minutes=VENTANA_CANCELACION_MIN):
      cambios["clase_consumida"] = True

  # Nunca pisar una reserva que ya tiene asistencia o falta registrada
  NO_TOCAR = ["Asistió", "No Show"]
  if b.get("reserva_id"):
    supabase.table("reservas").update(cambios).eq("id", b["reserva_id"])\
      .not_.in_("estatus", NO_TOCAR).execute()
  else:
    # Bookings viejos sin reserva_id: la reserva TotalPass activa de ese cliente en esa clase
    q = supabase.table("reservas").select("id").eq("clase_id", b["clase_id"])\
      .eq("origen", "TotalPass").neq("estatus", "Cancelada").not_.in_("estatus", NO_TOCAR)
    q = q.eq("cliente_id", b["cliente_id"]) if b.get("cliente_id") else q.is_("cliente_id", "null")
    r = q.limit(1).execute()
    if r.data:
      supabase.table("reservas").update(cambios).eq("id", r.data[0]["id"]).execute()

  await sincronizar_cupos(b["clase_id"])

  # La alerta de cancelación (a tiempo / tardía) la crea la base de datos al cancelar la reserva

  print(f"🔓 TotalPass cancelado: slot {slot_id} → lugar liberado")
  return {"received": True, "cancelado": True}


def _buscar_clase_por_hora(slot: dict, event: dict, place: dict) -> dict | None:
  """Plan B cuando el occurrence_uuid no coincide con ninguna clase del CRM.
  slot.date viene en hora de CDMX aunque diga 'Z' (ej. 09:10Z = clase de las 9:10), así que se suman 6 h.
  Solo se usa si hay UNA clase activa con esa hora y ese nombre (o una sola en la sucursal del aviso)."""
  try:
    fecha  = slot.get("date")
    titulo = (event.get("title") or "").strip()
    if not fecha or not titulo:
      return None
    local  = datetime.fromisoformat(fecha.replace("Z", "+00:00")).replace(tzinfo=None)
    utc    = (local + timedelta(hours=6)).replace(tzinfo=timezone.utc)
    cand = supabase.table("clases")\
      .select("id, capacidad_max, sucursal_id, totalpass_occurrence_uuid, sucursales(nombre)")\
      .gte("horario", (utc - timedelta(minutes=1)).isoformat())\
      .lte("horario", (utc + timedelta(minutes=1)).isoformat())\
      .ilike("nombre_clase", titulo).neq("estado", "Cancelada").execute().data or []

    # Varias sucursales con la misma clase a la misma hora: quedarse con la del lugar del aviso
    if len(cand) > 1:
      lugar = (place.get("name") or "").lower()
      tipo  = "studio" if "studio" in lugar else ("gym" if "gym" in lugar else None)
      def _coincide(c):
        suc = ((c.get("sucursales") or {}).get("nombre") or "").lower()
        base = suc.replace("studio", "").replace("gym", "").strip()
        return bool(base) and base in lugar and (tipo is None or tipo in suc)
      cand = [c for c in cand if _coincide(c)]

    if len(cand) != 1:
      print(f"Plan B TotalPass: {len(cand)} clases candidatas para '{titulo}' {fecha} — no se liga sola")
      return None

    c = cand[0]
    # Si la clase no tenía ID de TotalPass, se le guarda este para que los siguientes avisos entren directo
    if not c.get("totalpass_occurrence_uuid") and event.get("id"):
      supabase.table("clases").update({"totalpass_occurrence_uuid": str(event["id"])}).eq("id", c["id"]).execute()
    print(f"🔗 Reserva TotalPass ligada por hora+nombre: '{titulo}' {fecha} → clase {c['id']} "
          f"(ID TotalPass del aviso {event.get('id')}, ID en CRM {c.get('totalpass_occurrence_uuid')})")
    return {"id": c["id"], "capacidad_max": c.get("capacidad_max"), "sucursal_id": c.get("sucursal_id")}
  except Exception as e:
    print("Plan B TotalPass falló:", e)
    return None


@router.post("/booking/webhook")
async def totalpass_booking_webhook(request: Request):
  body = await request.json()
  print("TotalPass Booking webhook:", body)

  try:
    user  = body.get("user", {}) or {}
    event = body.get("event", {}) or {}
    slot  = body.get("slot", {}) or {}

    slot_id         = slot.get("id")
    email           = (user.get("email") or "").strip().lower() or None
    nombre          = user.get("name") or ""
    occurrence_uuid = event.get("id")
    estado          = str(slot.get("status") or "").lower()

    if not slot_id:
      return { "received": True, "error": "slot_id faltante" }

    # ── Cancelación, expiración o rechazo: el lugar se libera ──
    # (antes solo se reconocía "cancel"; las "expired"/"rejected" se quedaban ocupando lugar)
    if any(x in estado for x in ("cancel", "expired", "reject", "denied", "refused")):
      return await _cancelar_booking_totalpass(slot_id, body, por_usuario=("cancel" in estado), estado=estado)

    clase_res = supabase.table("clases").select("id, capacidad_max, sucursal_id")\
      .eq("totalpass_occurrence_uuid", str(occurrence_uuid)).limit(1).execute()
    clase = clase_res.data[0] if clase_res.data else None

    # No está ligada por ID: buscarla por hora + nombre (TotalPass manda ambos en el aviso)
    if not clase:
      clase = _buscar_clase_por_hora(slot, event, body.get("place") or {})

    if not clase:
      print(f"⚠️ Clase no encontrada para occurrence_uuid: {occurrence_uuid} ({email})")
      # Se guarda el aviso para que no se pierda sin dejar rastro (recepción lo ve en totalpass_bookings).
      # No se reintenta: el reintento solo toma 'Procesando'/'Pendiente' y esta fila no tiene clase.
      try:
        supabase.table("totalpass_bookings").insert({
          "slot_id":         slot_id,
          "email":           email,
          "nombre":          nombre,
          "occurrence_uuid": str(occurrence_uuid),
          "estatus":         "Sin clase",
          "principal":       True,
          "error":           "Clase no encontrada en Navy para este horario de TotalPass",
          "metadata":        body,
        }).execute()
      except Exception as e:
        print(f"No se pudo guardar el aviso sin clase {slot_id}: {e}")
      # Y se avisa a recepción con el nombre de la persona para que la agregue a mano
      try:
        ya = supabase.table("alertas").select("id").eq("tipo", "totalpass_sin_clase")\
          .eq("metadata->>occurrence_uuid", str(occurrence_uuid)).eq("metadata->>email", email or "")\
          .limit(1).execute().data
        if not ya:
          supabase.table("alertas").insert({
            "tipo":        "totalpass_sin_clase",
            "categoria":   "plataformas",
            "titulo":      f"Reserva de TotalPass que no se pudo acomodar — {nombre or email or 'Usuario'}",
            "descripcion": (f"{nombre or 'Una persona'} ({email or 'sin correo'}) reservó en TotalPass "
                            f"'{event.get('title') or 'una clase'}' ({slot.get('date') or 'sin hora'}), pero no está "
                            f"ligada a ninguna clase del CRM. Búscala por su nombre y agrégala a la clase a mano "
                            f"(no uses los clientes genéricos 'Totalpass …')."),
            "metadata":    {"canal": "TotalPass", "slot_id": slot_id, "email": email or "",
                            "nombre": nombre, "occurrence_uuid": str(occurrence_uuid), "event": event},
          }).execute()
      except Exception as e:
        print("Error creando alerta de reserva TotalPass sin clase:", e)
      return { "received": True, "error": "Clase no encontrada" }

    # Apartar el slot: si el mismo aviso llega dos veces al mismo tiempo, el segundo choca
    # con el índice único y se descarta (antes podía rechazar la reserva que el primero confirmó)
    # TotalPass manda DOS avisos por reserva ("active" y "confirmed") con IDs distintos.
    # El primero que llega es la reserva principal; el otro se guarda como alias y no se procesa.
    try:
      supabase.table("totalpass_bookings").insert({
        "slot_id":         slot_id,
        "email":           email,
        "nombre":          nombre,
        "occurrence_uuid": str(occurrence_uuid),
        "clase_id":        clase["id"],
        "sucursal_id":     clase.get("sucursal_id"),
        "estatus":         "Procesando",
        "principal":       True,
        "metadata":        body,
      }).execute()
    except Exception:
      try:
        supabase.table("totalpass_bookings").insert({
          "slot_id":         slot_id,
          "email":           email,
          "nombre":          nombre,
          "occurrence_uuid": str(occurrence_uuid),
          "clase_id":        clase["id"],
          "sucursal_id":     clase.get("sucursal_id"),
          "estatus":         "Alias",
          "principal":       False,
          "metadata":        body,
        }).execute()
      except Exception:
        pass  # el mismo slot_id llegó dos veces
      print(f"Aviso TotalPass {slot_id} ({estado}) es de una reserva ya registrada — se guarda como alias")
      return { "received": True, "duplicado": True }

    return await _procesar_reserva(slot_id, clase, email, nombre)

  except Exception as e:
    print("Error TotalPass Booking webhook:", str(e))
    return { "received": True, "error": str(e) }


def _anotar_error(slot_id: str, motivo: str | None):
  """Guarda en el aviso el último motivo por el que quedó a medias (o lo limpia con None).
  Nunca rompe el flujo: si la columna `error` aún no existe en la base, solo se ignora."""
  try:
    supabase.table("totalpass_bookings").update({"error": motivo[:500] if motivo else None}).eq("slot_id", slot_id).execute()
  except Exception as e:
    print(f"No se pudo guardar el motivo del error de {slot_id}: {e}")


async def _procesar_reserva(slot_id: str, clase: dict, email: str | None, nombre: str) -> dict:
  """Crea (o reutiliza) la reserva en Navy y confirma el lugar con TotalPass.
  Es segura de repetir: el proceso de reintentos la vuelve a llamar con los avisos que quedaron a medias.
  Orden: primero la reserva en el CRM, luego la confirmación con TotalPass. Si TotalPass falla,
  la reserva ya existe y el aviso queda 'Pendiente' para reintentar la confirmación."""
  # Buscar / crear cliente (sin importar mayúsculas)
  cliente_id = None
  if email:
    cliente_res = supabase.table("clientes").select("id").ilike("email", email).limit(1).execute()
    cliente_id  = cliente_res.data[0]["id"] if cliente_res.data else None

  if not cliente_id and email:
    try:
      nombre_completo = nombre.strip() if (nombre or "").strip() else email.split("@")[0]
      nuevo = supabase.table("clientes").insert({
        "nombre_completo": nombre_completo,
        "email":           email,
        "estatus":         "Activo",
        "plan":            "TotalPass",
        "origen":          "TotalPass",
        "sucursal_id":     clase.get("sucursal_id"),
      }).execute()
      cliente_id = nuevo.data[0]["id"] if nuevo.data else None
      print(f"Cliente TotalPass creado: {email}")
    except Exception as e:
      print(f"Error creando cliente TotalPass: {e}")

  # Si ya tiene una reserva activa en esta clase, se reutiliza (también al reintentar)
  reserva_id = None
  if cliente_id:
    ex = supabase.table("reservas").select("id")\
      .eq("cliente_id", cliente_id).eq("clase_id", clase["id"])\
      .neq("estatus", "Cancelada").limit(1).execute()
    reserva_id = ex.data[0]["id"] if ex.data else None

  supabase.table("totalpass_bookings").update({
    "cliente_id": cliente_id,
    "estatus":    "Pendiente",
    "reserva_id": reserva_id,
  }).eq("slot_id", slot_id).execute()

  activas_res = supabase.table("reservas").select("id", count="exact")\
    .eq("clase_id", clase["id"]).neq("estatus", "Cancelada").execute()
  activas  = activas_res.count or 0
  hay_cupo = bool(reserva_id) or activas < (clase.get("capacidad_max") or 999)

  # 1. Primero la reserva en el CRM (aunque TotalPass falle después, ya queda registrada)
  if hay_cupo and not reserva_id:
    try:
      ins = supabase.table("reservas").insert({
        "clase_id":       clase["id"],
        "cliente_id":     cliente_id,
        "estatus":        "Confirmada",
        "origen":         "TotalPass",
        "nombre_externo": None if cliente_id else nombre,
        "email_externo":  None if cliente_id else email,
      }).execute()
      reserva_id = ins.data[0]["id"] if ins.data else None
    except Exception as e:
      print(f"Error insertando reserva TotalPass: {e}")
      _anotar_error(slot_id, f"No se pudo crear la reserva en el CRM: {e}")
    supabase.table("totalpass_bookings").update({"reserva_id": reserva_id}).eq("slot_id", slot_id).execute()

  if hay_cupo:
    try:
      await sincronizar_cupos(clase["id"])
    except Exception as e:
      print(f"Sync cupos TotalPass falló (no bloquea la reserva): {e}")

  # 2. Después, confirmar o rechazar con TotalPass (con reintentos)
  place_api_key = get_place_api_key(clase["sucursal_id"]) if clase.get("sucursal_id") \
    else os.getenv("TOTALPASS_PLACE_API_KEY")
  try:
    token = await get_booking_token(place_api_key)
  except Exception as e:
    print(f"⚠️ TotalPass sin token para {slot_id}: {e} — queda Pendiente para reintentar")
    _anotar_error(slot_id, f"TotalPass no dio token para confirmar: {e or e.__class__.__name__}")
    return {"received": True, "confirmado": hay_cupo, "pendiente_totalpass": True}

  if hay_cupo:
    if await confirmar_slot(slot_id, token, "confirmed"):
      supabase.table("totalpass_bookings").update({"estatus": "Confirmado", "reserva_id": reserva_id})\
        .eq("slot_id", slot_id).execute()
      _anotar_error(slot_id, None)
    else:
      print(f"⚠️ TotalPass no aceptó la confirmación de {slot_id} — queda Pendiente para reintentar")
      _anotar_error(slot_id, "TotalPass no aceptó la confirmación del lugar")
  else:
    if await confirmar_slot(slot_id, token, "denied", "class_overbooked"):
      supabase.table("totalpass_bookings").update({"estatus": "Rechazado"}).eq("slot_id", slot_id).execute()
    else:
      # TotalPass no aceptó el rechazo: la persona ya tiene su lugar en la app de TotalPass y va a llegar.
      # Se registra igual (sobrecupo) para que recepción la vea en el CRM, en lugar de dejarla sin reserva.
      try:
        ins = supabase.table("reservas").insert({
          "clase_id":       clase["id"],
          "cliente_id":     cliente_id,
          "estatus":        "Confirmada",
          "origen":         "TotalPass",
          "nombre_externo": None if cliente_id else nombre,
          "email_externo":  None if cliente_id else email,
        }).execute()
        reserva_id = ins.data[0]["id"] if ins.data else None
        supabase.table("totalpass_bookings").update({"estatus": "Confirmado", "reserva_id": reserva_id})\
          .eq("slot_id", slot_id).execute()
        print(f"⚠️ TotalPass sobrecupo: {email} registrado en la clase {clase['id']} (TotalPass no aceptó el rechazo)")
      except Exception as e:
        print(f"Error registrando el sobrecupo de TotalPass para {slot_id}: {e}")
        _anotar_error(slot_id, f"Clase llena, TotalPass no aceptó el rechazo y no se pudo registrar el sobrecupo: {e}")

  return {"received": True, "confirmado": hay_cupo}


async def reintentar_totalpass_pendientes():
  """Cada 5 min: retoma los avisos que se quedaron a medias (sin reserva o sin confirmar en TotalPass)
  y que son de clases que todavía no empiezan."""
  ahora = datetime.now(timezone.utc)
  def _base():
    return supabase.table("totalpass_bookings")\
      .select("slot_id, email, nombre, clase_id, estatus")\
      .eq("principal", True).in_("estatus", ["Procesando", "Pendiente"])\
      .gte("created_at", (ahora - timedelta(days=3)).isoformat())\
      .lte("created_at", (ahora - timedelta(minutes=2)).isoformat())
  # Primero las que NO tienen reserva en el CRM (las que de verdad se perdieron). Antes se tomaban 50 al azar
  # de entre cientos de avisos "Pendiente" que ya tienen reserva y solo esperan la confirmación de TotalPass,
  # así que una reserva perdida podía no tocarle nunca.
  sin_reserva = _base().is_("reserva_id", "null").order("created_at").limit(50).execute().data or []
  # Después, las más recientes que tienen reserva pero TotalPass aún no les acepta la confirmación
  con_reserva = _base().not_.is_("reserva_id", "null").order("created_at", desc=True).limit(20).execute().data or []
  filas = sin_reserva + con_reserva
  for b in filas:
    try:
      cl = supabase.table("clases").select("id, capacidad_max, sucursal_id, horario, estado")\
        .eq("id", b["clase_id"]).limit(1).execute().data
      if not cl or cl[0].get("estado") == "Cancelada":
        continue
      if datetime.fromisoformat(str(cl[0]["horario"]).replace("Z", "+00:00")) <= ahora:
        continue                                  # la clase ya empezó: ya no tiene caso
      print(f"🔁 Reintentando reserva TotalPass {b['slot_id']} ({b.get('email')})")
      await _procesar_reserva(b["slot_id"], cl[0], b.get("email"), b.get("nombre") or "")
    except Exception as e:
      print(f"Reintento TotalPass {b.get('slot_id')} falló: {e}")
      _anotar_error(b.get("slot_id"), f"El reintento falló: {e}")


@router.post("/booking/registrar-webhook")
async def registrar_booking_webhook(sucursal_id: str = None):
  try:
    place_api_key = get_place_api_key(sucursal_id) if sucursal_id else os.getenv("TOTALPASS_PLACE_API_KEY")
    token = await get_booking_token(place_api_key)
    async with httpx.AsyncClient() as client:
      res = await client.post(
        f"{BOOKING_BASE_URL}/partner/webhook/subscribe",
        headers={ "Authorization": f"Bearer {token}" },
        json={ "webhook_url": "https://navy-traning-backend-production.up.railway.app/totalpass-booking/booking/webhook" }
      )
      print("Registro booking webhook:", res.status_code, res.text)
      res.raise_for_status()
      return res.json()
  except Exception as e:
    raise HTTPException(status_code=500, detail=str(e))


@router.get("/planes")
async def obtener_planes(sucursal_id: str):
  try:
    place_api_key = get_place_api_key(sucursal_id)
    token = await get_booking_token(place_api_key)
    async with httpx.AsyncClient(timeout=30.0) as client:
      res = await client.get(
        f"{BOOKING_BASE_URL}/partner/plans",
        headers={ "Authorization": f"Bearer {token}" }
      )
      res.raise_for_status()
      return res.json()
  except Exception as e:
    raise HTTPException(status_code=500, detail=str(e))


@router.post("/publicar-clase")
async def publicar_clase_totalpass(req: dict):
  try:
    clase_id    = req.get("clase_id")
    sucursal_id = req.get("sucursal_id")
    nombre      = req.get("nombre")
    descripcion = req.get("descripcion", "")
    horario     = req.get("horario")  # ISO string UTC
    duracion    = req.get("duracion_minutos", 60)
    capacidad   = req.get("capacidad_max", 10)
    coach       = req.get("coach", "Navy Coach")

    sucursal_res = supabase.table("sucursales")\
      .select("totalpass_place_api_key, totalpass_plan_id")\
      .eq("id", sucursal_id).single().execute()

    sucursal = sucursal_res.data
    if not sucursal or not sucursal.get("totalpass_place_api_key"):
      raise HTTPException(status_code=404, detail="No hay TotalPass key para esta sucursal")

    plan_id = sucursal.get("totalpass_plan_id")
    if not plan_id:
      raise HTTPException(status_code=400, detail="No hay planId de TotalPass para esta sucursal")

    dt_utc  = datetime.fromisoformat(horario.replace("Z", "+00:00"))
    if dt_utc <= datetime.now(timezone.utc):
      raise HTTPException(status_code=400,
        detail="Esta clase ya empezó o ya pasó: TotalPass no permite publicar clases en el pasado.")

    # Con tiempos cortos: si TotalPass no responde, el CRM recibe el motivo real antes de agotar su espera (45 s)
    token = await get_booking_token(sucursal["totalpass_place_api_key"], intentos=2, espera=10.0)

    dt_cdmx = dt_utc - timedelta(hours=6)
    event_date = dt_cdmx.strftime("%Y-%m-%d")
    start_time = dt_cdmx.strftime("%I:%M %p")
    # Después de esta hora, TotalPass cuenta la cancelación como tardía
    max_cancel = (dt_cdmx - timedelta(minutes=VENTANA_CANCELACION_MIN)).strftime("%Y-%m-%d %I:%M %p")

    # Slots para TotalPass = capacidad - reservas que ya existan de otros canales
    reservas_res = supabase.table("reservas").select("origen")\
      .eq("clase_id", clase_id).neq("estatus", "Cancelada").execute()
    otros = sum(1 for r in (reservas_res.data or []) if (r.get("origen") or "") != "TotalPass")
    slots_iniciales = max(capacidad - otros, 1)

    print(f"Publicando en TotalPass: {nombre} | {event_date} {start_time} | slots {slots_iniciales}")

    async with httpx.AsyncClient(timeout=20.0) as client:
      res = await client.post(
        f"{BOOKING_BASE_URL}/partner/event-occurrence",
        headers={
          "Authorization": f"Bearer {token}",
          "Content-Type":  "application/json",
          "accept":        "application/json",
        },
        json={
          "title":       nombre,
          "responsible": coach,
          "duration":    duracion,
          "slots":       slots_iniciales,
          "planId":      plan_id,
          "eventDate":   event_date,
          "startTime":   start_time,
          "timezone":    "es-MX",
          "status":      "ACTIVE",
          "description": descripcion or nombre,
          # maxTimeToCancel va en hora de CDMX, pero TotalPass lo compara como si fuera UTC (6 h antes):
          # solo se manda si aun así queda en el futuro; si no, TotalPass usa su límite por defecto.
          **({"maxTimeToCancel": max_cancel}
             if dt_utc - timedelta(minutes=VENTANA_CANCELACION_MIN) > datetime.now(timezone.utc) + timedelta(hours=6, minutes=5)
             else {}),
        }
      )
      print("TotalPass publicar clase:", res.status_code, res.text[:300])
      if res.status_code >= 300:
        # Mostrar en el CRM el motivo real que da TotalPass (no solo "400 Bad Request")
        try:
          cuerpo = res.json()
          motivo = cuerpo.get("message") or cuerpo.get("error") or cuerpo
          if isinstance(motivo, list):
            motivo = "; ".join(str(m) for m in motivo)
        except Exception:
          motivo = res.text[:300]
        raise HTTPException(status_code=400, detail=f"TotalPass rechazó la clase ({res.status_code}): {motivo}")
      data = res.json()

    occurrence_uuid = data.get("eventOccurrenceUuid")
    print(f"UUID guardado: {occurrence_uuid}")

    if clase_id and occurrence_uuid:
      supabase.table("clases").update({
        "totalpass_occurrence_uuid": occurrence_uuid,
      }).eq("id", clase_id).execute()

    return {
      "ok":              True,
      "event_id":        data.get("eventId"),
      "occurrence_uuid": occurrence_uuid,
    }

  except HTTPException:
    raise
  except httpx.TimeoutException:
    raise HTTPException(status_code=504, detail="TotalPass no respondió a tiempo. Intenta de nuevo en unos minutos.")
  except Exception as e:
    raise HTTPException(status_code=500, detail=str(e) or e.__class__.__name__)


# Se mantiene por compatibilidad con código viejo; lo nuevo debe usar /sync/cupos
@router.post("/actualizar-cupos")
async def actualizar_cupos_totalpass(req: dict):
  occurrence_uuid = req.get("occurrence_uuid")
  sucursal_id     = req.get("sucursal_id")
  slots           = max(int(req.get("slots") or 1), 1)

  if not occurrence_uuid or not sucursal_id:
    raise HTTPException(status_code=400, detail="Faltan parámetros")

  token = await get_booking_token(get_place_api_key(sucursal_id))

  async with httpx.AsyncClient(timeout=15.0) as client:
    res = await client.put(
      f"{BOOKING_BASE_URL}/partner/event-occurrence/{occurrence_uuid}/slot",
      headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json", "accept": "application/json"},
      json={"slots": slots},
    )
    print(f"TotalPass actualizar cupos: {res.status_code} {res.text[:200]}")

  return {"ok": True, "slots": slots}


@router.post("/actualizar-clase")
async def actualizar_clase_totalpass(req: dict):
  print("actualizar-clase payload:", req)
  occurrence_uuid  = req.get("occurrence_uuid")
  sucursal_id      = req.get("sucursal_id")
  horario          = req.get("horario")
  duracion_minutos = req.get("duracion_minutos")
  capacidad_max    = req.get("capacidad_max")
  nombre           = req.get("nombre")
  coach            = req.get("coach", "Navy Coach")

  if not occurrence_uuid or not sucursal_id:
    raise HTTPException(status_code=400, detail="Faltan parámetros")

  token = await get_booking_token(get_place_api_key(sucursal_id))

  payload = {}
  if nombre:           payload["title"]       = nombre
  if coach:            payload["responsible"] = coach
  if duracion_minutos: payload["duration"]    = duracion_minutos
  if capacidad_max:    payload["slots"]       = capacidad_max
  if horario:
    dt_utc  = datetime.fromisoformat(horario.replace("Z", "+00:00"))
    dt_cdmx = dt_utc - timedelta(hours=6)
    payload["eventDate"] = dt_cdmx.strftime("%Y-%m-%d")
    payload["startTime"] = dt_cdmx.strftime("%I:%M %p").lstrip("0")

  async with httpx.AsyncClient(timeout=15.0) as client:
    res = await client.put(
      f"{BOOKING_BASE_URL}/partner/event-occurrence/{occurrence_uuid}",
      headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json", "accept": "application/json"},
      json=payload,
    )
    print(f"TotalPass actualizar clase: {res.status_code} {res.text[:200]}")

  return {"ok": True}