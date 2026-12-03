"""
Inicio (portada) — pedido de Guille, 2026-12-03.

De arriba hacia abajo: próximas fechas comerciales, métricas de 30/60/90 días
contra el período anterior, mejores productos con el porqué, y preguntas y
reclamos pendientes.

Fuentes (todas reales, ninguna inventada):
  - Ventas: el libro de Contabilidad (`cont_movimientos`, origen ml_order,
    subtipo VENTA, solo computables). Lo carga el job de las 05:30 y el Inicio
    trae las de hoy al abrirse (`refrescar_ventas_de_hoy`).
  - Visitas (para la conversión): API de ML, por cuenta y por publicación.
  - Margen: `contabilidad_productos.margen_por_producto` (el mismo número que
    Contabilidad → Productos).
  - Preguntas y reclamos: `modules.postventa`, lo mismo que usa Hoy.
  - "Marcar como resuelto": se archiva en `data/inicio_resueltos.json`
    (db_storage); no toca nada en MercadoLibre.

Las funciones de cálculo son puras (reciben filas y devuelven dicts) para poder
testearlas sin base ni API.
"""
from __future__ import annotations

import threading
import time
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone

from core.db_storage import db_load, db_save

AR = timezone(timedelta(hours=-3))
PERIODOS = (1, 7, 15, 30, 60, 90)   # 1 = hoy
CRITERIOS = ('ingresos', 'unidades', 'margen')
TOP = 5
RESUELTOS_PATH = 'data/inicio_resueltos.json'
MAX_RESUELTOS = 1000


def hoy_ar() -> date:
    return datetime.now(AR).date()


def periodo(dias: int, hoy: date | None = None) -> dict:
    """30 días = del mismo día del mes pasado a hoy (ambos incluidos); 7 = del
    mismo día de la semana pasada a hoy. 1 = solo hoy, contra ayer. El
    anterior tiene la misma duración y termina el día antes."""
    hoy = hoy or hoy_ar()
    largo = 0 if dias == 1 else dias          # días antes de hoy que entran
    desde = hoy - timedelta(days=largo)
    hasta_ant = desde - timedelta(days=1)
    return {'desde': desde, 'hasta': hoy,
            'desde_ant': hasta_ant - timedelta(days=largo), 'hasta_ant': hasta_ant}


def _por_hora(per: dict) -> bool:
    """Un solo día: el gráfico va por hora."""
    return per['desde'] == per['hasta']


def _horas() -> list[str]:
    return [f'{h:02d}' for h in range(24)]


def _dias(desde: date, hasta: date) -> list[str]:
    return [(desde + timedelta(days=i)).isoformat() for i in range((hasta - desde).days + 1)]


def _cambio(actual, anterior):
    """% de cambio; None si no hay base para comparar."""
    if actual is None or not anterior:
        return None
    return (actual - anterior) / anterior * 100


# ── Ventas del libro de Contabilidad ─────────────────────────────────────────

def leer_ventas(desde: date, hasta: date, alias: str | None = None) -> list[dict]:
    """Una fila por venta computable del rango. Solo lee."""
    from web.db import session_scope
    from web.models_contabilidad import ORIGEN_ML_ORDER, Movimiento

    d0 = datetime.combine(desde, datetime.min.time())
    d1 = datetime.combine(hasta, datetime.max.time())
    with session_scope() as s:
        q = (s.query(Movimiento.fecha, Movimiento.cuenta_alias, Movimiento.item_id,
                     Movimiento.order_id, Movimiento.monto, Movimiento.cantidad,
                     Movimiento.concepto)
             .filter(Movimiento.origen == ORIGEN_ML_ORDER, Movimiento.subtipo == 'VENTA',
                     Movimiento.computable == True,  # noqa: E712
                     Movimiento.fecha >= d0, Movimiento.fecha <= d1))
        if alias:
            q = q.filter(Movimiento.cuenta_alias == alias)
        return [{'fecha': f.date().isoformat(), 'hora': f'{f.hour:02d}', 'alias': a, 'item_id': i or '',
                 'order_id': o, 'monto': float(m or 0), 'cantidad': int(c or 1),
                 'titulo': t or ''}
                for f, a, i, o, m, c, t in q.all()]


# ── Métricas ─────────────────────────────────────────────────────────────────

def _totales(ventas: list[dict], visitas: int | None) -> dict:
    ingresos = sum(v['monto'] for v in ventas)
    pedidos = len({v['order_id'] for v in ventas})
    unidades = sum(v['cantidad'] for v in ventas)
    return {
        'unidades': unidades, 'ingresos': ingresos, 'pedidos': pedidos,
        'ticket': ingresos / pedidos if pedidos else None,
        'conversion': pedidos / visitas * 100 if visitas else None,
        'visitas': visitas,
    }


def metricas(ventas: list[dict], ventas_ant: list[dict], per: dict,
             visitas_dia: dict | None = None, visitas_dia_ant: dict | None = None) -> dict:
    """KPIs del período, su % contra el anterior y la serie diaria.

    visitas_dia: {AAAA-MM-DD: visitas} o None si ML no las dio (la conversión
    queda en None en vez de inventarse)."""
    dias = _dias(per['desde'], per['hasta'])
    vis = sum(visitas_dia.get(d, 0) for d in dias) if visitas_dia else None
    dias_ant = _dias(per['desde_ant'], per['hasta_ant'])
    vis_ant = sum(visitas_dia_ant.get(d, 0) for d in dias_ant) if visitas_dia_ant else None

    act, ant = _totales(ventas, vis), _totales(ventas_ant, vis_ant)
    kpis = {k: {'valor': act[k], 'anterior': ant[k], 'cambio': _cambio(act[k], ant[k])}
            for k in ('unidades', 'ingresos', 'pedidos', 'ticket', 'conversion')}

    # Un día: un punto por hora (ML da las visitas por día, así que la
    # conversión por hora queda vacía; la del día está en la tarjeta).
    hora = _por_hora(per)
    grupos = defaultdict(list)
    for v in ventas:
        grupos[v.get('hora', '00') if hora else v['fecha']].append(v)
    serie = []
    for d in (_horas() if hora else dias):
        t = _totales(grupos.get(d, []), None if hora else ((visitas_dia or {}).get(d) if visitas_dia else None))
        serie.append({'fecha': d, **{k: t[k] for k in ('unidades', 'ingresos', 'pedidos', 'ticket', 'conversion')}})
    return {'kpis': kpis, 'serie': serie, 'por_hora': hora, 'hay_anterior': bool(ventas_ant),
            'desde': per['desde'].isoformat(), 'hasta': per['hasta'].isoformat(),
            'desde_ant': per['desde_ant'].isoformat(), 'hasta_ant': per['hasta_ant'].isoformat()}


# ── Mejores productos ────────────────────────────────────────────────────────

def agrupar_productos(ventas: list[dict]) -> dict:
    """{(alias, item_id): {ingresos, unidades, pedidos, titulo, por_dia}}"""
    out = {}
    for v in ventas:
        if not v['item_id']:
            continue
        p = out.setdefault((v['alias'], v['item_id']), {
            'alias': v['alias'], 'item_id': v['item_id'], 'titulo': v['titulo'],
            'ingresos': 0.0, 'unidades': 0, 'pedidos': set(), 'por_dia': defaultdict(float),
            'por_hora': defaultdict(float)})
        p['ingresos'] += v['monto']
        p['unidades'] += v['cantidad']
        p['pedidos'].add(v['order_id'])
        p['por_dia'][v['fecha']] += v['monto']
        p['por_hora'][v.get('hora', '00')] += v['monto']
    for p in out.values():
        p['pedidos'] = len(p['pedidos'])
    return out


def ranking(productos: dict, criterio: str, margenes: dict | None = None, top: int = TOP) -> list[dict]:
    """Top N por ingresos, unidades o margen (ganancia en $ de Contabilidad).

    Con criterio margen solo entran los productos con costo cargado: sin costo
    la ganancia sale inflada y el ranking mentiría."""
    margenes = margenes or {}
    filas = []
    for p in productos.values():
        m = margenes.get(p['item_id']) or {}
        filas.append({**{k: p[k] for k in ('alias', 'item_id', 'titulo', 'ingresos', 'unidades', 'pedidos')},
                      'ganancia': m.get('ganancia'), 'margen_pct': m.get('margen'),
                      'sin_costo': m.get('sin_costo', True)})
    if criterio == 'margen':
        filas = [f for f in filas if f['ganancia'] is not None and not f['sin_costo']]
        filas.sort(key=lambda f: -f['ganancia'])
    elif criterio == 'unidades':
        filas.sort(key=lambda f: (-f['unidades'], -f['ingresos']))
    else:
        filas.sort(key=lambda f: -f['ingresos'])
    for i, f in enumerate(filas[:top], 1):
        f['posicion'] = i
    return filas[:top]


def _pct(x):
    return f'{abs(round(x)):.0f} %'


def resumen_producto(d: dict) -> str:
    """Una línea que explica por qué está en el top, solo con los datos que hay."""
    partes = []
    f = d.get('vs_promedio')
    if f is not None:
        if f >= 1.5:
            veces = f'{f:.1f}'.replace('.0', '').replace('.', ',')
            partes.append(f'Vende {veces} veces más que el promedio del catálogo')
        elif f >= 1:
            partes.append('Vende por encima del promedio del catálogo')
        else:
            partes.append('Vende por debajo del promedio del catálogo, pero sube en el ranking')
    t = d.get('tendencia_ingresos')
    if t is not None and abs(t) >= 5:
        partes.append(f'sus ventas {"subieron" if t > 0 else "bajaron"} un {_pct(t)} contra el período anterior')
    elif d.get('nuevo'):
        partes.append('no había vendido en el período anterior')
    c = d.get('conversion_cambio')
    if c is not None and abs(c) >= 5:
        partes.append(f'su conversión {"subió" if c > 0 else "bajó"} un {_pct(c)}')
    m = d.get('margen_pct')
    if m is not None and not d.get('sin_costo'):
        partes.append(f'deja {round(m):.0f} % de margen')
    if not partes:
        return 'Es de lo que más vende en el período.'
    if len(partes) == 1:
        return partes[0] + '.'
    return ', '.join(partes[:-1]) + ' y ' + partes[-1] + '.'


def detalle_producto(alias: str, item_id: str, productos: dict, productos_ant: dict,
                     per: dict, margenes: dict | None = None, visitas: int | None = None,
                     visitas_ant: int | None = None, reseñas: dict | None = None) -> dict | None:
    p = productos.get((alias, item_id))
    if not p:
        return None
    ant = productos_ant.get((alias, item_id))
    n = len(productos) or 1
    prom_ing = sum(x['ingresos'] for x in productos.values()) / n
    prom_uni = sum(x['unidades'] for x in productos.values()) / n
    m = (margenes or {}).get(item_id) or {}
    conv = p['pedidos'] / visitas * 100 if visitas else None
    conv_ant = (ant['pedidos'] if ant else 0) / visitas_ant * 100 if visitas_ant else None
    d = {
        'alias': alias, 'item_id': item_id, 'titulo': p['titulo'],
        'ingresos': p['ingresos'], 'unidades': p['unidades'], 'pedidos': p['pedidos'],
        'ingresos_ant': ant['ingresos'] if ant else 0, 'unidades_ant': ant['unidades'] if ant else 0,
        'tendencia_ingresos': _cambio(p['ingresos'], ant['ingresos']) if ant else None,
        'tendencia_unidades': _cambio(p['unidades'], ant['unidades']) if ant else None,
        'nuevo': not ant,
        'promedio_ingresos': prom_ing, 'promedio_unidades': prom_uni,
        'vs_promedio': p['ingresos'] / prom_ing if prom_ing else None,
        'productos_con_ventas': len(productos),
        'visitas': visitas, 'conversion': conv, 'conversion_ant': conv_ant,
        'conversion_cambio': _cambio(conv, conv_ant) if conv is not None and conv_ant else None,
        'margen_pct': m.get('margen'), 'ganancia': m.get('ganancia'), 'sin_costo': m.get('sin_costo', True),
        'reseñas': reseñas or None,
        'serie': ([{'fecha': x, 'ingresos': p['por_hora'].get(x, 0.0)} for x in _horas()] if _por_hora(per) else
                  [{'fecha': x, 'ingresos': p['por_dia'].get(x, 0.0)} for x in _dias(per['desde'], per['hasta'])]),
        'por_hora': _por_hora(per),
    }
    d['resumen'] = resumen_producto(d)
    return d


# ── Visitas (API de ML) ──────────────────────────────────────────────────────

_cache: dict = {}
_cache_lock = threading.Lock()


def _cacheado(clave, ttl, fn):
    with _cache_lock:
        hit = _cache.get(clave)
        if hit and time.time() - hit[0] < ttl:
            return hit[1]
    valor = fn()
    with _cache_lock:
        _cache[clave] = (time.time(), valor)
    return valor


def _serie_visitas(client, path: str, desde: date, hasta: date) -> dict:
    """{AAAA-MM-DD: visitas}. ML acepta ventanas cortas: se pide de a 60 días."""
    out = {}
    fin = hasta
    while fin >= desde:
        n = min(60, (fin - desde).days + 1)
        data = client._get(path, {'last': n, 'unit': 'day', 'ending': fin.isoformat()}) or {}
        for r in data.get('results') or []:
            d = (r.get('date') or '')[:10]
            if d:
                out[d] = int(r.get('total') or 0)
        fin -= timedelta(days=n)
    return out


def visitas_cuenta(client, alias: str, desde: date, hasta: date) -> dict:
    uid = client.account.user_id or (client.get_me() or {}).get('id')
    return _cacheado(('vc', alias, desde, hasta), 1800,
                     lambda: _serie_visitas(client, f'/users/{uid}/items_visits/time_window', desde, hasta))


def visitas_item(client, item_id: str, desde: date, hasta: date) -> int:
    serie = _cacheado(('vi', item_id, desde, hasta), 1800,
                      lambda: _serie_visitas(client, f'/items/{item_id}/visits/time_window', desde, hasta))
    return sum(serie.values())


def reseñas_item(client, item_id: str) -> dict | None:
    def leer():
        data = client._get(f'/reviews/item/{item_id}', {'limit': 1}) or {}
        total = (data.get('paging') or {}).get('total') or 0
        prom = data.get('rating_average')
        return {'promedio': prom, 'cantidad': total} if total else None
    return _cacheado(('rv', item_id), 3600, leer)


def datos_items(client, alias: str, ids: list[str]) -> dict:
    """{item_id: {titulo, imagen, permalink}} en tandas de 20."""
    def leer(lote):
        out = {}
        for e in client._get('/items', {'ids': ','.join(lote),
                                        'attributes': 'id,title,secure_thumbnail,thumbnail,permalink'}) or []:
            b = e.get('body') or {}
            if b.get('id'):
                out[b['id']] = {'titulo': b.get('title'), 'permalink': b.get('permalink'),
                                'imagen': b.get('secure_thumbnail') or b.get('thumbnail')}
        return out
    res = {}
    for i in range(0, len(ids), 20):
        lote = tuple(sorted(ids[i:i + 20]))
        res.update(_cacheado(('it', alias, lote), 3600, lambda lote=lote: leer(list(lote))))
    return res


# ── Margen (Contabilidad → Productos) ────────────────────────────────────────

def margenes(desde: date, hasta: date, alias: str | None = None) -> dict:
    """{item_id: {ganancia, margen, sin_costo}}; {} si no se pudo calcular."""
    def calc():
        from modules import contabilidad_productos as cp
        res = cp.margen_por_producto(desde, hasta, alias)
        return {f['item_id']: {'ganancia': f['ganancia'], 'margen': f['margen'], 'sin_costo': f['sin_costo']}
                for f in res['filas'] if f.get('item_id')}
    try:
        return _cacheado(('mg', alias, desde, hasta), 600, calc)
    except Exception:
        return {}


# ── Ventas de hoy ────────────────────────────────────────────────────────────

_refresco: dict = {}
_refresco_lock = threading.Lock()
REFRESCO_CADA = 600   # segundos


def refrescar_ventas_de_hoy(aliases: list[str]) -> dict:
    """El job de las 05:30 deja el libro al día hasta ayer; esto trae las
    ventas de ayer y hoy (idempotente: upsert por order_id). Como mucho una vez
    cada 10 minutos, y nunca dos a la vez."""
    if not _refresco_lock.acquire(blocking=False):
        return {'ok': True, 'en_curso': True, 'actualizadas': []}
    try:
        from modules import contabilidad_import as imp
        hoy = hoy_ar()
        hechas, errores = [], []
        for a in aliases:
            if time.time() - _refresco.get(a, 0) < REFRESCO_CADA:
                continue
            try:
                imp.importar_ml_ordenes(a, hoy - timedelta(days=1), hoy)
                _refresco[a] = time.time()
                hechas.append(a)
            except Exception as e:
                errores.append(f'{a}: {str(e)[:200]}')
        if hechas:
            with _cache_lock:
                for k in [k for k in _cache if k[0] == 'mg']:
                    _cache.pop(k, None)
        return {'ok': True, 'actualizadas': hechas, 'errores': errores}
    finally:
        _refresco_lock.release()


# ── Preguntas y reclamos ─────────────────────────────────────────────────────

def urgencia(tipo: str, horas: float | None) -> str:
    """rojo: reclamo o más de 24 h · amarillo: más de 12 h · verde: reciente."""
    h = horas or 0
    if tipo == 'reclamo' or h > 24:
        return 'rojo'
    if h > 12:
        return 'amarillo'
    return 'verde'


_ORDEN_URG = {'rojo': 0, 'amarillo': 1, 'verde': 2}


def clave(tipo: str, alias: str, id_) -> str:
    return f'{tipo}:{alias}:{id_}'


def _horas_desde(iso: str | None, ahora: datetime) -> float | None:
    if not iso:
        return None
    try:
        t = datetime.fromisoformat(iso.replace('Z', '+00:00'))
    except ValueError:
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    return max(0.0, (ahora - t).total_seconds() / 3600)


def armar_pendientes(alias: str, preguntas: list[dict], reclamos: list[dict],
                     archivados: dict, apodos: dict | None = None,
                     ahora: datetime | None = None) -> list[dict]:
    """Normaliza preguntas y reclamos de una cuenta a filas de la lista,
    sin los archivados."""
    ahora = ahora or datetime.now(timezone.utc)
    apodos = apodos or {}
    out = []
    for q in preguntas:
        k = clave('pregunta', alias, q['id'])
        if k in archivados:
            continue
        h = q.get('horas_esperando')
        if h is None:
            h = _horas_desde(q.get('recibido'), ahora)
        out.append({'key': k, 'tipo': 'pregunta', 'alias': alias, 'id': q['id'],
                    'cliente': apodos.get(q.get('comprador_id')) or 'Comprador',
                    'texto': q.get('texto') or '', 'producto': q.get('producto') or '',
                    'item_id': q.get('item_id'), 'horas': h, 'urgencia': urgencia('pregunta', h),
                    'url': f'/preguntas/{alias}', 'cta': 'Responder'})
    for r in reclamos:
        if not r.get('me_toca'):
            continue   # le toca al comprador o a ML: no hay nada que hacer
        k = clave('reclamo', alias, r['id'])
        if k in archivados:
            continue
        h = _horas_desde(r.get('creado'), ahora)
        texto = r.get('descripcion') or r.get('titulo') or ''
        out.append({'key': k, 'tipo': 'reclamo', 'alias': alias, 'id': r['id'],
                    'cliente': r.get('comprador') or 'Comprador',
                    'texto': ' — '.join(x for x in (r.get('motivo'), texto) if x),
                    'producto': r.get('producto') or '', 'item_id': r.get('item_id'),
                    'horas': h, 'urgencia': urgencia('reclamo', h), 'vence': r.get('vence'),
                    'url': f'/reputacion/{alias}', 'cta': 'Atender'})
    return out


def ordenar_pendientes(filas: list[dict]) -> list[dict]:
    """Por urgencia y después por antigüedad (lo que más espera, primero)."""
    return sorted(filas, key=lambda x: (_ORDEN_URG[x['urgencia']], -(x['horas'] or 0)))


def archivados() -> dict:
    d = db_load(RESUELTOS_PATH)
    return d if isinstance(d, dict) else {}


def archivar(fila: dict) -> None:
    d = archivados()
    d[fila['key']] = {**{k: fila.get(k) for k in ('tipo', 'alias', 'id', 'cliente', 'texto', 'producto')},
                      'resuelto': datetime.now(AR).isoformat(timespec='seconds')}
    if len(d) > MAX_RESUELTOS:
        for k in sorted(d, key=lambda k: d[k].get('resuelto') or '')[:len(d) - MAX_RESUELTOS]:
            d.pop(k)
    db_save(RESUELTOS_PATH, d)


def desarchivar(key: str) -> bool:
    d = archivados()
    if key not in d:
        return False
    d.pop(key)
    db_save(RESUELTOS_PATH, d)
    return True


# ── Dólar ────────────────────────────────────────────────────────────────────
# Cotización del momento: dolarapi.com. Historial de cierres (para la variación
# contra el día anterior y la mini-curva): argentinadatos.com. Ambas gratis y
# sin clave; se cachean 15 min / 1 h para no pegarles en cada visita.

DOLAR_API = 'https://dolarapi.com/v1/dolares'
DOLAR_HIST = 'https://api.argentinadatos.com/v1/cotizaciones/dolares/{casa}'
CASAS = [('oficial', 'Oficial'), ('blue', 'Blue'), ('bolsa', 'MEP'),
         ('contadoconliqui', 'CCL'), ('tarjeta', 'Tarjeta'), ('mayorista', 'Mayorista')]
DIAS_CURVA = 30


def armar_dolar(actuales: list[dict], historiales: dict, hoy: date) -> list[dict]:
    """Una fila por casa: venta de ahora, variación contra el último cierre
    anterior a hoy y los últimos 30 cierres. Puro: testeable."""
    por_casa = {a.get('casa'): a for a in actuales or []}
    out = []
    for casa, nombre in CASAS:
        a = por_casa.get(casa)
        if not a or a.get('venta') is None:
            continue
        hist = sorted((h for h in historiales.get(casa) or [] if h.get('venta') is not None),
                      key=lambda h: h.get('fecha') or '')
        previos = [h for h in hist if (h.get('fecha') or '') < hoy.isoformat()]
        ant = previos[-1] if previos else None
        venta = float(a['venta'])
        out.append({
            'casa': casa, 'nombre': nombre, 'venta': venta,
            'compra': float(a['compra']) if a.get('compra') is not None else None,
            'actualizado': a.get('fechaActualizacion'),
            'anterior': float(ant['venta']) if ant else None, 'fecha_anterior': ant.get('fecha') if ant else None,
            'cambio': _cambio(venta, float(ant['venta'])) if ant else None,
            'curva': [{'fecha': h['fecha'], 'venta': float(h['venta'])} for h in hist[-DIAS_CURVA:]],
        })
    return out


def dolar() -> list[dict]:
    import requests

    def actual():
        r = requests.get(DOLAR_API, timeout=10)
        r.raise_for_status()
        return r.json()

    def historial(casa):
        try:
            r = requests.get(DOLAR_HIST.format(casa=casa), timeout=15)
            r.raise_for_status()
            return r.json()[-(DIAS_CURVA + 5):]
        except Exception:
            return []   # sin historial igual se muestra la cotización

    act = _cacheado(('usd',), 900, actual)
    hists = {casa: _cacheado(('usdh', casa, hoy_ar()), 3600, lambda casa=casa: historial(casa))
             for casa, _ in CASAS}
    return armar_dolar(act, hists, hoy_ar())


# ── Novedades de MercadoLibre para vendedores ────────────────────────────────
# GET /communications/notices: las comunicaciones vigentes que ML le manda a
# cada vendedor (alertas, lanzamientos, capacitaciones, publicidad), de la más
# nueva a la más vieja. Son por usuario: se piden con el token de cada cuenta.
# El formato se lee con tolerancia (nombres alternativos de campos) porque la
# doc no se pudo leer entera y un campo de más o de menos no puede romper.

CATEGORIAS = {'alert': 'Alerta', 'alerts': 'Alerta', 'alerta': 'Alerta',
              'launch': 'Lanzamiento', 'launches': 'Lanzamiento', 'lanzamiento': 'Lanzamiento',
              'training': 'Capacitación', 'trainings': 'Capacitación', 'events': 'Evento', 'event': 'Evento',
              'advertising': 'Publicidad', 'ads': 'Publicidad', 'publicidad': 'Publicidad'}


def _texto_plano(s) -> str:
    import html as _html
    import re as _re
    return _re.sub(r'\s+', ' ', _html.unescape(_re.sub(r'<[^>]+>', ' ', str(s or '')))).strip()


def _primero(d: dict, *claves):
    for k in claves:
        v = d.get(k)
        if v not in (None, '', [], {}):
            return v
    return None


def normalizar_novedad(n: dict, alias: str) -> dict | None:
    titulo = _texto_plano(_primero(n, 'label', 'title', 'titulo', 'subject'))
    texto = _texto_plano(_primero(n, 'description', 'text', 'body', 'message', 'content'))
    if not titulo and not texto:
        return None
    tags = n.get('tags') or []
    if isinstance(tags, (str, dict)):
        tags = [tags]
    nombres = []
    for t in tags:
        v = (t.get('type') or t.get('id') or t.get('name') or '') if isinstance(t, dict) else str(t)
        nombres.append(str(v).lower())
    for k in ('type', 'category', 'categoria'):
        if n.get(k):
            nombres.append(str(n[k]).lower())
    categoria = next((CATEGORIAS[x] for x in nombres if x in CATEGORIAS), 'Novedad')
    link = None
    acciones = n.get('actions') or []
    if isinstance(acciones, dict):
        acciones = [acciones]
    for a in acciones:
        if isinstance(a, dict):
            link = _primero(a, 'link', 'url', 'href', 'deeplink')
            if link:
                break
    link = link or _primero(n, 'link', 'url', 'permalink')
    if link and not str(link).startswith('https://'):
        link = None   # solo links web seguros
    fecha = _primero(n, 'from_date', 'date_created', 'start_date', 'created_at', 'date')
    return {'id': str(_primero(n, 'id', 'notice_id') or titulo[:60]), 'alias': alias,
            'titulo': titulo or texto[:90], 'texto': texto if titulo else '',
            'categoria': categoria, 'fecha': str(fecha)[:10] if fecha else None, 'link': link}


def novedades_cuenta(client, alias: str) -> list[dict]:
    def leer():
        data = client._get('/communications/notices', {'limit': 20, 'offset': 0}) or {}
        filas = data.get('results') if isinstance(data, dict) else data
        return [x for x in (normalizar_novedad(n, alias) for n in filas or [] if isinstance(n, dict)) if x]
    return _cacheado(('nov', alias), 1800, leer)


def juntar_novedades(por_cuenta: dict) -> list[dict]:
    """La misma novedad suele llegar a todas las cuentas: una sola fila, con
    las cuentas que la recibieron. Alertas primero, después por fecha."""
    unicas = {}
    for alias, filas in por_cuenta.items():
        for n in filas:
            k = (n['titulo'], n['texto'][:120])
            if k in unicas:
                unicas[k]['cuentas'].append(alias)
            else:
                unicas[k] = {**n, 'cuentas': [alias]}
    filas = sorted(unicas.values(), key=lambda n: n['fecha'] or '', reverse=True)
    return sorted(filas, key=lambda n: n['categoria'] != 'Alerta')   # estable: mantiene la fecha
