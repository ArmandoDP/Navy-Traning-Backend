# services/bajas.py — una cuenta borrada no debe seguir pagando
#
# "Eliminar cuenta" en la app borra la ficha y los planes directo en la base: no pasa por el servidor y
# nadie le avisa a Stripe, así que la suscripción sigue cobrando (caso real, 22/dic/2026).
# Cada pocos minutos se revisan las fichas borradas y se cancela lo que siga vivo en cualquier cuenta de Stripe.
#
# Cancelar no se puede deshacer, así que solo se hace cuando no hay duda. En estos casos NO se cancela y
# queda una alerta para revisarlo a mano:
#   · la baja es anterior a CANCELA_DESDE (las viejas solo se reportan)
#   · existe otra ficha con el mismo correo (se volvió a dar de alta, o es un duplicado)
#   · otra ficha o plan vigente usa esa suscripción (cuentas unidas)
#   · hay muchas bajas juntas (parece una limpieza de datos, no alguien que pidió irse)
from datetime import datetime, timedelta, timezone
import stripe
from services.supabase import supabase
from services.stripe_cuentas import usar_cuenta, configuradas

CANCELA_DESDE = datetime(2026, 12, 29, tzinfo=timezone.utc)
REPORTA_DESDE = datetime(2026, 12, 1, tzinfo=timezone.utc)
ESPERA = timedelta(minutes=5)          # deja terminar lo que esté moviendo la ficha (p. ej. unir duplicados)
MASIVO = 10
VIVAS = ("active", "trialing", "past_due", "unpaid", "incomplete", "paused")

_historial_revisado = False


def _bajas(desde: datetime, hasta: datetime) -> list[dict]:
  """Fichas borradas en ese rango. Día por día: la bitácora es grande y un rango largo se corta."""
  filas, d = [], desde
  while d < hasta:
    f = min(d + timedelta(days=1), hasta)
    filas += supabase.table("actividad_log").select("created_at, descripcion, metadata")\
      .eq("tipo", "cliente_eliminado").gte("created_at", d.isoformat()).lt("created_at", f.isoformat()).execute().data or []
    d = f
  unicas = {}
  for x in filas:
    m = x.get("metadata") or {}
    cid = m.get("cliente_id")
    if cid:
      unicas.setdefault(cid, {"id": cid, "email": (m.get("email") or "").strip().lower(),
                              "fecha": datetime.fromisoformat(x["created_at"].replace("Z", "+00:00"))})
  return list(unicas.values())


def _ya_revisada(cid: str) -> bool:
  return bool(supabase.table("actividad_log").select("id").eq("tipo", "baja_stripe")
              .eq("metadata->>cliente_id", cid).limit(1).execute().data)


def _ficha_existe(cid: str) -> bool:
  return bool(supabase.table("clientes").select("id").eq("id", cid).limit(1).execute().data)


def _otra_ficha_con_correo(email: str) -> bool:
  if not email:
    return False
  patron = email.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
  return bool(supabase.table("clientes").select("id").ilike("email", patron).limit(1).execute().data)


def _sub_en_uso(sub_id: str) -> bool:
  if supabase.table("clientes").select("id").eq("stripe_subscription_id", sub_id).limit(1).execute().data:
    return True
  return bool(supabase.table("membresias").select("id").eq("stripe_subscription_id", sub_id)
              .in_("estatus", ["Activa", "En fila", "Pausada"]).limit(1).execute().data)


def _suscripciones(cid: str, email: str) -> list[tuple[str, object]]:
  """(cuenta, suscripción viva) en todas las cuentas. Busca por el id de la ficha y por su correo."""
  halladas = {}
  comilla = email.replace("\\", "\\\\").replace("'", "\\'")
  for cuenta in configuradas():
    with usar_cuenta(cuenta):
      subs = list(stripe.Subscription.search(query=f"metadata['cliente_id']:'{cid}'", limit=100).auto_paging_iter())
      clientes = list(stripe.Customer.search(query=f"metadata['cliente_id']:'{cid}'", limit=100).auto_paging_iter())
      if email:
        clientes += list(stripe.Customer.search(query=f"email:'{comilla}'", limit=100).auto_paging_iter())
      for cu in {c.id: c for c in clientes}.values():
        subs += list(stripe.Subscription.list(customer=cu.id, status="all", limit=100).auto_paging_iter())
      for s in subs:
        dueno = (s.metadata or {}).get("cliente_id")
        if s.status in VIVAS and dueno in (None, "", cid):
          halladas[s.id] = (cuenta, s)
  return list(halladas.values())


def _alerta(titulo: str, texto: str, metadata: dict):
  supabase.table("alertas").insert({
    "tipo": "baja_con_suscripcion", "categoria": "operacion", "titulo": titulo, "descripcion": texto, "metadata": metadata,
  }).execute()


def _atender(baja: dict, puede_cancelar: bool, motivo_no: str):
  cid, email = baja["id"], baja["email"]
  if _ficha_existe(cid):
    return
  subs = _suscripciones(cid, email)          # si Stripe falla, truena aquí y se reintenta en la siguiente vuelta
  repetida = _otra_ficha_con_correo(email)
  canceladas, pendientes = [], []
  for cuenta, s in subs:
    razon = motivo_no if not puede_cancelar else \
      "hay otra ficha con ese correo" if repetida else \
      "otra ficha usa esa suscripción" if _sub_en_uso(s.id) else None
    if razon:
      pendientes.append({"suscripcion": s.id, "cuenta": cuenta, "razon": razon})
      continue
    with usar_cuenta(cuenta):
      stripe.Subscription.cancel(s.id)
    canceladas.append({"suscripcion": s.id, "cuenta": cuenta})

  quien = email or cid
  datos = {"cliente_id": cid, "email": email, "canceladas": canceladas, "pendientes": pendientes}
  if canceladas:
    lista = ", ".join(f"{c['suscripcion']} ({c['cuenta']})" for c in canceladas)
    _alerta("Cuenta eliminada: se canceló su cobro automático",
            f"{quien} eliminó su cuenta y se canceló en Stripe: {lista}. Si tiene una factura abierta, anúlala.", datos)
  if pendientes:
    lista = ", ".join(f"{p['suscripcion']} ({p['cuenta']}: {p['razon']})" for p in pendientes)
    _alerta("Cuenta eliminada con cobro automático: revisar",
            f"{quien} ya no tiene ficha pero Stripe le puede seguir cobrando: {lista}. Revísalo y cancela a mano.", datos)
  supabase.table("actividad_log").insert({
    "tipo": "baja_stripe", "tabla": "clientes", "accion": "UPDATE",
    "descripcion": f"Baja de {quien}: {len(canceladas)} suscripción(es) cancelada(s), {len(pendientes)} por revisar",
    "metadata": datos,
  }).execute()


def revisar_bajas():
  global _historial_revisado
  ahora = datetime.now(timezone.utc)
  hasta = ahora - ESPERA
  desde = max(REPORTA_DESDE, ahora - timedelta(days=3)) if _historial_revisado else REPORTA_DESDE
  nuevas = [b for b in _bajas(desde, hasta) if not _ya_revisada(b["id"])]
  masivo = sum(b["fecha"] >= CANCELA_DESDE for b in nuevas) > MASIVO
  fallas = 0
  for b in nuevas:
    antigua = b["fecha"] < CANCELA_DESDE
    try:
      _atender(b, puede_cancelar=not antigua and not masivo,
               motivo_no="baja anterior a esta revisión" if antigua else "muchas bajas juntas")
    except Exception as e:
      fallas += 1
      print(f"💥 baja {b['id']}: {e}")
  if not fallas:
    _historial_revisado = True
