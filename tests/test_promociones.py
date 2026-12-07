"""Promociones: cuerpo de cada POST según el tipo, fechas de campañas propias,
paginación y margen.

Los bodies salen de la documentación oficial de /seller-promotions
(revisada el 2026-10-07): cada tipo pide campos distintos y ML responde 400
si sobra o falta uno.
"""

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.ml_client import MLApiError  # noqa: E402
from modules import promociones as pm  # noqa: E402
from modules import precio_motor as _motor  # noqa: E402

# Acá se prueba el precio de la promo; los impuestos por venta se prueban en
# test_precio_motor. Se fijan en 0 para que estos números no dependan de la config.
import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _sin_impuestos():
    _motor._IMP_CACHE.update(t=9e18, v=0.0)


class FakeClient:
    """Responde por path; registra lo que se mandó."""

    def __init__(self, gets=None, post_errors=None):
        self.gets = gets or {}
        self.post_errors = list(post_errors or [])
        self.posts, self.get_calls = [], []

        class _Acc:
            user_id = 123
        self.account = _Acc()

    def _get(self, path, params=None):
        self.get_calls.append((path, dict(params or {})))
        r = self.gets[path]
        return r(params) if callable(r) else r

    def _post(self, path, body):
        self.posts.append((path, body))
        if self.post_errors:
            raise self.post_errors.pop(0)
        return {'price': body.get('deal_price')}


# ── body_para_sumar ──────────────────────────────────────────────────────────

def test_deal_manda_precio_y_promo():
    assert pm.body_para_sumar('DEAL', 'P-MLA1', deal_price=900) == {
        'promotion_type': 'DEAL', 'promotion_id': 'P-MLA1', 'deal_price': 900.0}


def test_cofondeada_solo_acepta_sin_precio():
    b = pm.body_para_sumar('MARKETPLACE_CAMPAIGN', 'P-MLA2', deal_price=500)
    assert b == {'promotion_type': 'MARKETPLACE_CAMPAIGN', 'promotion_id': 'P-MLA2'}


def test_smart_lleva_offer_id_del_candidato():
    b = pm.body_para_sumar('SMART', 'P-MLA3', offer_id='CANDIDATE-MLA9-1')
    assert b['offer_id'] == 'CANDIDATE-MLA9-1' and 'deal_price' not in b


def test_relampago_exige_stock():
    with pytest.raises(ValueError):
        pm.body_para_sumar('LIGHTNING', 'LGH-1', deal_price=100)
    assert pm.body_para_sumar('LIGHTNING', 'LGH-1', deal_price=100, stock=3)['stock'] == 3
    # El horario que ML asigna al ítem tiene que volver en el POST
    b = pm.body_para_sumar('LIGHTNING', 'LGH-1', deal_price=100, stock=3,
                           start_date='2026-10-10T12:00:00', finish_date='2026-10-10T18:00:00')
    assert (b['start_date'], b['finish_date']) == ('2026-10-10T12:00:00', '2026-10-10T18:00:00')


def test_descuento_individual_sin_promo_id_y_con_fechas():
    b = pm.body_para_sumar('PRICE_DISCOUNT', 'X', deal_price=80, desde='2026-10-08', hasta='2026-10-14')
    assert 'promotion_id' not in b
    assert b['start_date'] == '2026-10-08T00:00:00' and b['finish_date'] == '2026-10-14T00:00:00'


def test_tipo_con_precio_sin_precio_falla_antes_de_llamar_a_ml():
    with pytest.raises(ValueError):
        pm.body_para_sumar('SELLER_CAMPAIGN', 'C-1', deal_price=0)


def test_cupon_no_soportado():
    with pytest.raises(ValueError):
        pm.body_para_sumar('SELLER_COUPON_CAMPAIGN', 'C-2')


# ── paginación y reintento ───────────────────────────────────────────────────

def test_items_pagina_con_search_after():
    paginas = {None: {'results': [{'id': 'A'}], 'search_after': 'x1'},
               'x1': {'results': [{'id': 'B'}], 'search_after': 'x2'},
               'x2': {'results': [{'id': 'C'}]}}
    c = FakeClient({'/seller-promotions/promotions/P1/items':
                    lambda p: paginas[p.get('search_after')]})
    assert [i['id'] for i in pm.items_de_promocion(c, 'P1', 'DEAL')] == ['A', 'B', 'C']


def test_sumar_reintenta_una_vez_si_ml_bloquea_el_item(monkeypatch):
    monkeypatch.setattr(pm.time, 'sleep', lambda s: None)
    c = FakeClient(post_errors=[MLApiError('locked', 423)])
    assert pm.sumar_item(c, 'MLA1', {'deal_price': 10})['price'] == 10
    assert len(c.posts) == 2


def test_sumar_no_reintenta_otros_errores():
    c = FakeClient(post_errors=[MLApiError('bad', 400)])
    with pytest.raises(MLApiError):
        pm.sumar_item(c, 'MLA1', {'deal_price': 10})
    assert len(c.posts) == 1


# ── margen ───────────────────────────────────────────────────────────────────

def test_error_legible_saca_el_mensaje_de_ml():
    e = MLApiError('POST /x failed: {"message":"Errors","cause":[{"error_message":"The discounted price is not credible."}]}', 400)
    assert pm.error_legible(e) == 'The discounted price is not credible.'


@pytest.mark.parametrize('malo', ['../../items/MLA1', 'MLA1/../x', 'MLA1?x=1', '', None])
def test_ids_con_path_injection_se_rechazan_antes_de_llamar_a_ml(malo):
    c = FakeClient()
    with pytest.raises(ValueError):
        pm.sumar_item(c, malo, {'deal_price': 1})
    with pytest.raises(ValueError):
        pm.items_de_promocion(c, malo, 'DEAL')
    assert c.posts == [] and c.get_calls == []


def test_completar_limites_toma_tope_y_sugerido_del_item():
    class C:
        def _get(self, path, params=None):
            return [{'type': 'DEAL', 'max_discounted_price': 1},
                    {'type': 'LIGHTNING', 'max_discounted_price': 67500,
                     'suggested_discounted_price': 63750, 'original_price': 75000}]
    crudos = [{'id': 'MLA1', 'status': 'candidate', 'price': 68480, 'original_price': 72000},
              {'id': 'MLA2', 'status': 'pending', 'price': 14250}]
    pm.completar_limites(C(), crudos, 'LIGHTNING')
    assert crudos[0]['max_discounted_price'] == 67500
    assert crudos[0]['original_price'] == 75000
    assert 'max_discounted_price' not in crudos[1]
    assert crudos[0]['suggested_discounted_price'] == 63750


def test_precio_meli_mas_bajo_que_la_promo():
    b = pm.body_para_sumar('DEAL', 'P-MLA1', deal_price=45600, top_deal_price=43200)
    assert b['top_deal_price'] == 43200
    with pytest.raises(ValueError):
        pm.body_para_sumar('DEAL', 'P-MLA1', deal_price=45600, top_deal_price=45600)
    # la relámpago no tiene precio Meli+: se ignora
    assert 'top_deal_price' not in pm.body_para_sumar('LIGHTNING', 'L', deal_price=10, stock=1, top_deal_price=9)
