-- Reabre al instante el plan por clases cuando se cancela una reserva y todavía le queda clase
-- (caso Elizabeth Lavié: la app marca el plan "Vencida" en cuanto se reserva la última clase;
--  al cancelar a tiempo, el plan se quedaba vencido hasta que avanzar_planes lo reabría, hasta 1 hora después).
-- Usa el mismo conteo y las mismas condiciones que el bloque 2b de avanzar_planes (clases_del_plan), así que no se contradicen:
--   - solo si el plan está "Vencida", no está pendiente de activar, sigue vigente por fecha y usadas < total.
--   - una cancelación tardía (clase_consumida = true) sigue contando como usada, así que NO reabre nada.
-- Si algo falla dentro del disparador, la cancelación se hace igual (nunca la bloquea).
-- Para volver atrás: rollback_trigger_reabrir_plan_al_cancelar.sql

CREATE OR REPLACE FUNCTION public.reabrir_plan_al_cancelar()
 RETURNS trigger
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO 'public'
AS $function$
DECLARE
  hoy DATE := (now() AT TIME ZONE 'America/Mexico_City')::date;
BEGIN
  BEGIN
    UPDATE membresias m SET estatus = 'Activa'
    FROM paquetes p
    WHERE m.id = NEW.membresia_id
      AND p.id = m.paquete_id
      AND m.estatus = 'Vencida'
      AND NOT coalesce(m.activacion_pendiente, false)
      AND m.fecha_fin IS NOT NULL AND m.fecha_fin >= hoy
      AND coalesce(m.clases_restantes, p.clases_incluidas) IS NOT NULL
      AND (SELECT usadas FROM clases_del_plan(m.id)) < coalesce(m.clases_restantes, p.clases_incluidas);
  EXCEPTION WHEN OTHERS THEN
    NULL;  -- nunca bloquear la cancelación; la red de seguridad horaria (avanzar_planes) lo reabre después
  END;
  RETURN NEW;
END $function$;

DROP TRIGGER IF EXISTS trg_reabrir_plan_al_cancelar ON public.reservas;
CREATE TRIGGER trg_reabrir_plan_al_cancelar
  AFTER UPDATE OF estatus, clase_consumida ON public.reservas
  FOR EACH ROW
  WHEN (NEW.membresia_id IS NOT NULL
        AND NEW.estatus IN ('Cancelada', 'Cancelado')
        AND (OLD.estatus IS DISTINCT FROM NEW.estatus OR OLD.clase_consumida IS DISTINCT FROM NEW.clase_consumida))
  EXECUTE FUNCTION public.reabrir_plan_al_cancelar();
