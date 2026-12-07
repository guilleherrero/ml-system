import pytest

from core.ml_client import MLApiError
from modules import cambios_monitoreo as cm
from modules import crear_publicacion as cp
from modules import precio_motor as pm

ATTRS_ML = [
    {'id': 'BRAND', 'name': 'Marca', 'value_type': 'string', 'tags': {'required': True}, 'values': []},
    {'id': 'MODEL', 'name': 'Modelo', 'value_type': 'string', 'tags': {'required': True}, 'values': []},
    {'id': 'COLOR', 'name': 'Color', 'value_type': 'list', 'tags': {},
     'relevance': 1, 'values': [{'id': '52049', 'name': 'Negro'}, {'id': '52055', 'name': 'Blanco'}]},
    {'id': 'POWER', 'name': 'Potencia', 'value_type': 'number_unit', 'tags': {'conditional_required': True},
     'values': [], 'allowed_units': [{'id': 'W', 'name': 'W'}], 'default_unit': 'W'},
    {'id': 'ITEM_CONDITION', 'name': 'Condición', 'tags': {'hidden': True}, 'values': []},
    {'id': 'GTIN', 'name': 'Código universal', 'tags': {'read_only': True}, 'values': []},
    {'id': 'BLADES', 'name': 'Cantidad de cuchillas', 'value_type': 'number', 'tags': {}, 'values': []},
]


class FakeML:
    def __init__(self, up=False, comision=15, crear_falla=None):
        self.account = type('A', (), {'user_id': 1, 'access_token': 't'})()
        self.up = up
        self.comision = comision
        self.crear_falla = crear_falla
        self.creados, self.posts = [], []

    def _ensure_token(self):
        pass

    def get_me(self):
        return {'id': 1, 'tags': ['normal', 'user_product_seller'] if self.up else ['normal']}

    def _get(self, path, params=None):
        if path == '/sites/MLA/listing_prices':
            return [{'sale_fee_details': {'meli_percentage_fee': self.comision, 'financing_add_on_fee': 0}}]
        if 'shipping_options' in path:
            return {'coverage': {'all_country': {'list_cost': 6000}}}
        if path.startswith('/categories/') and path.endswith('/attributes'):
            return ATTRS_ML
        if path == '/sites/MLA/domain_discovery/search':
            return [{'category_id': 'MLA1', 'category_name': 'Cortadoras', 'domain_name': 'Cortadoras de pelo'},
                    {'category_id': 'MLA1', 'category_name': 'Cortadoras'},
                    {'category_id': 'MLA2', 'category_name': 'Afeitadoras'}]
        if path == '/products/search':
            return {'results': [{'id': 'MLA999', 'name': 'Cortadora X', 'pictures': [{'url': 'u'}]}]}
        if path == '/products/MLA999/items':
            return {'results': [{'item_id': 'MLA7', 'price': 30000}, {'item_id': 'MLA8', 'price': 25000}]}
        if path == '/items':
            return [{'code': 200, 'body': {'id': 'MLA7', 'title': 'Comp', 'price': 30000, 'pictures': [1, 2],
                                           'shipping': {'free_shipping': True}}}]
        raise AssertionError(path)

    def _post(self, path, payload):
        self.posts.append((path, payload))
        return {}

    def create_item(self, payload):
        if self.crear_falla:
            raise self.crear_falla
        self.creados.append(payload)
        return {'id': 'MLA123', 'permalink': 'https://ml/MLA123', 'status': 'active', 'title': payload.get('title', 'T')}


def borrador(**kw):
    b = {'producto': {'nombre': 'Cortadora', 'marca': 'Gama', 'modelo': 'GM562', 'costo': 8000},
         'categoria': {'id': 'MLA1', 'nombre': 'Cortadoras'}, 'titulo': 'Cortadora De Pelo Gama GM562 Inalambrica',
         'atributos': {'BRAND': 'Gama', 'MODEL': 'GM562', 'COLOR': 'negro', 'POWER': '10 W'},
         'fotos': [{'id': 'P1', 'lado': 1200, 'fondo_blanco': True}], 'descripcion': 'x' * 600, 'precio': 30000,
         'stock': 5, 'garantia': 'Garantía del vendedor', 'garantia_tiempo': '90 días', 'envio_gratis': True,
         'paquete': {'peso': 500, 'largo': 20, 'ancho': 10, 'alto': 8}, 'condicion': 'new'}
    b.update(kw)
    return b


def attrs():
    return cp.atributos_categoria(FakeML(), 'MLA1')


# ── Categoría, catálogo y ficha ──────────────────────────────────────────────

def test_categorias_sin_repetidas():
    out = cp.categorias(FakeML(), 'cortadora')
    assert [c['id'] for c in out] == ['MLA1', 'MLA2']


def test_catalogo_avisa_y_trae_precios_ordenados():
    c = FakeML()
    assert cp.productos_catalogo(c, 'cortadora gama')[0]['id'] == 'MLA999'
    comp = cp.competencia_catalogo(c, 'MLA999')
    assert comp['precios'] == [25000.0, 30000.0]
    assert comp['competidores'][0]['photos_count'] == 2


def test_catalogo_si_ml_falla_no_rompe():
    c = FakeML()
    c._get = lambda *a, **k: (_ for _ in ()).throw(MLApiError('x', 403))
    assert cp.productos_catalogo(c, 'x') == []


def test_atributos_obligatorios_primero_y_sin_ocultos():
    a = attrs()
    ids = [x['id'] for x in a]
    assert ids[:2] == ['MODEL', 'BRAND'] or ids[:2] == ['BRAND', 'MODEL']
    assert ids[2] == 'POWER'                      # condicional
    assert 'ITEM_CONDITION' not in ids and 'GTIN' not in ids


def test_porcentaje_ficha():
    a = attrs()
    f = cp.porcentaje_ficha(a, {'BRAND': 'Gama'})
    assert f['requeridos'] == 1 and f['total_requeridos'] == 2
    assert f['faltan_requeridos'] == ['Modelo']
    assert f['pct'] == 25                          # 1 de 4 (2 obligatorios + condicional + relevante)


def test_mapear_ficha_ia_por_nombre_y_valor_de_lista():
    a = attrs()
    v = cp.mapear_ficha_ia(a, [{'name': 'Color', 'value': 'negro'}, {'name': 'Potencia', 'value': '[SUGERIR: 10 W]'},
                               {'name': 'Inventado', 'value': 'x'}, {'name': 'Marca', 'value': 'N/A'}])
    assert v == {'COLOR': 'Negro', 'POWER': '10 W'}


# ── Margen y precio ─────────────────────────────────────────────────────────

def test_cobro_usa_cargo_fijo_real_y_envio_solo_sobre_umbral(monkeypatch):
    monkeypatch.setattr('web.duplicador_routes._cargos', lambda alias, iid: (pm.Cargos(), ''))
    c = FakeML(comision=15)
    orig = c._get
    c._get = lambda path, params=None: ([{'sale_fee_details': {'meli_percentage_fee': 15, 'financing_add_on_fee': 0,
                                                                'fixed_fee': 2810}}]
                                        if path == '/sites/MLA/listing_prices' else orig(path, params))
    t = cp.cobro(c, 'X', 'MLA1', 27368, 'gold_special', None, '20x10x8,500')
    assert t.comision == pytest.approx(0.15) and t.fijo == 2810 and t.envio == 0
    assert t.ganancia(27368, 8000) == pytest.approx(27368 * (1 - .15 - pm.tasa_impuestos()) - 2810 - 8000)
    t2 = cp.cobro(c, 'X', 'MLA1', 40000, 'gold_special', None, '20x10x8,500')
    assert t2.envio == 6000


@pytest.mark.parametrize('costo', [3000, 8000, 15000])
def test_validar_bloquea_debajo_de_35(costo):
    t = cm.Tarifa(comision=0.15, envio=6000, impuestos=0.11, cargos=pm.Cargos())
    minimo = cm.precio_minimo(costo, t)
    a = attrs()
    assert not cp.validar(borrador(precio=minimo), a, cm.margen(minimo, costo, t))
    bajo = minimo - 2000
    errores = cp.validar(borrador(precio=bajo), a, cm.margen(bajo, costo, t))
    assert any('35 %' in e for e in errores)


def test_validar_sin_margen_no_deja_publicar():
    assert any('margen' in e for e in cp.validar(borrador(), attrs(), None))


def test_validar_faltan_obligatorios():
    errores = cp.validar(borrador(atributos={'BRAND': 'Gama'}), attrs(), 0.4)
    assert any('Modelo' in e for e in errores)


# ── Payload y publicación ───────────────────────────────────────────────────

def test_payload_clasico_usa_title_value_id_y_garantia():
    p = cp.armar_payload(borrador(), attrs(), 'gold_special', None, up=False)
    assert p['title'].startswith('Cortadora') and 'family_name' not in p
    by = {x['id']: x for x in p['attributes']}
    assert by['COLOR'] == {'id': 'COLOR', 'value_id': '52049'}
    assert by['ITEM_CONDITION']['value_id'] == '2230284'
    assert by['SELLER_PACKAGE_WEIGHT']['value_name'] == '500 g'
    assert {'id': 'WARRANTY_TIME', 'value_name': '90 días'} in p['sale_terms']
    assert p['pictures'] == [{'id': 'P1'}] and p['shipping']['mode'] == 'me2'
    assert 'tags' not in p


def test_payload_user_products_usa_family_name_sin_title():
    p = cp.armar_payload(borrador(), attrs(), 'gold_pro', '12x_campaign', up=True)
    assert 'title' not in p and p['family_name'].startswith('Cortadora')
    assert p['tags'] == ['12x_campaign']


def test_payload_sin_garantia_no_manda_tiempo():
    p = cp.armar_payload(borrador(garantia='Sin garantía'), attrs(), 'gold_special', None)
    assert p['sale_terms'] == [{'id': 'WARRANTY_TYPE', 'value_name': 'Sin garantía'}]


def test_publicar_crea_carga_descripcion_y_costo(monkeypatch):
    guardados = []
    monkeypatch.setattr('modules.costos.guardar', lambda iid, c, **k: guardados.append((iid, c)))
    c = FakeML(up=True)
    r = cp.publicar(c, 'X', borrador(), attrs(), 'gold_special', None, 0.40)
    assert r['item_id'] == 'MLA123' and not r['aviso']
    assert 'family_name' in c.creados[0]
    assert c.posts == [('/items/MLA123/description', {'plain_text': 'x' * 600})]
    assert guardados == [('MLA123', 8000.0)]


def test_publicar_no_llama_a_ml_si_margen_bajo():
    c = FakeML()
    with pytest.raises(cp.NoSePuede, match='35 %'):
        cp.publicar(c, 'X', borrador(), attrs(), 'gold_special', None, 0.20)
    assert c.creados == []


def test_publicar_traduce_el_rechazo_de_ml(monkeypatch):
    monkeypatch.setattr('modules.costos.guardar', lambda *a, **k: None)
    e = MLApiError('POST /items failed: {"message":"Validation error","cause":[{"message":"Attribute MODEL is required"}]}', 400)
    with pytest.raises(cp.NoSePuede, match='Attribute MODEL is required'):
        cp.publicar(FakeML(crear_falla=e), 'X', borrador(), attrs(), 'gold_special', None, 0.40)


# ── Puntaje ─────────────────────────────────────────────────────────────────

def test_puntaje_completo_alto_y_vacio_bajo():
    a = [{'id': x['id'], 'nombre': x['nombre'], 'requerido': x['requerido'], 'condicional': x['condicional'],
          'importante': x['importante']} for x in attrs()]
    fotos = [{'id': f'P{i}', 'lado': 1200, 'fondo_blanco': i == 0} for i in range(6)]
    alto = cp.puntaje(borrador(fotos=fotos, margen=0.4, titulo_de_ia=True), a)
    assert alto['puntaje'] >= 95 and not alto['faltan']
    bajo = cp.puntaje({'titulo': '', 'fotos': []}, a)
    assert bajo['puntaje'] < 20
    assert any('título' in f.lower() for f in bajo['faltan'])
    assert any('35 %' in f for f in bajo['faltan'])


def test_puntaje_marca_fotos_chicas_y_fondo():
    fotos = [{'id': 'P0', 'lado': 800, 'fondo_blanco': False}]
    r = cp.puntaje(borrador(fotos=fotos, margen=0.4), None)
    assert any('fondo blanco' in f for f in r['faltan'])
    assert any('800' in f or '1200' in f for f in r['faltan'])


# ── Borradores ──────────────────────────────────────────────────────────────

def test_borradores_guardar_listar_borrar(monkeypatch):
    store = {}
    monkeypatch.setattr(cp, 'db_load', lambda k: store.get(k))
    monkeypatch.setattr(cp, 'db_save', lambda k, v: store.__setitem__(k, v))
    b = cp.guardar_borrador('Cuenta A', {'producto': {'nombre': 'Faja'}, 'paso': 3})
    assert cp.lista_borradores('Cuenta A')[0]['nombre'] == 'Faja'
    cp.guardar_borrador('Cuenta A', {**b, 'paso': 5})
    assert len(cp.borradores('Cuenta A')) == 1 and cp.lista_borradores('Cuenta A')[0]['paso'] == 5
    cp.borrar_borrador('Cuenta A', b['id'])
    assert cp.lista_borradores('Cuenta A') == []
