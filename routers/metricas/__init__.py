"""
routers/metricas — los números de los tableros (Dashboard, Crecimiento, Operación, Finanzas) y las listas
que hay detrás de cada número. Los cálculos viven en la base (metricas.sql): aquí solo se validan permisos,
se arma el periodo y se llama a la función que toca.

  GET /metricas/dashboard?periodo=mes&sucursal_id=
  GET /metricas/crecimiento?periodo=mes&sucursal_id=
  GET /metricas/operacion?periodo=mes&sucursal_id=
  GET /metricas/finanzas?periodo=mes&sucursal_id=
  GET /metricas/detalle/{lista}?periodo=mes&sucursal_id=&extra=

Registrar en main.py:
  from routers.metricas import router as metricas_router
  app.include_router(metricas_router, prefix="/metricas")
"""
from fastapi import APIRouter
from .dashboard import router as dashboard_router
from .crecimiento import router as crecimiento_router
from .operacion import router as operacion_router
from .finanzas import router as finanzas_router
from .detalle import router as detalle_router

router = APIRouter(tags=["Métricas"])
router.include_router(dashboard_router)
router.include_router(crecimiento_router)
router.include_router(operacion_router)
router.include_router(finanzas_router)
router.include_router(detalle_router)