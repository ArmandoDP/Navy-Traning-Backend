"""
routers/fitpass.py — Lugares para Fitpass en las clases.

Un lugar de Fitpass es una reserva con origen "Fitpass" y SIN cliente todavía. Así la app, Wellhub,
TotalPass, la lista de espera y la ocupación del CRM lo cuentan como ocupado sin cambiar nada de su lógica.
Cuando la persona de Fitpass llega a recepción, se le asigna el lugar (y se da de alta como cliente
con origen Fitpass, para que cuente su asistencia y aparezca en Clientes y en Prospectos).
Los lugares NO se liberan solos.

  POST /fitpass/apartar      {clase_id, lugares}                 deja la clase con N lugares de Fitpass
  POST /fitpass/asignar      {reserva_id, cliente_id | nombre+telefono [+email, codigo], llegada}
  POST /fitpass/desasignar   {reserva_id}                        regresa el lugar a "apartado" (por error de captura)

Registrar en main.py:
  from routers.fitpass import router as fitpass_router
  app.include_router(fitpass_router, prefix="/fitpass")
"""
import asyncio
import re
import unicodedata
from datetime import datetime, timezone
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool
from services.supabase import supabase
from services.auth_app import staff_de_sesion
from routers.sincronizacion import sincronizar_cupos

router = APIRouter()


_tareas_sync: set = set()


def _sincronizar_en_segundo_plano(clase_id: str):
  """Avisa a Wellhub y TotalPass del nuevo cupo SIN hacer esperar al staff: esa llamada tarda varios segundos
  (autenticación + 2 plataformas) y la pantalla se quedaba "cargando". Si falla, queda en el registro del servidor."""
  async def _corre():
    try:
      await sincronizar_cupos(clase_id)
    except Exception as e:
      print(f"fitpass: no se pudieron sincronizar los cupos de la clase {clase_id}: {e}")
  tarea = asyncio.create_task(_corre())
  _tareas_sync.add(tarea)                       # se guarda una referencia para que no se recoja a medias
  tarea.add_done_callback(_tareas_sync.discard)
ORIGEN = "Fitpass"
ETIQUETA = "Lugar Fitpass"
ROLES = {"direccion", "gerente", "staff_navy", "admin", "super_admin"}


def _staff(request: Request) -> dict:
  s = staff_de_sesion(request)
  if (s.get("rol") or "").lower() not in ROLES:
    raise HTTPException(status_code=403, detail="No tienes permiso para manejar lugares de Fitpass.")
  return s


async def _contexto(request: Request, clase_id: str):
  """Staff, clase y reservas de la clase, pedidos AL MISMO TIEMPO y fuera del hilo principal.
  La librería de la base es síncrona: dentro de un `async def` cada consulta congelaba el servidor entero
  mientras esperaba (y eran ~8 en fila), por eso apartar o asignar un lugar a veces tardaba muchísimo."""
  return await asyncio.gather(
    run_in_threadpool(_staff, request),
    run_in_threadpool(_clase, clase_id),
    run_in_threadpool(_activas, clase_id),
  )


def _clase(clase_id: str) -> dict:
  c = supabase.table("clases").select("id, nombre_clase, horario, capacidad_max, estado, sucursal_id, room_id, coach_id")\
    .eq("id", clase_id).limit(1).execute().data
  if not c:
    raise HTTPException(status_code=404, detail="Clase no encontrada.")
  if c[0].get("estado") not in (None, "Activa"):
    raise HTTPException(status_code=400, detail="La clase no está activa.")
  return c[0]


def _activas(clase_id: str) -> list[dict]:
  return supabase.table("reservas").select("id, cliente_id, origen, estatus, spot_id, lista_espera, created_at")\
    .eq("clase_id", clase_id).neq("estatus", "Cancelada").execute().data or []


NO_RESERVABLES = {"Coach", "Entrada"}      # cuadros del plano que no son lugares donde se sienta alguien


def _es_lugar(s: dict) -> bool:
  return (s.get("tipo") or "") not in NO_RESERVABLES


def _lugares_libres(clase: dict, ocupadas: list[dict]) -> list[str]:
  """Lugares del room que nadie tiene, del último al primero (los de Fitpass van al final)."""
  if not clase.get("room_id"):
    return []
  spots = supabase.table("room_spots").select("id, numero, bloqueado, tipo").eq("room_id", clase["room_id"])\
    .order("numero", desc=True).execute().data or []
  spots = [s for s in spots if _es_lugar(s)]
  usados = {r["spot_id"] for r in ocupadas if r.get("spot_id")}
  # Lugares que el CRM guardó en la tabla spots (reservas hechas desde recepción)
  try:
    numeros_crm = {s["numero"] for s in supabase.table("spots").select("numero").eq("clase_id", clase["id"]).execute().data or []}
  except Exception:
    numeros_crm = set()
  return [s["id"] for s in spots if not s.get("bloqueado") and s["id"] not in usados and s["numero"] not in numeros_crm]


def _spots_del_room(clase: dict) -> dict[str, dict]:
  """Lugares del room de la clase, por id (para validar los que elige el staff)."""
  if not clase.get("room_id"):
    return {}
  filas = supabase.table("room_spots").select("id, numero, bloqueado, tipo").eq("room_id", clase["room_id"]).execute().data or []
  return {s["id"]: s for s in filas}


def _validar_lugar_elegido(clase: dict, spot_id: str, spots_room: dict[str, dict], ocupados_por_otros: set) -> dict:
  """El lugar existe en el salón de esta clase, no está bloqueado y nadie más lo tiene."""
  s = spots_room.get(spot_id)
  if not s:
    raise HTTPException(status_code=400, detail="Ese lugar no es de este salón.")
  if not _es_lugar(s):
    raise HTTPException(status_code=400, detail="Ese cuadro del plano no es un lugar (es la entrada o el lugar del coach).")
  if s.get("bloqueado"):
    raise HTTPException(status_code=400, detail=f"El lugar {s.get('numero')} está bloqueado.")
  if spot_id in ocupados_por_otros:
    raise HTTPException(status_code=400, detail=f"El lugar {s.get('numero')} ya está ocupado: elige otro.")
  return s


# ── Apartar ───────────────────────────────────────────────────────────────────
class ApartarIn(BaseModel):
  clase_id: str
  lugares: int | None = None          # cuántos apartar (los últimos libres del room)
  spots: list[str] | None = None      # o CUÁLES apartar (ids de room_spots, los eligió el staff)


def _apartar_elegidos(body: ApartarIn, clase: dict, activas: list[dict]):
  """Deja apartados (sin asignar) exactamente los lugares que eligió el staff. Los ya asignados a una persona no se tocan."""
  deseados = list(dict.fromkeys(body.spots or []))
  if len(deseados) > 50:
    raise HTTPException(status_code=400, detail="Número de lugares inválido.")
  if deseados and not clase.get("room_id"):
    raise HTTPException(status_code=400, detail="Esta clase no tiene mapa de lugares: aparta por cantidad.")

  fitpass = [r for r in activas if (r.get("origen") or "") == ORIGEN]
  libres_fp = [r for r in fitpass if not r.get("cliente_id")]
  ids_libres_fp = {r["id"] for r in libres_fp}
  ocupadas = [r for r in activas if not r.get("lista_espera")]
  cupo = clase.get("capacidad_max") or 0

  # Lo que ocupan las demás reservas (incluye los Fitpass ya asignados): esos lugares no se pueden elegir
  ocupados_por_otros = {r["spot_id"] for r in activas if r.get("spot_id") and r["id"] not in ids_libres_fp}
  spots_room = _spots_del_room(clase)
  for sid in deseados:
    _validar_lugar_elegido(clase, sid, spots_room, ocupados_por_otros)

  actuales = {r["spot_id"] for r in libres_fp if r.get("spot_id")}
  a_quitar = [r for r in libres_fp if r.get("spot_id") not in deseados]
  a_agregar = [sid for sid in deseados if sid not in actuales]

  # Cambiar un apartado de lugar = MOVER su reserva (la capacidad no cambia y no se mueve la fila de espera)
  mover = min(len(a_quitar), len(a_agregar))
  movimientos = list(zip(a_quitar[:mover], a_agregar[:mover]))
  a_quitar, a_agregar = a_quitar[mover:], a_agregar[mover:]

  # Lo que sobra: lugares nuevos que se aparten o apartados que se suelten.
  # Se revisa TODO antes de escribir: si algo no cabe, no se cambia nada (nunca queda a medias).
  disponibles = cupo - (len(ocupadas) - len(a_quitar))
  if len(a_agregar) > disponibles:
    raise HTTPException(status_code=400, detail=f"Solo quedan {max(disponibles, 0)} lugares libres en la clase.")

  for r, sid in movimientos:
    supabase.table("reservas").update({"spot_id": sid}).eq("id", r["id"]).execute()
  if a_agregar:
    supabase.table("reservas").insert([{
      "clase_id": clase["id"], "cliente_id": None, "estatus": "Confirmada", "origen": ORIGEN,
      "nombre_externo": ETIQUETA, "spot_id": sid,
    } for sid in a_agregar]).execute()
  for r in a_quitar:
    supabase.table("reservas").update({"estatus": "Cancelada"}).eq("id", r["id"]).execute()

  total = len(fitpass) - len(a_quitar) + len(a_agregar)
  return {"ok": True, "lugares": total, "movidos": mover}


class AgregarIn(BaseModel):
  clase_id: str
  spot_id: str


@router.post("/agregar")
async def agregar_lugar(body: AgregarIn, request: Request):
  """Aparta UN lugar más para Fitpass, el que eligió el staff en el mapa. No toca los demás apartados."""
  _, clase, activas = await _contexto(request, body.clase_id)
  await run_in_threadpool(_agregar_lugar, body, clase, activas)
  _sincronizar_en_segundo_plano(clase["id"])
  return {"ok": True}


def _agregar_lugar(body: AgregarIn, clase: dict, activas: list[dict]):
  if not clase.get("room_id"):
    raise HTTPException(status_code=400, detail="Esta clase no tiene mapa de lugares.")
  ocupadas = [r for r in activas if not r.get("lista_espera")]
  disponibles = (clase.get("capacidad_max") or 0) - len(ocupadas)
  if disponibles < 1:
    raise HTTPException(status_code=400, detail="La clase está llena: no queda ningún lugar para apartar.")
  ocupados_por_otros = {r["spot_id"] for r in activas if r.get("spot_id")}
  _validar_lugar_elegido(clase, body.spot_id, _spots_del_room(clase), ocupados_por_otros)
  supabase.table("reservas").insert([{
    "clase_id": clase["id"], "cliente_id": None, "estatus": "Confirmada", "origen": ORIGEN,
    "nombre_externo": ETIQUETA, "spot_id": body.spot_id,
  }]).execute()


class SoltarIn(BaseModel):
  reserva_id: str


@router.post("/soltar")
async def soltar_lugar(body: SoltarIn, request: Request):
  """Suelta UN lugar apartado que todavía no tiene persona (vuelve a estar disponible para todos)."""
  await run_in_threadpool(_staff, request)
  clase_id = await run_in_threadpool(_soltar_lugar, body)
  _sincronizar_en_segundo_plano(clase_id)
  return {"ok": True}


def _soltar_lugar(body: SoltarIn) -> str:
  fila = supabase.table("reservas").select("id, clase_id, cliente_id, origen, estatus").eq("id", body.reserva_id).limit(1).execute().data
  if not fila or (fila[0].get("origen") or "") != ORIGEN or fila[0]["estatus"] == "Cancelada":
    raise HTTPException(status_code=404, detail="Ese lugar de Fitpass ya no existe.")
  if fila[0].get("cliente_id"):
    raise HTTPException(status_code=400, detail="Ese lugar ya tiene a una persona asignada: primero quítale el lugar.")
  _clase(fila[0]["clase_id"])
  supabase.table("reservas").update({"estatus": "Cancelada"}).eq("id", body.reserva_id).execute()
  return fila[0]["clase_id"]


@router.post("/apartar")
async def apartar(body: ApartarIn, request: Request):
  _, clase, activas = await _contexto(request, body.clase_id)
  resultado = await run_in_threadpool(_apartar, body, clase, activas)
  _sincronizar_en_segundo_plano(clase["id"])
  return resultado


def _apartar(body: ApartarIn, clase: dict, activas: list[dict]):
  if body.spots is not None:
    return _apartar_elegidos(body, clase, activas)
  if body.lugares is None or body.lugares < 0 or body.lugares > 50:
    raise HTTPException(status_code=400, detail="Número de lugares inválido.")
  fitpass = [r for r in activas if (r.get("origen") or "") == ORIGEN]
  libres_fp = [r for r in fitpass if not r.get("cliente_id")]
  ocupadas = [r for r in activas if not r.get("lista_espera")]
  cupo = clase.get("capacidad_max") or 0

  if body.lugares > len(fitpass):
    faltan = body.lugares - len(fitpass)
    disponibles = cupo - len(ocupadas)
    if faltan > disponibles:
      raise HTTPException(status_code=400, detail=f"Solo quedan {max(disponibles, 0)} lugares libres en la clase.")
    spots = _lugares_libres(clase, ocupadas)
    nuevas = [{
      "clase_id": clase["id"], "cliente_id": None, "estatus": "Confirmada", "origen": ORIGEN,
      "nombre_externo": ETIQUETA, "spot_id": spots[i] if i < len(spots) else None,
    } for i in range(faltan)]
    supabase.table("reservas").insert(nuevas).execute()
  elif body.lugares < len(fitpass):
    quitar = len(fitpass) - body.lugares
    if quitar > len(libres_fp):
      raise HTTPException(status_code=400, detail=f"Ya hay {len(fitpass) - len(libres_fp)} lugares de Fitpass asignados: no se pueden quitar.")
    # Se quitan los apartados más recientes (sin asignar)
    for r in sorted(libres_fp, key=lambda x: x["created_at"], reverse=True)[:quitar]:
      supabase.table("reservas").update({"estatus": "Cancelada"}).eq("id", r["id"]).execute()

  return {"ok": True, "lugares": body.lugares}


# ── Asignar ───────────────────────────────────────────────────────────────────
class AsignarIn(BaseModel):
  reserva_id: str
  cliente_id: str | None = None
  nombre: str | None = None
  telefono: str | None = None
  email: str | None = None
  codigo: str | None = None
  llegada: bool = True
  spot_id: str | None = None          # lugar que el staff le da (si no viene, se queda el que estaba apartado)


def _cliente_fitpass(body: AsignarIn, clase: dict) -> dict:
  """Usa al cliente elegido, o lo busca por correo/teléfono, o lo da de alta con origen Fitpass."""
  if body.cliente_id:
    c = supabase.table("clientes").select("id, nombre_completo, email").eq("id", body.cliente_id).limit(1).execute().data
    if not c:
      raise HTTPException(status_code=404, detail="Cliente no encontrado.")
    return c[0]
  nombre = (body.nombre or "").strip()
  tel = re.sub(r"\D", "", body.telefono or "")
  # Correo sin espacios ni caracteres invisibles (al copiar y pegar suelen colarse y luego no coincide)
  email = re.sub(r"[\s​-‏‪-‮⁠﻿]", "", unicodedata.normalize("NFKC", body.email or "")).lower()
  if len(nombre) < 3:
    raise HTTPException(status_code=400, detail="Escribe su nombre.")
  # El correo es lo que identifica a la persona (y a donde llegará su confirmación); el teléfono es opcional
  if not email:
    raise HTTPException(status_code=400, detail="Escribe su correo.")
  if not re.match(r"^[^\s@]+@[^\s@]+\.[^\s@]+$", email):
    raise HTTPException(status_code=400, detail="El correo no es válido.")
  if tel and len(tel) < 10:
    raise HTTPException(status_code=400, detail="El teléfono debe tener 10 dígitos (o déjalo vacío).")
  # ¿Ya existe? Por correo (sin tratar _ o % del correo como comodines) y, si dio teléfono, por teléfono
  correo_exacto = email.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
  ya = supabase.table("clientes").select("id, nombre_completo, email").ilike("email", correo_exacto).limit(1).execute().data
  if ya:
    return ya[0]
  if tel:
    ya = supabase.table("clientes").select("id, nombre_completo, email, telefono").ilike("telefono", f"%{tel[-10:]}").limit(1).execute().data
    if ya:
      return ya[0]
  nuevo_cliente = {
    "nombre_completo": nombre, "telefono": tel[-10:] if tel else None, "email": email, "estatus": "Activo", "plan": "Fitpass",
    "origen": ORIGEN, "origen_detalle": f"Fitpass{f' · código {body.codigo.strip()}' if (body.codigo or '').strip() else ''}",
    "sucursal_id": clase.get("sucursal_id"),
  }
  try:
    nuevo = supabase.table("clientes").insert(nuevo_cliente).execute().data
  except Exception:
    if tel:
      raise
    # Por si la base exige un teléfono (no nulo): se guarda vacío en lugar de inventar uno
    nuevo = supabase.table("clientes").insert({**nuevo_cliente, "telefono": ""}).execute().data
  return nuevo[0]


@router.post("/asignar")
async def asignar(body: AsignarIn, request: Request):
  s = await run_in_threadpool(_staff, request)
  return await run_in_threadpool(_asignar, body, s)


def _asignar(body: AsignarIn, s: dict):
  fila = supabase.table("reservas").select("id, clase_id, cliente_id, origen, estatus, spot_id").eq("id", body.reserva_id).limit(1).execute().data
  if not fila or (fila[0].get("origen") or "") != ORIGEN or fila[0]["estatus"] == "Cancelada":
    raise HTTPException(status_code=404, detail="Ese lugar de Fitpass ya no existe.")
  r = fila[0]
  if r.get("cliente_id"):
    raise HTTPException(status_code=400, detail="Ese lugar ya está asignado.")
  clase = _clase(r["clase_id"])

  # Si el staff eligió otro lugar, se revisa ANTES de dar de alta a nadie
  nuevo_spot = body.spot_id if body.spot_id and body.spot_id != r.get("spot_id") else None
  if nuevo_spot:
    otros = {x["spot_id"] for x in _activas(clase["id"]) if x.get("spot_id") and x["id"] != r["id"]}
    _validar_lugar_elegido(clase, nuevo_spot, _spots_del_room(clase), otros)

  cliente = _cliente_fitpass(body, clase)

  otra = supabase.table("reservas").select("id").eq("clase_id", clase["id"]).eq("cliente_id", cliente["id"])\
    .neq("estatus", "Cancelada").limit(1).execute().data
  if otra:
    raise HTTPException(status_code=400, detail=f"{cliente['nombre_completo']} ya tiene lugar en esta clase.")

  ahora = datetime.now(timezone.utc).isoformat()
  cambios = {
    "cliente_id": cliente["id"], "nombre_externo": None,
    "estatus": "Asistió" if body.llegada else "Confirmada",
  }
  if nuevo_spot:
    cambios["spot_id"] = nuevo_spot       # el lugar apartado queda libre y la persona se sienta donde eligió el staff
  supabase.table("reservas").update(cambios).eq("id", r["id"]).execute()
  if body.llegada:
    supabase.table("asistencias").insert({
      "cliente_id": cliente["id"], "clase_id": clase["id"], "fecha_checkin": ahora,
      "sucursal_id": clase.get("sucursal_id"), "staff_id": clase.get("coach_id"), "es_clase_muestra": False,
    }).execute()
  try:
    supabase.table("actividad_log").insert({
      "tipo": "fitpass_asignado", "tabla": "reservas", "accion": "UPDATE", "staff_id": s.get("id"),
      "sucursal_id": clase.get("sucursal_id"),
      "descripcion": f"{s.get('nombre', '')} asignó un lugar de Fitpass a {cliente['nombre_completo']} en {(clase.get('nombre_clase') or '').strip()}",
      "metadata": {"reserva_id": r["id"], "cliente_id": cliente["id"], "clase_id": clase["id"], "llegada": body.llegada},
    }).execute()
  except Exception as e:
    print(f"actividad_log fitpass: {e}")

  # El correo con su QR se conecta con el servicio de confirmación de reservas (pendiente)
  return {"ok": True, "cliente": {"id": cliente["id"], "nombre": cliente["nombre_completo"], "email": cliente.get("email")},
          "llegada": body.llegada}


class DesasignarIn(BaseModel):
  reserva_id: str


@router.post("/desasignar")
async def desasignar(body: DesasignarIn, request: Request):
  await run_in_threadpool(_staff, request)
  return await run_in_threadpool(_desasignar, body)


def _desasignar(body: DesasignarIn):
  fila = supabase.table("reservas").select("id, clase_id, cliente_id, origen").eq("id", body.reserva_id).limit(1).execute().data
  if not fila or (fila[0].get("origen") or "") != ORIGEN or not fila[0].get("cliente_id"):
    raise HTTPException(status_code=400, detail="Ese lugar no está asignado.")
  r = fila[0]
  supabase.table("asistencias").delete().eq("clase_id", r["clase_id"]).eq("cliente_id", r["cliente_id"]).execute()
  supabase.table("reservas").update({"cliente_id": None, "nombre_externo": ETIQUETA, "estatus": "Confirmada"}).eq("id", r["id"]).execute()
  return {"ok": True}