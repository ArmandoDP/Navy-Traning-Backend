import os
import html as _html
import httpx
from datetime import datetime
from zoneinfo import ZoneInfo

RESEND_API_KEY = os.getenv("RESEND_API_KEY")
LOGO_URL        = "https://crm.navytrainingcenter.com/email/logo-navy.png"
LOGO_BLANCO_URL = "https://crm.navytrainingcenter.com/images/navy-icon-white.png"   # para los encabezados oscuros

MESES = ["enero","febrero","marzo","abril","mayo","junio","julio","agosto",
         "septiembre","octubre","noviembre","diciembre"]

CDMX = ZoneInfo("America/Mexico_City")


def _ahora() -> datetime:
  # El servidor está en UTC: los correos siempre con la hora de la Ciudad de México
  return datetime.now(CDMX)


def _fecha_legible(dt: datetime) -> str:
  hora = dt.strftime('%I:%M').lstrip('0') + (' am' if dt.hour < 12 else ' pm')
  return f"{dt.day} de {MESES[dt.month - 1]} de {dt.year}, {hora}"

HTML_TEMPLATE = """<!doctype html><html><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1"></head>
<body style="margin:0;padding:0;background:#f0f2f5;font-family:Arial,Helvetica,sans-serif">
<span style="display:none;font-size:1px;color:#f0f2f5;line-height:1px;max-height:0;max-width:0;opacity:0;overflow:hidden">Tu comprobante de compra en Navy Training Center.</span>
<table width="100%" cellpadding="0" cellspacing="0" border="0" style="background:#f0f2f5;padding:40px 16px">
<tr><td align="center">
<table width="520" cellpadding="0" cellspacing="0" border="0" style="max-width:520px;width:100%">

  <tr><td style="background:#171B24;border-radius:24px 24px 0 0;padding:40px 48px 32px;text-align:center">
    <img src="{{LOGO_URL}}" alt="NAVY" width="130" style="display:block;width:130px;height:auto;margin:0 auto 20px">
    <div style="width:52px;height:52px;background:#22c55e;border-radius:50%;margin:0 auto 16px;line-height:52px;font-size:24px;color:#fff">&#10003;</div>
    <p style="color:#fff;font-size:22px;font-weight:900;margin:0;letter-spacing:-0.4px">Compra confirmada</p>
    <p style="color:#6b7280;font-size:12px;margin:6px 0 0;letter-spacing:2px;text-transform:uppercase">Comprobante de pago</p>
  </td></tr>

  <tr><td style="background:#ffffff;padding:40px 48px">
    <p style="color:#374151;font-size:15px;line-height:24px;margin:0 0 28px">
      Hola <strong>{{NOMBRE1}}</strong>, este es el comprobante de tu compra en Navy Training Center. Guárdalo para cualquier aclaración.
    </p>

    <table width="100%" cellpadding="0" cellspacing="0" border="0" style="background:#f9fafb;border:2px solid #e5e7eb;border-radius:18px;overflow:hidden;margin-bottom:24px">
      {{ITEMS_HTML}}
      <tr><td style="padding:18px 24px;background:#171B24">
        <table width="100%" cellpadding="0" cellspacing="0" border="0">
          <tr>
            <td style="color:#9ca3af;font-size:12px;font-weight:700;letter-spacing:2px;text-transform:uppercase">Total</td>
            <td align="right" style="color:#ffffff;font-size:22px;font-weight:900">${{MONTO}} MXN</td>
          </tr>
        </table>
      </td></tr>
    </table>

    <table width="100%" cellpadding="0" cellspacing="0" border="0" style="border:1px solid #f3f4f6;border-radius:14px;overflow:hidden">
      <tr><td style="padding:12px 20px;background:#fafafa;border-bottom:1px solid #f3f4f6">
        <table width="100%" cellpadding="0" cellspacing="0" border="0"><tr>
          <td style="color:#9ca3af;font-size:12px">Fecha</td>
          <td align="right" style="color:#111;font-size:12px;font-weight:700">{{FECHA}}</td>
        </tr></table>
      </td></tr>
      <tr><td style="padding:12px 20px;background:#fafafa;border-bottom:1px solid #f3f4f6">
        <table width="100%" cellpadding="0" cellspacing="0" border="0"><tr>
          <td style="color:#9ca3af;font-size:12px">Método de pago</td>
          <td align="right" style="color:#111;font-size:12px;font-weight:700">{{METODO}}</td>
        </tr></table>
      </td></tr>
      {{SUCURSAL_ROW}}
      <tr><td style="padding:12px 20px;background:#fafafa">
        <table width="100%" cellpadding="0" cellspacing="0" border="0"><tr>
          <td style="color:#9ca3af;font-size:12px">Folio</td>
          <td align="right" style="color:#111;font-size:12px;font-weight:700">{{FOLIO}}</td>
        </tr></table>
      </td></tr>
    </table>

    <p style="color:#d1d5db;font-size:12px;line-height:20px;margin:28px 0 0;text-align:center">
      ¿Dudas sobre este cargo? Escríbenos a <a href="mailto:contacto@navytrainingcenter.com" style="color:#111">contacto@navytrainingcenter.com</a>
    </p>
  </td></tr>

  <tr><td style="background:#f9fafb;border-radius:0 0 24px 24px;padding:24px 48px;text-align:center;border:1px solid #e5e7eb;border-top:none">
    <p style="color:#9ca3af;font-size:10px;letter-spacing:2px;text-transform:uppercase;margin:0 0 4px;font-weight:700">Navy Training Center</p>
    <p style="color:#d1d5db;font-size:10px;margin:0">&copy; 2026 &middot; navytrainingcenter.com</p>
  </td></tr>

</table>
</td></tr>
</table>
</body></html>"""

ITEM_ROW_TEMPLATE = """<tr><td style="padding:14px 24px;border-bottom:1px solid #e5e7eb">
  <table width="100%" cellpadding="0" cellspacing="0" border="0"><tr>
    <td style="color:#111;font-size:14px;font-weight:700">{nombre}{cantidad_str}</td>
    <td align="right" style="color:#374151;font-size:14px;font-weight:700">${monto}</td>
  </tr></table>
</td></tr>"""

SUCURSAL_ROW_TEMPLATE = """<tr><td style="padding:12px 20px;background:#fafafa;border-bottom:1px solid #f3f4f6">
  <table width="100%" cellpadding="0" cellspacing="0" border="0"><tr>
    <td style="color:#9ca3af;font-size:12px">Sucursal</td>
    <td align="right" style="color:#111;font-size:12px;font-weight:700">{sucursal}</td>
  </tr></table>
</td></tr>"""


async def enviar_comprobante_compra(
  email: str,
  nombre: str,
  monto: float,
  metodo_pago: str,
  folio: str,
  concepto: str = None,
  items: list = None,          # [{ "nombre": str, "cantidad": int, "monto": float }]
  sucursal_nombre: str = None,
) -> bool:
  """Envía el comprobante de compra. Usa `concepto` para un solo renglón
  (membresías/paquetes) o `items` para un desglose (ej. The Galley)."""
  if not email:
    print("enviar_comprobante_compra: sin email, se omite envío")
    return False

  nombre1 = (nombre or "").split(" ")[0] or "cliente"

  if items:
    items_html = "".join(
      ITEM_ROW_TEMPLATE.format(
        nombre=it["nombre"],
        cantidad_str=f" &times;{it['cantidad']}" if it.get("cantidad", 1) != 1 else "",
        monto=f"{it['monto']:,.2f}",
      ) for it in items
    )
  else:
    items_html = ITEM_ROW_TEMPLATE.format(nombre=concepto or "Compra", cantidad_str="", monto=f"{monto:,.2f}")

  sucursal_row = SUCURSAL_ROW_TEMPLATE.format(sucursal=sucursal_nombre) if sucursal_nombre else ""

  html = (HTML_TEMPLATE
    .replace("{{LOGO_URL}}", LOGO_BLANCO_URL)
    .replace("{{NOMBRE1}}", nombre1)
    .replace("{{ITEMS_HTML}}", items_html)
    .replace("{{MONTO}}", f"{monto:,.2f}")
    .replace("{{FECHA}}", _fecha_legible(_ahora()))
    .replace("{{METODO}}", metodo_pago or "Tarjeta")
    .replace("{{SUCURSAL_ROW}}", sucursal_row)
    .replace("{{FOLIO}}", str(folio or "—"))
  )

  concepto_subject = concepto or (items[0]["nombre"] if items else "tu compra")

  async with httpx.AsyncClient(timeout=15.0) as client:
    res = await client.post(
      "https://api.resend.com/emails",
      headers={ "Authorization": f"Bearer {RESEND_API_KEY}", "Content-Type": "application/json" },
      json={
        "from":    "Navy Training Center <noreply@navytrainingcenter.com>",
        "to":      email,
        "subject": f"🧾 Comprobante de compra — {concepto_subject}",
        "html":    html,
      },
    )
    print("Comprobante compra response:", res.status_code, res.text)
    return res.status_code in (200, 201)


# ─── The Galley: comprobante de pedido de la app (con fotos y número de pedido) ─────────────────
GALLEY_TEMPLATE = """<!doctype html><html><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1"></head>
<body style="margin:0;padding:0;background:#f0f2f5;font-family:Arial,Helvetica,sans-serif">
<span style="display:none;font-size:1px;color:#f0f2f5;line-height:1px;max-height:0;max-width:0;opacity:0;overflow:hidden">Tu pedido #{{FOLIO_PEDIDO}} de The Galley está confirmado. Muéstralo en la barra para recogerlo.</span>
<table width="100%" cellpadding="0" cellspacing="0" border="0" style="background:#f0f2f5;padding:32px 12px">
<tr><td align="center">
<table width="520" cellpadding="0" cellspacing="0" border="0" style="max-width:520px;width:100%">

  <tr><td style="background:#171B24;border-radius:24px 24px 0 0;padding:36px 40px 30px;text-align:center">
    <img src="{{LOGO_URL}}" alt="NAVY" width="120" style="display:block;width:120px;height:auto;margin:0 auto 18px">
    <div style="width:52px;height:52px;background:#22c55e;border-radius:50%;margin:0 auto 14px;line-height:52px;font-size:24px;color:#fff">&#10003;</div>
    <p style="color:#fff;font-size:23px;font-weight:900;margin:0;letter-spacing:-0.4px">¡Pedido confirmado!</p>
    <p style="color:#6b7280;font-size:11px;margin:6px 0 0;letter-spacing:3px;text-transform:uppercase">The Galley &middot; Comprobante</p>
  </td></tr>

  <tr><td style="background:#ffffff;padding:32px 36px 28px">
    <p style="color:#374151;font-size:15px;line-height:24px;margin:0 0 22px">
      Hola <strong>{{NOMBRE1}}</strong>, ya recibimos tu pedido y lo estamos preparando en <strong>The Galley de {{SUCURSAL}}</strong>.
    </p>

    <table width="100%" cellpadding="0" cellspacing="0" border="0" style="border:2px dashed #d1d5db;border-radius:18px;margin-bottom:26px">
      <tr><td style="padding:18px 16px;text-align:center">
        <p style="color:#9ca3af;font-size:10px;font-weight:700;letter-spacing:3px;text-transform:uppercase;margin:0">Tu número de pedido</p>
        <p style="color:#171B24;font-size:52px;font-weight:900;letter-spacing:-2px;margin:4px 0 2px;line-height:1.1">#{{FOLIO_PEDIDO}}</p>
        <p style="color:#4b5563;font-size:13px;margin:0">Muéstralo en la barra de The Galley para recogerlo</p>
      </td></tr>
    </table>

    <p style="color:#9ca3af;font-size:10px;font-weight:700;letter-spacing:2px;text-transform:uppercase;margin:0 0 6px">Tu pedido</p>
    <table width="100%" cellpadding="0" cellspacing="0" border="0">
      {{ITEMS_HTML}}
    </table>

    <table width="100%" cellpadding="0" cellspacing="0" border="0" style="margin-top:10px">
      {{AHORRO_HTML}}
      <tr><td style="padding:16px 20px;background:#171B24;border-radius:14px">
        <table width="100%" cellpadding="0" cellspacing="0" border="0"><tr>
          <td style="color:#9ca3af;font-size:11px;font-weight:700;letter-spacing:2px;text-transform:uppercase">Total pagado</td>
          <td align="right" style="color:#ffffff;font-size:22px;font-weight:900">${{TOTAL}} MXN</td>
        </tr></table>
      </td></tr>
    </table>

    <table width="100%" cellpadding="0" cellspacing="0" border="0" style="background:#f6f7f9;border-radius:14px;margin-top:14px">
      {{DATOS_HTML}}
    </table>

    <table width="100%" cellpadding="0" cellspacing="0" border="0" style="background:#f0fdf4;border-radius:14px;margin-top:14px">
      <tr><td style="padding:14px 18px;color:#166534;font-size:13px;line-height:20px">
        &#128276;&nbsp; Te mandamos una notificación a la app cuando tu pedido esté <strong>listo para recoger</strong>. También lo ves en Perfil &rsaquo; Mis compras.
      </td></tr>
    </table>

    <p style="color:#9ca3af;font-size:11px;line-height:18px;margin:22px 0 0;text-align:center">
      Los pedidos se entregan solo en la sucursal donde se pidieron y no tienen reembolso.<br>
      ¿Dudas? Escríbenos a <a href="mailto:contacto@navytrainingcenter.com" style="color:#111">contacto@navytrainingcenter.com</a>
    </p>
  </td></tr>

  <tr><td style="background:#f9fafb;border-radius:0 0 24px 24px;padding:22px 40px;text-align:center;border:1px solid #e5e7eb;border-top:none">
    <p style="color:#9ca3af;font-size:10px;letter-spacing:2px;text-transform:uppercase;margin:0 0 4px;font-weight:700">Navy Training Center</p>
    <p style="color:#d1d5db;font-size:10px;margin:0">&copy; {{ANIO}} &middot; navytrainingcenter.com</p>
  </td></tr>

</table>
</td></tr>
</table>
</body></html>"""

GALLEY_ITEM = """<tr><td style="padding:10px 0;border-bottom:1px solid #f1f3f6">
  <table width="100%" cellpadding="0" cellspacing="0" border="0"><tr>
    <td width="56" valign="middle">{foto}</td>
    <td valign="middle" style="padding-left:12px">
      <p style="color:#111;font-size:14px;font-weight:700;margin:0">{nombre}</p>
      <p style="color:#9ca3af;font-size:12px;margin:2px 0 0">{cantidad} &times; ${precio}</p>
    </td>
    <td align="right" valign="middle" style="color:#111;font-size:14px;font-weight:700;white-space:nowrap">${subtotal}</td>
  </tr></table>
</td></tr>"""

GALLEY_FOTO = """<img src="{url}" alt="" width="52" height="52" style="display:block;width:52px;height:52px;border-radius:12px;object-fit:cover;border:0">"""
GALLEY_SIN_FOTO = """<table cellpadding="0" cellspacing="0" border="0"><tr><td width="52" height="52" align="center" valign="middle"
  style="width:52px;height:52px;background:#f1f3f6;border-radius:12px;color:#b6bcc6;font-size:20px">&#9679;</td></tr></table>"""

GALLEY_DATO = """<tr><td style="padding:11px 18px;{borde}">
  <table width="100%" cellpadding="0" cellspacing="0" border="0"><tr>
    <td style="color:#9ca3af;font-size:12px">{etiqueta}</td>
    <td align="right" style="color:#111;font-size:12px;font-weight:700">{valor}</td>
  </tr></table>
</td></tr>"""


async def enviar_comprobante_galley(
  email: str,
  nombre: str,
  folio_pedido,
  items: list,                 # [{ "nombre", "cantidad", "precio", "subtotal", "imagen" (URL o None) }]
  total: float,
  metodo_pago: str,
  sucursal_nombre: str,
  folio_pago: str,
  ahorro: float = 0.0,
) -> bool:
  """Comprobante de un pedido de The Galley hecho en la app: número de pedido grande, fotos y datos del pago."""
  if not email:
    print("enviar_comprobante_galley: sin email, se omite envío")
    return False

  e = lambda t: _html.escape(str(t or ""))
  nombre1 = (nombre or "").split(" ")[0] or "cliente"
  ahora = _ahora()

  items_html = "".join(
    GALLEY_ITEM.format(
      foto=GALLEY_FOTO.format(url=e(it["imagen"])) if it.get("imagen") else GALLEY_SIN_FOTO,
      nombre=e(it["nombre"]), cantidad=it.get("cantidad", 1),
      precio=f"{float(it.get('precio') or 0):,.2f}", subtotal=f"{float(it.get('subtotal') or 0):,.2f}",
    ) for it in items
  )

  ahorro_html = ""
  if ahorro and ahorro > 0:
    ahorro_html = f"""<tr><td style="padding:0 4px 10px">
      <table width="100%" cellpadding="0" cellspacing="0" border="0">
        <tr><td style="color:#6b7280;font-size:13px;padding:3px 0">Subtotal</td><td align="right" style="color:#111;font-size:13px;font-weight:700">${total + ahorro:,.2f}</td></tr>
        <tr><td style="color:#16a34a;font-size:13px;padding:3px 0">Promoción</td><td align="right" style="color:#16a34a;font-size:13px;font-weight:700">&minus;${ahorro:,.2f}</td></tr>
      </table></td></tr>"""

  datos = [("Fecha", _fecha_legible(ahora)), ("Método de pago", metodo_pago or "Tarjeta"),
           ("Recoges en", f"The Galley · {sucursal_nombre}"), ("Folio", folio_pago or "—")]
  datos_html = "".join(
    GALLEY_DATO.format(etiqueta=k, valor=e(v), borde="" if i == len(datos) - 1 else "border-bottom:1px solid #eceef1")
    for i, (k, v) in enumerate(datos)
  )

  html = (GALLEY_TEMPLATE
    .replace("{{LOGO_URL}}", LOGO_BLANCO_URL)
    .replace("{{NOMBRE1}}", e(nombre1))
    .replace("{{SUCURSAL}}", e(sucursal_nombre))
    .replace("{{FOLIO_PEDIDO}}", e(folio_pedido))
    .replace("{{ITEMS_HTML}}", items_html)
    .replace("{{AHORRO_HTML}}", ahorro_html)
    .replace("{{TOTAL}}", f"{total:,.2f}")
    .replace("{{DATOS_HTML}}", datos_html)
    .replace("{{ANIO}}", str(ahora.year))
  )

  async with httpx.AsyncClient(timeout=15.0) as client:
    res = await client.post(
      "https://api.resend.com/emails",
      headers={ "Authorization": f"Bearer {RESEND_API_KEY}", "Content-Type": "application/json" },
      json={
        "from":    "Navy Training Center <noreply@navytrainingcenter.com>",
        "to":      email,
        "subject": f"Tu pedido #{folio_pedido} de The Galley está confirmado",
        "html":    html,
      },
    )
    print("Comprobante Galley response:", res.status_code, res.text)
    return res.status_code in (200, 201)