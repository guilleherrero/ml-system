"""
Margen real por producto de la operatoria ML, armado orden por orden.

Directo de cada venta (por order_id): venta, CMV, comisión, cargo fijo,
cuotas, envíos de ML, envío cobrado al comprador, cadete Flex, retenciones
de MP. Comisión aún no facturada: el sale_fee de la orden, igual que el
resumen.

Repartido, porque ML no lo informa por orden:
  - bonificación Flex de ML: entre las ventas Flex a cargo del vendedor.
  - IIBB/percepciones de ML: a la tasa real del período (las del resumen).
  - publicidad: el total facturado por ML, repartido según el gasto de
    Product Ads de cada publicación (si se pudo leer; si no, por ventas).

Los totales cierran con `contabilidad.resumen(..., solo_operatoria=True)`.
"""
import os
from collections import Counter, defaultdict
from datetime import date, datetime
from decimal import Decimal

from web.db import session_scope
from web.models_contabilidad import (
    ORIGEN_ML_BILLING, ORIGEN_ML_ORDER, ORIGEN_MP_PAYMENT, Movimiento, Rubro,
)
from modules import contabilidad as cont

CARGOS_ML = ('COM_ML', 'CARGO_FIJO', 'FIN_ML')
D0 = Decimal('0')


def _rango(desde, hasta):
    return (datetime.combine(desde, datetime.min.time()),
            datetime.combine(hasta, datetime.max.time()))


OBJETIVO_DEFECTO = Decimal('0.30')   # margen objetivo sobre la venta (lo cambia Guille en Diagnóstico)
_CONFIG = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                       'data', 'contabilidad_diagnostico.json')


def config() -> dict:
    from core.db_storage import db_load
    try:
        return db_load(_CONFIG) or {}
    except Exception:
        return {}


def guardar_config(datos: dict):
    from core.db_storage import db_save
    db_save(_CONFIG, datos)


def objetivo_guardado() -> Decimal:
    try:
        return Decimal(str(config().get('objetivo') or OBJETIVO_DEFECTO))
    except Exception:
        return OBJETIVO_DEFECTO


def _desglose(p: dict, antes_ads: Decimal, ganancia: Decimal, objetivo: Decimal = OBJETIVO_DEFECTO):
    """
    En qué se va cada peso de la venta de un producto (por unidad y % del
    precio) y qué habría que corregir para llegar al objetivo.

    Precio para el objetivo: lo que escala con el precio (comisión, cuotas,
    impuestos, publicidad) es un % fijo; lo demás (mercadería, cargo fijo,
    envíos, cadete) es un monto por unidad. P = fijo / (1 - %var - objetivo).
    Aproximado: el cargo fijo de ML cambia por tramos de precio.
    """
    v, u = p['ventas'], Decimal(p['unidades'] or 1)
    if not v:
        return [], {'diagnostico': [], 'precio_obj': None, 'precio_prom': None,
                    'ads_max_pct': None}
    envio_neto = p['envios_ml'] + p['envio_cobrado'] + p['bonif_flex']
    lineas = [
        ('Mercadería', p['cmv']),
        ('Comisión ML (estimada si ML todavía no la facturó)', p['comision']),
        ('Cargo fijo ML', p['cargo_fijo']),
        ('Cuotas sin interés', p['cuotas']),
        ('Cupones de descuento a tu cargo', p['cupones']),
        ('Envío (neto de lo que pagó el comprador y bonificó ML)', envio_neto),
        ('Cadete Flex', p['cadete']),
        ('Impuestos', p['impuestos']),
        ('Publicidad', p['ads']),
    ]
    sin_ads = [l for l in lineas if l[0] != 'Publicidad']
    desglose = [{'concepto': n, 'por_unidad': float(m / u), 'pct': float(-m / v * 100)}
                for n, m in lineas if m]

    # Sin la publicidad: es una decisión aparte (tiene su propio techo abajo).
    # Con ella adentro, un producto con 20% de ads pedía precios absurdos.
    var = -(p['comision'] + p['cuotas'] + p['cupones'] + p['impuestos']) / v
    fijo_u = -(p['cmv'] + p['cargo_fijo'] + envio_neto + p['cadete']) / u
    den = 1 - var - objetivo
    precio_obj = (fijo_u / den) if den > 0 else None
    precio_prom = v / u
    margen, m_antes = ganancia / v, antes_ads / v
    ads_pct = -p['ads'] / v
    ads_max = max(m_antes - objetivo, Decimal('0'))
    o = f'{objetivo * 100:.0f}%'

    diag = []
    if margen >= objetivo:
        diag.append(f'Llega al objetivo del {o}.')
    else:
        if m_antes >= objetivo:
            diag.append(f'La publicidad se lleva {ads_pct * 100:.1f}% de lo vendido; '
                        f'para quedar en {o} no puede pasar de {ads_max * 100:.1f}%.')
        else:
            if precio_obj:
                diag.append(f'Aun sin publicidad no llega al {o}: el precio tendría que '
                            f'ser ~${precio_obj:,.0f} (hoy promedia ${precio_prom:,.0f}).'
                            .replace(',', '.'))
            if p['ads']:
                diag.append(f'Y la publicidad ({ads_pct * 100:.1f}% de lo vendido) sale entera '
                            f'del margen: a este precio no hay lugar para pagarla.')
        mayor = max(sin_ads, key=lambda l: -l[1])
        diag.append(f'Lo que más pesa: {mayor[0].lower()} ({-mayor[1] / v * 100:.1f}% del precio).')
    return desglose, {'diagnostico': diag,
                      'precio_obj': float(precio_obj) if precio_obj else None,
                      'precio_prom': float(precio_prom),
                      'ads_max_pct': float(ads_max * 100)}


def _normalizar_anuncios(ads) -> list:
    """Acepta la lista de anuncios [{item_id, campana_id, campana, gasto}] o,
    por compatibilidad, {item_id: gasto} (cada uno como su propia campaña)."""
    if not ads:
        return []
    if isinstance(ads, dict):
        ads = [{'item_id': k, 'campana_id': k, 'campana': '', 'gasto': v} for k, v in ads.items()]
    out = []
    for a in ads:
        g = Decimal(str(a.get('gasto') or 0))
        if g:
            out.append({'item_id': str(a.get('item_id') or ''),
                        'campana_id': a.get('campana_id') or a.get('item_id'),
                        'campana': a.get('campana') or '', 'gasto': g})
    return out


def _anuncios_de_la_base(desde, hasta, cuenta_alias, res) -> list:
    """Consumo de Product Ads del rango guardado por el importador (origen
    ml_ads), con su campaña. Solo si el resumen ya usa consumo en ese rango;
    si no, [] y la publicidad (facturada) se reparte por ventas."""
    inicio = res.get('ads_por_consumo_desde')
    if not inicio or date.fromisoformat(inicio) > desde:
        return []
    d0, d1 = _rango(desde, hasta)
    with session_scope() as s:
        q = (s.query(Movimiento.item_id, Movimiento.raw, Movimiento.monto)
             .filter(Movimiento.origen == 'ml_ads', Movimiento.computable == True,  # noqa: E712
                     Movimiento.fecha >= d0, Movimiento.fecha <= d1))
        if cuenta_alias:
            q = q.filter(Movimiento.cuenta_alias.in_(cont.cuentas_de(s, cuenta_alias)))
        out = []
        for item, raw, monto in q.all():
            raw = raw if isinstance(raw, dict) else {}
            out.append({'item_id': item, 'campana_id': raw.get('campana_id') or item,
                        'campana': raw.get('campana') or '', 'gasto': -Decimal(str(monto or 0))})
        return out


def _fila_suelta(titulo: str, ads=D0, otro=D0, campana: str = '') -> dict:
    ads, otro = Decimal(str(ads)), Decimal(str(otro))
    return {'item_id': '', 'titulo': titulo, 'unidades': 0, 'ventas': 0.0, 'cmv': 0.0,
            'cargos_ml': 0.0, 'envios': 0.0, 'impuestos': 0.0, 'ads': float(ads),
            'antes_ads': float(otro), 'ganancia': float(ads + otro),
            'margen_antes_ads': None, 'margen': None, 'ads_pct': None,
            'margen_calc': None, 'sin_costo': False, 'roi': None, 'desglose': [],
            'diagnostico': [], 'precio_obj': None, 'precio_prom': None, 'ads_max_pct': None,
            'campana': campana}


def margen_por_producto(desde: date, hasta: date, cuenta_alias: str = None,
                        ads_por_item: dict = None, margen_calc: dict = None,
                        objetivo: Decimal = None) -> dict:
    """
    ads_por_item: anuncios de Product Ads del período (API de ML):
                  [{item_id, campana_id, campana, gasto}].
    margen_calc: {item_id: margen de la calculadora, fracción}.
    """
    obj = Decimal(str(objetivo)) if objetivo is not None else objetivo_guardado()
    res = cont.resumen(desde, hasta, cuenta_alias)
    por_rubro = {r['codigo']: Decimal(str(r['total'])) for r in res['por_rubro']}
    d0, d1 = _rango(desde, hasta)

    with session_scope() as s:
        codigo = {r.id: r.codigo for r in s.query(Rubro).all()}
        q = (s.query(Movimiento)
             .filter(Movimiento.origen == ORIGEN_ML_ORDER, Movimiento.subtipo == 'VENTA',
                     Movimiento.computable == True,  # noqa: E712
                     Movimiento.fecha >= d0, Movimiento.fecha <= d1))
        if cuenta_alias:
            q = q.filter(Movimiento.cuenta_alias.in_(cont.cuentas_de(s, cuenta_alias)))
        ventas = q.all()
        orden_item = {v.external_id: v.item_id or '(sin item)' for v in ventas}
        # Los cobros de envío de MP traen el id del ENVÍO, no de la orden
        for v in ventas:
            envio = (v.raw or {}).get('_envio') if isinstance(v.raw, dict) else None
            if envio and envio.get('id'):
                orden_item.setdefault(str(envio['id']), orden_item[v.external_id])

        prod = defaultdict(lambda: defaultdict(lambda: D0))
        titulo, flex_vendedor = {}, defaultdict(int)
        compradores = defaultdict(Counter)   # item -> {cuotas en que pagó: ventas}
        for v in ventas:
            p = prod[orden_item[v.external_id]]
            titulo.setdefault(orden_item[v.external_id], v.concepto)
            p['ventas'] += Decimal(str(v.monto or 0))
            p['unidades'] += v.cantidad or 1
            p['_sale_fee'] += Decimal(str(v.comision or 0))
            envio = (v.raw or {}).get('_envio') if isinstance(v.raw, dict) else None
            if envio and envio.get('logistica') == 'self_service' and not (envio.get('costo_comprador') or 0):
                flex_vendedor[orden_item[v.external_id]] += 1
            pagos = (v.raw or {}).get('payments') if isinstance(v.raw, dict) else None
            cuotas = max((int(x.get('installments') or 1) for x in (pagos or [])
                          if isinstance(x, dict) and x.get('status', 'approved') == 'approved'), default=1)
            compradores[orden_item[v.external_id]][cuotas] += 1

        # Todo lo que cuelga de esas órdenes, en tandas (límite de parámetros)
        ids = list(orden_item)   # órdenes y envíos
        facturada = set()
        for i in range(0, len(ids), 500):
            tanda = ids[i:i + 500]
            for m in (s.query(Movimiento)
                      .filter(Movimiento.order_id.in_(tanda),
                              Movimiento.computable == True)):  # noqa: E712
                item = orden_item.get(m.order_id)
                if item is None:
                    continue
                c = codigo.get(m.rubro_id)
                monto = Decimal(str(m.monto or 0))
                p = prod[item]
                if m.origen == 'cmv':
                    p['cmv'] += monto
                elif m.origen == 'flex':
                    p['cadete'] += monto
                elif m.origen == ORIGEN_ML_BILLING and c in CARGOS_ML:
                    p['cargos_ml'] += monto
                    p[{'COM_ML': 'comision', 'CARGO_FIJO': 'cargo_fijo',
                       'FIN_ML': 'cuotas'}[c]] += monto
                    if c == 'COM_ML':
                        facturada.add(m.order_id)
                elif m.origen == ORIGEN_ML_BILLING and c in ('ENVIO_ML', 'CANCEL', 'FULL_ML'):
                    p['envios_ml'] += monto
                    if c == 'ENVIO_ML':
                        p['_envio_ml_bill'] += monto
                elif c == 'ENVIO_COBRADO':
                    p['envio_cobrado'] += monto
                elif m.origen == ORIGEN_MP_PAYMENT and m.subtipo == 'RETENCION_MP':
                    p['ret_mp'] += monto
                elif c == 'CUPON_ML':
                    p['cargos_ml'] += monto
                    p['cupones'] += monto

        # Comisión todavía no facturada: sale_fee de cada orden sin COM
        for v in ventas:
            if v.external_id not in facturada and v.comision:
                prod[orden_item[v.external_id]]['cargos_ml'] -= Decimal(str(v.comision))
                prod[orden_item[v.external_id]]['comision'] -= Decimal(str(v.comision))

        ret_mp_total = sum((p['ret_mp'] for p in prod.values()), D0)

    total_ventas = sum((p['ventas'] for p in prod.values()), D0)

    # Impuestos de ML a la tasa real del período (los del resumen, sin las
    # retenciones de MP que ya van por orden)
    imp_ml = Decimal(str(res['totales']['impuestos'])) - ret_mp_total
    tasa_imp = (imp_ml / total_ventas) if total_ventas else D0

    # Bonificación Flex del período (MP, rubro ENVIO_ML) entre las Flex a cargo del vendedor
    envio_ml_resumen = por_rubro.get('ENVIO_ML', D0)
    envio_ml_ordenes = sum((p['_envio_ml_bill'] for p in prod.values()), D0)
    bonif = envio_ml_resumen - envio_ml_ordenes   # lo que no cuelga de órdenes
    n_flex = sum(flex_vendedor.values())

    # Publicidad. ML cobra por CAMPAÑA y una campaña junta varias
    # publicaciones: el clic en una puede terminar en venta de otra (las dos
    # fajas). Así que el gasto de cada campaña se reparte entre SUS
    # publicaciones que vendieron, según lo que vendió cada una. Antes se
    # repartía el total facturado solo entre las que vendieron, por su propio
    # gasto: un día con una sola venta, esa publicación se comía toda la
    # publicidad del día (faja 01/12: 157% de sus ventas).
    ads_total = por_rubro.get('ADS_ML', D0)
    if ads_por_item is None:
        ads_por_item = _anuncios_de_la_base(desde, hasta, cuenta_alias, res)
    anuncios = _normalizar_anuncios(ads_por_item)
    gasto_camp, nombre_camp, items_camp = defaultdict(lambda: D0), {}, defaultdict(set)
    for a in anuncios:
        gasto_camp[a['campana_id']] += a['gasto']
        nombre_camp[a['campana_id']] = a['campana']
        items_camp[a['campana_id']].add(a['item_id'])
    ads_item = defaultdict(lambda: D0)
    camp_sin_ventas = {}
    for cid, gasto in gasto_camp.items():
        vendieron = {i: prod[i]['ventas'] for i in items_camp[cid] if i in prod and prod[i]['ventas']}
        base = sum(vendieron.values(), D0)
        if not base:
            camp_sin_ventas[cid] = gasto
            continue
        for i, vta in vendieron.items():
            ads_item[i] += gasto * vta / base
    ads_api_total = sum(gasto_camp.values(), D0)
    if anuncios:
        ads_fuente = 'por consumo diario de cada campaña, repartida entre sus publicaciones que vendieron'
        # lo facturado por ML (signo -) contra lo registrado por la API (+)
        dif_ads = ads_total + ads_api_total
    else:
        ads_fuente = 'repartida por ventas (no se pudo leer Product Ads)'
        dif_ads = D0

    filas = []
    for item, p in prod.items():
        # tasa_imp ya es negativa (impuestos del resumen vienen con signo)
        p['impuestos'] = tasa_imp * p['ventas'] + p['ret_mp']
        p['bonif_flex'] = (bonif * flex_vendedor[item] / n_flex) if n_flex else D0
        if anuncios:
            p['ads'] = -ads_item.get(item, D0)
        else:
            p['ads'] = (ads_total * p['ventas'] / total_ventas) if total_ventas else D0
        antes_ads = (p['ventas'] + p['envio_cobrado'] + p['cmv'] + p['cargos_ml']
                     + p['envios_ml'] + p['cadete'] + p['bonif_flex'] + p['impuestos'])
        ganancia = antes_ads + p['ads']
        v = p['ventas']
        calc = (margen_calc or {}).get(item)
        desglose, diag = _desglose(p, antes_ads, ganancia, obj)
        filas.append({
            'item_id': item, 'titulo': titulo.get(item) or item,
            'unidades': int(p['unidades']), 'ventas': float(v),
            'cmv': float(p['cmv']), 'cargos_ml': float(p['cargos_ml']),
            'envios': float(p['envios_ml'] + p['envio_cobrado'] + p['cadete'] + p['bonif_flex']),
            'impuestos': float(p['impuestos']), 'ads': float(p['ads']),
            'antes_ads': float(antes_ads), 'ganancia': float(ganancia),
            'margen_antes_ads': float(antes_ads / v * 100) if v else None,
            'margen': float(ganancia / v * 100) if v else None,
            'ads_pct': float(-p['ads'] / v * 100) if v else None,
            'margen_calc': (calc * 100 if calc is not None and calc <= 1.5 else calc),
            'sin_costo': p['cmv'] == 0,
            'roi': float(ganancia / -p['cmv'] * 100) if p['cmv'] else None,
            'desglose': desglose, **diag,
            'precio': float(v / p['unidades']) if p['unidades'] else None,
            'partes': {k: float(p[k]) for k in ('cmv', 'comision', 'cargo_fijo', 'cuotas', 'cupones',
                                                'cadete', 'impuestos', 'ads')}
                      | {'envio_neto': float(p['envios_ml'] + p['envio_cobrado'] + p['bonif_flex'])},
            'compradores_cuotas': dict(compradores[item]),
            'campanas': sorted({nombre_camp.get(c) or str(c) for c in gasto_camp if item in items_camp[c]}),
        })
    filas.sort(key=lambda f: -f['ventas'])

    for cid, gasto in sorted(camp_sin_ventas.items(), key=lambda kv: -kv[1]):
        filas.append(_fila_suelta(f'Publicidad sin ventas en el período — campaña '
                                  f'{nombre_camp.get(cid) or cid}', ads=-gasto,
                                  campana=nombre_camp.get(cid) or str(cid)))
    if abs(dif_ads) >= 1:
        filas.append(_fila_suelta('Publicidad: diferencia entre lo facturado por ML y lo '
                                  'registrado en las campañas (fechas de facturación)', ads=dif_ads))

    # Lo que no cuelga de ningún producto (almacenamiento Full, suscripción,
    # importación cargada a mano...): una fila aparte, así la suma cierra
    # exacta con la ganancia del resumen.
    resto = Decimal(str(res['totales']['resultado'])) - sum(
        (Decimal(str(f['ganancia'])) for f in filas), D0)
    if abs(resto) >= 1:
        filas.append(_fila_suelta('Sin producto (Full, suscripciones, otros cargos)', otro=resto))

    tot = lambda k: sum(f[k] for f in filas)
    total = {k: tot(k) for k in ('unidades', 'ventas', 'cmv', 'cargos_ml', 'envios',
                                 'impuestos', 'ads', 'antes_ads', 'ganancia')}
    v = total['ventas']
    total['margen_antes_ads'] = total['antes_ads'] / v * 100 if v else None
    total['margen'] = total['ganancia'] / v * 100 if v else None
    total['ads_pct'] = -total['ads'] / v * 100 if v else None
    # Mismo costo de mercadería que el resumen (incluye importación cargada a
    # mano, que no es de ningún producto): así el ROI total es el mismo número.
    cmv_res = res['totales']['costos']
    total['roi'] = total['ganancia'] / -cmv_res * 100 if cmv_res else None
    return {
        'filas': filas, 'total': total, 'ads_fuente': ads_fuente,
        'tasa_impuestos_ml': float(-tasa_imp * 100),
        # Control: la suma por producto tiene que dar la ganancia del resumen
        'ganancia_resumen': res['totales']['resultado'],
        'advertencias': res['advertencias'],
        'objetivo': float(obj * 100),
    }
