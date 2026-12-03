from datetime import date, timedelta

import pytest

from modules import cambios_monitoreo as cm
from modules import precio_motor as pm

IMP = 0.11


def tarifa(comision=0.15, envio=6000.0):
    return cm.Tarifa(comision=comision, envio=envio, impuestos=IMP, cargos=pm.Cargos())


def item(iid='MLA1', precio=20000, **kw):
    base = {'id': iid, 'price': precio, 'title': 'Faja reductora modeladora', 'shipping': {'free_shipping': True},
            'listing_type_id': 'gold_special', 'pictures': [{'max_size': '1200x1200'}] * 8, 'attributes': [],
            'permalink': 'https://ml/x'}
    base.update(kw)
    return base


# ── Margen ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize('costo', [1000, 4000, 8000, 15000, 25000, 60000])
@pytest.mark.parametrize('comision', [0.13, 0.20, 0.30])
def test_precio_minimo_cumple_35_y_es_el_mas_bajo_terminado_en_999(costo, comision):
    t = tarifa(comision)
    p = cm.precio_minimo(costo, t)
    assert p is not None
    assert cm.margen(p, costo, t) >= 0.35
    assert str(int(p)).endswith('99')
    assert cm.margen(pm.redondear_abajo(p - 1, t.cargos), costo, t) < 0.35 or p - 1 < 1000


def test_margen_resta_comision_impuestos_cargo_fijo_y_envio():
    t = tarifa(0.15, 6000)
    # 20.000: cargo fijo 2.740 (tramo 15-24k), sin envío (lo paga el comprador)
    assert cm.ganancia(20000, 5000, t) == pytest.approx(20000 * (1 - .15 - IMP) - 2740 - 5000)
    # 40.000: sin cargo fijo, con envío
    assert cm.ganancia(40000, 5000, t) == pytest.approx(40000 * (1 - .15 - IMP) - 6000 - 5000)


def test_precio_minimo_none_si_comision_e_impuestos_se_comen_todo():
    assert cm.precio_minimo(1000, tarifa(0.60)) is None
    assert cm.precio_minimo(None, tarifa()) is None


# ── Precio ──────────────────────────────────────────────────────────────

def todas_cumplen(sugs, costo, t):
    for s in sugs:
        if s.get('aplicable'):
            assert cm.margen(s['valor_sugerido'], costo, t) >= 0.35 - 1e-9


def test_margen_bajo_sugiere_subir_al_minimo_aunque_la_competencia_este_mas_barata():
    t = tarifa()
    s, = cm.sugerir_precio(item(precio=15000), 8000, t, {'precios': [12000, 13000]})
    pmin = cm.precio_minimo(8000, t)
    assert s['valor_sugerido'] == pmin and s['prioridad'] == 'alta'
    assert 'no conviene competir por precio' in s['porque']
    assert s['margen_texto'].startswith('margen pasa de')
    todas_cumplen([s], 8000, t)


def test_catalogo_perdiendo_baja_al_precio_para_ganar_si_respeta_el_margen():
    t = tarifa()
    s, = cm.sugerir_precio(item(precio=40000), 5000, t,
                           {'catalogo': True, 'ganando': False, 'precio_para_ganar': 35500, 'precios': [35600]})
    assert s['valor_sugerido'] <= 35500 and s['valor_sugerido'] >= cm.precio_minimo(5000, t)
    todas_cumplen([s], 5000, t)


def test_catalogo_si_el_precio_para_ganar_rompe_el_margen_no_sugiere_bajar():
    t = tarifa()
    s, = cm.sugerir_precio(item(precio=30000), 8000, t,
                           {'catalogo': True, 'ganando': False, 'precio_para_ganar': 18000, 'precios': [18000]})
    assert not s['aplicable']
    assert 'No conviene competir por precio aquí' in s['porque']
    assert 'Full' in s['sugerido'] or 'cuotas' in s['sugerido']


def test_mas_barato_que_todos_sugiere_subir_sin_pasar_al_competidor():
    t = tarifa()
    s, = cm.sugerir_precio(item(precio=45000), 5000, t, {'precios': [48000, 50000, 52000]})
    assert 45000 * 1.03 <= s['valor_sugerido'] < 48000
    assert 'entre $48.000 y $52.000' in s['porque']
    todas_cumplen([s], 5000, t)


def test_el_mas_caro_baja_al_medio_pero_nunca_debajo_del_minimo():
    t = tarifa()
    s, = cm.sugerir_precio(item(precio=60000), 5000, t, {'precios': [40000, 42000, 44000]})
    assert s['valor_sugerido'] <= 42000 and s['valor_sugerido'] >= cm.precio_minimo(5000, t)
    # si el del medio rompe el margen: no competir
    s2, = cm.sugerir_precio(item(precio=60000), 14000, t, {'precios': [30000, 31000, 32000]})
    assert not s2['aplicable'] and 'No conviene' in s2['porque']


def test_sin_costo_pide_cargarlo_y_sin_competencia_no_inventa():
    s, = cm.sugerir_precio(item(), None, tarifa(), None)
    assert not s['aplicable'] and s['enlace'] == '/costos/wizard'
    assert cm.sugerir_precio(item(precio=40000), 5000, tarifa(), None) == []


def test_ninguna_sugerencia_de_precio_rompe_el_35_en_un_barrido():
    t = tarifa()
    for costo in range(2000, 40000, 3000):
        for precio in range(5000, 90000, 7000):
            for comp in (None, {'precios': [precio * f for f in (.6, .9, 1.2)]},
                         {'catalogo': True, 'ganando': False, 'precio_para_ganar': precio * .8, 'precios': []}):
                todas_cumplen(cm.sugerir_precio(item(precio=precio), costo, t, comp), costo, t)


# ── Título ──────────────────────────────────────────────────────────────

def test_quitar_relleno_respeta_tildes_y_mayusculas():
    limpio, rel = cm.quitar_relleno('Faja Reductora Térmica OFERTA Envío Gratis')
    assert limpio == 'Faja Reductora Térmica'
    assert set(rel) == {'oferta', 'envio gratis'}


def test_titulo_agrega_palabras_que_buscan_y_no_pasa_60():
    s, = cm.sugerir_titulo(item(title='Faja Reductora Oferta'),
                           ['faja reductora postparto', 'faja reductora abdomen', 'faja colombiana'])
    assert len(s['valor_sugerido']) <= 60
    assert 'postparto' in s['valor_sugerido'].lower() and 'oferta' not in s['valor_sugerido'].lower()
    assert '«faja reductora postparto»' in s['porque'] and 'relleno' in s['porque']


def test_titulo_no_sugiere_marcas_ajenas_ni_toca_catalogo():
    assert cm.sugerir_titulo(item(title='Faja Reductora'), ['faja reductora nike'], {'nike'}) == []
    assert cm.sugerir_titulo(item(catalog_listing=True, title='Faja oferta'), ['faja x']) == []


# ── Descripción, fotos, atributos, envío ────────────────────────────────

def test_descripcion_suma_respuestas_a_lo_que_preguntan_seguido():
    preguntas = [{'texto': '¿Qué medidas tiene?', 'respuesta': 'Mide 30 x 20 cm.', 'fecha': '2026-11-02'},
                 {'texto': 'Hola, medidas?', 'respuesta': 'Hola! 30 x 20 cm.', 'fecha': '2026-11-20'},
                 {'texto': 'Tiene garantía?', 'respuesta': 'Sí, 6 meses.', 'fecha': '2026-11-21'}]
    desc = 'Faja de neoprene. ' * 30
    s, = cm.sugerir_descripcion(item(), desc, preguntas)
    assert 'Medidas (2 preguntas)' in s['porque'] and 'Garantía' not in s['porque']
    assert s['valor_sugerido'].startswith(desc.strip()) and 'Hola! 30 x 20 cm.' in s['valor_sugerido']
    assert s['aplicable']


def test_descripcion_corta_sin_preguntas_no_se_aplica_sola():
    s, = cm.sugerir_descripcion(item(), 'Faja.', [])
    assert not s['aplicable'] and s['prioridad'] == 'media'
    assert cm.sugerir_descripcion(item(), None, []) == []   # no se pudo leer: no se inventa


def test_fotos_pocas_y_chicas():
    s, = cm.sugerir_fotos(item(pictures=[{'max_size': '500x500'}, {'max_size': '1200x1200'}]))
    assert s['prioridad'] == 'alta' and '2 fotos' in s['actual'] and '1 foto de menos' in s['porque']
    assert cm.sugerir_fotos(item()) == []


def test_atributos_importantes_que_faltan():
    cat = [{'id': 'BRAND', 'name': 'Marca', 'tags': {'required': True}},
           {'id': 'MATERIAL', 'name': 'Material', 'relevance': 1, 'tags': {}},
           {'id': 'COLOR', 'name': 'Color', 'relevance': 1, 'tags': {}},
           {'id': 'OCULTO', 'name': 'x', 'tags': {'hidden': True, 'required': True}},
           {'id': 'OTRO', 'name': 'Otro', 'relevance': 2, 'tags': {}}]
    imp = cm.atributos_importantes(cat)
    assert [a['id'] for a in imp] == ['BRAND', 'MATERIAL', 'COLOR']
    it = item(attributes=[{'id': 'BRAND', 'value_name': 'Biobella'}, {'id': 'COLOR', 'value_id': '-1'}])
    s, = cm.sugerir_atributos(it, imp)
    assert s['sugerido'] == 'Completar: Material' and s['prioridad'] == 'media'


def test_envio_full_si_vende_seguido():
    tipos = [s['sugerido'] for s in cm.sugerir_envio(item(precio=20000, shipping={'free_shipping': False}), 12, 33000)]
    assert tipos == ['Pasar a Full', 'Ofrecer envío gratis']
    assert cm.sugerir_envio(item(shipping={'logistic_type': 'fulfillment', 'free_shipping': True}), 50, 33000) == []


def test_orden_con_sugerencias_primero_y_filtros():
    a = {'item_id': 'A', 'titulo': 'Faja', 'sugerencias': []}
    b = {'item_id': 'B', 'titulo': 'Corset', 'sugerencias': [
        {'id': '1', 'tipo': 'fotos', 'prioridad': 'baja'}, {'id': '2', 'tipo': 'precio', 'prioridad': 'alta'}]}
    out = cm.filtrar_items([a, b], set())
    assert [i['item_id'] for i in out] == ['B', 'A'] and out[0]['sugerencias'][0]['id'] == '2'
    assert [i['item_id'] for i in cm.filtrar_items([a, b], {'2'}, tipo='precio')] == []
    assert [i['item_id'] for i in cm.filtrar_items([a, b], set(), q='faja')] == ['A']


# ── Monitoreo ───────────────────────────────────────────────────────────

def test_ventanas_iguales_sin_el_dia_del_cambio_ni_hoy():
    w = cm.ventanas(date(2026, 11, 20), date(2026, 12, 3))
    assert w['n'] == 12 and w['antes'] == (date(2026, 11, 8), date(2026, 11, 19))
    assert w['despues'] == (date(2026, 11, 21), date(2026, 12, 2))
    assert cm.ventanas(date(2026, 12, 3), date(2026, 12, 3))['n'] == 0


def test_resultado_pronto_funciona_empeora_y_pocas_ventas():
    a = {'pedidos': 10, 'ingresos': 100000, 'ganancia': 30000}
    assert cm.resultado(a, a, 3)['estado'] == 'pronto'
    assert cm.resultado(a, {'pedidos': 12, 'ingresos': 90000, 'ganancia': 36000}, 8)['estado'] == 'funciona'
    assert cm.resultado(a, {'pedidos': 7, 'ingresos': 70000, 'ganancia': 20000}, 8)['estado'] == 'empeora'
    assert cm.resultado(a, {'pedidos': 10, 'ingresos': 102000, 'ganancia': 30500}, 8)['estado'] == 'neutro'
    poco = {'pedidos': 1, 'ingresos': 1000, 'ganancia': None}
    assert cm.resultado(poco, poco, 9)['estado'] == 'neutro'


def test_serie_y_totales_con_conversion_y_margen():
    ventas = [{'fecha': '2026-11-21', 'item_id': 'MLA1', 'cantidad': 2, 'monto': 20000, 'order_id': 1},
              {'fecha': '2026-11-22', 'item_id': 'MLA1', 'cantidad': 1, 'monto': 10000, 'order_id': 2}]
    marg = {('2026-11-21', 'MLA1'): 0.4, ('2026-11-22', 'MLA1'): 0.3}
    serie = cm.serie_diaria(ventas, {'2026-11-21': 100, '2026-11-22': 100}, marg)
    t = cm.totales(serie, date(2026, 11, 21), date(2026, 11, 22))
    assert t['unidades'] == 3 and t['pedidos'] == 2 and t['ingresos'] == 30000
    assert t['conversion'] == pytest.approx(0.01)
    assert t['ganancia'] == pytest.approx(11000) and t['margen'] == pytest.approx(11000 / 30000)


# ── Aplicar y revertir (ML de mentira) ──────────────────────────────────

class FakeML:
    def __init__(self, items):
        self.items = items
        self.desc = {}
        self.puts = []
        self.account = type('A', (), {'user_id': 1, 'access_token': 't'})()

    def _ensure_token(self):
        pass

    def get_item(self, iid):
        return dict(self.items[iid])

    def _get(self, path, params=None):
        if path == '/sites/MLA/listing_prices':
            return [{'sale_fee_details': {'meli_percentage_fee': 15, 'financing_add_on_fee': 0}}]
        if path.endswith('/description'):
            return {'plain_text': self.desc.get(path.split('/')[2], '')}
        if path.startswith('/users/') and 'shipping_options' in path:
            return {'coverage': {'all_country': {'list_cost': 6000}}}
        raise AssertionError(path)

    def _put(self, path, payload):
        self.puts.append((path, payload))
        iid = path.split('/')[2]
        if path.endswith('/description'):
            self.desc[iid] = payload['plain_text']
        else:
            self.items[iid].update(payload)
        return {}


@pytest.fixture
def memoria(monkeypatch):
    store = {}
    monkeypatch.setattr(cm, 'db_load', lambda p: store.get(p))
    monkeypatch.setattr(cm, 'db_save', lambda p, v: store.__setitem__(p, v))
    monkeypatch.setattr(cm, '_precio_familia', lambda client, iid: [iid])
    monkeypatch.setattr(cm.pm, 'tasa_impuestos', lambda: IMP)
    import modules.costos as costos
    monkeypatch.setattr(costos, 'vigentes', lambda: {'MLA1': {'costo': 5000}})
    import web.duplicador_routes as dr
    monkeypatch.setattr(dr, '_cargos', lambda alias, iid: (pm.Cargos(), ''))
    cm._memoria.clear()
    return store


def snap_con(store, sug, it=None):
    it = it or {'item_id': 'MLA1', 'titulo': 'Faja', 'imagen': None, 'catalogo': False, 'costo': 5000,
                'ganando_catalogo': None}
    store[cm._ruta_sugerencias('Nov')] = {'ts': 9e18, 'actualizado': 'x', 'items': [{**it, 'sugerencias': [sug]}]}


def test_aplicar_precio_lo_cambia_registra_y_se_puede_revertir(memoria):
    ml = FakeML({'MLA1': {'id': 'MLA1', 'price': 45000, 'title': 'Faja', 'shipping': {'free_shipping': True},
                          'listing_type_id': 'gold_special', 'seller_id': 1}})
    sug = {'id': 's1', 'item_id': 'MLA1', 'tipo': 'precio', 'aplicable': True, 'porque': 'x',
           'valor_actual': 45000.0, 'valor_sugerido': 47999.0}
    snap_con(memoria, sug)
    c = cm.aplicar(ml, 'Nov', 's1', 'guille')
    assert ml.items['MLA1']['price'] == 47999.0
    assert c['antes'] == {'MLA1': 45000.0} and c['despues'] == {'MLA1': 47999.0} and c['por'] == 'guille'
    reg = cm.registro('Nov')
    assert reg['cambios'][0]['id'] == c['id']
    assert cm.sugerencias('Nov')['items'][0]['sugerencias'] == []
    cm.revertir(ml, 'Nov', c['id'], 'guille')
    assert ml.items['MLA1']['price'] == 45000.0
    assert cm.registro('Nov')['cambios'][0]['estado'] == 'revertido'


def test_aplicar_se_niega_si_el_precio_rompe_el_35_o_la_publicacion_cambio(memoria):
    ml = FakeML({'MLA1': {'id': 'MLA1', 'price': 45000, 'shipping': {'free_shipping': True},
                          'listing_type_id': 'gold_special', 'seller_id': 1}})
    snap_con(memoria, {'id': 's1', 'item_id': 'MLA1', 'tipo': 'precio', 'aplicable': True, 'porque': 'x',
                       'valor_actual': 45000.0, 'valor_sugerido': 9000.0})
    with pytest.raises(cm.NoSePuede, match='35 %'):
        cm.aplicar(ml, 'Nov', 's1', 'g')
    assert ml.puts == []
    snap_con(memoria, {'id': 's2', 'item_id': 'MLA1', 'tipo': 'precio', 'aplicable': True, 'porque': 'x',
                       'valor_actual': 40000.0, 'valor_sugerido': 47999.0})
    with pytest.raises(cm.NoSePuede, match='cambió'):
        cm.aplicar(ml, 'Nov', 's2', 'g')
    assert ml.puts == []


def test_revertir_no_pisa_un_cambio_hecho_despues(memoria):
    ml = FakeML({'MLA1': {'id': 'MLA1', 'title': 'Faja vieja'}})
    snap_con(memoria, {'id': 's1', 'item_id': 'MLA1', 'tipo': 'titulo', 'aplicable': True, 'porque': 'x',
                       'valor_actual': 'Faja vieja', 'valor_sugerido': 'Faja nueva postparto'})
    c = cm.aplicar(ml, 'Nov', 's1', 'g')
    ml.items['MLA1']['title'] = 'Otro título puesto a mano'
    with pytest.raises(cm.NoSePuede, match='alguien lo cambió'):
        cm.revertir(ml, 'Nov', c['id'], 'g')


def test_descartar_y_posponer_ocultan(memoria):
    cm.descartar('Nov', 'a')
    hasta = cm.posponer('Nov', 'b', 7)
    r = cm.registro('Nov')
    hoy = date.fromisoformat(hasta) - timedelta(days=7)
    assert cm.ocultas(r, hoy) == {'a', 'b'}
    assert cm.ocultas(r, hoy + timedelta(days=8)) == {'a'}


def test_analisis_completo_con_ml_de_mentira(monkeypatch):
    """Recorre toda la lectura de ML: que ninguna consulta rompa el armado."""
    import modules.costos as costos
    import modules.diagnostico_keywords as dk
    import modules.publicaciones_nuevo as pn
    import web.duplicador_routes as dr
    from core.ml_client import MLApiError
    monkeypatch.setattr(cm.pm, 'tasa_impuestos', lambda: IMP)
    monkeypatch.setattr(costos, 'vigentes', lambda: {'MLA1': {'costo': 5000}})
    monkeypatch.setattr(dr, '_cargos', lambda alias, iid: (pm.Cargos(), ''))
    monkeypatch.setattr(dk, 'consultar_autosuggest', lambda q, n=8: (['faja reductora postparto'], ''))
    monkeypatch.setattr(dk, 'marcas_de_categoria', lambda c, cache: set())
    monkeypatch.setattr(cm.ini, 'leer_ventas', lambda d, h, a=None: [
        {'fecha': '2026-12-01', 'item_id': 'MLA1', 'cantidad': 12, 'monto': 1, 'order_id': 1}])
    monkeypatch.setattr(pn, 'ids_publicaciones', lambda c, uid: ['MLA1', 'MLA2'])

    class ML(FakeML):
        def _get(self, path, params=None):
            if path == '/items':
                return [{'code': 200, 'body': {**item('MLA1', 40000, title='Faja Reductora Oferta', seller_id=1,
                                                      category_id='MLA9', catalog_product_id='P1',
                                                      pictures=[{'max_size': '500x500'}]), 'status': 'active'}},
                        {'code': 200, 'body': {**item('MLA2', 30000, catalog_listing=True, catalog_product_id='P1',
                                                      category_id='MLA9'), 'status': 'active'}}]
            if path == '/products/P1/items':
                return {'results': [{'price': 45000, 'seller_id': 9}, {'price': 40000, 'seller_id': 1}]}
            if path.endswith('/price_to_win'):
                return {'status': 'competing', 'price_to_win': 28000, 'boosts': []}
            if path == '/questions/search':
                return {'questions': [{'text': 'medidas?', 'answer': {'text': '30 cm'}, 'date_created': '1'},
                                      {'text': 'que medidas tiene', 'answer': {'text': '30 cm'}, 'date_created': '2'}]}
            if path.startswith('/categories/'):
                return [{'id': 'MATERIAL', 'name': 'Material', 'tags': {'required': True}}]
            if path.endswith('/description'):
                raise MLApiError('no', 404)
            return super()._get(path, params)

    snap = cm.leer_y_analizar(ML({}), 'Nov')
    por = {i['item_id']: {s['tipo'] for s in i['sugerencias']} for i in snap['items']}
    assert por['MLA1'] >= {'titulo', 'fotos', 'atributos', 'envio', 'precio'}
    assert 'precio' in por['MLA2']   # sin costo: pide cargarlo
    m1 = next(i for i in snap['items'] if i['item_id'] == 'MLA1')
    assert m1['margen'] is not None and m1['precio_minimo'] is not None
