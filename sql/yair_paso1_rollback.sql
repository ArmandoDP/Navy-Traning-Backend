-- Deshace yair_paso1_renovacion_y_plan.sql: quita el pago del 7 nov y la renovación, y regresa la ficha a como estaba.
-- (Si ya se movió el cobro en Stripe al 6 mar, hay que devolverlo a mano a 6 feb 2027 desde Stripe.)

DELETE FROM pagos
WHERE cliente_id = 'c3f2316e-038f-4715-84b9-7468daf5a736'
  AND concepto = 'Renovación automática — Founding Promo'
  AND fecha_pago = '2026-11-07T07:01:00Z';

DELETE FROM membresias
WHERE cliente_id = 'c3f2316e-038f-4715-84b9-7468daf5a736'
  AND origen = 'Renovacion' AND fecha_inicio = '2026-12-06' AND fecha_fin = '2027-03-06';

UPDATE clientes SET estatus = 'Vencido', fecha_venc_plan = '2026-12-06'
WHERE id = 'c3f2316e-038f-4715-84b9-7468daf5a736';
