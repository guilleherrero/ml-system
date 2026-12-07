"""
Conector de lectura de Mercado Ads (Product Ads).

Lo usan las impresiones y el gasto de publicidad de Publicaciones, Promociones,
Contabilidad, Cerebro y el resumen diario. La pantalla "Meli Ads" se eliminó
el 07/12/2026; acá queda solo la lectura que esas secciones necesitan.

data/raw/ads_performance.csv (sku, date, impressions, clicks, spend,
conversions, revenue) lo lee Top acciones.
"""

import csv
import logging
import os
from typing import Any

_RAW_DIR      = os.path.join(os.path.dirname(__file__), '..', 'data', 'raw')


# ── Helpers ───────────────────────────────────────────────────────────────────

def _csv_path(filename: str) -> str:
    return os.path.join(_RAW_DIR, filename)


def _read_csv(filename: str) -> list[dict]:
    path = _csv_path(filename)
    if not os.path.exists(path):
        return []
    rows = []
    try:
        with open(path, encoding='utf-8') as f:
            reader = csv.DictReader(f)
            for row in reader:
                rows.append({k.strip(): v.strip() for k, v in row.items()})
    except Exception as e:
        logging.warning(f'[meli_ads] Error leyendo {filename}: {e}')
    return rows


def _float(val: Any, default: float = 0.0) -> float:
    try:
        return float(str(val).replace(',', '.').strip())
    except (ValueError, TypeError):
        return default


def _int(val: Any, default: int = 0) -> int:
    try:
        return int(float(str(val).strip()))
    except (ValueError, TypeError):
        return default


def _str(val: Any, default: str = '') -> str:
    v = str(val).strip() if val is not None else ''
    return v if v else default


# ── Lectores por fuente ────────────────────────────────────────────────────────

def _load_ads_performance() -> dict[str, dict]:
    """Agrega métricas de ads por SKU sumando todas las filas (multi-fecha)."""
    rows = _read_csv('ads_performance.csv')
    agg: dict[str, dict] = {}
    for r in rows:
        sku = _str(r.get('sku'))
        if not sku:
            continue
        if sku not in agg:
            agg[sku] = {'impressions': 0, 'clicks': 0, 'spend': 0.0,
                        'conversions': 0, 'revenue': 0.0}
        agg[sku]['impressions']  += _int(r.get('impressions'))
        agg[sku]['clicks']       += _int(r.get('clicks'))
        agg[sku]['spend']        += _float(r.get('spend'))
        agg[sku]['conversions']  += _int(r.get('conversions'))
        agg[sku]['revenue']      += _float(r.get('revenue'))
    return agg


# ── Mercado Ads API — conector ───────────────────────────────────────────────────────────────────────────────

_ML_BASE = 'https://api.mercadolibre.com'
_ADS_LOG = '[meli_ads_connector]'


def _ads_headers(token: str) -> dict:
    """Devuelve headers estándar para Mercado Ads API."""
    return {
        'Authorization': f'Bearer {token}',
        'Content-Type':  'application/json',
    }


def _ads_get(path: str, token: str, params: dict | None = None,
             base: str = _ML_BASE, api_version: str | None = None) -> dict:
    """
    GET al endpoint dado. Devuelve dict con:
      ok     — bool
      status — int HTTP status code (0 si error de red)
      data   — dict | list | None
      error  — str | None
    """
    import requests
    url = f'{base}{path}'
    try:
        h = _ads_headers(token)
        if api_version:
            h['api-version'] = api_version
        r = requests.get(url, headers=h, params=params or {}, timeout=15)
        try:
            body = r.json()
        except Exception:
            body = None
        if not r.ok:
            logging.warning(f'{_ADS_LOG} GET {path} → {r.status_code}')
        return {'ok': r.ok, 'status': r.status_code, 'data': body, 'error': None}
    except requests.RequestException as e:
        logging.warning(f'{_ADS_LOG} Error de red GET {path}: {e}')
        return {'ok': False, 'status': 0, 'data': None, 'error': str(e)}


# ── Helpers internos (flujo real confirmado) ────────────────────────────────────────────────────────────

def _discover_campaign_ids(token: str, user_id: int) -> dict[int, list[str]]:
    """
    Escanea ítems activos y devuelve {campaign_id: [item_id, ...]}.
    Endpoint confirmado: GET /advertising/product_ads/items/{item_id}
    Permite saber qué ítems comparten cada campaña.
    """
    import time
    result: dict[int, list[str]] = {}

    # Product Ads v2: una sola consulta trae todos los anuncios con su campaña
    v2 = _anuncios_por_campania(token)
    if v2:
        return v2

    r = _ads_get(f'/users/{user_id}/items/search', token,
                 params={'status': 'active', 'limit': 100})
    if not r['ok']:
        logging.warning(f'{_ADS_LOG} _discover_campaign_ids items/search → {r["status"]}')
        return result

    data = r['data'] or {}
    item_ids = data if isinstance(data, list) else data.get('results', [])

    for item_id in item_ids:
        r2 = _ads_get(f'/advertising/product_ads/items/{item_id}', token)
        if r2['ok'] and r2['data']:
            camp_id = (r2['data'] or {}).get('campaign_id')
            if camp_id:
                result.setdefault(int(camp_id), []).append(str(item_id))
        time.sleep(0.05)

    return result


def _get_campaign_detail(token: str, campaign_id: int) -> dict:
    """
    Obtiene detalle de una campaña.
    Endpoint confirmado: GET /advertising/product_ads/campaigns/{campaign_id}
    """
    r = _ads_get(f'/advertising/product_ads/campaigns/{campaign_id}', token)
    if not r['ok']:
        logging.warning(f'{_ADS_LOG} campaign detail {campaign_id} → {r["status"]}')
        return {}
    data = r['data'] or {}
    return {
        'id':            data.get('id'),
        'name':          _str(data.get('name')),
        'status':        _str(data.get('status')),
        'budget':        _float(data.get('budget'), default=0.0),
        'strategy':      _str(data.get('strategy')),
        'acos_target':   _float(data.get('acos_target'), default=0.0),
        'advertiser_id': data.get('advertiser_id'),
    }


# ── Vista de campañas (nivel campaña, no nivel SKU) ───────────────────────────

# Product Ads v2. ML retiró /advertising/product_ads/campaigns (404 desde 2026):
# el listado y las métricas viven ahora bajo el advertiser, en /marketplace/…
# con el header api-version: 2. Una consulta trae todas las campañas con sus
# métricas y otra todos los anuncios (publicación → campaña).


def _mkt_paginado(path: str, token: str, params: dict) -> tuple[list, int]:
    """Todas las páginas de un /search de Product Ads v2. Devuelve (resultados, status)."""
    out, offset, status = [], 0, 0
    while True:
        r = _ads_get(path, token, params={**params, 'limit': 50, 'offset': offset}, api_version='2')
        status = r['status']
        if not r['ok']:
            break
        data = r['data'] or {}
        res = data.get('results') or []
        out.extend(res)
        offset += len(res)
        if not res or offset >= ((data.get('paging') or {}).get('total') or 0) or offset >= 2000:
            break
    return out, status


def _anuncios_por_campania(token: str) -> dict[int, list[str]]:
    """{campaign_id: [item_id, …]} desde Product Ads v2 ({} si no responde)."""
    r = _ads_get('/advertising/advertisers', token, params={'product_id': 'PADS'}, api_version='1')
    advs = ((r['data'] or {}).get('advertisers') or []) if r['ok'] else []
    if not advs:
        return {}
    a = advs[0]
    ads, _ = _mkt_paginado(f"/marketplace/advertising/{a.get('site_id') or 'MLA'}/advertisers/"
                           f"{a.get('advertiser_id')}/product_ads/ads/search", token, {})
    out: dict[int, list[str]] = {}
    for ad in ads:
        if ad.get('campaign_id') and ad.get('item_id'):
            out.setdefault(int(ad['campaign_id']), []).append(str(ad['item_id']))
    return out
