-- Migración 003: configuración del módulo de derivados (video/placas) por sitio.
-- Claves: flow ("disabled" | "queue" | "auto"), tag_slug, display_name, cierre.
-- Por defecto vacío = módulo apagado para ese sitio.
ALTER TABLE sites
    ADD COLUMN IF NOT EXISTS video_config JSONB NOT NULL DEFAULT '{}'::jsonb;
