import json

import requests

from core import ml_bulk


def test_traduce_items_y_prefija_atributos():
    url, p, ok = ml_bulk.traducir('https://api.mercadolibre.com/items', {'ids': 'MLA1,MLA2', 'attributes': 'id,price,attributes'})
    assert ok and url == 'https://api.mercadolibre.com/items/bulk'
    assert p == {'ids': 'MLA1,MLA2', 'attributes': 'body.id,body.price,body.attributes'}


def test_traduce_ids_en_la_url_y_users():
    url, p, ok = ml_bulk.traducir('https://api.mercadolibre.com/items?ids=MLA1&attributes=id,title', None)
    assert ok and url == 'https://api.mercadolibre.com/items/bulk?ids=MLA1&attributes=body.id%2Cbody.title'
    url, _, ok = ml_bulk.traducir('https://api.mercadolibre.com/users', {'ids': '1,2'})
    assert ok and url.endswith('/users/bulk')


def test_no_toca_lo_demas():
    for u, p in [('https://api.mercadolibre.com/items/MLA1', None),
                 ('https://api.mercadolibre.com/items/visits', {'ids': 'MLA1'}),
                 ('https://api.mercadolibre.com/items', {'q': 'x'}),
                 ('https://otro.com/items', {'ids': '1'})]:
        assert ml_bulk.traducir(u, p) == (u, p, False)


def test_respuesta_lleva_code_como_antes(monkeypatch):
    pedidos = []

    def falso(self, method, url, params=None, **kw):
        pedidos.append((url, params))
        r = requests.Response()
        r.status_code = 200
        r._content = json.dumps([{'id': 'MLA1', 'status_code': 200, 'body': {'id': 'MLA1'}}]).encode()
        return r
    monkeypatch.setattr(ml_bulk, '_original', falso)
    datos = requests.get('https://api.mercadolibre.com/items', params={'ids': 'MLA1'}).json()
    assert pedidos[0][0].endswith('/items/bulk')
    assert datos[0]['code'] == 200 and datos[0]['body']['id'] == 'MLA1'
