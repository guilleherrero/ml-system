"""
Rutas de "Clientes" (Blueprint). El `before_request` global las protege.

  /clientes/<alias>                      pantalla (?tab=preguntas abre la segunda pestaña)
  /clientes/api/reputacion               color, métricas, distancia al límite y tendencia
  /clientes/api/reclamos                 los que esperan acción nuestra + archivo
  /clientes/api/reclamo/<id>             mensajes y resoluciones del reclamo
  /clientes/api/reclamo-accion    POST   responder / devolución / reembolso (ya confirmado)
  /clientes/api/preguntas                conversaciones con preguntas sin responder
  /clientes/api/borrador          POST   borrador con IA (no envía nada)
  /clientes/api/responder         POST   publica la respuesta (ya confirmado)
  /clientes/api/quitar            POST   saca una conversación de pendientes sin responder
  /clientes/api/volver            POST   deshace lo anterior
  /clientes/api/firma             POST   firma de la tienda para las respuestas
"""
from flask import Blueprint, jsonify, redirect, render_template, request, session

from modules import clientes as cl
from modules import postventa as pv

bp = Blueprint('clientes', __name__)


def _app():
    import sys
    return sys.modules.get('app') or sys.modules['web.app']


def _aliases():
    return [a['alias'] for a in _app().get_accounts() if a.get('alias')]


def _client(alias):
    from core.account_manager import AccountManager
    c = AccountManager().get_client(alias)
    c._ensure_token()
    return c


def _alias():
    a = request.values.get('alias') or (request.get_json(silent=True) or {}).get('alias') or ''
    return a if a in _aliases() else None


def _por():
    return session.get('username') or 'usuario'


def _error(e, alias=None):
    from web.publicaciones_nuevo_routes import _error as err
    return err(e, alias)


def _tokens(funcion):
    return lambda m, i, o: _app()._log_token_usage(funcion, m, i, o)


def _json(fn):
    alias = _alias()
    if not alias:
        return jsonify({'ok': False, 'error': 'Cuenta no encontrada'}), 404
    try:
        return jsonify({'ok': True, **(fn(alias) or {})})
    except (cl.NoSePuede, ValueError) as e:
        return jsonify({'ok': False, 'error': str(e)}), 409
    except Exception as e:
        return jsonify({'ok': False, 'error': _error(e, alias)}), 502


@bp.route('/clientes')
@bp.route('/clientes/<alias>')
def pantalla(alias=None):
    cuentas = _aliases()
    tab = 'preguntas' if request.args.get('tab') == 'preguntas' else 'reclamos'
    if cuentas and alias not in cuentas:
        return redirect(f'/clientes/{cuentas[0]}' + ('?tab=preguntas' if tab == 'preguntas' else ''))
    return render_template('clientes.html', cuentas=cuentas, alias=alias or '', tab=tab,
                           firma=cl.firma(alias) if alias else '', largo_max=cl.LARGO_MAX)


@bp.route('/clientes/api/reputacion')
def api_reputacion():
    return _json(lambda a: {'reputacion': cl.reputacion(_client(a), a)})


@bp.route('/clientes/api/reclamos')
def api_reclamos():
    return _json(lambda a: cl.reclamos(_client(a), a))


@bp.route('/clientes/api/reclamo/<claim_id>')
def api_reclamo(claim_id):
    return _json(lambda a: {'detalle': pv.detalle_reclamo(_client(a), claim_id)})


@bp.route('/clientes/api/reclamo-accion', methods=['POST'])
def api_reclamo_accion():
    d = request.get_json(silent=True) or {}

    def hacer(a):
        if d.get('accion', '').startswith('send_message'):
            probs = [p for p in cl.revisar(d.get('texto', '')) if 'caracteres' not in p]
            if probs:
                raise cl.NoSePuede(' '.join(probs))
        r = pv.ejecutar_accion(_client(a), d.get('claim_id'), d.get('accion', ''),
                               d.get('texto', ''), d.get('porcentaje'))
        _app()._audit('RECLAMO_ACCION', alias=a, claim_id=d.get('claim_id'), accion=d.get('accion'),
                      porcentaje=d.get('porcentaje'))
        return {'respuesta': r}
    return _json(hacer)


@bp.route('/clientes/api/preguntas')
def api_preguntas():
    return _json(lambda a: {'conversaciones': cl.preguntas(_client(a), a)})


@bp.route('/clientes/api/borrador', methods=['POST'])
def api_borrador():
    from modules import clientes_ia as ia
    d = request.get_json(silent=True) or {}

    def hacer(a):
        c = _client(a)
        firma = cl.firma(a)
        if d.get('tipo') == 'reclamo':
            r, det = cl.reclamo_completo(c, d.get('id'))
            return {'borrador': ia.borrador_reclamo(c, r, det, firma, d.get('anterior', ''),
                                                    _tokens('Clientes — borrador reclamo'))}
        conv = cl.conversacion(c, d.get('id', ''))
        return {'borrador': ia.borrador_pregunta(c, a, conv, firma, d.get('anterior', ''),
                                                 _tokens('Clientes — borrador pregunta'))}
    return _json(hacer)


@bp.route('/clientes/api/responder', methods=['POST'])
def api_responder():
    d = request.get_json(silent=True) or {}

    def hacer(a):
        c = _client(a)
        conv = cl.conversacion(c, d.get('id', ''))
        ids = cl.responder(c, a, conv, d.get('texto', ''), _por())
        _app()._audit('PREGUNTA_RESPONDER', alias=a, conversacion=conv['id'], preguntas=ids)
        try:   # Cerebro 1.1: mismo registro que la pantalla vieja de preguntas
            m = _app()
            m._cerebro_registrar(
                a, tipo='respuesta', item_id=conv['item_id'], origen='usuario',
                hipotesis='responder la pregunta destraba la compra y mejora la conversion de la publicacion',
                estado_previo=m._cerebro_estado_previo(a, conv['item_id']),
                detalle={'question_id': ids[0] if ids else None, 'largo': len(d.get('texto', ''))},
                ejecutado_por='api:clientes-responder')
        except Exception:
            pass
        return {'respondidas': ids}
    return _json(hacer)


@bp.route('/clientes/api/quitar', methods=['POST'])
def api_quitar():
    """Saca una conversación de pendientes sin responderla (no toca ML)."""
    d = request.get_json(silent=True) or {}

    def hacer(a):
        conv = cl.conversacion(_client(a), d.get('id', ''))
        return {'claves': cl.quitar(a, conv)}
    return _json(hacer)


@bp.route('/clientes/api/volver', methods=['POST'])
def api_volver():
    d = request.get_json(silent=True) or {}
    return _json(lambda a: {'vueltas': cl.volver(a, d.get('claves') or [])})


@bp.route('/clientes/api/firma', methods=['POST'])
def api_firma():
    d = request.get_json(silent=True) or {}
    return _json(lambda a: {'firma': cl.guardar_firma(a, d.get('firma', ''))})
