import requests
from datetime import datetime, timedelta
from typing import Any

from .models import MLAccount

ML_API_BASE = "https://api.mercadolibre.com"
ML_AUTH_URL = "https://api.mercadolibre.com/oauth/token"


class MLApiError(Exception):
    def __init__(self, message: str, status_code: int = None):
        super().__init__(message)
        self.status_code = status_code


class MLClient:
    """API client for a single MercadoLibre account."""

    def __init__(self, account: MLAccount, on_token_refresh=None, reload_account=None):
        self.account = account
        self.on_token_refresh = on_token_refresh  # callback to persist updated tokens
        # callback que relee la cuenta guardada: otro proceso puede haber renovado ya
        self.reload_account = reload_account
        self.session = requests.Session()

    def _adopt_stored(self):
        """Copia el token guardado si es distinto del que tenemos en memoria."""
        fresh = self.reload_account() if self.reload_account else None
        if fresh and fresh.access_token and fresh.access_token != self.account.access_token:
            for k in ('access_token', 'refresh_token', 'token_expires_at', 'user_id'):
                setattr(self.account, k, getattr(fresh, k))
            return True
        return False

    def _ensure_token(self, force: bool = False):
        """Renueva UNA sola vez aunque haya varios procesos/hilos a la vez.
        Bug 03/12/2026: cada proceso renovaba por su cuenta con su copia vieja
        del refresh_token (de un solo uso) → ML lo tomó como reuso y dejó la
        autorización INACTIVA (403 PolicyAgent en todo)."""
        if not force and self.account.is_token_valid():
            return
        from .db_storage import db_lock
        usado = self.account.access_token
        with db_lock(f'ml_token:{self.account.alias}'):
            self._adopt_stored()
            if force and self.account.access_token != usado:
                return          # otro proceso ya lo renovó mientras esperábamos
            if force or not self.account.is_token_valid():
                self._refresh_token()

    def _refresh_token(self):
        resp = requests.post(ML_AUTH_URL, data={
            "grant_type": "refresh_token",
            "client_id": self.account.client_id,
            "client_secret": self.account.client_secret,
            "refresh_token": self.account.refresh_token,
        })
        if resp.status_code != 200:
            raise MLApiError(
                f"Token refresh failed for '{self.account.alias}': {resp.text}",
                resp.status_code,
            )
        data = resp.json()
        self.account.access_token = data["access_token"]
        self.account.refresh_token = data["refresh_token"]
        expires_in = data.get("expires_in", 21600)
        self.account.token_expires_at = (
            datetime.now() + timedelta(seconds=expires_in)
        ).isoformat()
        self.account.user_id = data.get("user_id")

        if self.on_token_refresh:
            self.on_token_refresh(self.account)

    def _get(self, path: str, params: dict = None) -> Any:
        self._ensure_token()
        resp = self.session.get(
            f"{ML_API_BASE}{path}",
            headers={"Authorization": f"Bearer {self.account.access_token}"},
            params=params or {},
        )
        if resp.status_code == 401:
            # Token might have just expired, try one refresh
            self._ensure_token(force=True)
            resp = self.session.get(
                f"{ML_API_BASE}{path}",
                headers={"Authorization": f"Bearer {self.account.access_token}"},
                params=params or {},
            )
        if not resp.ok:
            raise MLApiError(f"GET {path} failed: {resp.text}", resp.status_code)
        return resp.json()

    def _put(self, path: str, payload: dict) -> Any:
        self._ensure_token()
        resp = self.session.put(
            f"{ML_API_BASE}{path}",
            headers={
                "Authorization": f"Bearer {self.account.access_token}",
                "Content-Type": "application/json",
            },
            json=payload,
        )
        if not resp.ok:
            raise MLApiError(f"PUT {path} failed: {resp.text}", resp.status_code)
        return resp.json()

    def _post(self, path: str, payload: dict) -> Any:
        self._ensure_token()
        resp = self.session.post(
            f"{ML_API_BASE}{path}",
            headers={
                "Authorization": f"Bearer {self.account.access_token}",
                "Content-Type": "application/json",
            },
            json=payload,
        )
        if not resp.ok:
            raise MLApiError(f"POST {path} failed: {resp.text}", resp.status_code)
        # Algunos POST de ML (ej. mensajes de reclamos) responden 201 sin body
        try:
            return resp.json()
        except ValueError:
            return None

    def _delete(self, path: str, params: dict = None) -> Any:
        self._ensure_token()
        resp = self.session.delete(
            f"{ML_API_BASE}{path}",
            headers={"Authorization": f"Bearer {self.account.access_token}"},
            params=params or {},
        )
        if not resp.ok:
            raise MLApiError(f"DELETE {path} failed: {resp.text}", resp.status_code)
        # Varios DELETE de ML responden 200 con body vacio o "null"
        try:
            return resp.json()
        except ValueError:
            return None

    # ── User ─────────────────────────────────────────────────────────────────

    def get_me(self) -> dict:
        return self._get("/users/me")

    # ── Listings ──────────────────────────────────────────────────────────────

    def get_my_listings(self, limit: int = 50, offset: int = 0, status: str = "active") -> dict:
        user_id = self.account.user_id
        if not user_id:
            me = self.get_me()
            user_id = me["id"]
            self.account.user_id = user_id
        return self._get(
            f"/users/{user_id}/items/search",
            params={"limit": limit, "offset": offset, "status": status},
        )

    def get_item(self, item_id: str) -> dict:
        return self._get(f"/items/{item_id}")

    def update_item(self, item_id: str, payload: dict) -> dict:
        return self._put(f"/items/{item_id}", payload)

    def create_item(self, payload: dict) -> dict:
        return self._post("/items", payload)

    def update_listing_type(self, item_id: str, listing_type_id: str) -> dict:
        """Cambia gold_special <-> gold_pro en una publicacion YA existente.

        Endpoint dedicado (no el PUT generico de update_item) — confirmado
        en la documentacion oficial de ML (2026-09-20, "Tipos de
        publicacion"): POST /items/{id}/listing_type con {"id": ...}. Sin
        cargo, permitido en cualquier momento entre estos dos tipos.
        """
        return self._post(f"/items/{item_id}/listing_type", {"id": listing_type_id})

    # ── Questions ─────────────────────────────────────────────────────────────

    def get_unanswered_questions(self) -> dict:
        user_id = self.account.user_id
        if not user_id:
            me = self.get_me()
            user_id = me["id"]
        return self._get(
            "/questions/search",
            params={"seller_id": user_id, "status": "UNANSWERED"},
        )

    def answer_question(self, question_id: int, text: str) -> dict:
        return self._post("/answers", {"question_id": question_id, "text": text})

    # ── Orders ────────────────────────────────────────────────────────────────

    def get_recent_orders(self, limit: int = 50) -> dict:
        return self._get("/orders/search/recent", params={"limit": limit})

    # ── Fees ──────────────────────────────────────────────────────────────────

    def get_listing_fee_rate(self, listing_type_id: str, price: float = 10000) -> float | None:
        """Consulta la API de ML y devuelve la tasa de comisión real para un tipo de publicación."""
        try:
            raw = self._get(
                "/sites/MLA/listing_prices",
                params={"price": price, "listing_type_id": listing_type_id},
            )
            # La API devuelve una lista; tomar el primer elemento
            data   = raw[0] if isinstance(raw, list) and raw else (raw if isinstance(raw, dict) else {})
            fee = data.get("sale_fee_amount", 0)
            if price > 0 and fee:
                return round(fee / price, 4)
        except MLApiError:
            pass
        return None
