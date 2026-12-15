-- Deshace fix_plan_nuevo_entra_de_inmediato.sql: quita los tres disparadores y sus dos funciones.
-- Todo vuelve a depender de la rutina horaria avanzar_planes, como antes.

DROP TRIGGER IF EXISTS trg_a_cerrar_vencidos_al_comprar ON public.membresias;
DROP TRIGGER IF EXISTS trg_z_fila_al_insertar ON public.membresias;
DROP TRIGGER IF EXISTS trg_z_fila_al_cambiar ON public.membresias;
DROP FUNCTION IF EXISTS public.cerrar_vencidos_antes_de_comprar();
DROP FUNCTION IF EXISTS public.entrar_de_la_fila_del_cliente();
