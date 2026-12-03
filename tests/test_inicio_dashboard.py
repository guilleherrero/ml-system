"""Inicio (portada): fechas comerciales, métricas 30/60/90 contra el período
anterior, ranking de productos con el porqué y la lista de pendientes."""
import os
import sys
import tempfile
from datetime import date, datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from modules import inicio_dashboard as ini  # noqa: E402
from modules.calendario_comercial import _build_calendario, proximas_fechas  # noqa: E402


# ── Fechas ───────────────────────────────────────────────────────────────────

def test_fechas_ordenadas_desde_hoy_y_sin_las_pasadas():
    evs = proximas_fechas(date(2026, 12, 3), 5)
    assert [e['nombre'] for e in evs] == ['Navidad', 'Año Nuevo', 'Reyes Magos', 'San Valentín', 'Día de la Mujer']
    assert evs[0]['dias'] == 21
    assert all(e['dias'] >= 0 for e in evs)
    assert [e['dias'] for e in evs] == sorted(e['dias'] for e in evs)


def test_el_dia_de_la_fecha_sigue_apareciendo_y_al_dia_siguiente_no():
    assert proximas_fechas(date(2026, 12, 24), 1)[0]['dias'] == 0
    assert proximas_fechas(date(2026, 12, 25), 1)[0]['nombre'] == 'Año Nuevo'


def test_fechas_argentinas_reales():
    def fecha(y, n):
        return next(e['fecha'] for e in _build_calendario(y) if e['nombre'] == n)
    assert fecha(2024, 'Cyber Monday') == date(2024, 11, 4)
    assert fecha(2025, 'Cyber Monday') == date(2025, 11, 3)
    assert fecha(2025, 'Hot Sale') == date(2025, 5, 12)
    assert fecha(2025, 'Black Friday') == date(2025, 11, 28)


def test_cada_fecha_tiene_2_o_3_ideas():
    for e in _build_calendario(2027):
        assert 2 <= len(e['ideas']) <= 3, e['nombre']


# ── Métricas ─────────────────────────────────────────────────────────────────

def _v(fecha, monto, orden, item='MLA1', cant=1, alias='Novara'):
    return {'fecha': fecha, 'alias': alias, 'item_id': item, 'order_id': orden,
            'monto': monto, 'cantidad': cant, 'titulo': 'Faja ' + item}


def test_periodo_30_dias_va_del_mismo_dia_del_mes_pasado_a_hoy():
    p = ini.periodo(30, date(2026, 12, 3))
    assert p['desde'] == date(2026, 11, 3) and p['hasta'] == date(2026, 12, 3)
    assert p['hasta_ant'] == date(2026, 11, 2)
    assert (p['hasta_ant'] - p['desde_ant']) == (p['hasta'] - p['desde'])


def test_periodo_hoy_semanal_y_quincenal():
    h = ini.periodo(1, date(2026, 12, 3))
    assert h['desde'] == h['hasta'] == date(2026, 12, 3)
    assert h['desde_ant'] == h['hasta_ant'] == date(2026, 12, 2)     # hoy contra ayer
    s = ini.periodo(7, date(2026, 12, 3))
    assert s['desde'] == date(2026, 11, 26) and s['hasta_ant'] == date(2026, 11, 25)
    q = ini.periodo(15, date(2026, 12, 3))
    assert q['desde'] == date(2026, 11, 18)
    assert ini.PERIODOS == (1, 7, 15, 30, 60, 90)


def test_hoy_grafica_por_hora():
    per = ini.periodo(1, date(2026, 12, 3))
    hoy = [{**_v('2026-12-03', 1000, 'o1'), 'hora': '09'}, {**_v('2026-12-03', 500, 'o2'), 'hora': '09'},
           {**_v('2026-12-03', 700, 'o3'), 'hora': '21'}]
    m = ini.metricas(hoy, [_v('2026-12-02', 1100, 'o0')], per, {'2026-12-03': 110, '2026-12-02': 100}, None)
    assert m['por_hora'] and len(m['serie']) == 24
    assert m['serie'][9]['ingresos'] == 1500 and m['serie'][9]['pedidos'] == 2 and m['serie'][21]['ingresos'] == 700
    assert m['serie'][9]['conversion'] is None                      # ML no da visitas por hora
    assert m['kpis']['ingresos']['cambio'] == 100                   # 2200 contra 1100 de ayer
    d = ini.detalle_producto('Novara', 'MLA1', ini.agrupar_productos(hoy), {}, per)
    assert d['por_hora'] and d['serie'][9]['ingresos'] == 1500


def test_kpis_y_cambio_contra_el_anterior():
    per = ini.periodo(30, date(2026, 12, 3))
    act = [_v('2026-11-10', 1000, 'o1', cant=2), _v('2026-11-10', 500, 'o1', item='MLA2'), _v('2026-12-01', 1500, 'o2')]
    ant = [_v('2026-10-10', 1000, 'o0')]
    vis = {'2026-11-10': 50, '2026-12-01': 50, '2026-10-10': 100}
    m = ini.metricas(act, ant, per, vis, vis)
    k = m['kpis']
    assert k['ingresos']['valor'] == 3000 and k['ingresos']['cambio'] == 200
    assert k['pedidos']['valor'] == 2          # o1 tiene dos líneas, es un pedido
    assert k['unidades']['valor'] == 4
    assert k['ticket']['valor'] == 1500
    assert k['conversion']['valor'] == 2.0     # 2 pedidos / 100 visitas
    assert k['conversion']['cambio'] == 100    # 1 % → 2 %
    assert len(m['serie']) == 31 and m['serie'][7]['ingresos'] == 1500


def test_sin_visitas_la_conversion_queda_vacia_y_sin_anterior_no_hay_cambio():
    per = ini.periodo(30, date(2026, 12, 3))
    m = ini.metricas([_v('2026-11-10', 1000, 'o1')], [], per, None, None)
    assert m['kpis']['conversion']['valor'] is None
    assert m['kpis']['ingresos']['cambio'] is None
    assert m['hay_anterior'] is False


# ── Productos ────────────────────────────────────────────────────────────────

VENTAS = ([_v('2026-11-10', 10000, f'a{i}', 'MLA1') for i in range(6)]
          + [_v('2026-11-11', 3000, f'b{i}', 'MLA2', cant=3) for i in range(5)]
          + [_v('2026-11-12', 2000, 'c0', 'MLA3')])


def test_ranking_por_ingresos_y_por_unidades():
    prods = ini.agrupar_productos(VENTAS)
    assert [p['item_id'] for p in ini.ranking(prods, 'ingresos')] == ['MLA1', 'MLA2', 'MLA3']
    por_u = ini.ranking(prods, 'unidades')
    assert por_u[0]['item_id'] == 'MLA2' and por_u[0]['unidades'] == 15 and por_u[0]['posicion'] == 1


def test_ranking_por_margen_deja_afuera_lo_sin_costo():
    prods = ini.agrupar_productos(VENTAS)
    mg = {'MLA1': {'ganancia': 5000, 'margen': 8.3, 'sin_costo': False},
          'MLA2': {'ganancia': 9000, 'margen': 60, 'sin_costo': True},
          'MLA3': {'ganancia': 800, 'margen': 40, 'sin_costo': False}}
    assert [p['item_id'] for p in ini.ranking(prods, 'margen', mg)] == ['MLA1', 'MLA3']


def test_detalle_explica_por_que_esta_en_el_top():
    per = ini.periodo(30, date(2026, 12, 3))
    prods = ini.agrupar_productos(VENTAS)
    ant = ini.agrupar_productos([_v('2026-10-10', 30000, 'z', 'MLA1')])
    d = ini.detalle_producto('Novara', 'MLA1', prods, ant, per,
                             {'MLA1': {'ganancia': 18000, 'margen': 30, 'sin_costo': False}},
                             visitas=100, visitas_ant=100)
    assert round(d['vs_promedio'], 2) == round(60000 / (77000 / 3), 2)
    assert d['tendencia_ingresos'] == 100
    assert d['conversion'] == 6.0 and d['conversion_cambio'] == 500
    assert d['resumen'] == ('Vende 2,3 veces más que el promedio del catálogo, sus ventas subieron '
                            'un 100 % contra el período anterior, su conversión subió un 500 % y deja 30 % de margen.')
    assert len(d['serie']) == 31


def test_detalle_de_producto_nuevo_sin_datos_extra():
    per = ini.periodo(30, date(2026, 12, 3))
    d = ini.detalle_producto('Novara', 'MLA3', ini.agrupar_productos(VENTAS), {}, per)
    assert d['nuevo'] and d['conversion'] is None and d['sin_costo']
    assert 'no había vendido en el período anterior' in d['resumen']
    assert ini.detalle_producto('Novara', 'MLA9', ini.agrupar_productos(VENTAS), {}, per) is None


# ── Pendientes ───────────────────────────────────────────────────────────────

AHORA = datetime(2026, 12, 3, 15, 0, tzinfo=timezone.utc)


def test_urgencia_por_colores():
    assert ini.urgencia('reclamo', 1) == 'rojo'
    assert ini.urgencia('pregunta', 25) == 'rojo'
    assert ini.urgencia('pregunta', 13) == 'amarillo'
    assert ini.urgencia('pregunta', 2) == 'verde'


def test_pendientes_ordenados_y_sin_archivados():
    preguntas = [{'id': '1', 'texto': '¿Hay talle M?', 'horas_esperando': 2, 'comprador_id': 7, 'producto': 'Faja'},
                 {'id': '2', 'texto': '¿Envío?', 'horas_esperando': 30},
                 {'id': '3', 'texto': '¿Color?', 'horas_esperando': 14},
                 {'id': '4', 'texto': 'archivada', 'horas_esperando': 40}]
    reclamos = [{'id': '9', 'me_toca': True, 'creado': '2026-12-03T13:00:00Z', 'comprador': 'JUAN',
                 'motivo': 'No llegó', 'descripcion': 'Pasaron 10 días'},
                {'id': '8', 'me_toca': False, 'creado': '2026-12-01T13:00:00Z'}]
    filas = ini.armar_pendientes('Novara', preguntas, reclamos,
                                 {ini.clave('pregunta', 'Novara', '4'): {}}, {7: 'MARIA'}, AHORA)
    orden = ini.ordenar_pendientes(filas)
    assert [(x['tipo'], x['id']) for x in orden] == [
        ('pregunta', '2'), ('reclamo', '9'), ('pregunta', '3'), ('pregunta', '1')]
    assert [x['urgencia'] for x in orden] == ['rojo', 'rojo', 'amarillo', 'verde']
    assert orden[3]['cliente'] == 'MARIA' and orden[1]['texto'] == 'No llegó — Pasaron 10 días'
    assert orden[1]['horas'] == 2.0


def test_archivar_y_deshacer(monkeypatch):
    tmp = tempfile.mkdtemp()
    monkeypatch.setattr(ini, 'RESUELTOS_PATH', os.path.join(tmp, 'resueltos.json'))
    monkeypatch.setattr(ini, 'db_load', lambda p: __import__('json').load(open(p)) if os.path.exists(p) else None)
    monkeypatch.setattr(ini, 'db_save', lambda p, d: __import__('json').dump(d, open(p, 'w')))
    k = ini.clave('reclamo', 'Novara', '9')
    ini.archivar({'key': k, 'tipo': 'reclamo', 'alias': 'Novara', 'id': '9', 'cliente': 'JUAN'})
    assert ini.archivados()[k]['cliente'] == 'JUAN' and ini.archivados()[k]['resuelto']
    assert ini.desarchivar(k) is True
    assert k not in ini.archivados()
    assert ini.desarchivar(k) is False


# ── Dólar ────────────────────────────────────────────────────────────────────

def test_dolar_variacion_contra_el_cierre_anterior_y_curva():
    act = [{'casa': 'blue', 'compra': 1655, 'venta': 1675, 'fechaActualizacion': '2026-12-03T15:59:00.000Z'},
           {'casa': 'oficial', 'compra': 1595, 'venta': 1645},
           {'casa': 'cripto', 'venta': 1700}]                              # casa que no mostramos
    hist = {'blue': [{'fecha': '2026-12-01', 'venta': 1680}, {'fecha': '2026-12-02', 'venta': 1670},
                     {'fecha': '2026-12-03', 'venta': 1675}]}             # el de hoy no es "anterior"
    filas = ini.armar_dolar(act, hist, date(2026, 12, 3))
    assert [f['nombre'] for f in filas] == ['Oficial', 'Blue']            # en el orden fijo
    blue = filas[1]
    assert blue['anterior'] == 1670 and blue['fecha_anterior'] == '2026-12-02'
    assert round(blue['cambio'], 2) == round(5 / 1670 * 100, 2)
    assert len(blue['curva']) == 3
    assert filas[0]['cambio'] is None and filas[0]['curva'] == []        # sin historial igual aparece


# ── Noticias para vendedores ────────────────────────────────────────────────

RSS = """<?xml version="1.0"?><rss><channel>
<item><title>Mercado Libre sube el cargo fijo a vendedores - Clarín</title><link>https://news.google.com/a1</link>
<pubDate>Tue, 01 Dec 2026 15:00:00 GMT</pubDate><source url="https://clarin.com">Clarín</source></item>
<item><title>Las acciones de MercadoLibre caen 5% - iProfesional</title><link>https://news.google.com/a2</link>
<pubDate>Wed, 02 Dec 2026 01:00:00 GMT</pubDate><source url="https://ipro.com">iProfesional</source></item>
<item><title>Sin link</title><link>javascript:x</link></item>
</channel></rss>"""


def test_rss_saca_el_diario_del_titulo_y_fecha_en_hora_argentina():
    filas = ini.parsear_rss(RSS)
    assert [f['titulo'] for f in filas] == ['Mercado Libre sube el cargo fijo a vendedores', 'Las acciones de MercadoLibre caen 5%']
    assert filas[0]['fuente'] == 'Clarín' and filas[0]['fecha'] == '2026-12-01'
    assert filas[1]['fecha'] == '2026-12-01'                     # 01:00 UTC = 22:00 del día anterior en AR
    assert filas[0]['id'] == 'mercado libre sube el cargo fijo a vendedores'


def test_clasificar_usa_haiku_con_json_y_registra_costo(monkeypatch):
    import json
    import types
    import anthropic
    pedido = {}

    class FakeMsgs:
        def create(self, **kw):
            pedido.update(kw)
            texto = json.dumps({'relevantes': [{'n': 0, 'tema': 'Comisiones y costos', 'importancia': 'alta',
                                                'por_que': 'Sube lo que pagás por venta.'}, {'n': 9, 'tema': 'Otro',
                                                'importancia': 'media', 'por_que': 'x'}]})
            return types.SimpleNamespace(stop_reason='end_turn', content=[types.SimpleNamespace(type='text', text=texto)],
                                         usage=types.SimpleNamespace(input_tokens=300, output_tokens=40))
    monkeypatch.setattr(anthropic, 'Anthropic', lambda: types.SimpleNamespace(messages=FakeMsgs()))
    costos = []
    res = ini.clasificar_titulares(ini.parsear_rss(RSS), on_tokens=lambda *a: costos.append(a))
    assert res == {'mercado libre sube el cargo fijo a vendedores': {
        'tema': 'Comisiones y costos', 'importancia': 'alta', 'por_que': 'Sube lo que pagás por venta.'}}
    assert pedido['model'] == 'claude-haiku-5-5' and pedido['output_config']['format']['type'] == 'json_schema'
    assert '0. Mercado Libre sube el cargo fijo a vendedores (Clarín)' in pedido['messages'][0]['content']
    assert costos == [('claude-haiku-5-5', 300, 40)]


def test_unir_noticias_no_repite_ni_paga_dos_veces_y_borra_lo_viejo():
    hoy = date(2026, 12, 3)
    viejo = {'id': 'v', 'titulo': 'Viejo', 'fecha': '2026-10-01', 'tema': 'Envíos'}
    guardado = {'vistos': {'v': '2026-10-01', 'b': '2026-12-02'},
                'items': [viejo, {'id': 'b', 'titulo': 'B', 'fecha': '2026-12-02', 'tema': 'Impuestos'}]}
    tit = [{'id': 'c', 'titulo': 'C', 'fecha': '2026-12-03'}, {'id': 'd', 'titulo': 'D', 'fecha': '2026-12-03'}]
    res = ini.unir_noticias(guardado, tit, {'c': {'tema': 'Envíos', 'importancia': 'media', 'por_que': 'x'}}, hoy)
    assert [n['id'] for n in res['items']] == ['c', 'b']           # lo de hace 60 días sale
    assert set(res['vistos']) == {'b', 'c', 'd'}                   # 'd' no sirvió pero no se vuelve a pagar
    assert res['fecha'] == '2026-12-03'


def test_noticias_una_vez_por_dia_y_si_falla_la_ia_no_reintenta(monkeypatch):
    guardado = {}
    monkeypatch.setattr(ini, 'db_load', lambda p: dict(guardado) or None)
    monkeypatch.setattr(ini, 'db_save', lambda p, d: guardado.update(d))
    monkeypatch.setattr(ini, 'hoy_ar', lambda: date(2026, 12, 3))
    monkeypatch.setattr(ini, '_leer_titulares', lambda dias: ini.parsear_rss(RSS))
    llamadas = []

    def falla(nuevos, on_tokens=None):
        llamadas.append(len(nuevos))
        raise RuntimeError('sin crédito')
    monkeypatch.setattr(ini, 'clasificar_titulares', falla)
    res = ini.noticias()
    assert 'sin crédito' in res['error'] and res['fecha'] == '2026-12-03'
    ini.noticias()
    assert llamadas == [2]                                         # la segunda visita no paga de nuevo
