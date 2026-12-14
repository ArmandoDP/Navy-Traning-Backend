-- Reabre los planes por clases que quedaron en "Vencida" aunque todavía les quedan clases
-- (caso Elizabeth Lavié: reservó su único acceso, el plan se marcó Vencida al instante, canceló a tiempo
--  y el plan nunca volvió a "Activa").
-- El cierre en el momento de reservar lo hace la app, no la base; esto es la red de seguridad: avanzar_planes
-- (corre cada hora desde el backend) ahora también REABRE los planes cuyo conteo real de clases todavía no se acaba.
-- Usa exactamente el mismo conteo con el que cierra (clases_del_plan), así que no se puede abrir y cerrar en círculo.
-- Único cambio respecto a la versión actual: el bloque "2b". Para volver atrás: rollback_reabrir_planes_por_clases.sql

CREATE OR REPLACE FUNCTION public.avanzar_planes()
 RETURNS jsonb
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO 'public'
AS $function$
DECLARE
  hoy DATE := (now() AT TIME ZONE 'America/Mexico_City')::date;
  a INTEGER; b INTEGER; c INTEGER; d INTEGER;
BEGIN
  -- Planes por tiempo que ya terminaron
  UPDATE membresias SET estatus = 'Vencida'
  WHERE estatus = 'Activa' AND NOT coalesce(activacion_pendiente, false) AND fecha_fin IS NOT NULL AND fecha_fin < hoy;
  GET DIAGNOSTICS a = ROW_COUNT;

  -- Planes por clases: ya usaron todas y su última clase ya pasó
  UPDATE membresias m SET estatus = 'Vencida'
  FROM paquetes p
  WHERE p.id = m.paquete_id AND m.estatus = 'Activa' AND NOT coalesce(m.activacion_pendiente, false)
    AND coalesce(m.clases_restantes, p.clases_incluidas) IS NOT NULL
    AND (SELECT usadas FROM clases_del_plan(m.id)) >= coalesce(m.clases_restantes, p.clases_incluidas)
    AND NOT EXISTS (SELECT 1 FROM reservas r JOIN clases cl ON cl.id = r.clase_id
                    WHERE r.membresia_id = m.id AND r.estatus NOT IN ('Cancelada', 'Cancelado') AND cl.horario > now());
  GET DIAGNOSTICS b = ROW_COUNT;

  -- 2b. Planes por clases marcados Vencida de más: siguen vigentes por fecha y todavía les quedan clases
  UPDATE membresias m SET estatus = 'Activa'
  FROM paquetes p
  WHERE p.id = m.paquete_id AND m.estatus = 'Vencida' AND NOT coalesce(m.activacion_pendiente, false)
    AND m.fecha_fin IS NOT NULL AND m.fecha_fin >= hoy
    AND coalesce(m.clases_restantes, p.clases_incluidas) IS NOT NULL
    AND (SELECT usadas FROM clases_del_plan(m.id)) < coalesce(m.clases_restantes, p.clases_incluidas);
  GET DIAGNOSTICS d = ROW_COUNT;

  -- Quien ya no tiene plan en uso: entra el siguiente de la fila (corre hasta su primera reserva)
  UPDATE membresias SET estatus = 'Activa', activacion_pendiente = true
  WHERE id IN (SELECT DISTINCT ON (f.cliente_id) f.id FROM membresias f
               WHERE f.estatus = 'En fila'
                 AND NOT EXISTS (SELECT 1 FROM membresias x WHERE x.cliente_id = f.cliente_id AND x.estatus IN ('Activa', 'Pausada'))
               ORDER BY f.cliente_id, f.created_at);
  GET DIAGNOSTICS c = ROW_COUNT;

  RETURN jsonb_build_object('vencidos_por_tiempo', a, 'terminados_por_clases', b, 'reabiertos_con_clases', d, 'entraron_de_la_fila', c);
END $function$;
