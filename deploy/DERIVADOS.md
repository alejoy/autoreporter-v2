# Módulo de derivados (Newsroom OS)

Genera guion, textos de placas y texto para redes a partir de notas publicadas
con la etiqueta `video`, los verifica contra la nota y los carga en NocoDB
(base "Newsroom OS - Derivados", tabla "Trabajos de video") para aprobar.
Avisa por Telegram. **No llama a HeyGen todavía** (próximo paso: `video_producer.py`).

Viene apagado: no hace nada hasta que pongas `DERIVATIVES_ENABLED=1` y actives algún sitio.

## Archivos

- `engine/agents/derivatives.py` — ciclo + CLI de prueba
- `engine/agents/derivatives_prompts.py` — prompts (ajustar acá la voz/estilo)
- `engine/integrations/nocodb.py`, `engine/integrations/telegram.py`
- `db/migrations/003_site_video_config.sql` — columna `sites.video_config`
- `api/scheduler.py` — job `derivatives` cada `DERIVATIVES_INTERVAL_MIN` minutos

## Instalación en el VPS

```bash
cd /opt/autoreporter && git pull
set -a; source .env; set +a
psql "$DATABASE_URL" -f db/migrations/003_site_video_config.sql
```

Agregar a `/opt/autoreporter/.env` (ver `.env.example`):

```
NOCODB_TOKEN=...                 # nocodb.enloop.tech → cuenta → Tokens
DERIVATIVES_ENABLED=0            # 1 recién después de probar
DERIVATIVES_TELEGRAM_CHAT_ID=... # opcional: grupo de editores
DERIVATIVES_LLM_CONFIG_ID=...    # opcional: id en llm_configs (si no, el primer Anthropic activo)
```

Activar un sitio: en el panel, **Sitios → editar → "Videos y placas (Newsroom OS)"**.
Ahí elegís el modo, la etiqueta de WordPress, el nombre del medio y la frase de cierre.
(Requiere recompilar el frontend: `cd frontend && npm install && npm run build`.)

`flow`: `queue` (todo queda "Para aprobar", recomendado), `auto` (pasa a "Aprobado"
solo si la verificación dio OK y es apta) o `disabled`.

## Probar

```bash
cd /opt/autoreporter/engine && set -a && source ../.env && set +a
../.venv/bin/python -m agents.derivatives --site 1 --post 1234 --dry-run   # no escribe nada
../.venv/bin/python -m agents.derivatives --site 1 --post 1234             # crea el registro real
```

Después `DERIVATIVES_ENABLED=1` en `.env` y `systemctl restart autoreporter`.
Logs: `journalctl -u autoreporter -f | grep -i deriv`.

Para reintentar una nota en "Error": borrá el registro en NocoDB.
