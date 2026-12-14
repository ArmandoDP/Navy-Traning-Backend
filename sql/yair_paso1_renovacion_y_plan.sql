-- PASO 1 (caso Yair Gonzalez / Francisco Yair, correo fcoyairglz@gmail.com)
-- Su renovación del 7 nov (12,000, Apple Pay, suscripción sub_1U1gogJV7PNZssdKQcKB5lSB) nunca entró al CRM
-- y su plan venció el 6 dic. Aquí se registra ese pago y se le deja el plan del 6 dic al 6 mar 2027.
-- Con stripe_sincronizada = false, el backend (cada 10 min) mueve en Stripe el próximo cobro de 6 feb a 6 mar 2027.
-- Para volver atrás: yair_paso1_rollback.sql

-- 1) El pago del 7 nov que faltaba
INSERT INTO pagos (cliente_id, sucursal_id, monto, estatus, metodo_pago, canal, moneda, concepto, fecha_pago, stripe_subscription_id)
VALUES ('c3f2316e-038f-4715-84b9-7468daf5a736', 'f8f798a8-d89b-4874-a53a-cdcb6325ad2a', 12000, 'Completado', 'Apple Pay',
        'Stripe', 'MXN', 'Renovación automática — Founding Promo', '2026-11-07T07:01:00Z', 'sub_1U1gogJV7PNZssdKQcKB5lSB');

-- 2) Su plan: renovación del 6 dic al 6 mar 2027
INSERT INTO membresias (cliente_id, paquete_id, fecha_inicio, fecha_fin, estatus, precio_pagado, origen,
                        stripe_subscription_id, stripe_sincronizada, sucursal_id)
VALUES ('c3f2316e-038f-4715-84b9-7468daf5a736', '14bfbed2-35cf-4474-8d77-4edb9d5ec854', '2026-12-06', '2027-03-06',
        'Activa', 12000, 'Renovacion', 'sub_1U1gogJV7PNZssdKQcKB5lSB', false, 'f8f798a8-d89b-4874-a53a-cdcb6325ad2a');

-- 3) Su ficha de cliente
UPDATE clientes SET estatus = 'Activo', fecha_venc_plan = '2027-03-06'
WHERE id = 'c3f2316e-038f-4715-84b9-7468daf5a736';
