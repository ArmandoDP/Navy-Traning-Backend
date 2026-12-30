from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from dotenv import load_dotenv
from routers import (
  crons, pagos, totalpass, totalpass_booking, totalpass_checkin, clientes, clases, wellhub,
  confirmar_reserva, sincronizacion, editar_clase, stripe_pagos, membresias, membresias_pausa, soporte, cobros, estado_clientes, metas, lista_espera, mis_pagos, clientes_admin, promociones,
  checador,web_reservas, web_membresias
)
from routers.checador import generar_clases_impartidas, cerrar_salidas_olvidadas
from routers.totalpass_booking import reintentar_totalpass_pendientes
from routers.staff_admin import router as staff_admin_router
from routers.cambio_coach import router as cambio_coach_router
from routers.fitpass import router as fitpass_router
from routers.reserva_directa import router as reserva_directa_router
from routers.metricas import router as metricas_router
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from services.pausas import reanudar_pausas_vencidas
from services.planes import avanzar_planes
from routers.reportes import router as reportes_router
from routers import auth_publico, plataformas
from routers import galley_app
from services.aviso_migracion import avisar_vencimientos_migracion
from services.push import (
  check_recordatorios_clase,
  check_membresias_por_vencer,
  check_no_shows,
  check_clases_en_curso,
)
from services.estado_clientes import sincronizar_todos as sincronizar_estado_clientes
from services.metas import evaluar_todas as evaluar_metas, recordatorio_noche as recordatorio_metas
from services.lista_espera import procesar_eventos as avisos_lista_espera, cerrar_listas as cerrar_listas_espera
from services.tarjetas import recordatorio_tarjeta
from services.bajas import revisar_bajas
from services.membresias_pendientes import (
  sincronizar_stripe_membresias,
  activar_membresias_por_tiempo,
  invitar_a_reservar,
)

load_dotenv()

app = FastAPI(title="Navy Backend")

# Si algo truena, se responde con el error real (y con CORS, porque este atrapador va DENTRO del CORS):
# así el CRM y la app ven qué pasó en lugar de un "Load failed" / "Failed to fetch".
from fastapi.responses import JSONResponse
import traceback

@app.middleware("http")
async def atrapar_errores(request, call_next):
  try:
    return await call_next(request)
  except Exception as e:
    print(f"💥 {request.method} {request.url.path}: {e}")
    traceback.print_exc()
    return JSONResponse(status_code=500, content={"detail": f"Error del servidor: {str(e)[:200]}"})

app.add_middleware(
  CORSMiddleware,
  allow_origins=[
    "http://localhost:3000",
    "https://crm.navytrainingcenter.com",
    "http://localhost:4321",
    "http://localhost:4322",
    "http://localhost:4323",
    "https://navytrainingcenter.com",
    "https://www.navytrainingcenter.com",
  ],
  allow_origin_regex=r"https://navy-training-web(-[a-z0-9-]+)?\.vercel\.app",
  allow_methods=["*"],
  allow_headers=["*"],
)

# Routers
app.include_router(auth_publico.router, prefix="/auth", tags=["Login"])
app.include_router(crons.router,             prefix="/crons")
app.include_router(pagos.router,             prefix="/pagos")              # OrkestaPay (apagado)
app.include_router(totalpass.router,         prefix="/totalpass")
app.include_router(totalpass_booking.router, prefix="/totalpass-booking")
app.include_router(totalpass_checkin.router, prefix="/totalpass-checkin")
app.include_router(clientes.router,          prefix="/clientes")
app.include_router(clases.router,            prefix="/clases")
app.include_router(reportes_router, prefix="/reportes")
app.include_router(web_reservas.router, prefix="/web")
app.include_router(web_membresias.router, prefix="/web")
app.include_router(galley_app.router, prefix="/galley")
app.include_router(editar_clase.router,      prefix="/clases")             # /clases/actualizar
app.include_router(wellhub.router,           prefix="/wellhub")
app.include_router(sincronizacion.router,    prefix="/sync")               # /sync/cupos
app.include_router(stripe_pagos.router,      prefix="/stripe")             # pagos con Stripe
app.include_router(membresias.router,        prefix="/membresias")         # fechas de membresías
app.include_router(membresias_pausa.router,  prefix="/membresias")         # pausar y reanudar membresías
app.include_router(soporte.router,           prefix="/soporte")            # diagnóstico de clientes
app.include_router(cobros.router,            prefix="/cobros")             # cobrar sin terminal
app.include_router(estado_clientes.router,   prefix="/clientes-estado")    # plan y estado de clientes
app.include_router(metas.router,             prefix="/metas")              # metas de entrenamiento
app.include_router(lista_espera.router,      prefix="/lista-espera")       # lista de espera de clases
app.include_router(mis_pagos.router,         prefix="/mis-pagos")          # historial, detalle, PDF y tarjeta
app.include_router(clientes_admin.router,    prefix="/clientes-admin")     # eliminar y unir clientes (dirección)
app.include_router(promociones.router,       prefix="/promociones")        # descuentos y promociones
app.include_router(plataformas.router,       prefix="/plataformas")        # Wellhub y TotalPass por sucursal
app.include_router(checador.router,          prefix="/checador")           # checador de staff y clases impartidas
app.include_router(confirmar_reserva.router)                               # sin prefix
app.include_router(staff_admin_router, prefix="/staff-admin")
app.include_router(cambio_coach_router, prefix="/cambio-coach")
app.include_router(fitpass_router, prefix="/fitpass")
app.include_router(reserva_directa_router, prefix="/reserva-directa")   # lugar apartado con nota, sin cliente
app.include_router(metricas_router, prefix="/metricas")                     # números de los tableros y sus listas

# Scheduler (horas en UTC: CDMX = UTC-6)
scheduler = AsyncIOScheduler()

@app.on_event("startup")
async def startup():
  scheduler.add_job(check_recordatorios_clase,     'cron', minute=0)
  scheduler.add_job(check_membresias_por_vencer,   'cron', hour=14, minute=0)
  scheduler.add_job(check_no_shows,                'cron', minute=30)
  scheduler.add_job(check_clases_en_curso,         'cron', minute='*/15')
  scheduler.add_job(sincronizar_stripe_membresias, 'interval', minutes=10)
  scheduler.add_job(revisar_bajas,                 'interval', minutes=5)        # cuentas borradas: que Stripe deje de cobrarles
  # (apagado) activar_membresias_por_tiempo: ya ningún plan se activa solo; corre desde la primera reserva
  scheduler.add_job(avanzar_planes,                'cron', minute='2,12,22,32,42,52')  # cada 10 min: cierra planes terminados y entra el siguiente de la fila
  scheduler.add_job(avisar_vencimientos_migracion, 'cron', hour=16, minute=0)    # 10:00 CDMX: "tu paquete de EasyFit termina"
  scheduler.add_job(reanudar_pausas_vencidas,      'cron', hour=6,  minute=2)    # 00:02 CDMX: termina la pausa
  scheduler.add_job(invitar_a_reservar,            'cron', hour=16, minute=0)    # 10:00 CDMX
  scheduler.add_job(sincronizar_estado_clientes,   'cron', minute=5)              # cada hora (incluye 00:05 CDMX)
  scheduler.add_job(evaluar_metas,                 'cron', minute='*/15')          # check-ins, días y semanas
  scheduler.add_job(recordatorio_metas,            'cron', hour=2, minute=0)       # 20:00 CDMX
  scheduler.add_job(avisos_lista_espera,           'interval', seconds=30)         # avisos de lista de espera
  scheduler.add_job(cerrar_listas_espera,          'interval', minutes=5)          # cierre de la asignación automática
  scheduler.add_job(recordatorio_tarjeta,          'cron', hour=17, minute=0)     # 11:00 CDMX: tarjeta antes de que venza el plan
  scheduler.add_job(generar_clases_impartidas,     'cron', minute='*/10')          # checador: lo que se paga por cada clase
  scheduler.add_job(cerrar_salidas_olvidadas,      'cron', minute='*/10')          # checador: salidas que nadie checó
  scheduler.add_job(reintentar_totalpass_pendientes, 'interval', minutes=5)        # TotalPass: reservas que quedaron a medias
  scheduler.start()

@app.on_event("shutdown")
async def shutdown():
  scheduler.shutdown()

@app.get("/")
def root():
  return { "status": "Navy Backend OK" }