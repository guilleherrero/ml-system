"""
Rutas del Inicio (Blueprint). La portada `/` es esta pantalla; "Hoy" pasó a
`/hoy`. El `before_request` global protege estas rutas como al resto.

  /                               pantalla
  /inicio/api/fechas              próximas fechas comerciales con ideas
  /inicio/api/metricas            KPIs + serie diaria (dias=30|60|90, alias)
  /inicio/api/productos           top 5 (dias, alias, criterio)
  /inicio/api/producto            detalle de uno (alias, item_id, dias)
  /inicio/api/pendientes          preguntas y reclamos sin archivar
  /inicio/api/resolver            POST: archiva un pendiente
  /inicio/api/deshacer            POST: lo vuelve a la lista
  /inicio/api/refrescar           POST: trae las ventas de hoy al libro
  /inicio/api/dolar               cotizaciones con variación y curva de 30 días
"""
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import date

from flask import Blueprint, jsonify, render_template, request

from modules import inicio_dashboard as ini

bp = Blueprint('inicio_portada', __name__)


def _aliases():
    """Las cuentas activas que el usuario logueado tiene permitidas."""
    import sys
    app_mod = sys.modules.get('app') or sys.modules['web.app']
    return [a['alias'] for a in app_mod.get_accounts() if a.get('alias')]


def _client(alias):
    from core.account_manager import AccountManager
    return AccountManager().get_client(alias)


def _args():
    """(dias, alias|None, lista de cuentas a mirar)."""
    try:
        dias = int(request.args.get('dias', 30))
    except ValueError:
        dias = 30
    dias = dias if dias in ini.PERIODOS else 30
    todas = _aliases()
    alias = request.args.get('alias') or None
    if alias and alias not in todas:
        alias = None
    return dias, alias, ([alias] if alias else todas)


def _visitas(cuentas, desde, hasta):
    """Suma de visitas por día de las cuentas; None si alguna falla (una
    conversión con visitas parciales sería un número falso)."""
    total = {}
    for a in cuentas:
        try:
            for d, n in ini.visitas_cuenta(_client(a), a, desde, hasta).items():
                total[d] = total.get(d, 0) + n
        except Exception:
            return None
    return total or None


@bp.route('/')
def pantalla():
    return render_template('portada.html', cuentas=_aliases())


@bp.route('/inicio/api/fechas')
def api_fechas():
    from modules.calendario_comercial import proximas_fechas
    evs = proximas_fechas(ini.hoy_ar(), 5)
    return jsonify({'ok': True, 'fechas': [
        {'nombre': e['nombre'], 'icono': e['icono'], 'fecha': e['fecha'].isoformat(),
         'dias': e['dias'], 'consejo': e['consejo'], 'ideas': e.get('ideas') or [],
         'urgente': e['dias'] < 15} for e in evs]})


@bp.route('/inicio/api/metricas')
def api_metricas():
    dias, alias, cuentas = _args()
    per = ini.periodo(dias)
    try:
        v = ini.leer_ventas(per['desde'], per['hasta'], alias)
        va = ini.leer_ventas(per['desde_ant'], per['hasta_ant'], alias)
    except Exception as e:
        return jsonify({'ok': False, 'error': f'No se pudieron leer las ventas: {str(e)[:200]}'}), 500
    vis = _visitas(cuentas, per['desde_ant'], per['hasta'])
    return jsonify({'ok': True, 'dias': dias, **ini.metricas(v, va, per, vis, vis),
                    'sin_visitas': vis is None})


def _productos(dias, alias):
    per = ini.periodo(dias)
    prods = ini.agrupar_productos(ini.leer_ventas(per['desde'], per['hasta'], alias))
    return per, prods


@bp.route('/inicio/api/productos')
def api_productos():
    dias, alias, _ = _args()
    criterio = request.args.get('criterio', 'ingresos')
    criterio = criterio if criterio in ini.CRITERIOS else 'ingresos'
    try:
        per, prods = _productos(dias, alias)
    except Exception as e:
        return jsonify({'ok': False, 'error': f'No se pudieron leer las ventas: {str(e)[:200]}'}), 500
    mg = ini.margenes(per['desde'], per['hasta'], alias)
    top = ini.ranking(prods, criterio, mg)
    por_cuenta = {}
    for f in top:
        por_cuenta.setdefault(f['alias'], []).append(f['item_id'])
    for a, ids in por_cuenta.items():
        try:
            datos = ini.datos_items(_client(a), a, ids)
        except Exception:
            datos = {}
        for f in top:
            if f['alias'] == a and f['item_id'] in datos:
                d = datos[f['item_id']]
                f.update(imagen=d['imagen'], permalink=d['permalink'], titulo=d['titulo'] or f['titulo'])
    return jsonify({'ok': True, 'criterio': criterio, 'productos': top,
                    'sin_margen': criterio == 'margen' and not mg})


@bp.route('/inicio/api/producto')
def api_producto():
    dias, _, _ = _args()
    alias = request.args.get('alias', '')
    item_id = request.args.get('item_id', '').strip().upper()
    if alias not in _aliases() or not re.fullmatch(r'ML[A-Z]\d+', item_id):
        return jsonify({'ok': False, 'error': 'Publicación inválida'}), 400
    # El promedio del catálogo es el de la vista que está mirando (una cuenta o todas)
    vista = request.args.get('vista') or None
    per = ini.periodo(dias)
    try:
        prods = ini.agrupar_productos(ini.leer_ventas(per['desde'], per['hasta'], vista))
        prods_ant = ini.agrupar_productos(ini.leer_ventas(per['desde_ant'], per['hasta_ant'], vista))
    except Exception as e:
        return jsonify({'ok': False, 'error': f'No se pudieron leer las ventas: {str(e)[:200]}'}), 500
    mg = ini.margenes(per['desde'], per['hasta'], vista)
    vis = vis_ant = rev = None
    try:
        c = _client(alias)
        vis = ini.visitas_item(c, item_id, per['desde'], per['hasta'])
        vis_ant = ini.visitas_item(c, item_id, per['desde_ant'], per['hasta_ant'])
    except Exception:
        pass
    try:
        rev = ini.reseñas_item(_client(alias), item_id)
    except Exception:
        pass
    d = ini.detalle_producto(alias, item_id, prods, prods_ant, per, mg, vis, vis_ant, rev)
    if not d:
        return jsonify({'ok': False, 'error': 'Esa publicación no tiene ventas en el período.'}), 404
    return jsonify({'ok': True, 'producto': d})


def _apodos(client, ids, cache={}):  # noqa: B006 — cache de proceso a propósito
    out = {}
    for i in ids:
        if not i:
            continue
        if i not in cache:
            try:
                cache[i] = (client._get(f'/users/{i}') or {}).get('nickname')
            except Exception:
                cache[i] = None
        out[i] = cache[i]
    return out


def _promos_listas(alias):
    """Planes de Promociones (suba + descuento) cuyo descuento ya toca aplicar."""
    from modules import promos_sugerencias as ps
    try:
        listas = ps.recordatorios(alias)
    except Exception:
        return []
    hoy = ini.hoy_ar()
    out = []
    for e in listas:
        dias = (hoy - date.fromisoformat(e['fecha_promo'])).days
        out.append({'key': f'promo:{alias}:{e["id"]}', 'tipo': 'promo', 'alias': alias, 'id': e['id'],
                    'cliente': 'Plan de precio',
                    'texto': f'El precio nuevo ya lleva {ps.DIAS_ESPERA_SUBA + dias} días: toca aplicar el descuento '
                             f'({ps._plata(e["lista_nueva"])} → {ps._plata(e["deal"])}).',
                    'producto': e.get('titulo') or '', 'item_id': e.get('item_id'), 'horas': dias * 24.0,
                    'urgencia': 'amarillo', 'url': f'/promociones/{alias}', 'cta': 'Aplicar descuento'})
    return out


def _pendientes_de(alias, archivados):
    from modules import postventa as pv
    promos = _promos_listas(alias)
    try:
        c = _client(alias)
    except Exception as e:
        return promos, [f'preguntas de {alias}: {str(e)[:150]}', f'reclamos de {alias}: {str(e)[:150]}']
    errores = []
    try:
        preguntas = pv.preguntas_sin_responder(c)
    except Exception as e:
        preguntas, _ = [], errores.append(f'preguntas de {alias}: {str(e)[:150]}')
    try:
        reclamos = pv.reclamos_abiertos(c)
    except Exception as e:
        reclamos, _ = [], errores.append(f'reclamos de {alias}: {str(e)[:150]}')
    apodos = _apodos(c, [q.get('comprador_id') for q in preguntas])
    return ini.armar_pendientes(alias, preguntas, reclamos, archivados, apodos) + promos, errores


@bp.route('/inicio/api/pendientes')
def api_pendientes():
    _, _, cuentas = _args()
    arch = ini.archivados()
    filas, errores = [], []
    with ThreadPoolExecutor(max_workers=4) as ex:
        for f, e in ex.map(lambda a: _pendientes_de(a, arch), cuentas):
            filas += f
            errores += e
    if errores and not filas and len(errores) == 2 * len(cuentas):
        return jsonify({'ok': False, 'error': 'No se pudieron leer las preguntas ni los reclamos: ' + '; '.join(errores)}), 502
    return jsonify({'ok': True, 'pendientes': ini.ordenar_pendientes(filas), 'errores': errores})


@bp.route('/inicio/api/resolver', methods=['POST'])
def api_resolver():
    fila = request.get_json(silent=True) or {}
    if fila.get('tipo') not in ('pregunta', 'reclamo') or not fila.get('id') or fila.get('alias') not in _aliases():
        return jsonify({'ok': False, 'error': 'Pendiente inválido'}), 400
    fila['key'] = ini.clave(fila['tipo'], fila['alias'], fila['id'])
    try:
        ini.archivar(fila)
    except Exception as e:
        return jsonify({'ok': False, 'error': f'No se pudo guardar: {str(e)[:200]}'}), 500
    return jsonify({'ok': True, 'key': fila['key']})


@bp.route('/inicio/api/deshacer', methods=['POST'])
def api_deshacer():
    key = (request.get_json(silent=True) or {}).get('key', '')
    try:
        return jsonify({'ok': ini.desarchivar(key)})
    except Exception as e:
        return jsonify({'ok': False, 'error': f'No se pudo guardar: {str(e)[:200]}'}), 500


@bp.route('/inicio/api/refrescar', methods=['POST'])
def api_refrescar():
    return jsonify(ini.refrescar_ventas_de_hoy(_aliases()))


@bp.route('/inicio/api/dolar')
def api_dolar():
    try:
        return jsonify({'ok': True, 'cotizaciones': ini.dolar()})
    except Exception as e:
        return jsonify({'ok': False, 'error': f'No se pudo leer la cotización del dólar: {str(e)[:150]}'}), 502
