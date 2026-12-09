"""
Rutas de "Logística Full" (Blueprint). El `before_request` global las protege.

  /logistica-full/<alias>                  pantalla
  /logistica-full/api/datos                resumen + publicaciones Full (?orden= &rend= &stock= &q= &forzar=1)
  /logistica-full/api/detalle              por qué funciona, proyección y reposición de una publicación
  /logistica-full/api/candidatas           publicaciones fuera de Full que convendría mandar
  /logistica-full/api/config      GET/POST tiempo de reposición, seguridad, cobertura, exceso, refresco

  /full/<alias> (la sección vieja "Stock y Full") redirige acá. Los pedidos de
  reposición siguen en /api/full-pedidos/… y /api/full-deposito-update (app.py).
"""
import time
from datetime import timedelta

from flask import Blueprint, jsonify, redirect, render_template, request

from modules import inicio_dashboard as ini
from modules import logistica_full as lf
from modules import publicaciones_nuevo as pn

bp = Blueprint('logistica_full', __name__)
_memo: dict = {}          # alias -> (momento, datos): evita recalcular entre listado y detalle
MEMO_SEG = 120


def _aliases():
    import sys
    app_mod = sys.modules.get('app') or sys.modules['web.app']
    return [a['alias'] for a in app_mod.get_accounts() if a.get('alias')]


def _client(alias):
    from core.account_manager import AccountManager
    return AccountManager().get_client(alias)


def _alias():
    a = request.values.get('alias') or (request.get_json(silent=True) or {}).get('alias') or ''
    return a if a in _aliases() else None


def _todo(alias, forzar=False):
    hit = _memo.get(alias)
    if hit and not forzar and time.time() - hit[0] < MEMO_SEG:
        return hit[1]
    from modules.stock_rentabilidad import _load_costos
    hoy = ini.hoy_ar()
    inst_pn = pn.instantanea(lambda: _client(alias), alias, 30, forzar=forzar)
    per = pn.periodo(30, hoy)
    ventas = ini.leer_ventas(per['desde'], per['hasta'], alias)
    filas_pub = pn.armar_filas(inst_pn, pn.ventas_por_item(ventas))
    cfg = lf.config()
    inst = lf.instantanea(lambda: _client(alias), alias,
                          lambda: [f['item_id'] for f in filas_pub if f.get('full')], forzar=forzar)
    ids_full = {f['item_id'] for f in filas_pub if f.get('full')} | set((inst.get('inventario') or {}).keys())
    unidades_full = sum(v['cantidad'] for v in ventas if v['item_id'] in ids_full)
    cf = lf.costo_full(alias, per['desde'], per['hasta'], unidades_full)
    margenes = ini.margenes(per['desde'], per['hasta'], alias)
    res = lf.armar(filas_pub, inst, ventas, margenes, _load_costos(), alias, hoy, cfg, cf['por_unidad'])
    datos = {**res, 'costo_full': cf, 'config': cfg, 'ml_error': inst.get('ml_error'),
             'actualizado': min(inst.get('actualizado') or '', inst_pn.get('actualizado') or '') or None,
             'estacionalidad': lf.estacionalidad(hoy, cfg['cobertura_dias'] + 15),
             'filas_pub': filas_pub, 'margenes': margenes, 'ventas': ventas, 'ids_full': ids_full, 'hoy': hoy}
    _memo[alias] = (time.time(), datos)
    return datos


def _json(fn):
    alias = _alias()
    if not alias:
        return jsonify({'ok': False, 'error': 'Cuenta no encontrada'}), 404
    try:
        return jsonify({'ok': True, **(fn(alias) or {})})
    except ValueError as e:
        return jsonify({'ok': False, 'error': str(e)}), 400
    except Exception as e:
        from web.publicaciones_nuevo_routes import _error
        return jsonify({'ok': False, 'error': _error(e, alias)}), 502


@bp.route('/full')
@bp.route('/full/<alias>')
def ruta_vieja(alias=None):
    """La sección vieja "Stock y Full"."""
    return redirect(f'/logistica-full/{alias}' if alias else '/logistica-full', code=301)


@bp.route('/logistica-full')
@bp.route('/logistica-full/<alias>')
def pantalla(alias=None):
    cuentas = _aliases()
    if cuentas and alias not in cuentas:
        c = request.cookies.get('ml_cuenta')
        return redirect(f'/logistica-full/{c if c in cuentas else cuentas[0]}')
    return render_template('logistica_full.html', cuentas=cuentas, alias=alias or '',
                           config=lf.config(), margen_min=lf.MARGEN_MIN)


@bp.route('/logistica-full/api/datos')
def api_datos():
    def fn(a):
        d = _todo(a, forzar=request.args.get('forzar') == '1')
        filas = lf.ordenar_filtrar(d['filas'], request.args.get('orden', 'dias'), request.args.get('rend', ''),
                                   request.args.get('stock', ''), request.args.get('q', ''))
        return {'resumen': d['resumen'], 'filas': filas, 'total': len(d['filas']), 'costo_full': d['costo_full'],
                'ml_error': d['ml_error'], 'actualizado': d['actualizado'], 'estacionalidad': d['estacionalidad'],
                'refresco_horas': d['config']['refresco_horas']}
    return _json(fn)


@bp.route('/logistica-full/api/detalle')
def api_detalle():
    iid = (request.args.get('item_id') or '').strip().upper()

    def fn(a):
        from core.db_storage import db_load
        d = _todo(a)
        f = next((x for x in d['filas'] if x['item_id'] == iid), None)
        if not f:
            raise ValueError('Esa publicación no está en Full en esta cuenta.')
        hoy = d['hoy']
        diarias = lf.ventas_diarias(d['ventas']).get(iid, {})
        serie_ventas = [{'fecha': (hoy - timedelta(days=k)).isoformat(),
                         'unidades': diarias.get(hoy - timedelta(days=k), 0)} for k in range(29, -1, -1)]
        catalogo = None
        if f.get('catalogo'):
            try:
                catalogo = pn.competencia_catalogo(_client(a), iid).get('texto')
            except Exception:
                catalogo = None
        inst = lf.db_load(lf._ruta(a)) or {}
        st = (inst.get('inventario') or {}).get(iid) or {}
        hist = ((inst.get('ml') or {}).get(st.get('inv_id')) or {}).get('historial') or []
        dep = ((db_load(lf.REPOSICION_PATH) or {}).get('items') or {}).get(iid, {}).get('deposito_stock')
        dias = f['stock']['dias'] or 0
        return {'fila': f, 'por_que': lf.por_que(f, d['resumen']['medias'], catalogo, f['sin_stock_6s']),
                'serie_ventas': serie_ventas, 'serie_stock': lf.serie_stock(f['disponible'] + f['en_camino'], f['ritmo']['diario'], hoy),
                'historial_ml': hist, 'deposito_manual': dep,
                'estacionalidad': lf.estacionalidad(hoy, int(dias) + f['lead'] + 5) if dias else None,
                'config': d['config']}
    return _json(fn)


@bp.route('/logistica-full/api/candidatas')
def api_candidatas():
    def fn(a):
        d = _todo(a)
        return {'candidatas': lf.candidatas(d['filas_pub'], d['margenes'], d['ids_full'])}
    return _json(fn)


@bp.route('/logistica-full/api/config', methods=['GET', 'POST'])
def api_config():
    def fn(a):
        if request.method == 'POST':
            cfg = lf.guardar_config(request.get_json(silent=True) or {})
            _memo.clear()          # la configuración vale para todas las cuentas
            return {'config': cfg}
        return {'config': lf.config()}
    return _json(fn)
