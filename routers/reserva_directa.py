"""
routers/reserva_directa.py — Reserva directa: apartar un lugar de una clase con una NOTA, sin cliente.

Funciona como el apartado de Fitpass, pero genérico: el lugar queda ocupado (la app, Wellhub, TotalPass y la
lista de espera lo cuentan como ocupado) y en la nota se escribe para quién es o por qué se aparta. NO se vincula
a ningún cliente: no usa paquete, no genera asistencia ni no-show. La nota es lo que se ve en ese lugar.

Es una reserva con origen "Directa", SIN cliente y con la nota en `nombre_externo` (no necesita columnas nuevas).

  POST /reserva-directa/apartar   {clase_id, spot_id (si la clase tiene mapa), nota}
  POST /reserva-directa/nota      {reserva_id, nota}        cambia la nota
  POST /reserva-directa/quitar    {reserva_id}              libera el lugar
"""
import asyncio
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool
from services.supabase import supabase
from routers.fitpass import (
  _clase, _activas, _spots_del_room, _validar_lugar_elegido, _sincronizar_en_segundo_plano,
)
from services.auth_app import staff_de_sesion

router = APIRouter()

ORIGEN = "Directa"
ROLES = {"direccion", "gerente", "staff_navy", "admin", "super_admin"}
NOTA_MIN, NOTA_MAX = 3, 200


def _staff(request: Request) -> dict:
  s = staff_de_sesion(request)
  if (s.get("rol") or "").lower() not in ROLES:
    raise HTTPException(status_code=403, detail="No tienes permiso para hacer reservas directas.")
  return s


def _nota_valida(nota: str | None) -> str:
  limpia = " ".join((nota or "").split())
  if len(limpia) < NOTA_MIN:
    raise HTTPException(status_code=400, detail="Escribe la nota: para quién es o por qué se aparta el lugar.")
  if len(limpia) > NOTA_MAX:
    raise HTTPException(status_code=400, detail=f"La nota es muy larga (máximo {NOTA_MAX} caracteres).")
  return limpia


def _registrar(s: dict, clase: dict, texto: str, reserva_id: str | None, nota: str, accion: str):
  """Deja constancia en la actividad (quién, qué clase y la nota). Si falla, no se detiene la reserva."""
  try:
    supabase.table("actividad_log").insert({
      "tipo": "reserva_directa", "tabla": "reservas", "accion": accion, "staff_id": s.get("id"),
      "sucursal_id": clase.get("sucursal_id"),
      "descripcion": f"{s.get('nombre', '')} {texto} en {(clase.get('nombre_clase') or '').strip()}: {nota}",
      "metadata": {"reserva_id": reserva_id, "clase_id": clase.get("id"), "nota": nota},
    }).execute()
  except Exception as e:
    print(f"actividad_log reserva directa: {e}")


class ApartarIn(BaseModel):
  clase_id: str
  spot_id: str | None = None
  nota: str


async def _contexto(request: Request, clase_id: str):
  """Staff, clase y reservas pedidos al mismo tiempo y fuera del hilo principal (la librería de la base es síncrona)."""
  return await asyncio.gather(
    run_in_threadpool(_staff, request),
    run_in_threadpool(_clase, clase_id),
    run_in_threadpool(_activas, clase_id),
  )


def _apartar(body: ApartarIn, s: dict, clase: dict, activas: list[dict]) -> dict:
  nota = _nota_valida(body.nota)
  ocupadas = [r for r in activas if not r.get("lista_espera")]
  if (clase.get("capacidad_max") or 0) - len(ocupadas) < 1:
    raise HTTPException(status_code=400, detail="La clase está llena: no queda ningún lugar para apartar.")
  spot_id = None
  if clase.get("room_id"):
    if not body.spot_id:
      raise HTTPException(status_code=400, detail="Elige en el mapa el lugar que quieres apartar.")
    ocupados = {r["spot_id"] for r in activas if r.get("spot_id")}
    _validar_lugar_elegido(clase, body.spot_id, _spots_del_room(clase), ocupados)
    spot_id = body.spot_id
  fila = supabase.table("reservas").insert({
    "clase_id": clase["id"], "cliente_id": None, "estatus": "Confirmada", "origen": ORIGEN,
    "nombre_externo": nota, "spot_id": spot_id,
  }).execute().data
  _registrar(s, clase, "apartó un lugar (reserva directa)", fila[0]["id"] if fila else None, nota, "INSERT")
  return {"ok": True}


@router.post("/apartar")
async def apartar(body: ApartarIn, request: Request):
  s, clase, activas = await _contexto(request, body.clase_id)
  resultado = await run_in_threadpool(_apartar, body, s, clase, activas)
  _sincronizar_en_segundo_plano(clase["id"])
  return resultado


def _directa(reserva_id: str) -> dict:
  fila = supabase.table("reservas").select("id, clase_id, origen, estatus, nombre_externo, cliente_id")\
    .eq("id", reserva_id).limit(1).execute().data
  if not fila or (fila[0].get("origen") or "") != ORIGEN or fila[0]["estatus"] == "Cancelada":
    raise HTTPException(status_code=404, detail="Esa reserva directa ya no existe.")
  return fila[0]


class NotaIn(BaseModel):
  reserva_id: str
  nota: str


def _cambiar_nota(body: NotaIn, s: dict):
  nota = _nota_valida(body.nota)
  r = _directa(body.reserva_id)
  clase = _clase(r["clase_id"])
  supabase.table("reservas").update({"nombre_externo": nota}).eq("id", r["id"]).execute()
  _registrar(s, clase, "cambió la nota de una reserva directa", r["id"], nota, "UPDATE")
  return {"ok": True}


@router.post("/nota")
async def cambiar_nota(body: NotaIn, request: Request):
  s = await run_in_threadpool(_staff, request)
  return await run_in_threadpool(_cambiar_nota, body, s)


class QuitarIn(BaseModel):
  reserva_id: str


def _quitar(body: QuitarIn, s: dict) -> str:
  r = _directa(body.reserva_id)
  clase = _clase(r["clase_id"])
  supabase.table("reservas").update({"estatus": "Cancelada"}).eq("id", r["id"]).execute()
  _registrar(s, clase, "liberó una reserva directa", r["id"], r.get("nombre_externo") or "", "UPDATE")
  return r["clase_id"]


@router.post("/quitar")
async def quitar(body: QuitarIn, request: Request):
  s = await run_in_threadpool(_staff, request)
  clase_id = await run_in_threadpool(_quitar, body, s)
  _sincronizar_en_segundo_plano(clase_id)
  return {"ok": True}
