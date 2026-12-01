"""
Productor de video — Newsroom OS (HeyGen)

Ciclo (cada HEYGEN_INTERVAL_MIN minutos, lo dispara api/scheduler.py si HEYGEN_ENABLED=1):
  1. Revisa los registros "Renderizando" de NocoDB y consulta su estado en HeyGen:
       - completed → guarda el link en "Link al video" y pasa a "Video listo".
       - failed    → pasa a "Error" con el motivo en Observaciones.
  2. Toma los registros "Aprobado" (hasta HEYGEN_MAX_PER_CYCLE), manda el "Guion final"
     a HeyGen y los pasa a "Renderizando" con el "ID render HeyGen".

Avatar y voz: se configuran por sitio en el panel (Sitios → Videos y placas) o, si el
sitio no los tiene, con HEYGEN_AVATAR_ID y HEYGEN_VOICE_ID. Formato vertical 1080x1920.

El link que devuelve HeyGen vence a los pocos días. Para conseguir uno nuevo:
    python -m agents.video_producer --refresh-link <ID del registro en NocoDB>

Uso (desde engine/, con el .env cargado):
    python -m agents.video_producer --cycle
    python -m agents.video_producer --list-avatars
    python -m agents.video_producer --list-voices [--lang Spanish]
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
MAX_GUION_CHARS = 4800        # HeyGen acepta hasta 5000 caracteres por bloque de texto


class HeyGenError(RuntimeError):
    pass


# ---------------------------------------------------------------------------
# HeyGen
# ---------------------------------------------------------------------------
class HeyGenClient:
    def __init__(self, api_key: str, timeout: int = 30):
        if not api_key:
            raise SystemExit("Falta HEYGEN_API_KEY en el entorno.")
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers.update({"X-Api-Key": api_key, "Accept": "application/json"})

    def _json(self, resp: requests.Response) -> dict:
        try:
            data = resp.json()
        except ValueError:
            data = {}
        if resp.status_code >= 400 or data.get("error"):
            err = data.get("error") or resp.text[:300]
            raise HeyGenError(f"HeyGen {resp.status_code}: {err}")
        return data.get("data") or {}

    def generate(self, guion: str, avatar_id: str, voice_id: str, title: str,
                 avatar_type: str = "avatar", speed: float = 1.0) -> str:
        if avatar_type == "talking_photo":
            character = {"type": "talking_photo", "talking_photo_id": avatar_id}
        else:
            character = {"type": "avatar", "avatar_id": avatar_id, "avatar_style": "normal"}
        body = {
            "title": title[:100],
            "video_inputs": [{
                "character": character,
                "voice": {"type": "text", "input_text": guion, "voice_id": voice_id, "speed": speed},
            }],
            "dimension": {"width": WIDTH, "height": HEIGHT},
        }
        data = self._json(self.session.post(f"{HEYGEN_API}/v2/video/generate", json=body,
                                             timeout=self.timeout))
        video_id = data.get("video_id")
        if not video_id:
            raise HeyGenError(f"HeyGen no devolvió video_id: {data}")
        return video_id

    def status(self, video_id: str) -> dict:
        """{'status': pending|waiting|processing|completed|failed, 'video_url': ..., 'error': ...}"""
        return self._json(self.session.get(f"{HEYGEN_API}/v1/video_status.get",
                                           params={"video_id": video_id}, timeout=self.timeout))

    def avatars(self) -> dict:
        return self._json(self.session.get(f"{HEYGEN_API}/v2/avatars", timeout=self.timeout))

    def voices(self) -> list[dict]:
        return self._json(self.session.get(f"{HEYGEN_API}/v2/voices", timeout=self.timeout)).get("voices", [])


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
        "avatar_type": vc.get("avatar_type") or os.environ.get("HEYGEN_AVATAR_TYPE", "avatar"),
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
                                   avatar_type=av["avatar_type"], speed=av["speed"])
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
def _cli():
    ap = argparse.ArgumentParser(description="Productor de video (HeyGen)")
    ap.add_argument("--cycle", action="store_true", help="Corre un ciclo completo (lo usa el scheduler)")
    ap.add_argument("--list-avatars", action="store_true", help="Lista los avatares de la cuenta de HeyGen")
    ap.add_argument("--list-voices", action="store_true", help="Lista las voces de HeyGen")
    ap.add_argument("--lang", default="Spanish", help="Filtro de idioma para --list-voices")
    ap.add_argument("--refresh-link", type=int, metavar="ID", help="Renueva el link vencido de un registro")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO,
                        format="[%(asctime)s] %(name)-20s %(levelname)-8s %(message)s",
                        datefmt="%H:%M:%S")

    if args.cycle:
        run_video_cycle()
    elif args.list_avatars:
        data = _heygen().avatars()
        for a in data.get("avatars", []):
            print(f"avatar         {a.get('avatar_id'):40} {a.get('avatar_name')}")
        for t in data.get("talking_photos", []):
            print(f"talking_photo  {t.get('talking_photo_id'):40} {t.get('talking_photo_name')}")
    elif args.list_voices:
        for v in _heygen().voices():
            if args.lang.lower() in (v.get("language") or "").lower():
                print(f"{v.get('voice_id'):40} {v.get('name')} · {v.get('language')} · {v.get('gender')}")
    elif args.refresh_link:
        refresh_link(args.refresh_link)
    else:
        ap.print_help()


if __name__ == "__main__":
    _cli()
