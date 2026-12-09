"""Logística Full: ritmo de ventas, proyección de stock, reposición, rendimiento."""
from datetime import date, timedelta

import pytest

from modules import logistica_full as lf

HOY = date(2026, 12, 9)
CFG = {**lf.DEFAULTS, 'global_lead_days': 7, 'seguridad_dias': 5, 'cobertura_dias': 30, 'exceso_dias': 60}


@pytest.fixture
def store(monkeypatch):
    d = {}
    monkeypatch.setattr(lf, 'db_load', lambda p: d.get(p))
    monkeypatch.setattr(lf, 'db_save', lambda p, x: d.__setitem__(p, x))
    return d


def parejo(por_dia, dias=30):
    return {HOY - timedelta(days=k): por_dia for k in range(1, dias + 1)}


def test_ritmo_parejo_y_reciente_pesa_mas():
    r = lf.ritmo(parejo(2), HOY)
    assert r['diario'] == 2 and r['bajo'] == 2 and r['alto'] == 2 and r['unidades_30'] == 60
    recientes = {HOY - timedelta(days=k): 4 for k in range(1, 8)}       # vendió solo la última semana
    viejas = {HOY - timedelta(days=k): 4 for k in range(24, 31)}        # vendió solo hace un mes
    assert lf.ritmo(recientes, HOY)['diario'] > lf.ritmo(viejas, HOY)['diario']
    assert lf.ritmo(recientes, HOY)['bajo'] < lf.ritmo(recientes, HOY)['alto']


def test_ritmo_descuenta_dias_sin_stock():
    r = lf.ritmo(parejo(1), HOY, sin_stock_4s=7)
    assert r['diario'] == pytest.approx(28 / 21, abs=0.01) and r['sin_stock_corregido'] == 7


def test_reponer_ya_con_fecha_y_cantidad():
    r = lf.ritmo(parejo(2), HOY)
    p = lf.proyeccion(20, 0, r, HOY, 7, CFG)          # 10 días de stock, reponer tarda 7 + 5
    assert p['dias'] == 10 and p['quiebre'] == '2026-12-19'
    assert p['estado'] == 'reponer_ya' and p['fecha_envio'] == '2026-12-07'
    assert p['cantidad'] == 2 * (0 + 7 + 30) - 20       # llega en 7 días y cubre 30
    assert p['alerta'].startswith('🔴 Enviá stock ya')


def test_reponer_pronto_y_ok():
    r = lf.ritmo(parejo(1), HOY)
    pronto = lf.proyeccion(25, 0, r, HOY, 7, CFG)      # se agota el 03/01, enviar antes del 22/12
    assert pronto['estado'] == 'reponer_pronto' and pronto['fecha_envio'] == '2026-12-22'
    assert pronto['alerta'] == '🔴 Enviá stock antes del 22/12 o te quedás sin stock el 03/01.'
    assert pronto['cantidad'] == 13 + 7 + 30 - 25
    ok = lf.proyeccion(45, 0, r, HOY, 7, CFG)
    assert ok['estado'] == 'ok' and ok['alerta'] is None


def test_en_camino_posterga_el_quiebre():
    r = lf.ritmo(parejo(1), HOY)
    sin = lf.proyeccion(10, 0, r, HOY, 7, CFG)
    con = lf.proyeccion(10, 40, r, HOY, 7, CFG)
    assert sin['estado'] == 'reponer_ya' and con['estado'] == 'ok' and con['dias'] == 10


def test_exceso_y_sin_ventas():
    r = lf.ritmo(parejo(1), HOY)
    p = lf.proyeccion(100, 0, r, HOY, 7, CFG)
    assert p['estado'] == 'exceso' and p['exceso_unidades'] == 40 and p['cantidad'] == 0
    quieto = lf.proyeccion(15, 0, lf.ritmo({}, HOY), HOY, 7, CFG)
    assert quieto['estado'] == 'exceso' and 'No vendió en 30 días' in quieto['alerta']
    assert lf.proyeccion(0, 0, lf.ritmo({}, HOY), HOY, 7, CFG)['estado'] == 'sin_ventas'


def test_rango_de_quiebre():
    diarias = {HOY - timedelta(days=k): (4 if k <= 7 else 1) for k in range(1, 31)}   # vende más últimamente
    p = lf.proyeccion(40, 0, lf.ritmo(diarias, HOY), HOY, 7, CFG)
    assert p['quiebre_desde'] < p['quiebre_hasta']


def test_serie_de_stock_llega_a_cero():
    s = lf.serie_stock(5, 2, HOY)
    assert [x['stock'] for x in s] == [5, 3, 1, 0]


def test_rendimiento_y_por_que():
    medias = {'conversion': 2.0, 'ctr': 1.0}
    bien = {'conversion': 4.2, 'visitas': 500, 'ventas': 21, 'disponible': 30, 'impresiones': None, 'ctr': None}
    assert lf.rendimiento(bien, medias)['color'] == 'verde'
    t = lf.por_que(bien, medias)
    assert 'Convierte 4,2 % de las visitas (más que el promedio de tus publicaciones, 2,0 %)' in t['texto'] and not t['corte']
    mal = {'conversion': 0.5, 'visitas': 400, 'ventas': 2, 'disponible': 30, 'impresiones': None, 'ctr': None}
    assert lf.rendimiento(mal, medias)['color'] == 'rojo'
    assert lf.por_que(mal, medias)['corte'] == 'ventas'
    sin_clics = {**mal, 'conversion': 2.5, 'impresiones': 20000, 'ctr': 0.2}
    assert lf.por_que(sin_clics, medias)['corte'] == 'clics'
    parado = {'conversion': None, 'visitas': 3, 'ventas': 0, 'disponible': 12, 'impresiones': None, 'ctr': None}
    assert lf.rendimiento(parado, medias)['color'] == 'rojo'
    assert lf.por_que(parado, medias)['corte'] == 'visitas'


def fila_pub(iid, ventas=0, full=True, **kw):
    return {'item_id': iid, 'titulo': f'Producto {iid}', 'imagen': 'http://f/x.jpg', 'permalink': '', 'precio': 10000,
            'estado': 'active', 'catalogo': False, 'stock': 10, 'full': full, 'ventas': ventas, 'pedidos': ventas,
            'ingresos': ventas * 10000, 'visitas': 200, 'impresiones': None, 'clics': None,
            'conversion': ventas / 200 * 100, 'envio_gratis': True, **kw}


def ventas_de(iid, por_dia):
    return [{'fecha': (HOY - timedelta(days=k)).isoformat(), 'item_id': iid, 'cantidad': por_dia, 'monto': 1}
            for k in range(1, 31)]


def test_armar_resumen_y_stock_de_ml(store):
    store[lf.PEDIDOS_PATH.format('Novara')] = {'pedidos': [
        {'estado': 'enviado_full', 'items': [{'item_id': 'MLA2', 'unidades': 5}]},
        {'estado': 'pendiente', 'items': [{'item_id': 'MLA1', 'unidades': 99}]}]}
    inst = {'inventario': {
                'MLA1': {'inv_id': 'INV1', 'disponible': 20, 'no_disponible': 3, 'detalle': {'damaged': 2, 'internal_process': 1}, 'total': 23, 'publicada': 20},
                'MLA2': {'inv_id': 'INV2', 'disponible': 100, 'no_disponible': 0, 'detalle': {}, 'total': 100, 'publicada': 110},
                'MLA9': {'inv_id': 'INV9', 'disponible': 0, 'no_disponible': 0, 'detalle': {}, 'total': 0, 'publicada': 0}},
            'ml': {'INV1': {'total_stock': 33, 'urgencia': 'THIS_WEEK', 'tipo': 'REPLENISH', 'sugerida': 50, 'plazo': 'THIS_WEEK',
                            'historial': [{'unidades': 14, 'sin_stock': 0}] * 6, 'estrella': True}}}
    filas_pub = [fila_pub('MLA1', 60), fila_pub('MLA2', 30), fila_pub('MLA9', 0, full=False),   # MLA9: Full sin stock (ML cambia el logistic_type)
                 fila_pub('MLA5', 40, full=False)]
    ventas = ventas_de('MLA1', 2) + ventas_de('MLA2', 1)
    margenes = {'MLA1': {'ganancia': 240000, 'margen': 40.0, 'sin_costo': False}}
    res = lf.armar(filas_pub, inst, ventas, margenes, {'MLA1': {'costo': 3000}}, 'Novara', HOY, CFG, costo_unit_full=500)
    por = {f['item_id']: f for f in res['filas']}
    assert set(por) == {'MLA1', 'MLA2', 'MLA9'}                     # MLA5 no está en Full
    assert por['MLA1']['en_camino'] == 10                           # stock total de ML 33 − 23 en el depósito
    assert por['MLA2']['en_camino'] == 5                            # pedido propio "enviado a Full"
    assert por['MLA1']['no_disponible_detalle'] == {'dañado': 2, 'en revisión de calidad': 1}
    assert por['MLA2']['deposito_propio'] == 10
    assert por['MLA1']['ml']['sugerida'] == 50
    assert por['MLA1']['margen_full'] == round((240000 - 500 * 60) / 600000 * 100, 1)
    assert por['MLA2']['stock']['estado'] == 'exceso'
    r = res['resumen']
    assert r['publicaciones'] == 3 and r['unidades'] == 123 and r['valor_costo'] == 23 * 3000
    assert r['exceso'] == 1 and r['proximo_envio'] == por['MLA1']['stock']['fecha_envio']


def test_ordenar_y_filtrar():
    filas = [{'item_id': 'MLA1', 'titulo': 'Faja', 'ventas': 5, 'conversion': 1, 'ingresos': 9,
              'stock': {'dias': 40, 'estado': 'ok'}, 'rendimiento': {'color': 'verde'}},
             {'item_id': 'MLA2', 'titulo': 'Short', 'ventas': 9, 'conversion': 3, 'ingresos': 1,
              'stock': {'dias': 4, 'estado': 'reponer_ya'}, 'rendimiento': {'color': 'rojo'}}]
    assert [f['item_id'] for f in lf.ordenar_filtrar(filas, 'dias')] == ['MLA2', 'MLA1']
    assert [f['item_id'] for f in lf.ordenar_filtrar(filas, 'ingresos')] == ['MLA1', 'MLA2']
    assert [f['item_id'] for f in lf.ordenar_filtrar(filas, rend='verde')] == ['MLA1']
    assert [f['item_id'] for f in lf.ordenar_filtrar(filas, stock='reponer_ya')] == ['MLA2']
    assert [f['item_id'] for f in lf.ordenar_filtrar(filas, q='mla-1')] == ['MLA1']


def test_candidatas_solo_fuera_de_full_y_que_venden():
    filas = [fila_pub('MLA1', 30), fila_pub('MLA5', 40, full=False, envio_gratis=False),
             fila_pub('MLA6', 3, full=False), fila_pub('MLA7', 50, full=False, estado='paused')]
    c = lf.candidatas(filas, {'MLA5': {'margen': 42.0, 'sin_costo': False}}, {'MLA1'})
    assert [x['item_id'] for x in c] == ['MLA5']
    assert any('sin envío gratis' in r for r in c[0]['razones']) and any('42,0 %' in r for r in c[0]['razones'])


def test_config_valida(store):
    c = lf.guardar_config({'global_lead_days': 10, 'items': {'MLA1': {'lead_days': 15}}})
    assert c['global_lead_days'] == 10 and lf.lead_de(c, 'MLA1') == 15 and lf.lead_de(c, 'MLA2') == 10
    with pytest.raises(ValueError):
        lf.guardar_config({'exceso_dias': 20})
    c = lf.guardar_config({'items': {'MLA1': {'lead_days': ''}}})
    assert lf.lead_de(c, 'MLA1') == 10


def test_estacionalidad_avisa_fechas_cercanas():
    assert 'Navidad' in (lf.estacionalidad(date(2026, 12, 9), 30) or '')
    assert lf.estacionalidad(date(2026, 12, 9), 1) is None
