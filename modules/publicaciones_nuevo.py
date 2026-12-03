"""
Publicaciones Nuevo: todas las publicaciones de una cuenta con sus números del
período, el embudo de conversión y, al abrir una, la plata que generó y —si es
de catálogo— si estamos ganando la ficha, contra quién y a qué precio.

De dónde sale cada número:
  - Publicaciones, foto, precio, stock, catálogo: /users/{uid}/items/search
    (scan, activas y pausadas) + multiget /items.
  - Visitas: multiget /items/visits (50 por consulta).
  - Preguntas: /questions/search ordenado por fecha, hasta el inicio del período.
  - Impresiones: SOLO las de Product Ads (`prints`). ML no informa las
    impresiones orgánicas de una publicación por API; por eso se muestran como
    "impresiones de publicidad" y una publicación sin anuncio queda en "—".
  - Ventas, unidades e ingresos: libro de Contabilidad (órdenes reales, al
    precio cobrado), no precio actual × cantidad.
  - Catálogo: /items/{id}/price_to_win + quién está en la ficha
    (modules.catalogo_competencia).

Lo que viene de ML se guarda (db_storage) y dura VIGENCIA; las ventas se leen
del libro en cada consulta porque es una consulta local.
"""
from __future__ import annotations

import logging
import threading
import time
from collections import defaultdict
from datetime import date, datetime, timedelta

from core.ml_client import MLApiError
from modules import inicio_dashboard as ini

_logger = logging.getLogger(__name__)

PERIODOS = (7, 30, 60, 90)
ORDENES = ('ventas', 'visitas', 'ingresos', 'conversion')
ESTADOS = ('activas', 'pausadas', 'todas')
TIPOS = ('todas', 'catalogo', 'tradicional')
POR_PAGINA = 24
VIGENCIA = 3600            # segundos que vale lo leído de ML
VISITAS_MIN_OPORTUNIDAD = 50
_PAUSA = 0.1
_ATRIBUTOS = ('id,title,price,currency_id,available_quantity,status,catalog_listing,'
              'catalog_product_id,secure_thumbnail,thumbnail,permalink,listing_type_id,shipping')
_TZ = '-03:00'


def periodo(dias: int, hoy: date | None = None) -> dict:
    """N días contando hoy (como Mercado Libre y Mercado Ads); el anterior,
    los N días previos."""
    hoy = hoy or ini.hoy_ar()
    desde = hoy - timedelta(days=dias - 1)
    hasta_ant = desde - timedelta(days=1)
    return {'desde': desde, 'hasta': hoy,
            'desde_ant': hasta_ant - timedelta(days=dias - 1), 'hasta_ant': hasta_ant}


def _ruta(alias: str, dias: int) -> str:
    seguro = ''.join(c if c.isalnum() else '_' for c in alias)
    return f'data/publicaciones_nuevo_{seguro}_{dias}.json'


# ── Lectura de Mercado Libre ─────────────────────────────────────────────────

def _ids_scan(client, uid, estado) -> list[str]:
    ids, scroll = [], None
    for _ in range(100):                         # techo: 10.000 por estado
        p = {'search_type': 'scan', 'limit': 100, 'status': estado}
        if scroll:
            p['scroll_id'] = scroll
        body = client._get(f'/users/{uid}/items/search', p) or {}
        res = body.get('results') or []
        ids.extend(res)
        scroll = body.get('scroll_id')
        if not scroll or not res:
            break
        time.sleep(_PAUSA)
    return ids


def _ids_offset(client, uid, estado) -> list[str]:
    """La paginación común (la que usan las otras pantallas); ML la corta en 1000."""
    ids, offset = [], 0
    while offset < 1000:
        body = client._get(f'/users/{uid}/items/search',
                           {'status': estado, 'limit': 50, 'offset': offset}) or {}
        res = body.get('results') or []
        ids.extend(res)
        offset += len(res)
        if not res or offset >= ((body.get('paging') or {}).get('total') or 0):
            break
        time.sleep(_PAUSA)
    return ids


def ids_publicaciones(client, uid) -> list[str]:
    """Activas y pausadas. Primero con scan (sin el tope de 1000); si ML no lo
    permite para esta cuenta, con la paginación común."""
    ids: list[str] = []
    for estado in ('active', 'paused'):
        try:
            ids.extend(_ids_scan(client, uid, estado))
        except MLApiError as e:
            _logger.warning('[pub_nuevo] scan %s rechazado (%s), uso offset', estado, e.status_code)
            ids.extend(_ids_offset(client, uid, estado))
    return list(dict.fromkeys(ids))


def detalle_items(client, ids: list[str]) -> dict:
    out = {}
    for i in range(0, len(ids), 20):
        for e in client._get('/items', {'ids': ','.join(ids[i:i + 20]), 'attributes': _ATRIBUTOS}) or []:
            b = e.get('body') or {}
            if b.get('id'):
                out[b['id']] = b
        time.sleep(_PAUSA)
    return out


def _leer_visitas(body) -> dict:
    out = {}
    if isinstance(body, dict):
        for iid, val in body.items():
            out[iid] = int((val or {}).get('total_visits') or 0) if isinstance(val, dict) else int(val or 0)
    elif isinstance(body, list):
        for row in body:
            iid = row.get('item_id') or row.get('id')
            if iid:
                out[iid] = int(row.get('total_visits') or 0)
    return out


def visitas_items(client, ids: list[str], desde: date, hasta: date) -> dict:
    """{item_id: visitas}. Un lote que falla deja a sus publicaciones sin dato
    (None) en vez de en cero: cero visitas sería un número falso."""
    out = {}
    for i in range(0, len(ids), 50):
        lote = ids[i:i + 50]
        try:
            out.update(_leer_visitas(client._get('/items/visits', {
                'ids': ','.join(lote),
                'date_from': f'{desde.isoformat()}T00:00:00.000{_TZ}',
                'date_to': f'{hasta.isoformat()}T23:59:59.999{_TZ}'})))
            for iid in lote:
                out.setdefault(iid, 0)
        except MLApiError as e:
            _logger.warning('[pub_nuevo] visitas lote %s: %s', i, e)
        time.sleep(_PAUSA)
    return out


def preguntas_por_item(client, uid, desde: date, tope: int = 3000) -> tuple[dict, bool]:
    """({item_id: preguntas desde `desde`}, completo). Lee de la más nueva
    hacia atrás y corta al pasar el inicio del período."""
    cuenta: dict = defaultdict(int)
    corte = desde.isoformat()
    offset = 0
    while offset < tope:
        try:
            body = client._get('/questions/search', {
                'seller_id': uid, 'sort_fields': 'date_created', 'sort_types': 'DESC',
                'limit': 50, 'offset': offset, 'api_version': 4}) or {}
        except MLApiError as e:
            _logger.warning('[pub_nuevo] preguntas offset %s: %s', offset, e)
            return dict(cuenta), False
        qs = body.get('questions') or []
        for q in qs:
            if (q.get('date_created') or '')[:10] < corte:
                return dict(cuenta), True
            if q.get('item_id'):
                cuenta[q['item_id']] += 1
        if len(qs) < 50:
            return dict(cuenta), True
        offset += 50
        time.sleep(_PAUSA)
    return dict(cuenta), False


def impresiones_ads(token: str, dias: int) -> dict | None:
    """{item_id: {impresiones, clics}} de Product Ads; None si la cuenta no
    tiene publicidad o no dio permiso."""
    from modules import ads_analista
    try:
        datos = ads_analista.leer(token, dias)
    except Exception as e:
        _logger.warning('[pub_nuevo] ads: %s', e)
        return None
    if datos.get('error'):
        return None
    out = {}
    for ad in datos.get('anuncios') or []:
        iid = str(ad.get('item_id') or '')
        m = ad.get('metrics') or {}
        if iid:
            out[iid] = {'impresiones': int(float(m.get('prints') or 0)),
                        'clics': int(float(m.get('clicks') or 0))}
    return out


def _resumen_item(b: dict) -> dict:
    envio = b.get('shipping') or {}
    return {
        'item_id': b['id'], 'titulo': b.get('title') or '', 'estado': b.get('status') or '',
        'imagen': b.get('secure_thumbnail') or b.get('thumbnail') or '',
        'permalink': b.get('permalink') or '', 'precio': b.get('price'),
        'stock': b.get('available_quantity'),
        'catalogo': bool(b.get('catalog_listing')),
        'catalog_product_id': b.get('catalog_product_id') or '',
        'full': envio.get('logistic_type') == 'fulfillment',
        'envio_gratis': bool(envio.get('free_shipping')),
    }


def leer_de_ml(client, alias: str, dias: int) -> dict:
    """Todo lo que la pantalla necesita de ML para una cuenta y un período."""
    client._ensure_token()
    uid = client.account.user_id or (client.get_me() or {}).get('id')
    per = periodo(dias)
    ids = ids_publicaciones(client, uid)
    items = detalle_items(client, ids)
    vivos = [i for i in ids if i in items]
    visitas = visitas_items(client, vivos, per['desde'], per['hasta'])
    preguntas, preg_completo = preguntas_por_item(client, uid, per['desde'])
    ads = impresiones_ads(client.account.access_token, dias)
    return {
        'alias': alias, 'dias': dias, 'actualizado': datetime.now(ini.AR).isoformat(timespec='seconds'),
        'items': [_resumen_item(items[i]) for i in vivos],
        'visitas': visitas, 'preguntas': preguntas, 'preguntas_completo': preg_completo,
        'ads': ads,
    }


_locks: dict = defaultdict(threading.Lock)
_mem: dict = {}


def instantanea(client_fn, alias: str, dias: int, forzar: bool = False) -> dict:
    """Lo leído de ML para (cuenta, período): de memoria, de db_storage o
    —si está vencido o se pidió Actualizar— de nuevo de la API. Un solo hilo
    lee a la vez por cuenta y período; los demás esperan y usan su resultado."""
    from core.db_storage import db_load, db_save
    clave = (alias, dias)

    def vigente(s):
        if not s:
            return False
        try:
            edad = datetime.now(ini.AR) - datetime.fromisoformat(s['actualizado'])
        except (KeyError, ValueError):
            return False
        return edad.total_seconds() < VIGENCIA

    if not forzar and vigente(_mem.get(clave)):
        return _mem[clave]
    pedido = time.time()
    with _locks[clave]:
        s = _mem.get(clave)
        if s and (vigente(s) if not forzar else _edad_ts(s) >= pedido):
            return s
        if not forzar and not s:
            s = db_load(_ruta(alias, dias))
            if vigente(s):
                _mem[clave] = s
                return s
        s = leer_de_ml(client_fn(), alias, dias)
        _mem[clave] = s
        try:
            db_save(_ruta(alias, dias), s)
        except Exception as e:
            _logger.warning('[pub_nuevo] no pude guardar instantánea: %s', e)
        return s


def _edad_ts(s: dict) -> float:
    try:
        return datetime.fromisoformat(s['actualizado']).timestamp()
    except (KeyError, ValueError):
        return 0.0


# ── Ventas reales (libro de Contabilidad) ────────────────────────────────────

def ventas_por_item(ventas: list[dict]) -> dict:
    out: dict = {}
    for v in ventas:
        if not v.get('item_id'):
            continue
        p = out.setdefault(v['item_id'], {'unidades': 0, 'ingresos': 0.0, 'pedidos': set()})
        p['unidades'] += v['cantidad']
        p['ingresos'] += v['monto']
        p['pedidos'].add(v['order_id'])
    for p in out.values():
        p['pedidos'] = len(p['pedidos'])
    return out


# ── Listado ──────────────────────────────────────────────────────────────────

def armar_filas(inst: dict, ventas: dict) -> list[dict]:
    ads = inst.get('ads')
    visitas = inst.get('visitas') or {}
    preguntas = inst.get('preguntas') or {}
    filas = []
    for it in inst.get('items') or []:
        iid = it['item_id']
        v = ventas.get(iid) or {}
        vis = visitas.get(iid)
        ped = v.get('pedidos', 0)
        a = (ads or {}).get(iid)
        filas.append({
            **it,
            'ventas': v.get('unidades', 0), 'pedidos': ped, 'ingresos': v.get('ingresos', 0.0),
            'visitas': vis, 'preguntas': preguntas.get(iid, 0),
            'impresiones': a['impresiones'] if a else None, 'clics': a['clics'] if a else None,
            'conversion': ped / vis * 100 if vis else None,
        })
    marcar_oportunidades(filas)
    return filas


def marcar_oportunidades(filas: list[dict]) -> None:
    """Muchas visitas y pocas ventas: visitas en el cuarto de arriba de la
    cuenta (y al menos VISITAS_MIN_OPORTUNIDAD) con una conversión menor a la
    mitad de la conversión general."""
    vis = sorted(f['visitas'] for f in filas if f.get('visitas'))
    tot_vis = sum(vis)
    tot_ped = sum(f['pedidos'] for f in filas if f.get('visitas'))
    media = tot_ped / tot_vis * 100 if tot_vis else None
    umbral = max(VISITAS_MIN_OPORTUNIDAD, vis[int(len(vis) * .75)] if vis else 0)
    for f in filas:
        f['oportunidad'] = bool(media and f.get('visitas') and f['visitas'] >= umbral
                                and (f['conversion'] or 0) < media / 2)


def filtrar(filas: list[dict], estado: str = 'activas', tipo: str = 'todas', q: str = '') -> list[dict]:
    q = (q or '').strip().lower()
    out = []
    for f in filas:
        if estado == 'activas' and f['estado'] != 'active':
            continue
        if estado == 'pausadas' and f['estado'] != 'paused':
            continue
        if tipo == 'catalogo' and not f['catalogo']:
            continue
        if tipo == 'tradicional' and f['catalogo']:
            continue
        if q and q not in f['titulo'].lower() and q.replace('-', '') not in f['item_id'].lower():
            continue
        out.append(f)
    return out


_CAMPO = {'ventas': 'ventas', 'visitas': 'visitas', 'ingresos': 'ingresos', 'conversion': 'conversion'}


def ordenar(filas: list[dict], criterio: str = 'ventas') -> list[dict]:
    """De mayor a menor; las que no tienen dato van al final. A igualdad,
    desempata ingresos y después visitas."""
    campo = _CAMPO.get(criterio, 'ventas')
    return sorted(filas, key=lambda f: (f.get(campo) is None, -(f.get(campo) or 0),
                                        -(f.get('ingresos') or 0), -(f.get('visitas') or 0)))


def embudo(filas: list[dict]) -> dict:
    """Impresiones de publicidad → clics; visitas → ventas. Las impresiones
    son solo de Ads, así que se comparan con los clics de Ads y no con las
    visitas totales (que incluyen las orgánicas)."""
    con_ads = [f for f in filas if f.get('impresiones') is not None]
    imp = sum(f['impresiones'] for f in con_ads)
    cli = sum(f['clics'] or 0 for f in con_ads)
    con_vis = [f for f in filas if f.get('visitas') is not None]
    vis = sum(f['visitas'] for f in con_vis)
    ped = sum(f['pedidos'] for f in con_vis)
    uni = sum(f['ventas'] for f in filas)
    return {
        'impresiones': imp if con_ads else None, 'clics': cli if con_ads else None,
        'ctr': cli / imp * 100 if imp else None, 'con_ads': len(con_ads),
        'visitas': vis, 'pedidos': ped, 'unidades': uni,
        'conversion': ped / vis * 100 if vis else None,
        'oportunidades': sum(1 for f in filas if f.get('oportunidad')),
    }


def pagina(filas: list[dict], n: int, por_pagina: int = POR_PAGINA) -> list[dict]:
    n = max(1, n)
    return filas[(n - 1) * por_pagina: n * por_pagina]


# ── Detalle ──────────────────────────────────────────────────────────────────

def _cambio(a, b):
    return (a - b) / b * 100 if b else None


def detalle_ventas(item_id: str, ventas: list[dict], ventas_ant: list[dict], per: dict) -> dict:
    """Plata generada por una publicación en el período, de las órdenes."""
    mias = [v for v in ventas if v['item_id'] == item_id]
    ant = [v for v in ventas_ant if v['item_id'] == item_id]
    ing = sum(v['monto'] for v in mias)
    uni = sum(v['cantidad'] for v in mias)
    ing_a = sum(v['monto'] for v in ant)
    uni_a = sum(v['cantidad'] for v in ant)
    por_dia: dict = defaultdict(lambda: [0, 0.0])
    for v in mias:
        por_dia[v['fecha']][0] += v['cantidad']
        por_dia[v['fecha']][1] += v['monto']
    dias = [(per['desde'] + timedelta(days=i)).isoformat()
            for i in range((per['hasta'] - per['desde']).days + 1)]
    return {
        'ingresos': ing, 'unidades': uni, 'pedidos': len({v['order_id'] for v in mias}),
        'ingresos_ant': ing_a, 'unidades_ant': uni_a,
        'cambio_ingresos': _cambio(ing, ing_a), 'cambio_unidades': _cambio(uni, uni_a),
        'precio_promedio': ing / uni if uni else None,
        'serie': [{'fecha': d, 'unidades': por_dia[d][0], 'ingresos': por_dia[d][1]} for d in dias],
    }


_ESTADO_CATALOGO = {
    'winning': ('verde', 'Estás ganando'),
    'sharing_first_place': ('amarillo', 'Compartís el primer lugar'),
    'competing': ('rojo', 'Estás perdiendo'),
    'listed': ('rojo', 'Listada sin competir: no se muestra como opción principal'),
}
_BOOSTS = {
    'free_shipping': 'Envío gratis', 'fulfillment': 'Mercado Envíos Full',
    'free_installments': 'Cuotas sin interés', 'same_day_shipping': 'Llega en el día',
    'shipping_collect': 'Retiro en punto', 'flex': 'Envíos Flex',
    'cross_docking': 'Colecta', 'drop_off': 'Despacho en correo',
}
_RAZONES = {
    'non_trusted_seller': 'Tu reputación todavía no alcanza para ganar',
    'reputation_below_threshold': 'Tu reputación está por debajo de lo que pide ML',
    'manufacturing_time': 'Tenés tiempo de fabricación (disponibilidad demorada)',
    'temporarily_winning_manufacturing_time': 'Ganás por ahora, pero el tiempo de fabricación te puede sacar',
    'winner_has_better_reputation': 'El ganador tiene mejor reputación',
    'shipping_not_supported': 'Tu forma de envío no participa',
    'item_paused': 'La publicación está pausada',
    'no_stock': 'No hay stock',
}


def _humano(clave: str) -> str:
    return (clave or '').replace('_', ' ').capitalize()


def estado_catalogo(ptw: dict | None, competencia: dict | None, apodo_rival: str = '') -> dict:
    """Ganamos o perdemos la ficha, contra quién, a qué precio, y por qué."""
    comp = competencia if (competencia or {}).get('ok') else {}
    vendedores = comp.get('vendedores') or []
    if ptw:
        status = ptw.get('status') or ''
        color, texto = _ESTADO_CATALOGO.get(status, ('gris', 'Sin datos de la competencia'))
        ganador = ptw.get('winner') or {}
        mi_precio = ptw.get('current_price')
        para_ganar = ptw.get('price_to_win')
    else:
        # ML no dio price_to_win (403/404): con quién gana la ficha alcanza
        # para decir si ganamos, pero no el precio exacto para ganar.
        status = ''
        if not comp:
            return {'color': 'gris', 'texto': 'Mercado Libre no informó el estado de la ficha',
                    'rival': None, 'motivos': [], 'razones': [], 'competidores': None}
        gano = comp.get('gano_yo')
        color, texto = ('verde', 'Estás ganando') if gano else ('rojo', 'Estás perdiendo')
        gid = comp.get('ganador_id')
        g = next((v for v in vendedores if v['item_id'] == gid), {})
        ganador = {'item_id': gid, 'price': g.get('precio')} if gid and not gano else {}
        mi_precio = comp.get('mi_precio')
        para_ganar = None

    rival = None
    if status != 'winning' and ganador.get('item_id') and color != 'verde':
        v = next((x for x in vendedores if x['item_id'] == ganador['item_id']), {})
        rival = {'item_id': ganador['item_id'], 'precio': ganador.get('price') or v.get('precio'),
                 'seller_id': v.get('seller_id'), 'apodo': apodo_rival or '',
                 'full': v.get('logistica') == 'fulfillment', 'envio_gratis': v.get('envio_gratis'),
                 'vendidos': v.get('vendidos')}

    motivos = []
    for b in (ptw or {}).get('boosts') or []:
        st = b.get('status')
        if st == 'not_apply':
            continue
        motivos.append({'nombre': _BOOSTS.get(b.get('id'), b.get('description') or _humano(b.get('id'))),
                        'tenes': st == 'boosted'})
    razones = [_RAZONES.get(r, _humano(r)) for r in (ptw or {}).get('reason') or []]

    falta = (mi_precio - para_ganar) if (mi_precio is not None and para_ganar is not None) else None
    return {
        'color': color, 'texto': texto, 'status': status,
        'mi_precio': mi_precio, 'precio_para_ganar': para_ganar,
        'hay_que_bajar': falta if falta and falta > 0 and color != 'verde' else None,
        'rival': rival, 'motivos': motivos, 'razones': razones,
        'visitas_que_recibis': (ptw or {}).get('visit_share'),
        'competidores': comp.get('total_vendedores'),
    }


def price_to_win(client, item_id: str) -> dict | None:
    """None si la publicación no compite por la ficha o ML no lo informa."""
    for intento in range(3):
        try:
            return client._get(f'/items/{item_id}/price_to_win', {'siteId': 'MLA', 'version': 'v2'}) or {}
        except MLApiError as e:
            if e.status_code == 429:
                time.sleep(2 ** intento)
                continue
            return None
    return None


def apodo(client, seller_id) -> str:
    if not seller_id:
        return ''

    def leer():
        try:
            return (client._get(f'/users/{seller_id}') or {}).get('nickname') or ''
        except MLApiError:
            return ''
    return ini._cacheado(('apodo', str(seller_id)), 86400, leer)


def competencia_catalogo(client, item_id: str) -> dict:
    """Estado de la ficha, cacheado 10 minutos."""
    from modules import catalogo_competencia as cc

    def leer():
        client._ensure_token()
        heads = {'Authorization': f'Bearer {client.account.access_token}'}
        ptw = price_to_win(client, item_id)
        comp = cc.competidores_de(item_id, heads, mi_user_id=client.account.user_id)
        estado = estado_catalogo(ptw, comp)
        if estado.get('rival') and estado['rival'].get('seller_id'):
            estado['rival']['apodo'] = apodo(client, estado['rival']['seller_id'])
        return estado
    return ini._cacheado(('catalogo', item_id), 600, leer)
