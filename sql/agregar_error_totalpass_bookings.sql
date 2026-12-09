-- Guarda el último motivo por el que un aviso de TotalPass quedó a medias.
ALTER TABLE totalpass_bookings ADD COLUMN IF NOT EXISTS error text;
