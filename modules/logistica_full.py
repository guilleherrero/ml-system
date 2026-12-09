"""
Logística Full: stock en los depósitos de Mercado Libre, rendimiento de cada
publicación Full y cuándo y cuánto reponer.

De dónde sale cada dato:
  - Publicaciones, precio, visitas, impresiones (solo de Product Ads) y ventas:
    lo mismo que Publicaciones Nuevo (modules.publicaciones_nuevo), con su caché.
  - Stock en Full: /inventories/{inventory_id}/stock/fulfillment (disponible y
    no disponible con su motivo: dañado, en revisión, perdido, retiro…).
  - En camino y recomendación oficial de ML: /marketplace/fbm/sellers/{id}/
    user-products/replenishment (stock total que incluye lo que espera arribo,
    ventas por semana con días sin stock, cantidad y plazo sugeridos por ML).
    Más los pedidos de reposición propios marcados como "enviado a Full".
  - Costo de Full (almacenamiento, antigüedad, retiros): libro de Contabilidad,
    rubro FULL_ML de los últimos 30 días, repartido por unidad vendida en Full.
    ML lo factura por cuenta, no por publicación.

Lo que viene de ML se guarda en db_storage y vale `refresco_horas` (6 h por
defecto); el scheduler diario lo vuelve a leer.
"""
from __future__ import annotations

import logging
import math
import os
import threading
import time
from collections import defaultdict
from datetime import date, datetime, timedelta

from core.db_storage import db_load, db_save
from core.ml_client import MLApiError

_logger = logging.getLogger(__name__)

# Rutas absolutas: db_storage usa la ruta como clave, y son las mismas que usaba
# la sección vieja "Stock y Full" (así se conservan la configuración y los pedidos).
_RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG_PATH = os.path.join(_RAIZ, 'config', 'full_config.json')
PEDIDOS_PATH = os.path.join(_RAIZ, 'data', 'full_pedidos_{}.json')
REPOSICION_PATH = os.path.join(_RAIZ, 'config', 'reposicion.json')
FULL_LOGISTICS = ('fulfillment', 'meli_fulfillment', 'self_service_fulfillment')
DEFAULTS = {
    'global_lead_days': 7,     # preparación + transporte + recepción en el depósito de ML
    'seguridad_dias': 5,
    'cobertura_dias': 30,      # días de venta que cubre cada envío
    'exceso_dias': 60,         # más cobertura que esto = exceso (paga almacenamiento)
    'refresco_horas': 6,
    'items': {},
}
MARGEN_MIN = 35.0
VIDA_MEDIA = 10                # días: las ventas de hace 10 días pesan la mitad que las de ayer
DIAS_VENTAS = 30
PRONTO_DIAS = 14
QUIEBRE_ALERTA_DIAS = 15
NO_DISPONIBLE = {
    'damaged': 'dañado', 'damage': 'dañado', 'lost': 'perdido', 'withdrawal': 'reservado para retiro',
    'internal_process': 'en revisión de calidad', 'transfer': 'en transferencia',
    'noFiscalCoverage': 'sin cobertura fiscal', 'no_fiscal_coverage': 'sin cobertura fiscal',
    'not_supported': 'no admitido',
}
URGENCIA_ML = {'URGENT': 'urgente', 'THIS_WEEK': 'esta semana', 'NEXT_WEEK': 'la semana que viene',
               'IN_TWO_WEEKS': 'en dos semanas', 'NO_URGENCY': 'sin urgencia',
               'NOT_REPLENISHMENT_NEEDED': 'no hace falta'}


def _safe(alias):
    return (alias or '').replace(' ', '_').replace('/', '-')


# ── Configuración ────────────────────────────────────────────────────────────

def config() -> dict:
    c = db_load(CONFIG_PATH) or {}
    return {**DEFAULTS, **{k: v for k, v in c.items() if v is not None}}


def guardar_config(datos: dict) -> dict:
    c = config()
    for k, (lo, hi) in {'global_lead_days': (1, 90), 'seguridad_dias': (0, 30), 'cobertura_dias': (7, 120),
                        'exceso_dias': (20, 365), 'refresco_horas': (1, 24)}.items():
        if k in datos:
            v = int(float(datos[k]))
            if not lo <= v <= hi:
                raise ValueError(f'{k} tiene que estar entre {lo} y {hi}.')
            c[k] = v
    if c['exceso_dias'] <= c['cobertura_dias']:
        raise ValueError('El exceso tiene que ser mayor que los días que cubre cada envío.')
    for iid, v in (datos.get('items') or {}).items():
        lead = (v or {}).get('lead_days')
        it = c['items'].setdefault(iid, {})
        if lead in (None, ''):
            it.pop('lead_days', None)
        else:
            it['lead_days'] = max(1, min(90, int(float(lead))))
    db_save(CONFIG_PATH, c)
    return c


def lead_de(cfg: dict, iid: str) -> int:
    return int((cfg.get('items') or {}).get(iid, {}).get('lead_days') or cfg['global_lead_days'])


# ── Lectura de ML ────────────────────────────────────────────────────────────

def inventario(client, ids_full: list[str]) -> dict:
    """{item_id: stock en Full} leyendo el inventory_id de cada publicación."""
    out = {}
    for iid in ids_full:
        try:
            it = client._get(f'/items/{iid}', {'attributes': 'id,available_quantity,inventory_id,user_product_id'}) or {}
        except MLApiError as e:
            _logger.warning('[full] %s: %s', iid, e)
            continue
        inv = it.get('inventory_id')
        fila = {'inv_id': inv, 'up': it.get('user_product_id'), 'publicada': int(it.get('available_quantity') or 0),
                'disponible': None, 'no_disponible': 0, 'detalle': {}, 'total': None}
        if inv:
            try:
                f = client._get(f'/inventories/{inv}/stock/fulfillment') or {}
                fila.update(disponible=int(f.get('available_quantity') or 0),
                            no_disponible=int(f.get('not_available_quantity') or 0),
                            total=int(f.get('total') or 0),
                            detalle={d.get('status'): int(d.get('quantity') or 0)
                                     for d in f.get('not_available_detail') or [] if d.get('quantity')})
            except MLApiError as e:
                _logger.warning('[full] stock de %s: %s', inv, e)
        out[iid] = fila
        time.sleep(0.15)
    return out


def reposicion_ml(client, uid) -> tuple[dict, str | None]:
    """{inventory_id: recomendación de ML} y un error legible si no se pudo leer."""
    out, offset = {}, 0
    while True:
        try:
            d = client._get(f'/marketplace/fbm/sellers/{uid}/user-products/replenishment',
                            {'country': 'AR', 'limit': 20, 'offset': offset}) or {}
        except MLApiError as e:
            return out, f'Mercado Libre no entregó su recomendación de reposición ({str(e)[:120]}).'
        for r in d.get('results') or []:
            ident = r.get('identifiers') or {}
            if not ident.get('inventory_id'):
                continue
            stock, rec, ventas = r.get('stock') or {}, r.get('recommendation') or {}, r.get('sales') or {}
            sq = rec.get('suggested_quantity') or {}
            out[ident['inventory_id']] = {
                'up': ident.get('user_product_id'),
                'total_stock': stock.get('total_stock'),
                'urgencia': stock.get('shipping_urgency'),
                'tipo': rec.get('recommendation_type'),
                'sugerida': sq.get('value') if sq.get('type') == 'exact' else sq.get('max') or sq.get('value'),
                'plazo': rec.get('replenishment_deadline'),
                'historial': [{'desde': h.get('start_date'), 'hasta': h.get('end_date'),
                               'unidades': h.get('units_sold') or 0, 'sin_stock': h.get('days_out_of_stock') or 0}
                              for h in ventas.get('sales_history') or []],
                'estrella': 'star_product' in ((r.get('product') or {}).get('tags') or []),
            }
        offset += 20
        if offset >= (d.get('paging') or {}).get('total', 0) or offset >= 2000:
            return out, None
        time.sleep(0.1)


def leer_de_ml(client, alias: str, ids_candidatos: list[str]) -> dict:
    client._ensure_token()
    uid = client.account.user_id or (client.get_me() or {}).get('id')
    previos = set(((db_load(_ruta(alias)) or {}).get('inventario') or {}).keys())
    ids = list(dict.fromkeys(list(ids_candidatos) + sorted(previos)))
    inv = inventario(client, ids)
    rep, error = reposicion_ml(client, uid)
    from modules import inicio_dashboard as ini
    return {'alias': alias, 'actualizado': datetime.now(ini.AR).isoformat(timespec='seconds'),
            'inventario': {k: v for k, v in inv.items() if v.get('inv_id')}, 'ml': rep, 'ml_error': error}


def _ruta(alias):
    return os.path.join(_RAIZ, 'data', f'logistica_full_{_safe(alias)}.json')


_locks: dict = defaultdict(threading.Lock)


def instantanea(client_fn, alias: str, ids_candidatos_fn, forzar: bool = False) -> dict:
    """Lo leído de ML: de db_storage si tiene menos de `refresco_horas`, si no de la API."""
    from modules import inicio_dashboard as ini
    horas = config()['refresco_horas']

    def vigente(s):
        try:
            return (datetime.now(ini.AR) - datetime.fromisoformat(s['actualizado'])).total_seconds() < horas * 3600
        except (KeyError, TypeError, ValueError):
            return False

    if not forzar:
        s = db_load(_ruta(alias))
        if s and vigente(s):
            return s
    with _locks[alias]:
        if not forzar:                       # otro hilo pudo haberlo leído mientras esperábamos
            s = db_load(_ruta(alias))
            if s and vigente(s):
                return s
        s = leer_de_ml(client_fn(), alias, ids_candidatos_fn())
        db_save(_ruta(alias), s)
        return s


# ── Cálculos (puros) ─────────────────────────────────────────────────────────

def ventas_diarias(ventas: list[dict]) -> dict:
    """{item_id: {date: unidades}} a partir de las ventas del libro."""
    out = defaultdict(lambda: defaultdict(int))
    for v in ventas:
        if v.get('item_id'):
            out[v['item_id']][date.fromisoformat(v['fecha'])] += int(v.get('cantidad') or 1)
    return out


def ritmo(diarias: dict, hoy: date, sin_stock_4s: int = 0) -> dict:
    """Ventas por día: promedio ponderado de los últimos 30 días (los recientes
    pesan más) y el de 14 y 30 días para el rango. Si ML informa días sin stock
    en las últimas 4 semanas, se descuentan: esos días no se vendía porque no había."""
    dias = [hoy - timedelta(days=k) for k in range(1, DIAS_VENTAS + 1)]
    pesos = [0.5 ** ((k - 1) / VIDA_MEDIA) for k in range(1, DIAS_VENTAS + 1)]
    ponderado = sum(p * diarias.get(d, 0) for p, d in zip(pesos, dias)) / sum(pesos)
    u14 = sum(diarias.get(d, 0) for d in dias[:14])
    u30 = sum(diarias.get(d, 0) for d in dias)
    sin_stock = max(0, min(int(sin_stock_4s or 0), 21))
    factor = 28 / (28 - sin_stock) if sin_stock else 1.0
    vals = [ponderado * factor, u14 / 14 * factor, u30 / 30 * factor]
    return {'diario': round(vals[0], 3), 'bajo': round(min(vals), 3), 'alto': round(max(vals), 3),
            'unidades_30': u30, 'unidades_14': u14, 'sin_stock_corregido': sin_stock}


def proyeccion(disponible: int, en_camino: int, r: dict, hoy: date, lead: int, cfg: dict) -> dict:
    """Cobertura, quiebre (con rango), fecha y cantidad de reposición y estado."""
    seg, cob, exc = cfg['seguridad_dias'], cfg['cobertura_dias'], cfg['exceso_dias']
    rate = r['diario']
    stock = disponible + en_camino
    p = {'dias': None, 'quiebre': None, 'quiebre_desde': None, 'quiebre_hasta': None, 'fecha_envio': None,
         'cantidad': 0, 'exceso_unidades': 0, 'aviso_exceso': None, 'estado': 'ok', 'alerta': None}
    if rate <= 0:
        p['estado'] = 'exceso' if disponible > 0 else 'sin_ventas'
        if disponible > 0:
            p['exceso_unidades'] = disponible
            p['alerta'] = f'No vendió en 30 días y tiene {disponible} unidades en Full: pagan almacenamiento sin moverse.'
        return p
    p['dias'] = round(disponible / rate, 1)
    dias_total = stock / rate
    p['quiebre'] = (hoy + timedelta(days=math.floor(dias_total))).isoformat()
    p['quiebre_desde'] = (hoy + timedelta(days=math.floor(stock / r['alto']))).isoformat() if r['alto'] > 0 else p['quiebre']
    p['quiebre_hasta'] = (hoy + timedelta(days=math.floor(stock / r['bajo']))).isoformat() if r['bajo'] > 0 else None
    envio = hoy + timedelta(days=math.floor(dias_total) - lead - seg)
    p['fecha_envio'] = envio.isoformat()
    hasta_envio = max(0, (envio - hoy).days)
    p['cantidad'] = max(0, math.ceil(rate * (hasta_envio + lead + cob) - stock))
    if (stock + p['cantidad']) / rate > exc:
        p['aviso_exceso'] = (f'Con {p["cantidad"]} unidades quedarían {round((stock + p["cantidad"]) / rate)} días de stock: '
                             f'más de {exc} días genera costos de almacenamiento.')
    if disponible <= 0 or envio <= hoy:
        p['estado'] = 'reponer_ya'
    elif envio <= hoy + timedelta(days=PRONTO_DIAS):
        p['estado'] = 'reponer_pronto'
    elif disponible / rate > exc:
        p['estado'] = 'exceso'
        p['exceso_unidades'] = math.floor(disponible - rate * exc)
        p['cantidad'] = 0
        p['alerta'] = (f'Tiene {round(disponible / rate)} días de stock en Full (más de {exc}): '
                       f'unas {p["exceso_unidades"]} unidades sobran y pagan almacenamiento.')
    if p['estado'] in ('reponer_ya', 'reponer_pronto'):
        f = lambda s: date.fromisoformat(s).strftime('%d/%m')
        if envio <= hoy:
            p['alerta'] = (f'🔴 Enviá stock ya: te quedás sin stock el {f(p["quiebre"])}.' if disponible > 0
                           else '🔴 Sin stock disponible en Full: enviá stock ya.')
        else:
            p['alerta'] = f'🔴 Enviá stock antes del {f(p["fecha_envio"])} o te quedás sin stock el {f(p["quiebre"])}.'
    return p


def serie_stock(disponible: int, rate: float, hoy: date, max_dias: int = 120) -> list[dict]:
    """Stock proyectado día a día hasta llegar a cero."""
    out, s, d = [], float(disponible), 0
    while d <= max_dias:
        out.append({'fecha': (hoy + timedelta(days=d)).isoformat(), 'stock': max(0, round(s, 1))})
        if s <= 0:
            break
        s -= rate
        d += 1
    return out


def rendimiento(f: dict, medias: dict) -> dict:
    """🟢 / 🟡 / 🔴 por conversión contra el promedio de la cuenta y ventas."""
    conv, vis, ventas = f.get('conversion'), f.get('visitas') or 0, f.get('ventas') or 0
    media = medias.get('conversion')
    if ventas == 0 and (f.get('disponible') or 0) > 0:
        return {'color': 'rojo', 'texto': 'Bajo rendimiento: tiene stock y no vendió en 30 días'}
    if vis >= 30 and media and conv is not None and conv < media * 0.5:
        return {'color': 'rojo', 'texto': 'Bajo rendimiento: convierte menos de la mitad del promedio'}
    if media and conv is not None and conv >= media and ventas > 0:
        return {'color': 'verde', 'texto': 'Funciona bien'}
    return {'color': 'amarillo', 'texto': 'Atención: por debajo del promedio de la cuenta'}


def _pct(x, d=1):
    return f'{x:.{d}f}'.replace('.', ',') + ' %'


def por_que(f: dict, medias: dict, catalogo: str | None = None, sin_stock_6s: int = 0) -> dict:
    """Resumen breve basado en datos y en qué paso se corta el embudo."""
    frases, corte = [], None
    conv, media = f.get('conversion'), medias.get('conversion')
    vis, imp, ctr = f.get('visitas') or 0, f.get('impresiones'), f.get('ctr')
    if conv is not None and media:
        rel = 'parecido al' if abs(conv - media) <= media * 0.1 else 'más que el' if conv > media else 'menos que el'
        frases.append(f'Convierte {_pct(conv)} de las visitas ({rel} promedio de tus publicaciones, {_pct(media)}).')
    elif vis == 0:
        frases.append('No tuvo visitas en los últimos 30 días.')
    if imp and ctr is not None and medias.get('ctr') and imp >= 500 and ctr < medias['ctr'] * 0.6:
        corte = 'clics'
        frases.append(f'Muchas impresiones de publicidad ({imp:,}'.replace(',', '.') + f') y pocos clics ({_pct(ctr, 2)}): '
                      'revisá la foto principal, el título y el precio que se ve en la búsqueda.')
    elif vis >= 30 and conv is not None and media and conv < media * 0.5:
        corte = 'ventas'
        frases.append('Muchas visitas y pocas ventas: el problema está en el precio, la descripción o la competencia.')
    elif vis < 30 and (f.get('disponible') or 0) > 0:
        corte = 'visitas'
        frases.append('Le llegan pocas visitas: le falta exposición (título con las palabras que busca la gente o publicidad).')
    if catalogo:
        frases.append(catalogo)
    if sin_stock_6s:
        frases.append(f'Estuvo {sin_stock_6s} días sin stock en Full en las últimas 6 semanas: ahí perdió ventas.')
    if not corte and f.get('ventas'):
        frases.append('El envío Full le da entrega rápida y más visibilidad en la búsqueda.')
    return {'texto': ' '.join(frases[:3]), 'corte': corte}


def estacionalidad(hoy: date, horizonte: int) -> str | None:
    from modules.calendario_comercial import proximas_fechas
    for ev in proximas_fechas(hoy, 6):
        if ev['dias'] <= horizonte:
            cuando = 'hoy' if ev['dias'] == 0 else f'en {ev["dias"]} días'
            return (f'{ev["nombre"]} es {cuando} ({ev["fecha"].strftime("%d/%m")}): las ventas pueden acelerarse '
                    'y el stock durar menos de lo proyectado.')
    return None


def costo_full(alias: str, desde: date, hasta: date, unidades_full: int) -> dict:
    """Cargos de Full de la facturación (rubro FULL_ML) repartidos por unidad vendida en Full."""
    try:
        from web.db import session_scope
        from web.models_contabilidad import Movimiento, Rubro
        with session_scope() as s:
            total = sum(float(m) for (m,) in s.query(Movimiento.monto).join(Rubro, Movimiento.rubro_id == Rubro.id)
                        .filter(Rubro.codigo == 'FULL_ML', Movimiento.cuenta_alias == alias,
                                Movimiento.computable == True,  # noqa: E712
                                Movimiento.fecha >= datetime.combine(desde, datetime.min.time()),
                                Movimiento.fecha <= datetime.combine(hasta, datetime.max.time())))
    except Exception as e:
        _logger.warning('[full] costo Full: %r', e)
        return {'total': None, 'por_unidad': None}
    total = -total if total < 0 else total
    return {'total': round(total), 'por_unidad': round(total / unidades_full, 2) if unidades_full and total else 0.0}


# ── Armado de la pantalla ────────────────────────────────────────────────────

def _medias(filas: list[dict]) -> dict:
    vis = sum(f['visitas'] or 0 for f in filas)
    ped = sum(f['pedidos'] or 0 for f in filas if f.get('visitas'))
    imp = sum(f['impresiones'] or 0 for f in filas if f.get('impresiones'))
    cl = sum(f['clics'] or 0 for f in filas if f.get('impresiones'))
    return {'conversion': ped / vis * 100 if vis else None, 'ctr': cl / imp * 100 if imp else None}


def en_camino_pedidos(alias: str) -> dict:
    out = defaultdict(int)
    for p in (db_load(PEDIDOS_PATH.format(_safe(alias))) or {}).get('pedidos', []):
        if p.get('estado') == 'enviado_full':
            for it in p.get('items') or []:
                if it.get('item_id'):
                    out[it['item_id']] += int(it.get('unidades') or 0)
    return out


def armar(filas_pub: list[dict], inst: dict, ventas: list[dict], margenes: dict, costos: dict,
          alias: str, hoy: date, cfg: dict | None = None, costo_unit_full: float | None = None) -> dict:
    """Filas de Logística Full + resumen. Solo calcula: no lee de ML."""
    cfg = cfg or config()
    inv, ml = inst.get('inventario') or {}, inst.get('ml') or {}
    diarias = ventas_diarias(ventas)
    pedidos = en_camino_pedidos(alias)
    full = [f for f in filas_pub if f.get('full') or f['item_id'] in inv]
    medias = _medias(full) if full else {}
    filas = []
    for f in full:
        iid = f['item_id']
        st = inv.get(iid) or {}
        rec = ml.get(st.get('inv_id')) or {}
        disponible = st['disponible'] if st.get('disponible') is not None else int(f.get('stock') or 0)
        hist = rec.get('historial') or []
        sin4 = sum(h['sin_stock'] for h in hist[:4])
        en_camino_ml = max(0, int(rec['total_stock']) - (st.get('total') or 0)) if rec.get('total_stock') is not None else 0
        en_camino = max(en_camino_ml, pedidos.get(iid, 0))
        r = ritmo(diarias.get(iid, {}), hoy, sin4)
        lead = lead_de(cfg, iid)
        pr = proyeccion(disponible, en_camino, r, hoy, lead, cfg)
        m = margenes.get(iid) or {}
        ingresos = f.get('ingresos') or 0
        margen = None if m.get('sin_costo', True) else m.get('margen')
        margen_full = None
        if margen is not None and ingresos and costo_unit_full is not None:
            margen_full = round(((m.get('ganancia') or 0) - costo_unit_full * (f.get('ventas') or 0)) / ingresos * 100, 1)
        c = (costos.get(iid) or {}).get('costo')
        fila = {
            'item_id': iid, 'titulo': f['titulo'], 'imagen': (f.get('imagen') or '').replace('http://', 'https://'),
            'permalink': f.get('permalink'), 'precio': f.get('precio'), 'estado_pub': f.get('estado'),
            'catalogo': f.get('catalogo'),
            'disponible': disponible, 'en_camino': en_camino, 'no_disponible': st.get('no_disponible') or 0,
            'no_disponible_detalle': {NO_DISPONIBLE.get(k, k): v for k, v in (st.get('detalle') or {}).items()},
            'deposito_propio': max(0, (st.get('publicada') or 0) - disponible) if st else None,
            'ventas': f.get('ventas') or 0, 'pedidos': f.get('pedidos') or 0, 'ingresos': ingresos,
            'ritmo': r, 'visitas': f.get('visitas'), 'impresiones': f.get('impresiones'), 'clics': f.get('clics'),
            'conversion': f.get('conversion'),
            'ctr': (f['clics'] / f['impresiones'] * 100) if f.get('impresiones') and f.get('clics') is not None else None,
            'lead': lead, 'stock': pr, 'costo': c,
            'ml': {k: rec.get(k) for k in ('urgencia', 'tipo', 'sugerida', 'plazo', 'estrella')} if rec else None,
            'sin_stock_6s': sum(h['sin_stock'] for h in hist),
            'margen': margen, 'margen_full': margen_full,
        }
        fila['rendimiento'] = rendimiento(fila, medias)
        filas.append(fila)
    hoy15 = (hoy + timedelta(days=QUIEBRE_ALERTA_DIAS)).isoformat()
    envios = sorted(f['stock']['fecha_envio'] for f in filas
                    if f['stock']['estado'] in ('reponer_ya', 'reponer_pronto') and f['stock']['fecha_envio'])
    resumen = {
        'publicaciones': len(filas),
        'unidades': sum(f['disponible'] + f['no_disponible'] for f in filas),
        'valor_costo': round(sum((f['disponible'] + f['no_disponible']) * f['costo'] for f in filas if f['costo'])),
        'sin_costo': sum(1 for f in filas if not f['costo'] and (f['disponible'] + f['no_disponible'])),
        'reponer_ya': sum(1 for f in filas if f['stock']['estado'] == 'reponer_ya'),
        'reponer_pronto': sum(1 for f in filas if f['stock']['estado'] == 'reponer_pronto'),
        'sin_stock_15': sum(1 for f in filas if f['stock']['quiebre'] and f['stock']['quiebre'] <= hoy15),
        'exceso': sum(1 for f in filas if f['stock']['estado'] == 'exceso'),
        'proximo_envio': max(envios[0], hoy.isoformat()) if envios else None,
        'medias': medias,
    }
    return {'filas': filas, 'resumen': resumen}


ORDENES = {
    'ventas': lambda f: -f['ventas'],
    'dias': lambda f: f['stock']['dias'] if f['stock']['dias'] is not None else 1e9,
    'conversion': lambda f: -(f['conversion'] or 0),
    'ingresos': lambda f: -(f['ingresos'] or 0),
}


def ordenar_filtrar(filas: list[dict], orden: str = 'dias', rend: str = '', stock: str = '', q: str = '') -> list[dict]:
    q = (q or '').strip().lower().replace('-', '')
    out = [f for f in filas if (not rend or f['rendimiento']['color'] == rend)
           and (not stock or f['stock']['estado'] == stock)
           and (not q or q in f['titulo'].lower() or q in f['item_id'].lower())]
    return sorted(out, key=ORDENES.get(orden, ORDENES['dias']))


def candidatas(filas_pub: list[dict], margenes: dict, ids_full: set) -> list[dict]:
    """Publicaciones que NO están en Full y venden bien: convendría mandarlas."""
    out = []
    for f in filas_pub:
        if f.get('full') or f['item_id'] in ids_full or f.get('estado') != 'active' or not f.get('stock'):
            continue
        rate = (f.get('ventas') or 0) / 30
        if rate < 0.2:
            continue
        m = margenes.get(f['item_id']) or {}
        margen = None if m.get('sin_costo', True) else m.get('margen')
        razones = [f'{rate:.1f} ventas por día'.replace('.', ',')]
        if not f.get('envio_gratis'):
            razones.append('sin envío gratis: Full lo activa')
        if margen is not None:
            razones.append(f'margen {_pct(margen)}' + (' (deja lugar para el costo de Full)' if margen >= MARGEN_MIN
                                                       else ' (debajo del 35 %: el costo de Full lo baja más)'))
        score = rate * (1.3 if margen is not None and margen >= MARGEN_MIN else 1) * (1.2 if not f.get('envio_gratis') else 1)
        out.append({'item_id': f['item_id'], 'titulo': f['titulo'], 'imagen': f.get('imagen'), 'precio': f.get('precio'),
                    'stock': f.get('stock'), 'ritmo': round(rate, 2), 'margen': margen, 'permalink': f.get('permalink'),
                    'razones': razones, 'score': round(score, 3)})
    return sorted(out, key=lambda x: -x['score'])[:20]
