"""Duplicar publicación (Crear Publicaciones): copia, diferencias, aviso de
copia idéntica y publicación. La original nunca se escribe."""
import pytest

from modules import crear_publicacion as cp
from modules import duplicar_publicacion as dp

ORIGINAL = {
    'id': 'MLA111', 'seller_id': 55, 'title': 'Faja Reductora Colombiana Negra Talle M', 'price': 30000,
    'category_id': 'MLA1234', 'condition': 'new', 'listing_type_id': 'gold_special', 'tags': [],
    'available_quantity': 12, 'status': 'active', 'catalog_listing': False, 'user_product_id': 'MLAU9',
    'family_name': 'Faja Reductora Colombiana', 'permalink': 'https://ml/MLA111',
    'shipping': {'free_shipping': True},
    'pictures': [{'id': 'P1', 'secure_url': 'https://f/p1.jpg', 'max_size': '1200x1100'},
                 {'id': 'P2', 'secure_url': 'https://f/p2.jpg', 'max_size': '800x800'}],
    'attributes': [{'id': 'BRAND', 'value_name': 'Biosuit'}, {'id': 'COLOR', 'value_name': 'Negro'},
                   {'id': 'SIZE', 'value_name': 'M'}, {'id': 'GTIN', 'value_name': '7790001'},
                   {'id': 'SELLER_PACKAGE_WEIGHT', 'value_name': '0.3 kg', 'value_struct': {'number': 0.3, 'unit': 'kg'}},
                   {'id': 'SELLER_PACKAGE_LENGTH', 'value_name': '25 cm', 'value_struct': {'number': 25, 'unit': 'cm'}}],
    'sale_terms': [{'id': 'WARRANTY_TYPE', 'value_name': 'Garantía del vendedor'},
                   {'id': 'WARRANTY_TIME', 'value_name': '30 días'}],
}


class Cuenta:
    user_id = 55


class FakeML:
    def __init__(self, item=None):
        self.item = dict(item or ORIGINAL)
        self.account = Cuenta()
        self.escrituras = []

    def get_item(self, iid):
        return self.item if iid == self.item['id'] else {}

    def get_me(self):
        return {'id': 55, 'tags': ['user_product_seller']}

    def _get(self, path, params=None):
        if path.endswith('/description'):
            return {'plain_text': 'Faja de compresión media. Talle M.'}
        if path.startswith('/categories/'):
            return {'name': 'Fajas', 'path_from_root': [{'name': 'Ropa'}, {'name': 'Fajas'}]}
        raise AssertionError(path)

    def _post(self, path, body):
        self.escrituras.append(('POST', path, body))
        return {'id': 'MLA999', 'permalink': 'https://ml/MLA999', 'status': 'active'}

    def _put(self, path, body):
        self.escrituras.append(('PUT', path, body))


@pytest.fixture
def costos(monkeypatch):
    from modules import stock_rentabilidad
    monkeypatch.setattr(stock_rentabilidad, '_load_costos', lambda: {'MLA111': {'costo': 8000}})


def copia(motivo='variante', **cambios):
    b = dp.copiar(FakeML(), 'Novara', 'MLA111')['borrador']
    b['duplicado']['motivo'] = motivo
    b.update(cambios)
    return b


def test_copia_todo_lo_de_la_original_sin_escribirla(costos):
    ml = FakeML()
    r = dp.copiar(ml, 'Novara', 'MLA111')
    b = r['borrador']
    assert ml.escrituras == []
    assert b['titulo'] == ORIGINAL['title'] and b['precio'] == 30000 and b['stock'] == 12
    assert b['categoria']['id'] == 'MLA1234' and b['categoria']['nombre'] == 'Fajas'
    assert b['descripcion'].startswith('Faja de compresión') and b['envio_gratis'] is True
    assert b['garantia'] == 'Garantía del vendedor' and b['garantia_tiempo'] == '30 días'
    assert b['producto'] == {'nombre': 'Faja Reductora Colombiana', 'marca': 'Biosuit', 'modelo': '', 'costo': 8000}
    assert b['paquete']['peso'] == 300 and b['paquete']['largo'] == 25
    # fotos reutilizadas por id, sin volver a subirlas
    assert [f['id'] for f in b['fotos']] == ['P1', 'P2'] and all(f['reutilizada'] for f in b['fotos'])
    assert b['fotos'][0]['lado'] == 1100
    # no se copian GTIN ni las medidas como atributo (van en paquete)
    assert 'GTIN' not in b['atributos'] and 'SELLER_PACKAGE_WEIGHT' not in b['atributos']
    assert b['atributos']['COLOR'] == 'Negro'
    assert any('GTIN' in a for a in r['avisos'])
    assert b['origen']['item_id'] == 'MLA111' and b['origen']['variante'] == {'COLOR': 'Negro', 'SIZE': 'M'}


def test_no_copia_publicaciones_de_otra_cuenta(costos):
    ml = FakeML({**ORIGINAL, 'seller_id': 77})
    with pytest.raises(cp.NoSePuede):
        dp.copiar(ml, 'Novara', 'MLA111')


def test_catalogo_avisa_que_va_con_pagina_propia(costos):
    r = dp.copiar(FakeML({**ORIGINAL, 'catalog_listing': True}), 'Novara', 'MLA111')
    assert any('catálogo' in a for a in r['avisos'])


def test_copia_identica_avisa(costos):
    p = dp.parecido(copia('similar'))
    assert p['identica'] and p['texto'].startswith('⚠️ Mercado Libre puede pausar o penalizar')
    assert 'el título' in p['iguales'] and 'las fotos' in p['iguales']


def test_otra_variante_con_color_y_foto_nuevos_no_avisa(costos):
    b = copia('variante')
    b['atributos']['COLOR'] = 'Beige'
    b['fotos'] = [{'id': 'P9'}] + b['fotos'][1:]
    b['titulo'] = 'Faja Reductora Colombiana Beige Talle M'
    assert dp.parecido(b)['texto'] == ''
    d = dp.diferencias(b)
    assert d['titulo'] and d['fotos'] and d['atributos'] == ['COLOR'] and not d['precio']


def test_variante_sin_cambiar_el_color_pide_cambiarlo(costos):
    b = copia('variante', precio=31000)
    assert any('variante' in c for c in dp.parecido(b)['cambiar'])


def test_pack_pide_unidades_titulo_y_precio(costos):
    b = copia('pack')
    c = dp.parecido(b)['cambiar']
    assert any('unidades' in x for x in c) and any('título' in x for x in c) and 'el precio' in c


def test_otro_tipo_exige_tipo_distinto(costos):
    b = copia('tipo')
    assert any('tipo de publicación' in e for e in dp.validar_duplicado(b, True))
    b['modalidad'] = '6'
    assert dp.validar_duplicado(b, True) == []
    assert dp.parecido(b)['texto'] == ''     # mismo producto con otro tipo: no es una copia idéntica
    assert dp.misma_up(b, True) and not dp.misma_up(b, False)


def test_otro_tipo_se_crea_en_el_mismo_producto_y_no_toca_la_original(monkeypatch, costos):
    from modules import costos as mod_costos
    from modules import duplicador as dup
    monkeypatch.setattr(dup, 'seller_id', lambda c: 55)
    monkeypatch.setattr(dup, 'items_del_up', lambda c, s, up: [{'id': 'MLA111', 'escalon': 0}])
    monkeypatch.setattr(mod_costos, 'guardar', lambda *a, **k: None)
    ml = FakeML()
    b = copia('tipo', modalidad='6', precio=36000)
    r = dp.publicar_condicion(ml, 'Novara', b, 'gold_pro', None, 0.36)
    assert r['item_id'] == 'MLA999'
    metodo, path, body = ml.escrituras[0]
    assert path == '/user-products/MLAU9/items' and body['listing_type_id'] == 'gold_pro' and body['price'] == 36000
    assert ml.escrituras[1][1] == '/items/MLA999/description'
    assert not any('MLA111' in e[1] for e in ml.escrituras)


def test_otro_tipo_no_se_crea_si_ya_existe_o_sin_35(monkeypatch, costos):
    from modules import duplicador as dup
    monkeypatch.setattr(dup, 'seller_id', lambda c: 55)
    monkeypatch.setattr(dup, 'items_del_up', lambda c, s, up: [{'id': 'MLA111', 'escalon': 0}, {'id': 'MLA2', 'escalon': 6}])
    b = copia('tipo', modalidad='6')
    with pytest.raises(cp.NoSePuede, match='ya tiene'):
        dp.publicar_condicion(FakeML(), 'Novara', b, 'gold_pro', None, 0.40)
    with pytest.raises(cp.NoSePuede, match='35 %'):
        dp.publicar_condicion(FakeML(), 'Novara', b, 'gold_pro', None, 0.20)


def test_variante_usa_el_family_name_de_la_original():
    b = {'titulo': 'Faja Beige', 'family_name': 'Faja Reductora Colombiana', 'categoria': {'id': 'C'}, 'precio': 1}
    assert cp.armar_payload(b, [], 'gold_special', None, up=True)['family_name'] == 'Faja Reductora Colombiana'
    assert cp.armar_payload({**b, 'family_name': None}, [], 'gold_special', None, up=True)['family_name'] == 'Faja Beige'
    assert 'family_name' not in cp.armar_payload(b, [], 'gold_special', None, up=False)


def test_descripcion_con_datos_a_completar_no_se_publica():
    assert any('⚠️' in e for e in cp.validar({'titulo': 't', 'categoria': {'id': 'C'}, 'fotos': [{}], 'precio': 10,
                                              'descripcion': 'Medidas: [⚠️ completar: largo]'}, [], 0.4))


def test_buscar_por_numero_o_palabras():
    filas = [{'id': 'MLA111', 'titulo': 'Faja Reductora Negra'}, {'id': 'MLA222', 'titulo': 'Short térmico'}]
    assert [f['id'] for f in dp.buscar(filas, 'mla-222')] == ['MLA222']
    assert [f['id'] for f in dp.buscar(filas, 'faja negra')] == ['MLA111']
    assert [f['id'] for f in dp.buscar(filas, 'termico')] == ['MLA222']


def test_ia_descarta_el_titulo_original_y_repetidos():
    r = dp.limpiar_ia({'titulos': [{'titulo': 'Faja Reductora Colombiana Negra Talle M', 'por_que': 'x'},
                                   {'titulo': 'Pack x2 Faja Reductora', 'por_que': 'pack'},
                                   {'titulo': 'pack X2 faja reductora', 'por_que': 'dup'}],
                       'descripcion': ' Nueva ', 'cambios': ['foto', '', 'color']},
                      ORIGINAL['title'])
    assert [t['titulo'] for t in r['titulos']] == ['Pack x2 Faja Reductora']
    assert r['descripcion'] == 'Nueva' and r['cambios'] == ['foto', 'color']


def test_ia_de_crear_se_guarda_en_la_base_y_no_en_memoria(monkeypatch):
    """Render corre más de una copia del servidor: la consulta del estado puede
    caer en otra distinta de la que lanzó la IA. Antes daba "Esa corrida ya no existe"."""
    import threading
    import time as _t
    from modules import seo_optimizer
    base = {}
    monkeypatch.setattr(cp, 'db_load', lambda p: base.get(p))
    monkeypatch.setattr(cp, 'db_save', lambda p, x: base.__setitem__(p, dict(x)))
    listo = threading.Event()

    def motor(idea, client, **k):
        listo.wait(2)
        return {'optimization_plan': {'titles': [{'titulo': 'Faja Reductora'}], 'description': 'desc'}}
    monkeypatch.setattr(seo_optimizer, 'run_new_listing', motor)
    tid = cp.lanzar_ia(object(), 'faja')
    assert base[cp._ruta_trabajo(tid)]['estado'] == 'corriendo'      # ya está en la base, no solo en memoria
    listo.set()
    for _ in range(100):
        if base[cp._ruta_trabajo(tid)]['estado'] != 'corriendo':
            break
        _t.sleep(0.02)
    guardado = base[cp._ruta_trabajo(tid)]
    assert guardado['estado'] == 'listo' and guardado['resultado']['descripcion'] == 'desc'
    # otra copia del servidor solo tiene la base: con eso alcanza
    otro = 'b' * 32
    base[cp._ruta_trabajo(otro)] = {'estado': 'listo', 'inicio': _t.time(), 'resultado': {'descripcion': 'x'}}
    assert cp.estado_ia(otro)['resultado']['descripcion'] == 'x'
    assert cp.estado_ia('c' * 32) is None
    # si el servidor se reinició a mitad, el trabajo queda "corriendo" para siempre: se avisa
    base[cp._ruta_trabajo('a' * 32)] = {'estado': 'corriendo', 'inicio': _t.time() - 13 * 60}
    assert 'se reinició' in cp.estado_ia('a' * 32)['error']
