"""
Promociones de Mercado Libre — recurso /seller-promotions (app_version=v2).

Todo lo que la pantalla /promociones/<alias> necesita:
  - listar las campañas a las que la cuenta está invitada
  - ver los ítems candidatos / adentro de cada una, con margen estimado
  - sumar y quitar ítems
  - crear una campaña propia (SELLER_CAMPAIGN) o descuentos individuales
    (PRICE_DISCOUNT)
  - plantillas: productos + % de descuento guardados para repetir una
    campaña que terminó (las de ML no se pueden clonar: las crea solo ML)

Contratos tomados de la documentación oficial (developers.mercadolibre.com.ar,
"Central de promociones" y una página por tipo, revisadas el 2026-10-07).
"""
from __future__ import annotations

import json
import os
import re
import time

from core.ml_client import MLApiError

DATA_DIR = os.path.join(os.path.dirname(__file__), '..', 'data')
V2 = {'app_version': 'v2'}

# modo:
#   precio        → el vendedor define deal_price
#   precio_stock  → deal_price + stock reservado (relámpago)
#   aceptar       → el descuento lo fija ML; solo se acepta (promotion_id [+ offer_id])
#   no_soportado  → existe pero no se gestiona desde acá
TIPOS = {
    'DEAL':                   {'nombre': 'Campaña tradicional',      'modo': 'precio'},
    'MARKETPLACE_CAMPAIGN':   {'nombre': 'Co-fondeada por ML',       'modo': 'aceptar'},
    'VOLUME':                 {'nombre': 'Descuento por cantidad',   'modo': 'aceptar'},
    'PRE_NEGOTIATED':         {'nombre': 'Descuento pre-acordado',   'modo': 'aceptar'},
    'UNHEALTHY_STOCK':        {'nombre': 'Liquidación stock Full',   'modo': 'aceptar'},
    'SMART':                  {'nombre': 'Co-fondeada automatizada', 'modo': 'aceptar'},
    'PRICE_MATCHING':         {'nombre': 'Precios competitivos',     'modo': 'aceptar'},
    'DOD':                    {'nombre': 'Oferta del día',           'modo': 'precio'},
    'LIGHTNING':              {'nombre': 'Oferta relámpago',         'modo': 'precio_stock'},
    'SELLER_CAMPAIGN':        {'nombre': 'Campaña propia',           'modo': 'precio'},
    'PRICE_DISCOUNT':         {'nombre': 'Descuento individual',     'modo': 'precio'},
    'SELLER_COUPON_CAMPAIGN': {'nombre': 'Cupón del vendedor',       'modo': 'no_soportado'},
}

# Tipos que Mercado Libre permite crear al vendedor (y por lo tanto "clonar")
# Tipos que aceptan un precio aparte, más bajo, para compradores Meli+ (top_deal_price)
TIPOS_CON_MELI = ('DEAL', 'SELLER_CAMPAIGN', 'PRICE_DISCOUNT')
DIAS_MAX_PROPIA = 14            # SELLER_CAMPAIGN y PRICE_DISCOUNT: plazo máximo
DESCUENTO_MIN_PCT = 5           # PRICE_DISCOUNT: rango permitido por ML
DESCUENTO_MAX_PCT = 80
ESTADOS_ADENTRO = ('started', 'pending')


# Los IDs llegan del navegador y van dentro del path de la API: sin esto,
# "../../items/MLA1" haría que el panel llame a otro endpoint con el token.
_RE_ITEM = re.compile(r'^ML[A-Z]\d+$')
_RE_PROMO = re.compile(r'^[A-Za-z0-9_-]+$')


def _item(item_id) -> str:
    if not _RE_ITEM.match(str(item_id or '')):
        raise ValueError(f'ID de publicación inválido: {item_id!r}')
    return item_id


def _promo(promo_id) -> str:
    if not _RE_PROMO.match(str(promo_id or '')):
        raise ValueError(f'ID de promoción inválido: {promo_id!r}')
    return promo_id


def tipo_info(tipo: str) -> dict:
    return TIPOS.get(tipo, {'nombre': tipo, 'modo': 'no_soportado'})


def _uid(client) -> str:
    if not client.account.user_id:
        client.account.user_id = client.get_me()['id']
    return str(client.account.user_id)


# ── Lectura ──────────────────────────────────────────────────────────────────

def listar_promociones(client) -> list[dict]:
    """Todas las promociones a las que la cuenta está invitada o que creó."""
    uid = _uid(client)
    out, offset = [], 0
    while True:
        data = client._get(f'/seller-promotions/users/{uid}',
                           {**V2, 'offset': offset, 'limit': 50})
        res = data.get('results') or []
        for p in res:
            info = tipo_info(p.get('type'))
            out.append({**p, 'tipo_nombre': info['nombre'], 'modo': info['modo']})
        total = (data.get('paging') or {}).get('total') or 0
        offset += len(res)
        if not res or offset >= total:
            break
    return out


def items_de_promocion(client, promo_id: str, tipo: str, status: str | None = None,
                       max_items: int = 3000) -> list[dict]:
    """Ítems de una promoción. Pagina con search_after (TTL 5 min en ML)."""
    params = {**V2, 'promotion_type': tipo, 'limit': 50}
    if status:
        params['status'] = status
    out = []
    while len(out) < max_items:
        data = client._get(f'/seller-promotions/promotions/{_promo(promo_id)}/items', params)
        res = data.get('results') or []
        out.extend(res)
        sa = data.get('search_after') or data.get('searchAfter')
        if not res or not sa:
            break
        params['search_after'] = sa
    return out


def promos_del_item(client, item_id: str) -> list[dict]:
    data = client._get(f'/seller-promotions/items/{_item(item_id)}', V2)
    return data if isinstance(data, list) else (data or {}).get('results') or []


LIMITES = ('min_discounted_price', 'max_discounted_price',
           'suggested_discounted_price', 'original_price')


def completar_limites(client, crudos: list[dict], tipo: str, max_items: int = 60) -> None:
    """Relámpago / oferta del día: la lista de la promo no trae el tope ni el
    sugerido de cada candidato (y su "price" es más alto de lo que ML acepta).
    Los toma de /seller-promotions/items/{id}, que sí los tiene."""
    for it in [c for c in crudos if c.get('status') == 'candidate'][:max_items]:
        try:
            p = next((x for x in promos_del_item(client, it['id']) if x.get('type') == tipo), None)
        except Exception:
            continue
        for k in LIMITES:
            if p and p.get(k):
                it[k] = p[k]


def promo_activa_del_item(client, item_id: str) -> dict | None:
    """La primera promoción en la que el ítem está adentro (activa o programada)."""
    for p in promos_del_item(client, item_id):
        if p.get('status') in ESTADOS_ADENTRO:
            return p
    return None


# ── Margen ───────────────────────────────────────────────────────────────────

# ── Escritura ────────────────────────────────────────────────────────────────

def precio_con_descuento(original: float, descuento_pct: float) -> int:
    return int(round(float(original) * (1 - float(descuento_pct) / 100)))


def body_para_sumar(tipo: str, promo_id: str | None, *, deal_price=None,
                    stock=None, offer_id=None, desde=None, hasta=None,
                    start_date=None, finish_date=None, top_deal_price=None) -> dict:
    """Arma el body del POST /seller-promotions/items/{id} según el tipo.

    Lanza ValueError si falta algo que ML va a rechazar igual.
    """
    modo = tipo_info(tipo)['modo']
    if modo == 'no_soportado':
        raise ValueError(f'El tipo {tipo} no se gestiona desde el panel')
    body = {'promotion_type': tipo}
    if promo_id and tipo != 'PRICE_DISCOUNT':
        body['promotion_id'] = promo_id
    if modo == 'aceptar':
        if offer_id:
            body['offer_id'] = offer_id
        return body
    if not deal_price or float(deal_price) <= 0:
        raise ValueError('Falta el precio de la promoción')
    body['deal_price'] = round(float(deal_price), 2)
    if top_deal_price and tipo in TIPOS_CON_MELI:
        if float(top_deal_price) >= body['deal_price']:
            raise ValueError('El precio Meli+ tiene que ser menor que el de la promo')
        body['top_deal_price'] = round(float(top_deal_price), 2)
    if modo == 'precio_stock':
        if not stock or int(stock) <= 0:
            raise ValueError('La oferta relámpago necesita stock reservado')
        body['stock'] = int(stock)
    if start_date and finish_date and tipo != 'PRICE_DISCOUNT':
        body['start_date'], body['finish_date'] = start_date, finish_date
    if tipo == 'PRICE_DISCOUNT':
        if not (desde and hasta):
            raise ValueError('El descuento individual necesita fechas')
        body['start_date'] = f'{desde}T00:00:00'
        body['finish_date'] = f'{hasta}T00:00:00'
    return body


def sumar_item(client, item_id: str, body: dict) -> dict:
    """POST a ML. Reintenta una vez si el ítem está bloqueado (423)."""
    path = f'/seller-promotions/items/{_item(item_id)}?app_version=v2'
    try:
        return client._post(path, body)
    except MLApiError as e:
        if e.status_code != 423:
            raise
        time.sleep(2)
        return client._post(path, body)


def error_legible(e: Exception) -> str:
    """El mensaje de ML sin el ruido del wrapper."""
    txt = str(e)
    i = txt.find('{')
    if i >= 0:
        try:
            j = json.loads(txt[i:])
            causas = [c.get('error_message') or c.get('message') for c in (j.get('cause') or [])
                      if isinstance(c, dict)]
            return '; '.join(c for c in causas if c) or j.get('message') or txt
        except ValueError:
            pass
    return txt[:300]


# ── Plantillas ───────────────────────────────────────────────────────────────
