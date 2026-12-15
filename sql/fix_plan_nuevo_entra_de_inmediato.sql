-- Un plan nuevo ya no se queda "En fila" detrás de un plan que en realidad ya terminó.
-- Caso Jorge Aduna (14 dic 2026): su plan anterior terminó el 13 dic pero seguía marcado "Activa" (la rutina que lo
-- cierra corre cada hora), así que el plan que pagó quedó "En fila" y en el CRM se veía "Vencido" y sin plan.
--
-- Dos disparadores sobre membresias, ambos tolerantes a fallas (si algo sale mal no bloquean la compra):
--  1) ANTES de insertar un plan: cierra los planes por fecha del mismo cliente que ya vencieron.
--     Su nombre empieza con "trg_a_" para que corra antes que trg_evitar_plan_duplicado y trg_membresia_pendiente,
--     que deciden si el nuevo entra o queda en fila.
--  2) DESPUÉS de insertar un plan "En fila" o de cambiar fecha_fin / estatus: cierra lo vencido y, si el cliente ya no
--     tiene plan en uso, hace entrar al primero de su fila (pendiente de su primera reserva, igual que avanzar_planes).
--     Cubre el cambio manual de fechas desde el CRM.
-- No toca planes por clases ni pagos. Para volver atrás: rollback_fix_plan_nuevo_entra_de_inmediato.sql

CREATE OR REPLACE FUNCTION public.cerrar_vencidos_antes_de_comprar()
 RETURNS trigger
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO 'public'
AS $function$
BEGIN
  BEGIN
    UPDATE membresias SET estatus = 'Vencida'
    WHERE cliente_id = NEW.cliente_id AND estatus = 'Activa' AND NOT coalesce(activacion_pendiente, false)
      AND fecha_fin IS NOT NULL AND fecha_fin < (now() AT TIME ZONE 'America/Mexico_City')::date;
  EXCEPTION WHEN OTHERS THEN
    NULL;
  END;
  RETURN NEW;
END $function$;

CREATE OR REPLACE FUNCTION public.entrar_de_la_fila_del_cliente()
 RETURNS trigger
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO 'public'
AS $function$
BEGIN
  IF pg_trigger_depth() > 2 THEN RETURN NULL; END IF;
  BEGIN
    UPDATE membresias SET estatus = 'Vencida'
    WHERE cliente_id = NEW.cliente_id AND estatus = 'Activa' AND NOT coalesce(activacion_pendiente, false)
      AND fecha_fin IS NOT NULL AND fecha_fin < (now() AT TIME ZONE 'America/Mexico_City')::date;

    UPDATE membresias SET estatus = 'Activa', activacion_pendiente = true
    WHERE id = (SELECT f.id FROM membresias f
                WHERE f.cliente_id = NEW.cliente_id AND f.estatus = 'En fila'
                  AND NOT EXISTS (SELECT 1 FROM membresias x WHERE x.cliente_id = f.cliente_id AND x.estatus IN ('Activa', 'Pausada'))
                ORDER BY f.created_at LIMIT 1);
  EXCEPTION WHEN OTHERS THEN
    NULL;
  END;
  RETURN NULL;
END $function$;

DROP TRIGGER IF EXISTS trg_a_cerrar_vencidos_al_comprar ON public.membresias;
CREATE TRIGGER trg_a_cerrar_vencidos_al_comprar
  BEFORE INSERT ON public.membresias
  FOR EACH ROW EXECUTE FUNCTION public.cerrar_vencidos_antes_de_comprar();

DROP TRIGGER IF EXISTS trg_z_fila_al_insertar ON public.membresias;
CREATE TRIGGER trg_z_fila_al_insertar
  AFTER INSERT ON public.membresias
  FOR EACH ROW WHEN (NEW.estatus = 'En fila')
  EXECUTE FUNCTION public.entrar_de_la_fila_del_cliente();

DROP TRIGGER IF EXISTS trg_z_fila_al_cambiar ON public.membresias;
CREATE TRIGGER trg_z_fila_al_cambiar
  AFTER UPDATE OF fecha_fin, estatus ON public.membresias
  FOR EACH ROW WHEN (OLD.fecha_fin IS DISTINCT FROM NEW.fecha_fin OR OLD.estatus IS DISTINCT FROM NEW.estatus)
  EXECUTE FUNCTION public.entrar_de_la_fila_del_cliente();
