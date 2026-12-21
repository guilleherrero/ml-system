"""
Rutas del sistema contable (Blueprint).

Va en un archivo aparte y no dentro de web/app.py a propósito: app.py ya tiene
20.000 líneas, y el registro del blueprint son dos líneas allá. El
`before_request` global de la app protege estas rutas igual que al resto.

Pantallas:
  /contabilidad                → dashboard: resultado del período y por mes
  /contabilidad/movimientos    → el libro, con filtros
  /contabilidad/pendientes     → bandeja de lo que no se pudo clasificar
  /contabilidad/gastos         → alta manual (proveedores, impuestos, otros)
  /contabilidad/costos         → carga masiva de costos de mercadería
  /contabilidad/importar       → disparar importaciones y ver su historial
"""
import threading
from datetime import date, datetime, timedelta

import csv
import io

from flask import (
    Blueprint, Response, flash, jsonify, redirect, render_template, request,
    url_for,
)

from modules import contabilidad as cont
from modules import contabilidad_cierre as cierre

bp = Blueprint('contabilidad', __name__, url_prefix='/contabilidad')

# Estado en memoria de las importaciones en curso, por cuenta. Solo para que la
# UI sepa que hay algo corriendo; el dato duro y persistente está en
# cont_import_runs.
_importando = {}
_lock = threading.Lock()


@bp.app_template_filter('pesos')
def _filtro_pesos(valor, decimales=0):
    """
    Formato argentino: separador de miles con punto y decimal con coma.
    El signo se muestra explícito en los negativos porque en una pantalla
    contable confundir un ingreso con un egreso es el peor error posible.
    """
    try:
        num = float(valor or 0)
    except (TypeError, ValueError):
        return '—'
    txt = f'{abs(num):,.{decimales}f}'
    txt = txt.replace(',', '@').replace('.', ',').replace('@', '.')
    return f'-${txt}' if num < 0 else f'${txt}'


@bp.app_template_filter('pct')
def _filtro_pct(valor, decimales=1):
    """Porcentaje a la argentina: 26,5%. Vacío si no hay valor."""
    if valor is None:
        return ''
    try:
        num = float(valor)
    except (TypeError, ValueError):
        return ''
    if round(num, decimales) == 0:
        num = 0.0          # sin '-0,0%'
    return f'{num:.{decimales}f}'.replace('.', ',') + '%'


@bp.app_template_filter('fecha_corta')
def _filtro_fecha_corta(valor):
    if not valor:
        return '—'
    try:
        return datetime.fromisoformat(str(valor)).strftime('%d/%m/%y')
    except ValueError:
        return str(valor)[:10]


@bp.app_template_filter('fecha_hora')
def _filtro_fecha_hora(valor):
    if not valor:
        return '—'
    try:
        return datetime.fromisoformat(str(valor)).strftime('%d/%m %H:%M')
    except ValueError:
        return str(valor)[:16]


def _accounts():
    """Cuentas ML para la sidebar. Import diferido: app.py importa este módulo."""
    try:
        # El app.py ya cargado: en producción gunicorn lo carga como `app` (corre
        # desde web/) e importar `web.app` cargaba una segunda copia, con otro scheduler.
        import sys
        return (sys.modules.get('app') or sys.modules['web.app']).get_accounts()
    except Exception:
        return []


def _fecha(valor, default):
    if not valor:
        return default
    try:
        return datetime.strptime(str(valor).strip(), '%Y-%m-%d').date()
    except ValueError:
        return default


def _rango_pedido():
    """
    Rango del request. `mes=YYYY-MM` manda sobre desde/hasta. Por defecto: el
    mes en curso, que es como se lee el negocio.
    """
    import calendar
    hoy = date.today()
    mes = (request.args.get('mes') or '').strip()
    try:
        y, m = (int(x) for x in mes.split('-'))
        return date(y, m, 1), date(y, m, calendar.monthrange(y, m)[1])
    except ValueError:
        pass
    desde = _fecha(request.args.get('desde'), hoy.replace(day=1))
    hasta = _fecha(request.args.get('hasta'), hoy)
    if hasta < desde:
        desde, hasta = hasta, desde
    return desde, hasta


def _ctx_base():
    from modules import contabilidad_productos as cp
    return {
        'objetivo': float(cp.objetivo_guardado() * 100),
        'accounts': _accounts(),
        'cuentas_libro': cont.listar_cuentas(),
        'rubros': cont.listar_rubros(),
    }


# ══════════════════════════════════════════════════════════════════════════════
# DASHBOARD
# ══════════════════════════════════════════════════════════════════════════════

@bp.route('/')
def dashboard():
    desde, hasta = _rango_pedido()
    cuenta = request.args.get('cuenta') or None
    vista = request.args.get('vista') or 'neto'
    incluir_costos = vista != 'bruto'

    # Valúa las ventas que entraron sin CMV (barato: saltea las ya valuadas)
    try:
        cierre.aplicar_cmv(desde, hasta, cuenta, solo_faltantes=True)
    except Exception:
        pass

    resumen = cont.resumen(desde, hasta, cuenta, incluir_costos=incluir_costos)
    try:
        liberado = cont.liberado_ml(desde, hasta, cuenta)
    except Exception:
        liberado = None
    por_cuenta = []
    cuentas = cont.listar_cuentas()
    if len(cuentas) > 1 and not cuenta:
        for alias in cuentas:
            r = cont.resumen(desde, hasta, alias, incluir_costos=incluir_costos)
            por_cuenta.append({
                'cuenta': alias,
                'ingresos': r['totales']['ingresos'],
                'resultado': r['totales']['resultado'],
                'margen_pct': r['margen_pct'],
            })

    faltan_costos = cierre.items_sin_costo(cuenta, desde)

    return render_template(
        'contabilidad.html',
        resumen=resumen,
        liberado=liberado,
        desde=desde.isoformat(),
        hasta=hasta.isoformat(),
        cuenta_sel=cuenta or '',
        vista=vista,
        por_cuenta=por_cuenta,
        faltan_costos=faltan_costos[:10],
        cant_faltan_costos=len(faltan_costos),
        pendientes=len(cont.pendientes(cuenta, limite=500)),
        **_ctx_base(),
    )


# ══════════════════════════════════════════════════════════════════════════════
# LIBRO DE MOVIMIENTOS
# ══════════════════════════════════════════════════════════════════════════════

@bp.route('/movimientos')
def movimientos():
    desde, hasta = _rango_pedido()
    try:
        pagina = int(request.args.get('pagina', 1))
    except ValueError:
        pagina = 1

    datos = cont.listar_movimientos(
        desde=desde, hasta=hasta,
        cuenta_alias=request.args.get('cuenta') or None,
        rubro_codigo=request.args.get('rubro') or None,
        origen=request.args.get('origen') or None,
        texto=request.args.get('q') or None,
        ambito=request.args.get('ambito') or None,
        solo_computables=request.args.get('computables') == '1',
        pagina=pagina,
    )

    return render_template(
        'contabilidad_movimientos.html',
        datos=datos,
        desde=desde.isoformat(),
        hasta=hasta.isoformat(),
        filtros={
            'cuenta': request.args.get('cuenta', ''),
            'rubro': request.args.get('rubro', ''),
            'origen': request.args.get('origen', ''),
            'q': request.args.get('q', ''),
            'ambito': request.args.get('ambito', ''),
            'computables': request.args.get('computables', ''),
        },
        **_ctx_base(),
    )


# ══════════════════════════════════════════════════════════════════════════════
# BANDEJA DE PENDIENTES
# ══════════════════════════════════════════════════════════════════════════════

@bp.route('/pendientes')
def pendientes():
    cuenta = request.args.get('cuenta') or None
    filas = cont.pendientes(cuenta, limite=300)
    return render_template(
        'contabilidad_pendientes.html',
        filas=filas,
        cuenta_sel=cuenta or '',
        **_ctx_base(),
    )


@bp.route('/api/asignar-rubro', methods=['POST'])
def api_asignar_rubro():
    data = request.get_json(silent=True) or request.form
    try:
        mov_id = int(data.get('movimiento_id'))
    except (TypeError, ValueError):
        return jsonify({'ok': False, 'error': 'movimiento_id inválido'}), 400
    rubro = (data.get('rubro') or '').strip()
    crear_regla = str(data.get('crear_regla', '')).lower() in ('1', 'true', 'on', 'si')
    try:
        res = cont.asignar_rubro(mov_id, rubro, crear_regla=crear_regla)
        return jsonify(res)
    except ValueError as e:
        return jsonify({'ok': False, 'error': str(e)}), 400
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)[:200]}), 500


@bp.route('/api/reclasificar', methods=['POST'])
def api_reclasificar():
    """Vuelve a pasar las reglas sobre lo que quedó sin clasificar."""
    cuenta = (request.form.get('cuenta') or None)
    try:
        res = cont.reclasificar_pendientes(cuenta)
        flash(f'Reclasificados {res["reclasificados"]} de {res["revisados"]} '
              f'movimientos revisados.', 'success')
    except Exception as e:
        flash(f'Error al reclasificar: {e}', 'danger')
    return redirect(url_for('contabilidad.pendientes', cuenta=cuenta or ''))


# ══════════════════════════════════════════════════════════════════════════════
# GASTOS MANUALES
# ══════════════════════════════════════════════════════════════════════════════

@bp.route('/gastos', methods=['GET', 'POST'])
def gastos():
    if request.method == 'POST':
        f = request.form
        try:
            monto = (f.get('monto') or '').strip().replace('$', '').replace(' ', '')
            if ',' in monto and '.' in monto:
                monto = (monto.replace('.', '').replace(',', '.')
                         if monto.rfind(',') > monto.rfind('.')
                         else monto.replace(',', ''))
            elif ',' in monto:
                monto = monto.replace(',', '.')

            cont.registrar_gasto_manual(
                cuenta_alias=(f.get('cuenta') or 'manual').strip(),
                fecha=_fecha(f.get('fecha'), date.today()),
                rubro_codigo=(f.get('rubro') or '').strip(),
                concepto=(f.get('concepto') or '').strip(),
                monto=monto,
                proveedor=(f.get('proveedor') or '').strip() or None,
                tipo_comprobante=(f.get('tipo_comprobante') or '').strip() or None,
                nro_comprobante=(f.get('nro_comprobante') or '').strip() or None,
                medio_pago=(f.get('medio_pago') or '').strip() or None,
                iva=(f.get('iva') or '').strip() or None,
                notas=(f.get('notas') or '').strip() or None,
            )
            flash('Movimiento cargado.', 'success')
            return redirect(url_for('contabilidad.gastos'))
        except Exception as e:
            flash(f'No se pudo cargar: {e}', 'danger')

    hoy = date.today()
    datos = cont.listar_movimientos(
        desde=date(hoy.year, 1, 1), hasta=hoy,
        origen='manual', por_pagina=60,
    )
    return render_template(
        'contabilidad_gastos.html',
        datos=datos,
        hoy=hoy.isoformat(),
        **_ctx_base(),
    )


# ══════════════════════════════════════════════════════════════════════════════
# CARGA MASIVA DE COSTOS
# ══════════════════════════════════════════════════════════════════════════════


def _espejo_costos():
    """Los costos de esta tabla son los de todo el sistema: después de
    cargarlos se regenera el espejo (config/costos.json) que leen Mis
    publicaciones, la Calculadora, Promociones y Alertas."""
    try:
        from modules import costos
        costos.sincronizar_espejo()
    except Exception as e:
        flash(f'Los costos se guardaron, pero no se pudieron publicar al resto del sistema: {e}', 'warning')

@bp.route('/traer-costos', methods=['POST'])
def traer_costos():
    """
    Trae los costos ya cargados en el sistema (config/costos.json, el módulo
    "Cargar costos") y recalcula el CMV del año con ellos.
    """
    try:
        res = cierre.importar_costos_del_sistema()
        if not res.get('error'):
            _espejo_costos()
        if res.get('error'):
            flash(f'No se pudieron leer los costos del sistema: {res["error"]}',
                  'danger')
        elif not res.get('cargados') and not res.get('actualizados'):
            flash(res.get('mensaje')
                  or 'No había costos nuevos para traer del sistema.', 'warning')
        else:
            hoy = date.today()
            cmv = cierre.aplicar_cmv(date(hoy.year, 1, 1), hoy)
            flash(f'{res["cargados"]} costos traídos del sistema y '
                  f'{res["actualizados"]} actualizados. '
                  f'CMV recalculado: {cmv["generados"]} movimientos nuevos, '
                  f'{cmv["ventas_sin_costo"]} ventas siguen sin costo.',
                  'success')
    except Exception as e:
        flash(f'Error trayendo los costos: {e}', 'danger')
    return redirect(url_for('contabilidad.costos'))


@bp.route('/costos', methods=['GET', 'POST'])
def costos():
    resultado = None
    if request.method == 'POST':
        contenido = request.form.get('pegado') or ''
        archivo = request.files.get('archivo')
        if archivo and archivo.filename:
            try:
                contenido = archivo.read().decode('utf-8-sig', errors='replace')
            except Exception as e:
                flash(f'No se pudo leer el archivo: {e}', 'danger')
                contenido = ''
        # Default: 1 de enero del año en curso, no el mes actual. `costo_vigente()`
        # solo aplica un costo a ventas con fecha >= vigente_desde, así que un
        # costo cargado hoy con vigencia "1 del mes actual" queda sin efecto
        # para todas las ventas de enero en adelante — el CMV les da "sin
        # costo" aunque el costo esté cargado. Mismo criterio que ya usa
        # `importar_costos_del_sistema()` para el mismo problema.
        vigente = _fecha(request.form.get('vigente_desde'),
                         date(date.today().year, 1, 1))
        if contenido.strip():
            try:
                resultado = cierre.cargar_costos_texto(
                    contenido, vigente_desde_default=vigente,
                    origen='excel' if archivo and archivo.filename else 'manual',
                )
                msg = (f'{resultado["cargados"]} costos nuevos, '
                       f'{resultado["actualizados"]} actualizados')
                if resultado['rechazados']:
                    msg += f', {len(resultado["rechazados"])} rechazados'
                flash(msg, 'warning' if resultado['rechazados'] else 'success')

                # Recalcula el CMV del año con los costos nuevos
                hoy = date.today()
                res_cmv = cierre.aplicar_cmv(date(hoy.year, 1, 1), hoy)
                resultado['cmv'] = res_cmv
                _espejo_costos()
            except Exception as e:
                flash(f'Error procesando los costos: {e}', 'danger')
        else:
            flash('No pegaste ni subiste nada.', 'warning')

    faltantes = cierre.items_sin_costo()
    try:
        from core.db_storage import db_load
        from modules import costos as _c
        unificacion = db_load(_c.MARCA_MIGRACION)
        reparacion = db_load(_c.MARCA_REPARACION)
    except Exception:
        unificacion = reparacion = None
    return render_template(
        'contabilidad_costos.html',
        resultado=resultado,
        faltantes=faltantes,
        unificacion=unificacion,
        reparacion=reparacion,
        mes_actual=date(date.today().year, 1, 1).isoformat(),
        **_ctx_base(),
    )


@bp.route('/costos-faltantes.csv')
def costos_faltantes_csv():
    """
    Las publicaciones con ventas y sin costo, en un CSV con la columna `costo`
    vacía y ordenadas por lo facturado.

    Es el camino de ida y vuelta completo: se descarga, se completa la columna
    en Excel y se pega de nuevo en "Cargar costos nuevos". Sin esto había que
    copiar 121 IDs a mano de la pantalla, que es exactamente el trabajo que el
    sistema tiene que ahorrar.
    """
    faltantes = cierre.items_sin_costo(request.args.get('cuenta') or None)

    buf = io.StringIO()
    # delimiter=';' para que Excel en español lo abra en columnas sin pedir nada
    w = csv.writer(buf, delimiter=';')
    w.writerow(['item_id', 'titulo', 'ventas', 'facturado', 'costo'])
    for f in faltantes:
        w.writerow([f['item_id'], f.get('titulo') or '', f['ventas'],
                    round(float(f['facturado'] or 0)), ''])

    return Response(
        '﻿' + buf.getvalue(),   # BOM: Excel respeta los acentos
        mimetype='text/csv; charset=utf-8',
        headers={'Content-Disposition':
                 f'attachment; filename=costos-faltantes-{date.today()}.csv'},
    )


# ══════════════════════════════════════════════════════════════════════════════
# IMPORTACIÓN
# ══════════════════════════════════════════════════════════════════════════════

def _correr_importacion(alias_ml, desde, hasta, alias_mp, fuentes):
    """Corre la importación en un thread y libera el flag al terminar."""
    from modules import contabilidad_import as imp
    from core import memoria
    clave = alias_ml
    try:
        with memoria.en_curso(f'importación contabilidad {alias_ml}'):
            imp.importar_todo(alias_ml, desde, hasta,
                              alias_mp=alias_mp, fuentes=fuentes)
    except Exception:
        pass
    finally:
        with _lock:
            _importando.pop(clave, None)


@bp.route('/importar', methods=['GET', 'POST'])
def importar():
    if request.method == 'POST':
        f = request.form
        alias_ml = (f.get('alias_ml') or '').strip()
        alias_mp = (f.get('alias_mp') or '').strip() or None
        hoy = date.today()
        desde = _fecha(f.get('desde'), date(hoy.year, 1, 1))
        hasta = _fecha(f.get('hasta'), hoy)
        fuentes = tuple(f.getlist('fuentes')) or ('ordenes', 'billing',
                                                  'percepciones', 'mp')

        if not alias_ml:
            flash('Elegí una cuenta de MercadoLibre.', 'warning')
            return redirect(url_for('contabilidad.importar'))

        with _lock:
            if alias_ml in _importando:
                flash(f'Ya hay una importación corriendo para {alias_ml}.',
                      'warning')
                return redirect(url_for('contabilidad.importar'))
            _importando[alias_ml] = datetime.now().isoformat()

        threading.Thread(
            target=_correr_importacion,
            args=(alias_ml, desde, hasta, alias_mp, fuentes),
            daemon=True,
        ).start()

        dias = (hasta - desde).days + 1
        flash(f'Importación de {alias_ml} arrancada para {dias} días. '
              f'Corre en segundo plano — el historial de abajo se actualiza solo.',
              'success')
        return redirect(url_for('contabilidad.importar'))

    hoy = date.today()
    with _lock:
        corriendo = dict(_importando)

    return render_template(
        'contabilidad_importar.html',
        corridas=cont.ultimas_importaciones(25),
        corriendo=corriendo,
        cuentas_mp=cont.listar_cuentas_mp(),
        desde_default=date(hoy.year, 1, 1).isoformat(),
        hasta_default=hoy.isoformat(),
        **_ctx_base(),
    )


@bp.route('/api/importaciones')
def api_importaciones():
    """Para que la pantalla de importar refresque sin recargar."""
    with _lock:
        corriendo = dict(_importando)
    return jsonify({'corridas': cont.ultimas_importaciones(25),
                    'corriendo': corriendo})


@bp.route('/cuentas-mp', methods=['POST'])
def cuentas_mp():
    f = request.form
    try:
        res = cont.guardar_cuenta_mp(
            alias=f.get('alias'),
            ml_alias=f.get('ml_alias'),
            token_env=f.get('token_env'),
            access_token=f.get('access_token') or None,
        )
        # Decirle qué interpretó: el campo acepta las dos cosas, así que sin
        # este aviso el usuario no sabe si guardó un token o un nombre.
        if res.get('guardado_como') == 'token':
            flash('Cuenta guardada. Detecté que pegaste el token en vez del '
                  'nombre de la variable, así que lo guardé como token — no se '
                  'va a volver a mostrar en pantalla.', 'success')
        elif res.get('guardado_como') == 'variable':
            flash('Cuenta guardada, leyendo el token de la variable de entorno.',
                  'success')
        else:
            flash('Cuenta de Mercado Pago guardada.', 'success')
    except Exception as e:
        flash(f'No se pudo guardar: {e}', 'danger')
    return redirect(url_for('contabilidad.importar'))


# ══════════════════════════════════════════════════════════════════════════════
# CIERRE Y CONCILIACIÓN
# ══════════════════════════════════════════════════════════════════════════════

@bp.route('/cierre')
def cierre_periodo():
    alias = request.args.get('cuenta') or ''
    periodo = request.args.get('periodo') or f'{date.today():%Y-%m}'
    resultado = None
    if alias:
        try:
            resultado = cierre.cerrar_periodo(alias, periodo)
        except Exception as e:
            flash(f'No se pudo cerrar el período: {e}', 'danger')

    # Períodos disponibles: los últimos 18 meses
    periodos = []
    cur = date.today().replace(day=1)
    for _ in range(18):
        periodos.append(f'{cur:%Y-%m}')
        cur = (cur - timedelta(days=1)).replace(day=1)

    # Conciliación contra el estado de cuenta de ML del cierre del 10. Es
    # local, no pega a la API: sirve para poner las dos pantallas al lado y
    # ver qué línea no coincide, en vez de comparar dos totales a ciegas.
    estado_ml = None
    try:
        anio, mes = (int(x) for x in periodo.split('-')[:2])
        estado_ml = cierre.conciliar_estado_cuenta(date(anio, mes, 10),
                                                   alias or None)
    except Exception as e:
        flash(f'No se pudo armar la conciliación del estado de cuenta: {e}',
              'warning')

    return render_template(
        'contabilidad_cierre.html',
        resultado=resultado,
        estado_ml=estado_ml,
        alias_sel=alias,
        periodo_sel=periodo,
        periodos=periodos,
        **_ctx_base(),
    )


def _items_snapshot(alias: str) -> dict:
    """Publicaciones del análisis diario de stock: {item_id: item}."""
    try:
        import os
        from core.db_storage import db_load
        seguro = str(alias).replace(' ', '_').replace('/', '-')
        ruta = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                            'data', f'stock_{seguro}.json')
        snap = db_load(ruta) or {}
        return {str(it['id']): it for it in (snap.get('items') or []) if it.get('id')}
    except Exception:
        return {}


@bp.route('/stock')
def stock_valorizado():
    from modules import contabilidad_stock as cs
    cuenta = request.args.get('cuenta') or None
    items, fechas = [], []
    for al in ([cuenta] if cuenta else cont.listar_cuentas()):
        it = _items_snapshot(al)
        items += list(it.values())
        if it:
            fechas.append(_snapshot_fecha(al))
    # El costo vigente de la tabla de costos, no el de la foto del análisis
    # diario: si se corrige un costo, se ve al instante.
    try:
        from modules import costos as _costos
        vig = _costos.vigentes()
        items = [{**it, 'costo': vig[it['id']]['costo']} if it.get('id') in vig else it for it in items]
    except Exception:
        pass
    return render_template('contabilidad_stock.html', v=cs.valorizar(items),
                           fecha=min((f for f in fechas if f), default=''),
                           cuenta_sel=cuenta or '', **_ctx_base())


def _snapshot_fecha(alias: str) -> str:
    try:
        import os
        from core.db_storage import db_load
        seguro = str(alias).replace(' ', '_').replace('/', '-')
        ruta = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                            'data', f'stock_{seguro}.json')
        return (db_load(ruta) or {}).get('fecha') or ''
    except Exception:
        return ''


def _margen_calculadora(alias: str) -> dict:
    """Margen de la calculadora de cada publicación (análisis diario)."""
    return {i: it['margen_pct'] for i, it in _items_snapshot(alias).items()
            if it.get('margen_pct') is not None}


@bp.route('/productos')
def productos():
    from modules import contabilidad_productos as cp
    desde, hasta = _rango_pedido()
    cuenta = request.args.get('cuenta') or None
    aliases = [cuenta] if cuenta else cont.listar_cuentas()
    calc = {}
    for al in aliases:
        calc.update(_margen_calculadora(al))
    # La publicidad sale del consumo diario ya importado (origen ml_ads)
    datos = cp.margen_por_producto(desde, hasta, cuenta, margen_calc=calc)
    hoy = date.today()
    return render_template('contabilidad_productos.html', datos=datos,
                           desde=desde.isoformat(), hasta=hasta.isoformat(),
                           hoy=hoy.isoformat(), hoy_menos_7=(hoy - timedelta(days=6)).isoformat(),
                           cuenta_sel=cuenta or '', **_ctx_base())


@bp.route('/informe')
def informe():
    """Estado de resultados para imprimir (A4): resumen + por producto."""
    from modules import contabilidad_productos as cp
    desde, hasta = _rango_pedido()
    cuenta = request.args.get('cuenta') or None
    resumen = cont.resumen(desde, hasta, cuenta)
    calc = {}
    for al in ([cuenta] if cuenta else cont.listar_cuentas()):
        calc.update(_margen_calculadora(al))
    prod = cp.margen_por_producto(desde, hasta, cuenta, margen_calc=calc)
    return render_template('contabilidad_informe.html', resumen=resumen,
                           er=cont.estado_resultados(resumen), prod=prod,
                           desde=desde.isoformat(), hasta=hasta.isoformat(), cuenta=cuenta,
                           emitido=datetime.now().strftime('%d/%m/%Y %H:%M'),
                           auto=request.args.get('imprimir') == '1')


def _diagnostico_ctx():
    from modules import contabilidad_diagnostico as dg
    from modules import contabilidad_productos as cp
    cuenta = request.args.get('cuenta') or request.form.get('cuenta') or None
    dias = 7 if request.args.get('dias') == '7' else 30
    desde, hasta = dg.rango_defecto(dias=dias)
    items = {}
    for al in ([cuenta] if cuenta else cont.listar_cuentas()):
        items.update(_items_snapshot(al))
    hechas = cp.config().get('hechas', [])
    d = dg.diagnosticar(desde, hasta, cuenta, items_ml=items, hechas=hechas)
    return d, cuenta, dias, desde, hasta, hechas


@bp.route('/diagnostico')
def diagnostico():
    from modules import contabilidad_diagnostico as dg
    d, cuenta, dias, desde, hasta, hechas = _diagnostico_ctx()
    return render_template('contabilidad_diagnostico.html', d=d, dias=dias,
                           seguimiento=dg.seguimiento(hechas, cuenta),
                           desde=desde.isoformat(), hasta=hasta.isoformat(),
                           cuenta_sel=cuenta or '', **_ctx_base())


@bp.route('/diagnostico/objetivo', methods=['POST'])
def diagnostico_objetivo():
    from modules import contabilidad_productos as cp
    try:
        obj = float(str(request.form.get('objetivo')).replace(',', '.')) / 100
        if not 0.05 <= obj <= 0.8:
            raise ValueError
    except (TypeError, ValueError):
        flash('El objetivo tiene que ser un porcentaje entre 5 y 80.', 'danger')
    else:
        conf = cp.config()
        conf['objetivo'] = obj
        cp.guardar_config(conf)
    return redirect(url_for('contabilidad.diagnostico', cuenta=request.form.get('cuenta') or None))


@bp.route('/diagnostico/hecha', methods=['POST'])
def diagnostico_hecha():
    """Marca (o desmarca) una acción. Se recalcula del lado del server: no se
    confía en lo que manda el form salvo la clave."""
    from modules import contabilidad_diagnostico as dg
    clave = request.form.get('clave') or ''
    if request.form.get('deshacer'):
        dg.desmarcar(clave)
    else:
        d = _diagnostico_ctx()[0]
        accion = next((a for a in d['acciones'] if a['clave'] == clave), None)
        if accion:
            dg.marcar_hecha(accion)
    return redirect(url_for('contabilidad.diagnostico', cuenta=request.form.get('cuenta') or None))


@bp.route('/api/resumen')
def api_resumen():
    """Resumen en JSON — alimenta el gráfico y sirve para el MCP."""
    desde, hasta = _rango_pedido()
    return jsonify(cont.resumen(desde, hasta, request.args.get('cuenta') or None))
