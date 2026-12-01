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

## Telegram

1. En Telegram, hablale a **@BotFather** → `/newbot` → te da el token.
2. Agregá el bot al grupo de editores y mandá un mensaje en el grupo.
3. Abrí `https://api.telegram.org/bot<TOKEN>/getUpdates` y copiá el `chat.id` del grupo (empieza con `-100`).
4. En `.env`: `TELEGRAM_BOT_TOKEN=...` y `DERIVATIVES_TELEGRAM_CHAT_ID=...`, después `systemctl restart autoreporter`.

`TELEGRAM_CHAT_ID` (sin prefijo) es el de las alertas de fallos de los pipelines; si no definís
`DERIVATIVES_TELEGRAM_CHAT_ID`, los avisos de videos van ahí.

## HeyGen (`engine/agents/video_producer.py`)

Flujo en NocoDB: **Aprobado → Renderizando → Video listo** (o **Error** con el motivo).
Usa la API v3 (`POST /v3/videos`) y manda el "Guion final" en vertical 9:16, 1080p.
Costo de referencia de HeyGen: US$0,10 por segundo (un guion de 150 palabras ≈ 1 minuto ≈ US$6).

1. En `.env`: `HEYGEN_API_KEY=...` (HeyGen → Settings → API).
2. Elegí avatar y voz:
   ```bash
   cd /opt/autoreporter/engine && set -a && source ../.env && set +a
   ../.venv/bin/python -m agents.video_producer --list-avatars
   ../.venv/bin/python -m agents.video_producer --list-voices --lang es
   ```
   Cargalos en el panel (Sitios → Videos y placas) o como default en `.env`
   (`HEYGEN_AVATAR_ID`, `HEYGEN_VOICE_ID`).
3. Probá a mano: poné un registro en "Aprobado" en NocoDB y corré
   `../.venv/bin/python -m agents.video_producer --cycle`. Pasa a "Renderizando";
   volvé a correrlo en unos minutos hasta que quede "Video listo".
4. Para que corra solo: `HEYGEN_ENABLED=1` y `systemctl restart autoreporter` (cada 5 min).

Cada video consume créditos de HeyGen. El link que devuelve HeyGen vence a los pocos días;
para renovarlo: `../.venv/bin/python -m agents.video_producer --refresh-link <Id del registro>`.
Para reintentar un "Error", corregí lo que diga Observaciones y volvé a ponerlo en "Aprobado".
