-- Deshace trigger_reabrir_plan_al_cancelar.sql: quita el disparador y su función.
-- No toca ninguna membresía; los planes ya reabiertos se quedan como están.
-- La red de seguridad horaria (avanzar_planes, bloque 2b) sigue funcionando por separado.

DROP TRIGGER IF EXISTS trg_reabrir_plan_al_cancelar ON public.reservas;
DROP FUNCTION IF EXISTS public.reabrir_plan_al_cancelar();
