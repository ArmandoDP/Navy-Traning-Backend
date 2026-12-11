-- Limpieza de datos de pausas (una sola vez). Es seguro correrlo: solo corrige datos viejos.

-- 1) Membresías ya reactivadas que conservan los datos de una pausa que terminó
--    (la reanudación automática no los limpiaba; ahora sí).
UPDATE membresias
SET fecha_inicio_pausa = NULL, dias_pausa_programados = 0
WHERE estatus = 'Activa' AND fecha_inicio_pausa IS NOT NULL;

-- 2) Pausas que empezaron después de las 6 pm CDMX y se guardaron con la fecha UTC (un día de más):
--    Yuriko Yamamoto (empezó el 7 dic, no el 8) y Luis Diaz (empezó el 30 nov, no el 1 dic).
--    Su fecha de vencimiento no cambia; solo el día en que se reanudan solas (queda un día antes).
UPDATE membresia_pausas SET fecha_inicio_pausa = '2026-12-07'::timestamptz
WHERE id = (SELECT id FROM membresia_pausas WHERE membresia_id = '168219fe-88e0-487a-afd6-74aa725b74f6' AND evento = 'PAUSA' ORDER BY created_at DESC LIMIT 1);
UPDATE membresias SET fecha_inicio_pausa = '2026-12-07'::timestamptz
WHERE id = '168219fe-88e0-487a-afd6-74aa725b74f6' AND estatus = 'Pausada';

UPDATE membresia_pausas SET fecha_inicio_pausa = '2026-11-30'::timestamptz
WHERE id = (SELECT id FROM membresia_pausas WHERE membresia_id = 'a7cf66a4-4b4c-4d33-af7e-37bfb54a541e' AND evento = 'PAUSA' ORDER BY created_at DESC LIMIT 1);
UPDATE membresias SET fecha_inicio_pausa = '2026-11-30'::timestamptz
WHERE id = 'a7cf66a4-4b4c-4d33-af7e-37bfb54a541e' AND estatus = 'Pausada';
