# routers/galley_app.py  →  prefijo /galley
# The Galley desde la app: menú por sucursal, pedido + pago (Stripe Checkout, igual que los planes en la app),
# estado del pedido y la cola del CRM (Nuevo → Preparando → Listo → Entregado).
#
# Reglas:
#  - El cobro va a la cuenta de Stripe de la sucursal donde se pide (no la del cliente).
#  - Precios y promociones se calculan AQUÍ, nunca se confía en lo que manda la app.
#  - Un pedido se da por pagado una sola vez (webhook y consulta de la app pueden llegar juntos).
import time
import stripe
from datetime import datetime, timedelta
from fastapi import APIRouter, HTTPException, Request
from services.supabase import supabase
from services.auth_app import autorizar_cliente, staff_de_sesion
from services import stripe_service as ss
from services import promociones as P
from services.stripe_cuentas import usar_cuenta, cuenta_actual, cuenta_de_sucursal
from services.stripe_activacion import _uno, CDMX, push_cliente, nombre_sucursal
from services.email import enviar_comprobante_galley

router = APIRouter()

MAX_POR_PRODUCTO = 20
ESTADOS = ["Nuevo", "Preparando", "Listo", "Entregado"]
SIGUIENTE = {"Nuevo": "Preparando", "Preparando": "Listo", "Listo": "Entregado"}
CAMPO_FECHA = {"Preparando": "preparando_at", "Listo": "listo_at", "Entregado": "entregado_at"}


def _ahora() -> str:
  return datetime.now(CDMX).isoformat()


# ─── Menú ─────────────────────────────────────────────────────────────────────
_cache_menu: dict = {}   # sucursal_id → (momento, productos)
TTL_MENU = 30


def _menu_base(sucursal_id: str) -> list[dict]:
  """Productos activos con precio activo en la sucursal, y si están agotados (solo productos simples)."""
  hit = _cache_menu.get(sucursal_id)
  if hit and time.time() - hit[0] < TTL_MENU:
    return hit[1]
  prods = supabase.table("productos")\
    .select("id, nombre, categoria, tipo, descripcion, imagen_url, producto_precios(precio_venta, sucursal_id, activo)")\
    .eq("activo", True).order("categoria").order("nombre").execute().data or []
  inv = supabase.table("inventario_productos").select("producto_id, stock_actual")\
    .eq("sucursal_id", sucursal_id).execute().data or []
  stock = {i["producto_id"]: float(i.get("stock_actual") or 0) for i in inv}

  out = []
  for p in prods:
    pp = next((x for x in (p.get("producto_precios") or [])
               if x.get("sucursal_id") == sucursal_id and x.get("activo") is not False), None)
    precio = float((pp or {}).get("precio_venta") or 0)
    if precio <= 0:
      continue   # no se vende en esta sucursal
    agotado = p.get("tipo") == "simple" and p["id"] in stock and stock[p["id"]] <= 0
    out.append({"id": p["id"], "nombre": p["nombre"], "categoria": p.get("categoria") or "Otros",
                "tipo": p.get("tipo"), "descripcion": p.get("descripcion"), "imagen_url": p.get("imagen_url"), "precio": precio,
                "agotado": agotado, "stock": stock.get(p["id"]) if p.get("tipo") == "simple" else None})
  _cache_menu[sucursal_id] = (time.time(), out)
  return out


def _con_promos(productos: list[dict], cliente_id: str | None, sucursal_id: str) -> list[dict]:
  cache, out = {}, []
  for p in productos:
    item = {k: v for k, v in p.items() if k != "stock"}
    try:
      promo = P.mejor_promocion(cliente_id, "producto", p["id"], sucursal_id, p["precio"], _cache=cache)
    except Exception as e:
      print("galley promo:", e)
      promo = None
    if promo and float(promo.get("precio_final") or p["precio"]) < p["precio"]:
      item.update(precio_original=p["precio"], precio=float(promo["precio_final"]),
                  promo_texto=promo.get("texto"), promocion_id=promo.get("promocion_id"))
    out.append(item)
  return out


@router.get("/menu")
def menu(sucursal_id: str, cliente_id: str | None = None):
  """Público (sin sesión). Con cliente_id, los precios ya traen sus promociones."""
  productos = _con_promos(_menu_base(sucursal_id), cliente_id, sucursal_id)
  categorias = []
  for p in productos:
    if p["categoria"] not in categorias:
      categorias.append(p["categoria"])
  return {"sucursal_id": sucursal_id, "sucursal": nombre_sucursal(sucursal_id),
          "categorias": categorias, "productos": productos}


# ─── Crear pedido + formulario de pago ───────────────────────────────────────
@router.post("/pedido")
async def crear_pedido(request: Request):
  """Body: {cliente_id, sucursal_id, items: [{producto_id, cantidad}], acepto: true}
  Crea la venta (Pendiente) y regresa la página de pago de Stripe (Checkout) en la cuenta de esa sucursal."""
  b = await request.json()
  cliente_id, sucursal_id = b.get("cliente_id"), b.get("sucursal_id")
  autorizar_cliente(request, cliente_id)
  if not sucursal_id:
    raise HTTPException(status_code=400, detail="Elige la sucursal de The Galley")
  if not b.get("acepto"):
    raise HTTPException(status_code=400, detail="Confirma la sucursal donde vas a recoger tu pedido")

  # Juntar cantidades por producto
  pedidos: dict[str, int] = {}
  for it in b.get("items") or []:
    pid, cant = it.get("producto_id"), int(it.get("cantidad") or 0)
    if pid and cant > 0:
      pedidos[pid] = min(MAX_POR_PRODUCTO, pedidos.get(pid, 0) + cant)
  if not pedidos:
    raise HTTPException(status_code=400, detail="Tu pedido está vacío")

  # Precios reales (sin caché: lo último de inventario) y promociones del cliente
  _cache_menu.pop(sucursal_id, None)
  menu_suc = {p["id"]: p for p in _con_promos(_menu_base(sucursal_id), cliente_id, sucursal_id)}
  base = {p["id"]: p for p in _menu_base(sucursal_id)}
  lineas = []
  for pid, cant in pedidos.items():
    p = menu_suc.get(pid)
    if not p:
      raise HTTPException(status_code=409, detail="Un producto de tu pedido ya no está disponible en esta sucursal. Revisa tu pedido.")
    stock = base[pid].get("stock")
    if p["agotado"] or (stock is not None and stock < cant):
      raise HTTPException(status_code=409, detail=f"Se acaba de agotar {p['nombre']}. Quítalo de tu pedido para continuar.")
    lineas.append({**p, "cantidad": cant, "subtotal": round(p["precio"] * cant, 2)})
  total = round(sum(l["subtotal"] for l in lineas), 2)
  if total < 10:
    raise HTTPException(status_code=400, detail="El pedido mínimo es de $10")

  # Pedidos suyos que se quedaron sin pagar hace rato: se cancelan (no se cobraron)
  try:
    limite = (datetime.now(CDMX) - timedelta(minutes=30)).isoformat()
    supabase.table("ventas").update({"estatus": "Cancelada"})\
      .eq("cliente_id", cliente_id).eq("origen", "app").eq("estatus", "Pendiente")\
      .is_("pagado_at", "null").lt("created_at", limite).execute()
  except Exception as e:
    print("galley limpiar pendientes:", e)

  venta = (supabase.table("ventas").insert({
    "sucursal_id": sucursal_id, "cliente_id": cliente_id, "total": total,
    "metodo_pago": "tarjeta", "estatus": "Pendiente", "origen": "app",
    "notas": "Pedido desde la app",
  }).execute().data or [None])[0]
  if not venta:
    raise HTTPException(status_code=500, detail="No se pudo crear tu pedido. Intenta de nuevo.")
  supabase.table("venta_items").insert([{
    "venta_id": venta["id"], "producto_id": l["id"], "cantidad": l["cantidad"],
    "precio_unitario": l["precio"], "subtotal": l["subtotal"],
  } for l in lineas]).execute()

  suc_nombre = nombre_sucursal(sucursal_id)
  cuenta = cuenta_de_sucursal(sucursal_id)
  ok_url, cancel_url = ss._urls("app")       # la misma página de regreso que las compras de planes en la app
  meta = ss._meta({"tipo": "galley", "venta_id": venta["id"], "cliente_id": cliente_id,
                   "sucursal_id": sucursal_id, "folio": venta.get("folio")})
  try:
    with usar_cuenta(cuenta):
      customer = ss.get_or_create_customer(cliente_id)
      s = stripe.checkout.Session.create(
        mode="payment", customer=customer, locale="es",
        payment_method_types=["card"],     # tarjeta, Apple Pay y Google Pay (sin OXXO: es para recoger hoy)
        line_items=[{"quantity": l["cantidad"], "price_data": {
          "currency": "mxn", "unit_amount": ss.centavos(l["precio"]),
          "product_data": {"name": l["nombre"]}}} for l in lineas],
        payment_intent_data={
          "description": f"The Galley · Pedido #{venta.get('folio')} · {suc_nombre}"[:200],
          "setup_future_usage": "off_session",
          # Sin cliente_id aquí: así un intento rechazado no se cuenta como "pago fallido" de membresía
          "metadata": ss._meta({"tipo": "galley", "venta_id": venta["id"]}),
        },
        metadata=meta, success_url=ok_url, cancel_url=cancel_url,
        expires_at=int(time.time()) + 31 * 60,   # si no paga en 30 min, el pedido se cancela solo
      )
      cuenta_usada = cuenta_actual()
  except stripe.error.StripeError as e:
    supabase.table("ventas").update({"estatus": "Cancelada"}).eq("id", venta["id"]).execute()
    raise HTTPException(status_code=400, detail=getattr(e, "user_message", None) or "No se pudo preparar el pago")

  supabase.table("ventas").update({"stripe_checkout_session_id": s.id, "stripe_cuenta": cuenta_usada})\
    .eq("id", venta["id"]).execute()

  return {
    "venta_id": venta["id"], "folio": venta.get("folio"), "total": total, "sucursal": suc_nombre,
    "url": s.url, "session_id": s.id, "cuenta": cuenta_usada,
  }


# ─── Pago confirmado (lo llama el webhook y también la consulta de la app) ───
async def confirmar_pago_checkout(s) -> bool:
  """Checkout pagado. `s` debe venir con payment_intent.latest_charge expandido y correr en la cuenta correcta."""
  if s.payment_status != "paid":
    return False
  pi = s.payment_intent
  if isinstance(pi, str):
    pi = stripe.PaymentIntent.retrieve(pi, expand=["latest_charge"])
  return await confirmar_pago_pi(pi, venta_id=(s.metadata or {}).get("venta_id"), session_id=s.id)


def cancelar_pedido_expirado(s):
  """El Checkout venció sin pagarse: la venta queda Cancelada (nunca se cobró)."""
  vid = (s.metadata or {}).get("venta_id")
  if vid:
    supabase.table("ventas").update({"estatus": "Cancelada"}).eq("id", vid).is_("pagado_at", "null").execute()


async def confirmar_pago_pi(pi, venta_id: str | None = None, session_id: str | None = None) -> bool:
  """Marca el pedido como pagado UNA sola vez: venta Completada, pago registrado, inventario, comprobante."""
  meta = dict(pi.metadata or {})
  venta_id = venta_id or meta.get("venta_id")
  if not venta_id or pi.status != "succeeded":
    return False

  # Candado: solo el primero que llegue lo procesa
  filas = supabase.table("ventas").update({
    "estatus": "Completada", "estado_preparacion": "Nuevo", "pagado_at": _ahora(),
    "stripe_payment_intent_id": pi.id,
  }).eq("id", venta_id).is_("pagado_at", "null").execute().data or []
  if not filas:
    return False
  venta = filas[0]
  cliente_id, sucursal_id = venta.get("cliente_id"), venta.get("sucursal_id")
  monto = (pi.amount or 0) / 100
  ch = pi.latest_charge
  if isinstance(ch, str):
    try:
      ch = stripe.Charge.retrieve(ch)
    except Exception:
      ch = None
  metodo = ss.etiqueta_metodo(ch)

  items = supabase.table("venta_items").select("producto_id, cantidad, precio_unitario, subtotal, productos(nombre, tipo, imagen_url, imagen_email_url)")\
    .eq("venta_id", venta_id).execute().data or []
  resumen = ", ".join(f"{(i.get('productos') or {}).get('nombre', 'Producto')} ×{i['cantidad']}" for i in items)
  concepto = f"The Galley · Pedido #{venta.get('folio')} · {resumen}"[:200]

  # 1. Pago (Finanzas y el historial de pagos del cliente leen de aquí)
  pago = {
    "cliente_id": cliente_id, "sucursal_id": sucursal_id, "monto": monto, "estatus": "Completado",
    "metodo_pago": metodo, "canal": "Stripe", "concepto": concepto, "fecha_pago": _ahora(),
    "stripe_payment_intent_id": pi.id, "stripe_cuenta": cuenta_actual(),
    "metadata": {"venta_id": venta_id, "origen": "app_galley", "folio": venta.get("folio")},
  }
  if session_id:
    pago["stripe_checkout_session_id"] = session_id
  fila_pago = {}
  try:
    fila_pago = (supabase.table("pagos").insert({**pago, "receipt_url": ch.receipt_url if ch else None,
                                                 "comision": ss.comision_de(ch)}).execute().data or [{}])[0]
  except Exception as e1:
    print(f"galley pago completo no se guardó ({e1}); registro sencillo")
    try:
      fila_pago = (supabase.table("pagos").insert(pago).execute().data or [{}])[0]
    except Exception as e2:
      print(f"💥 galley: PAGO SIN REGISTRAR {pi.id}: {e2}")

  # 2. Inventario (igual que el punto de venta del CRM)
  try:
    con_receta = [i for i in items if (i.get("productos") or {}).get("tipo") == "con_receta"]
    simples    = [i for i in items if (i.get("productos") or {}).get("tipo") == "simple"]
    por_insumo: dict[str, float] = {}
    if con_receta:
      recetas = supabase.table("receta_ingredientes").select("producto_id, insumo_id, cantidad")\
        .in_("producto_id", [i["producto_id"] for i in con_receta]).execute().data or []
      for i in con_receta:
        for r in recetas:
          if r["producto_id"] == i["producto_id"] and r.get("insumo_id"):
            por_insumo[r["insumo_id"]] = por_insumo.get(r["insumo_id"], 0) + float(r.get("cantidad") or 0) * i["cantidad"]
    for insumo, cant in por_insumo.items():
      supabase.rpc("decrementar_inventario", {"p_insumo_id": insumo, "p_sucursal_id": sucursal_id, "p_cantidad": cant}).execute()
    for i in simples:
      supabase.rpc("decrementar_inventario_producto",
                   {"p_producto_id": i["producto_id"], "p_sucursal_id": sucursal_id, "p_cantidad": i["cantidad"]}).execute()
    _cache_menu.pop(sucursal_id, None)
  except Exception as e:
    print("galley inventario:", e)

  # 3. Promociones usadas (para los reportes)
  try:
    P_cache: dict = {}
    for i in items:
      promo = P.mejor_promocion(cliente_id, "producto", i["producto_id"], sucursal_id,
                                float((_menu_precio(sucursal_id, i["producto_id"]) or i["precio_unitario"])), _cache=P_cache)
      if promo and abs(float(promo.get("precio_final") or 0) - float(i["precio_unitario"])) < 0.01:
        P.registrar_uso({"promocion_id": promo.get("promocion_id"),
                         "precio_original": float(promo.get("precio_original") or 0) * i["cantidad"],
                         "precio_final": float(i["subtotal"])},
                        cliente_id, "producto", i["producto_id"], "galley", aplicado=True, venta_id=venta_id)
  except Exception as e:
    print("galley promos uso:", e)

  # 4. Actividad
  cli = _uno("clientes", "nombre_completo, email", id=cliente_id) or {}
  suc_nombre = nombre_sucursal(sucursal_id)
  try:
    supabase.table("actividad_log").insert({
      "tipo": "venta_galley", "tabla": "ventas", "accion": "INSERT", "sucursal_id": sucursal_id,
      "descripcion": f"{cli.get('nombre_completo', 'Cliente')} pidió desde la app el pedido #{venta.get('folio')} de ${monto:,.2f} ({metodo})",
      "metadata": {"venta_id": venta_id, "cliente_id": cliente_id, "monto": monto, "origen": "app",
                   "payment_intent_id": pi.id, "items": resumen},
    }).execute()
  except Exception as e:
    print("galley actividad:", e)

  # 5. Comprobante y aviso al cliente
    # 5. Comprobante (correo de The Galley con fotos) y aviso al cliente
  try:
    lineas, ahorro = [], 0.0
    for i in items:
      prod = i.get("productos") or {}
      precio = float(i.get("precio_unitario") or 0)
      base = _menu_precio(sucursal_id, i["producto_id"]) or precio      # precio sin promo, para mostrar cuánto se ahorró
      ahorro += max(0.0, base - precio) * i["cantidad"]
      lineas.append({"nombre": prod.get("nombre", "Producto"), "cantidad": i["cantidad"], "precio": precio,
                     "subtotal": float(i.get("subtotal") or 0),
                     "imagen": prod.get("imagen_email_url") or prod.get("imagen_url")})
    await enviar_comprobante_galley(
      email=cli.get("email"), nombre=cli.get("nombre_completo"), folio_pedido=venta.get("folio"),
      items=lineas, total=monto, ahorro=round(ahorro, 2), metodo_pago=metodo, sucursal_nombre=suc_nombre,
      folio_pago=fila_pago.get("folio") or f"G{venta.get('folio')}")
  except Exception as e:
    print("galley comprobante:", e)
  try:
    await push_cliente(cliente_id, f"Pedido #{venta.get('folio')} recibido",
      f"The Galley de {suc_nombre} ya tiene tu pedido. Te avisamos cuando esté listo.",
      {"tipo": "galley_pedido", "venta_id": venta_id})
  except Exception as e:
    print("galley push:", e)
  return True


def _menu_precio(sucursal_id: str, producto_id: str) -> float | None:
  p = next((x for x in _menu_base(sucursal_id) if x["id"] == producto_id), None)
  return p["precio"] if p else None


# ─── Estado del pedido (la app lo consulta) ──────────────────────────────────
_SELECT = "id, folio, total, estatus, estado_preparacion, created_at, pagado_at, preparando_at, listo_at, entregado_at, " \
          "cliente_id, sucursal_id, stripe_checkout_session_id, stripe_payment_intent_id, stripe_cuenta, sucursales(nombre), " \
          "venta_items(cantidad, precio_unitario, subtotal, productos(nombre, imagen_url, categoria))"


def _metodos(ventas: list[dict]) -> dict:
  """Con qué pagó cada pedido ("Visa •••• 9730"), sacado de su pago registrado."""
  pis = [v["stripe_payment_intent_id"] for v in ventas if v.get("stripe_payment_intent_id")]
  if not pis:
    return {}
  try:
    filas = supabase.table("pagos").select("stripe_payment_intent_id, metodo_pago").in_("stripe_payment_intent_id", pis).execute().data or []
    return {f["stripe_payment_intent_id"]: f.get("metodo_pago") for f in filas}
  except Exception:
    return {}


def _forma(v: dict, metodos: dict | None = None) -> dict:
  return {
    "venta_id": v["id"], "folio": v.get("folio"), "total": float(v.get("total") or 0),
    "pagado": bool(v.get("pagado_at")), "cancelado": v.get("estatus") == "Cancelada" and not v.get("pagado_at"),
    "estado": v.get("estado_preparacion") or ("Pendiente de pago" if not v.get("pagado_at") else "Nuevo"),
    "sucursal_id": v.get("sucursal_id"), "sucursal": (v.get("sucursales") or {}).get("nombre"),
    "fecha": v.get("pagado_at") or v.get("created_at"),
    "fechas": {k: v.get(k) for k in ("pagado_at", "preparando_at", "listo_at", "entregado_at")},
    "metodo": (metodos or {}).get(v.get("stripe_payment_intent_id")),
    "items": [{"nombre": (i.get("productos") or {}).get("nombre", "Producto"), "cantidad": i["cantidad"],
               "precio": float(i.get("precio_unitario") or 0), "subtotal": float(i.get("subtotal") or 0),
               "imagen_url": (i.get("productos") or {}).get("imagen_url"),
               "categoria": (i.get("productos") or {}).get("categoria")}
              for i in (v.get("venta_items") or [])],
  }


@router.get("/pedido/{venta_id}")
async def estado_pedido(venta_id: str, request: Request):
  v = (supabase.table("ventas").select(_SELECT).eq("id", venta_id).eq("origen", "app").limit(1).execute().data or [None])[0]
  if not v:
    raise HTTPException(status_code=404, detail="Pedido no encontrado")
  autorizar_cliente(request, v["cliente_id"])

  # Si todavía no está pagado, se pregunta a Stripe (por si el webhook no ha llegado)
  checkout = None
  if not v.get("pagado_at") and v.get("stripe_checkout_session_id"):
    try:
      with usar_cuenta(v.get("stripe_cuenta")):
        s = stripe.checkout.Session.retrieve(v["stripe_checkout_session_id"], expand=["payment_intent.latest_charge"])
        checkout = s.status                       # open | complete | expired
        if s.payment_status == "paid":
          await confirmar_pago_checkout(s)
          v = supabase.table("ventas").select(_SELECT).eq("id", venta_id).limit(1).execute().data[0]
        elif s.status == "expired":
          cancelar_pedido_expirado(s)
    except Exception as e:
      print("galley estado checkout:", e)
  return {**_forma(v, _metodos([v])), "checkout": checkout}


@router.get("/mis-pedidos/{cliente_id}")
def mis_pedidos(cliente_id: str, request: Request):
  autorizar_cliente(request, cliente_id)
  filas = supabase.table("ventas").select(_SELECT).eq("cliente_id", cliente_id).eq("origen", "app")\
    .not_.is_("pagado_at", "null").order("pagado_at", desc=True).limit(40).execute().data or []
  metodos = _metodos(filas)
  pedidos = [_forma(v, metodos) for v in filas]
  return {"en_curso":   [p for p in pedidos if p["estado"] != "Entregado"],
          "anteriores": [p for p in pedidos if p["estado"] == "Entregado"]}


# ─── CRM: mover el pedido en la cola ─────────────────────────────────────────
@router.post("/pedido/{venta_id}/estado")
async def cambiar_estado(venta_id: str, request: Request):
  """Body: {estado: 'Preparando' | 'Listo' | 'Entregado'}. Solo staff. Al marcar Listo se avisa al cliente."""
  staff = staff_de_sesion(request)
  b = await request.json()
  nuevo = b.get("estado")
  if nuevo not in CAMPO_FECHA:
    raise HTTPException(status_code=400, detail="Estado no válido")
  v = _uno("ventas", "id, folio, cliente_id, sucursal_id, estado_preparacion, pagado_at", id=venta_id)
  if not v or not v.get("pagado_at"):
    raise HTTPException(status_code=404, detail="Pedido no encontrado o sin pagar")
  actual = v.get("estado_preparacion") or "Nuevo"
  if ESTADOS.index(nuevo) <= ESTADOS.index(actual):
    return {"ok": True, "estado": actual}   # ya estaba ahí (otro staff lo movió): no se repite el aviso

  cambio = {"estado_preparacion": nuevo, CAMPO_FECHA[nuevo]: _ahora()}
  if nuevo == "Entregado" and actual == "Nuevo":
    cambio["preparando_at"] = cambio["listo_at"] = cambio["entregado_at"]
  filas = supabase.table("ventas").update(cambio).eq("id", venta_id)\
    .eq("estado_preparacion", actual).execute().data or []
  if not filas:
    return {"ok": True, "estado": nuevo}

  if nuevo == "Listo":
    try:
      await push_cliente(v["cliente_id"], f"Tu pedido #{v.get('folio')} está listo",
        f"Pásalo a recoger a The Galley de {nombre_sucursal(v['sucursal_id'])}.",
        {"tipo": "galley_listo", "venta_id": venta_id})
    except Exception as e:
      print("galley push listo:", e)
  if nuevo == "Entregado":
    try:
      quien = " ".join(f"{staff.get('nombre') or ''} {staff.get('primer_apellido') or ''}".split())
      supabase.table("actividad_log").insert({
        "tipo": "galley_entregado", "tabla": "ventas", "accion": "UPDATE", "sucursal_id": v["sucursal_id"],
        "staff_id": staff.get("id"), "descripcion": f"{quien} entregó el pedido de la app #{v.get('folio')}",
        "metadata": {"venta_id": venta_id},
      }).execute()
    except Exception as e:
      print("galley actividad entregado:", e)
  return {"ok": True, "estado": nuevo}
