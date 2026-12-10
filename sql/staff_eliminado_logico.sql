-- "Eliminar" staff en el CRM = ocultarlo y desactivarlo, conservando su historial
-- (checadas, clases, pagos, nómina). Borrar la fila de verdad choca con ~25 tablas que la referencian.
-- Al eliminar también se libera su correo (queda en email_original), así un duplicado no confunde el acceso.
-- Correr ANTES de publicar el cambio del CRM: la lista de staff filtra por estas columnas.
ALTER TABLE staff ADD COLUMN IF NOT EXISTS eliminado_at   timestamptz;
ALTER TABLE staff ADD COLUMN IF NOT EXISTS eliminado_por  uuid;
ALTER TABLE staff ADD COLUMN IF NOT EXISTS email_original text;

-- Rollback:
-- ALTER TABLE staff DROP COLUMN IF EXISTS eliminado_at, DROP COLUMN IF EXISTS eliminado_por, DROP COLUMN IF EXISTS email_original;
