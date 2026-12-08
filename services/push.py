import os
import httpx
from datetime import datetime, timedelta, timezone
from services.supabase import supabase

EXPO_TOKEN = os.getenv("EXPO_ACCESS_TOKEN")

def _revisar_respuesta_expo(res, chunk: list[dict]):
  """Expo responde 200 aunque rechace tokens: se leen los 'tickets' para que los fallos queden en los logs
  y se borren los tokens que ya no existen (DeviceNotRegistered). Nunca lanza error."""
  try:
    if res.status_code >= 400:
      print(f"push: Expo respondió {res.status_code}: {res.text[:200]}")
      return
    tickets = (res.json() or {}).get("data") or []
    invalidos = []
    for msg, t in zip(chunk, tickets):
      if (t or {}).get("status") != "error":
        continue
      err = ((t.get("details") or {}).get("error")) or "desconocido"
      print(f"push: Expo rechazó el token …{str(msg['to'])[-8:]} ({err}): {t.get('message')}")
      if err == "DeviceNotRegistered":
        invalidos.append(msg["to"])
    if invalidos:
      supabase.table("push_tokens").delete().in_("token", invalidos).execute()
      print(f"push: {len(invalidos)} token(s) inválido(s) eliminados")
  except Exception as e:
    print(f"push: no se pudo revisar la respuesta de Expo: {e}")


async def enviar_push(tokens: list[str], titulo: str, cuerpo: str, data: dict = {}):
  if not tokens:
    print(f"push: el cliente no tiene tokens, no se envió «{titulo}»")
    return

  messages = [
    {
      "to":    token,
      "title": titulo,
      "body":  cuerpo,
      "data":  data,
    }
    for token in tokens
  ]

  # Mandar en chunks de 100
  async with httpx.AsyncClient() as client:
    for i in range(0, len(messages), 100):
      chunk = messages[i:i+100]
      res = await client.post(
        "https://exp.host/--/api/v2/push/send",
        json=chunk,
        headers={
          "Authorization": f"Bearer {EXPO_TOKEN}",
          "Content-Type":  "application/json",
        }
      )
      _revisar_respuesta_expo(res, chunk)

async def check_recordatorios_clase():
  """Corre cada hora — manda push 1 día antes y 1 hora antes de cada clase"""
  ahora     = datetime.now(timezone.utc)
  en_1h     = ahora + timedelta(hours=1, minutes=5)
  en_1h_min = ahora + timedelta(hours=0, minutes=55)
  en_24h    = ahora + timedelta(hours=24, minutes=5)
  en_24h_min= ahora + timedelta(hours=23, minutes=55)

  # Verificar si la alerta está activa
  config_1h  = supabase.table("alertas_config").select("activa").eq("tipo", "recordatorio_clase_1h").single().execute()
  config_1d  = supabase.table("alertas_config").select("activa").eq("tipo", "recordatorio_clase_1d").single().execute()

  # Reservas en ~1 hora
  if config_1h.data and config_1h.data["activa"]:
    reservas = supabase.table("reservas")\
      .select("*, clientes(nombre_completo, push_tokens(token)), clases(nombre_clase, horario, sucursales(nombre))")\
      .eq("estatus", "Confirmada")\
      .gte("clases.horario", en_1h_min.isoformat())\
      .lte("clases.horario", en_1h.isoformat())\
      .execute()

    for r in (reservas.data or []):
      if not r.get("clases"):  # ← agrega esto
        continue
      tokens = [pt["token"] for pt in (r["clientes"].get("push_tokens") or [])]
      nombre_clase = r["clases"]["nombre_clase"]
      sucursal     = r["clases"]["sucursales"]["nombre"]
      hora         = datetime.fromisoformat(r["clases"]["horario"]).strftime("%I:%M %p")

      await enviar_push(
        tokens,
        titulo=f"⏰ Tu clase empieza en 1 hora",
        cuerpo=f"{nombre_clase} a las {hora} en {sucursal}. ¡Prepárate!",
        data={ "tipo": "recordatorio_clase", "reserva_id": r["id"] }
      )

  # Reservas en ~24 horas
  if config_1d.data and config_1d.data["activa"]:
    reservas = supabase.table("reservas")\
      .select("*, clientes(nombre_completo, push_tokens(token)), clases(nombre_clase, horario, sucursales(nombre))")\
      .eq("estatus", "Confirmada")\
      .gte("clases.horario", en_24h_min.isoformat())\
      .lte("clases.horario", en_24h.isoformat())\
      .execute()

    for r in (reservas.data or []):
      if not r.get("clases"):  # ← agrega esto
        continue
      tokens = [pt["token"] for pt in (r["clientes"].get("push_tokens") or [])]
      nombre_clase = r["clases"]["nombre_clase"]
      sucursal     = r["clases"]["sucursales"]["nombre"]
      hora         = datetime.fromisoformat(r["clases"]["horario"]).strftime("%I:%M %p")

      await enviar_push(
        tokens,
        titulo=f"📅 Recordatorio — mañana tienes clase",
        cuerpo=f"{nombre_clase} a las {hora} en {sucursal}. ¡Te esperamos!",
        data={ "tipo": "recordatorio_clase", "reserva_id": r["id"] }
      )

async def check_clases_en_curso():
  """Marca las clases "En curso" / "Finalizada". Lo hace la base en una sola operación y SOLO toca las clases
  cuyo estado cambió (antes se reescribían TODAS las clases cada 15 min: ~880 mil escrituras que además
  le llegaban en vivo a todas las pantallas abiertas del CRM y alentaban todo)."""
  try:
    r = supabase.rpc("marcar_estados_clases", {}).execute()
    if r.data and (r.data.get("en_curso") or r.data.get("finalizadas")):
      print(f"🕒 Estados de clases: {r.data}")
  except Exception as e:
    print(f"check_clases_en_curso: {e}")
      
async def check_membresias_por_vencer():
  """Corre diario a las 8am CST — manda push y correo a clientes con membresía por vencer"""
  hoy = datetime.now(timezone.utc).date()

  for dias in [7, 3, 1]:
    config = supabase.table("alertas_config").select("activa, canales")\
      .eq("tipo", f"membresia_vence_{dias}d").single().execute()

    if not config.data or not config.data["activa"]:
      continue

    fecha_vence = hoy + timedelta(days=dias)

    membresias = supabase.table("membresias")\
      .select("*, renovacion_cancelada, clientes(nombre_completo, email, push_tokens(token)), paquetes(nombre)")\
      .eq("estatus", "Activa")\
      .eq("fecha_fin", fecha_vence.isoformat())\
      .execute()

    for m in (membresias.data or []):
      cliente      = m["clientes"]
      paquete      = m["paquetes"]["nombre"]
      tokens       = [pt["token"] for pt in (cliente.get("push_tokens") or [])]
      nombre       = cliente["nombre_completo"].split()[0]

      if "push" in config.data["canales"]:
        await enviar_push(
          tokens,
          titulo=f"⚠️ Tu membresía vence en {dias} día{'s' if dias > 1 else ''}",
          cuerpo=f"Hola {nombre}, tu plan {paquete} vence pronto. ¡Renuévalo para seguir entrenando!",
          data={ "tipo": "membresia_vence", "membresia_id": m["id"] }
        )

async def check_no_shows():
  """Corre cada hora — cobra el No Show de las clases ya pasadas (regla: no llegó o canceló con menos de 12 h → cargo).
  Cubre las reservas 'Confirmada' que nadie marcó y también las que recepción marcó a mano como 'No Show'
  (antes esas nunca se cobraban). Una penalización por reserva: si ya existe (pendiente, pagada o condonada) no se repite."""
  ahora   = datetime.now(timezone.utc)
  hace1h  = ahora - timedelta(hours=1)
  ventana = ahora - timedelta(hours=int(os.getenv("NOSHOW_VENTANA_HORAS", "24")))
  # Estos canales cobran (o no) por su cuenta: TotalPass, Wellhub y Fitpass pagan la visita, no el cliente
  ORIGENES_SIN_COBRO = {"wellhub", "totalpass", "fitpass", "directa", "clase muestra"}

  clases_res = supabase.table("clases")    .select("id, nombre_clase, duracion_minutos, horario, sucursal_id")    .eq("estado", "Activa")    .lte("horario", hace1h.isoformat())    .gte("horario", ventana.isoformat())    .execute()

  for clase in (clases_res.data or []):
    try:
      reservas_res = supabase.table("reservas")        .select("id, cliente_id, estatus, origen, membresia_id, clientes(email, paquete_id, paquetes(penalizacion_noshow, monto_penalizacion))")        .eq("clase_id", clase["id"])        .in_("estatus", ["Confirmada", "No Show"])        .execute()
    except Exception as e:
      print(f"no-show: no se pudo leer la clase {clase['id']}:", e)
      continue

    for reserva in (reservas_res.data or []):
      try:
        await _procesar_no_show(clase, reserva, ORIGENES_SIN_COBRO)
      except Exception as e:
        # Un error en una reserva no debe detener a las demás
        print(f"no-show: error en la reserva {reserva.get('id')}:", e)

    supabase.table("clases").update({ "estado_actual": "Finalizada" })      .eq("id", clase["id"]).neq("estado_actual", "Finalizada").execute()


# origen -> (tabla de check-ins, columna con la hora del check-in, validación extra)
CHECKINS_PLATAFORMA = {
  "wellhub":   ("wellhub_checkins",   "created_at", None),
  "totalpass": ("totalpass_checkins", "started_at", "Validado"),
}


def _no_show_plataforma(clase: dict, reserva: dict):
  """Wellhub / TotalPass: reserva 'Confirmada' de una clase que ya terminó, sin asistencia en Navy y sin check-in
  de la plataforma cerca de la hora de la clase → No Show. Sin cobro (la plataforma no tiene tarjeta con Navy).
  Se espera 7 h después de la clase porque el check-in puede llegar con retraso."""
  origen = (reserva.get("origen") or "").strip().lower()
  if origen not in CHECKINS_PLATAFORMA or reserva.get("estatus") != "Confirmada":
    return
  tabla, col_hora, estatus_ok = CHECKINS_PLATAFORMA[origen]
  horario = datetime.fromisoformat(clase["horario"].replace("Z", "+00:00"))
  if datetime.now(timezone.utc) - horario < timedelta(hours=7):
    return
  cliente_id = reserva["cliente_id"]
  if (supabase.table("asistencias").select("id").eq("cliente_id", cliente_id)
        .eq("clase_id", clase["id"]).limit(1).execute().data):
    return
  desde = (horario - timedelta(hours=4)).isoformat()
  hasta = (horario + timedelta(hours=6)).isoformat()
  def base():
    q = supabase.table(tabla).select("id").gte(col_hora, desde).lte(col_hora, hasta).limit(1)
    return q.eq("estatus", estatus_ok) if estatus_ok else q
  if base().eq("cliente_id", cliente_id).execute().data:
    return
  email = ((reserva.get("clientes") or {}).get("email") or "").strip()
  if email and base().ilike("email", email.replace("_", r"\_")).execute().data:
    return
  supabase.table("reservas").update({"estatus": "No Show"}).eq("id", reserva["id"]).eq("estatus", "Confirmada").execute()


async def _procesar_no_show(clase: dict, reserva: dict, origenes_sin_cobro: set):
  cliente_id = reserva["cliente_id"]
  if (reserva.get("origen") or "").strip().lower() in origenes_sin_cobro:
    _no_show_plataforma(clase, reserva)   # sin cobro: solo se refleja el No Show
    return

  # El paquete que vale es el de la reserva; si no lo tiene, el actual del cliente
  paquete = None
  if reserva.get("membresia_id"):
    m = supabase.table("membresias").select("paquetes(penalizacion_noshow, monto_penalizacion)")      .eq("id", reserva["membresia_id"]).limit(1).execute().data or []
    paquete = (m[0].get("paquetes") if m else None)
  if not paquete:
    paquete = ((reserva.get("clientes") or {}).get("paquetes"))
  if not paquete or not paquete.get("penalizacion_noshow"):
    return

  # Si hizo check-in, no hay No Show
  if (supabase.table("asistencias").select("id").eq("cliente_id", cliente_id)
        .eq("clase_id", clase["id"]).limit(1).execute().data):
    return

  # Una sola penalización por reserva
  if (supabase.table("penalizaciones_noshow").select("id").eq("reserva_id", reserva["id"])
        .limit(1).execute().data):
    return

  monto = paquete.get("monto_penalizacion") or 150
  pen_res = supabase.table("penalizaciones_noshow").insert({
    "cliente_id": cliente_id,
    "reserva_id": reserva["id"],
    "clase_id":   clase["id"],
    "monto":      monto,
    "estatus":    "Pendiente",
  }).execute()

  if reserva.get("estatus") != "No Show":
    supabase.table("reservas").update({ "estatus": "No Show" }).eq("id", reserva["id"]).execute()

  tokens = [t["token"] for t in (supabase.table("push_tokens").select("token")
            .eq("cliente_id", cliente_id).execute().data or [])]

  # Cobro automático a la tarjeta guardada
  cobro = {"ok": False}
  try:
    from services.stripe_service import cobrar_penalizacion_automatica
    if pen_res.data:
      cobro = await cobrar_penalizacion_automatica(pen_res.data[0]["id"])
  except Exception as e:
    print(f"Error cobrando no-show automático: {e}")

  if cobro.get("ok"):
    await enviar_push(
      tokens,
      titulo="No Show cobrado",
      cuerpo=f"No te presentaste a {clase['nombre_clase']}. Se cobraron ${monto} MXN a tu {cobro.get('metodo', 'tarjeta')}.",
      data={ "tipo": "no_show_cobrado", "monto": monto }
    )
  else:
    await enviar_push(
      tokens,
      titulo="⚠️ No Show registrado",
      cuerpo=f"No te presentaste a {clase['nombre_clase']}. Tienes un cargo pendiente de ${monto} MXN. Entra a la app para pagarlo.",
      data={ "tipo": "no_show", "monto": monto }
    )


async def renovar_membresias_recurrentes():
  """Desactivada: las renovaciones ahora las cobra Stripe (suscripciones)."""
  print("⏸ renovar_membresias_recurrentes desactivada — Stripe cobra las renovaciones")
  return


async def check_renovaciones_recurrentes():
  """Corre diario a las 8am — intenta cobrar membresías recurrentes próximas a vencer"""
  from datetime import date, timedelta
  import uuid

  hoy      = date.today()
  RESEND_KEY = os.getenv("RESEND_API_KEY")

  async def enviar_correo(email: str, nombre: str, subject: str, mensaje: str):
    async with httpx.AsyncClient() as client:
      await client.post('https://api.resend.com/emails',
        headers={'Authorization': f'Bearer {RESEND_KEY}', 'Content-Type': 'application/json'},
        json={
          'from':    'Navy Training Center <noreply@navytrainingcenter.com>',
          'to':      email,
          'subject': subject,
          'html':    f'''<div style="font-family:sans-serif;max-width:560px;margin:40px auto">
            <div style="background:#171B24;border-radius:20px 20px 0 0;padding:32px;text-align:center">
              <img src="https://knigqmxpenteolnwomir.supabase.co/storage/v1/object/public/staff-documentos/Group%2021.png" alt="NAVY Training Center" style="width:180px;max-width:100%;height:auto;margin:0 auto;display:block;border:0" />
            </div>
            <div style="background:#fff;padding:32px;border:1px solid #e5e7eb">
              <h2 style="color:#111">Hola {nombre} 👋</h2>
              <p style="color:#6b7280;font-size:15px;line-height:24px">{mensaje}</p>
            </div>
          </div>'''
        })

  for dias in [7, 3, 1]:
    fecha_vence = hoy + timedelta(days=dias)

    membresias = supabase.table("membresias")\
      .select("*, renovacion_cancelada, clientes(id, nombre_completo, email, sucursal_id, stripe_subscription_id, push_tokens(token)), paquetes(id, nombre, precio, vigencia_dias, es_recurrente, penalizacion_noshow)")\
      .eq("estatus", "Activa")\
      .eq("fecha_fin", fecha_vence.isoformat())\
      .execute()

    for m in (membresias.data or []):
      cliente  = m.get("clientes", {})
      paquete  = m.get("paquetes", {})
      nombre   = (cliente.get("nombre_completo") or "").split()[0]
      email    = cliente.get("email")
      tokens   = [pt["token"] for pt in (cliente.get("push_tokens") or [])]
      es_recurrente = paquete.get("es_recurrente", False)

      # ← agrega esto
      if m.get("renovacion_cancelada"):
        print(f"Renovación cancelada para {email}, skipping")
        continue

      if es_recurrente:
        sub_id = m.get("stripe_subscription_id") or cliente.get("stripe_subscription_id")
        if sub_id:
          # Stripe la renueva solo; solo recordamos 3 días antes
          if dias == 3:
            await enviar_push(tokens,
              titulo="🔄 Tu plan se renueva pronto",
              cuerpo=f"Tu plan {paquete.get('nombre')} se renovará automáticamente el {m['fecha_fin']}.",
              data={"tipo": "renovacion_proxima", "membresia_id": m["id"]})
          continue

        # Recurrente sin tarjeta guardada en Stripe: pedirle que la agregue
        msg_push   = f"Tu plan {paquete.get('nombre')} vence en {dias} día{'s' if dias > 1 else ''}. Agrega tu tarjeta en la app para que se renueve solo y conserves tu precio."
        msg_correo = f"Tu plan <strong>{paquete.get('nombre')}</strong> vence en <strong>{dias} día{'s' if dias > 1 else ''}</strong>. Entra a la app y agrega tu tarjeta para que se renueve automáticamente y conserves tu precio actual."
        subj       = f"Conserva tu plan {paquete.get('nombre')} — vence en {dias} día{'s' if dias > 1 else ''}"

      else:
        # Pago único — solo avisar que vence
        msg_push   = f"Tu plan {paquete.get('nombre')} vence en {dias} día{'s' if dias > 1 else ''}. ¡Renuévalo para seguir entrenando!"
        msg_correo = f"Tu plan <strong>{paquete.get('nombre')}</strong> vence en <strong>{dias} día{'s' if dias > 1 else ''}</strong>. Entra a la app para renovarlo."
        subj       = f"Tu membresía Navy vence en {dias} día{'s' if dias > 1 else ''} ⏰"

      await enviar_push(tokens,
        titulo=f"⚠️ Membresía por vencer — {dias} día{'s' if dias > 1 else ''}",
        cuerpo=msg_push,
        data={"tipo": "membresia_vence", "membresia_id": m["id"]})
      await enviar_correo(email, nombre, subj, msg_correo)

  # No vencer por fecha los paquetes tipo 'clases'
  membresias_vencidas = supabase.table("membresias")\
    .select("*, clientes(id, nombre_completo, email, push_tokens(token)), paquetes(tipo)")\
    .eq("estatus", "Activa")\
    .lt("fecha_fin", hoy.isoformat())\
    .execute()

  for m in (membresias_vencidas.data or []):
    # Saltar paquetes de tipo 'clases'
    if m.get("paquetes", {}).get("tipo") == "clases":
      print(f"Paquete tipo clases — no se vence por fecha: {m['id']}")
      continue
    
    cliente  = m.get("clientes", {})
    nombre   = (cliente.get("nombre_completo") or "").split()[0]
    email    = cliente.get("email")
    tokens   = [pt["token"] for pt in (cliente.get("push_tokens") or [])]
    cliente_id = cliente.get("id")

    supabase.table("membresias").update({ "estatus": "Inactiva" }).eq("id", m["id"]).execute()
    
    # Verificar si tiene otra membresía activa antes de marcar inactivo
    otras_membresias = supabase.table("membresias").select("id")\
      .eq("cliente_id", cliente_id)\
      .eq("estatus", "Activa")\
      .neq("id", m["id"])\
      .execute()

    if not otras_membresias.data:
      supabase.table("clientes").update({ "estatus": "Inactivo" }).eq("id", cliente_id).execute()
    else:
      print(f"Cliente {email} tiene otra membresía activa — no se marca inactivo")

    await enviar_push(tokens,
      titulo="❌ Tu membresía ha vencido",
      cuerpo="Tu membresía Navy ha vencido. Entra a la app para renovarla y seguir entrenando.",
      data={"tipo": "membresia_vencida"})
    await enviar_correo(email, nombre,
      "Tu membresía Navy ha vencido",
      "Tu membresía ha vencido y tu acceso ha sido suspendido. Entra a la app para renovarla y seguir entrenando con nosotros.")
    print(f"❌ Membresía vencida y cancelada: {email}")