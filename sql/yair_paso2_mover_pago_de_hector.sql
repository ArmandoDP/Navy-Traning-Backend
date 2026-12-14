-- PASO 2 (después del paso 1). El cobro del 6 ago de Yair (NV-000045, pi_3U1goeJV7PNZssdK1JfZqUb4,
-- cliente de Stripe cus_V1kJYjFuLEIwff) quedó registrado en la ficha de Héctor Daniel Serrano.
-- Yair ya tenía ese mismo pago capturado por Webflow como NV-000044 "Founding Member — inscripción" (sin datos de Stripe).
-- Aquí NV-000045 pasa a Yair y se quita el duplicado NV-000044, para que cada uno quede con sus 24,000.
-- Cada instrucción solo actúa si el renglón sigue como se revisó el 14 dic 2026.
-- Para volver atrás: yair_paso2_rollback.sql

UPDATE pagos
SET cliente_id = 'c3f2316e-038f-4715-84b9-7468daf5a736'
WHERE folio = 'NV-000045'
  AND cliente_id = 'ae7b9233-be77-46d8-a774-a06f9114b0e4'
  AND stripe_payment_intent_id = 'pi_3U1goeJV7PNZssdK1JfZqUb4';

DELETE FROM pagos
WHERE folio = 'NV-000044'
  AND cliente_id = 'c3f2316e-038f-4715-84b9-7468daf5a736'
  AND concepto = 'Founding Member — inscripción'
  AND stripe_payment_intent_id IS NULL;
