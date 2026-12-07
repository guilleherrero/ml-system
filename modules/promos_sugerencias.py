"""
Promociones: pestañas "Sugerencias" y "Resultados".

Sugerencias
  - Todas las promociones de ML a las que la cuenta está invitada (más el
    descuento propio, PRICE_DISCOUNT, que ML deja usar en cualquier
    publicación) y, para cada una, a qué publicaciones conviene sumarla.
  - Margen con el precio CON descuento y los cargos reales de ML (comisión,
    cargo fijo, envío, impuestos: el mismo modelo que Cambios y Monitoreo).
    Si ML pone parte del descuento, se cuenta solo la parte que pagamos.
    Nada que deje menos de 35 % se sugiere: se muestra en gris con el motivo.
  - Combinada: subir el precio de lista (solo si estamos debajo de la
    competencia y el precio nuevo no queda como el más caro) y, después de
    DIAS_ESPERA_SUBA días con el precio estable, aplicar un descuento propio.
    ML saca solo los descuentos si se sube el precio y rechaza los que no
    son "creíbles" frente al precio histórico (error_credibility_price): por
    eso las dos etapas y la espera.
  - Proyección en 3 escenarios contra "sin promoción" y punto de equilibrio.
    La respuesta de las ventas al descuento (elasticidad) arranca en un valor
    prudente y se corrige con lo que midieron las promos ya terminadas.

Resultados
  - Antes / durante / después con datos reales (ventas y ganancia del libro de
    Contabilidad, visitas de ML, impresiones de Product Ads), proyección contra
    real, gráfico diario y veredicto. Se recalcula cada 6 h.
"""
from __future__ import annotations

import hashlib
import logging
import statistics
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta

from core.db_storage import db_load, db_save
from core.ml_client import MLApiError
from modules import cambios_monitoreo as cm
from modules import inicio_dashboard as ini
from modules import precio_motor as pm
from modules import promociones as promo

_logger = logging.getLogger(__name__)

MARGEN_MIN = cm.MARGEN_MIN
VIGENCIA = 6 * 3600
DIAS_ESPERA_SUBA = 7         # días con el precio nuevo antes de la promo de una combinada
DIAS_DESCUENTO_PROPIO = 7    # duración sugerida del descuento propio (ML permite hasta 14)
DESCUENTOS_PROPIOS = (25, 20, 15, 10, 5)   # % que se prueban para el descuento propio
SUBA_MIN = 0.08              # una suba menor no justifica el plan combinado
DIAS_POSPONER = 7
DIAS_PRONTO = 7
MAX_CANDIDATOS = 500         # por promoción

# Cuánto suben las ventas por cada punto de descuento: +25 % de ventas con 10 %
# de descuento en el escenario esperado. Se ajusta con las promos medidas.
ELASTICIDAD_DEF = 2.5
PESO_DEF = 3                 # cuántas promos "vale" el valor por defecto al promediar
ESCENARIOS = {'pesimista': 0.4, 'esperado': 1.0, 'optimista': 1.8}

DESCUENTO_PROPIO = {'id': 'PRICE_DISCOUNT', 'type': 'PRICE_DISCOUNT', 'name': 'Descuento propio',
                    'status': 'started', 'propia': True}

_locks: dict = defaultdict(threading.Lock)
_progreso: dict = {}


def _safe(alias):
    return (alias or '').replace(' ', '_').replace('/', '-')


def _ruta_snap(alias):
    return f'data/promos_sugerencias_{_safe(alias)}.json'


def _ruta_registro(alias):
    return f'data/promos_registro_{_safe(alias)}.json'


def _ruta_metricas(alias):
    return f'data/promos_metricas_{_safe(alias)}.json'


def _pct(v) -> str:
    return '—' if v is None else f'{v * 100:.0f} %'


def _plata(v) -> str:
    return '—' if v is None else '$ ' + f'{round(v):,}'.replace(',', '.')


def _id(*partes) -> str:
    return hashlib.sha1('|'.join(str(p) for p in partes).encode()).hexdigest()[:12]


# ── Proyección ───────────────────────────────────────────────────────────────

def proyectar(base_dia: float, dias: int, descuento: float, precio_lista: float, precio_promo: float,
              gan_lista: float, gan_promo: float, elasticidad: float = ELASTICIDAD_DEF,
              confianza: str = 'media') -> dict:
    """Ventas, ingresos y ganancia de la promo en 3 escenarios contra no hacer nada.
    descuento: fracción que ve el comprador. gan_*: ganancia por unidad."""
    base = max(base_dia, 0) * max(dias, 1)
    out = {'dias': dias, 'confianza': confianza, 'elasticidad': round(elasticidad, 2),
           'sin': {'ventas': round(base, 1), 'ingresos': round(base * precio_lista),
                   'ganancia': round(base * gan_lista)}}
    for nombre, mult in ESCENARIOS.items():
        v = base * (1 + elasticidad * mult * descuento)
        out[nombre] = {'ventas': round(v, 1), 'ingresos': round(v * precio_promo), 'ganancia': round(v * gan_promo)}
    if gan_promo > 0:
        necesarias = out['sin']['ganancia'] / gan_promo
        extra = max(0.0, necesarias - base)
        out['equilibrio'] = {'ventas': round(necesarias, 1), 'extra': round(extra, 1),
                             'extra_pct': (extra / base) if base else None}
    else:
        out['equilibrio'] = None
    out['ganancia_extra'] = out['esperado']['ganancia'] - out['sin']['ganancia']
    return out


def elasticidad(registro_: dict, metricas: dict, tipo: str, item_id: str | None = None) -> float:
    """Valor por defecto corregido con lo que midieron las promos terminadas.
    Las del mismo producto pesan el doble."""
    obs = []
    for p in registro_.get('promos') or []:
        e = ((metricas.get(p['id']) or {}).get('elasticidad_obs'))
        if e is None or p.get('promo', {}).get('tipo') != tipo and p.get('item_id') != item_id:
            continue
        obs += [e, e] if p.get('item_id') == item_id else [e]
    if not obs:
        return ELASTICIDAD_DEF
    e = (sum(obs) + ELASTICIDAD_DEF * PESO_DEF) / (len(obs) + PESO_DEF)
    return max(0.0, min(e, 10.0))


# ── Motivos ──────────────────────────────────────────────────────────────────

def motivos(ctx: dict, margen_promo: float, meli_pct, seller_pct) -> list[str]:
    """1 o 2 razones con datos, de la más fuerte a la más débil."""
    out = []
    if meli_pct:
        out.append(f'ML pone {meli_pct:g} de los {meli_pct + (seller_pct or 0):g} puntos de descuento: '
                   f'vos resignás solo {seller_pct or 0:g} %.')
    vis, conv, conv_cta = ctx.get('visitas_30d') or 0, ctx.get('conversion'), ctx.get('conversion_cuenta')
    if vis >= 100 and conv is not None and conv_cta and conv < 0.6 * conv_cta:
        out.append(f'Muchas visitas ({vis} en 30 días) y baja conversión ({conv * 100:.1f} % contra '
                   f'{conv_cta * 100:.1f} % de la cuenta): el descuento puede destrabar ventas.')
    elif vis >= 30 and not ctx.get('unidades_30d'):
        out.append(f'Tiene {vis} visitas en 30 días y ninguna venta: el precio puede ser la traba.')
    dias_stock = ctx.get('dias_stock')
    if dias_stock and dias_stock > 60:
        out.append(f'Stock para {dias_stock:.0f} días al ritmo actual: la promo ayuda a rotarlo.')
    if margen_promo >= 0.45:
        out.append(f'Aun con el descuento te queda {_pct(margen_promo)} de margen.')
    if not out:
        out.append(f'Califica y mantiene {_pct(margen_promo)} de margen.')
    return out[:2]


# ── Evaluación de una promoción para una publicación ─────────────────────────

def evaluar(ctx: dict, promo_: dict, cand: dict, elast: float, hoy: date) -> dict | None:
    """Una sugerencia (o una en gris con el motivo). ctx: datos de la
    publicación (precio, costo, tarifa, ventas, visitas, ...)."""
    tipo = promo_['type']
    modo = promo.tipo_info(tipo)['modo']
    if modo == 'no_soportado':
        return None
    original = float(cand.get('original_price') or ctx['precio'])
    t, costo = ctx.get('tarifa'), ctx.get('costo')
    meli, seller = cand.get('meli_percentage'), cand.get('seller_percentage')
    if modo == 'aceptar':
        precios = [float(cand.get('price') or 0)]
    else:
        precios = sorted({float(x) for x in (cand.get('max_discounted_price'), cand.get('suggested_discounted_price'))
                          if x}, reverse=True)
        if not precios and cand.get('price') and float(cand['price']) < original:
            precios = [float(cand['price'])]
    precios = [p for p in precios if 0 < p < original]
    if not precios:
        return None
    inicio, fin = _fechas_promo(promo_, cand, hoy)
    dias = max(1, (fin - inicio).days + 1)
    base = {'item_id': ctx['item_id'], 'titulo': ctx['titulo'], 'imagen': ctx.get('imagen'),
            'permalink': ctx.get('permalink'), 'tipo': 'promo',
            'promo': {'id': promo_.get('id'), 'tipo': tipo, 'tipo_nombre': promo.tipo_info(tipo)['nombre'],
                      'nombre': promo_.get('name') or promo.tipo_info(tipo)['nombre'], 'modo': modo,
                      'inicio': inicio.isoformat(), 'fin': fin.isoformat()},
            'original': original, 'meli_pct': meli, 'seller_pct': seller,
            'offer_id': cand.get('offer_id') or cand.get('ref_id'),
            'start_date': cand.get('start_date'), 'finish_date': cand.get('finish_date'),
            'stock_min': (cand.get('stock') or {}).get('min'), 'stock_max': (cand.get('stock') or {}).get('max'),
            'margen_lista': cm.margen(original, costo, t) if t else None}
    if costo is None or t is None:
        return {**base, 'id': _id(ctx['item_id'], promo_.get('id'), precios[0]), 'deal': precios[0],
                'descuento': 1 - precios[0] / original, 'cumple': False,
                'gris': 'Falta el costo del producto: no se puede asegurar el 35 %.' if costo is None
                else 'ML no devolvió las comisiones de esta publicación.'}
    mejor, peor = None, None
    for deal in precios:
        # Co-fondeada: el comprador paga `deal`, a nosotros nos queda lista menos NUESTRO %
        efectivo = original * (1 - float(seller) / 100) if seller is not None else deal
        m = cm.margen(efectivo, costo, t)
        desc = 1 - deal / original
        if m is None or m < MARGEN_MIN - 1e-9:
            if peor is None or (m or -1) > (peor[1] or -1):
                peor = (deal, m, desc)
            continue
        pr = proyectar(ctx['base_dia'], dias, desc, original, deal, cm.ganancia(original, costo, t),
                       cm.ganancia(efectivo, costo, t), elast, ctx['confianza'])
        if mejor is None or pr['esperado']['ganancia'] > mejor[3]['esperado']['ganancia']:
            mejor = (deal, m, desc, pr, efectivo)
    if not mejor:
        deal, m, desc = peor
        return {**base, 'id': _id(ctx['item_id'], promo_.get('id'), deal), 'deal': deal, 'descuento': desc,
                'margen_promo': m, 'cumple': False,
                'gris': f'Margen quedaría en {_pct(m)}' if m is not None else 'No deja margen.'}
    deal, m, desc, pr, efectivo = mejor
    return {**base, 'id': _id(ctx['item_id'], promo_.get('id'), deal), 'deal': deal, 'descuento': desc,
            'precio_efectivo': efectivo, 'margen_promo': m, 'cumple': True,
            'motivos': motivos(ctx, m, meli, seller), 'proyeccion': pr,
            'resultado_proyectado': 'gana' if pr['ganancia_extra'] > 0 else 'pierde'}


def _fechas_promo(promo_: dict, cand: dict, hoy: date) -> tuple[date, date]:
    def d(x):
        try:
            return date.fromisoformat(str(x)[:10]) if x else None
        except ValueError:
            return None
    if promo_['type'] == 'PRICE_DISCOUNT':
        return hoy, hoy + timedelta(days=DIAS_DESCUENTO_PROPIO - 1)
    ini_ = d(cand.get('start_date')) or d(promo_.get('start_date')) or hoy
    fin_ = d(cand.get('finish_date')) or d(promo_.get('finish_date')) or ini_ + timedelta(days=6)
    return max(ini_, hoy), max(fin_, max(ini_, hoy))


def descuento_propio(ctx: dict, elast: float, hoy: date) -> dict | None:
    """El descuento propio que más gana sin bajar del 35 % (5 a 25 %)."""
    cands = [{'price': pm.redondear_abajo(ctx['precio'] * (1 - d / 100), ctx['tarifa'].cargos)
              if ctx.get('tarifa') else round(ctx['precio'] * (1 - d / 100)),
              'original_price': ctx['precio']} for d in DESCUENTOS_PROPIOS]
    mejor = None
    for c in cands:
        c['max_discounted_price'] = c['price']
        s = evaluar(ctx, DESCUENTO_PROPIO, c, elast, hoy)
        if not s:
            continue
        if mejor is None or (s['cumple'] and (not mejor['cumple'] or
                             s['proyeccion']['esperado']['ganancia'] > mejor['proyeccion']['esperado']['ganancia'])):
            mejor = s
        elif not mejor['cumple'] and not s['cumple'] and (s.get('margen_promo') or -1) > (mejor.get('margen_promo') or -1):
            mejor = s
    return mejor


# ── Combinada: subir el precio de lista y después la promo ──────────────────

def combinada(ctx: dict, precios_comp: list[float], elast: float, hoy: date) -> dict | None:
    """Solo si estamos debajo de la competencia y el precio nuevo no queda
    como el más caro. Precio final con la promo: arriba del actual y con 35 %."""
    t, costo, actual = ctx.get('tarifa'), ctx.get('costo'), float(ctx['precio'])
    comp = sorted(p for p in precios_comp if p and p > 0)
    if not comp or t is None or costo is None:
        return None
    mediana, maximo = statistics.median(comp), comp[-1]
    if actual >= mediana:
        return None
    lista = float(pm.redondear_abajo(min(mediana, maximo - 1), t.cargos))
    if lista < actual * (1 + SUBA_MIN) or lista >= maximo:
        return None
    for d in range(30, 4, -1):           # el descuento más visible que deje el final arriba del actual
        final = float(pm.redondear_abajo(lista * (1 - d / 100), t.cargos))
        if final >= actual * 1.01 and (cm.margen(final, costo, t) or 0) >= MARGEN_MIN - 1e-9:
            break
    else:
        return None
    m0, m1, m2 = cm.margen(actual, costo, t), cm.margen(lista, costo, t), cm.margen(final, costo, t)
    desc = 1 - final / lista
    inicio = hoy + timedelta(days=DIAS_ESPERA_SUBA)
    # El comprador ve "−desc OFF" pero paga más que hoy: el cartel ayuda (se cuenta
    # a la mitad) y la suba real contra hoy resta.
    efecto = 0.5 * desc - (final / actual - 1)
    pr = proyectar(ctx['base_dia'], DIAS_DESCUENTO_PROPIO, efecto, actual, final,
                   cm.ganancia(actual, costo, t), cm.ganancia(final, costo, t), elast, ctx['confianza'])
    return {'id': _id(ctx['item_id'], 'combinada', lista, final), 'tipo': 'combinada', 'cumple': True,
            'item_id': ctx['item_id'], 'titulo': ctx['titulo'], 'imagen': ctx.get('imagen'),
            'permalink': ctx.get('permalink'),
            'promo': {'id': 'PRICE_DISCOUNT', 'tipo': 'PRICE_DISCOUNT', 'tipo_nombre': 'Subir precio + descuento propio',
                      'nombre': 'Subir precio + descuento propio', 'modo': 'precio',
                      'inicio': inicio.isoformat(), 'fin': (inicio + timedelta(days=DIAS_DESCUENTO_PROPIO - 1)).isoformat()},
            'original': actual, 'lista_nueva': lista, 'deal': final, 'descuento': desc,
            'margen_lista': m0, 'margen_suba': m1, 'margen_promo': m2,
            'competencia': {'min': comp[0], 'mediana': mediana, 'max': maximo, 'n': len(comp)},
            'plan': [{'paso': 1, 'que': f'Subir el precio a {_plata(lista)}', 'cuando': hoy.isoformat()},
                     {'paso': 2, 'que': f'Descuento de {desc * 100:.0f} % → {_plata(final)} por {DIAS_DESCUENTO_PROPIO} días',
                      'cuando': inicio.isoformat()}],
            'motivos': [f'Estás en {_plata(actual)} y la competencia en {_plata(comp[0])}–{_plata(maximo)} '
                        f'(mitad del mercado: {_plata(mediana)}). Con {_plata(lista)} seguís sin ser el más caro.',
                        f'Con el descuento el comprador paga {_plata(final)}, más que hoy: margen '
                        f'{_pct(m0)} → {_pct(m1)} → {_pct(m2)}.'],
            'proyeccion': pr, 'resultado_proyectado': 'gana' if pr['ganancia_extra'] > 0 else 'pierde'}


# ── Lectura de ML y armado de la pestaña ─────────────────────────────────────

def _contexto_items(client, alias: str) -> dict:
    from modules import costos
    from modules import publicaciones_nuevo as pn
    from web.duplicador_routes import _cargos
    uid = client.account.user_id or (client.get_me() or {}).get('id')
    ids = pn.ids_publicaciones(client, uid)
    items = []
    for i in range(0, len(ids), 20):
        for e in client._get('/items', {'ids': ','.join(ids[i:i + 20]), 'attributes': cm._ATRIBUTOS_ITEM}) or []:
            b = e.get('body') or {}
            if b.get('id') and b.get('status') == 'active':
                items.append(b)
    try:
        cst = costos.vigentes()
    except Exception:
        cst = {}
    hoy = ini.hoy_ar()
    unidades, pedidos = defaultdict(int), defaultdict(set)
    for v in ini.leer_ventas(hoy - timedelta(days=30), hoy - timedelta(days=1), alias):
        unidades[v['item_id']] += v['cantidad']
        pedidos[v['item_id']].add(v['order_id'])
    try:
        visitas = pn.visitas_items(client, [b['id'] for b in items], hoy - timedelta(days=30), hoy - timedelta(days=1))
    except Exception as e:
        _logger.warning('[promos] visitas: %r', e)
        visitas = {}
    tot_vis = sum(visitas.get(b['id'], 0) for b in items)
    tot_ped = sum(len(pedidos[b['id']]) for b in items)
    conv_cta = tot_ped / tot_vis if tot_vis else None
    cargos, _ = _cargos(alias, None)
    _progreso[alias] = {'hecho': 0, 'total': len(items)}

    def uno(b):
        try:
            iid = b['id']
            c = (cst.get(iid) or {}).get('costo')
            u, vis = unidades.get(iid, 0), visitas.get(iid, 0)
            base_dia, confianza = u / 30, 'media' if u >= 5 else 'baja'
            if not u and vis and conv_cta:
                base_dia = vis * conv_cta / 30
            ctx = {'item_id': iid, 'titulo': b.get('title') or iid, 'precio': float(b.get('price') or 0),
                   'imagen': b.get('secure_thumbnail') or b.get('thumbnail'), 'permalink': b.get('permalink'),
                   'costo': float(c) if c else None, 'unidades_30d': u, 'visitas_30d': vis,
                   'conversion': (len(pedidos[iid]) / vis) if vis else None, 'conversion_cuenta': conv_cta,
                   'stock': b.get('available_quantity'), 'base_dia': base_dia, 'confianza': confianza,
                   'dias_stock': (b.get('available_quantity') or 0) / (u / 30) if u else None,
                   'tarifa': cm._tarifa(client, b, cargos), 'catalog_product_id': b.get('catalog_product_id'),
                   'catalog_listing': b.get('catalog_listing'), 'condicion_nueva': _es_nuevo(b)}
            comp = cm._competencia(client, b, uid) if b.get('catalog_product_id') else None
            ctx['precios_comp'] = (comp or {}).get('precios') or []
            return ctx
        except Exception as e:
            _logger.warning('[promos] %s: %r', b.get('id'), e)
            return None
        finally:
            _progreso[alias]['hecho'] += 1

    with ThreadPoolExecutor(6) as pool:
        return {c['item_id']: c for c in pool.map(uno, items) if c}


def _es_nuevo(b) -> bool:
    for a in b.get('attributes') or []:
        if a.get('id') == 'ITEM_CONDITION':
            return a.get('value_id') == '2230284' or (a.get('value_name') or '').lower() == 'nuevo'
    return True


def leer_y_sugerir(client, alias: str) -> dict:
    client._ensure_token()
    hoy = ini.hoy_ar()
    ctxs = _contexto_items(client, alias)
    reg, mets = registro(alias), (db_load(_ruta_metricas(alias)) or {}).get('metricas') or {}
    promos = []
    try:
        promos = [p for p in promo.listar_promociones(client) if p.get('status') in ('started', 'pending')]
    except MLApiError as e:
        _logger.warning('[promos] lista: %s', e)
    adentro, sugs, resumen_promos = set(), [], []
    for p in promos:
        modo = promo.tipo_info(p.get('type'))['modo']
        fila = {'id': p.get('id'), 'tipo': p.get('type'), 'tipo_nombre': p.get('tipo_nombre'),
                'nombre': p.get('name') or p.get('tipo_nombre'), 'estado': p.get('status'),
                'inicio': (p.get('start_date') or '')[:10], 'fin': (p.get('finish_date') or '')[:10],
                'limite': (p.get('deadline_date') or '')[:10], 'gestionable': modo != 'no_soportado',
                'meli_pct': (p.get('benefits') or {}).get('meli_percent'),
                'seller_pct': (p.get('benefits') or {}).get('seller_percent'),
                'candidatos': 0, 'sugeridas': 0, 'descuento_min': None, 'descuento_max': None}
        resumen_promos.append(fila)
        if modo == 'no_soportado':
            continue
        try:
            for it in promo.items_de_promocion(client, p['id'], p['type'], 'started', max_items=MAX_CANDIDATOS):
                adentro.add(it.get('id'))
            cands = promo.items_de_promocion(client, p['id'], p['type'], 'candidate', max_items=MAX_CANDIDATOS)
            cands = [c for c in cands if c.get('id') in ctxs]
            if p['type'] in ('LIGHTNING', 'DOD'):
                promo.completar_limites(client, cands, p['type'])
        except (MLApiError, ValueError) as e:
            _logger.warning('[promos] candidatos %s: %s', p.get('id'), e)
            continue
        fila['candidatos'] = len(cands)
        descs = []
        for c in cands:
            ctx = ctxs[c['id']]
            s = evaluar(ctx, p, c, elasticidad(reg, mets, p['type'], ctx['item_id']), hoy)
            if s:
                sugs.append(s)
                descs.append(s['descuento'])
                fila['sugeridas'] += s['cumple']
        if descs:
            fila['descuento_min'], fila['descuento_max'] = min(descs), max(descs)
    # Descuento propio y combinada: publicaciones que no están ya en una promo
    propias = {'id': 'PRICE_DISCOUNT', 'tipo': 'PRICE_DISCOUNT', 'tipo_nombre': 'Descuento propio',
               'nombre': 'Descuento propio (lo armás vos)', 'estado': 'started', 'inicio': hoy.isoformat(),
               'fin': '', 'limite': '', 'gestionable': True, 'meli_pct': None, 'seller_pct': None,
               'candidatos': 0, 'sugeridas': 0, 'descuento_min': DESCUENTOS_PROPIOS[-1] / 100,
               'descuento_max': DESCUENTOS_PROPIOS[0] / 100, 'propia': True}
    for iid, ctx in ctxs.items():
        if iid in adentro or not ctx['condicion_nueva']:
            continue
        el = elasticidad(reg, mets, 'PRICE_DISCOUNT', iid)
        s = descuento_propio(ctx, el, hoy)
        if s:
            propias['candidatos'] += 1
            propias['sugeridas'] += s['cumple']
            sugs.append(s)
        k = combinada(ctx, ctx['precios_comp'], el, hoy)
        if k:
            sugs.append(k)
    resumen_promos.append(propias)
    return {'ts': time.time(), 'actualizado': cm.ahora_ar().isoformat(timespec='seconds'),
            'promos': resumen_promos, 'sugerencias': ordenar(sugs)}


def ordenar(sugs: list[dict]) -> list[dict]:
    return sorted(sugs, key=lambda s: (not s['cumple'], s.get('tipo') != 'combinada',
                                       -((s.get('proyeccion') or {}).get('ganancia_extra') or -1e12)))


def filtrar(sugs: list[dict], ocultas_: set, tipo: str = '', q: str = '', resultado: str = '') -> list[dict]:
    q = cm._norm(q)
    out = []
    for s in sugs:
        if s['id'] in ocultas_:
            continue
        if tipo and (s['promo']['tipo'] if s['tipo'] != 'combinada' else 'COMBINADA') != tipo:
            continue
        if q and q not in cm._norm(s['titulo'] + ' ' + s['item_id']):
            continue
        if resultado == 'gana' and s.get('resultado_proyectado') != 'gana':
            continue
        if resultado == 'pierde' and s.get('resultado_proyectado') != 'pierde':
            continue
        if resultado == 'no_cumple' and s['cumple']:
            continue
        out.append(s)
    return out


# ── Snapshot en segundo plano ────────────────────────────────────────────────

def snapshot(alias: str) -> dict | None:
    s = db_load(_ruta_snap(alias))
    return s if isinstance(s, dict) and s.get('sugerencias') is not None else None


def vencido(s: dict | None) -> bool:
    return not s or time.time() - float(s.get('ts') or 0) > VIGENCIA


def calculando(alias: str) -> dict | None:
    return _progreso.get(alias) if _locks[alias].locked() else None


def recalcular(client_fn, alias: str, esperar: bool = False) -> bool:
    lock = _locks[alias]
    if not lock.acquire(blocking=False):
        return False

    def correr():
        try:
            db_save(_ruta_snap(alias), leer_y_sugerir(client_fn(), alias))
            _progreso.pop(alias, None)
        except Exception as e:
            _logger.exception('[promos] sugerencias %s', alias)
            _progreso[alias] = {**_progreso.get(alias, {}), 'error': str(e), 'exc': e, 'ts_error': time.time()}
        finally:
            lock.release()

    if esperar:
        correr()
    else:
        threading.Thread(target=correr, daemon=True).start()
    return True


def _quitar_sugerencia(alias: str, sid: str) -> None:
    s = snapshot(alias)
    if s:
        s['sugerencias'] = [x for x in s['sugerencias'] if x['id'] != sid]
        db_save(_ruta_snap(alias), s)


def buscar(alias: str, sid: str) -> dict | None:
    return next((x for x in (snapshot(alias) or {}).get('sugerencias') or [] if x['id'] == sid), None)


# ── Registro: aplicadas, descartadas, pospuestas ─────────────────────────────

def registro(alias: str) -> dict:
    r = db_load(_ruta_registro(alias))
    r = r if isinstance(r, dict) else {}
    for k, v in (('promos', []), ('descartadas', {}), ('pospuestas', {})):
        r.setdefault(k, v)
    return r


def guardar_registro(alias: str, r: dict) -> None:
    db_save(_ruta_registro(alias), r)


def ocultas(r: dict, hoy: date | None = None) -> set:
    hoy = (hoy or ini.hoy_ar()).isoformat()
    return set(r['descartadas']) | {k for k, hasta in r['pospuestas'].items() if hasta > hoy}


def descartar(alias: str, sid: str) -> None:
    r = registro(alias)
    r['descartadas'][sid] = cm.ahora_ar().isoformat(timespec='seconds')
    guardar_registro(alias, r)


def posponer(alias: str, sid: str, dias: int = DIAS_POSPONER) -> str:
    r = registro(alias)
    hasta = (ini.hoy_ar() + timedelta(days=dias)).isoformat()
    r['pospuestas'][sid] = hasta
    guardar_registro(alias, r)
    return hasta


class NoSePuede(Exception):
    pass


def _ahora_iso():
    return cm.ahora_ar().isoformat(timespec='seconds')


def _margen_ahora(client, alias: str, item_id: str, precio: float) -> tuple[float | None, dict]:
    """Margen a `precio` con el costo vigente y los cargos de ML de hoy."""
    from modules import costos
    from web.duplicador_routes import _cargos
    it = client.get_item(item_id) or {}
    c = (costos.vigentes().get(item_id) or {}).get('costo')
    t = cm._tarifa(client, it, _cargos(alias, None)[0])
    if not c or not t:
        return None, it
    return cm.margen(precio, float(c), t), it


def aplicar(client, alias: str, sid: str, por: str) -> dict:
    """Suma la publicación a la promo en ML (la pantalla ya pidió confirmación)."""
    s = buscar(alias, sid)
    if not s or not s['cumple'] or s['tipo'] != 'promo':
        raise NoSePuede('Esa sugerencia ya no está. Actualizá la lista.')
    efectivo = s.get('precio_efectivo') or s['deal']
    m, it = _margen_ahora(client, alias, s['item_id'], efectivo)
    # En el descuento propio el precio con descuento sale del precio de hoy:
    # si cambió, la cuenta ya no vale. En las campañas de ML la referencia la fija ML.
    if s['promo']['tipo'] == 'PRICE_DISCOUNT' and abs(float(it.get('price') or 0) - s['original']) > 0.5:
        raise NoSePuede(f'El precio cambió a {_plata(float(it.get("price") or 0))}. Actualizá las sugerencias.')
    if m is None:
        raise NoSePuede('No se pudo verificar el margen (falta el costo o las comisiones de ML).')
    if m < MARGEN_MIN - 1e-9:
        raise NoSePuede(f'Con los cargos de hoy el margen quedaría en {_pct(m)}: no se aplica.')
    hoy = ini.hoy_ar()
    p = s['promo']
    try:
        body = promo.body_para_sumar(
            p['tipo'], p['id'], deal_price=s['deal'], stock=s.get('stock_min') or s.get('stock_max'),
            offer_id=s.get('offer_id'), desde=p['inicio'], hasta=p['fin'],
            start_date=s.get('start_date'), finish_date=s.get('finish_date'))
        promo.sumar_item(client, s['item_id'], body)
    except ValueError as e:
        raise NoSePuede(str(e))
    except MLApiError as e:
        raise NoSePuede('Mercado Libre no la aceptó: ' + promo.error_legible(e))
    entrada = {'id': _id(sid, _ahora_iso()), 'sugerencia': sid, 'tipo': 'promo', 'item_id': s['item_id'],
               'titulo': s['titulo'], 'imagen': s.get('imagen'), 'permalink': s.get('permalink'), 'promo': p,
               'original': s['original'], 'deal': s['deal'], 'descuento': s['descuento'],
               'margen_promo': m, 'meli_pct': s.get('meli_pct'), 'seller_pct': s.get('seller_pct'),
               'inicio': p['inicio'], 'fin': p['fin'], 'proyeccion': s['proyeccion'],
               'fecha': _ahora_iso(), 'dia_ref': max(date.fromisoformat(p['inicio']), hoy).isoformat(), 'por': por}
    r = registro(alias)
    r['promos'].insert(0, entrada)
    guardar_registro(alias, r)
    _quitar_sugerencia(alias, sid)
    return entrada


def aplicar_suba(client, alias: str, sid: str, por: str) -> dict:
    """Paso 1 de la combinada: sube el precio de lista (y el de sus variantes)."""
    s = buscar(alias, sid)
    if not s or s['tipo'] != 'combinada':
        raise NoSePuede('Esa sugerencia ya no está. Actualizá la lista.')
    m, it = _margen_ahora(client, alias, s['item_id'], s['deal'])
    actual = float(it.get('price') or 0)
    if abs(actual - s['original']) > 0.5:
        raise NoSePuede(f'El precio cambió a {_plata(actual)}. Actualizá las sugerencias.')
    if m is None or m < MARGEN_MIN - 1e-9:
        raise NoSePuede(f'El precio final con la promo dejaría {_pct(m)} de margen: no se aplica.')
    ids = cm._precio_familia(client, s['item_id']) or [s['item_id']]
    try:
        cm.escribir(client, 'precio', ids, s['lista_nueva'])
    except cm.NoSePuede as e:
        raise NoSePuede(str(e))
    hoy = ini.hoy_ar()
    fecha_promo = hoy + timedelta(days=DIAS_ESPERA_SUBA)
    entrada = {'id': _id(sid, _ahora_iso()), 'sugerencia': sid, 'tipo': 'combinada', 'item_id': s['item_id'],
               'items': ids, 'titulo': s['titulo'], 'imagen': s.get('imagen'), 'permalink': s.get('permalink'),
               'promo': {**s['promo'], 'inicio': fecha_promo.isoformat(),
                         'fin': (fecha_promo + timedelta(days=DIAS_DESCUENTO_PROPIO - 1)).isoformat()},
               'original': s['original'], 'lista_nueva': s['lista_nueva'], 'deal': s['deal'],
               'descuento': s['descuento'], 'margen_lista': s.get('margen_lista'), 'margen_suba': s.get('margen_suba'),
               'margen_promo': m, 'competencia': s.get('competencia'), 'proyeccion': s['proyeccion'],
               'suba': {'fecha': _ahora_iso(), 'dia': hoy.isoformat(), 'antes': s['original'],
                        'despues': s['lista_nueva'], 'por': por},
               'fecha_promo': fecha_promo.isoformat(), 'promo_aplicada': None,
               'inicio': fecha_promo.isoformat(), 'fin': (fecha_promo + timedelta(days=DIAS_DESCUENTO_PROPIO - 1)).isoformat(),
               'fecha': _ahora_iso(), 'dia_ref': hoy.isoformat(), 'por': por}
    r = registro(alias)
    r['promos'].insert(0, entrada)
    guardar_registro(alias, r)
    _quitar_sugerencia(alias, sid)
    return entrada


def aplicar_promo_combinada(client, alias: str, entrada_id: str, por: str) -> dict:
    """Paso 2: el descuento propio sobre el precio nuevo, cuando llega la fecha."""
    r = registro(alias)
    e = next((x for x in r['promos'] if x['id'] == entrada_id and x['tipo'] == 'combinada'), None)
    if not e:
        raise NoSePuede('No se encontró ese plan.')
    if e.get('promo_aplicada'):
        raise NoSePuede('La promo de este plan ya está aplicada.')
    hoy = ini.hoy_ar()
    if hoy < date.fromisoformat(e['fecha_promo']):
        raise NoSePuede(f'Todavía no: el precio nuevo tiene que estar estable hasta el {e["fecha_promo"]}.')
    m, it = _margen_ahora(client, alias, e['item_id'], e['deal'])
    actual = float(it.get('price') or 0)
    if abs(actual - e['lista_nueva']) > 0.5:
        raise NoSePuede(f'El precio ya no es {_plata(e["lista_nueva"])} (está en {_plata(actual)}): '
                        'la promo no sería creíble para ML. Revisá el plan.')
    if m is None or m < MARGEN_MIN - 1e-9:
        raise NoSePuede(f'Con los cargos de hoy el margen quedaría en {_pct(m)}: no se aplica.')
    desde, hasta = hoy, hoy + timedelta(days=DIAS_DESCUENTO_PROPIO - 1)
    body = promo.body_para_sumar('PRICE_DISCOUNT', None, deal_price=e['deal'],
                                 desde=desde.isoformat(), hasta=hasta.isoformat())
    try:
        for iid in e.get('items') or [e['item_id']]:
            promo.sumar_item(client, iid, body)
    except MLApiError as x:
        msg = promo.error_legible(x)
        if 'credib' in msg.lower():
            msg = ('ML todavía no toma el precio nuevo como referencia (dice que el descuento no es creíble). '
                   'Probá de nuevo en unos días.')
        raise NoSePuede('Mercado Libre no la aceptó: ' + msg)
    e.update(promo_aplicada={'fecha': _ahora_iso(), 'por': por}, inicio=desde.isoformat(), fin=hasta.isoformat(),
             margen_promo=m)
    e['promo'].update(inicio=desde.isoformat(), fin=hasta.isoformat())
    guardar_registro(alias, r)
    return e


def estado(e: dict, hoy: date) -> str:
    if e['tipo'] == 'combinada' and not e.get('promo_aplicada'):
        return 'lista' if hoy >= date.fromisoformat(e['fecha_promo']) else 'esperando'
    ini_, fin = date.fromisoformat(e['inicio']), date.fromisoformat(e['fin'])
    return 'programada' if hoy < ini_ else 'activa' if hoy <= fin else 'finalizada'


def recordatorios(alias: str) -> list[dict]:
    """Combinadas con la promo lista para aplicar (para el Inicio)."""
    hoy = ini.hoy_ar()
    return [e for e in registro(alias)['promos'] if e['tipo'] == 'combinada' and estado(e, hoy) == 'lista']


# ── Resultados ───────────────────────────────────────────────────────────────

def ventanas(e: dict, hoy: date) -> dict:
    """antes: N días previos a la referencia (la suba en las combinadas);
    durante: la promo hasta ayer; después: N días desde el fin (hasta ayer)."""
    ayer = hoy - timedelta(days=1)
    ref = date.fromisoformat(e['dia_ref'])
    ini_, fin = date.fromisoformat(e['inicio']), date.fromisoformat(e['fin'])
    n = min(max((fin - ini_).days + 1, 1), cm.VENTANA_MAX)
    w = {'n': n, 'antes': (ref - timedelta(days=n), ref - timedelta(days=1)), 'durante': None, 'despues': None}
    if (e['tipo'] != 'combinada' or e.get('promo_aplicada')) and ini_ <= ayer:
        w['durante'] = (ini_, min(fin, ayer))
        if fin < ayer:
            w['despues'] = (fin + timedelta(days=1), min(fin + timedelta(days=n), ayer))
    w['grafico'] = (w['antes'][0], max(ayer, w['antes'][1]))
    return w


def _dias(v):
    return (v[1] - v[0]).days + 1 if v else 0


def veredicto(antes: dict | None, durante: dict | None, dias_durante: int, est: str, dias_total: int) -> dict:
    if not durante or (est == 'activa' and dias_durante < min(DIAS_PRONTO, dias_total)):
        return {'estado': 'pronto', 'texto': 'Todavía es pronto'}
    if not antes:
        return {'estado': 'pronto', 'texto': 'Sin datos de antes para comparar'}
    clave = 'ganancia' if antes.get('ganancia') is not None and durante.get('ganancia') is not None else 'ingresos'
    a = (antes[clave] or 0) / max(antes['_dias'], 1)
    b = (durante[clave] or 0) / max(durante['_dias'], 1)
    que = 'la ganancia' if clave == 'ganancia' else 'los ingresos'
    if b >= a and (b > 0 or a == 0) and durante['unidades']:
        delta = (b - a) / a if a else None
        return {'estado': 'funciona', 'texto': f'Funcionó: {que} por día ' +
                (f'subió {_pct(delta)}' if delta is not None else 'pasó de 0 a ' + _plata(b))}
    delta = (b - a) / a if a else None
    return {'estado': 'no_funciona', 'texto': f'No funcionó: {que} por día ' +
            (f'bajó {_pct(-delta)}' if delta is not None and delta < 0 else 'no mejoró')}


def metricas_promo(client, token, alias: str, e: dict, hoy: date) -> dict:
    from modules import ads_analista
    w = ventanas(e, hoy)
    g0, g1 = w['grafico']
    ids = set(e.get('items') or [e['item_id']])
    ventas = [v for v in ini.leer_ventas(g0, g1, alias) if v['item_id'] in ids] if g1 >= g0 else []
    visitas = defaultdict(int)
    for iid in ids:
        try:
            for d, n in ini._serie_visitas(client, f'/items/{iid}/visits/time_window', g0, g1).items():
                visitas[d] += n
        except MLApiError as x:
            _logger.warning('[promos] visitas %s: %r', iid, x)
    marg = {}
    for v_ in filter(None, (w['antes'], w['durante'], w['despues'])):
        m = ini.margenes(v_[0], v_[1], alias)
        for iid in ids:
            x = m.get(iid) or {}
            d = v_[0]
            while d <= v_[1]:
                marg[(d.isoformat(), iid)] = None if x.get('sin_costo', True) or x.get('margen') is None else x['margen'] / 100
                d += timedelta(days=1)
    serie = cm.serie_diaria(ventas, visitas, marg)
    ayer = hoy - timedelta(days=1)
    tramos = {}
    for k in ('antes', 'durante', 'despues'):
        v_ = w[k]
        if not v_:
            tramos[k] = None
            continue
        t = cm.totales(serie, *v_)
        t['_dias'] = _dias(v_)
        t['desde'], t['hasta'] = v_[0].isoformat(), v_[1].isoformat()
        t['impresiones'] = None
        if token:
            try:
                datos = ads_analista.leer(token, dias=_dias(v_), atras=(ayer - v_[1]).days + 1)
                t['impresiones'] = sum(int(float((a.get('metrics') or {}).get('prints') or 0))
                                       for a in datos.get('anuncios') or [] if str(a.get('item_id')) in ids)
                if datos.get('error'):
                    t['impresiones'] = None
            except Exception:
                t['impresiones'] = None
        tramos[k] = t
    est = estado(e, hoy)
    dur = tramos['durante']
    ver = veredicto(tramos['antes'], dur, (dur or {}).get('_dias', 0), est, w['n'])
    proy = e.get('proyeccion') or {}
    contra = None
    if dur and proy.get('esperado'):
        frac = min(1.0, dur['_dias'] / max(proy.get('dias') or w['n'], 1))
        esperado = proy['esperado']['ventas'] * frac
        contra = {'proyectado': round(esperado, 1), 'real': dur['unidades'],
                  'delta': (dur['unidades'] - esperado) / esperado if esperado else None, 'parcial': frac < 1}
    el = None
    a_ = tramos['antes']
    if est == 'finalizada' and e['tipo'] == 'promo' and dur and a_ and a_['unidades'] and e.get('descuento'):
        u0, u1 = a_['unidades'] / a_['_dias'], dur['unidades'] / dur['_dias']
        el = max(0.0, (u1 / u0 - 1) / e['descuento'])
    dias = []
    d = g0
    while d <= g1:
        x = serie.get(d.isoformat()) or {}
        dias.append({'dia': d.isoformat(), 'visitas': x.get('visitas', 0), 'unidades': x.get('unidades', 0),
                     'ingresos': round(x.get('ingresos', 0))})
        d += timedelta(days=1)
    return {'estado': est, 'tramos': tramos, 'resultado': ver, 'contra_proyeccion': contra,
            'elasticidad_obs': el, 'serie': dias,
            'marcas': {'inicio': e['inicio'] if w['durante'] else None, 'fin': e['fin'] if w['durante'] else None,
                       'suba': (e.get('suba') or {}).get('dia')}}


def resultados(client_fn, alias: str, forzar: bool = False) -> dict:
    ruta = _ruta_metricas(alias)
    r = registro(alias)
    guardado = db_load(ruta)
    hoy = ini.hoy_ar()
    firma = [[e['id'], estado(e, hoy), bool(e.get('promo_aplicada'))] for e in r['promos']]
    if (not forzar and isinstance(guardado, dict) and guardado.get('firma') == firma
            and time.time() - float(guardado.get('ts') or 0) < VIGENCIA):
        return guardado
    client = client_fn() if r['promos'] else None
    token = getattr(getattr(client, 'account', None), 'access_token', None)
    metricas = {}
    for e in r['promos']:
        try:
            metricas[e['id']] = metricas_promo(client, token, alias, e, hoy)
        except Exception as x:
            _logger.warning('[promos] métricas %s: %r', e['id'], x)
            metricas[e['id']] = {'estado': estado(e, hoy), 'error': 'No se pudieron leer las métricas.'}
    out = {'ts': time.time(), 'actualizado': cm.ahora_ar().isoformat(timespec='seconds'), 'firma': firma,
           'metricas': metricas}
    db_save(ruta, out)
    return out


def resumen(promos: list[dict], metricas: dict) -> dict:
    est = [(metricas.get(e['id']) or {}) for e in promos]
    return {'total': len(promos),
            'activas': sum(1 for m in est if m.get('estado') == 'activa'),
            'funcionaron': sum(1 for m in est if (m.get('resultado') or {}).get('estado') == 'funciona'),
            'no_funcionaron': sum(1 for m in est if (m.get('resultado') or {}).get('estado') == 'no_funciona'),
            'pendientes': sum(1 for m in est if m.get('estado') == 'lista')}
