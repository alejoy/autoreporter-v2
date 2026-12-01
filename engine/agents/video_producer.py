"""
Productor de video — Newsroom OS (HeyGen)

Ciclo (cada HEYGEN_INTERVAL_MIN minutos, lo dispara api/scheduler.py si HEYGEN_ENABLED=1):
  1. Revisa los registros "Renderizando" de NocoDB y consulta su estado en HeyGen:
       - completed → guarda el link en "Link al video" y pasa a "Video listo".
       - failed    → pasa a "Error" con el motivo en Observaciones.
  2. Toma los registros "Aprobado" (hasta HEYGEN_MAX_PER_CYCLE), manda el "Guion final"
     a HeyGen y los pasa a "Renderizando" con el "ID render HeyGen".

Usa la API v3 de HeyGen (POST /v3/videos). Avatar ("look") y voz se configuran por sitio
en el panel (Sitios → Videos y placas) o, si el sitio no los tiene, con HEYGEN_AVATAR_ID y
HEYGEN_VOICE_ID. Formato vertical 9:16 en 1080p. Costo de referencia: US$0,10 por segundo.

El link que devuelve HeyGen vence a los pocos días. Para conseguir uno nuevo:
    python -m agents.video_producer --refresh-link <ID del registro en NocoDB>

Uso (desde engine/, con el .env cargado):
    python -m agents.video_producer --cycle
    python -m agents.video_producer --list-avatars
    python -m agents.video_producer --list-voices [--lang es]
    python -m agents.video_producer --find-voice "locutor argentino de noticias"
"""
from __future__ import annotations

import argparse
import json
import logging
import os

import requests

import db
from agents.derivatives import _nocodb, _telegram
from integrations import nocodb as nc
from integrations.nocodb import NocoDBClient
from integrations.telegram import TelegramNotifier, esc

log = logging.getLogger("video_producer")

HEYGEN_API = "https://api.heygen.com"
MAX_PER_CYCLE = int(os.environ.get("HEYGEN_MAX_PER_CYCLE", 3))
WIDTH, HEIGHT = 1080, 1920   # vertical 9:16
LIST_LIMIT = 50               # máximo que aceptan los listados de HeyGen
MAX_GUION_CHARS = 4800        # HeyGen acepta hasta 5000 caracteres por bloque de texto


class HeyGenError(RuntimeError):
    pass


# ---------------------------------------------------------------------------
# HeyGen
# ---------------------------------------------------------------------------
class HeyGenClient:
    """API v3 de HeyGen (la v2 fue retirada): POST /v3/videos y GET /v3/videos/{id}."""

    def __init__(self, api_key: str, timeout: int = 30):
        if not api_key:
            raise SystemExit("Falta HEYGEN_API_KEY en el entorno.")
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers.update({"X-Api-Key": api_key, "Accept": "application/json"})
        self.last_page_info: dict = {}

    def _json(self, resp: requests.Response):
        try:
            data = resp.json()
        except ValueError:
            data = {}
        err = data.get("error") if isinstance(data, dict) else None
        if resp.status_code >= 400 or err:
            if isinstance(err, dict):
                err = err.get("message") or err
            raise HeyGenError(f"HeyGen {resp.status_code}: {err or resp.text[:300]}")
        return data.get("data", data) if isinstance(data, dict) else data

    def generate(self, guion: str, avatar_id: str, voice_id: str, title: str,
                 speed: float = 1.0, locale: str | None = None) -> str:
        voice_settings: dict = {"speed": speed}
        if locale:
            voice_settings["locale"] = locale
        body = {
            "avatar_id": avatar_id,          # ID de "look" (GET /v3/avatars/looks)
            "script": guion,
            "voice_id": voice_id,
            "title": title[:100],
            "resolution": "1080p",
            "aspect_ratio": "9:16",          # vertical 1080x1920
            "voice_settings": voice_settings,
        }
        data = self._json(self.session.post(f"{HEYGEN_API}/v3/videos", json=body,
                                             timeout=self.timeout))
        video_id = (data or {}).get("video_id") or (data or {}).get("id")
        if not video_id:
            raise HeyGenError(f"HeyGen no devolvió video_id: {data}")
        return video_id

    def status(self, video_id: str) -> dict:
        """{'status': pending|processing|completed|failed, 'video_url': ..., ...}"""
        data = self._json(self.session.get(f"{HEYGEN_API}/v3/videos/{video_id}", timeout=self.timeout))
        data = dict(data or {})
        data.setdefault("error", data.get("failure_message") or data.get("error_message"))
        return data

    def _list(self, path: str, params: dict | None = None) -> list[dict]:
        data = self._json(self.session.get(f"{HEYGEN_API}{path}", params=params or {}, timeout=self.timeout))
        if isinstance(data, list):
            return data
        self.last_page_info = {k: v for k, v in data.items()
                               if k in ("has_more", "next_token", "next_cursor", "next", "total")}
        for key in ("looks", "avatars", "voices", "items", "list", "data"):
            if isinstance(data.get(key), list):
                return data[key]
        return []

    def looks(self) -> list[dict]:
        return self._list("/v3/avatars/looks", {"limit": LIST_LIMIT})

    def voices(self, language: str | None = None) -> list[dict]:
        params: dict = {"limit": LIST_LIMIT, "type": "public"}
        if language:
            params["language"] = language
        voices = self._list("/v3/voices", params)
        if language:  # la API a veces ignora el filtro: lo aplicamos también acá
            names = LANG_NAMES.get(language.lower(), {language.lower()})
            voices = [v for v in voices
                      if (v.get("language") or "").lower() in names
                      or (v.get("language") or "").lower().startswith(language.lower())]
        return voices

    def find_voices(self, prompt: str, seed: int = 0) -> list[dict]:
        """Búsqueda semántica en la biblioteca de voces (POST /v3/voices). Gratis, 3 por seed."""
        data = self._json(self.session.post(f"{HEYGEN_API}/v3/voices",
                                             json={"prompt": prompt, "seed": seed},
                                             timeout=self.timeout))
        return (data or {}).get("voices", [])


LANG_NAMES = {
    "es": {"spanish", "español", "espanol", "es"},
    "en": {"english", "en"},
    "pt": {"portuguese", "português", "pt"},
}


def _heygen() -> HeyGenClient:
    return HeyGenClient(os.environ.get("HEYGEN_API_KEY", ""))


# ---------------------------------------------------------------------------
# Config de avatar/voz por sitio (sites.video_config) con defaults del entorno
# ---------------------------------------------------------------------------
def load_video_configs() -> dict[str, dict]:
    with db.get_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT name, video_config FROM sites")
        rows = cur.fetchall()
    return {r["name"]: dict(r["video_config"] or {}) for r in rows}


def avatar_for(site_name: str, configs: dict[str, dict]) -> dict:
    vc = configs.get(site_name, {})
    return {
        "avatar_id": vc.get("avatar_id") or os.environ.get("HEYGEN_AVATAR_ID", ""),
        "voice_id": vc.get("voice_id") or os.environ.get("HEYGEN_VOICE_ID", ""),
        "locale": vc.get("voice_locale") or os.environ.get("HEYGEN_VOICE_LOCALE") or None,
        "speed": float(vc.get("voice_speed") or os.environ.get("HEYGEN_VOICE_SPEED", 1.0)),
    }


def _append_obs(rec: dict, text: str) -> str:
    prev = (rec.get(nc.F_OBS) or "").strip()
    return f"{prev}\n{text}".strip()[:5000]


# ---------------------------------------------------------------------------
# Paso 1: seguir los renders en curso
# ---------------------------------------------------------------------------
def poll_renders(noco: NocoDBClient, hg: HeyGenClient, tg: TelegramNotifier) -> int:
    done = 0
    for rec in noco.list_by_estado(nc.ESTADO_RENDERIZANDO, limit=50):
        rec_id, video_id = rec["Id"], rec.get(nc.F_HEYGEN_ID)
        titulo = rec.get(nc.F_TITULO, "")
        if not video_id:
            noco.update(rec_id, {nc.F_ESTADO: nc.ESTADO_ERROR,
                                 nc.F_OBS: _append_obs(rec, "Quedó en Renderizando sin ID de HeyGen. "
                                                            "Volvé a ponerlo en Aprobado para reintentar.")})
            continue
        try:
            st = hg.status(video_id)
        except (HeyGenError, requests.RequestException) as exc:
            log.warning("No se pudo consultar el render %s: %s", video_id, exc)
            continue

        status = st.get("status")
        if status == "completed" and st.get("video_url"):
            noco.update(rec_id, {nc.F_ESTADO: nc.ESTADO_VIDEO_LISTO, nc.F_VIDEO_URL: st["video_url"]})
            done += 1
            log.info("Video listo: registro #%s (%s)", rec_id, video_id)
            tg.send(f"🎬 <b>Video listo</b> · {esc(rec.get(nc.F_SITIO))}\n<b>{esc(titulo)}</b>\n"
                    f'<a href="{esc(st["video_url"])}">Ver video</a> · '
                    f'<a href="{esc(noco.record_url(rec_id) or "")}">Abrir en NocoDB</a>\n'
                    f"El link de HeyGen vence en unos días: descargalo.")
        elif status == "failed":
            err = st.get("error")
            err = json.dumps(err, ensure_ascii=False) if isinstance(err, (dict, list)) else str(err)
            noco.update(rec_id, {nc.F_ESTADO: nc.ESTADO_ERROR,
                                 nc.F_OBS: _append_obs(rec, f"HeyGen falló: {err}"[:1000])})
            tg.send(f"⚠️ <b>HeyGen falló</b> · {esc(rec.get(nc.F_SITIO))}\n{esc(titulo)}\n{esc(err[:300])}")
    return done


# ---------------------------------------------------------------------------
# Paso 2: mandar los aprobados a HeyGen
# ---------------------------------------------------------------------------
def submit_approved(noco: NocoDBClient, hg: HeyGenClient, tg: TelegramNotifier) -> int:
    configs = load_video_configs()
    sent = 0
    for rec in noco.list_by_estado(nc.ESTADO_APROBADO, limit=MAX_PER_CYCLE):
        rec_id = rec["Id"]
        site_name = rec.get(nc.F_SITIO, "")
        titulo = rec.get(nc.F_TITULO, "")
        guion = (rec.get(nc.F_GUION_FINAL) or rec.get(nc.F_GUION_GEN) or "").strip()
        av = avatar_for(site_name, configs)

        problema = None
        if not guion:
            problema = "El registro no tiene guion."
        elif len(guion) > MAX_GUION_CHARS:
            problema = f"El guion tiene {len(guion)} caracteres (máximo {MAX_GUION_CHARS})."
        elif not av["avatar_id"] or not av["voice_id"]:
            problema = (f"Falta avatar o voz de HeyGen para '{site_name}' "
                        "(panel → Sitios → Videos y placas, o HEYGEN_AVATAR_ID / HEYGEN_VOICE_ID).")
        if problema:
            noco.update(rec_id, {nc.F_ESTADO: nc.ESTADO_ERROR, nc.F_OBS: _append_obs(rec, problema)})
            tg.send(f"⚠️ <b>No se pudo mandar a HeyGen</b> · {esc(site_name)}\n{esc(titulo)}\n{esc(problema)}")
            continue

        # Se marca antes de llamar a HeyGen para no generar dos videos si algo se corta a mitad.
        noco.update(rec_id, {nc.F_ESTADO: nc.ESTADO_RENDERIZANDO})
        try:
            video_id = hg.generate(guion, av["avatar_id"], av["voice_id"], title=titulo,
                                   speed=av["speed"], locale=av["locale"])
        except (HeyGenError, requests.RequestException) as exc:
            noco.update(rec_id, {nc.F_ESTADO: nc.ESTADO_ERROR,
                                 nc.F_OBS: _append_obs(rec, f"No se pudo crear el video: {exc}"[:1000])})
            tg.send(f"⚠️ <b>HeyGen rechazó el pedido</b> · {esc(site_name)}\n{esc(titulo)}\n{esc(str(exc)[:300])}")
            continue

        noco.update(rec_id, {nc.F_HEYGEN_ID: video_id})
        sent += 1
        log.info("Registro #%s enviado a HeyGen (video_id %s)", rec_id, video_id)
    return sent


def run_video_cycle() -> None:
    noco, hg, tg = _nocodb(), _heygen(), _telegram()
    try:
        listos = poll_renders(noco, hg, tg)
        enviados = submit_approved(noco, hg, tg)
    except (nc.NocoDBError, requests.RequestException) as exc:
        log.error("NocoDB no disponible, corto el ciclo: %s", exc)
        return
    log.info("Ciclo de video: %s enviados a HeyGen, %s listos", enviados, listos)


def refresh_link(rec_id: int) -> None:
    noco, hg = _nocodb(), _heygen()
    rows = noco.find(f"(Id,eq,{int(rec_id)})", limit=1)
    if not rows or not rows[0].get(nc.F_HEYGEN_ID):
        raise SystemExit("Ese registro no existe o no tiene ID de HeyGen.")
    st = hg.status(rows[0][nc.F_HEYGEN_ID])
    if st.get("status") != "completed":
        raise SystemExit(f"El video está en estado '{st.get('status')}'.")
    noco.update(int(rec_id), {nc.F_VIDEO_URL: st["video_url"]})
    print(st["video_url"])


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _print_more(hg: HeyGenClient) -> None:
    info = hg.last_page_info
    if info.get("has_more") or info.get("next_token") or info.get("next_cursor") or info.get("next"):
        print(f"(hay más resultados de los {LIST_LIMIT} mostrados: {info})")


def _cli():
    ap = argparse.ArgumentParser(description="Productor de video (HeyGen)")
    ap.add_argument("--cycle", action="store_true", help="Corre un ciclo completo (lo usa el scheduler)")
    ap.add_argument("--list-avatars", action="store_true", help="Lista los avatares de la cuenta de HeyGen")
    ap.add_argument("--list-voices", action="store_true", help="Lista las voces de HeyGen")
    ap.add_argument("--lang", default="es", help="Código de idioma para --list-voices (es, en, pt...)")
    ap.add_argument("--find-voice", metavar="DESCRIPCIÓN",
                    help='Busca voces por descripción, ej. "locutor argentino de noticias, voz masculina"')
    ap.add_argument("--seed", type=int, default=0, help="Para --find-voice: 0, 3, 6... trae otras opciones")
    ap.add_argument("--refresh-link", type=int, metavar="ID", help="Renueva el link vencido de un registro")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO,
                        format="[%(asctime)s] %(name)-20s %(levelname)-8s %(message)s",
                        datefmt="%H:%M:%S")

    if args.cycle:
        run_video_cycle()
    elif args.list_avatars:
        hg = _heygen()
        for lk in hg.looks():
            lid = lk.get("look_id") or lk.get("id") or lk.get("avatar_id")
            name = lk.get("name") or lk.get("look_name") or lk.get("avatar_name") or ""
            kind = lk.get("type") or lk.get("avatar_type") or ""
            print(f"{str(lid):40} {name} {('· ' + kind) if kind else ''}")
        _print_more(hg)
    elif args.list_voices:
        hg = _heygen()
        for v in hg.voices(args.lang):
            print(f"{str(v.get('voice_id')):40} {v.get('name')} · {v.get('language')} · {v.get('gender')}")
        _print_more(hg)
    elif args.find_voice:
        hg = _heygen()
        for seed in range(args.seed, args.seed + 3):
            for v in hg.find_voices(args.find_voice, seed):
                print(f"{str(v.get('voice_id')):40} {v.get('name')} · {v.get('language')} · "
                      f"{v.get('gender')} · locale: {'sí' if v.get('support_locale') else 'no'}")
                if v.get("preview_audio_url"):
                    print(f"{'':40} escuchar: {v['preview_audio_url']}")
    elif args.refresh_link:
        refresh_link(args.refresh_link)
    else:
        ap.print_help()


if __name__ == "__main__":
    _cli()
