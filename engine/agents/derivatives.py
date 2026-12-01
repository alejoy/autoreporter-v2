"""
Agente de derivados — Newsroom OS (adaptado a AutoReporter v2)

Ciclo (cada DERIVATIVES_INTERVAL_MIN minutos, lo dispara api/scheduler.py):
  1. Por cada sitio activo con sites.video_config->>'flow' en ("queue", "auto"),
     busca en WordPress las notas publicadas con la etiqueta configurada (por defecto "video").
  2. Descarta las que ya tienen registro en NocoDB (deduplicación por sitio + ID).
  3. Con una llamada al LLM genera: guion, placa, carrusel, cita y texto para redes.
  4. Una segunda llamada verifica que nada de eso salga de la nota (anti-fake).
  5. Crea el registro en NocoDB y avisa por Telegram.
     - flow "queue": estado "Para aprobar" (recomendado).
     - flow "auto": estado "Aprobado" solo si la verificación dio OK y la nota es apta;
       si no, cae igual en "Para aprobar".
     - Si algo falla, el registro queda en "Error" con el detalle en Observaciones.

Este agente NO llama a HeyGen. Eso lo hará video_producer.py con los registros "Aprobado".

Config:
  - Sitios y credenciales de WordPress: tabla `sites` (+ columna `video_config`, migración 003).
  - LLM: tabla `llm_configs`. DERIVATIVES_LLM_CONFIG_ID elige cuál; si no está,
    usa el primer llm_config activo de provider "anthropic".
  - Variables de entorno: NOCODB_TOKEN, DERIVATIVES_TELEGRAM_CHAT_ID (o TELEGRAM_CHAT_ID),
    TELEGRAM_BOT_TOKEN y las opcionales DERIVATIVES_*.

Uso (desde engine/, con el .env cargado):
    python -m agents.derivatives --cycle
    python -m agents.derivatives --site 1 --post 1234 --dry-run
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from html import unescape
from html.parser import HTMLParser

import requests

import db
from llm_adapter import LLMAdapter
from agents.derivatives_prompts import (
    SYSTEM_DERIVADOS, USER_DERIVADOS, SYSTEM_VERIFICACION, USER_VERIFICACION,
)
from integrations import nocodb as nc
from integrations.nocodb import NocoDBClient
from integrations.telegram import TelegramNotifier, esc

log = logging.getLogger("derivatives")

# ---------------------------------------------------------------------------
# Configuración (variables de entorno con valores por defecto)
# ---------------------------------------------------------------------------
def _cfg(name: str, default=None):
    return os.environ.get(name) or default

LOOKBACK_HOURS = int(_cfg("DERIVATIVES_LOOKBACK_HOURS", 48))
MAX_PER_CYCLE = int(_cfg("DERIVATIVES_MAX_PER_CYCLE", 5))
MIN_PALABRAS = int(_cfg("DERIVATIVES_MIN_PALABRAS", 130))
MAX_PALABRAS = int(_cfg("DERIVATIVES_MAX_PALABRAS", 200))
MAX_CUERPO_CHARS = 15000  # recorte de seguridad para notas muy largas
VALID_FLOWS = ("disabled", "queue", "auto")


def _video_cfg(site: dict) -> dict:
    v = dict(site.get("video") or {})
    v.setdefault("tag_slug", "video")
    v.setdefault("display_name", site.get("name", site.get("id", "")))
    v.setdefault("cierre", f"Más información en {v['display_name']}.")
    return v


def _flow(site: dict) -> str:
    flow = (site.get("content_flow") or {}).get("video", "disabled")
    return flow if flow in VALID_FLOWS else "disabled"


# ---------------------------------------------------------------------------
# Sitios y LLM desde la base de AutoReporter
# ---------------------------------------------------------------------------
def load_sites(site_id: int | None = None) -> list[dict]:
    """Sitios activos en el formato que espera el resto del módulo."""
    sql = """SELECT id, name, wp_url, wp_user, wp_password_enc, video_config
             FROM sites WHERE active = TRUE"""
    params: tuple = ()
    if site_id is not None:
        sql += " AND id = %s"
        params = (site_id,)
    with db.get_conn() as conn, conn.cursor() as cur:
        cur.execute(sql + " ORDER BY id", params)
        rows = cur.fetchall()
    sites = []
    for r in rows:
        vc = dict(r["video_config"] or {})
        sites.append({
            "id": r["id"],
            "name": r["name"],
            "wp_url": r["wp_url"],
            "wp_user": r["wp_user"],
            "wp_password": db._decrypt(r["wp_password_enc"]),
            "content_flow": {"video": vc.pop("flow", "disabled")},
            "video": vc,
        })
    return sites


def _llm_row_to_config(r) -> db.LLMConfig:
    return db.LLMConfig(
        id=r["id"], provider=r["provider"], model_name=r["model_name"],
        api_key=db._decrypt(r["api_key_enc"]),
        temperature=float(r["temperature"]),
        max_tokens=r["max_tokens"] or 2000,
    )


def _llm() -> LLMAdapter:
    cfg_id = _cfg("DERIVATIVES_LLM_CONFIG_ID")
    with db.get_conn() as conn, conn.cursor() as cur:
        if cfg_id:
            cur.execute("SELECT * FROM llm_configs WHERE id = %s", (int(cfg_id),))
        else:
            cur.execute("""SELECT * FROM llm_configs
                           WHERE active = TRUE AND lower(provider) = 'anthropic'
                           ORDER BY id LIMIT 1""")
        row = cur.fetchone()
    if not row:
        raise SystemExit("No hay llm_config para derivados: definí DERIVATIVES_LLM_CONFIG_ID "
                         "o cargá un LLM Anthropic activo en el panel.")
    return LLMAdapter(_llm_row_to_config(row))


def _nocodb() -> NocoDBClient:
    token = _cfg("NOCODB_TOKEN")
    if not token:
        raise SystemExit("Falta NOCODB_TOKEN en el entorno.")
    return NocoDBClient(
        base_url=_cfg("NOCODB_URL", "https://nocodb.enloop.tech"),
        token=token,
        base_id=_cfg("NOCODB_BASE_ID", "prfhnvjrr3mqyi5"),
        table_id=_cfg("NOCODB_VIDEO_TABLE_ID", "mfg9bmpjoig231m"),
        record_url_template=_cfg(
            "NOCODB_RECORD_URL",
            "https://nocodb.enloop.tech/wtxesuwv/prfhnvjrr3mqyi5/mfg9bmpjoig231m?rowId={id}",
        ),
    )


def _telegram() -> TelegramNotifier:
    return TelegramNotifier(
        _cfg("TELEGRAM_BOT_TOKEN"),
        _cfg("DERIVATIVES_TELEGRAM_CHAT_ID") or _cfg("TELEGRAM_CHAT_ID"),
    )


# ---------------------------------------------------------------------------
# WordPress (solo lectura)
# ---------------------------------------------------------------------------
class _TextExtractor(HTMLParser):
    """HTML de WordPress → texto plano con párrafos. Ignora scripts, estilos y embeds."""
    SKIP = {"script", "style", "iframe", "figure", "figcaption", "noscript"}
    BLOCK = {"p", "br", "div", "li", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote"}

    def __init__(self):
        super().__init__()
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self._skip += 1
        elif tag in self.BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in self.SKIP and self._skip:
            self._skip -= 1
        elif tag in self.BLOCK:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)


def html_to_text(html: str) -> str:
    p = _TextExtractor()
    p.feed(html or "")
    text = unescape("".join(p.parts))
    text = re.sub(r"[ \t\xa0]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n\n", text)
    return text.strip()


def _wp_session(site: dict) -> requests.Session:
    s = requests.Session()
    if site.get("wp_user") and site.get("wp_password"):
        s.auth = (site["wp_user"], site["wp_password"])
    s.headers["User-Agent"] = "AutoReporter-Derivatives/1.0"
    return s


def _wp_api(site: dict) -> str:
    return site["wp_url"].rstrip("/") + "/wp-json/wp/v2"


def wp_tag_id(site: dict, slug: str, session: requests.Session) -> int | None:
    r = session.get(f"{_wp_api(site)}/tags", params={"slug": slug}, timeout=20)
    r.raise_for_status()
    data = r.json()
    return data[0]["id"] if data else None


def wp_recent_tagged_posts(site: dict, tag_id: int, session: requests.Session) -> list[dict]:
    after = (datetime.now(timezone.utc) - timedelta(hours=LOOKBACK_HOURS)).strftime("%Y-%m-%dT%H:%M:%S")
    r = session.get(
        f"{_wp_api(site)}/posts",
        params={
            "tags": tag_id, "status": "publish", "after": after, "per_page": 20,
            "orderby": "date", "order": "desc",
            "_fields": "id,link,title,content,date",
        },
        timeout=30,
    )
    r.raise_for_status()
    return r.json()


def wp_get_post(site: dict, post_id: int, session: requests.Session) -> dict:
    r = session.get(f"{_wp_api(site)}/posts/{post_id}",
                    params={"_fields": "id,link,title,content,date"}, timeout=30)
    r.raise_for_status()
    return r.json()


# ---------------------------------------------------------------------------
# LLM (usa llm_configs de autoreporter vía LLMAdapter)
# ---------------------------------------------------------------------------
def _extract_json(text: str) -> dict:
    """Toma el primer objeto JSON de la respuesta, aunque venga con texto o ``` alrededor."""
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end == -1:
        raise ValueError(f"La respuesta no trae JSON: {text[:200]}")
    return json.loads(text[start:end + 1])


def _ask(client: LLMAdapter, system: str, user: str, max_tokens: int = 2000) -> dict:
    # LLMAdapter solo acepta un prompt de usuario: system + user van juntos.
    text = client.call(f"{system}\n\n{user}", max_tokens=max_tokens)
    if not text:
        raise ValueError("El LLM no devolvió respuesta (ver logs de LLMAdapter)")
    return _extract_json(text)


def generate_derivatives(client: LLMAdapter, site: dict, titulo: str, cuerpo: str) -> dict:
    v = _video_cfg(site)
    system = SYSTEM_DERIVADOS.format(
        sitio=v["display_name"], cierre=v["cierre"],
        min_palabras=MIN_PALABRAS, max_palabras=MAX_PALABRAS,
    )
    data = _ask(client, system, USER_DERIVADOS.format(titulo=titulo, cuerpo=cuerpo[:MAX_CUERPO_CHARS]))
    _validate_shape(data)
    return data


def verify_derivatives(client, titulo: str, cuerpo: str, data: dict) -> dict:
    derivados = json.dumps(
        {k: data.get(k) for k in ("guion", "placa", "carrusel", "cita", "copy_redes")},
        ensure_ascii=False, indent=2,
    )
    nota = f"{titulo}\n\n{cuerpo[:MAX_CUERPO_CHARS]}"
    res = _ask(client, SYSTEM_VERIFICACION,
               USER_VERIFICACION.format(nota=nota, derivados=derivados), max_tokens=1000)
    res.setdefault("ok", False)
    res.setdefault("problemas", [])
    return res


def _validate_shape(d: dict) -> None:
    for key in ("apto_video", "guion", "placa", "carrusel", "copy_redes"):
        if key not in d:
            raise ValueError(f"Falta '{key}' en la respuesta del modelo")
    if not isinstance(d["placa"], dict) or "titulo" not in d["placa"]:
        raise ValueError("'placa' sin 'titulo'")
    if not isinstance(d["carrusel"], list):
        raise ValueError("'carrusel' no es una lista")


# ---------------------------------------------------------------------------
# Formato para NocoDB (texto que el editor puede leer y corregir)
# ---------------------------------------------------------------------------
def word_count(text: str) -> int:
    return len(re.findall(r"\S+", text or ""))


def format_placas(d: dict) -> str:
    p = d.get("placa") or {}
    lines = [
        f"VOLANTA: {p.get('volanta', '')}",
        f"TÍTULO: {p.get('titulo', '')}",
        f"BAJADA: {p.get('bajada', '')}",
        "",
        "CARRUSEL:",
        *[f"- {item}" for item in d.get("carrusel") or []],
    ]
    cita = d.get("cita")
    if cita and cita.get("texto"):
        lines += ["", f"CITA: \"{cita['texto']}\" — {cita.get('autor', '')}"]
    return "\n".join(lines)


_RELATIVE_DAYS = re.compile(r"\b(hoy|ayer|mañana|anoche|anteayer|pasado mañana)\b", re.IGNORECASE)
_DIGITS = re.compile(r"\S*\d\S*")


def style_problems(guion: str) -> list[str]:
    """Controles de estilo que el modelo a veces no cumple (la verificación solo mira los datos)."""
    guion = guion or ""
    probs = []
    n = word_count(guion)
    if n < MIN_PALABRAS or n > MAX_PALABRAS:
        probs.append(f"largo fuera de rango: {n} palabras (esperado {MIN_PALABRAS}-{MAX_PALABRAS})")
    rel = sorted({m.group(0).lower() for m in _RELATIVE_DAYS.finditer(guion)})
    if rel:
        probs.append(f"fechas relativas ({', '.join(rel)}): reemplazar por la fecha")
    nums = list(dict.fromkeys(m.group(0).strip(".,;:") for m in _DIGITS.finditer(guion)))
    if nums:
        probs.append(f"números en cifras ({', '.join(nums[:8])}): escribirlos como se dicen")
    return probs


def build_observaciones(d: dict, verif: dict) -> str:
    obs = [f"Guion: {word_count(d.get('guion', ''))} palabras."]
    estilo = style_problems(d.get("guion", ""))
    if estilo:
        obs.append("Estilo del guion: REVISAR")
        obs += [f"- {p}" for p in estilo]
    if not d.get("apto_video", True):
        obs.append(f"NO APTO PARA VIDEO: {d.get('motivo_no_apto') or 'sin motivo'}")
    if verif.get("ok"):
        obs.append("Verificación: OK, todo respaldado por la nota.")
    else:
        obs.append("Verificación: REVISAR")
        obs += [f"- {p}" for p in verif.get("problemas", [])]
    return "\n".join(obs)


def decide_estado(flow: str, d: dict, verif: dict) -> str:
    if (flow == "auto" and verif.get("ok") and d.get("apto_video", True)
            and not style_problems(d.get("guion", ""))):
        return nc.ESTADO_APROBADO
    return nc.ESTADO_PARA_APROBAR


# ---------------------------------------------------------------------------
# Procesamiento de una nota
# ---------------------------------------------------------------------------
def process_post(site: dict, post: dict, llm: LLMAdapter, noco: NocoDBClient | None,
                 tg: TelegramNotifier | None, dry_run: bool = False) -> dict:
    site_name = site.get("name", site.get("id"))
    titulo = html_to_text(post["title"]["rendered"])
    cuerpo = html_to_text(post["content"]["rendered"])
    base = {
        nc.F_TITULO: titulo,
        nc.F_SITIO: site_name,
        nc.F_LINK: post["link"],
        nc.F_WP_ID: int(post["id"]),
    }

    try:
        d = generate_derivatives(llm, site, titulo, cuerpo)
        verif = verify_derivatives(llm, titulo, cuerpo, d)
    except Exception as exc:  # noqa: BLE001 — se registra como Error en NocoDB
        log.exception("Derivados fallaron para %s #%s", site_name, post["id"])
        record = {**base, nc.F_ESTADO: nc.ESTADO_ERROR,
                  nc.F_OBS: f"Falló la generación: {exc}"[:2000]}
        if dry_run:
            return record
        rec_id = noco.create(record)
        if tg:
            tg.send(f"⚠️ <b>Error generando derivados</b>\n{esc(site_name)} · {esc(titulo)}\n"
                    f"{esc(str(exc)[:300])}\n{esc(noco.record_url(rec_id) or '')}")
        return {**record, "Id": rec_id}

    estado = decide_estado(_flow(site), d, verif)
    record = {
        **base,
        nc.F_ESTADO: estado,
        nc.F_GUION_GEN: d["guion"],
        nc.F_GUION_FINAL: d["guion"],
        nc.F_PLACAS_TXT: format_placas(d),
        nc.F_REDES: d.get("copy_redes", ""),
        nc.F_OBS: build_observaciones(d, verif),
    }
    if dry_run:
        return {**record, "_derivados": d, "_verificacion": verif}

    rec_id = noco.create(record)
    log.info("Registro NocoDB #%s creado (%s) para %s #%s", rec_id, estado, site_name, post["id"])
    if tg:
        tg.send(_telegram_msg(rec_id, record, d, verif, noco))
    return {**record, "Id": rec_id}


def _telegram_msg(rec_id, record, d, verif, noco: NocoDBClient) -> str:
    estado = record[nc.F_ESTADO]
    icon = "✅" if estado == nc.ESTADO_APROBADO else "📝"
    lines = [
        f"{icon} <b>{esc(estado)}</b> · {esc(record[nc.F_SITIO])}",
        f"<b>{esc(record[nc.F_TITULO])}</b>",
        f"Guion: {word_count(d['guion'])} palabras",
    ]
    if not verif.get("ok"):
        lines.append(f"⚠️ Verificación: {len(verif.get('problemas', []))} punto(s) a revisar")
    estilo = style_problems(d.get("guion", ""))
    if estilo:
        lines.append(f"✏️ Estilo: {len(estilo)} punto(s) a corregir en el guion")
    if not d.get("apto_video", True):
        lines.append(f"⚠️ No apto para video: {esc(d.get('motivo_no_apto'))}")
    url = noco.record_url(rec_id)
    if url:
        lines.append(f'<a href="{esc(url)}">Abrir en NocoDB</a>')
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Ciclo programado
# ---------------------------------------------------------------------------
def run_derivatives_cycle() -> int:
    """Devuelve cuántas notas procesó."""
    sites = [s for s in load_sites() if _flow(s) != "disabled"]
    if not sites:
        log.info("Derivados: ningún sitio con video_config.flow activo")
        return 0
    noco, tg, llm = _nocodb(), _telegram(), _llm()
    processed = 0

    for site in sites:
        if processed >= MAX_PER_CYCLE:
            break
        v = _video_cfg(site)
        session = _wp_session(site)
        site_name = site.get("name", site.get("id"))
        try:
            tag_id = wp_tag_id(site, v["tag_slug"], session)
            if tag_id is None:
                log.warning("%s: no existe la etiqueta '%s' en WordPress", site_name, v["tag_slug"])
                continue
            posts = wp_recent_tagged_posts(site, tag_id, session)
        except requests.RequestException as exc:
            log.warning("%s: no se pudo consultar WordPress: %s", site_name, exc)
            continue

        for post in reversed(posts):  # de la más vieja a la más nueva
            if processed >= MAX_PER_CYCLE:
                break
            try:
                if noco.exists_for_post(site_name, post["id"]):
                    continue
                process_post(site, post, llm, noco, tg)
                processed += 1
            except (nc.NocoDBError, requests.RequestException) as exc:
                log.error("NocoDB no disponible, corto el ciclo: %s", exc)
                return processed

    log.info("Ciclo de derivados: %s nota(s) procesadas", processed)
    return processed


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _cli():
    ap = argparse.ArgumentParser(description="Módulo de derivados (video/placas)")
    ap.add_argument("--cycle", action="store_true", help="Corre un ciclo completo (lo usa el scheduler)")
    ap.add_argument("--site", type=int, help="ID del sitio (tabla sites)")
    ap.add_argument("--post", type=int, help="ID del post en WordPress")
    ap.add_argument("--dry-run", action="store_true", help="No escribe en NocoDB ni avisa")
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO,
                        format="[%(asctime)s] %(name)-20s %(levelname)-8s %(message)s",
                        datefmt="%H:%M:%S")
    if args.cycle:
        run_derivatives_cycle()
        return
    if args.site is None or args.post is None:
        ap.error("usá --cycle, o --site y --post para probar una nota")

    sites = load_sites(args.site)
    if not sites:
        raise SystemExit(f"No existe el sitio activo con id {args.site}")
    site = sites[0]

    post = wp_get_post(site, args.post, _wp_session(site))
    noco = None if args.dry_run else _nocodb()
    tg = None if args.dry_run else _telegram()
    if noco and noco.exists_for_post(site["name"], args.post):
        raise SystemExit("Esa nota ya tiene registro en NocoDB.")
    result = process_post(site, post, _llm(), noco, tg, dry_run=args.dry_run)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    _cli()
