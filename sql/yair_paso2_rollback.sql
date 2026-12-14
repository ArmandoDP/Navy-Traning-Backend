-- Deshace yair_paso2_mover_pago_de_hector.sql: NV-000045 regresa a Héctor y NV-000044 vuelve a existir tal como estaba.

UPDATE pagos
SET cliente_id = 'ae7b9233-be77-46d8-a774-a06f9114b0e4'
WHERE folio = 'NV-000045' AND cliente_id = 'c3f2316e-038f-4715-84b9-7468daf5a736';

INSERT INTO pagos (id, cliente_id, sucursal_id, monto, estatus, metodo_pago, canal, moneda, concepto, fecha_pago, folio,
                   es_fallido, intentos_cobro, metadata, stripe_cuenta)
SELECT '619f0c94-eeb1-4b00-87b6-b45c9dd42189', 'c3f2316e-038f-4715-84b9-7468daf5a736', 'f8f798a8-d89b-4874-a53a-cdcb6325ad2a',
       12000, 'Completado', 'Tarjeta', 'Stripe', 'MXN', 'Founding Member — inscripción', '2026-08-07T00:00:00+00:00', 'NV-000044',
       false, 0, '{}'::jsonb, 'principal'
WHERE NOT EXISTS (SELECT 1 FROM pagos WHERE folio = 'NV-000044');
