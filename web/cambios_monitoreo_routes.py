"""
Rutas de "Cambios y Monitoreo" (Blueprint). El `before_request` global las
protege como al resto.

  /cambios/<alias>                    pantalla (?tab=monitoreo abre la segunda pestaña)
  /cambios/api/sugerencias            lista de publicaciones con sus sugerencias
  /cambios/api/actualizar      POST   vuelve a analizar todo en segundo plano
  /cambios/api/aplicar         POST   cambia en ML (la pantalla ya pidió confirmación)
  /cambios/api/descartar       POST
  /cambios/api/posponer        POST
  /cambios/api/monitoreo              cambios aplicados con antes/después
  /cambios/api/revertir        POST   vuelve al valor anterior
"""
from flask import Blueprint, jsonify, redirect, render_template, request, session

from modules import cambios_monitoreo as cm

bp = Blueprint('cambios_monitoreo', __name__)


def _aliases():
    import sys
    app_mod = sys.modules.get('app') or sys.modules['web.app']
    return [a['alias'] for a in app_mod.get_accounts() if a.get('alias')]


def _client(alias):
    from core.account_manager import AccountManager
    c = AccountManager().get_client(alias)
    c._ensure_token()
    return c


def _alias():
    a = request.values.get('alias') or ''
    return a if a in _aliases() else None


def _por():
    return session.get('username') or 'usuario'


def _error_ml(e):
    from web.publicaciones_nuevo_routes import _error
    return _error(e)


@bp.route('/cambios')
@bp.route('/cambios/<alias>')
def pantalla(alias=None):
    cuentas = _aliases()
    if not cuentas:
        return render_template('cambios_monitoreo.html', cuentas=[], alias='', tab='cambios')
    if alias not in cuentas:
        return redirect(f'/cambios/{cuentas[0]}' + ('?tab=monitoreo' if request.args.get('tab') == 'monitoreo' else ''))
    tab = 'monitoreo' if request.args.get('tab') == 'monitoreo' else 'cambios'
    return render_template('cambios_monitoreo.html', cuentas=cuentas, alias=alias, tab=tab,
                           tipos=[(t, cm.NOMBRE_TIPO[t]) for t in cm.TIPOS])


@bp.route('/cambios/api/sugerencias')
def api_sugerencias():
    alias = _alias()
    if not alias:
        return jsonify({'ok': False, 'error': 'Cuenta no encontrada'}), 404
    snap = cm.sugerencias(alias)
    if cm.vencido(snap):
        cm.recalcular(lambda: _client(alias), alias)
    prog = cm.calculando(alias)
    err = (cm._progreso.get(alias) or {}).get('error') if not prog else None
    if not snap:
        if err:
            return jsonify({'ok': False, 'error': _texto_error(err)}), 502
        return jsonify({'ok': True, 'calculando': prog or {'hecho': 0, 'total': 0}, 'items': []})
    tipo = request.args.get('tipo', '')
    prioridad = request.args.get('prioridad', '')
    ocultas = cm.ocultas(cm.registro(alias))
    items = cm.filtrar_items(snap['items'], ocultas,
                             tipo if tipo in cm.TIPOS else '',
                             prioridad if prioridad in cm.PRIORIDADES else '',
                             request.args.get('q', ''))
    return jsonify({'ok': True, 'items': items, 'actualizado': snap['actualizado'],
                    'calculando': prog, 'error_ultimo': _texto_error(err) if err else None,
                    'total_sugerencias': sum(len(i['sugerencias']) for i in items),
                    'total_cuenta': sum(1 for i in snap['items'] for s in i['sugerencias'] if s['id'] not in ocultas)})


def _texto_error(err: str) -> str:
    if 'Token refresh failed' in err:
        return ('El permiso de la cuenta con Mercado Libre venció: reconectala desde '
                'Configuración → Cuentas de Mercado Libre.')
    return f'No se pudieron analizar las publicaciones ({err[:200]}).'


@bp.route('/cambios/api/actualizar', methods=['POST'])
def api_actualizar():
    alias = _alias()
    if not alias:
        return jsonify({'ok': False, 'error': 'Cuenta no encontrada'}), 404
    lanzado = cm.recalcular(lambda: _client(alias), alias)
    return jsonify({'ok': True, 'lanzado': lanzado})


def _accion(fn):
    alias = _alias()
    if not alias:
        return jsonify({'ok': False, 'error': 'Cuenta no encontrada'}), 404
    try:
        return jsonify({'ok': True, **(fn(alias) or {})})
    except cm.NoSePuede as e:
        return jsonify({'ok': False, 'error': str(e)}), 409
    except Exception as e:
        return jsonify({'ok': False, 'error': _error_ml(e)}), 502


@bp.route('/cambios/api/aplicar', methods=['POST'])
def api_aplicar():
    sid = request.values.get('id', '')
    return _accion(lambda a: {'cambio': cm.aplicar(_client(a), a, sid, _por())})


@bp.route('/cambios/api/descartar', methods=['POST'])
def api_descartar():
    sid = request.values.get('id', '')
    return _accion(lambda a: cm.descartar(a, sid))


@bp.route('/cambios/api/posponer', methods=['POST'])
def api_posponer():
    sid = request.values.get('id', '')
    return _accion(lambda a: {'hasta': cm.posponer(a, sid)})


@bp.route('/cambios/api/revertir', methods=['POST'])
def api_revertir():
    cid = request.values.get('id', '')
    return _accion(lambda a: {'cambio': cm.revertir(_client(a), a, cid, _por())})


@bp.route('/cambios/api/monitoreo')
def api_monitoreo():
    alias = _alias()
    if not alias:
        return jsonify({'ok': False, 'error': 'Cuenta no encontrada'}), 404
    try:
        mon = cm.monitoreo(lambda: _client(alias), alias, forzar=request.args.get('forzar') == '1')
    except Exception as e:
        return jsonify({'ok': False, 'error': _error_ml(e)}), 502
    cambios = cm.registro(alias)['cambios']
    return jsonify({'ok': True, 'actualizado': mon['actualizado'], 'cambios': cambios,
                    'metricas': mon['metricas'], 'resumen': cm.resumen(cambios, mon['metricas'])})


def refrescar_todo():
    """Job programado: vuelve a medir el Monitoreo de todas las cuentas y
    rehace las sugerencias vencidas."""
    from core.account_manager import AccountManager
    for a in AccountManager().list_accounts():
        alias = getattr(a, 'alias', '')
        if not alias:
            continue
        try:
            cm.monitoreo(lambda: _client(alias), alias, forzar=True)
            if cm.vencido(cm.sugerencias(alias)):
                cm.recalcular(lambda: _client(alias), alias, esperar=True)
        except Exception:
            import logging
            logging.getLogger(__name__).exception('[cambios] refresco %s', alias)
