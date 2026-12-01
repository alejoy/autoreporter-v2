from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, HttpUrl, model_validator
from typing import Optional, Literal
from psycopg2.extras import Json

from api.auth import get_current_user
from api.db import get_conn
from api.crypto import encrypt, decrypt

router = APIRouter(prefix="/sites", tags=["sites"])


class VideoConfig(BaseModel):
    """Módulo de derivados (Newsroom OS). flow=disabled lo apaga para el sitio."""
    flow: Literal["disabled", "queue", "auto"] = "disabled"
    tag_slug: str = "video"
    display_name: Optional[str] = None
    cierre: Optional[str] = None
    # HeyGen (si están vacíos se usan HEYGEN_AVATAR_ID / HEYGEN_VOICE_ID del entorno)
    avatar_id: Optional[str] = None
    voice_id: Optional[str] = None
    voice_speed: Optional[float] = None
    voice_locale: Optional[str] = None   # ej. "es-AR"; solo si la voz lo soporta

    @model_validator(mode="before")
    @classmethod
    def _empty_to_none(cls, data):
        # El formulario manda "" en los campos vacíos.
        if isinstance(data, dict):
            data = {k: v for k, v in data.items() if v not in ("", None)}
        return data


class SiteIn(BaseModel):
    name: str
    wp_url: str
    wp_user: str
    wp_password: str = ""   # plana — se encripta al guardar; vacía en edición = no cambiar
    active: bool = True
    video_config: VideoConfig = VideoConfig()


def _video_json(vc: VideoConfig) -> Json:
    return Json({k: v for k, v in vc.model_dump().items() if v not in (None, "")})


class SiteOut(BaseModel):
    id: int
    name: str
    wp_url: str
    wp_user: str
    active: bool
    video_config: dict = {}


@router.get("/", response_model=list[SiteOut])
def list_sites(_=Depends(get_current_user)):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id, name, wp_url, wp_user, active, video_config FROM sites ORDER BY id")
            return cur.fetchall()


@router.get("/{site_id}", response_model=SiteOut)
def get_site(site_id: int, _=Depends(get_current_user)):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id, name, wp_url, wp_user, active, video_config FROM sites WHERE id = %s", (site_id,))
            row = cur.fetchone()
    if not row:
        raise HTTPException(404, "Sitio no encontrado")
    return row


@router.post("/", response_model=SiteOut, status_code=201)
def create_site(body: SiteIn, _=Depends(get_current_user)):
    if not body.wp_password:
        raise HTTPException(422, "La Application Password es obligatoria al crear un sitio")
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO sites (name, wp_url, wp_user, wp_password_enc, active, video_config)
                VALUES (%s, %s, %s, %s, %s, %s)
                RETURNING id, name, wp_url, wp_user, active, video_config
            """, (body.name, body.wp_url, body.wp_user, encrypt(body.wp_password), body.active,
                  _video_json(body.video_config)))
            row = cur.fetchone()
        conn.commit()
    return row


@router.put("/{site_id}", response_model=SiteOut)
def update_site(site_id: int, body: SiteIn, _=Depends(get_current_user)):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE sites SET name=%s, wp_url=%s, wp_user=%s,
                    wp_password_enc=COALESCE(%s, wp_password_enc), active=%s, video_config=%s
                WHERE id=%s
                RETURNING id, name, wp_url, wp_user, active, video_config
            """, (body.name, body.wp_url, body.wp_user,
                  encrypt(body.wp_password) if body.wp_password else None,
                  body.active, _video_json(body.video_config), site_id))
            row = cur.fetchone()
        conn.commit()
    if not row:
        raise HTTPException(404, "Sitio no encontrado")
    return row


@router.delete("/{site_id}", status_code=204)
def delete_site(site_id: int, _=Depends(get_current_user)):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM sites WHERE id = %s", (site_id,))
        conn.commit()
