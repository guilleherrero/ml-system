from datetime import date

import pytest

from core.ml_client import MLApiError
from modules import publicaciones_nuevo as pn

HOY = date(2026, 12, 3)


def fila(iid, **kw):
    base = {'item_id': iid, 'titulo': f'Producto {iid}', 'estado': 'active', 'catalogo': False,
            'ventas': 0, 'pedidos': 0, 'ingresos': 0.0, 'visitas': 0, 'preguntas': 0,
            'impresiones': None, 'clics': None, 'conversion': None}
    base.update(kw)
    return base


def test_periodo_cuenta_hoy_y_el_anterior_dura_lo_mismo():
    p = pn.periodo(30, HOY)
    assert p['desde'] == date(2026, 11, 4) and p['hasta'] == HOY
    assert p['hasta_ant'] == date(2026, 11, 3) and p['desde_ant'] == date(2026, 10, 5)
    assert (p['hasta'] - p['desde']).days == (p['hasta_ant'] - p['desde_ant']).days == 29


def test_armar_filas_usa_ventas_del_libro_y_calcula_conversion():
    inst = {'items': [{'item_id': 'MLA1', 'titulo': 'A', 'estado': 'active', 'catalogo': False},
                      {'item_id': 'MLA2', 'titulo': 'B', 'estado': 'paused', 'catalogo': True}],
            'visitas': {'MLA1': 200}, 'preguntas': {'MLA1': 3},
            'ads': {'MLA1': {'impresiones': 5000, 'clics': 50}}}
    ventas = pn.ventas_por_item([
        {'item_id': 'MLA1', 'cantidad': 2, 'monto': 20000.0, 'order_id': 1},
        {'item_id': 'MLA1', 'cantidad': 1, 'monto': 9500.0, 'order_id': 2},
    ])
    f1, f2 = pn.armar_filas(inst, ventas)
    assert f1['ventas'] == 3 and f1['pedidos'] == 2 and f1['ingresos'] == 29500.0
    assert f1['conversion'] == pytest.approx(1.0)
    assert f1['impresiones'] == 5000 and f1['preguntas'] == 3
    # sin dato de visitas: None, no cero; sin anuncio: impresiones None
    assert f2['visitas'] is None and f2['conversion'] is None and f2['impresiones'] is None


def test_ordenar_por_cada_criterio_y_sin_dato_al_final():
    filas = [fila('A', ventas=5, ingresos=100, visitas=50, conversion=2.0),
             fila('B', ventas=9, ingresos=50, visitas=900, conversion=0.5),
             fila('C', ventas=1, ingresos=900, visitas=None, conversion=None)]
    assert [f['item_id'] for f in pn.ordenar(filas, 'ventas')] == ['B', 'A', 'C']
    assert [f['item_id'] for f in pn.ordenar(filas, 'ingresos')] == ['C', 'A', 'B']
    assert [f['item_id'] for f in pn.ordenar(filas, 'visitas')] == ['B', 'A', 'C']
    assert [f['item_id'] for f in pn.ordenar(filas, 'conversion')] == ['A', 'B', 'C']


def test_filtrar_estado_tipo_y_busqueda():
    filas = [fila('MLA111', titulo='Faja reductora'), fila('MLA222', estado='paused', catalogo=True),
             fila('MLA333', catalogo=True)]
    assert [f['item_id'] for f in pn.filtrar(filas, 'activas')] == ['MLA111', 'MLA333']
    assert [f['item_id'] for f in pn.filtrar(filas, 'pausadas')] == ['MLA222']
    assert [f['item_id'] for f in pn.filtrar(filas, 'todas', 'catalogo')] == ['MLA222', 'MLA333']
    assert [f['item_id'] for f in pn.filtrar(filas, 'todas', 'tradicional')] == ['MLA111']
    assert [f['item_id'] for f in pn.filtrar(filas, 'todas', q='faja')] == ['MLA111']
    assert [f['item_id'] for f in pn.filtrar(filas, 'todas', q='mla-333')] == ['MLA333']


def test_embudo_porcentajes():
    filas = [fila('A', impresiones=10000, clics=150, visitas=800, pedidos=8, ventas=10),
             fila('B', visitas=200, pedidos=4, ventas=4)]
    e = pn.embudo(filas)
    assert e['impresiones'] == 10000 and e['clics'] == 150 and e['ctr'] == pytest.approx(1.5)
    assert e['visitas'] == 1000 and e['pedidos'] == 12 and e['unidades'] == 14
    assert e['conversion'] == pytest.approx(1.2)
    assert e['con_ads'] == 1


def test_embudo_sin_ads_no_inventa_impresiones():
    e = pn.embudo([fila('A', visitas=10)])
    assert e['impresiones'] is None and e['ctr'] is None


def test_oportunidad_muchas_visitas_pocas_ventas():
    filas = [fila(f'N{i}', visitas=60, pedidos=3) for i in range(6)]
    filas.append(fila('MUCHAS', visitas=2000, pedidos=1))
    for f in filas:
        f['conversion'] = f['pedidos'] / f['visitas'] * 100
    pn.marcar_oportunidades(filas)
    assert [f['item_id'] for f in filas if f['oportunidad']] == ['MUCHAS']


def test_detalle_ventas_con_ordenes_reales_y_comparacion():
    per = pn.periodo(7, HOY)
    ventas = [{'item_id': 'MLA1', 'fecha': '2026-12-01', 'cantidad': 2, 'monto': 18000.0, 'order_id': 1},
              {'item_id': 'MLA1', 'fecha': '2026-12-03', 'cantidad': 1, 'monto': 9900.0, 'order_id': 2},
              {'item_id': 'MLA9', 'fecha': '2026-12-03', 'cantidad': 5, 'monto': 1.0, 'order_id': 3}]
    ant = [{'item_id': 'MLA1', 'fecha': '2026-11-25', 'cantidad': 2, 'monto': 20000.0, 'order_id': 4}]
    d = pn.detalle_ventas('MLA1', ventas, ant, per)
    assert d['ingresos'] == 27900.0 and d['unidades'] == 3 and d['pedidos'] == 2
    assert d['cambio_ingresos'] == pytest.approx(39.5)
    assert d['precio_promedio'] == pytest.approx(9300.0)
    assert len(d['serie']) == 7 and d['serie'][-1] == {'fecha': '2026-12-03', 'unidades': 1, 'ingresos': 9900.0}


COMP = {'ok': True, 'total_vendedores': 3, 'ganador_id': 'MLA9', 'gano_yo': False, 'mi_precio': 12000,
        'vendedores': [{'item_id': 'MLA9', 'seller_id': 77, 'precio': 10500, 'logistica': 'fulfillment',
                        'envio_gratis': True, 'vendidos': 900},
                       {'item_id': 'MLA1', 'seller_id': 1, 'precio': 12000, 'logistica': 'cross_docking',
                        'envio_gratis': True, 'vendidos': 40}]}


def test_catalogo_perdiendo_dice_contra_quien_y_precio_para_ganar():
    ptw = {'status': 'competing', 'current_price': 12000, 'price_to_win': 10400,
           'winner': {'item_id': 'MLA9', 'price': 10500},
           'boosts': [{'id': 'free_shipping', 'status': 'boosted'},
                      {'id': 'fulfillment', 'status': 'opportunity'},
                      {'id': 'same_day_shipping', 'status': 'not_apply'}],
           'reason': ['non_trusted_seller']}
    e = pn.estado_catalogo(ptw, COMP, 'RIVAL_SA')
    assert e['color'] == 'rojo' and e['texto'] == 'Estás perdiendo'
    assert e['rival']['item_id'] == 'MLA9' and e['rival']['precio'] == 10500 and e['rival']['full']
    assert e['rival']['apodo'] == 'RIVAL_SA'
    assert e['precio_para_ganar'] == 10400 and e['hay_que_bajar'] == 1600
    assert e['motivos'] == [{'nombre': 'Envío gratis', 'tenes': True},
                            {'nombre': 'Mercado Envíos Full', 'tenes': False}]
    assert e['razones'] == ['Tu reputación todavía no alcanza para ganar']


def test_catalogo_ganando_y_compartiendo():
    g = pn.estado_catalogo({'status': 'winning', 'current_price': 10000, 'price_to_win': 10000}, COMP)
    assert g['color'] == 'verde' and g['rival'] is None and g['hay_que_bajar'] is None
    c = pn.estado_catalogo({'status': 'sharing_first_place', 'current_price': 10000, 'price_to_win': 9990,
                            'winner': {'item_id': 'MLA9', 'price': 10000}}, COMP)
    assert c['color'] == 'amarillo' and c['rival']['item_id'] == 'MLA9'


def test_catalogo_sin_price_to_win_usa_la_ficha():
    e = pn.estado_catalogo(None, COMP)
    assert e['color'] == 'rojo' and e['rival']['item_id'] == 'MLA9' and e['precio_para_ganar'] is None
    assert pn.estado_catalogo(None, {'ok': False})['color'] == 'gris'


class FakeClient:
    def __init__(self, respuestas):
        self.respuestas = respuestas
        self.llamadas = []

    def _get(self, path, params=None):
        self.llamadas.append((path, dict(params or {})))
        r = self.respuestas(path, params or {})
        if isinstance(r, Exception):
            raise r
        return r


def test_preguntas_corta_al_pasar_el_inicio_del_periodo():
    paginas = {0: [{'item_id': 'A', 'date_created': '2026-12-02T10:00:00-04:00'}] * 50,
               50: [{'item_id': 'B', 'date_created': '2026-11-20T10:00:00-04:00'},
                    {'item_id': 'B', 'date_created': '2026-10-01T10:00:00-04:00'}] + [{}] * 48}
    c = FakeClient(lambda p, q: {'questions': paginas.get(q['offset'], [])})
    cuenta, completo = pn.preguntas_por_item(c, 1, date(2026, 11, 4))
    assert cuenta == {'A': 50, 'B': 1} and completo
    assert len(c.llamadas) == 2


def test_visitas_lote_que_falla_queda_sin_dato():
    ids = [f'MLA{i}' for i in range(60)]

    def resp(path, q):
        lote = q['ids'].split(',')
        if 'MLA0' in lote:
            return [{'item_id': i, 'total_visits': 5} for i in lote[:3]]
        return MLApiError('x', 500)
    v = pn.visitas_items(FakeClient(resp), ids, HOY, HOY)
    assert v['MLA0'] == 5 and v['MLA10'] == 0          # el lote bueno: los que no vinieron, 0
    assert 'MLA55' not in v                            # el lote que falló: sin dato


def test_instantanea_usa_cache_y_actualizar_fuerza(monkeypatch):
    guardado = {}
    monkeypatch.setattr('core.db_storage.db_load', lambda p: guardado.get(p))
    monkeypatch.setattr('core.db_storage.db_save', lambda p, d: guardado.__setitem__(p, d))
    lecturas = []

    def leer(client, alias, dias):
        lecturas.append(1)
        return {'alias': alias, 'dias': dias, 'actualizado': pn.datetime.now(pn.ini.AR).isoformat(), 'items': []}
    monkeypatch.setattr(pn, 'leer_de_ml', leer)
    pn._mem.clear()
    pn.instantanea(lambda: None, 'X', 30)
    pn.instantanea(lambda: None, 'X', 30)
    assert len(lecturas) == 1
    pn._mem.clear()                                     # reinicio del servidor: sale de db_storage
    pn.instantanea(lambda: None, 'X', 30)
    assert len(lecturas) == 1
    pn.instantanea(lambda: None, 'X', 30, forzar=True)
    assert len(lecturas) == 2


def test_si_scan_esta_prohibido_usa_paginacion_comun():
    def resp(path, q):
        if q.get('search_type') == 'scan':
            return MLApiError('GET x failed: {"message":"forbidden"}', 403)
        if q['status'] == 'active':
            return {'results': ['MLA1', 'MLA2'][q['offset']:q['offset'] + 50], 'paging': {'total': 2}}
        return {'results': [], 'paging': {'total': 0}}
    assert pn.ids_publicaciones(FakeClient(resp), 1) == ['MLA1', 'MLA2']


def test_error_dice_que_consulta_fallo():
    from web.publicaciones_nuevo_routes import _error
    m = _error(MLApiError('GET /users/1/items/search failed: {"message":"invalid access token"}', 403))
    assert 'HTTP 403' in m and '/users/1/items/search' in m and 'invalid access token' in m


def test_error_403_nombra_la_cuenta_ajena(monkeypatch):
    import web.publicaciones_nuevo_routes as r

    class C:
        def get_me(self):
            return {'id': 363281910, 'nickname': 'NEOBUYBOX'}
    monkeypatch.setattr(r, '_client', lambda a: C())
    e = MLApiError('GET /users/55993545/items/search failed: {"message":"At least one policy returned UNAUTHORIZED."}', 403)
    m = r._error(e, 'Novara')
    assert 'NEOBUYBOX' in m and 'reconectá Novara' in m
    # si el token es del mismo usuario, queda el mensaje técnico
    monkeypatch.setattr(r, '_client', lambda a: type('X', (), {'get_me': lambda s: {'id': 55993545}})())
    assert 'Reconectala' in r._error(e, 'Novara')
