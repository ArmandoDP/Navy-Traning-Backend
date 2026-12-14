-- Vuelve avanzar_planes() a la versión anterior (sin reabrir planes con clases disponibles).
CREATE OR REPLACE FUNCTION public.avanzar_planes()
 RETURNS jsonb
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO 'public'
AS $function$
DECLARE
  hoy DATE := (now() AT TIME ZONE 'America/Mexico_City')::date;
  a INTEGER; b INTEGER; c INTEGER;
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

  -- Quien ya no tiene plan en uso: entra el siguiente de la fila (corre hasta su primera reserva)
  UPDATE membresias SET estatus = 'Activa', activacion_pendiente = true
  WHERE id IN (SELECT DISTINCT ON (f.cliente_id) f.id FROM membresias f
               WHERE f.estatus = 'En fila'
                 AND NOT EXISTS (SELECT 1 FROM membresias x WHERE x.cliente_id = f.cliente_id AND x.estatus IN ('Activa', 'Pausada'))
               ORDER BY f.cliente_id, f.created_at);
  GET DIAGNOSTICS c = ROW_COUNT;

  RETURN jsonb_build_object('vencidos_por_tiempo', a, 'terminados_por_clases', b, 'entraron_de_la_fila', c);
END $function$;
