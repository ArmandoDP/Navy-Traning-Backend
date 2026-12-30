# routers/stripe_pagos.py  →  prefijo /stripe
import os
import stripe
from datetime import date, datetime, timedelta, timezone
from fastapi  import APIRouter, HTTPException, Request
from fastapi.responses import RedirectResponse, HTMLResponse
from services.supabase   import supabase
from services.auth_app   import autorizar_cliente, staff_de_sesion
from services.email      import enviar_comprobante_compra
from services import stripe_service as ss
from services.stripe_cuentas import (
  PRINCIPAL, CUENTAS, normal, usar_cuenta, fijar_cuenta, cuenta_actual, secreto_webhook, recuperar_en_cuentas,
)
from services.stripe_activacion import (
  _uno, CDMX, activar_paquete, marcar_penalizacion_pagada, registrar_oxxo_pendiente,
  marcar_pago_fallido, push_cliente, correo_simple, membresia_activa, asegurar_cliente, nombre_sucursal,
)

router = APIRouter()


def _error(e: Exception):
  if isinstance(e, HTTPException):
    raise e
  if isinstance(e, ValueError):
    raise HTTPException(status_code=400, detail=str(e))
  if isinstance(e, stripe.error.StripeError):
    raise HTTPException(status_code=400, detail=e.user_message or "Error con Stripe")
  print("Error Stripe:", repr(e))
  raise HTTPException(status_code=500, detail="Error procesando el pago")


# ─── Checkouts (app y CRM) ───────────────────────────────────────────────────
@router.post("/checkout")
async def crear_checkout(request: Request):
  b = await request.json()
  autorizar_cliente(request, b.get("cliente_id"))
  try:
    return ss.checkout_paquete(b["cliente_id"], b["paquete_id"], b.get("sucursal_id"), b.get("origen", "app"))
  except Exception as e:
    _error(e)


@router.post("/penalizacion/checkout")
async def checkout_penalizacion(request: Request):
  b = await request.json()
  pen = _uno("penalizaciones_noshow", "cliente_id", id=b.get("penalizacion_id"))
  if not pen:
    raise HTTPException(status_code=404, detail="Penalización no encontrada")
  autorizar_cliente(request, pen["cliente_id"])
  try:
    return ss.checkout_penalizacion(b["penalizacion_id"], b.get("origen", "app"))
  except Exception as e:
    _error(e)


@router.post("/penalizacion/cobrar")
async def cobrar_penalizacion(request: Request):
  """Pagar la penalización con la tarjeta guardada, en un toque."""
  b = await request.json()
  pen = _uno("penalizaciones_noshow", "cliente_id", id=b.get("penalizacion_id"))
  if not pen:
    raise HTTPException(status_code=404, detail="Penalización no encontrada")
  autorizar_cliente(request, pen["cliente_id"])
  res = await ss.cobrar_penalizacion_automatica(b["penalizacion_id"])
  if not res.get("ok"):
    raise HTTPException(status_code=402, detail=res.get("mensaje") or "No se pudo cobrar")
  return {"ok": True, "metodo": res.get("metodo")}


@router.post("/setup")
async def agregar_tarjeta(request: Request):
  b = await request.json()
  autorizar_cliente(request, b.get("cliente_id"))
  try:
    return ss.checkout_agregar_tarjeta(b["cliente_id"], b.get("origen", "app"))
  except Exception as e:
    _error(e)


# ─── Formulario nativo de la app ─────────────────────────────────────────────
@router.post("/hoja/paquete")
async def hoja_paquete(request: Request):
  b = await request.json()
  autorizar_cliente(request, b.get("cliente_id"))
  try:
    return ss.hoja_paquete(b["cliente_id"], b["paquete_id"], b.get("sucursal_id"), b.get("origen", "app"))
  except Exception as e:
    _error(e)


@router.post("/hoja/penalizacion")
async def hoja_penalizacion(request: Request):
  b = await request.json()
  pen = _uno("penalizaciones_noshow", "cliente_id", id=b.get("penalizacion_id"))
  if not pen:
    raise HTTPException(status_code=404, detail="Penalización no encontrada")
  autorizar_cliente(request, pen["cliente_id"])
  try:
    return ss.hoja_penalizacion(b["penalizacion_id"])
  except Exception as e:
    _error(e)


@router.post("/hoja/tarjeta")
async def hoja_tarjeta(request: Request):
  b = await request.json()
  autorizar_cliente(request, b.get("cliente_id"))
  try:
    return ss.hoja_tarjeta(b["cliente_id"])
  except Exception as e:
    _error(e)


@router.get("/pi/{intent_id}")
async def estado_pago(intent_id: str, cuenta: str | None = None):
  """La app lo consulta después del formulario nativo (con ?cuenta= si la sabe; si no, se busca)."""
  try:
    pi, encontrada = recuperar_en_cuentas(stripe.PaymentIntent.retrieve, intent_id, cuenta=cuenta)
    fijar_cuenta(encontrada)
  except stripe.error.InvalidRequestError:
    raise HTTPException(status_code=404, detail="Pago no encontrado")
  meta  = dict(pi.metadata or {})
  monto = (pi.amount or 0) / 100

  if pi.status == "succeeded":
    if pi.invoice:
      activado = bool(_uno("pagos", "id", stripe_invoice_id=pi.invoice))
    elif meta.get("tipo") == "penalizacion":
      activado = (_uno("penalizaciones_noshow", "estatus", id=meta.get("penalizacion_id")) or {}).get("estatus") == "Pagado"
    else:
      activado = bool(_uno("pagos", "id", stripe_payment_intent_id=pi.id, estatus="Completado"))
    return {"estado": "pagado", "activado": activado, "monto": monto}

  oxxo = ((pi.get("next_action") or {}).get("oxxo_display_details") or {})
  if oxxo.get("hosted_voucher_url"):
    if meta.get("cliente_id"):
      await registrar_oxxo_pendiente(
        payment_intent_id=pi.id, cliente_id=meta["cliente_id"], monto=monto,
        concepto="Penalización No Show" if meta.get("tipo") == "penalizacion" else "Compra de paquete (OXXO)",
        sucursal_id=meta.get("sucursal_id"), voucher_url=oxxo["hosted_voucher_url"], metadata=meta)
    return {"estado": "pendiente_oxxo", "voucher_url": oxxo["hosted_voucher_url"], "monto": monto}

  if pi.status == "processing":
    return {"estado": "pagado", "activado": False, "monto": monto}
  if pi.status in ("requires_payment_method", "canceled"):
    return {"estado": "fallido", "monto": monto}
  return {"estado": "abierta", "monto": monto}


# ─── Tarjetas guardadas ──────────────────────────────────────────────────────
@router.get("/metodos/{cliente_id}")
async def metodos(cliente_id: str, request: Request):
  autorizar_cliente(request, cliente_id)
  try:
    return {"metodos": ss.listar_tarjetas(cliente_id)}
  except Exception as e:
    _error(e)


@router.post("/metodos/principal")
async def metodo_principal(request: Request):
  b = await request.json()
  autorizar_cliente(request, b.get("cliente_id"))
  try:
    ss.hacer_principal(b["cliente_id"], b["payment_method_id"])
    return {"ok": True}
  except Exception as e:
    _error(e)


@router.delete("/metodos/{cliente_id}/{payment_method_id}")
async def eliminar_metodo(cliente_id: str, payment_method_id: str, request: Request):
  autorizar_cliente(request, cliente_id)
  try:
    ss.eliminar_tarjeta(cliente_id, payment_method_id)
    return {"ok": True}
  except Exception as e:
    _error(e)


# ─── Cobro a tarjeta guardada desde el CRM (The Galley y otros) ──────────────
@router.post("/cobrar-tarjeta")
async def cobrar_tarjeta(request: Request):
  """Cobra a la tarjeta guardada del cliente (The Galley y cargos directos).
  Regla: si Stripe cobró, el pago QUEDA registrado pase lo que pase, y la venta se marca Completada aquí mismo."""
  staff = staff_de_sesion(request)
  b = await request.json()
  cliente_id = b.get("cliente_id")
  monto      = float(b.get("monto") or 0)
  concepto   = b.get("concepto") or "Compra The Galley"
  venta_id   = b.get("venta_id")
  if not cliente_id or monto <= 0:
    raise HTTPException(status_code=400, detail="cliente_id y monto son requeridos")

  cli = _uno("clientes", "id, nombre_completo, email, sucursal_id", id=cliente_id)
  if not cli:
    raise HTTPException(status_code=404, detail="Cliente no encontrado")
  sucursal_id = b.get("sucursal_id") or cli.get("sucursal_id")
  quien = " ".join(f"{staff.get('nombre') or ''} {staff.get('primer_apellido') or ''}".split())

  # 1. Cobrar. Un error de Stripe aquí significa que NO se cobró (tarjeta vencida, sin tarjeta, etc.)
  try:
    res = ss.cobrar_tarjeta_guardada(cliente_id, monto, concepto,
      {"tipo": "cargo_directo", "cliente_id": cliente_id, "staff_id": staff.get("id"),
       "venta_id": venta_id, "concepto": concepto, "sucursal_id": sucursal_id})
  except stripe.error.StripeError as e:
    raise HTTPException(status_code=402, detail=getattr(e, "user_message", None) or str(e) or "La tarjeta no se pudo cobrar")
  res = res or {}

  # 2. Registrar el pago. Si Stripe cobró, esto NO puede perderse.
  fila_pago = {}
  pago = {
    "cliente_id": cliente_id, "sucursal_id": sucursal_id, "monto": monto,
    "estatus": "Completado" if res.get("ok") else "Fallido",
    "metodo_pago": res.get("metodo") or "Tarjeta guardada", "canal": "Stripe", "concepto": concepto,
    "fecha_pago": datetime.now(CDMX).isoformat(), "stripe_payment_intent_id": res.get("payment_intent_id"),
    "metadata": {"venta_id": venta_id, "staff_id": staff.get("id")},
    "stripe_cuenta": res.get("cuenta") or PRINCIPAL,
  }
  try:
    fila_pago = (supabase.table("pagos").insert({**pago, "receipt_url": res.get("receipt_url"), "comision": res.get("comision")})
                 .execute().data or [{}])[0]
  except Exception as e1:
    print(f"💥 cobrar-tarjeta: no se guardó el pago completo ({e1}); se intenta el registro sencillo")
    try:
      fila_pago = (supabase.table("pagos").insert(pago).execute().data or [{}])[0]
    except Exception as e2:
      print(f"💥💥 cobrar-tarjeta: PAGO SIN REGISTRAR · {res.get('payment_intent_id')} · {e2}")
      try:
        supabase.table("actividad_log").insert({
          "tipo": "pago_sin_registrar", "tabla": "pagos", "accion": "INSERT", "sucursal_id": sucursal_id, "staff_id": staff.get("id"),
          "descripcion": f"⚠️ Stripe {'cobró' if res.get('ok') else 'intentó cobrar'} ${monto:,.2f} a {cli['nombre_completo']} pero el pago no se pudo registrar: revisar",
          "metadata": {"cliente_id": cliente_id, "monto": monto, "concepto": concepto, "venta_id": venta_id,
                       "payment_intent_id": res.get("payment_intent_id"), "error": str(e2)[:300]},
        }).execute()
      except Exception:
        pass

  # 3. Actividad (si falla, no tumba el cobro)
  try:
    supabase.table("actividad_log").insert({
      "tipo":        "cargo_tarjeta" if res.get("ok") else "cargo_tarjeta_fallido",
      "descripcion": f"{quien} {'cobró' if res.get('ok') else 'intentó cobrar'} ${monto:,.2f} a {cli['nombre_completo']} ({concepto})",
      "tabla": "pagos", "accion": "INSERT", "sucursal_id": sucursal_id, "staff_id": staff.get("id"),
      "metadata": {"cliente_id": cliente_id, "monto": monto, "concepto": concepto, "venta_id": venta_id,
                   "metodo": res.get("metodo"), "error": res.get("mensaje"), "payment_intent_id": res.get("payment_intent_id")},
    }).execute()
  except Exception as e:
    print("cobrar-tarjeta actividad:", e)

  if not res.get("ok"):
    raise HTTPException(status_code=402, detail=res.get("mensaje") or "No se pudo cobrar")

  # 4. La venta queda Completada aquí mismo (aunque el CRM pierda la respuesta por internet)
  if venta_id:
    try:
      supabase.table("ventas").update({"estatus": "Completada"}).eq("id", venta_id).execute()
    except Exception as e:
      print("cobrar-tarjeta venta:", e)

  # 5. Comprobante y notificación (si fallan, el cobro ya está hecho y registrado)
  try:
    await enviar_comprobante_compra(
      email=cli.get("email"), nombre=cli.get("nombre_completo"), monto=monto,
      metodo_pago=res.get("metodo"), folio=fila_pago.get("folio") or (res.get("payment_intent_id") or "")[-12:].upper(), concepto=concepto,
      sucursal_nombre=nombre_sucursal(cli.get("sucursal_id")),
    )
  except Exception as e:
    print("Error comprobante cargo directo:", e)
  try:
    await push_cliente(cliente_id, "🧾 Compra registrada",
      f"Se cobraron ${monto:,.2f} a tu {res.get('metodo')} por {concepto}. Te enviamos tu comprobante.",
      {"tipo": "cargo_tarjeta", "pago_id": fila_pago.get("id")})
  except Exception as e:
    print("Push cargo directo:", e)
  return {"ok": True, "metodo": res.get("metodo"), "receipt_url": res.get("receipt_url"), "registrado": bool(fila_pago.get("id"))}


# ─── Links de pago para nuevos clientes (CRM) ────────────────────────────────
@router.post("/links")
async def crear_link(request: Request):
  staff = staff_de_sesion(request)
  b = await request.json()
  if not b.get("paquete_id") or not b.get("sucursal_id"):
    raise HTTPException(status_code=400, detail="Elige paquete y sucursal")
  try:
    link = ss.crear_link_pago(b["paquete_id"], b["sucursal_id"], staff.get("id"))
  except Exception as e:
    _error(e)
  quien = " ".join(f"{staff.get('nombre') or ''} {staff.get('primer_apellido') or ''}".split())
  supabase.table("actividad_log").insert({
    "tipo":        "link_pago_creado",
    "descripcion": f"{quien} creó un link de pago de {link['paquete']} por ${float(link['monto']):,.2f}",
    "tabla":       "links_pago",
    "accion":      "INSERT",
    "metadata":    {"link_id": link["id"], "url": link["url"], "paquete_id": b["paquete_id"]},
    "sucursal_id": b["sucursal_id"],
    "staff_id":    staff.get("id"),
  }).execute()
  return link


@router.get("/links")
async def listar_links(request: Request, sucursal_id: str | None = None):
  staff_de_sesion(request)
  q = supabase.table("links_pago")\
    .select("*, paquetes(nombre), sucursales(nombre), staff(nombre, primer_apellido)")\
    .eq("activo", True).order("created_at", desc=True).limit(50)
  if sucursal_id:
    q = q.eq("sucursal_id", sucursal_id)
  return {"links": q.execute().data or []}


@router.post("/links/{link_id}/desactivar")
async def desactivar_link(link_id: str, request: Request):
  staff_de_sesion(request)
  try:
    ss.desactivar_link(link_id)
    return {"ok": True}
  except Exception as e:
    _error(e)


# ─── Estado de un checkout (la app lo consulta al volver del pago) ──────────
@router.get("/sesion/{session_id}")
async def estado_sesion(session_id: str, cuenta: str | None = None):
  try:
    s, encontrada = recuperar_en_cuentas(stripe.checkout.Session.retrieve, session_id, expand=["payment_intent"], cuenta=cuenta)
    fijar_cuenta(encontrada)
  except stripe.error.InvalidRequestError:
    raise HTTPException(status_code=404, detail="Sesión no encontrada")
  monto = (s.amount_total or 0) / 100

  if s.status == "expired":
    return {"estado": "cancelado", "monto": monto}

  if s.mode == "setup":
    return {"estado": "tarjeta_agregada" if s.status == "complete" else "abierta", "activado": s.status == "complete"}

  if s.mode == "subscription":
    if s.status != "complete":
      return {"estado": "abierta", "monto": monto}
    sub = stripe.Subscription.retrieve(s.subscription)
    if sub.status == "trialing":
      inicio = datetime.fromtimestamp(sub.trial_end, CDMX).date().isoformat()
      return {"estado": "programada", "activado": True, "inicio": inicio, "monto": monto}
    activado = bool(sub.latest_invoice and _uno("pagos", "id", stripe_invoice_id=sub.latest_invoice))
    return {"estado": "pagado", "activado": activado, "monto": monto}

  if s.payment_status == "paid":
    p = _uno("pagos", "estatus", stripe_checkout_session_id=s.id)
    pen_ok = (s.metadata or {}).get("tipo") == "penalizacion" and \
      (_uno("penalizaciones_noshow", "estatus", id=(s.metadata or {}).get("penalizacion_id")) or {}).get("estatus") == "Pagado"
    return {"estado": "pagado", "activado": bool(p and p.get("estatus") == "Completado") or pen_ok, "monto": monto}

  pi = s.payment_intent
  oxxo = ((pi.get("next_action") or {}).get("oxxo_display_details") or {}) if pi else {}
  if oxxo.get("hosted_voucher_url"):
    return {"estado": "pendiente_oxxo", "voucher_url": oxxo["hosted_voucher_url"],
            "expira": oxxo.get("expires_after"), "monto": monto}

  return {"estado": "abierta" if s.status == "open" else "fallido", "monto": monto}


# ─── Link para registrar tarjeta sin cobrar hoy (migraciones / preventas) ─────
def _pagina(titulo: str, texto: str) -> str:
  return f"""<!doctype html><html lang="es"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Navy Training Center</title></head><body style="margin:0;font-family:system-ui,sans-serif;background:#F4F5F7;display:grid;place-items:center;min-height:100vh">
<div style="max-width:420px;margin:24px;background:#fff;border-radius:20px;padding:32px;text-align:center;box-shadow:0 10px 30px rgba(0,0,0,.08)">
<p style="font-weight:900;letter-spacing:.2em;color:#171B24;margin:0 0 16px">NAVY</p>
<h1 style="font-size:22px;color:#171B24;margin:0 0 10px">{titulo}</h1><p style="color:#4B5563;line-height:1.5;margin:0">{texto}</p></div></body></html>"""


@router.get("/registrar-tarjeta/{token}")
async def registrar_tarjeta(token: str):
  """Abre un Checkout que solo guarda la tarjeta y programa el primer cobro (no cobra hoy)."""
  d = ss.leer_link_tarjeta(token)
  if not d or d["cuenta"] not in CUENTAS:
    return HTMLResponse(_pagina("Link no válido", "Revisa que lo hayas copiado completo o escríbenos por WhatsApp."), status_code=400)
  try:
    with usar_cuenta(d["cuenta"]):
      url = ss.checkout_programado(d["cliente_id"], d["paquete_id"], d["primer_cobro"], d["sucursal_id"])
  except ValueError as e:
    return HTMLResponse(_pagina("Navy Training Center", str(e)))
  except Exception as e:
    print("registrar-tarjeta:", repr(e))
    return HTMLResponse(_pagina("Algo salió mal", "No pudimos abrir el registro de tu tarjeta. Intenta en unos minutos o escríbenos por WhatsApp."), status_code=500)
  return RedirectResponse(url, status_code=303)


def _cancelar_en_otras_cuentas(cliente_id: str, cuenta_nueva: str):
  """Migración: cuando ya quedó su suscripción en la cuenta nueva, se cancela la vieja (Condesa) sin cobrar ni
  reembolsar, y se borran sus facturas en borrador."""
  if normal(cuenta_nueva) == PRINCIPAL:
    return
  cli = _uno("clientes", "id, email, stripe_customer_id", id=cliente_id) or {}
  with usar_cuenta(PRINCIPAL):
    ids = {cli.get("stripe_customer_id")}
    if cli.get("email"):
      ids |= {c.id for c in stripe.Customer.list(email=cli["email"], limit=10).data}
    for cus in filter(None, ids):
      for sub in stripe.Subscription.list(customer=cus, status="all", limit=20).data:
        dueno = (sub.metadata or {}).get("cliente_id")
        if sub.status in ("canceled", "incomplete_expired") or (dueno and dueno != cliente_id):
          continue
        for inv in stripe.Invoice.list(subscription=sub.id, status="draft", limit=20).data:
          stripe.Invoice.delete(inv.id)
        stripe.Subscription.cancel(sub.id, invoice_now=False, prorate=False)
        print(f"🗑  Migración: cancelada en Condesa {sub.id} de {cli.get('email')}")


# ─── Webhook: la única fuente de verdad ──────────────────────────────────────
@router.post("/webhook")
async def webhook(request: Request):
  """Webhook de la cuenta principal (la de siempre)."""
  return await _recibir(request, PRINCIPAL)


@router.post("/webhook/{cuenta}")
async def webhook_cuenta(cuenta: str, request: Request):
  """Webhook de la cuenta de una sucursal: /stripe/webhook/interlomas-studio, /stripe/webhook/lomas, ..."""
  cuenta = cuenta.strip().lower()
  if cuenta not in CUENTAS:
    raise HTTPException(status_code=404, detail="Cuenta desconocida")
  if not secreto_webhook(cuenta):
    raise HTTPException(status_code=503, detail=f"Falta STRIPE_WH_{CUENTAS[cuenta]} en el servidor")
  cuenta = normal(cuenta)             # condesa = la cuenta de siempre
  with usar_cuenta(cuenta):           # todo lo que pase con este evento, en la cuenta de esa sucursal
    return await _recibir(request, cuenta)


async def _recibir(request: Request, cuenta: str):
  payload = await request.body()
  try:
    event = stripe.Webhook.construct_event(payload, request.headers.get("stripe-signature"), secreto_webhook(cuenta))
  except Exception as e:
    raise HTTPException(status_code=400, detail=f"Firma inválida: {e}")

  try:
    supabase.table("stripe_eventos").insert({"id": event["id"], "tipo": event["type"]}).execute()
  except Exception:
    return {"ok": True, "duplicado": True}

  try:
    await _procesar(event)
  except Exception as e:
    print(f"❌ Error procesando {event['type']} {event['id']}: {repr(e)}")
    supabase.table("stripe_eventos").delete().eq("id", event["id"]).execute()  # Stripe lo reintenta
    raise HTTPException(status_code=500, detail="Error procesando evento")
  return {"ok": True}


async def _procesar(event):
  tipo = event["type"]
  obj  = event["data"]["object"]
  print(f"🔔 Stripe {tipo} {obj.get('id')}")

  if tipo.startswith("checkout.session."):
    s = stripe.checkout.Session.retrieve(obj["id"], expand=["payment_intent.latest_charge"])
    meta = dict(s.metadata or {})
    if s.get("payment_link") and not meta.get("cliente_id"):
      # Link de pago que nadie terminó de pagar (expiró o falló): no hay cliente que crear ni nada que registrar.
      # Antes intentaba dar de alta a un cliente sin correo, tronaba con 500 y Stripe lo reintentaba por días.
      if tipo in ("checkout.session.expired", "checkout.session.async_payment_failed"):
        print(f"ℹ️ Link de pago sin terminar ({tipo}) {s.id}: se ignora")
        return
      meta = await _meta_desde_link(s, contar_uso=(tipo == "checkout.session.completed"))

    # Cobro enviado desde recepción: queda como pagado (recepción lo ve en vivo)
    if meta.get("solicitud_id") and s.payment_status in ("paid", "no_payment_required") \
       and tipo in ("checkout.session.completed", "checkout.session.async_payment_succeeded"):
      from routers.cobros import marcar_solicitud_pagada
      marcar_solicitud_pagada(meta["solicitud_id"])

    if s.mode == "setup":
      if tipo == "checkout.session.completed":
        await _tarjeta_agregada(s, meta)
      return

    if s.mode == "subscription":
      if tipo == "checkout.session.completed":
        await _suscripcion_creada(s, meta)
      return

    if meta.get("tipo") == "galley":           # pedido de The Galley desde la app
      from routers.galley_app import confirmar_pago_checkout, cancelar_pedido_expirado
      if tipo == "checkout.session.expired":
        cancelar_pedido_expirado(s)
      elif s.payment_status == "paid":
        await confirmar_pago_checkout(s)
      return

    if tipo == "checkout.session.expired":
      marcar_pago_fallido(s.id, "Expirado")
      return
    if tipo == "checkout.session.async_payment_failed":
      marcar_pago_fallido(s.id)
      if meta.get("cliente_id"):
        await push_cliente(meta["cliente_id"], "Tu ficha OXXO venció",
          "No se registró el pago a tiempo. Puedes generar una nueva desde la app.", {"tipo": "oxxo_vencido"})
      return

    if s.payment_status == "paid":
      await _pago_unico(s, meta)
    elif tipo == "checkout.session.completed" and meta.get("cliente_id"):
      pi = s.payment_intent
      oxxo = ((pi.get("next_action") or {}).get("oxxo_display_details") or {}) if pi else {}
      await registrar_oxxo_pendiente(
        session_id=s.id, cliente_id=meta.get("cliente_id"), monto=(s.amount_total or 0) / 100,
        concepto="Penalización No Show" if meta.get("tipo") == "penalizacion" else "Compra de paquete (OXXO)",
        sucursal_id=meta.get("sucursal_id"), voucher_url=oxxo.get("hosted_voucher_url"), metadata=meta)
    return

  if tipo == "payment_intent.succeeded":
    # Si antes falló con otra tarjeta y al final sí pasó (el cliente lo reintentó en la app), ya no es un pago fallido
    _quitar_fallido_de_compra(obj["id"])
    await _pi_exitoso(stripe.PaymentIntent.retrieve(obj["id"], expand=["latest_charge"]))
    return
  if tipo == "payment_intent.payment_failed":
    pi_meta = dict(obj.get("metadata") or {})
    if pi_meta.get("flujo") == "sheet":
      supabase.table("pagos").update({"estatus": "Fallido"})\
        .eq("stripe_payment_intent_id", obj["id"]).eq("estatus", "Pendiente").execute()
    # Compras de la app y cobros del CRM con tarjeta guardada (las renovaciones se registran en invoice.payment_failed)
    if pi_meta.get("cliente_id") and not obj.get("invoice"):
      err = obj.get("last_payment_error") or {}
      _registrar_fallido(
        cliente_id=pi_meta["cliente_id"], monto=(obj.get("amount") or 0) / 100,
        concepto=obj.get("description") or ("Penalización No Show" if pi_meta.get("tipo") == "penalizacion" else pi_meta.get("concepto") or "Compra"),
        sucursal_id=pi_meta.get("sucursal_id"), motivo=_motivo_fallo(err), pi_id=obj["id"],
        origen="compra" if pi_meta.get("flujo") == "sheet" else "cargo")
    return
  if tipo == "setup_intent.succeeded":
    await _setup_exitoso(stripe.SetupIntent.retrieve(obj["id"]))
    return

  if tipo == "invoice.paid":
    if obj.get("billing_reason") == "subscription_create":   # la compra falló y luego sí pasó: no es pago fallido
      try:
        supabase.table("pagos").delete().eq("stripe_invoice_id", obj["id"]).eq("estatus", "Fallido")\
          .contains("metadata", {"origen_fallo": "compra"}).execute()
      except Exception as e:
        print("pago fallido (quitar):", e)
    await _factura_pagada(stripe.Invoice.retrieve(obj["id"], expand=["subscription", "charge"]))
  elif tipo == "invoice.payment_failed":
    await _factura_fallida(stripe.Invoice.retrieve(obj["id"], expand=["subscription"]))
  elif tipo == "customer.subscription.deleted":
    _suscripcion_cancelada(obj["id"])
  elif tipo == "charge.refunded":
    _reembolso(obj)


async def _pago_unico(s, meta):
  if not meta.get("cliente_id") or (meta.get("tipo") == "paquete" and not meta.get("paquete_id")):
    print(f"⚠️ Pago {s.id} sin datos de Navy (¿link manual de Stripe?) — se ignora")
    return
  pi = s.payment_intent
  ch = pi.latest_charge if pi else None
  metodo = ss.etiqueta_metodo(ch)
  if meta.get("tipo") == "penalizacion":
    pen = _uno("penalizaciones_noshow", "id, cliente_id, monto, clase_id, estatus", id=meta.get("penalizacion_id"))
    if pen and pen.get("estatus") != "Pagado":
      await marcar_penalizacion_pagada(pen, pi.id if pi else None, ch.receipt_url if ch else None, metodo,
                                       session_id=s.id, comision=ss.comision_de(ch))
      await push_cliente(pen["cliente_id"], "✅ Pago recibido",
        "Tu penalización quedó liquidada. Ya puedes seguir reservando.", {"tipo": "penalizacion_pagada"})
    return
  await activar_paquete(
    cliente_id=meta["cliente_id"], paquete_id=meta["paquete_id"], monto=(s.amount_total or 0) / 100,
    sucursal_id=meta.get("sucursal_id"), metodo=metodo, origen=meta.get("origen", "app"),
    session_id=s.id, payment_intent_id=pi.id if pi else None, receipt_url=ch.receipt_url if ch else None,
    comision=ss.comision_de(ch),
  )


async def _tarjeta_agregada(s, meta):
  si = stripe.SetupIntent.retrieve(s.setup_intent)
  if si.payment_method:
    stripe.Customer.modify(s.customer, invoice_settings={"default_payment_method": si.payment_method})
  if meta.get("cliente_id"):
    from services.tarjetas import actualizar_tarjeta
    actualizar_tarjeta(meta["cliente_id"])
    await push_cliente(meta["cliente_id"], "💳 Tarjeta agregada",
      "Quedó como tu tarjeta principal para renovaciones y compras.", {"tipo": "tarjeta_agregada"})


async def _suscripcion_creada(s, meta):
  sub = stripe.Subscription.retrieve(s.subscription)
  cliente_id = meta.get("cliente_id")
  if not cliente_id:
    return
  supabase.table("clientes").update({"stripe_subscription_id": sub.id, "stripe_subscription_cuenta": cuenta_actual()}).eq("id", cliente_id).execute()
  if sub.status == "trialing":
    # Ya tenía plan activo: la suscripción cubre la siguiente renovación
    memb = membresia_activa(cliente_id)
    if not memb and meta.get("paquete_id"):
      # Preventa: su membresía todavía no arranca (pausada hasta la apertura)
      memb = (supabase.table("membresias").select("id").eq("cliente_id", cliente_id).eq("paquete_id", meta["paquete_id"])
              .neq("estatus", "Cancelada").order("fecha_fin", desc=True).limit(1).execute().data or [None])[0]
    if memb:
      supabase.table("membresias").update({"stripe_subscription_id": sub.id, "renovacion_cancelada": False, "stripe_cuenta": cuenta_actual()})\
        .eq("id", memb["id"]).execute()
    if meta.get("origen") == "migracion":
      try:
        _cancelar_en_otras_cuentas(cliente_id, cuenta_actual())
      except Exception as e:
        print(f"⚠️ Migración {cliente_id}: no se pudo cancelar la suscripción vieja: {e!r}")
    inicio = datetime.fromtimestamp(sub.trial_end, CDMX).strftime("%d/%m/%Y")
    await push_cliente(cliente_id, "🔄 ¡Listo! Renovación activada",
      f"Tu plan se renovará automáticamente el {inicio}. No se te cobra nada hoy.", {"tipo": "renovacion_activada"})


def _id_cliente_stripe(inv) -> str | None:
  cus = inv.customer
  return cus if isinstance(cus, str) else getattr(cus, "id", None)


def _identificar_suscripcion(inv, sub) -> dict | None:
  """Renovación de una suscripción que nació fuera del CRM (formulario de Webflow) y no trae los datos de Navy.
  Se reconoce por el cliente de Stripe que ya quedó registrado en sus pagos o en su ficha, y solo si es UNA persona.
  Solo renovaciones (nunca una compra nueva). Deja los datos en la suscripción para que la siguiente ya llegue identificada."""
  try:
    if inv.billing_reason != "subscription_cycle":
      return None
    cus = _id_cliente_stripe(inv)
    if not cus:
      return None
    ids = set()
    for tabla, col, campo in (("pagos", "cliente_stripe_id", "cliente_id"), ("pagos", "stripe_customer_id", "cliente_id"),
                              ("clientes", "stripe_customer_id", "id")):
      for f in supabase.table(tabla).select(campo).eq(col, cus).limit(5).execute().data or []:
        ids.add(f.get(campo))
    ids.discard(None)
    if len(ids) != 1:
      return None
    cliente_id = ids.pop()
    m = (supabase.table("membresias").select("paquete_id, sucursal_id").eq("cliente_id", cliente_id)
         .neq("estatus", "Cancelada").not_.is_("paquete_id", "null").order("created_at", desc=True).limit(1).execute().data or [None])[0]
    if not m:
      return None
    meta = {"tipo": "paquete", "cliente_id": cliente_id, "paquete_id": m["paquete_id"], "origen": "renovacion"}
    if m.get("sucursal_id"):
      meta["sucursal_id"] = m["sucursal_id"]
    stripe.Subscription.modify(sub.id, metadata={**dict(sub.metadata or {}), **meta})
    print(f"🔗 Factura {inv.id}: suscripción {sub.id} reconocida por el cliente de Stripe {cus} → cliente {cliente_id}")
    return meta
  except Exception as e:
    print("No se pudo identificar la suscripción:", e)
    return None


def _alerta_cobro_sin_identificar(inv):
  print("Factura sin metadata de Navy:", inv.id)
  try:
    ya = supabase.table("alertas").select("id").eq("tipo", "cobro_sin_identificar").eq("metadata->>invoice_id", inv.id).limit(1).execute().data
    if ya:
      return
    supabase.table("alertas").insert({
      "tipo": "cobro_sin_identificar", "categoria": "operacion",
      "titulo": "Cobro de Stripe sin cliente identificado",
      "descripcion": f"Stripe cobró ${(inv.amount_paid or 0) / 100:,.0f} a {inv.customer_email or _id_cliente_stripe(inv)} "
                     f"y no se pudo ligar a un cliente del CRM (factura {inv.id}). Hay que registrar el pago y extender su plan a mano.",
      "metadata": {"invoice_id": inv.id, "stripe_customer": _id_cliente_stripe(inv), "email": inv.customer_email,
                   "monto": (inv.amount_paid or 0) / 100},
    }).execute()
  except Exception as e:
    print("No se pudo crear la alerta de cobro sin identificar:", e)


async def _factura_pagada(inv):
  sub = inv.subscription
  if not sub or (inv.amount_paid or 0) <= 0:
    return  # factura de $0 (periodo programado)
  meta = dict(sub.metadata or {})
  if not meta.get("cliente_id") and meta.get("tipo") == "link_nuevo":
    # Suscripción pagada con link: puede llegar antes que el checkout.session.completed
    cliente_id = await asegurar_cliente(
      email=inv.customer_email, nombre=inv.customer_name, telefono=inv.customer_phone,
      sucursal_id=meta.get("sucursal_id"), stripe_customer_id=inv.customer)
    meta = {**meta, "tipo": "paquete", "cliente_id": cliente_id, "origen": "link"}
    stripe.Subscription.modify(sub.id, metadata=meta)
  if not meta.get("cliente_id") or not meta.get("paquete_id"):
    meta = _identificar_suscripcion(inv, sub) or {}
    if not meta.get("cliente_id") or not meta.get("paquete_id"):
      _alerta_cobro_sin_identificar(inv)      # que no pase en silencio: queda una alerta para revisarlo
      return
  periodo_fin = inv.lines.data[0].period.end if inv.lines and inv.lines.data else None
  await activar_paquete(
    cliente_id=meta["cliente_id"], paquete_id=meta["paquete_id"], monto=inv.amount_paid / 100,
    sucursal_id=meta.get("sucursal_id"), metodo=ss.etiqueta_metodo(inv.charge),
    origen=meta.get("origen", "app"), invoice_id=inv.id, subscription_id=sub.id,
    payment_intent_id=inv.payment_intent if isinstance(inv.payment_intent, str) else None,
    receipt_url=inv.hosted_invoice_url,
    fecha_fin_stripe=datetime.fromtimestamp(periodo_fin, CDMX).date() if periodo_fin else None,
    es_renovacion=inv.billing_reason == "subscription_cycle",
    comision=ss.comision_de(inv.charge),
  )


async def _factura_fallida(inv):
  sub = inv.subscription
  meta = dict(sub.metadata or {}) if sub else {}
  cliente_id = meta.get("cliente_id")
  if not cliente_id:
    return

  # Que quede en la tabla de pagos como Fallido (Finanzas, Clientes y el reporte de Pagos fallidos leen de ahí)
  err = {}
  pi_id = inv.get("payment_intent") if isinstance(inv.get("payment_intent"), str) else (inv.get("payment_intent") or {}).get("id")
  if pi_id:
    try:
      err = stripe.PaymentIntent.retrieve(pi_id).get("last_payment_error") or {}
    except Exception:
      pass
  _registrar_fallido(
    cliente_id=cliente_id, monto=(inv.amount_due or 0) / 100,
    concepto=(sub.get("description") if sub else None) or "Renovación de plan",
    sucursal_id=meta.get("sucursal_id"), motivo=_motivo_fallo(err), pi_id=pi_id, invoice_id=inv.id,
    subscription_id=sub.id if sub else None, intentos=inv.attempt_count or 1,
    origen="compra" if inv.get("billing_reason") == "subscription_create" else "renovacion")
  cli = _uno("clientes", "nombre_completo, email", id=cliente_id) or {}
  nombre = (cli.get("nombre_completo") or "").split()[0] if cli.get("nombre_completo") else ""

  # Días de gracia: al primer intento fallido se dan 3 días más de acceso
  if (inv.attempt_count or 0) == 1:
    memb = membresia_activa(cliente_id)
    if memb:
      nueva = (date.fromisoformat(memb["fecha_fin"]) + timedelta(days=3)).isoformat()
      supabase.table("membresias").update({"fecha_fin": nueva}).eq("id", memb["id"]).execute()
      supabase.table("clientes").update({"fecha_venc_plan": nueva}).eq("id", cliente_id).execute()

  supabase.table("alertas").insert({
    "tipo":        "pago_fallido",
    "categoria":   "operacion",
    "titulo":      f"Renovación fallida — {cli.get('nombre_completo', '')}",
    "descripcion": f"Intento {inv.attempt_count} de cobro de la factura {inv.id}",
    "cliente_id":  cliente_id,
    "metadata":    {"invoice_id": inv.id, "subscription_id": sub.id if sub else None},
  }).execute()

  await push_cliente(cliente_id, "⚠️ No pudimos cobrar tu renovación",
    "Actualiza tu tarjeta en la app para no perder tu plan. Tienes 3 días.", {"tipo": "renovacion_fallida"})
  await correo_simple(cli.get("email"), nombre, "No pudimos cobrar tu renovación",
    "Intentamos renovar tu plan pero tu banco rechazó el cobro. Entra a la app, en <b>Perfil → Métodos de pago</b>, "
    "y actualiza tu tarjeta. Mantienes tu acceso 3 días mientras lo resuelves.")


# ─── Pagos fallidos: que queden en la tabla de pagos ─────────────────────────
MOTIVOS = {
  "insufficient_funds": "Fondos insuficientes", "expired_card": "Tarjeta vencida", "incorrect_cvc": "CVC incorrecto",
  "card_declined": "El banco rechazó el cobro", "generic_decline": "El banco rechazó el cobro",
  "do_not_honor": "El banco no autorizó el cobro", "lost_card": "Tarjeta reportada como perdida",
  "stolen_card": "Tarjeta reportada como robada", "fraudulent": "El banco lo marcó como sospechoso",
  "authentication_required": "El banco pidió autenticación (3D Secure) y no se completó",
  "processing_error": "Error del banco al procesar", "incorrect_number": "Número de tarjeta incorrecto",
  "card_not_supported": "La tarjeta no acepta este tipo de cobro", "currency_not_supported": "La tarjeta no acepta pesos",
  "pickup_card": "El banco pidió retener la tarjeta", "restricted_card": "Tarjeta restringida por el banco",
  "transaction_not_allowed": "El banco no permite este tipo de cobro", "try_again_later": "El banco pidió intentar más tarde",
  "withdrawal_count_limit_exceeded": "La tarjeta llegó a su límite", "card_velocity_exceeded": "La tarjeta llegó a su límite",
}


def _motivo_fallo(err) -> str:
  err = err or {}
  codigo = err.get("decline_code") or err.get("code") or ""
  return MOTIVOS.get(codigo) or (f"El banco rechazó el cobro ({codigo})" if codigo else "El banco rechazó el cobro")


def _registrar_fallido(cliente_id, monto, concepto, sucursal_id, motivo, pi_id=None, invoice_id=None,
                       subscription_id=None, intentos=1, origen="compra"):
  """Guarda (o pone al día) el pago fallido. Uno por factura o por intento de cobro: si Stripe lo reintenta,
  se actualiza el mismo renglón con el número de intentos y el último motivo."""
  try:
    if not sucursal_id:
      c = _uno("clientes", "sucursal_id", id=cliente_id) or {}
      sucursal_id = c.get("sucursal_id")
    q = supabase.table("pagos").select("id, intentos_cobro").eq("estatus", "Fallido")
    q = q.eq("stripe_invoice_id", invoice_id) if invoice_id else q.eq("stripe_payment_intent_id", pi_id)
    previo = (q.limit(1).execute().data or [None])[0] if (invoice_id or pi_id) else None
    if previo:
      supabase.table("pagos").update({
        "motivo_fallo": motivo, "intentos_cobro": max(int(intentos or 1), (previo.get("intentos_cobro") or 1) + (0 if invoice_id else 1)),
      }).eq("id", previo["id"]).execute()
      return
    supabase.table("pagos").insert({
      "cliente_id": cliente_id, "sucursal_id": sucursal_id, "monto": monto, "concepto": concepto,
      "estatus": "Fallido", "es_fallido": True, "motivo_fallo": motivo, "intentos_cobro": int(intentos or 1),
      "metodo_pago": "Tarjeta", "canal": "Stripe", "fecha_pago": datetime.now(CDMX).isoformat(),
      "stripe_payment_intent_id": pi_id, "stripe_invoice_id": invoice_id, "stripe_subscription_id": subscription_id,
      "stripe_cuenta": cuenta_actual(), "metadata": {"origen_fallo": origen},
    }).execute()
    print(f"❌ Pago fallido registrado: {concepto} ${monto:,.2f} · {motivo}")
  except Exception as e:
    print(f"💥 No se pudo registrar el pago fallido ({pi_id or invoice_id}): {e}")


def _quitar_fallido_de_compra(pi_id: str):
  """Una compra en la app que falló y luego pasó con el mismo intento: no se cuenta como pago fallido."""
  try:
    supabase.table("pagos").delete().eq("stripe_payment_intent_id", pi_id).eq("estatus", "Fallido")\
      .contains("metadata", {"origen_fallo": "compra"}).execute()
  except Exception as e:
    print("pago fallido (quitar):", e)


def _suscripcion_cancelada(sub_id: str):
  supabase.table("membresias").update({"renovacion_cancelada": True})\
    .eq("stripe_subscription_id", sub_id).eq("estatus", "Activa").execute()
  supabase.table("clientes").update({"stripe_subscription_id": None}).eq("stripe_subscription_id", sub_id).execute()


def _reembolso(charge):
  pi_id = charge.get("payment_intent")
  if not pi_id:
    return
  total = charge.get("amount_refunded", 0) >= charge.get("amount", 0)
  supabase.table("pagos").update({"estatus": "Reembolsado" if total else "Reembolso parcial"})\
    .eq("stripe_payment_intent_id", pi_id).execute()


async def _pi_exitoso(pi):
  """Pagos del formulario nativo. Los de Checkout, facturas y cargos directos se procesan en otro lado."""
  meta = dict(pi.metadata or {})
  if meta.get("flujo") != "sheet" or pi.invoice or not meta.get("cliente_id"):
    return
  ch = pi.latest_charge
  metodo = ss.etiqueta_metodo(ch)
  if meta.get("tipo") == "penalizacion":
    pen = _uno("penalizaciones_noshow", "id, cliente_id, monto, clase_id, estatus", id=meta.get("penalizacion_id"))
    if pen and pen.get("estatus") != "Pagado":
      await marcar_penalizacion_pagada(pen, pi.id, ch.receipt_url if ch else None, metodo, comision=ss.comision_de(ch))
      await push_cliente(pen["cliente_id"], "✅ Pago recibido",
        "Tu penalización quedó liquidada. Ya puedes seguir reservando.", {"tipo": "penalizacion_pagada"})
    return
  if meta.get("tipo") == "paquete":
    await activar_paquete(
      cliente_id=meta["cliente_id"], paquete_id=meta["paquete_id"], monto=(pi.amount or 0) / 100,
      sucursal_id=meta.get("sucursal_id"), metodo=metodo, origen=meta.get("origen", "app"),
      payment_intent_id=pi.id, receipt_url=ch.receipt_url if ch else None,
      comision=ss.comision_de(ch),
    )


async def _setup_exitoso(si):
  meta = dict(si.metadata or {})
  cliente_id = meta.get("cliente_id")
  if not cliente_id or not si.payment_method:
    return
  stripe.Customer.modify(si.customer, invoice_settings={"default_payment_method": si.payment_method})

  if meta.get("tipo") == "setup":
    from services.tarjetas import actualizar_tarjeta
    actualizar_tarjeta(cliente_id)
    await push_cliente(cliente_id, "💳 Tarjeta agregada",
      "Quedó como tu tarjeta principal para renovaciones y compras.", {"tipo": "tarjeta_agregada"})
    return

  if meta.get("tipo") == "suscripcion_programada":
    paq = _uno("paquetes", "id, nombre, vigencia_dias", id=meta.get("paquete_id"))
    if not paq:
      return
    sub = ss.crear_suscripcion(
      si.customer, paq, float(meta.get("monto") or 0),
      {**{k: v for k, v in meta.items() if k not in ("tipo", "trial_end")}, "tipo": "paquete"},
      trial_end=int(meta["trial_end"]), default_payment_method=si.payment_method,
    )
    supabase.table("clientes").update({"stripe_subscription_id": sub.id, "stripe_subscription_cuenta": cuenta_actual()}).eq("id", cliente_id).execute()
    memb = membresia_activa(cliente_id)
    if memb:
      supabase.table("membresias").update({"stripe_subscription_id": sub.id, "renovacion_cancelada": False, "stripe_cuenta": cuenta_actual()})\
        .eq("id", memb["id"]).execute()
    inicio = datetime.fromtimestamp(int(meta["trial_end"]), CDMX).strftime("%d/%m/%Y")
    await push_cliente(cliente_id, "🔄 ¡Listo! Renovación activada",
      f"Tu plan se renovará automáticamente el {inicio}. No se te cobra nada hoy.", {"tipo": "renovacion_activada"})


async def _meta_desde_link(s, contar_uso: bool) -> dict:
  """Pago hecho con un link de pago: identifica o crea al cliente y arma los datos de Navy."""
  link = stripe.PaymentLink.retrieve(s.payment_link)
  lm = dict(link.metadata or {})
  if lm.get("tipo") != "link_nuevo":
    return {}
  det = s.get("customer_details") or {}
  nombre = None
  for campo in (s.get("custom_fields") or []):
    if campo.get("key") == "nombre" and campo.get("text"):
      nombre = campo["text"].get("value")
  cliente_id = await asegurar_cliente(
    email=det.get("email"), nombre=nombre or det.get("name"), telefono=det.get("phone"),
    sucursal_id=lm.get("sucursal_id"), stripe_customer_id=s.get("customer"))

  meta = {**lm, "tipo": "paquete", "cliente_id": cliente_id, "origen": "link"}
  if s.mode == "subscription" and s.get("subscription"):
    stripe.Subscription.modify(s.subscription, metadata=meta)
  if contar_uso:
    fila = _uno("links_pago", "id, usos", stripe_payment_link_id=link.id)
    if fila:
      supabase.table("links_pago").update({"usos": (fila.get("usos") or 0) + 1}).eq("id", fila["id"]).execute()
  return meta