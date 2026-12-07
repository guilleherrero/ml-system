"""
Rutas de "Promociones" (Blueprint). El `before_request` global las protege
como al resto.

  /promociones/<alias>                         pantalla (?tab=resultados abre la segunda pestaña)
  /promociones/api/sugerencias                 promociones de ML + sugerencias por publicación
  /promociones/api/actualizar           POST   vuelve a analizar todo en segundo plano
  /promociones/api/aplicar              POST   suma la publicación a la promo (ya confirmado en pantalla)
  /promociones/api/aplicar-suba         POST   paso 1 de la combinada: sube el precio de lista
  /promociones/api/aplicar-promo        POST   paso 2 de la combinada: el descuento sobre el precio nuevo
  /promociones/api/descartar            POST
  /promociones/api/posponer             POST
  /promociones/api/resultados                  promos aplicadas con antes/durante/después
"""
import time

from flask import Blueprint, jsonify, redirect, render_template, request

from modules import promos_sugerencias as ps
from web.cambios_monitoreo_routes import _alias, _aliases, _client, _error_ml, _por

bp = Blueprint('promociones', __name__)

FILTRO_TIPOS = [('PRICE_DISCOUNT', 'Descuento propio'), ('COMBINADA', 'Subir precio + descuento'),
                ('DEAL', 'Campañas de ML'), ('SELLER_CAMPAIGN', 'Campañas del vendedor'),
                ('MARKETPLACE_CAMPAIGN', 'Co-fondeadas por ML'), ('SMART', 'Co-fondeadas automáticas'),
                ('LIGHTNING', 'Ofertas relámpago'), ('DOD', 'Oferta del día'),
                ('PRE_NEGOTIATED', 'Pre-acordadas'), ('PRICE_MATCHING', 'Precios competitivos'), ('UNHEALTHY_STOCK', 'Stock sin rotación'),
                ('VOLUME', 'Por volumen')]


@bp.route('/promociones')
@bp.route('/promociones/<alias>')
def pantalla(alias=None):
    cuentas = _aliases()
    tab = 'resultados' if request.args.get('tab') == 'resultados' else 'sugerencias'
    if not cuentas:
        return render_template('promociones.html', cuentas=[], alias='', tab=tab, tipos=FILTRO_TIPOS)
    if alias not in cuentas:
        return redirect(f'/promociones/{cuentas[0]}' + ('?tab=resultados' if tab == 'resultados' else ''))
    return render_template('promociones.html', cuentas=cuentas, alias=alias, tab=tab, tipos=FILTRO_TIPOS,
                           margen_min=round(ps.MARGEN_MIN * 100), dias_espera=ps.DIAS_ESPERA_SUBA,
                           dias_propio=ps.DIAS_DESCUENTO_PROPIO)


@bp.route('/promociones/api/sugerencias')
def api_sugerencias():
    alias = _alias()
    if not alias:
        return jsonify({'ok': False, 'error': 'Cuenta no encontrada'}), 404
    snap = ps.snapshot(alias)
    reciente = time.time() - (ps._progreso.get(alias) or {}).get('ts_error', 0) < 300
    if ps.vencido(snap) and not reciente:      # si recién falló, no se reintenta en cada consulta
        ps.recalcular(lambda: _client(alias), alias)
    prog = ps.calculando(alias)
    fallo = (ps._progreso.get(alias) or {}) if not prog else {}
    err = _error_ml(fallo['exc'], alias) if fallo.get('exc') else fallo.get('error')
    r = ps.registro(alias)
    listas = ps.recordatorios(alias)
    if not snap:
        if err:
            return jsonify({'ok': False, 'error': err}), 502
        return jsonify({'ok': True, 'calculando': prog or {'hecho': 0, 'total': 0}, 'sugerencias': [],
                        'promos': [], 'listas': listas})
    ocultas = ps.ocultas(r)
    tipo = request.args.get('tipo', '')
    resultado = request.args.get('resultado', '')
    sugs = ps.filtrar(snap['sugerencias'], ocultas,
                      tipo if tipo in dict(FILTRO_TIPOS) else '', request.args.get('q', ''),
                      resultado if resultado in ('gana', 'pierde', 'no_cumple') else '')
    return jsonify({'ok': True, 'sugerencias': sugs, 'promos': snap['promos'], 'actualizado': snap['actualizado'],
                    'calculando': prog, 'error_ultimo': err, 'listas': listas,
                    'total_cuenta': sum(1 for s in snap['sugerencias'] if s['cumple'] and s['id'] not in ocultas)})


@bp.route('/promociones/api/actualizar', methods=['POST'])
def api_actualizar():
    alias = _alias()
    if not alias:
        return jsonify({'ok': False, 'error': 'Cuenta no encontrada'}), 404
    return jsonify({'ok': True, 'lanzado': ps.recalcular(lambda: _client(alias), alias)})


def _accion(fn):
    alias = _alias()
    if not alias:
        return jsonify({'ok': False, 'error': 'Cuenta no encontrada'}), 404
    try:
        return jsonify({'ok': True, **(fn(alias) or {})})
    except ps.NoSePuede as e:
        return jsonify({'ok': False, 'error': str(e)}), 409
    except Exception as e:
        return jsonify({'ok': False, 'error': _error_ml(e, alias)}), 502


@bp.route('/promociones/api/aplicar', methods=['POST'])
def api_aplicar():
    sid = request.values.get('id', '')
    return _accion(lambda a: {'promo': ps.aplicar(_client(a), a, sid, _por())})


@bp.route('/promociones/api/aplicar-suba', methods=['POST'])
def api_aplicar_suba():
    sid = request.values.get('id', '')
    return _accion(lambda a: {'promo': ps.aplicar_suba(_client(a), a, sid, _por())})


@bp.route('/promociones/api/aplicar-promo', methods=['POST'])
def api_aplicar_promo():
    eid = request.values.get('id', '')
    return _accion(lambda a: {'promo': ps.aplicar_promo_combinada(_client(a), a, eid, _por())})


@bp.route('/promociones/api/descartar', methods=['POST'])
def api_descartar():
    sid = request.values.get('id', '')
    return _accion(lambda a: ps.descartar(a, sid))


@bp.route('/promociones/api/posponer', methods=['POST'])
def api_posponer():
    sid = request.values.get('id', '')
    return _accion(lambda a: {'hasta': ps.posponer(a, sid)})


@bp.route('/promociones/api/resultados')
def api_resultados():
    alias = _alias()
    if not alias:
        return jsonify({'ok': False, 'error': 'Cuenta no encontrada'}), 404
    try:
        res = ps.resultados(lambda: _client(alias), alias, forzar=request.args.get('forzar') == '1')
    except Exception as e:
        return jsonify({'ok': False, 'error': _error_ml(e, alias)}), 502
    promos = ps.registro(alias)['promos']
    return jsonify({'ok': True, 'actualizado': res['actualizado'], 'promos': promos,
                    'metricas': res['metricas'], 'resumen': ps.resumen(promos, res['metricas'])})


def refrescar_todo():
    """Job programado (6 h): vuelve a medir los Resultados y rehace las
    sugerencias vencidas de todas las cuentas."""
    import logging
    from core.account_manager import AccountManager
    for a in AccountManager().list_accounts():
        alias = getattr(a, 'alias', '')
        if not alias:
            continue
        try:
            ps.resultados(lambda: _client(alias), alias, forzar=True)
            if ps.vencido(ps.snapshot(alias)):
                ps.recalcular(lambda: _client(alias), alias, esperar=True)
        except Exception:
            logging.getLogger(__name__).exception('[promos] refresco %s', alias)
