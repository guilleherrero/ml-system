"""
Diagnóstico de rentabilidad: lo que hay que corregir, publicación por
publicación, para llegar al margen objetivo sin perder ventas.

Lee el margen real por producto (contabilidad_productos) y aplica reglas
fijas. Cada acción dice qué hacer, dónde (número de publicación / campaña),
cuánto suma por mes y cuánto riesgo tiene de bajar las ventas:

  ninguno  no toca lo que ve el comprador (o la campaña no vendió nada)
  bajo     lo nota una minoría de compradores
  medio    puede bajar ventas: probar y medir una semana
  dato     falta un dato y el margen de ese producto no es confiable

Las acciones que Guille marca como hechas se guardan (con el margen y las
ventas de ese momento) para mostrar después si funcionaron.
"""
from datetime import date, timedelta

from modules import contabilidad_productos as cp

ORDEN_RIESGO = {'ninguno': 0, 'bajo': 1, 'medio': 2, 'dato': 3}
CUOTAS_RIESGO_BAJO = 0.08     # mismos cortes que precio_motor.RIESGO_CUOTAS_*
CUOTAS_RIESGO_MEDIO = 0.20
CARGO_FIJO_ALTO = 0.08        # del precio: conviene vender de a 2
MERCADERIA_ALTA = 0.40        # del precio
ENVIO_ALTO = 0.12             # envío neto + cadete, del precio
MARGEN_DE_SOBRA = 0.08        # puntos sobre el objetivo para invertir en crecer


MUESTRA_MINIMA = 5           # ventas para confiar en "casi nadie usa cuotas"


def _pesos(x) -> str:
    return f'${x:,.0f}'.replace(',', '.')


def _pc(x, dec=1) -> str:
    return f'{x:.{dec}f}'.replace('.', ',') + '%'


def _analisis_cuotas(f: dict, item_ml: dict) -> dict | None:
    """Cuántos compradores pagaron en cuotas y cuánto costaron. None si la
    publicación no tuvo costo de cuotas sin interés en el período."""
    costo = -f['partes']['cuotas']
    if costo <= 0:
        return None
    comp = {int(k): v for k, v in (f.get('compradores_cuotas') or {}).items()}
    total = sum(comp.values()) or 1
    # Quien pagó en más cuotas de las que se ofrecen sin interés pagó interés:
    # sacarlas no lo afecta. Si no se sabe cuántas se ofrecen, cuentan todas.
    ofrece = item_ml.get('cuotas') if (item_ml.get('cuotas') or 0) > 1 else None
    tope = ofrece or 99
    en_cuotas = sum(v for k, v in comp.items() if 1 < k <= tope)
    hasta_3 = sum(v for k, v in comp.items() if 1 < k <= min(3, tope))
    pct = en_cuotas / total
    pct_mas_3 = (en_cuotas - hasta_3) / total
    if pct <= CUOTAS_RIESGO_BAJO:
        riesgo, que = ('ninguno' if total >= MUESTRA_MINIMA else 'bajo'), 'sacar'
    elif pct <= CUOTAS_RIESGO_MEDIO:
        riesgo, que = 'bajo', 'sacar'
    elif pct_mas_3 <= CUOTAS_RIESGO_MEDIO and (ofrece or 0) > 3:
        riesgo, que = 'bajo', 'bajar_a_3'
    else:
        riesgo, que = 'medio', 'mantener'
    return {'item_id': f['item_id'], 'titulo': f['titulo'], 'ventas': total,
            'en_cuotas': en_cuotas, 'pct': pct * 100, 'pct_mas_3': pct_mas_3 * 100,
            'costo': costo, 'costo_pct': costo / f['ventas'] * 100 if f['ventas'] else 0,
            'ofrece': ofrece, 'premium': item_ml.get('listing_type') == 'gold_pro',
            'riesgo': riesgo, 'que': que, 'margen': f['margen']}


def _acciones_producto(f: dict, obj: float, k: float, item_ml: dict, cuotas: dict | None) -> list:
    """Reglas sobre un producto. k pasa del período a 30 días."""
    v, pt, iid = f['ventas'], f['partes'], f['item_id']
    if not v:
        return []
    m, m_antes = f['margen'] / 100, f['margen_antes_ads'] / 100
    base = {'item_id': iid, 'titulo': f['titulo'], 'margen': f['margen'], 'ventas_dia': v * k / 30}
    out = []

    def acc(regla, riesgo, accion, detalle, impacto=None, donde=None, proyecta=True):
        out.append({**base, 'regla': regla, 'riesgo': riesgo, 'accion': accion,
                    'detalle': detalle, 'donde': donde or iid, 'proyecta': proyecta,
                    'impacto': impacto * k if impacto else None})

    if f['sin_costo']:
        acc('costo', 'dato', 'Cargar el costo de la mercadería',
            'Sin costo el margen de este producto sale inflado y las demás reglas no sirven.')
        return out

    if pt['cupones'] < 0:
        acc('cupones', 'bajo', 'Salir de los cupones de descuento',
            f'Te costaron {_pesos(-pt["cupones"] * k)} por mes ({_pc(-pt["cupones"] / v * 100, 1)} de lo vendido).',
            -pt['cupones'], 'Promociones de ML')

    if cuotas and cuotas['que'] != 'mantener' and (m < obj or cuotas['riesgo'] == 'ninguno'):
        como = 'pasarla a Clásica' if cuotas['premium'] else 'quitar la campaña de cuotas'
        if cuotas['que'] == 'sacar':
            accion = f'Sacarle las cuotas sin interés ({como})'
            ahorro = cuotas['costo']
            detalle = (f'Solo {cuotas["en_cuotas"]} de {cuotas["ventas"]} compradores pagaron en cuotas '
                       f'({_pc(cuotas["pct"], 0)}). Te costaron {_pc(cuotas["costo_pct"], 1)} de lo vendido.')
        else:
            accion = 'Bajar las cuotas sin interés a 3'
            # ponytail: ahorro proporcional a los que pagaban en más de 3; el
            # costo real por cuota no viene separado por compra.
            ahorro = cuotas['costo'] * cuotas['pct_mas_3'] / cuotas['pct'] if cuotas['pct'] else 0
            detalle = (f'{_pc(cuotas["pct"], 0)} paga en cuotas, pero solo {_pc(cuotas["pct_mas_3"], 0)} '
                       f'usa más de 3.')
        acc('cuotas', cuotas['riesgo'], accion, detalle, ahorro)

    ads_pct, ads_max = (f['ads_pct'] or 0) / 100, (f['ads_max_pct'] or 0) / 100
    campanas = ', '.join(f.get('campanas') or []) or 'Product Ads'
    if pt['ads'] < 0 and m < obj and ads_pct > ads_max:
        exceso = (ads_pct - ads_max) * v
        if ads_max < 0.005:
            acc('ads', 'medio', 'Pausar la publicidad de esta publicación',
                f'A este precio no hay margen para publicidad: se lleva {_pc(ads_pct * 100, 1)} '
                f'de lo vendido y te deja en {_pc(f["margen"], 1)}.', exceso, f'Campaña {campanas}')
        else:
            acc('ads', 'bajo', f'Que la publicidad no pase de {_pc(ads_max * 100, 1)} de lo que vende',
                f'Hoy se lleva {_pc(ads_pct * 100, 1)}. Bajá el presupuesto o el ACOS objetivo '
                f'de la campaña de a poco.', exceso, f'Campaña {campanas}')

    if m_antes < obj and f['precio_obj'] and f['precio']:
        sube = f['precio_obj'] / f['precio'] - 1
        if sube > 0.5:
            acc('precio', 'medio', 'Revisar si conviene seguir vendiéndolo así',
                f'Para llegar al {_pc(obj * 100, 0)} el precio tendría que subir {_pc(sube * 100, 0)} '
                f'(a {_pesos(f["precio_obj"])}). Primero bajá el costo o los cargos.', proyecta=False)
        else:
            acc('precio', 'medio', f'Subir el precio de {_pesos(f["precio"])} a {_pesos(f["precio_obj"])}',
                f'Aun sin publicidad no llega al {_pc(obj * 100, 0)}. Subí de a 5% y medí las ventas '
                f'una semana antes del siguiente paso.', (obj - m_antes) * v)

    if m < obj:
        cf = -pt['cargo_fijo'] / v
        if cf > CARGO_FIJO_ALTO:
            acc('kit', 'medio', 'Publicar un kit x2',
                f'El cargo fijo de ML se lleva {_pc(cf * 100, 1)} del precio; en un kit se paga una vez '
                f'cada 2 unidades.', proyecta=False)
        cmv = -pt['cmv'] / v
        if cmv > MERCADERIA_ALTA:
            acc('mercaderia', 'ninguno', 'Negociar el costo con el proveedor',
                f'La mercadería es {_pc(cmv * 100, 1)} del precio. Cada punto que bajes es margen directo '
                f'sin tocar la publicación.', proyecta=False, donde='Proveedor')
        env = -(pt['envio_neto'] + pt['cadete']) / v
        if env > ENVIO_ALTO:
            acc('envio', 'medio', 'Revisar el envío',
                f'Envío y cadete se llevan {_pc(env * 100, 1)} del precio. Si está debajo del mínimo de '
                f'envío gratis, que lo pague el comprador; si no, sumalo al precio.', proyecta=False)
    return out


def diagnosticar(desde: date, hasta: date, cuenta_alias: str = None, items_ml: dict = None,
                 objetivo: float = None, hechas: list = None) -> dict:
    """
    items_ml: {item_id: datos actuales de la publicación (cuotas, listing_type)}.
    hechas:   acciones marcadas como hechas [{clave, fecha, ...}].
    """
    obj = float(objetivo if objetivo is not None else cp.objetivo_guardado())
    datos = cp.margen_por_producto(desde, hasta, cuenta_alias, objetivo=obj)
    k = 30 / ((hasta - desde).days + 1)
    items_ml = items_ml or {}
    hechas_por_clave = {h['clave']: h for h in (hechas or [])}

    acciones, cuotas, crecer = [], [], []
    for f in datos['filas']:
        if not f['item_id']:
            if f.get('campana') and f['ads'] < 0:
                acciones.append({'item_id': '', 'titulo': f['titulo'], 'margen': None,
                                 'regla': 'ads_sin_ventas', 'riesgo': 'ninguno',
                                 'accion': f'Pausar la campaña {f["campana"]}',
                                 'detalle': f'Gastó {_pesos(-f["ads"] * k)} por mes y no vendió nada.',
                                 'donde': f'Campaña {f["campana"]}', 'proyecta': True,
                                 'impacto': -f['ads'] * k})
            continue
        if f['item_id'] == '(sin item)' or not f['ventas']:
            continue
        ml = items_ml.get(f['item_id']) or {}
        c = _analisis_cuotas(f, ml)
        if c:
            cuotas.append(c)
        acciones += _acciones_producto(f, obj, k, ml, c)
        if not f['sin_costo'] and f['margen'] / 100 >= obj + MARGEN_DE_SOBRA:
            crecer.append({'item_id': f['item_id'], 'titulo': f['titulo'], 'margen': f['margen'],
                           'ads_pct': f['ads_pct'] or 0, 'ads_max_pct': f['ads_max_pct'] or 0,
                           'ventas': f['ventas'] * k})

    for a in acciones:
        a['clave'] = f'{a["item_id"] or a["donde"]}|{a["regla"]}'
        a['hecha'] = hechas_por_clave.get(a['clave'])
    acciones.sort(key=lambda a: (bool(a['hecha']), ORDEN_RIESGO[a['riesgo']], -(a['impacto'] or 0)))
    cuotas.sort(key=lambda c: -c['costo'])
    crecer.sort(key=lambda c: -c['ventas'])

    t = datos['total']
    ventas_mes, ganancia_mes = t['ventas'] * k, t['ganancia'] * k
    pend = [a for a in acciones if not a['hecha'] and a['proyecta'] and a['impacto']]
    # El precio solo cierra lo que falta DESPUÉS de lo de bajo riesgo del mismo producto
    bajo_por_item = {}
    for a in pend:
        if a['riesgo'] in ('ninguno', 'bajo'):
            bajo_por_item[a['item_id']] = bajo_por_item.get(a['item_id'], 0) + a['impacto']
    filas = {f['item_id']: f for f in datos['filas'] if f['item_id']}
    for a in pend:
        if a['regla'] == 'precio':
            fila = filas[a['item_id']]
            falta = obj * fila['ventas'] * k - fila['ganancia'] * k - bajo_por_item.get(a['item_id'], 0)
            a['impacto'] = max(0, min(a['impacto'], falta)) or None
    suma_bajo = sum(a['impacto'] or 0 for a in pend if a['riesgo'] in ('ninguno', 'bajo'))
    suma_medio = sum(a['impacto'] or 0 for a in pend if a['riesgo'] == 'medio')

    # Lo mismo, agrupado por publicación: "margen X%, debajo del objetivo → ajustar esto"
    grupos = {}
    for a in acciones:
        if not a['item_id']:
            continue
        f = filas[a['item_id']]
        g = grupos.setdefault(a['item_id'], {
            'item_id': a['item_id'], 'titulo': f['titulo'], 'margen': f['margen'],
            'ventas_mes': f['ventas'] * k, 'ganancia_mes': f['ganancia'] * k,
            'debajo': f['margen'] < obj * 100, 'acciones': [], 'suma_bajo': 0, 'suma_medio': 0})
        g['acciones'].append(a)
        if not a['hecha'] and a['proyecta'] and a['impacto']:
            g['suma_bajo' if a['riesgo'] in ('ninguno', 'bajo') else 'suma_medio'] += a['impacto']
    for g in grupos.values():
        v = g['ventas_mes']
        g['faltan'] = max(0, obj * v - g['ganancia_mes'])
        g['margen_bajo'] = (g['ganancia_mes'] + g['suma_bajo']) / v * 100
        g['margen_todo'] = (g['ganancia_mes'] + g['suma_bajo'] + g['suma_medio']) / v * 100
    productos = sorted(grupos.values(), key=lambda g: (not g['debajo'], -g['faltan'], -g['ventas_mes']))

    def pct(g):
        return g / ventas_mes * 100 if ventas_mes else None

    return {
        'objetivo': obj * 100, 'dias': (hasta - desde).days + 1,
        'margen': t['margen'], 'ventas_mes': ventas_mes, 'ganancia_mes': ganancia_mes,
        'faltan_pts': max(0, obj * 100 - (t['margen'] or 0)),
        'faltan_pesos': max(0, obj * ventas_mes - ganancia_mes),
        'margen_bajo_riesgo': pct(ganancia_mes + suma_bajo),
        'margen_con_precio': pct(ganancia_mes + suma_bajo + suma_medio),
        'acciones': acciones, 'productos': productos,
        'generales': [a for a in acciones if not a['item_id']],
        'cuotas': cuotas, 'crecer': crecer,
        'advertencias': datos['advertencias'],
    }


def seguimiento(hechas: list, cuenta_alias: str = None, hoy: date = None) -> list:
    """Cómo le fue a cada producto desde que se marcó la acción como hecha:
    margen y ventas por día, antes contra después."""
    hoy = hoy or date.today()
    out, cache = [], {}
    for h in sorted(hechas or [], key=lambda h: h['fecha'], reverse=True):
        desde = date.fromisoformat(h['fecha'])
        if (hoy - desde).days > 60:
            continue
        despues = None
        if desde < hoy and h.get('item_id'):
            if desde not in cache:
                cache[desde] = {f['item_id']: f for f in
                                cp.margen_por_producto(desde, hoy, cuenta_alias)['filas'] if f['item_id']}
            f = cache[desde].get(h['item_id'])
            dias = (hoy - desde).days + 1
            despues = {'margen': f['margen'] if f else None,
                       'ventas_dia': (f['ventas'] / dias) if f else 0, 'dias': dias}
        out.append({**h, 'despues': despues})
    return out


def marcar_hecha(accion: dict, hoy: date = None) -> dict:
    """Guarda la acción con la foto de ese momento (margen, ventas por día)."""
    conf = cp.config()
    hechas = [h for h in conf.get('hechas', []) if h['clave'] != accion['clave']]
    h = {'clave': accion['clave'], 'item_id': accion.get('item_id') or '',
         'titulo': accion.get('titulo') or '', 'accion': accion.get('accion') or '',
         'fecha': (hoy or date.today()).isoformat(),
         'margen_antes': accion.get('margen'), 'ventas_dia_antes': accion.get('ventas_dia')}
    conf['hechas'] = hechas + [h]
    cp.guardar_config(conf)
    return h


def desmarcar(clave: str):
    conf = cp.config()
    conf['hechas'] = [h for h in conf.get('hechas', []) if h['clave'] != clave]
    cp.guardar_config(conf)


def rango_defecto(hoy: date = None, dias: int = 30):
    hoy = hoy or date.today()
    return hoy - timedelta(days=dias - 1), hoy
