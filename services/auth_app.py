# services/auth_app.py
# Quién está llamando: cliente de la app, staff del CRM o un script interno.
import os
from fastapi           import HTTPException, Request
from services.supabase import supabase


def es_interno(request: Request) -> bool:
  k = request.headers.get("x-internal-key")
  return bool(k) and k == os.getenv("SUPABASE_SERVICE_ROLE_KEY")


def _usuario_de_sesion(request: Request) -> tuple[str | None, str]:
  auth = request.headers.get("authorization", "")
  if not auth.lower().startswith("bearer "):
    raise HTTPException(status_code=401, detail="Sesión requerida")
  try:
    u = supabase.auth.get_user(auth[7:]).user
    return u.id, (u.email or "").lower()
  except Exception:
    raise HTTPException(status_code=401, detail="Sesión inválida o expirada")


def email_de_sesion(request: Request) -> str:
  return _usuario_de_sesion(request)[1]


def _staff_de(uid: str | None, email: str, columnas: str) -> dict | None:
  """Su ficha de staff: primero por su cuenta de acceso (así no depende de que el correo de la ficha y el del acceso
  sean iguales); si no, por correo. Con filas repetidas, la Activa primero."""
  if uid:
    st = supabase.table("staff").select(columnas).eq("supabase_user_id", uid).order("estatus").limit(1).execute().data
    if st:
      return st[0]
  st = supabase.table("staff").select(columnas).ilike("email", email).order("estatus").limit(1).execute().data
  return st[0] if st else None


def staff_de_sesion(request: Request, roles: list[str] | None = None) -> dict:
  if es_interno(request):
    return {"id": None, "nombre": "Sistema", "primer_apellido": "", "rol": "direccion"}
  uid, email = _usuario_de_sesion(request)
  st = _staff_de(uid, email, "id, nombre, primer_apellido, rol, estatus")
  if not st or st.get("estatus") != "Activo":
    raise HTTPException(status_code=403, detail="Solo staff activo")
  if roles and st.get("rol") not in roles:
    raise HTTPException(status_code=403, detail="No tienes permiso para esta acción")
  return st


def autorizar_cliente(request: Request, cliente_id: str) -> None:
  """El propio cliente o cualquier staff activo."""
  if es_interno(request):
    return
  uid, email = _usuario_de_sesion(request)
  cli = supabase.table("clientes").select("email").eq("id", cliente_id).limit(1).execute()
  if cli.data and (cli.data[0].get("email") or "").lower() == email:
    return
  st = _staff_de(uid, email, "estatus")
  if st and st.get("estatus") == "Activo":
    return
  raise HTTPException(status_code=403, detail="No autorizado")