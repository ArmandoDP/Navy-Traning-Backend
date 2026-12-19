# routers/promociones.py  →  prefijo /promociones
# Dirección crea y maneja promociones; la app y el CRM consultan precios con promoción.
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from fastapi import APIRouter, HTTPException, Request
from services.supabase import supabase
from services.auth_app import staff_de_sesion
from services import promociones as P
from services.stripe_service import precio_paquete

router = APIRouter()

# Las rutas que solo consultan Supabase van como "def" (no "async def"): FastAPI las corre aparte y
# el servidor no se traba esperando a la base. Las consultas de cada ruta salen al mismo tiempo.
_pool = ThreadPoolExecutor(max_workers=8)


def _todo(consulta, tam: int = 1000) -> list:
  """Todas las filas (Supabase regresa máximo 1,000 por consulta)."""
  filas, i = [], 0
  while True:
    lote = consulta().range(i, i + tam - 1).execute().data or []
    filas += lote
    if len(lote) < tam:
      return filas
    i += tam
CAMPOS = ("nombre", "mensaje", "tipo", "valor", "duracion", "meses", "audiencia", "sucursales", "inicia", "termina", "usos_maximos", "activa")


def _limpiar(b: dict) -> dict:
  d = {k: b.get(k) for k in CAMPOS if k in b}
  if d.get("tipo") not in (None, "porcentaje", "monto", "precio_especial"): raise HTTPException(400, "Tipo de descuento inválido")
  if d.get("tipo") == "porcentaje" and not (0 < float(d.get("valor") or 0) <= 100): raise HTTPException(400, "El porcentaje va de 1 a 100")
  if d.get("duracion") == "meses" and not d.get("meses"): raise HTTPException(400, "Indica cuántos meses dura el descuento")
  if d.get("duracion") != "meses": d["meses"] = None
  if not d.get("sucursales"): d["sucursales"] = None
  for k in ("inicia", "termina", "usos_maximos"):
    if d.get(k) in ("", 0): d[k] = None
  if not (d.get("nombre") or "").strip(): raise HTTPException(400, "Ponle un nombre a la promoción")
  return d


def _guardar_items(pid: str, items: list[dict]):
  supabase.table("promocion_items").delete().eq("promocion_id", pid).execute()
  filas = [{"promocion_id": pid, "item_tipo": i["tipo"], "item_id": i["id"]} for i in items if i.get("id") and i.get("tipo") in ("paquete", "producto")]
  for i in range(0, len(filas), 200):
    supabase.table("promocion_items").insert(filas[i:i + 200]).execute()


def _cobertura(items: list[dict], precios: list[dict], prod_suc: dict) -> set | None:
  """Sucursales donde la promoción tiene al menos un artículo que se vende ahí.
  None = en todas (tiene algún producto de The Galley que no es de una sucursal en particular)."""
  cubre: set = set()
  paq = {i["id"] for i in items if i["tipo"] == "paquete"}
  for x in precios:
    if x["paquete_id"] in paq and x.get("precio_app"):
      cubre.add(x["sucursal_id"])
  for i in items:
    if i["tipo"] == "producto":
      suc = prod_suc.get(i["id"], None)
      if not suc:
        return None
      cubre.add(suc)
  return cubre


def _precios_activos() -> list[dict]:
  return _todo(lambda: supabase.table("paquete_precios").select("paquete_id, sucursal_id, precio_app").eq("activo", True))


def _productos_sucursal() -> dict:
  try:
    return {x["id"]: x.get("sucursal_id") for x in _todo(lambda: supabase.table("productos").select("id, sucursal_id"))}
  except Exception:
    return {}                                     # sin columna sucursal_id: los productos cuentan para todas


# ── Dirección ─────────────────────────────────────────────────────────────────
@router.get("")
def lista(request: Request):
  staff_de_sesion(request, roles=["direccion"])
  f_promos = _pool.submit(lambda: supabase.table("promociones").select("*").order("created_at", desc=True).execute().data or [])
  f_items = _pool.submit(_todo, lambda: supabase.table("promocion_items").select("promocion_id, item_tipo, item_id"))
  f_usos = _pool.submit(_todo, lambda: supabase.table("promocion_usos").select("promocion_id, precio_original, precio_final").eq("estatus", "aplicado"))
  f_pre = _pool.submit(_precios_activos)
  f_prod = _pool.submit(_productos_sucursal)
  promos, items, usos = f_promos.result(), f_items.result(), f_usos.result()
  precios, prod_suc = f_pre.result(), f_prod.result()

  por_promo: dict[str, list] = {}
  for i in items:
    por_promo.setdefault(i["promocion_id"], []).append({"tipo": i["item_tipo"], "id": i["item_id"]})
  suma: dict[str, list] = {}                       # promoción → [usos, original, final]
  for u in usos:
    t = suma.setdefault(u["promocion_id"], [0, 0.0, 0.0])
    t[0] += 1
    t[1] += float(u["precio_original"] or 0)
    t[2] += float(u["precio_final"] or 0)

  ahora = datetime.now(timezone.utc).isoformat()
  for p in promos:
    n, original, final = suma.get(p["id"], [0, 0.0, 0.0])
    p["items"] = por_promo.get(p["id"], [])
    p["usos"] = n
    p["descontado"] = round(original - final, 2)
    p["vendido"] = round(final, 2)
    p["estado"] = ("Apagada" if not p["activa"] else "Programada" if p.get("inicia") and p["inicia"] > ahora
                   else "Terminada" if p.get("termina") and p["termina"] < ahora
                   else "Agotada" if p.get("usos_maximos") and p["usos"] >= p["usos_maximos"] else "Activa")
    # Sucursales marcadas donde la promo NO se va a ver (no tiene ningún artículo que se venda ahí)
    cubre = _cobertura(p["items"], precios, prod_suc)
    p["sin_articulos"] = [] if cubre is None else [x for x in (p.get("sucursales") or []) if x not in cubre]
  return {"promociones": promos}


@router.get("/catalogo")
def catalogo(request: Request):
  """Todo lo que se puede poner en promoción: paquetes (con su precio por sucursal) y productos de The Galley."""
  staff_de_sesion(request, roles=["direccion"])

  def _productos():
    try:
      return _todo(lambda: supabase.table("productos").select("*"))
    except Exception:
      return []

  f_paq = _pool.submit(_todo, lambda: supabase.table("paquetes").select("id, nombre, precio, es_recurrente, vigencia_dias, clases_incluidas, estatus"))
  f_pre = _pool.submit(_precios_activos)    # solo precios activos: los mismos que usa la app al cobrar
  f_prod = _pool.submit(_productos)
  f_suc = _pool.submit(lambda: supabase.table("sucursales").select("id, nombre").order("nombre").execute().data or [])
  paquetes, precios, productos, sucursales = f_paq.result(), f_pre.result(), f_prod.result(), f_suc.result()

  por_paquete: dict[str, dict] = {}
  for x in precios:
    if x.get("precio_app"):
      por_paquete.setdefault(x["paquete_id"], {})[x["sucursal_id"]] = x["precio_app"]
  for p in paquetes:
    p["precios"] = por_paquete.get(p["id"], {})
  return {"paquetes": [p for p in paquetes if (p.get("estatus") or "Activo") == "Activo" and "retirado" not in (p["nombre"] or "").lower()],
          "productos": [{"id": x["id"], "nombre": x.get("nombre"), "precio": x.get("precio") or x.get("precio_venta"),
                         "categoria": x.get("categoria"), "sucursal_id": x.get("sucursal_id")}
                        for x in productos if x.get("activo", True) is not False],
          "sucursales": sucursales}


@router.post("")
async def crear(request: Request):
  staff = staff_de_sesion(request, roles=["direccion"])
  b = await request.json()
  d = _limpiar(b)
  d["creada_por"] = staff.get("id")
  p = supabase.table("promociones").insert(d).execute().data[0]
  _guardar_items(p["id"], b.get("items") or [])
  return {"ok": True, "id": p["id"]}


@router.put("/{pid}")
async def editar(pid: str, request: Request):
  staff_de_sesion(request, roles=["direccion"])
  b = await request.json()
  d = _limpiar(b)
  d["updated_at"] = datetime.now(timezone.utc).isoformat()
  supabase.table("promociones").update(d).eq("id", pid).execute()
  if "items" in b:
    _guardar_items(pid, b["items"])
  return {"ok": True}


@router.post("/{pid}/activa")
async def prender_apagar(pid: str, request: Request):
  staff_de_sesion(request, roles=["direccion"])
  activa = bool((await request.json()).get("activa"))
  supabase.table("promociones").update({"activa": activa, "updated_at": datetime.now(timezone.utc).isoformat()}).eq("id", pid).execute()
  return {"ok": True, "activa": activa}


@router.post("/{pid}/notificar")
async def notificar(pid: str, request: Request):
  """Notificación a los clientes de las sucursales de la promoción (y de su público: todos, nuevos o staff)."""
  staff_de_sesion(request, roles=["direccion"])
  b = await request.json()
  p = supabase.table("promociones").select("*").eq("id", pid).single().execute().data
  titulo, texto = (b.get("titulo") or "").strip(), (b.get("texto") or "").strip()
  if not titulo or not texto:
    raise HTTPException(400, "Escribe el título y el texto de la notificación")
  # Solo a clientes de las sucursales donde la promo SÍ se ve (antes también les llegaba a sucursales
  # marcadas pero sin paquetes en la promo: recibían el aviso y en la app no había descuento)
  items = [{"tipo": i["item_tipo"], "id": i["item_id"]} for i in
           (supabase.table("promocion_items").select("item_tipo, item_id").eq("promocion_id", pid).execute().data or [])]
  cubre = _cobertura(items, _precios_activos(), _productos_sucursal())
  if cubre is None:
    sucs = p.get("sucursales") or None
  else:
    sucs = [x for x in cubre if not p.get("sucursales") or x in p["sucursales"]]
    if not sucs:
      raise HTTPException(400, "Esta promoción no se ve en ninguna sucursal: sus paquetes no se venden en las sucursales marcadas")

  def _consulta():
    q = supabase.table("clientes").select("id, es_staff").not_.is_("supabase_user_id", "null")
    return q.in_("sucursal_id", sucs) if sucs else q
  clientes = _todo(_consulta)                     # antes solo llegaba a los primeros 1,000
  if p["audiencia"] == "staff":
    clientes = [c for c in clientes if c.get("es_staff")]
  elif p["audiencia"] == "nuevos":
    pagaron = {x["cliente_id"] for x in _todo(lambda: supabase.table("pagos").select("cliente_id")
                                                 .eq("estatus", "Completado").gt("monto", 0))}
    clientes = [c for c in clientes if c["id"] not in pagaron]
  from services.stripe_activacion import push_cliente
  enviados = 0
  for c in clientes:
    try:
      await push_cliente(c["id"], titulo, texto, {"tipo": "promocion", "promocion_id": pid})
      enviados += 1
    except Exception as e:
      print("promoción push:", e)
  return {"ok": True, "enviados": enviados}


# ── App y CRM: precios con promoción ──────────────────────────────────────────
@router.post("/precios")
async def precios(request: Request):
  """Body: {cliente_id?, sucursal_id, items: [{tipo, id, precio?}]} → el precio con promoción de cada uno."""
  b = await request.json()
  suc, cid = b.get("sucursal_id"), b.get("cliente_id")
  cache, out = {}, {}
  lista_items = b.get("items") or []
  # Todos los paquetes en UNA consulta (antes era una por paquete)
  ids_paq = list({it.get("id") for it in lista_items if it.get("tipo") == "paquete" and it.get("id")})
  paquetes = {x["id"]: x for x in (supabase.table("paquetes").select("id, precio, es_recurrente").in_("id", ids_paq).execute().data or [])} if ids_paq else {}
  for it in lista_items:
    tipo, iid = it.get("tipo"), it.get("id")
    if tipo == "paquete":
      paq = paquetes.get(iid)
      if not paq: continue
      base = float(it.get("precio") or precio_paquete(paq, suc) or 0)
      promo = P.mejor_promocion(cid, "paquete", iid, suc, base, recurrente=bool(paq.get("es_recurrente")), _cache=cache)
    else:
      base = float(it.get("precio") or 0)
      promo = P.mejor_promocion(cid, "producto", iid, suc, base, _cache=cache)
    if promo:
      out[iid] = {k: promo[k] for k in ("precio_original", "precio_final", "descuento", "texto", "duracion", "meses", "promocion_id")}
  return {"precios": out}


@router.post("/uso-venta")
async def uso_venta(request: Request):
  """The Galley: registra qué promociones se usaron en una venta (para los reportes)."""
  staff_de_sesion(request)
  b = await request.json()
  for it in b.get("items") or []:
    if it.get("promocion_id"):
      P.registrar_uso({"promocion_id": it["promocion_id"], "precio_original": it.get("precio_original"), "precio_final": it.get("precio_final")},
                      b.get("cliente_id"), "producto", it.get("producto_id"), "galley", aplicado=True, venta_id=b.get("venta_id"))
  return {"ok": True}