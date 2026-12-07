"""Lectura de Mercado Ads: el período pedido coincide con el de Mercado Ads."""
from modules import ads_analista as aa


def test_periodo_igual_que_mercado_ads(monkeypatch):
    from datetime import date
    pedidos = []
    monkeypatch.setattr(aa.eng, '_ads_get', lambda *a, **k: {'ok': True, 'status': 200,
                        'data': {'advertisers': [{'advertiser_id': 1, 'site_id': 'MLA'}]}})
    monkeypatch.setattr(aa.eng, '_mkt_paginado', lambda path, token, q: (pedidos.append(q) or ([], 200)))

    class Hoy(date):
        @classmethod
        def today(cls):
            return date(2026, 10, 11)
    monkeypatch.setattr(aa, 'date', Hoy)
    aa.leer('t', dias=30)
    assert (pedidos[0]['date_from'], pedidos[0]['date_to']) == ('2026-09-12', '2026-10-11')
    pedidos.clear()
    aa.leer('t', dias=7, atras=7)          # período anterior para comparar
    assert (pedidos[0]['date_from'], pedidos[0]['date_to']) == ('2026-09-28', '2026-10-04')
