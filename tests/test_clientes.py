"""Clientes: reputación por color, reclamos archivados, preguntas por conversación y borrador IA."""
import os
import sys
from datetime import date

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from core.ml_client import MLApiError  # noqa: E402
from modules import clientes as cl  # noqa: E402
from modules import clientes_ia as ia  # noqa: E402


# ── Reputación ───────────────────────────────────────────────────────────────

def test_color_por_limites_oficiales_mla():
    assert cl.color_de('claims', 0.015) == 'verde'
    assert cl.color_de('claims', 0.016) == 'amarillo'
    assert cl.color_de('claims', 0.07) == 'rojo'
    assert cl.color_de('delayed_handling_time', 0.12) == 'amarillo'


def test_un_reclamo_mas_y_pasas_a_amarillo():
    # 400 ventas, verde hasta 1,5 % → 6 reclamos; con 6 no entra ninguno más
    d = cl.distancia('claims', 6, 6 / 400, 400)
    assert d['color'] == 'verde' and d['quedan'] == 0 and d['cerca']
    assert cl.texto_distancia('claims', d) == '1 reclamo más y pasás a amarillo'


def test_lejos_del_limite_no_alerta():
    d = cl.distancia('claims', 1, 1 / 1000, 1000)
    assert d['quedan'] == 14 and not d['cerca']
    assert cl.texto_distancia('claims', d).startswith('Entran 14 reclamos más')


def test_cuantas_ventas_para_volver_a_subir():
    # amarillo con 9 reclamos en 400 ventas: verde pide ≤1,5 % → 600 ventas
    d = cl.distancia('claims', 9, 9 / 400, 400)
    assert d['color'] == 'amarillo' and d['sube_a'] == 'verde' and d['ventas_para_subir'] == 200


REP = {'level_id': '5_green', 'power_seller_status': 'gold',
       'metrics': {'sales': {'period': '60 days', 'completed': 400},
                   'claims': {'rate': 0.015, 'value': 6, 'period': '60 days'},
                   'cancellations': {'rate': 0.0025, 'value': 1, 'period': '60 days'},
                   'delayed_handling_time': {'rate': 0.05, 'value': 20, 'period': '60 days'}}}


def test_resumen_alerta_la_metrica_mas_cerca():
    r = cl.resumen(REP)
    assert r['color'] == 'verde' and r['lider'] == 'MercadoLíder Gold' and r['rango'] == 5
    assert r['alerta'] == '1 reclamo más y pasás a amarillo'
    assert {m['clave'] for m in r['metricas']} == {'claims', 'cancellations', 'delayed_handling_time'}


def test_tendencia_compara_con_hace_30_dias():
    actual = cl.resumen(REP)
    hoy = date(2026, 12, 7)
    assert cl.tendencia({}, hoy, actual)['estado'] == 'sin_datos'
    hist = {'2026-11-01': {'nivel': '3_yellow', 'tasas': {}}, '2026-11-07': {'nivel': '4_light_green', 'tasas': {}}}
    t = cl.tendencia(hist, hoy, actual)
    assert t['estado'] == 'mejoro' and t['desde'] == '2026-11-07' and not t['parcial']
    assert 'de verde claro a verde' in t['texto']
    peor = {'2026-11-20': {'nivel': '5_green', 'tasas': {'claims': 0.5, 'cancellations': 0.25,
                                                           'delayed_handling_time': 5.0}}}
    t2 = cl.tendencia(peor, hoy, actual)
    assert t2['estado'] == 'empeoro' and t2['parcial']


# ── Reclamos ─────────────────────────────────────────────────────────────────

def test_reclamo_cerrado_pasa_al_archivo_sin_borrarse():
    a = {'id': '1', 'item_id': 'MLA1', 'producto': 'Faja', 'motivo': 'Producto diferente o defectuoso'}
    b = {'id': '2', 'item_id': 'MLA1', 'producto': 'Faja', 'motivo': 'No le llegó el producto'}
    reg = cl.sincronizar({}, [a, b], '2026-12-01T10:00:00')
    assert set(reg['abiertos']) == {'1', '2'} and reg['cerrados'] == []
    reg = cl.sincronizar(reg, [b], '2026-12-03T10:00:00')
    assert set(reg['abiertos']) == {'2'}
    assert reg['cerrados'][0]['id'] == '1' and reg['cerrados'][0]['cerrado'] == '2026-12-03T10:00:00'
    assert reg['abiertos']['2']['visto'] == '2026-12-01T10:00:00'
    top = cl.productos_con_reclamos(reg)
    assert top[0]['item_id'] == 'MLA1' and top[0]['reclamos'] == 2


def test_reclamos_ordenados_por_vencimiento_y_primero_los_nuestros():
    rs = [{'id': 'a', 'me_toca': False, 'vence': '2026-12-08'}, {'id': 'b', 'me_toca': True, 'vence': '2026-12-10'},
          {'id': 'c', 'me_toca': True, 'vence': '2026-12-09'}, {'id': 'd', 'me_toca': True, 'vence': None}]
    assert [r['id'] for r in cl.ordenar_reclamos(rs)] == ['c', 'b', 'd', 'a']


# ── Preguntas ────────────────────────────────────────────────────────────────

def _q(i, comp, item, fecha, status='UNANSWERED', resp=None):
    return {'id': i, 'from': {'id': comp}, 'item_id': item, 'date_created': fecha, 'text': f'pregunta {i}',
            'status': status, 'answer': {'text': resp, 'date_created': fecha} if resp else None}


def test_agrupa_por_comprador_y_publicacion_la_mas_vieja_primero():
    qs = [_q(1, 7, 'MLA1', '2026-12-07T10:00'), _q(2, 7, 'MLA1', '2026-12-06T10:00'),
          _q(3, 8, 'MLA1', '2026-12-05T10:00'), _q(4, 7, 'MLA2', '2026-12-07T09:00')]
    g = cl.agrupar(qs)
    assert [c['id'] for c in g] == ['8-MLA1', '7-MLA1', '7-MLA2']
    assert [p['id'] for p in g[1]['pendientes']] == ['2', '1']


def test_revisar_bloquea_contacto_y_datos_a_completar():
    assert cl.revisar('¡Hola! Sí, tenemos talle M. Saludos, Novara') == []
    assert cl.revisar('Escribime a juan@gmail.com')
    assert cl.revisar('Llamame al 11 4567 8901')
    assert cl.revisar('Mirá www.mitienda.com')
    assert cl.revisar('Hablame por WhatsApp')
    assert cl.revisar('Mide [⚠️ completar: largo] cm')
    assert cl.revisar('x' * 2001)
    assert cl.revisar('Cuesta $ 25.999 y mide 30 x 20 cm') == []


class FakeML:
    def __init__(self, preguntas=(), falla=False):
        self.preguntas, self.posts, self.falla = list(preguntas), [], falla

    def _get(self, path, params=None):
        if path == '/questions/search':
            return {'questions': [q for q in self.preguntas if q['item_id'] == params.get('item')
                                  and str(q['from']['id']) == str(params.get('from'))]}
        if path.startswith('/users/'):
            return {'nickname': 'JUANP22'}
        return {}

    def _post(self, path, body):
        if self.falla:
            raise MLApiError('POST /answers failed: {"message":"question already answered"}', 400)
        self.posts.append((path, body))
        return {}


@pytest.fixture
def store(monkeypatch):
    d = {}
    monkeypatch.setattr(cl, 'db_load', lambda p: d.get(p))
    monkeypatch.setattr(cl, 'db_save', lambda p, x: d.__setitem__(p, x))
    return d


def test_responder_publica_cada_pendiente_y_archiva(store):
    ml = FakeML([_q(1, 7, 'MLA1', '2026-12-01', 'ANSWERED', 'Sí'), _q(2, 7, 'MLA1', '2026-12-06'),
                 _q(3, 7, 'MLA1', '2026-12-07')])
    conv = cl.conversacion(ml, '7-MLA1')
    assert [p['id'] for p in conv['pendientes']] == ['2', '3'] and conv['anteriores'][0]['respuesta'] == 'Sí'
    ids = cl.responder(ml, 'A', conv, '¡Hola! Sí, hay stock. Saludos, Novara', 'guille')
    assert ids == ['2', '3'] and [b['question_id'] for _, b in ml.posts] == [2, 3]
    assert len(cl.respondidas_item('A', 'MLA1')) == 2


def test_no_envia_si_hay_datos_de_contacto_o_falta_completar(store):
    ml = FakeML([_q(2, 7, 'MLA1', '2026-12-06')])
    conv = cl.conversacion(ml, '7-MLA1')
    with pytest.raises(cl.NoSePuede):
        cl.responder(ml, 'A', conv, 'Escribime al 1145678901', 'guille')
    with pytest.raises(cl.NoSePuede):
        cl.responder(ml, 'A', conv, 'Mide [⚠️ completar: largo]', 'guille')
    assert ml.posts == []


def test_conversacion_sin_pendientes_o_id_invalido():
    with pytest.raises(cl.NoSePuede):
        cl.conversacion(FakeML(), '../x')
    with pytest.raises(cl.NoSePuede):
        cl.conversacion(FakeML([_q(1, 7, 'MLA1', '2026-12-01', 'ANSWERED', 'Sí')]), '7-MLA1')


def test_error_de_ml_al_responder(store):
    ml = FakeML([_q(2, 7, 'MLA1', '2026-12-06')], falla=True)
    with pytest.raises(cl.NoSePuede, match='no aceptó'):
        cl.responder(ml, 'A', cl.conversacion(ml, '7-MLA1'), 'Hola', 'guille')


def test_firma(store):
    assert cl.firma('A') == 'A'
    assert cl.guardar_firma('A', '  Novara   Fajas ') == 'Novara Fajas'
    assert cl.firma('A') == 'Novara Fajas'
    with pytest.raises(cl.NoSePuede):
        cl.guardar_firma('A', 'www.novara.com')


# ── Borrador IA (sin llamar a la IA) ─────────────────────────────────────────

def test_borrador_avisa_los_datos_que_faltan():
    b = ia.armar({'respuesta': '¡Hola! Mide [⚠️ completar: largo] cm. Saludos, Novara', 'faltantes': ['largo']})
    assert b['faltantes'] == ['largo']
    assert b['avisos'][0].startswith('⚠️ No encontré este dato en la publicación, completalo antes de enviar')


def test_borrador_marca_si_la_ia_puso_contacto():
    b = ia.armar({'respuesta': 'Escribinos por WhatsApp', 'faltantes': []})
    assert any('WhatsApp' in a for a in b['avisos'])


class FakeItem:
    def _get(self, path, params=None):
        if path == '/items/MLA1':
            return {'title': 'Faja reductora', 'price': 25999, 'condition': 'new', 'available_quantity': 4,
                    'shipping': {'free_shipping': True, 'logistic_type': 'fulfillment'},
                    'sale_terms': [{'name': 'Garantía', 'value_name': '30 días'}],
                    'attributes': [{'id': 'MATERIAL', 'name': 'Material', 'value_name': 'Neoprene'}],
                    'variations': [{'attribute_combinations': [{'name': 'Talle', 'value_name': 'M'}], 'available_quantity': 2}]}
        if path == '/items/MLA1/description':
            return {'plain_text': 'Faja de neoprene premium.'}
        if path == '/questions/search':
            return {'questions': [{'text': '¿Es para hombre?', 'answer': {'text': 'Es unisex.'}}]}
        return {}


def test_borrador_usa_los_datos_reales_de_la_publicacion(monkeypatch, store):
    visto = {}
    monkeypatch.setattr(ia, '_llamar', lambda s, u, t=None: visto.update(sistema=s, usuario=u) or {'texto': 'ok'})
    conv = {'item_id': 'MLA1', 'comprador': 'JUANP22', 'pendientes': [{'texto': '¿Tienen talle M?'}],
            'anteriores': [{'texto': '¿Hacen envíos?', 'respuesta': 'Sí, gratis.'}]}
    ia.borrador_pregunta(FakeItem(), 'A', conv, 'Novara Fajas')
    u = visto['usuario']
    for dato in ('Faja reductora', '25999', 'Neoprene', 'Talle: M (stock 2)', 'Garantía: 30 días', 'gratis',
                 'Full', 'Faja de neoprene premium', 'Es unisex', 'Sí, gratis.', '¿Tienen talle M?'):
        assert dato in u, dato
    assert 'Novara Fajas' in visto['sistema'] and '⚠️ completar' in visto['sistema']


def test_inicio_trae_lo_necesario_para_responder_con_ia():
    from modules import inicio_dashboard as ini
    filas = ini.armar_pendientes('A', [{'id': '9', 'texto': 'hola', 'item_id': 'MLA1', 'comprador_id': 7, 'horas_esperando': 2}],
                                 [{'id': '5', 'me_toca': True, 'acciones': [{'action': 'refund'},
                                                                            {'action': 'send_message_to_complainant'}]}], {})
    p = next(f for f in filas if f['tipo'] == 'pregunta')
    r = next(f for f in filas if f['tipo'] == 'reclamo')
    assert p['conversacion'] == '7-MLA1' and r['accion_mensaje'] == 'send_message_to_complainant'


def test_quitar_saca_la_conversacion_y_deshacer_la_vuelve(monkeypatch):
    from modules import inicio_dashboard as ini
    d = {}
    monkeypatch.setattr(ini, 'db_load', lambda p: d.get(p))
    monkeypatch.setattr(ini, 'db_save', lambda p, x: d.__setitem__(p, x))
    conv = {'id': '7-MLA1', 'comprador': 'JUAN', 'producto': {'titulo': 'Faja'},
            'pendientes': [{'id': 11, 'texto': 'hola', 'fecha': '2026-12-01'},
                           {'id': 12, 'texto': 'sigue?', 'fecha': '2026-12-02'}]}
    claves = cl.quitar('Novara', conv)
    assert claves == ['pregunta:Novara:11', 'pregunta:Novara:12']
    assert cl.sin_quitadas([conv], 'Novara', ini.archivados()) == []
    # una pregunta nueva del mismo comprador la hace reaparecer, solo con lo nuevo
    nueva = {**conv, 'pendientes': conv['pendientes'] + [{'id': 13, 'texto': 'y?', 'fecha': '2026-12-03'}]}
    r = cl.sin_quitadas([nueva], 'Novara', ini.archivados())
    assert [q['id'] for q in r[0]['pendientes']] == [13] and r[0]['desde'] == '2026-12-03'
    # el Inicio tampoco la muestra
    assert ini.armar_pendientes('Novara', [{'id': 11, 'texto': 'hola'}], [], ini.archivados()) == []
    # deshacer no toca claves de otra cuenta
    assert cl.volver('Novara', claves + ['pregunta:Otra:1']) == 2
    assert len(cl.sin_quitadas([conv], 'Novara', ini.archivados())[0]['pendientes']) == 2
