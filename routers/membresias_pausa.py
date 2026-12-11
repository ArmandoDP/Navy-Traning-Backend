# routers/membresias_pausa.py  →  prefijo /membresias
# Pausar y reanudar una membresía de un cliente Navy (las de TotalPass y Wellhub no se pausan).
# Antes el CRM hacía 3 escrituras sueltas desde el navegador, sin revisar si alguna fallaba y con la fecha en UTC
# (después de las 6 pm CDMX la pausa "empezaba" un día después). Ahora todo pasa aquí, en un solo lugar:
# fechas en hora de CDMX, permisos de Dirección y Gerencia, validaciones, aviso claro si algo falla y registro.
from datetime import date, datetime, timedelta, timezone
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel
from services.supabase import supabase
from services.auth_app import staff_de_sesion
from services.stripe_activacion import hoy_cdmx
from services.estado_clientes import sincronizar_cliente

router = APIRouter()

ROLES_PAUSA = ["direccion", "gerente"]
MODOS_SIN_FECHA = ("congelar_espera", "empezar_hoy")
SEL = ("id, cliente_id, estatus, fecha_inicio, fecha_fin, fecha_fin_original, fecha_inicio_pausa, dias_pausa_programados, "
       "activacion_pendiente, activada_at, stripe_sincronizada, stripe_subscription_id, origen, paquetes(nombre, vigencia_dias), clientes(nombre_completo, sucursal_id)")


class PausaIn(BaseModel):
  membresia_id: str
  dias: int
  motivo: str | None = None
  notas: str | None = None
  modo: str | None = None          # solo si la membresía aún no tiene fecha de fin: "congelar_espera" | "empezar_hoy"


class ReanudarIn(BaseModel):
  membresia_id: str
  tipo: str = "proporcional"       # "original" (deshacer una pausa por error) | "proporcional" (pausa normal)


def _fecha(valor) -> date | None:
  return date.fromisoformat(str(valor)[:10]) if valor else None


def _dmy(d: date | None) -> str:
  return d.strftime("%d/%m/%Y") if d else "—"


def _cargar(membresia_id: str) -> dict:
  r = supabase.table("membresias").select(SEL).eq("id", membresia_id).limit(1).execute()
  if not r.data:
    raise HTTPException(status_code=404, detail="Membresía no encontrada")
  m = r.data[0]
  if str(m.get("origen") or "").strip().lower() in ("totalpass", "wellhub"):
    raise HTTPException(status_code=400, detail="Las membresías de TotalPass y Wellhub no se pausan desde aquí.")
  return m


def _quien(staff: dict) -> str:
  return " ".join(f"{staff.get('nombre') or ''} {staff.get('primer_apellido') or ''}".split()) or "Alguien del equipo"


def _log(staff: dict, m: dict, tipo: str, texto: str, meta: dict):
  try:
    supabase.table("actividad_log").insert({
      "tipo": tipo, "tabla": "membresias", "accion": "UPDATE", "descripcion": texto,
      "metadata": {"membresia_id": m["id"], "cliente_id": m["cliente_id"], **meta},
      "sucursal_id": (m.get("clientes") or {}).get("sucursal_id"), "staff_id": staff.get("id"),
    }).execute()
  except Exception as e:                               # el registro nunca debe tirar la operación ya hecha
    print("membresias_pausa log:", e)


def _revertir(m: dict, campos: list[str]):
  """Si falla un paso después de cambiar la membresía, la deja como estaba."""
  try:
    supabase.table("membresias").update({k: m.get(k) for k in campos}).eq("id", m["id"]).execute()
  except Exception as e:
    print("membresias_pausa: no se pudo revertir", m["id"], e)


@router.post("/pausar")
async def pausar(body: PausaIn, request: Request):
  staff = staff_de_sesion(request, roles=ROLES_PAUSA)
  dias = int(body.dias or 0)
  if dias < 1 or dias > 365:
    raise HTTPException(status_code=400, detail="Los días de pausa deben ser entre 1 y 365.")
  m = _cargar(body.membresia_id)
  if m.get("estatus") != "Activa":
    raise HTTPException(status_code=400, detail=f"Solo se puede pausar una membresía activa (esta está '{m.get('estatus')}').")

  hoy = hoy_cdmx()
  vig = (m.get("paquetes") or {}).get("vigencia_dias") or 30
  fin = _fecha(m.get("fecha_fin"))
  upd: dict = {"estatus": "Pausada", "fecha_inicio_pausa": hoy.isoformat(), "dias_pausa_programados": dias}
  original = nuevo_fin = None
  detalle_modo = ""

  if m.get("activacion_pendiente"):
    # Aún no hace su primera reserva (sus días cuentan desde ahí): Dirección/Gerencia elige qué pasa con la pausa.
    # Esta elección existe SOLO para estas membresías.
    if body.modo not in MODOS_SIN_FECHA:
      raise HTTPException(status_code=400, detail="Esta membresía aún no empieza su vigencia: elige si se congela la espera o si empieza a contar hoy.")
    if body.modo == "empezar_hoy":
      original  = hoy + timedelta(days=vig)
      nuevo_fin = original + timedelta(days=dias)
      upd.update({"fecha_inicio": hoy.isoformat(), "activacion_pendiente": False,
                  "activada_at": datetime.now(timezone.utc).isoformat(),
                  "fecha_fin_original": original.isoformat(), "fecha_fin": nuevo_fin.isoformat()})
      detalle_modo = "empezó a contar su vigencia hoy"
    else:
      detalle_modo = "se congeló la espera de su primera reserva"
      if fin is not None:                             # si traía un plazo de espera con fecha, se recorre lo mismo
        original  = fin
        nuevo_fin = fin + timedelta(days=dias)
        upd.update({"fecha_fin_original": original.isoformat(), "fecha_fin": nuevo_fin.isoformat()})
  elif fin is None:
    raise HTTPException(status_code=400, detail="Esta membresía no tiene fecha de vencimiento, así que no se puede pausar.")
  else:
    if fin < hoy:
      raise HTTPException(status_code=400, detail=f"Esta membresía ya venció el {_dmy(fin)}: no se puede pausar.")
    original  = fin                                   # la fecha que tenía justo antes de esta pausa
    nuevo_fin = fin + timedelta(days=dias)
    upd.update({"fecha_fin_original": original.isoformat(), "fecha_fin": nuevo_fin.isoformat()})

  if m.get("stripe_subscription_id") and nuevo_fin:
    upd["stripe_sincronizada"] = False                # el proceso de Stripe mueve el siguiente cobro a la nueva fecha

  antes = list(upd.keys())
  r = supabase.table("membresias").update(upd).eq("id", m["id"]).eq("estatus", "Activa").execute()
  if not r.data:
    raise HTTPException(status_code=409, detail="La membresía cambió mientras se pausaba. Actualiza la ficha e intenta de nuevo.")

  motivo = (body.motivo or "Solicitud del cliente").strip()
  if body.notas and body.notas.strip():
    motivo += f" - {body.notas.strip()}"
  if detalle_modo:
    motivo += f" ({detalle_modo})"
  try:
    supabase.table("membresia_pausas").insert({
      "cliente_id": m["cliente_id"], "membresia_id": m["id"], "dias_pausados": dias,
      "fecha_inicio_pausa": hoy.isoformat(),
      "fecha_fin_original": original.isoformat() if original else None,
      "nueva_fecha_fin":    nuevo_fin.isoformat() if nuevo_fin else None,
      "motivo": motivo, "evento": "PAUSA", "creado_por": staff.get("id"),
    }).execute()
  except Exception as e:
    _revertir(m, antes)
    print("membresias_pausa: falló el registro de la pausa", e)
    raise HTTPException(status_code=500, detail="No se pudo registrar la pausa, así que no se aplicó. Intenta de nuevo.")

  sincronizar_cliente(m["cliente_id"])
  regresa = hoy + timedelta(days=dias)
  plan, cliente = (m.get("paquetes") or {}).get("nombre", ""), (m.get("clientes") or {}).get("nombre_completo", "")
  _log(staff, m, "membresia_pausada",
       f"{_quien(staff)} pausó {plan} de {cliente} por {dias} días (regresa el {_dmy(regresa)})"
       + (f"; nuevo vencimiento {_dmy(nuevo_fin)}" if nuevo_fin else f"; {detalle_modo}"),
       {"dias": dias, "modo": body.modo, "fecha_fin_antes": m.get("fecha_fin"), "fecha_fin_despues": nuevo_fin.isoformat() if nuevo_fin else None})
  return {"ok": True, "regresa": regresa.isoformat(), "nueva_fecha_fin": nuevo_fin.isoformat() if nuevo_fin else None}


@router.post("/reanudar")
async def reanudar(body: ReanudarIn, request: Request):
  staff = staff_de_sesion(request, roles=ROLES_PAUSA)
  if body.tipo not in ("original", "proporcional"):
    raise HTTPException(status_code=400, detail="Tipo de reanudación inválido.")
  m = _cargar(body.membresia_id)
  if m.get("estatus") != "Pausada":
    raise HTTPException(status_code=400, detail=f"Esta membresía no está pausada (está '{m.get('estatus')}').")

  hoy = hoy_cdmx()
  inicio = _fecha(m.get("fecha_inicio_pausa")) or hoy
  programados = int(m.get("dias_pausa_programados") or 0)
  reales = max(0, (hoy - inicio).days)
  if programados:
    reales = min(reales, programados)                 # no se suman más días de los que se pausaron

  fin_actual = _fecha(m.get("fecha_fin"))
  original = nuevo_fin = None
  upd: dict = {"estatus": "Activa", "fecha_inicio_pausa": None, "dias_pausa_programados": 0}
  if fin_actual is not None:
    original  = _fecha(m.get("fecha_fin_original")) or fin_actual
    nuevo_fin = original if body.tipo == "original" else original + timedelta(days=reales)
    if nuevo_fin < hoy:
      raise HTTPException(status_code=400, detail=f"Con esa opción la membresía vencería el {_dmy(nuevo_fin)}, que ya pasó. Usa el ajuste proporcional.")
    upd["fecha_fin"] = nuevo_fin.isoformat()
    if m.get("stripe_subscription_id") and nuevo_fin != fin_actual:
      upd["stripe_sincronizada"] = False              # el proceso de Stripe mueve el siguiente cobro

  antes = list(upd.keys())
  r = supabase.table("membresias").update(upd).eq("id", m["id"]).eq("estatus", "Pausada").execute()
  if not r.data:
    raise HTTPException(status_code=409, detail="La membresía cambió mientras se reanudaba. Actualiza la ficha e intenta de nuevo.")

  dias_evento = 0 if body.tipo == "original" else reales
  try:
    supabase.table("membresia_pausas").insert({
      "cliente_id": m["cliente_id"], "membresia_id": m["id"], "dias_pausados": dias_evento,
      "fecha_inicio_pausa": inicio.isoformat(),
      "fecha_fin_original": original.isoformat() if original else None,
      "nueva_fecha_fin":    nuevo_fin.isoformat() if nuevo_fin else None,
      "motivo": f"Reanudación ({'Restaurar vigencia original' if body.tipo == 'original' else f'Ajuste proporcional de {reales} días'})",
      "evento": "REANUDAR", "creado_por": staff.get("id"),
    }).execute()
  except Exception as e:
    _revertir(m, antes + ["fecha_inicio_pausa", "dias_pausa_programados"])
    print("membresias_pausa: falló el registro de la reanudación", e)
    raise HTTPException(status_code=500, detail="No se pudo registrar la reanudación, así que no se aplicó. Intenta de nuevo.")

  sincronizar_cliente(m["cliente_id"])
  plan, cliente = (m.get("paquetes") or {}).get("nombre", ""), (m.get("clientes") or {}).get("nombre_completo", "")
  _log(staff, m, "membresia_reanudada",
       f"{_quien(staff)} reanudó {plan} de {cliente}" + (f": vence el {_dmy(nuevo_fin)}" if nuevo_fin else " (sigue en espera de su primera reserva)"),
       {"tipo": body.tipo, "dias_reales": reales, "fecha_fin_despues": nuevo_fin.isoformat() if nuevo_fin else None})
  return {"ok": True, "nueva_fecha_fin": nuevo_fin.isoformat() if nuevo_fin else None, "dias_reales": reales}
