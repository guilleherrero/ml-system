"""
Lectura de Mercado Ads por publicación (Product Ads v2): campañas, anuncios
con sus métricas (impresiones, clics, gasto, ventas) y gasto de hoy.

Lo usan Publicaciones Nuevo (impresiones) y Promociones (efecto en la
publicidad). La pantalla "Meli Ads" con su analista se eliminó el 07/12/2026.
"""

from __future__ import annotations

from datetime import date, timedelta

from modules import meli_ads_engine as eng

METRICAS = ('clicks,prints,cost,acos,units_quantity,total_amount,'
            'direct_amount,indirect_amount,direct_units_quantity,indirect_units_quantity')


def _f(v) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def leer(token: str, dias: int = 30, atras: int = 0) -> dict:
    """Campañas y anuncios (con métricas) de Product Ads v2.

    atras: cuántos días antes de hoy termina el período (para comparar con el anterior).
    """
    # Los N días incluyen hoy, como Mercado Ads: "30 días" al 11/10 es del 12/9 al 11/10.
    # Antes se restaban N días enteros y se sumaba uno de más (gasto y clics de 31 días).
    hoy = date.today() - timedelta(days=atras)
    desde, hasta = (hoy - timedelta(days=dias - 1)).isoformat(), hoy.isoformat()
    r = eng._ads_get('/advertising/advertisers', token, params={'product_id': 'PADS'}, api_version='1')
    if r['status'] in (401, 403):
        return {'error': 'Tu cuenta no le dio permiso de Publicidad al sistema. Reconectala.'}
    advs = ((r['data'] or {}).get('advertisers') or []) if r['ok'] else []
    if not advs:
        return {'error': 'Esta cuenta no tiene Product Ads.' if r['ok']
                else f'Mercado Libre no respondió (HTTP {r["status"]}).'}
    a = advs[0]
    base = f"/marketplace/advertising/{a.get('site_id') or 'MLA'}/advertisers/{a.get('advertiser_id')}/product_ads"
    q = {'date_from': desde, 'date_to': hasta, 'metrics': METRICAS}
    camps, st = eng._mkt_paginado(f'{base}/campaigns/search', token, q)
    if st != 200 and not camps:
        return {'error': f'No se pudieron leer las campañas (HTTP {st}).'}
    ads, _ = eng._mkt_paginado(f'{base}/ads/search', token, q)
    hoy_c, _ = eng._mkt_paginado(f'{base}/campaigns/search', token,
                                 {'date_from': hasta, 'date_to': hasta, 'metrics': 'cost'})
    gasto_hoy = {c.get('id'): _f((c.get('metrics') or {}).get('cost')) for c in hoy_c}
    return {'campanias': camps, 'anuncios': ads, 'gasto_hoy': gasto_hoy,
            'desde': desde, 'hasta': hasta, 'advertiser_id': a.get('advertiser_id')}
