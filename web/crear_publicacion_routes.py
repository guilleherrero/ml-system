"""
Rutas de "Crear Publicaciones" (Blueprint). El `before_request` global las
protege como al resto.

  /crear-publicacion/<alias>                   pantalla (?borrador=<id> retoma uno)
  /crear-publicacion/api/categorias            categorías sugeridas para el producto
  /crear-publicacion/api/catalogo              ¿ya existe en el catálogo de ML? + precios de la competencia
  /crear-publicacion/api/atributos     GET/POST ficha de la categoría (obligatorios primero) + lo que propuso la IA
  /crear-publicacion/api/ia            POST    corre el motor de Optimizar con IA (cuesta)
  /crear-publicacion/api/ia/<id>               estado de esa corrida
  /crear-publicacion/api/foto          POST    sube una foto a ML (+ revisión oficial de la principal)
  /crear-publicacion/api/diagnostico   POST    revisión de ML de la foto principal
  /crear-publicacion/api/margen        POST    margen real con los cargos de ML a ese precio
  /crear-publicacion/api/puntaje       POST    puntaje de calidad 0–100 y lo que falta
  /crear-publicacion/api/borrador      POST    guarda el borrador
  /crear-publicacion/api/borrador/<id>  GET / DELETE
  /crear-publicacion/api/publicar      POST    publica en ML (la pantalla ya pidió confirmación)
  /crear-publicacion/api/duplicar/lista        publicaciones propias para duplicar (?q= título o MLA)
  /crear-publicacion/api/duplicar/copiar       copia una publicación al borrador (solo lee la original)
  /crear-publicacion/api/duplicar/ia   POST    título y descripción nuevos según el motivo (Haiku, centavos)

  ?duplicar=<MLA…> abre el alta con esa publicación ya elegida para duplicar.
"""
from flask import Blueprint, jsonify, redirect, render_template, request

from core.ml_client import MLApiError
from modules import crear_publicacion as cp
from modules import duplicar_publicacion as dp
from web.calculadora_routes import ESCALONES

bp = Blueprint('crear_publicacion', __name__)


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
    a = request.values.get('alias') or (request.get_json(silent=True) or {}).get('alias') or ''
    return a if a in _aliases() else None


def _error_ml(e, alias=None):
    from web.publicaciones_nuevo_routes import _error
    return _error(e, alias)


def _con_cuenta(fn):
    alias = _alias()
    if not alias:
        return jsonify({'ok': False, 'error': 'Cuenta no encontrada'}), 404
    try:
        return jsonify({'ok': True, **(fn(alias) or {})})
    except cp.NoSePuede as e:
        return jsonify({'ok': False, 'error': str(e)}), 409
    except ValueError as e:
        return jsonify({'ok': False, 'error': str(e)}), 400
    except Exception as e:
        return jsonify({'ok': False, 'error': _error_ml(e, alias)}), 502


def _modalidad(clave):
    for k, nombre, lt, tag in ESCALONES:
        if k == str(clave):
            return nombre, lt, tag
    return ESCALONES[0][1], ESCALONES[0][2], ESCALONES[0][3]


def _dims(pk):
    try:
        return f"{int(float(pk['alto']))}x{int(float(pk['ancho']))}x{int(float(pk['largo']))},{int(float(pk['peso']))}"
    except (KeyError, TypeError, ValueError):
        return ''


def _margen(alias, b):
    """(margen, detalle) con los cargos reales de ML al precio elegido."""
    costo = (b.get('producto') or {}).get('costo')
    precio = b.get('precio')
    cat = (b.get('categoria') or {}).get('id')
    if not (costo and precio and cat):
        return None, None
    _, lt, tag = _modalidad(b.get('modalidad'))
    t = cp.cobro(_client(alias), alias, cat, float(precio), lt, tag, _dims(b.get('paquete') or {}),
                 bool(b.get('envio_gratis')))
    if not t:
        return None, None
    p, c = float(precio), float(costo)
    m = t.margen(p, c)
    return m, {'margen': m, 'ganancia': round(t.ganancia(p, c)), 'comision': round(p * t.comision),
               'impuestos': round(p * t.impuestos), 'cargo_fijo': round(t.fijo), 'envio': round(t.envio),
               'envio_estimado': t.envio_estimado}


@bp.route('/crear-publicacion')
@bp.route('/crear-publicacion/<alias>')
def pantalla(alias=None):
    cuentas = _aliases()
    if not cuentas:
        return render_template('crear_publicacion.html', cuentas=[], alias='', modalidades=[], garantias=cp.GARANTIAS,
                               costo_ia=cp.COSTO_IA_USD, borradores=[], duplicar='', motivos=list(dp.MOTIVOS.items()))
    if alias not in cuentas:
        q = request.query_string.decode()
        return redirect(f'/crear-publicacion/{cuentas[0]}' + (f'?{q}' if q else ''))
    return render_template('crear_publicacion.html', cuentas=cuentas, alias=alias,
                           modalidades=[(k, n) for k, n, _, _ in ESCALONES], garantias=cp.GARANTIAS,
                           costo_ia=cp.COSTO_IA_USD, borradores=cp.lista_borradores(alias),
                           borrador_id=request.args.get('borrador', ''),
                           duplicar=(request.args.get('duplicar') or '').strip().upper(), motivos=list(dp.MOTIVOS.items()))


@bp.route('/crear-publicacion/api/categorias')
def api_categorias():
    q = (request.args.get('q') or '').strip()
    return _con_cuenta(lambda a: {'categorias': cp.categorias(_client(a), q) if q else []})


@bp.route('/crear-publicacion/api/catalogo')
def api_catalogo():
    q = (request.args.get('q') or '').strip()
    pid = request.args.get('product_id') or ''

    def fn(a):
        c = _client(a)
        if pid:
            return cp.competencia_catalogo(c, pid)
        return {'productos': cp.productos_catalogo(c, q, request.args.get('category_id', '')) if q else []}
    return _con_cuenta(fn)


@bp.route('/crear-publicacion/api/atributos', methods=['GET', 'POST'])
def api_atributos():
    """Atributos de la categoría; con POST {ficha} además ubica lo que propuso la IA."""
    d = request.get_json(silent=True) or {}
    cat = request.values.get('category_id') or d.get('category_id') or ''

    def fn(a):
        attrs = cp.atributos_categoria(_client(a), cat) if cat else []
        return {'atributos': attrs, 'valores_ia': cp.mapear_ficha_ia(attrs, d.get('ficha') or [])}
    return _con_cuenta(fn)


@bp.route('/crear-publicacion/api/ia', methods=['POST'])
def api_ia():
    d = request.get_json(silent=True) or {}

    def fn(a):
        prod = d.get('producto') or {}
        idea = ' '.join(x for x in (prod.get('nombre'), prod.get('marca'), prod.get('modelo')) if x).strip()
        if not idea:
            raise ValueError('Cargá el nombre del producto primero.')
        return {'trabajo': cp.lanzar_ia(_client(a), idea, float(d.get('precio') or 0),
                                         d.get('competidores') or None)}
    return _con_cuenta(fn)


@bp.route('/crear-publicacion/api/ia/<tid>')
def api_ia_estado(tid):
    import re
    if not re.fullmatch(r'[0-9a-f]{12,32}', tid or ''):
        return jsonify({'ok': False, 'error': 'Corrida inválida.'}), 400
    t = cp.estado_ia(tid)
    if not t:
        return jsonify({'ok': False, 'error': 'Esa corrida ya no existe (¿se reinició el servidor?). Volvé a generar.'}), 404
    return jsonify({'ok': True, **{k: v for k, v in t.items() if k != 'inicio'}})


@bp.route('/crear-publicacion/api/foto', methods=['POST'])
def api_foto():
    f = request.files.get('foto')

    def fn(a):
        if not f:
            raise ValueError('No llegó ninguna foto.')
        if (f.mimetype or '') not in ('image/jpeg', 'image/png', 'image/jpg'):
            raise ValueError('ML acepta solo JPG o PNG.')
        contenido = f.read()
        if len(contenido) > 10 * 1024 * 1024:
            raise ValueError('La foto pesa más de 10 MB (el máximo de ML).')
        c = _client(a)
        foto = cp.subir_foto(c, contenido, f.filename or 'foto.jpg', f.mimetype)
        if request.form.get('principal') == '1' and request.form.get('category_id'):
            foto['diagnostico'] = cp.diagnostico_foto(c, foto['id'], request.form['category_id'],
                                                      request.form.get('titulo', ''))
        return {'foto': foto}
    return _con_cuenta(fn)


@bp.route('/crear-publicacion/api/diagnostico', methods=['POST'])
def api_diagnostico():
    d = request.get_json(silent=True) or {}
    return _con_cuenta(lambda a: {'diagnostico': cp.diagnostico_foto(
        _client(a), d.get('picture_id', ''), d.get('category_id', ''), d.get('titulo', ''))})


@bp.route('/crear-publicacion/api/margen', methods=['POST'])
def api_margen():
    b = request.get_json(silent=True) or {}
    return _con_cuenta(lambda a: {'detalle': _margen(a, b)[1]})


@bp.route('/crear-publicacion/api/puntaje', methods=['POST'])
def api_puntaje():
    b = request.get_json(silent=True) or {}
    return jsonify({'ok': True, **cp.puntaje(b, b.get('_atributos') or []),
                    'parecido': dp.parecido(b), 'diferencias': dp.diferencias(b)})


@bp.route('/crear-publicacion/api/borrador', methods=['POST'])
def api_guardar():
    b = request.get_json(silent=True) or {}
    b.pop('_atributos', None)
    return _con_cuenta(lambda a: {'borrador': cp.guardar_borrador(a, {k: v for k, v in b.items() if k != 'alias'})})


@bp.route('/crear-publicacion/api/borrador/<bid>', methods=['GET', 'DELETE'])
def api_borrador(bid):
    def fn(a):
        if request.method == 'DELETE':
            cp.borrar_borrador(a, bid)
            return {}
        b = cp.borradores(a).get(bid)
        if not b:
            raise ValueError('Ese borrador no existe.')
        return {'borrador': b}
    return _con_cuenta(fn)


@bp.route('/crear-publicacion/api/publicar', methods=['POST'])
def api_publicar():
    b = request.get_json(silent=True) or {}

    def fn(a):
        c = _client(a)
        cat = (b.get('categoria') or {}).get('id')
        if not cat:
            raise cp.NoSePuede('Falta la categoría.')
        m, _ = _margen(a, b)                          # margen recalculado acá, con cargos reales de ML
        _, lt, tag = _modalidad(b.get('modalidad'))
        if b.get('origen'):                           # duplicado: la original solo se lee
            up = cp.es_vendedor_up(c)
            errores = dp.validar_duplicado(b, up)
            if errores:
                raise cp.NoSePuede(' '.join(errores))
            if dp.misma_up(b, up):
                r = dp.publicar_condicion(c, a, b, lt, tag, m)
            else:
                if b['duplicado']['motivo'] == 'variante' and b['origen'].get('family_name'):
                    b['family_name'] = b['origen']['family_name']   # ML la agrupa con la original
                r = cp.publicar(c, a, b, cp.atributos_categoria(c, cat), lt, tag, m, up)
        else:
            attrs = cp.atributos_categoria(c, cat)    # se vuelven a leer: no se confía en la pantalla
            r = cp.publicar(c, a, b, attrs, lt, tag, m)
        b2 = {k: v for k, v in b.items() if k not in ('alias', '_atributos')}
        b2['publicada'] = {'item_id': r['item_id'], 'permalink': r.get('permalink')}
        cp.guardar_borrador(a, b2)
        return {'publicacion': r}
    return _con_cuenta(fn)


@bp.route('/crear-publicacion/api/duplicar/lista')
def api_duplicar_lista():
    def fn(a):
        filas = dp.listar(_client(a), a, refrescar=request.args.get('refrescar') == '1')
        return {'publicaciones': dp.buscar(filas, request.args.get('q', ''))[:60], 'total': len(filas)}
    return _con_cuenta(fn)


@bp.route('/crear-publicacion/api/duplicar/copiar')
def api_duplicar_copiar():
    iid = (request.args.get('item_id') or '').strip().upper().replace('-', '')
    def fn(a):
        c = _client(a)
        return {**dp.copiar(c, a, iid, request.args.get('motivo')), 'vendedor_up': cp.es_vendedor_up(c)}
    return _con_cuenta(fn)


@bp.route('/crear-publicacion/api/duplicar/ia', methods=['POST'])
def api_duplicar_ia():
    import sys
    b = request.get_json(silent=True) or {}
    app_mod = sys.modules.get('app') or sys.modules['web.app']
    tokens = lambda m, i, o: app_mod._log_token_usage('Crear publicación — duplicar con IA', m, i, o)
    return _con_cuenta(lambda a: {'ia': dp.adaptar_ia(b, tokens)})
