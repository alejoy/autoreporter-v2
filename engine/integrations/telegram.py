"""
Avisos por Telegram. Solo notifica: la aprobación se hace en NocoDB.
Si no hay token configurado, los avisos se loguean y no se envían.
"""
from __future__ import annotations

import html
import logging

import requests

log = logging.getLogger(__name__)


class TelegramNotifier:
    def __init__(self, token: str | None, chat_id: str | None, timeout: int = 15):
        self.token = token
        self.chat_id = chat_id
        self.timeout = timeout

    @property
    def enabled(self) -> bool:
        return bool(self.token and self.chat_id)

    def send(self, text_html: str) -> bool:
        if not self.enabled:
            log.info("[telegram deshabilitado] %s", text_html)
            return False
        try:
            r = requests.post(
                f"https://api.telegram.org/bot{self.token}/sendMessage",
                data={
                    "chat_id": self.chat_id,
                    "text": text_html,
                    "parse_mode": "HTML",
                    "disable_web_page_preview": "true",
                },
                timeout=self.timeout,
            )
            if r.status_code >= 400:
                log.warning("Telegram %s: %s", r.status_code, r.text[:200])
                return False
            return True
        except requests.RequestException as exc:  # un aviso caído no frena el flujo
            log.warning("Telegram no disponible: %s", exc)
            return False


def esc(text: str | None) -> str:
    return html.escape(text or "", quote=False)
