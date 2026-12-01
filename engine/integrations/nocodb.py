"""
Cliente mínimo de NocoDB (API v3 de datos: /api/v3/data/{base}/{tabla}/records) para la tabla "Trabajos de video".

NocoDB es la única fuente de verdad del estado editorial:
el motor crea registros "Para aprobar" y lee los "Aprobado".
"""
from __future__ import annotations

import logging
from typing import Any

import requests

log = logging.getLogger(__name__)

# Nombres de columnas tal como están en NocoDB (base "Newsroom OS - Derivados")
F_TITULO = "Título de la nota"
F_ESTADO = "Estado"
F_SITIO = "Sitio"
F_LINK = "Link de la nota"
F_WP_ID = "ID WordPress"
F_GUION_GEN = "Guion generado"
F_GUION_FINAL = "Guion final"
F_PLACAS_TXT = "Textos de placas"
F_REDES = "Texto para redes"
F_APROBADO_POR = "Aprobado por"
F_FECHA_APROB = "Fecha de aprobación"
F_HEYGEN_ID = "ID render HeyGen"
F_VIDEO_URL = "Link al video"
F_PLACAS = "Placas"
F_OBS = "Observaciones"

ESTADO_PARA_APROBAR = "Para aprobar"
ESTADO_APROBADO = "Aprobado"
ESTADO_RENDERIZANDO = "Renderizando"
ESTADO_VIDEO_LISTO = "Video listo"
ESTADO_PUBLICADO = "Publicado"
ESTADO_DESCARTADO = "Descartado"
ESTADO_ERROR = "Error"
class NocoDBClient:
    """
    Usa la API v3 porque en NocoDB con workspaces la ruta v2
    /api/v2/tables/{tabla}/records devuelve ERR_TABLE_NOT_FOUND.
    v3 envuelve cada registro como {"id": ..., "fields": {...}}; este cliente
    lo aplana a {"Id": ..., **fields} para que el resto del código no cambie.
    """

    def __init__(self, base_url: str, token: str, base_id: str, table_id: str,
                 record_url_template: str | None = None, timeout: int = 20):
        self.base_url = base_url.rstrip("/")
        self.base_id = base_id
        self.table_id = table_id
        self.record_url_template = record_url_template
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers.update({"xc-token": token, "Content-Type": "application/json"})

    # ---------- bajo nivel ----------
    @property
    def _records_url(self) -> str:
        return f"{self.base_url}/api/v3/data/{self.base_id}/{self.table_id}/records"

    def _check(self, resp: requests.Response) -> Any:
        if resp.status_code >= 400:
            raise NocoDBError(f"NocoDB {resp.status_code}: {resp.text[:300]}")
        return resp.json() if resp.content else None

    @staticmethod
    def _records(data: Any) -> list[dict]:
        if isinstance(data, dict):
            data = data.get("records", data.get("list", []))
        return data if isinstance(data, list) else []

    @staticmethod
    def _flatten(rec: dict) -> dict:
        rec_id = rec.get("id", rec.get("Id"))
        return {"Id": rec_id, **(rec.get("fields") or {})}

    # ---------- operaciones ----------
    def find(self, where: str, fields: list[str] | None = None, limit: int = 25) -> list[dict]:
        params: dict[str, Any] = {"where": where, "pageSize": limit}
        if fields:
            params["fields"] = ",".join(f for f in fields if f not in ("Id", "id"))
        data = self._check(self.session.get(self._records_url, params=params, timeout=self.timeout))
        return [self._flatten(r) for r in self._records(data)]

    def exists_for_post(self, site_name: str, wp_post_id: int) -> bool:
        where = f"({F_WP_ID},eq,{int(wp_post_id)})~and({F_SITIO},eq,{site_name})"
        return bool(self.find(where, fields=[F_WP_ID], limit=1))

    def create(self, record: dict) -> int:
        data = self._check(self.session.post(self._records_url, json=[{"fields": record}],
                                             timeout=self.timeout))
        rows = self._records(data)
        rec_id = rows[0].get("id", rows[0].get("Id")) if rows else None
        if rec_id is None:
            raise NocoDBError(f"Respuesta inesperada al crear registro: {data}")
        return int(rec_id)

    def update(self, rec_id: int, fields: dict) -> None:
        self._check(self.session.patch(self._records_url, json=[{"id": rec_id, "fields": fields}],
                                       timeout=self.timeout))

    def list_by_estado(self, estado: str, limit: int = 25) -> list[dict]:
        return self.find(f"({F_ESTADO},eq,{estado})", limit=limit)

    def record_url(self, rec_id: int) -> str | None:
        if not self.record_url_template:
            return None
        return self.record_url_template.format(id=rec_id)
