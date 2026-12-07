"""
Rutas de "Publicaciones Nuevo" (Blueprint). El `before_request` global las
protege como al resto.

  /publicaciones-nuevo/<alias>                 pantalla
  /publicaciones-nuevo/api/listado             publicaciones filtradas, ordenadas y paginadas + embudo
  /publicaciones-nuevo/api/detalle             plata generada; si es catálogo, estado de la ficha
  /publicaciones-nuevo/api/actualizar          POST: vuelve a leer de ML y trae las ventas de hoy
"""
from flask import Blueprint, jsonify, redirect, render_template, request

from modules import inicio_dashboard as ini
from modules import publicaciones_nuevo as pn

bp = Blueprint('publicaciones_nuevo', __name__)


def _aliases():
    import sys
    app_mod = sys.modules.get('app') or sys.modules['web.app']
    return [a['alias'] for a in app_mod.get_accounts() if a.get('alias')]


def _client(alias):
    from core.account_manager import AccountManager
    return AccountManager().get_client(alias)


def _args():
    """(alias, dias) validados; alias None si no es una cuenta permitida."""
    alias = request.values.get('alias') or ''
    try:
        dias = int(request.values.get('dias', 30))
    except ValueError:
        dias = 30
    return (alias if alias in _aliases() else None), (dias if dias in pn.PERIODOS else 30)


def _datos(alias, dias, forzar=False):
    """(instantánea de ML, filas con ventas del libro, período)."""
    inst = pn.instantanea(lambda: _client(alias), alias, dias, forzar=forzar)
    per = pn.periodo(dias)
    ventas = pn.ventas_por_item(ini.leer_ventas(per['desde'], per['hasta'], alias))
    return inst, pn.armar_filas(inst, ventas), per


def _cuenta_ajena(alias, consulta):
    """Si ML negó /users/{id}/... porque el permiso guardado es de OTRO usuario
    de ML (pasó en nov 2026: Novara quedó con el de NEOBUYBOX), lo dice con nombre."""
    import re
    m = re.match(r'/users/(\d+)/', consulta or '')
    if not alias or not m:
        return None
    try:
        yo = _client(alias).get_me() or {}
    except Exception:
        return None
    if str(yo.get('id')) == m.group(1):
        return None
    return (f'La cuenta {alias} está conectada con el usuario de Mercado Libre '
            f'{yo.get("nickname") or yo.get("id")}, no con el dueño de estas publicaciones. '
            f'Entrá a Mercado Libre con la cuenta correcta y después reconectá {alias} desde '
            'Configuración → Cuentas de Mercado Libre (te va a pedir confirmar el reemplazo).')


def _error(e, alias=None):
    """Mensaje para la pantalla con QUÉ consulta falló y qué dijo ML, para
    poder distinguir un token vencido de un permiso que falta."""
    import json
    import logging
    from core.ml_client import MLApiError
    logging.getLogger(__name__).warning('[pub_nuevo] %r', e)
    if not isinstance(e, MLApiError):
        return f'No se pudieron leer las publicaciones de Mercado Libre ({type(e).__name__}).'
    texto = str(e)
    if texto.startswith('Token refresh failed'):
        return ('El permiso de la cuenta con Mercado Libre venció y no se pudo renovar: '
                'reconectala desde Configuración → Cuentas de Mercado Libre.')
    consulta, _, cuerpo = texto.partition(' failed: ')
    try:
        j = json.loads(cuerpo)
        detalle = j.get('message') or j.get('error') or cuerpo
    except ValueError:
        detalle = cuerpo or texto
    consulta = consulta.replace('GET ', '').split('?')[0]
    if e.status_code in (401, 403):
        ajena = _cuenta_ajena(alias, consulta)
        if ajena:
            return ajena
        if 'policy returned UNAUTHORIZED' in texto:
            # el PolicyAgent de ML: el permiso no trae los alcances que pide esta consulta
            return (f'Mercado Libre no le da permiso a la cuenta{" " + alias if alias else ""} para leer esto. '
                    'Reconectala desde Configuración → Cuentas de Mercado Libre, con la sesión de ML '
                    'iniciada en esa misma cuenta, y aceptá todos los permisos que pida.')
    if e.status_code == 401:
        pre = 'Mercado Libre no aceptó el permiso de la cuenta: reconectala.'
    elif e.status_code == 403:
        pre = 'Mercado Libre negó el acceso.'
    else:
        pre = 'Mercado Libre respondió con error.'
    return f'{pre} (HTTP {e.status_code} en {consulta}: {str(detalle)[:160]})'


@bp.route('/publicaciones-nuevo')
@bp.route('/publicaciones-nuevo/<alias>')
def pantalla(alias=None):
    cuentas = _aliases()
    if not cuentas:
        return render_template('publicaciones_nuevo.html', cuentas=[], alias='')
    if alias not in cuentas:
        return redirect(f'/publicaciones-nuevo/{cuentas[0]}')
    return render_template('publicaciones_nuevo.html', cuentas=cuentas, alias=alias)


@bp.route('/publicaciones-nuevo/api/listado')
def api_listado():
    alias, dias = _args()
    if not alias:
        return jsonify({'ok': False, 'error': 'Cuenta no encontrada'}), 404
    estado = request.args.get('estado', 'activas')
    estado = estado if estado in pn.ESTADOS else 'activas'
    tipo = request.args.get('tipo', 'todas')
    tipo = tipo if tipo in pn.TIPOS else 'todas'
    orden = request.args.get('orden', 'ventas')
    orden = orden if orden in pn.ORDENES else 'ventas'
    try:
        n = max(1, int(request.args.get('pagina', 1)))
    except ValueError:
        n = 1
    try:
        inst, filas, per = _datos(alias, dias)
    except Exception as e:
        return jsonify({'ok': False, 'error': _error(e, alias)}), 502
    sel = pn.ordenar(pn.filtrar(filas, estado, tipo, request.args.get('q', '')), orden)
    return jsonify({
        'ok': True, 'total': len(sel), 'total_cuenta': len(filas), 'pagina': n,
        'paginas': max(1, -(-len(sel) // pn.POR_PAGINA)),
        'filas': pn.pagina(sel, n), 'embudo': pn.embudo(sel),
        'actualizado': inst['actualizado'],
        'desde': per['desde'].isoformat(), 'hasta': per['hasta'].isoformat(),
        'hay_ads': inst.get('ads') is not None,
        'preguntas_completo': inst.get('preguntas_completo', True),
    })


@bp.route('/publicaciones-nuevo/api/detalle')
def api_detalle():
    alias, dias = _args()
    item_id = (request.args.get('item_id') or '').strip().upper()
    if not alias or not item_id:
        return jsonify({'ok': False, 'error': 'Faltan datos'}), 400
    try:
        inst, filas, per = _datos(alias, dias)
    except Exception as e:
        return jsonify({'ok': False, 'error': _error(e, alias)}), 502
    fila = next((f for f in filas if f['item_id'] == item_id), None)
    if not fila:
        return jsonify({'ok': False, 'error': 'La publicación no está en esta cuenta'}), 404

    ventas = ini.leer_ventas(per['desde'], per['hasta'], alias)
    ventas_ant = ini.leer_ventas(per['desde_ant'], per['hasta_ant'], alias)
    d = pn.detalle_ventas(item_id, ventas, ventas_ant, per)
    m = ini.margenes(per['desde'], per['hasta'], alias).get(item_id) or {}
    d['ganancia'] = None if m.get('sin_costo', True) else m.get('ganancia')
    d['margen_pct'] = None if m.get('sin_costo', True) else m.get('margen')
    d['catalogo'] = None
    if fila['catalogo']:
        try:
            d['catalogo'] = pn.competencia_catalogo(_client(alias), item_id)
        except Exception:
            d['catalogo'] = {'color': 'gris', 'texto': 'No se pudo leer la competencia de la ficha',
                             'rival': None, 'motivos': [], 'razones': []}
    return jsonify({'ok': True, 'item_id': item_id, 'dias': dias, **d})


@bp.route('/publicaciones-nuevo/api/actualizar', methods=['POST'])
def api_actualizar():
    alias, dias = _args()
    if not alias:
        return jsonify({'ok': False, 'error': 'Cuenta no encontrada'}), 404
    try:
        ini.refrescar_ventas_de_hoy([alias])
    except Exception:
        pass        # sin las de hoy igual se puede mostrar lo demás
    try:
        inst = pn.instantanea(lambda: _client(alias), alias, dias, forzar=True)
    except Exception as e:
        return jsonify({'ok': False, 'error': _error(e, alias)}), 502
    return jsonify({'ok': True, 'actualizado': inst['actualizado']})
