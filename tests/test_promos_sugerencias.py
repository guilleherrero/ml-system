"""Promociones: sugerencias (regla del 35 %, co-fondeo, combinada), aplicar y resultados."""
import os
import sys
from datetime import date, timedelta

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from modules import cambios_monitoreo as cm  # noqa: E402
from modules import precio_motor as pm  # noqa: E402
from modules import promos_sugerencias as ps  # noqa: E402

HOY = date(2026, 12, 7)
# Tarifa simple: 20 % comisión + 11 % impuestos, sin cargo fijo ni envío ni redondeo.
# Margen = 0,69 − costo / precio.
T = cm.Tarifa(comision=0.20, envio=0.0, impuestos=0.11,
              cargos=pm.Cargos(fijo_menos_15k=0, fijo_15k_25k=0, fijo_25k_umbral=0, redondeo=False, umbral_envio=1e12))


def ctx(**kw):
    base = {'item_id': 'MLA1', 'titulo': 'Faja', 'precio': 10000.0, 'costo': 2000.0, 'tarifa': T,
            'base_dia': 1.0, 'confianza': 'media', 'visitas_30d': 0, 'unidades_30d': 30,
            'conversion': None, 'conversion_cuenta': None, 'dias_stock': None, 'precios_comp': []}
    base.update(kw)
    return base


DEAL = {'id': 'P-1', 'type': 'DEAL', 'name': 'Hot Sale', 'start_date': '2026-12-10', 'finish_date': '2026-12-16'}


# ── regla del 35 % ───────────────────────────────────────────────────────────

def test_promo_que_deja_35_o_mas_se_sugiere():
    s = ps.evaluar(ctx(), DEAL, {'id': 'MLA1', 'original_price': 10000, 'max_discounted_price': 8000}, 2.5, HOY)
    assert s['cumple'] and s['deal'] == 8000
    assert s['margen_promo'] == pytest.approx(0.44)
    assert s['promo']['inicio'] == '2026-12-10' and s['proyeccion']['dias'] == 7
    assert s['motivos']


def test_promo_debajo_de_35_queda_en_gris_con_el_margen():
    s = ps.evaluar(ctx(), DEAL, {'id': 'MLA1', 'original_price': 10000, 'max_discounted_price': 5500}, 2.5, HOY)
    assert not s['cumple']
    assert s['gris'] == 'Margen quedaría en 33 %'
    assert 'proyeccion' not in s


def test_elige_el_precio_que_cumple_si_el_mas_bajo_no():
    # tope 6000 (35,7 %) cumple; el sugerido 5500 (32,6 %) no
    s = ps.evaluar(ctx(), DEAL, {'id': 'MLA1', 'original_price': 10000, 'max_discounted_price': 6000,
                                 'suggested_discounted_price': 5500}, 2.5, HOY)
    assert s['cumple'] and s['deal'] == 6000


def test_cofondeada_cuenta_solo_nuestra_parte_del_descuento():
    cand = {'id': 'MLA1', 'original_price': 10000, 'price': 5500, 'meli_percentage': 20, 'seller_percentage': 25}
    promo = {'id': 'C-1', 'type': 'MARKETPLACE_CAMPAIGN'}
    s = ps.evaluar(ctx(), promo, cand, 2.5, HOY)
    # el comprador paga 5500 pero a nosotros nos queda 7500 → 69 % − 26,7 % = 42,3 %
    assert s['cumple'] and s['precio_efectivo'] == 7500
    assert s['margen_promo'] == pytest.approx(0.69 - 2000 / 7500)
    assert 'ML pone 20' in s['motivos'][0]
    # sin aporte de ML el mismo precio no llega
    s2 = ps.evaluar(ctx(), promo, {**cand, 'meli_percentage': None, 'seller_percentage': None}, 2.5, HOY)
    assert not s2['cumple']


def test_sin_costo_no_se_sugiere():
    s = ps.evaluar(ctx(costo=None), DEAL, {'id': 'MLA1', 'original_price': 10000, 'max_discounted_price': 9000}, 2.5, HOY)
    assert not s['cumple'] and 'costo' in s['gris']


def test_cupon_no_se_evalua():
    assert ps.evaluar(ctx(), {'id': 'X', 'type': 'SELLER_COUPON_CAMPAIGN'}, {'price': 9000}, 2.5, HOY) is None


def test_descuento_propio_elige_el_que_mas_gana_sin_bajar_del_35():
    s = ps.descuento_propio(ctx(), 2.5, HOY)
    assert s['cumple'] and s['margen_promo'] >= 0.35 - 1e-9
    assert s['promo']['tipo'] == 'PRICE_DISCOUNT'
    assert s['promo']['fin'] == (HOY + timedelta(days=ps.DIAS_DESCUENTO_PROPIO - 1)).isoformat()


# ── combinada ────────────────────────────────────────────────────────────────

def test_combinada_sube_a_la_mitad_del_mercado_y_el_final_queda_arriba_del_actual():
    k = ps.combinada(ctx(), [11000, 13000, 15000], 2.5, HOY)
    assert k['lista_nueva'] == 13000 and k['lista_nueva'] < 15000
    assert k['deal'] >= 10000 * 1.01
    assert k['margen_promo'] >= 0.35
    assert k['margen_lista'] < k['margen_promo'] < k['margen_suba']
    assert k['competencia'] == {'min': 11000, 'mediana': 13000, 'max': 15000, 'n': 3}
    assert [p['paso'] for p in k['plan']] == [1, 2]
    assert k['plan'][1]['cuando'] == (HOY + timedelta(days=ps.DIAS_ESPERA_SUBA)).isoformat()


def test_combinada_no_si_ya_estamos_arriba_de_la_competencia():
    assert ps.combinada(ctx(precio=13500.0), [11000, 13000, 15000], 2.5, HOY) is None


def test_combinada_no_si_la_suba_es_chica_o_quedaria_la_mas_cara():
    assert ps.combinada(ctx(), [10500, 10600], 2.5, HOY) is None      # mediana 10550: suba < 8 %
    assert ps.combinada(ctx(), [], 2.5, HOY) is None


# ── proyección y aprendizaje ─────────────────────────────────────────────────

def test_proyeccion_tres_escenarios_y_equilibrio():
    p = ps.proyectar(1.0, 10, 0.10, 10000, 9000, 4900, 4000, elasticidad=2.5)
    assert p['sin']['ventas'] == 10 and p['esperado']['ventas'] == 12.5
    assert p['pesimista']['ventas'] < p['esperado']['ventas'] < p['optimista']['ventas']
    # para empatar 49 000 de ganancia a 4000 por unidad hacen falta 12,25 ventas
    assert p['equilibrio']['ventas'] == 12.2 or p['equilibrio']['ventas'] == 12.3
    assert p['ganancia_extra'] == 12.5 * 4000 - 49000


def test_elasticidad_aprende_de_las_promos_medidas():
    reg = {'promos': [{'id': 'a', 'item_id': 'MLA9', 'promo': {'tipo': 'DEAL'}},
                      {'id': 'b', 'item_id': 'MLA1', 'promo': {'tipo': 'LIGHTNING'}}]}
    mets = {'a': {'elasticidad_obs': 6.5}, 'b': {'elasticidad_obs': 0.5}}
    assert ps.elasticidad({'promos': []}, {}, 'DEAL') == ps.ELASTICIDAD_DEF
    e = ps.elasticidad(reg, mets, 'DEAL', 'MLA5')
    assert e == pytest.approx((6.5 + 2.5 * ps.PESO_DEF) / (1 + ps.PESO_DEF))
    # la del mismo producto cuenta (doble) aunque sea de otro tipo
    e2 = ps.elasticidad(reg, mets, 'DEAL', 'MLA1')
    assert e2 == pytest.approx((6.5 + 0.5 + 0.5 + 2.5 * ps.PESO_DEF) / (3 + ps.PESO_DEF))


def test_filtrar_por_tipo_resultado_y_ocultas():
    sugs = [{'id': '1', 'tipo': 'promo', 'promo': {'tipo': 'DEAL'}, 'titulo': 'Faja', 'item_id': 'MLA1',
             'cumple': True, 'resultado_proyectado': 'gana'},
            {'id': '2', 'tipo': 'combinada', 'promo': {'tipo': 'PRICE_DISCOUNT'}, 'titulo': 'Cinta', 'item_id': 'MLA2',
             'cumple': True, 'resultado_proyectado': 'pierde'},
            {'id': '3', 'tipo': 'promo', 'promo': {'tipo': 'DEAL'}, 'titulo': 'Faja b', 'item_id': 'MLA3', 'cumple': False}]
    assert [s['id'] for s in ps.filtrar(sugs, set(), tipo='COMBINADA')] == ['2']
    assert [s['id'] for s in ps.filtrar(sugs, set(), resultado='no_cumple')] == ['3']
    assert [s['id'] for s in ps.filtrar(sugs, {'1'}, q='faja')] == ['3']


# ── aplicar ──────────────────────────────────────────────────────────────────

@pytest.fixture
def store(monkeypatch):
    d = {}
    monkeypatch.setattr(ps, 'db_load', lambda p: d.get(p))
    monkeypatch.setattr(ps, 'db_save', lambda p, x: d.__setitem__(p, x))
    monkeypatch.setattr(ps.ini, 'hoy_ar', lambda: HOY)
    return d


def _con_snapshot(store, sugs):
    store[ps._ruta_snap('A')] = {'ts': 0, 'sugerencias': sugs, 'promos': []}


def test_aplicar_suma_a_ml_y_queda_en_resultados(store, monkeypatch):
    s = ps.evaluar(ctx(), DEAL, {'id': 'MLA1', 'original_price': 10000, 'max_discounted_price': 8000}, 2.5, HOY)
    _con_snapshot(store, [s])
    llamadas = []
    monkeypatch.setattr(ps, '_margen_ahora', lambda c, a, i, p: (0.44, {'price': 10000}))
    monkeypatch.setattr(ps.promo, 'sumar_item', lambda c, i, b: llamadas.append((i, b)))
    e = ps.aplicar(object(), 'A', s['id'], 'guille')
    assert llamadas == [('MLA1', {'promotion_id': 'P-1', 'promotion_type': 'DEAL', 'deal_price': 8000.0})]
    assert ps.registro('A')['promos'][0]['id'] == e['id'] and e['dia_ref'] == '2026-12-10'
    assert ps.buscar('A', s['id']) is None


def test_aplicar_rechaza_si_con_los_cargos_de_hoy_baja_del_35(store, monkeypatch):
    s = ps.evaluar(ctx(), DEAL, {'id': 'MLA1', 'original_price': 10000, 'max_discounted_price': 8000}, 2.5, HOY)
    _con_snapshot(store, [s])
    monkeypatch.setattr(ps, '_margen_ahora', lambda c, a, i, p: (0.30, {'price': 10000}))
    monkeypatch.setattr(ps.promo, 'sumar_item', lambda *a: pytest.fail('no debe llamar a ML'))
    with pytest.raises(ps.NoSePuede, match='30 %'):
        ps.aplicar(object(), 'A', s['id'], 'guille')
    assert ps.registro('A')['promos'] == []


def test_aplicar_sugerencia_gris_no_se_puede(store):
    s = ps.evaluar(ctx(), DEAL, {'id': 'MLA1', 'original_price': 10000, 'max_discounted_price': 5500}, 2.5, HOY)
    _con_snapshot(store, [s])
    with pytest.raises(ps.NoSePuede):
        ps.aplicar(object(), 'A', s['id'], 'guille')


def test_combinada_en_dos_pasos_es_un_solo_registro(store, monkeypatch):
    k = ps.combinada(ctx(), [11000, 13000, 15000], 2.5, HOY)
    _con_snapshot(store, [k])
    escrito, sumados = [], []
    monkeypatch.setattr(ps, '_margen_ahora', lambda c, a, i, p: (0.49, {'price': precio[0]}))
    monkeypatch.setattr(ps.cm, '_precio_familia', lambda c, i: ['MLA1', 'MLA1b'])
    monkeypatch.setattr(ps.cm, 'escribir', lambda c, t, ids, v: escrito.append((t, ids, v)))
    monkeypatch.setattr(ps.promo, 'sumar_item', lambda c, i, b: sumados.append((i, b['deal_price'])))
    precio = [10000]
    e = ps.aplicar_suba(object(), 'A', k['id'], 'guille')
    assert escrito == [('precio', ['MLA1', 'MLA1b'], 13000)]
    assert ps.estado(e, HOY) == 'esperando' and ps.recordatorios('A') == []
    # antes de los 7 días no deja
    precio[0] = 13000
    with pytest.raises(ps.NoSePuede, match='Todavía no'):
        ps.aplicar_promo_combinada(object(), 'A', e['id'], 'guille')
    dia7 = HOY + timedelta(days=ps.DIAS_ESPERA_SUBA)
    monkeypatch.setattr(ps.ini, 'hoy_ar', lambda: dia7)
    assert [x['id'] for x in ps.recordatorios('A')] == [e['id']]
    e2 = ps.aplicar_promo_combinada(object(), 'A', e['id'], 'guille')
    assert sumados == [('MLA1', k['deal']), ('MLA1b', k['deal'])]
    assert len(ps.registro('A')['promos']) == 1 and e2['promo_aplicada']
    assert ps.estado(e2, dia7) == 'activa' and ps.recordatorios('A') == []


def test_combinada_no_aplica_la_promo_si_el_precio_cambio(store, monkeypatch):
    k = ps.combinada(ctx(), [11000, 13000, 15000], 2.5, HOY)
    _con_snapshot(store, [k])
    monkeypatch.setattr(ps.cm, '_precio_familia', lambda c, i: ['MLA1'])
    monkeypatch.setattr(ps.cm, 'escribir', lambda *a: None)
    monkeypatch.setattr(ps, '_margen_ahora', lambda c, a, i, p: (0.49, {'price': 10000}))
    e = ps.aplicar_suba(object(), 'A', k['id'], 'guille')
    monkeypatch.setattr(ps.ini, 'hoy_ar', lambda: HOY + timedelta(days=10))
    monkeypatch.setattr(ps, '_margen_ahora', lambda c, a, i, p: (0.49, {'price': 12000}))
    with pytest.raises(ps.NoSePuede, match='ya no es'):
        ps.aplicar_promo_combinada(object(), 'A', e['id'], 'guille')


def test_descartar_y_posponer_ocultan(store):
    ps.descartar('A', 'x')
    hasta = ps.posponer('A', 'y')
    assert hasta == (HOY + timedelta(days=ps.DIAS_POSPONER)).isoformat()
    assert ps.ocultas(ps.registro('A'), HOY) == {'x', 'y'}
    assert ps.ocultas(ps.registro('A'), HOY + timedelta(days=ps.DIAS_POSPONER)) == {'x'}


# ── resultados ───────────────────────────────────────────────────────────────

def _entrada(inicio, fin, **kw):
    return {'id': 'e', 'tipo': 'promo', 'item_id': 'MLA1', 'inicio': inicio, 'fin': fin, 'dia_ref': inicio, **kw}


def test_estado_y_ventanas():
    e = _entrada('2026-12-01', '2026-12-10')
    assert ps.estado(e, date(2026, 11, 30)) == 'programada'
    assert ps.estado(e, HOY) == 'activa'
    assert ps.estado(e, date(2026, 12, 11)) == 'finalizada'
    w = ps.ventanas(e, HOY)
    assert w['antes'] == (date(2026, 11, 21), date(2026, 11, 30))
    assert w['durante'] == (date(2026, 12, 1), date(2026, 12, 6)) and w['despues'] is None
    w2 = ps.ventanas(e, date(2026, 12, 20))
    assert w2['despues'] == (date(2026, 12, 11), date(2026, 12, 19))


def test_combinada_sin_promo_mide_antes_desde_la_suba():
    e = _entrada('2026-12-08', '2026-12-14', tipo='combinada', dia_ref='2026-12-01', fecha_promo='2026-12-08')
    w = ps.ventanas(e, HOY)
    assert w['antes'][1] == date(2026, 11, 30) and w['durante'] is None


def test_veredicto():
    a = {'ganancia': 1000, 'ingresos': 5000, 'unidades': 2, '_dias': 10}
    assert ps.veredicto(a, None, 0, 'programada', 7)['estado'] == 'pronto'
    assert ps.veredicto(a, {'ganancia': 300, 'ingresos': 2000, 'unidades': 1, '_dias': 3}, 3, 'activa', 7)['estado'] == 'pronto'
    ok = ps.veredicto(a, {'ganancia': 1400, 'ingresos': 7000, 'unidades': 4, '_dias': 7}, 7, 'finalizada', 7)
    assert ok['estado'] == 'funciona' and '100 %' in ok['texto']
    mal = ps.veredicto(a, {'ganancia': 350, 'ingresos': 4000, 'unidades': 3, '_dias': 7}, 7, 'finalizada', 7)
    assert mal['estado'] == 'no_funciona'
