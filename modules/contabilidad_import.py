"""
Importadores del sistema contable.

Cada importador lee una fuente, normaliza al formato del libro único y hace
upsert idempotente. Reimportar el mismo rango no duplica nada.

Fuentes:
  importar_mp_pagos        → /v1/payments/search (Mercado Pago)
  importar_ml_billing      → /billing/integration/periods/key/{k}/group/{g}/details
  importar_ml_percepciones → /billing/integration/periods/key/{k}/perceptions/summary
  importar_ml_ordenes      → /orders/search (la venta en sí)
  importar_todo            → orquesta las cuatro para un rango

Dos bugs del módulo anterior que acá están arreglados explícitamente:

  1. TOPE DE 500 SIN PAGINAR. El resumen viejo leía como máximo 500 pagos y
     devolvía el mismo total para 30 y 90 días, en silencio. Acá la paginación
     de MP combina ventanas de fecha con offset, porque `offset` solo por sí
     mismo topea (~1000) y deja registros afuera en rangos largos.

  2. SIN FILTRO DE DIRECCIÓN. El resumen viejo contaba como ingreso los pagos
     que Guille HACÍA con MP (supermercado, SUBE, servicios). Acá la dirección
     se resuelve comparando collector.id / payer.id contra el user id de la
     cuenta, y el signo del monto sale de ahí.

Y uno de criterio: los rechazados, cancelados y devueltos se guardan pero con
`computable=False`, así quedan auditables y fuera de los totales.
"""
import os
import re
import threading
import time
from datetime import date, datetime, timedelta
from decimal import Decimal

import requests

from web.db import session_scope
from web.models_contabilidad import (
    AMBITO_NEGOCIO,
    ORIGEN_ML_BILLING, ORIGEN_ML_ORDER, ORIGEN_ML_PERCEPCION, ORIGEN_MP_PAYMENT,
    CuentaMP, ImportRun, Movimiento,
)
from modules.contabilidad import (
    CONCEPTO_ML_RUBRO, ENTIDAD_FISCAL_RUBRO, SUBTIPO_ML_RUBRO,
    cargar_reglas, rubro_de_subtipo, upsert_movimiento,
)

MP_API = 'https://api.mercadopago.com'
ML_API = 'https://api.mercadolibre.com'

# Estados que no deben sumar al resultado
ESTADOS_NO_COMPUTABLES = {
    'rejected', 'cancelled', 'refunded', 'charged_back', 'in_process',
    'pending', 'invalid',
}

# ── Límite real de la API de facturación de ML ────────────────────────────────
#
# Los endpoints /billing/integration/* permiten 5 requests por minuto. No es una
# recomendación: el servidor responde
#   {"status":429,"type":"TOO_MANY_REQUESTS_ERROR",
#    "message":"Rate limit exceeded: 5 requests per minute. Available tokens: 0"}
#
# La primera versión usaba una pausa de 0,35 s (unas 170 por minuto) y por eso
# la importación de un año se cortaba en la sexta página. El intervalo de abajo
# deja margen sobre el límite; no bajarlo sin volver a medir contra la API.
BILLING_REQUESTS_POR_MINUTO = 5
PAUSA_BILLING = 13.0   # segundos entre llamadas a /billing (60/5 = 12, +margen)
PAUSA_ML = 0.35        # resto de la API de ML (órdenes, ítems): sin este límite
PAUSA_MP = 0.20

# Reintentos ante 429: la espera arranca en 45 s porque la ventana del límite es
# de un minuto, así que reintentar antes solo vuelve a chocar.
REINTENTOS_429 = 4
ESPERA_429_INICIAL = 45.0


# ══════════════════════════════════════════════════════════════════════════════
# HELPERS
# ══════════════════════════════════════════════════════════════════════════════

def _dec(v):
    if v is None:
        return None
    try:
        return Decimal(str(v))
    except Exception:
        return None


def _parse_fecha(v):
    """Parsea fechas de ML/MP (ISO con o sin offset) a datetime naive."""
    if not v:
        return None
    if isinstance(v, datetime):
        return v.replace(tzinfo=None)
    s = str(v).strip()
    if s.endswith('Z'):
        s = s[:-1] + '+00:00'
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        for fmt in ('%Y-%m-%dT%H:%M:%S.%f%z', '%Y-%m-%dT%H:%M:%S%z',
                    '%Y-%m-%dT%H:%M:%S', '%Y-%m-%d'):
            try:
                dt = datetime.strptime(s, fmt)
                break
            except ValueError:
                continue
        else:
            return None
    return dt.replace(tzinfo=None)


def _ventanas(desde: date, hasta: date, dias: int = 7):
    """Parte un rango en ventanas de N días. Base de la paginación robusta."""
    cur = desde
    while cur <= hasta:
        fin = min(cur + timedelta(days=dias - 1), hasta)
        yield cur, fin
        cur = fin + timedelta(days=1)


def _claves_periodo(desde: date, hasta: date):
    """
    Keys de período de billing: siempre el primer día de cada mes.

    ML cierra el 10: la key 2026-12-01 junta los cargos del 11/11 al 10/12.
    Si el rango pasa del día 10, hace falta la key del mes siguiente o se
    pierden las comisiones y envíos desde el 11 (pasaba: nov sin cargos
    después del 10/11 aunque la importación corrió el 17).
    """
    y, m = desde.year, desde.month
    hy, hm = hasta.year, hasta.month
    if hasta.day > 10:
        hy, hm = (hy + 1, 1) if hm == 12 else (hy, hm + 1)
    while (y, m) <= (hy, hm):
        yield f'{y:04d}-{m:02d}-01'
        m += 1
        if m > 12:
            m, y = 1, y + 1


# ══════════════════════════════════════════════════════════════════════════════
# LIMITADOR DE LA API DE FACTURACIÓN
# ══════════════════════════════════════════════════════════════════════════════

_ultima_llamada_billing = [0.0]   # lista para poder mutarla desde la función
_lock_billing = threading.Lock()


def _esperar_turno_billing():
    """
    Serializa las llamadas a /billing y garantiza el intervalo mínimo entre
    ellas, incluso si dos importaciones corren a la vez (la UI las dispara en
    threads). El lock es lo que evita que dos threads pasen juntos y se coman
    el 429 igual.
    """
    with _lock_billing:
        ahora = time.monotonic()
        espera = PAUSA_BILLING - (ahora - _ultima_llamada_billing[0])
        if espera > 0:
            time.sleep(espera)
        _ultima_llamada_billing[0] = time.monotonic()


def _es_429(exc) -> bool:
    texto = str(exc)
    return '429' in texto or 'TOO_MANY_REQUESTS' in texto


def _billing_get(client, path: str, params: dict):
    """
    GET a /billing respetando el límite de 5 por minuto, con reintentos ante
    429 en vez de abortar la importación entera.

    Devuelve el JSON, o lanza la última excepción si agotó los reintentos.
    """
    ultima = None
    for intento in range(REINTENTOS_429 + 1):
        _esperar_turno_billing()
        try:
            return client._get(path, params)
        except Exception as e:
            ultima = e
            if not _es_429(e) or intento == REINTENTOS_429:
                raise
            # Espera creciente: la ventana del límite es de un minuto
            time.sleep(ESPERA_429_INICIAL * (1.5 ** intento))
    raise ultima


class _Run:
    """Context manager que registra la corrida en cont_import_runs."""

    def __init__(self, cuenta_alias, fuente, desde=None, hasta=None, periodo=None):
        self.datos = dict(cuenta_alias=cuenta_alias, fuente=fuente,
                          desde=desde, hasta=hasta, periodo=periodo)
        self.leidos = self.nuevos = self.actualizados = self.paginas = 0
        self.sin_clasificar = 0
        self.errores = []
        self.run_id = None

    def __enter__(self):
        with session_scope() as s:
            run = ImportRun(**self.datos)
            s.add(run)
            s.flush()
            self.run_id = run.id
        return self

    def __exit__(self, exc_type, exc, tb):
        with session_scope() as s:
            run = s.get(ImportRun, self.run_id)
            if run is None:
                return False
            run.terminado_at = datetime.now()
            run.leidos = self.leidos
            run.nuevos = self.nuevos
            run.actualizados = self.actualizados
            run.paginas = self.paginas
            run.sin_clasificar = self.sin_clasificar
            run.errores = self.errores or None
            if exc is not None:
                run.estado = 'error'
                run.mensaje = f'{exc_type.__name__}: {exc}'[:2000]
            elif self.errores:
                run.estado = 'parcial'
                run.mensaje = f'{len(self.errores)} errores no fatales'
            else:
                run.estado = 'ok'
        return False  # nunca traga la excepción

    def progreso(self, mensaje: str = None):
        """
        Vuelca el avance a la base sin cerrar la corrida. Una importación de
        facturación tarda varios minutos por el límite de 5 por minuto, así que
        el usuario necesita ver que avanza en vez de mirar una fila quieta.
        """
        try:
            with session_scope() as s:
                run = s.get(ImportRun, self.run_id)
                if run is None:
                    return
                run.leidos = self.leidos
                run.nuevos = self.nuevos
                run.actualizados = self.actualizados
                run.paginas = self.paginas
                run.sin_clasificar = self.sin_clasificar
                run.errores = self.errores or None
                if mensaje:
                    run.mensaje = mensaje[:2000]
        except Exception:
            # El progreso es informativo: si falla, la importación sigue
            pass

    def resultado(self):
        return {
            'run_id': self.run_id, 'leidos': self.leidos,
            'nuevos': self.nuevos, 'actualizados': self.actualizados,
            'paginas': self.paginas, 'errores': len(self.errores),
        }


# ══════════════════════════════════════════════════════════════════════════════
# MERCADO PAGO
# ══════════════════════════════════════════════════════════════════════════════

def _token_mp(cuenta: CuentaMP) -> str:
    """Token con prioridad a variable de entorno, para no depender de la base."""
    if cuenta.token_env:
        tok = os.environ.get(cuenta.token_env, '').strip()
        if tok:
            return tok
    if cuenta.access_token:
        return cuenta.access_token.strip()
    # Convención de fallback, útil en la cuenta principal
    for var in (f'MP_ACCESS_TOKEN_{cuenta.alias.upper().replace(" ", "_")}',
                'MP_ACCESS_TOKEN_PROD', 'MP_ACCESS_TOKEN'):
        tok = os.environ.get(var, '').strip()
        if tok:
            return tok
    raise RuntimeError(
        f'No hay token de Mercado Pago para la cuenta "{cuenta.alias}". '
        f'Cargá la variable de entorno o el token en la cuenta.'
    )


def _mp_get(token: str, path: str, params: dict) -> dict:
    resp = requests.get(
        f'{MP_API}{path}',
        headers={'Authorization': f'Bearer {token}'},
        params=params,
        timeout=45,
    )
    if resp.status_code == 429:
        time.sleep(3)
        resp = requests.get(
            f'{MP_API}{path}',
            headers={'Authorization': f'Bearer {token}'},
            params=params, timeout=45,
        )
    if not resp.ok:
        raise RuntimeError(f'MP GET {path} → {resp.status_code}: {resp.text[:400]}')
    return resp.json()


def _mp_user_id(token: str) -> str:
    return str(_mp_get(token, '/users/me', {}).get('id') or '')


# Débito automático en MP de la factura mensual de ML. ML cobra cargo por
# cargo en la facturación (comisiones, envíos, publicidad, IIBB, percepciones)
# y además, antes del 10, manda el resumen y lo debita de Mercado Pago. Ese
# débito NO es un gasto nuevo: es la salida de caja de gastos que ya están en
# el libro uno por uno. Si entra como gasto, se duplica todo lo de la factura.
_RX_FACTURA_ML = re.compile(
    r'(?:factura|resumen|liquidaci[oó]n|cargos?|d[eé]bito\s+autom[aá]tico)'
    r'[^\n]{0,40}?mercado\s*(?:libre|pago)'
    r'|mercado\s*(?:libre|pago)[^\n]{0,40}?'
    r'(?:factura|resumen|liquidaci[oó]n|cargos?|d[eé]bito\s+autom[aá]tico)'
    r'|mercadolibre\s*s\.?r\.?l'
    # Así aparece en MP el débito real de la factura (visto nov 2026)
    r'|facturas?\s+con\s+cargos\s+por\s+operar',
    re.IGNORECASE,
)


def _es_pago_de_factura_ml(concepto: str, pago: dict) -> bool:
    """True si el movimiento parece el débito de la factura mensual de ML."""
    if _RX_FACTURA_ML.search(concepto or ''):
        return True
    tipo_op = str(pago.get('operation_type') or '').strip().lower()
    return tipo_op in ('invoice_payment', 'account_fund')


def _retenciones_pago_mp(pago: dict, datos: dict) -> list:
    """
    Retenciones impositivas que MP descuenta de un cobro nuestro
    (`charges_details` tipo 'tax' que paga el collector): SIRTAC, IIBB de
    cada provincia, etc. En nov 2026 eran ~2,5% de cada venta y no estaban
    en el libro, porque el cobro de la venta va a un rubro neutro.

    Cada una es un movimiento aparte, fechado como el cobro (≈ la venta).
    """
    if datos.get('monto') is None or datos['monto'] <= 0:
        return []
    out = []
    for c in (pago.get('charges_details') or []):
        nombre_c = str(c.get('name') or '').lower()
        desde_cobrador = ((c.get('accounts') or {}).get('from') or '').lower() == 'collector'
        # Cupón que paga el vendedor: no está en la facturación de ML
        if nombre_c == 'coupon_fee' and desde_cobrador:
            montos = c.get('amounts') or {}
            neto = ((_dec(montos.get('original')) or Decimal('0'))
                    - (_dec(montos.get('refunded')) or Decimal('0')))
            if neto > 0:
                out.append({
                    'cuenta_alias': datos['cuenta_alias'], 'origen': ORIGEN_MP_PAYMENT,
                    'external_id': f"{datos['external_id']}-cupon"[:120],
                    'fecha': datos['fecha'], 'concepto': 'Cupón de descuento a cargo del vendedor',
                    'subtipo': 'CUPON', 'monto': -neto, 'moneda': datos.get('moneda') or 'ARS',
                    'estado': datos.get('estado'), 'computable': datos.get('computable', True),
                    'payment_id': datos.get('payment_id'), 'order_id': datos.get('order_id'),
                    'raw': c, 'rubro_sugerido': 'CUPON_ML',
                })
            continue
        if (c.get('type') or '').lower() != 'tax':
            continue
        if ((c.get('accounts') or {}).get('from') or '').lower() != 'collector':
            continue
        montos = c.get('amounts') or {}
        neto = ((_dec(montos.get('original')) or Decimal('0'))
                - (_dec(montos.get('refunded')) or Decimal('0')))
        if neto <= 0:
            continue
        nombre = str(c.get('name') or 'retencion')
        n = nombre.lower()
        rubro = ('RET_GAN' if 'ganancia' in n else
                 'RET_IVA' if 'iva' in n and 'iibb' not in n else 'IIBB')
        out.append({
            'cuenta_alias': datos['cuenta_alias'],
            'origen': ORIGEN_MP_PAYMENT,
            'external_id': f"{datos['external_id']}-tax-{nombre}"[:120],
            'fecha': datos['fecha'],
            'concepto': f'Retención MP {nombre}'[:300],
            'subtipo': 'RETENCION_MP',
            'monto': -neto,
            'retenciones': neto,
            'moneda': datos.get('moneda') or 'ARS',
            'estado': datos.get('estado'),
            'computable': datos.get('computable', True),
            'payment_id': datos.get('payment_id'),
            'order_id': datos.get('order_id'),
            'raw': c,
            'rubro_sugerido': rubro,
        })
    return out


def _normalizar_pago_mp(pago: dict, mi_id: str, alias: str) -> dict:
    """
    Convierte un pago de MP al formato del libro.

    La dirección del dinero es lo importante: si soy el collector, entra; si
    soy el payer, sale. Ese es el filtro que faltaba y que hacía que los
    consumos personales se contaran como facturación.
    """
    collector_id = str((pago.get('collector_id')
                        or (pago.get('collector') or {}).get('id') or ''))
    payer_id = str((pago.get('payer') or {}).get('id') or '')

    bruto = _dec(pago.get('transaction_amount')) or Decimal('0')
    detalles = pago.get('transaction_details') or {}
    neto_recibido = _dec(detalles.get('net_received_amount'))
    fee_total = Decimal('0')
    for fee in (pago.get('fee_details') or []):
        fee_total += _dec(fee.get('amount')) or Decimal('0')

    soy_collector = bool(mi_id) and collector_id == mi_id
    # /v1/payments/search solo trae pagos donde la cuenta cobra o paga. Si
    # cobra otro, pagamos nosotros aunque MP no informe payer.id (pasa en los
    # pagos con dinero en cuenta: Facebook Ads, ARCA, la factura de ML...).
    soy_payer = bool(mi_id) and (payer_id == mi_id
                                 or (not payer_id and collector_id != mi_id))

    if soy_collector:
        # Entra plata. En caja pura lo que entra es el neto acreditado.
        monto = neto_recibido if neto_recibido is not None else (bruto - fee_total)
        signo_nota = None
    elif soy_payer:
        monto = -abs(bruto)
        signo_nota = None
    else:
        # No se pudo determinar la dirección: entra al libro pero marcado.
        monto = bruto
        signo_nota = ('No se pudo determinar si el dinero entra o sale '
                      '(collector/payer no coinciden con la cuenta)')

    orden_ml = (pago.get('order') or {}).get('id')
    estado = (pago.get('status') or '').lower()

    concepto = (pago.get('description')
                or detalles.get('payment_method_reference_id')
                or (pago.get('additional_info') or {}).get('items', [{}])[0].get('title', '')
                or pago.get('payment_type_id')
                or '')

    # Retenciones e impuestos que MP informa por pago
    retenciones = Decimal('0')
    for tax in (pago.get('taxes_amount_details') or pago.get('taxes') or []):
        retenciones += abs(_dec(tax.get('amount')) or Decimal('0'))

    datos = {
        'cuenta_alias': alias,
        'origen': ORIGEN_MP_PAYMENT,
        'external_id': str(pago.get('id')),
        'fecha': _parse_fecha(pago.get('date_approved') or pago.get('date_created')),
        'concepto': str(concepto)[:300],
        'subtipo': pago.get('payment_type_id'),
        'monto': monto,
        'moneda': pago.get('currency_id') or 'ARS',
        'monto_bruto': bruto,
        'comision': fee_total or None,
        'retenciones': retenciones or None,
        'estado': estado,
        'computable': estado not in ESTADOS_NO_COMPUTABLES,
        'payment_id': str(pago.get('id')),
        'order_id': str(orden_ml) if orden_ml else None,
        'raw': pago,
        'ambito': AMBITO_NEGOCIO,
        'revisar': bool(signo_nota),
        'nota_revision': signo_nota,
    }

    # A quién le pagamos: MP no informa el nombre en las transferencias, solo
    # el id de usuario. Se guarda para que una regla lo reconozca (ej. el
    # cadete de Flex) por `proveedor`.
    if soy_payer:
        dest = (pago.get('collector') or {}).get('id') or pago.get('collector_id')
        if dest:
            datos['proveedor'] = f'mp:{dest}'

    # Envío que paga el comprador: entra como ingreso. ML cobra el mismo
    # envío aparte (CXD/CFF en facturación), así que neutralizarlo dejaba
    # el cargo sin su contrapartida (venta del 30/11: -3.990 sin el +3.990).
    if monto > 0 and str(pago.get('description') or '').strip() == 'marketplace_shipment':
        datos['rubro_sugerido'] = 'ENVIO_COBRADO'
        return datos

    # Plata que se mueve entre partes de la misma cuenta (partition_transfer:
    # reservas, "apartados"): ni entra ni sale.
    if soy_collector and payer_id == mi_id:
        datos['rubro_sugerido'] = 'TRASPASO'
        return datos

    # Si el cobro corresponde a una venta de ML, la venta ya se contabiliza
    # desde /orders. Este movimiento va a un rubro neutro para conciliar sin
    # duplicar el ingreso.
    if orden_ml and monto > 0:
        datos['rubro_sugerido'] = 'CONCIL_MP'

    # El débito de la factura mensual de ML tampoco suma: los cargos que la
    # componen ya están en el libro desde la facturación. Va a rubro neutro y
    # marcado para revisar, para que se vea y se pueda corregir a mano si
    # alguna vez el patrón se equivoca. Tiene prioridad sobre las reglas de
    # texto (AFIP, Rentas): sin esto, el IIBB de la factura entraría otra vez
    # como impuesto y quedaría contado dos veces.
    elif monto < 0 and _es_pago_de_factura_ml(concepto, pago):
        datos['rubro_sugerido'] = 'CONCIL_FACT_ML'
        datos['computable'] = False
        datos['revisar'] = True
        datos['nota_revision'] = (
            'Parece el débito de la factura mensual de ML. No suma: los '
            'cargos que la componen (comisiones, envíos, publicidad, IIBB, '
            'percepciones) ya están contabilizados uno por uno desde la '
            'facturación. Si NO es la factura, asignale el rubro real.'
        )

    return datos


def importar_mp_pagos(alias: str, desde: date, hasta: date,
                      dias_ventana: int = 7) -> dict:
    """
    Importa todos los pagos de Mercado Pago del rango, sin tope.

    Paginación en dos niveles: ventanas de fecha (por defecto 7 días) y, dentro
    de cada ventana, offset hasta agotar. Así un año entero entra completo,
    que es justo lo que el resumen anterior no podía hacer.
    """
    with session_scope() as s:
        cuenta = s.query(CuentaMP).filter_by(alias=alias).one_or_none()
        if cuenta is None:
            raise ValueError(f'No hay cuenta de Mercado Pago con alias "{alias}"')
        token = _token_mp(cuenta)
        mi_id = cuenta.collector_id or ''

    if not mi_id:
        mi_id = _mp_user_id(token)
        with session_scope() as s:
            c = s.query(CuentaMP).filter_by(alias=alias).one_or_none()
            if c is not None:
                c.collector_id = mi_id

    with _Run(alias, ORIGEN_MP_PAYMENT, desde=desde, hasta=hasta) as run:
        for v_desde, v_hasta in _ventanas(desde, hasta, dias_ventana):
            offset = 0
            limit = 50  # máximo estable de /v1/payments/search
            while True:
                params = {
                    'sort': 'date_created',
                    'criteria': 'asc',
                    'range': 'date_created',
                    'begin_date': f'{v_desde.isoformat()}T00:00:00.000-03:00',
                    'end_date': f'{v_hasta.isoformat()}T23:59:59.999-03:00',
                    'offset': offset,
                    'limit': limit,
                }
                try:
                    data = _mp_get(token, '/v1/payments/search', params)
                except Exception as e:
                    run.errores.append({
                        'ventana': f'{v_desde}..{v_hasta}',
                        'offset': offset, 'error': str(e)[:300],
                    })
                    break

                run.paginas += 1
                resultados = data.get('results') or []
                if not resultados:
                    break

                # Una transacción por página, para no perder lo ya leído si
                # falla más adelante.
                try:
                    with session_scope() as s:
                        reglas = cargar_reglas(s)
                        for pago in resultados:
                            run.leidos += 1
                            try:
                                datos = _normalizar_pago_mp(pago, mi_id, alias)
                                if datos['fecha'] is None:
                                    run.errores.append({
                                        'pago': pago.get('id'), 'error': 'sin fecha',
                                    })
                                    continue
                                for ret in _retenciones_pago_mp(pago, datos):
                                    upsert_movimiento(s, ret, reglas)
                                estado_up = upsert_movimiento(s, datos, reglas)
                                if estado_up == 'nuevo':
                                    run.nuevos += 1
                                elif estado_up == 'actualizado':
                                    run.actualizados += 1
                            except Exception as e:
                                run.errores.append({
                                    'pago': pago.get('id'), 'error': str(e)[:300],
                                })
                except Exception as e:
                    run.errores.append({
                        'ventana': f'{v_desde}..{v_hasta}',
                        'error': f'no se pudo guardar la página: {str(e)[:250]}',
                    })

                paging = data.get('paging') or {}
                total = paging.get('total')
                offset += limit
                # Corte por total informado o por página incompleta
                if len(resultados) < limit:
                    break
                if total is not None and offset >= int(total):
                    break
                if offset >= 1000:
                    # Tope duro de la API: la ventana es demasiado densa.
                    # Se subdivide en días para no perder nada.
                    run.errores.append({
                        'ventana': f'{v_desde}..{v_hasta}',
                        'error': 'ventana densa, se subdivide por día',
                    })
                    for d_desde, d_hasta in _ventanas(v_desde, v_hasta, 1):
                        _importar_mp_dia(token, mi_id, alias, d_desde,
                                         d_hasta, run)
                    break
                time.sleep(PAUSA_MP)

            run.progreso(f'ventana {v_desde} → {v_hasta} — {run.nuevos} nuevos')

        with session_scope() as s:
            c = s.query(CuentaMP).filter_by(alias=alias).one_or_none()
            if c is not None:
                c.last_import_at = datetime.now()

        return run.resultado()


def _importar_mp_dia(token, mi_id, alias, d_desde, d_hasta, run):
    """Subdivisión de emergencia cuando una ventana supera el tope de offset."""
    offset, limit = 0, 50
    while offset < 1000:
        params = {
            'sort': 'date_created', 'criteria': 'asc', 'range': 'date_created',
            'begin_date': f'{d_desde.isoformat()}T00:00:00.000-03:00',
            'end_date': f'{d_hasta.isoformat()}T23:59:59.999-03:00',
            'offset': offset, 'limit': limit,
        }
        try:
            data = _mp_get(token, '/v1/payments/search', params)
        except Exception as e:
            run.errores.append({'dia': str(d_desde), 'error': str(e)[:300]})
            return
        run.paginas += 1
        resultados = data.get('results') or []
        if not resultados:
            return
        try:
            with session_scope() as s:
                reglas = cargar_reglas(s)
                for pago in resultados:
                    run.leidos += 1
                    try:
                        datos = _normalizar_pago_mp(pago, mi_id, alias)
                        if datos['fecha'] is None:
                            continue
                        for ret in _retenciones_pago_mp(pago, datos):
                            upsert_movimiento(s, ret, reglas)
                        est = upsert_movimiento(s, datos, reglas)
                        if est == 'nuevo':
                            run.nuevos += 1
                        elif est == 'actualizado':
                            run.actualizados += 1
                    except Exception as e:
                        run.errores.append({'pago': pago.get('id'),
                                            'error': str(e)[:300]})
        except Exception as e:
            run.errores.append({'dia': str(d_desde),
                                'error': f'no se pudo guardar: {str(e)[:250]}'})
        if len(resultados) < limit:
            return
        offset += limit
        time.sleep(PAUSA_MP)


# ══════════════════════════════════════════════════════════════════════════════
# MERCADOLIBRE — BILLING
# ══════════════════════════════════════════════════════════════════════════════

def _rubro_desde_detalle(charge: dict, extra: dict = None) -> tuple:
    """
    Decide el rubro de un detalle de billing a partir del subtipo nativo.

    Devuelve (codigo_rubro | None, nota). None significa "no lo reconozco":
    el movimiento entra igual y queda en pendientes. Preferimos un pendiente
    visible antes que un total silenciosamente mal.
    """
    sub = (charge.get('detail_sub_type') or '').strip().upper()
    directo = rubro_de_subtipo(sub)
    if directo:
        return directo, None

    concepto_tipo = (charge.get('concept_type')
                     or (extra or {}).get('concept_type') or '').strip().upper()
    if concepto_tipo in CONCEPTO_ML_RUBRO:
        return CONCEPTO_ML_RUBRO[concepto_tipo], (
            f'Subtipo {sub or "vacío"} no mapeado; clasificado por concepto '
            f'{concepto_tipo}'
        )

    return None, f'Subtipo de billing no mapeado: {sub or "(vacío)"}'


def _normalizar_detalle_billing(item: dict, alias: str, grupo: str,
                                periodo_key: str) -> dict:
    """Normaliza un detalle de /billing/.../details al formato del libro."""
    charge = item.get('charge_info') or {}
    ventas = item.get('sales_info') or []
    venta = ventas[0] if ventas else {}
    items_info = item.get('items_info') or []
    item_info = items_info[0] if items_info else {}
    envio = item.get('shipping_info') or {}
    descuento = item.get('discount_info') or {}
    doc = item.get('document_info') or {}
    moneda = (item.get('currency_info') or {}).get('currency_id') or 'ARS'
    ful = item.get('fulfillment_info') or {}

    monto_abs = abs(_dec(charge.get('detail_amount')) or Decimal('0'))
    detail_type = (charge.get('detail_type') or 'CHARGE').strip().upper()
    # CHARGE = ML te cobra → sale plata. BONUS = te bonifica → entra.
    monto = monto_abs if detail_type == 'BONUS' else -monto_abs

    rubro, nota = _rubro_desde_detalle(charge, ful)

    # Una bonificación anulada deja de ser un crédito
    estado = (charge.get('status') or '').strip().upper()
    fecha = _parse_fecha(charge.get('creation_date_time'))

    detalle_id = charge.get('detail_id')
    mov_id = charge.get('movement_id')
    ext_id = f'{grupo}-{detalle_id or mov_id}'
    # Un mismo detail_id puede traer varias filas (una por subtipo) en packs
    if charge.get('detail_sub_type'):
        ext_id += f'-{charge["detail_sub_type"]}'

    return {
        'cuenta_alias': alias,
        'origen': ORIGEN_ML_BILLING,
        'external_id': ext_id,
        'periodo': periodo_key[:7],
        'fecha': fecha,
        'concepto': (charge.get('transaction_detail') or '')[:300],
        'subtipo': (charge.get('detail_sub_type') or '').strip().upper() or None,
        'monto': monto,
        'moneda': moneda,
        'monto_bruto': _dec(descuento.get('charge_amount_without_discount')),
        'descuento': _dec(descuento.get('discount_amount')),
        'estado': estado or None,
        'computable': True,
        'order_id': str(venta.get('order_id')) if venta.get('order_id') else None,
        'item_id': item_info.get('item_id') or ful.get('item_id'),
        'payment_id': (str(venta.get('operation_id'))
                       if venta.get('operation_id') else
                       (str(charge.get('payment_id')) if charge.get('payment_id') else None)),
        'shipping_id': (str(envio.get('shipping_id'))
                        if envio.get('shipping_id') else None),
        'documento': charge.get('legal_document_number'),
        'cantidad': item_info.get('item_amount') or ful.get('quantity'),
        'raw': item,
        'rubro_sugerido': rubro,
        'nota_revision': nota,
        'revisar': rubro is None,
    }


def importar_ml_billing(alias: str, desde: date, hasta: date,
                        grupos=('ML', 'MP'),
                        document_types=('BILL', 'CREDIT_NOTE')) -> dict:
    """
    Importa el detalle de facturación de ML para cada mes del rango.

    Pagina con from_id / last_id como pide la documentación oficial: `offset`
    topea en 10.000 y no garantiza integridad en listados largos.
    """
    from core.account_manager import AccountManager

    mgr = AccountManager()
    client = mgr.get_client(alias)
    if client is None:
        raise ValueError(f'No hay cuenta ML con alias "{alias}"')

    combos = [(k, g, d) for k in _claves_periodo(desde, hasta)
              for g in grupos for d in document_types]

    with _Run(alias, ORIGEN_ML_BILLING, desde=desde, hasta=hasta) as run:
        run.progreso(f'0 de {len(combos)} bloques — '
                     f'límite de la API: {BILLING_REQUESTS_POR_MINUTO}/min')

        for i, (key, grupo, doc_type) in enumerate(combos, 1):
            from_id = 0
            while True:
                path = (f'/billing/integration/periods/key/{key}'
                        f'/group/{grupo}/details')
                params = {
                    'document_type': doc_type,
                    'limit': 1000,
                    'from_id': from_id,
                    'sort_by': 'ID',
                    'order_by': 'ASC',
                }
                try:
                    data = _billing_get(client, path, params)
                except Exception as e:
                    # Ningún bloque hace fallar la importación entera: se
                    # registra y se sigue con el siguiente. Perder un mes es
                    # mucho mejor que perder los once que ya se leyeron.
                    run.errores.append({
                        'periodo': key, 'grupo': grupo,
                        'document_type': doc_type, 'error': str(e)[:300],
                    })
                    break

                run.paginas += 1
                resultados = (data or {}).get('results') or []
                if not resultados:
                    break

                # UNA TRANSACCIÓN POR PÁGINA. Antes toda la importación iba en
                # una sola y un fallo al final descartaba lo ya leído: así se
                # perdieron 2.056 movimientos en la primera corrida real.
                try:
                    with session_scope() as s:
                        reglas = cargar_reglas(s)
                        for item in resultados:
                            run.leidos += 1
                            try:
                                datos = _normalizar_detalle_billing(
                                    item, alias, grupo, key)
                                if datos['fecha'] is None:
                                    datos['fecha'] = datetime.fromisoformat(
                                        key + 'T00:00:00')
                                if datos.get('rubro_sugerido') is None:
                                    run.sin_clasificar += 1
                                est = upsert_movimiento(s, datos, reglas)
                                if est == 'nuevo':
                                    run.nuevos += 1
                                elif est == 'actualizado':
                                    run.actualizados += 1
                            except Exception as e:
                                run.errores.append({
                                    'periodo': key,
                                    'detalle': (item.get('charge_info') or {}).get('detail_id'),
                                    'error': str(e)[:300],
                                })
                except Exception as e:
                    run.errores.append({
                        'periodo': key, 'grupo': grupo,
                        'error': f'no se pudo guardar la página: {str(e)[:250]}',
                    })

                last_id = (data or {}).get('last_id')
                if not last_id or last_id == from_id:
                    break
                from_id = last_id

            run.progreso(f'{i} de {len(combos)} bloques — '
                         f'{run.nuevos} nuevos, {run.sin_clasificar} sin clasificar')

        return run.resultado()


def _clasificar_percepcion(fila: dict) -> tuple:
    """
    Decide el rubro de una percepción a partir de los campos REALES del
    resumen: `tax_type`, `regimen_tax_type` y sus descripciones.

    La primera versión buscaba `type`, `label` y `name`, que no existen en la
    respuesta, así que todas las filas quedaban etiquetadas "Percepción" y
    ninguna se reconocía como Ingresos Brutos.

    Devuelve (codigo_rubro, etiqueta_legible).
    """
    tipo = str(fila.get('tax_type') or '').strip().upper()
    regimen = str(fila.get('regimen_tax_type') or '').strip().upper()
    desc = (fila.get('regimen_tax_type_description')
            or fila.get('tax_type_description')
            or '').strip()
    texto = f'{tipo} {regimen} {desc}'.lower()

    if 'iibb' in texto or 'brutos' in texto or 'sirtac' in texto:
        rubro = 'IIBB'
    elif 'iva' in texto:
        rubro = 'PERCEP'
    elif 'ganancia' in texto:
        rubro = 'RET_GAN'
    else:
        rubro = 'PERCEP'

    etiqueta = desc or f'Percepción {tipo or regimen or ""}'.strip()
    return rubro, etiqueta


def importar_ml_percepciones(alias: str, desde: date, hasta: date,
                             grupos=('ML', 'MP')) -> dict:
    """
    Percepciones impositivas del período (exclusivo MLA). Son plata que se te
    retiene: entran como egreso en IIBB o PERCEP según el impuesto.

    La respuesta documentada es {"summary": [ {...} ], "errors": []}, y cada
    fila trae `amount` (la percepción), `taxable_amount` (la base imponible),
    `aliquot`, `tax_type`, `document_id`, `bill_date` y `status`.

    Tres cosas que la primera versión hacía mal y acá están corregidas:

      1. El external_id era la POSICIÓN en la lista (`{key}-0`, `-1`, ...). Al
         reimportar, si ML devolvía las filas en otro orden o en otra cantidad,
         las percepciones se mezclaban entre sí y se acumulaban. Ahora la clave
         es `document_id` + `tax_type`, que identifica la percepción de verdad.

      2. No miraba `status`, así que sumaba percepciones que ML no aplicó.
         Ahora solo las APPLIED son computables; el resto queda registrado
         pero fuera de los totales.

      3. Fechaba todo el día 1 del período, ignorando `bill_date`. Eso cargaba
         un período entero contra los pocos días del mes en curso y daba meses
         en negativo. Ahora usa `bill_date` cuando viene.

    Se consulta cada grupo (ML y MP) por separado: sin el parámetro `group` la
    API devuelve los dos juntos y no se puede saber de cuál es cada fila.
    """
    from core.account_manager import AccountManager

    mgr = AccountManager()
    client = mgr.get_client(alias)
    if client is None:
        raise ValueError(f'No hay cuenta ML con alias "{alias}"')

    with _Run(alias, ORIGEN_ML_PERCEPCION, desde=desde, hasta=hasta) as run:
        for key in _claves_periodo(desde, hasta):
            for grupo in grupos:
                path = f'/billing/integration/periods/key/{key}/perceptions/summary'
                # Mismo límite de 5 por minuto que el resto de /billing.
                try:
                    data = _billing_get(client, path,
                                        {'group': grupo, 'currency': 'ARS'})
                except Exception as e:
                    run.errores.append({'periodo': key, 'grupo': grupo,
                                        'error': str(e)[:250]})
                    continue

                run.paginas += 1

                filas = []
                if isinstance(data, dict):
                    filas = data.get('summary') or []
                elif isinstance(data, list):
                    filas = data

                if not filas:
                    continue

                try:
                    with session_scope() as s:
                        reglas = cargar_reglas(s)
                        for i, fila in enumerate(filas):
                            if not isinstance(fila, dict):
                                continue
                            run.leidos += 1

                            monto = abs(_dec(fila.get('amount')) or Decimal('0'))
                            if monto == 0:
                                continue

                            rubro_real, etiqueta = _clasificar_percepcion(fila)
                            estado = str(fila.get('status') or '').strip().upper()

                            # NO SUMA. Las percepciones ya vienen, cargo por
                            # cargo, en el detalle de facturacion (subtipos
                            # CIVA, CIRE, IBNQ, IBCA, ...). Este endpoint es un
                            # RESUMEN de esos mismos cargos, no otra fuente:
                            # contarlo ademas duplicaba exactamente todo lo
                            # impositivo. Se guarda en un rubro neutro para
                            # poder cruzarlo contra el detalle.
                            rubro = 'CONCIL_PERCEP'
                            computable = False

                            # Clave estable: identifica la percepción, no su
                            # posición en la respuesta.
                            doc = fila.get('document_id')
                            tipo = (fila.get('tax_type')
                                    or fila.get('regimen_tax_type') or '')
                            if doc:
                                ext_id = f'{grupo}-{doc}-{tipo or i}'
                            else:
                                cargo = fila.get('perception_charge_number')
                                ext_id = (f'{grupo}-{key}-{tipo}-{cargo}'
                                          if cargo else
                                          f'{grupo}-{key}-{tipo or i}')

                            fecha = _parse_fecha(fila.get('bill_date'))
                            if fecha is None:
                                fecha = datetime.fromisoformat(key + 'T00:00:00')

                            base = _dec(fila.get('taxable_amount'))
                            alicuota = _dec(fila.get('aliquot'))
                            nota = None
                            if base and alicuota:
                                nota = (f'Base {base} x alícuota {alicuota}% '
                                        f'= {monto}')

                            datos = {
                                'cuenta_alias': alias,
                                'origen': ORIGEN_ML_PERCEPCION,
                                'external_id': ext_id,
                                'periodo': key[:7],
                                'fecha': fecha,
                                'concepto': str(etiqueta)[:300],
                                'subtipo': str(tipo)[:40] or None,
                                'monto': -monto,
                                'percepciones': monto,
                                'monto_bruto': base,
                                'moneda': fila.get('currency') or 'ARS',
                                'estado': estado or None,
                                'computable': computable,
                                'documento': fila.get('legal_document_number'),
                                'notas': nota,
                                'raw': fila,
                                'rubro_sugerido': rubro,
                                'revisar': False,
                                'nota_revision': (
                                    f'Resumen de percepciones ({rubro_real}, '
                                    f'estado {estado or "sin estado"}): el cargo '
                                    f'ya está contabilizado en el detalle de '
                                    f'facturación'),
                            }
                            try:
                                est = upsert_movimiento(s, datos, reglas)
                                if est == 'nuevo':
                                    run.nuevos += 1
                                elif est == 'actualizado':
                                    run.actualizados += 1
                            except Exception as e:
                                run.errores.append({'periodo': key,
                                                    'error': str(e)[:300]})
                except Exception as e:
                    run.errores.append({
                        'periodo': key, 'grupo': grupo,
                        'error': f'no se pudo guardar: {str(e)[:250]}'})

            run.progreso(f'período {key[:7]} listo — {run.nuevos} percepciones')

        return run.resultado()


# ══════════════════════════════════════════════════════════════════════════════
# MERCADOLIBRE — ÓRDENES (la venta en sí)
# ══════════════════════════════════════════════════════════════════════════════

def _normalizar_orden(orden: dict, alias: str) -> list:
    """
    Una orden genera un movimiento de ingreso por venta. Si trae retenciones
    en `payments[].tax_details`, genera además un movimiento por retención.
    """
    out = []
    order_id = str(orden.get('id'))
    fecha = _parse_fecha(orden.get('date_closed') or orden.get('date_created'))
    estado = (orden.get('status') or '').lower()
    moneda = orden.get('currency_id') or 'ARS'

    items = orden.get('order_items') or []
    primer_item = (items[0].get('item') or {}) if items else {}
    titulo = primer_item.get('title') or ''
    item_id = primer_item.get('id')
    cantidad = sum(int(i.get('quantity') or 0) for i in items) or None

    # Lo que pagó el comprador = producto (total_amount) + el envío cuando lo
    # paga él (Flex a cargo del comprador: 28.900 + 6.990 = 35.890 en la orden
    # del 25/11). El envío se separa para que "Ventas" sea solo producto.
    pagado = _dec(orden.get('paid_amount'))
    total = _dec(orden.get('total_amount')) or Decimal('0')
    monto = pagado if pagado is not None else total
    envio_cobrado = Decimal('0')
    if pagado is not None and total and pagado > total:
        envio_cobrado = pagado - total
        monto = total

    # marketplace_fee viene informado por ML; se guarda como referencia, el
    # cargo real se contabiliza desde billing para no duplicarlo.
    comision_ref = Decimal('0')
    for i in items:
        comision_ref += abs(_dec(i.get('sale_fee')) or Decimal('0')) * int(i.get('quantity') or 1)

    computable = estado not in ESTADOS_NO_COMPUTABLES

    out.append({
        'cuenta_alias': alias,
        'origen': ORIGEN_ML_ORDER,
        'external_id': order_id,
        'fecha': fecha,
        'concepto': (titulo or f'Venta {order_id}')[:300],
        'subtipo': 'VENTA',
        # Una orden cancelada se guarda con su monto pero computable=False: no
        # es un egreso de ese monto, simplemente no es un hecho económico.
        'monto': monto,
        'moneda': moneda,
        'monto_bruto': total,
        'comision': comision_ref or None,
        'estado': estado,
        'computable': computable,
        'order_id': order_id,
        'item_id': item_id,
        'cantidad': cantidad,
        'raw': {k: orden.get(k) for k in
                ('id', 'status', 'date_created', 'date_closed', 'total_amount',
                 'paid_amount', 'currency_id', 'order_items', 'payments',
                 'buyer', 'shipping')},
        'rubro_sugerido': 'CANCEL' if not computable else 'VTA_ML',
        'nota_revision': (f'Orden en estado {estado}: no suma al resultado'
                          if not computable else None),
    })

    if envio_cobrado:
        out.append({
            'cuenta_alias': alias,
            'origen': ORIGEN_ML_ORDER,
            'external_id': f'{order_id}-envio',
            'fecha': fecha,
            'concepto': f'Envío cobrado al comprador — {titulo}'[:300],
            'subtipo': 'ENVIO_COMPRADOR',
            'monto': envio_cobrado,
            'moneda': moneda,
            'estado': estado,
            'computable': computable,
            'order_id': order_id,
            'item_id': item_id,
            'rubro_sugerido': 'ENVIO_COBRADO' if computable else 'CANCEL',
        })

    # Retenciones impositivas informadas en los pagos de la orden
    for pago in (orden.get('payments') or []):
        pid = pago.get('id')
        for j, tax in enumerate(pago.get('tax_details') or []):
            monto_tax = abs(_dec(tax.get('original_amount')) or Decimal('0'))
            devuelto = abs(_dec(tax.get('refunded_amount')) or Decimal('0'))
            neto_tax = monto_tax - devuelto
            if neto_tax <= 0:
                continue
            entidad = (tax.get('mov_financial_entity') or '').strip().lower()
            rubro = ENTIDAD_FISCAL_RUBRO.get(entidad)
            detalle = (tax.get('mov_detail') or '').strip().lower()
            if rubro is None and 'sirtac' in detalle:
                rubro = 'IIBB'
            out.append({
                'cuenta_alias': alias,
                'origen': ORIGEN_ML_ORDER,
                'external_id': f'{order_id}-tax-{pid}-{j}',
                'fecha': _parse_fecha(pago.get('date_approved')) or fecha,
                'concepto': (f'{tax.get("mov_detail") or "Retención"} '
                             f'{tax.get("mov_financial_entity") or ""}').strip()[:300],
                'subtipo': (entidad or detalle or 'RETENCION')[:40].upper(),
                'monto': -neto_tax,
                'retenciones': neto_tax,
                'moneda': moneda,
                'estado': tax.get('tax_status'),
                'computable': (tax.get('tax_status') or '').lower() == 'applied',
                'order_id': order_id,
                'payment_id': str(pid) if pid else None,
                'raw': tax,
                'rubro_sugerido': rubro,
                'nota_revision': (None if rubro else
                                  f'Entidad fiscal no mapeada: {entidad or detalle}'),
                'revisar': rubro is None,
            })

    return out


def _envio_de_orden(s, client, orden: dict, alias: str):
    """
    Logística del envío y quién lo paga, de /shipments/{id}. Se pide una
    sola vez por orden: si la venta ya lo tiene guardado, no se repite.

    Devuelve {'logistica', 'costo_comprador', 'costo_lista'} o None.
    'self_service' = Flex. costo_comprador 0 = envío gratis (lo paga el
    vendedor).
    """
    sid = (orden.get('shipping') or {}).get('id')
    if not sid:
        return None
    previa = (s.query(Movimiento.raw)
              .filter_by(cuenta_alias=alias, origen=ORIGEN_ML_ORDER,
                         external_id=str(orden.get('id')))
              .scalar())
    if isinstance(previa, dict) and previa.get('_envio'):
        return previa['_envio']
    try:
        sh = client._get(f'/shipments/{sid}') or {}
    except Exception:
        return None
    opcion = sh.get('shipping_option') or {}
    return {
        'id': str(sid),
        'logistica': sh.get('logistic_type'),
        'modo': sh.get('mode'),
        'costo_comprador': opcion.get('cost'),
        'costo_lista': opcion.get('list_cost'),
    }


def importar_ml_ordenes(alias: str, desde: date, hasta: date,
                        dias_ventana: int = 15) -> dict:
    """
    Importa las ventas del rango desde /orders/search.

    Se usa esta fuente y no billing para el ingreso por venta: la propia
    documentación de ML dice que billing es solo para conciliación fiscal y
    que los datos de la venta salen de /orders.
    """
    from core.account_manager import AccountManager

    mgr = AccountManager()
    client = mgr.get_client(alias)
    if client is None:
        raise ValueError(f'No hay cuenta ML con alias "{alias}"')

    seller_id = client.account.user_id
    if not seller_id:
        seller_id = (client.get_me() or {}).get('id')

    with _Run(alias, ORIGEN_ML_ORDER, desde=desde, hasta=hasta) as run:
        for v_desde, v_hasta in _ventanas(desde, hasta, dias_ventana):
            offset, limit = 0, 50
            while True:
                params = {
                    'seller': seller_id,
                    'order.date_created.from': f'{v_desde.isoformat()}T00:00:00.000-03:00',
                    'order.date_created.to': f'{v_hasta.isoformat()}T23:59:59.000-03:00',
                    'sort': 'date_asc',
                    'offset': offset,
                    'limit': limit,
                }
                try:
                    data = client._get('/orders/search', params)
                except Exception as e:
                    run.errores.append({
                        'ventana': f'{v_desde}..{v_hasta}',
                        'offset': offset, 'error': str(e)[:300],
                    })
                    break

                run.paginas += 1
                resultados = (data or {}).get('results') or []
                if not resultados:
                    break

                # Una transacción por página: un fallo en la página 80 de 87 no
                # puede descartar las 79 anteriores.
                try:
                    with session_scope() as s:
                        reglas = cargar_reglas(s)
                        for orden in resultados:
                            run.leidos += 1
                            try:
                                envio = _envio_de_orden(s, client, orden, alias)
                                for datos in _normalizar_orden(orden, alias):
                                    if envio and datos.get('subtipo') == 'VENTA':
                                        datos['raw'] = {**(datos.get('raw') or {}), '_envio': envio}
                                    if datos['fecha'] is None:
                                        continue
                                    if datos.get('rubro_sugerido') is None:
                                        run.sin_clasificar += 1
                                    est = upsert_movimiento(s, datos, reglas)
                                    if est == 'nuevo':
                                        run.nuevos += 1
                                    elif est == 'actualizado':
                                        run.actualizados += 1
                            except Exception as e:
                                run.errores.append({
                                    'orden': orden.get('id'), 'error': str(e)[:300],
                                })
                except Exception as e:
                    run.errores.append({
                        'ventana': f'{v_desde}..{v_hasta}',
                        'error': f'no se pudo guardar la página: {str(e)[:250]}',
                    })

                total = ((data or {}).get('paging') or {}).get('total')
                offset += limit
                if len(resultados) < limit:
                    break
                if total is not None and offset >= int(total):
                    break
                if offset >= 10000:
                    run.errores.append({
                        'ventana': f'{v_desde}..{v_hasta}',
                        'error': 'ventana supera el tope de offset de /orders',
                    })
                    break
                time.sleep(PAUSA_ML)

            run.progreso(f'ventana {v_desde} → {v_hasta} — {run.nuevos} nuevos')

        return run.resultado()


# ══════════════════════════════════════════════════════════════════════════════
# PUBLICIDAD — consumo diario de Product Ads
# ══════════════════════════════════════════════════════════════════════════════

ORIGEN_ML_ADS = 'ml_ads'


def importar_ads_consumo(alias: str, desde: date, hasta: date) -> dict:
    """
    Gasto de Product Ads por publicación y por DÍA, desde las campañas.

    ML no factura la publicidad el día que se consume sino al llegar a un
    umbral: lo de fin de mes cae en la factura del mes siguiente (nov 2026:
    facturado 420k, consumido 582k; sep–nov suman igual). Con el consumo
    diario la publicidad queda en el mes en que se gastó, como en el panel.

    Un movimiento por día y publicación (`ads-<día>-<item>`), idempotente:
    si ML corrige un día (clics inválidos), se actualiza.
    """
    from core.account_manager import AccountManager
    from modules import meli_ads_engine as eng

    client = AccountManager().get_client(alias)
    if client is None:
        raise ValueError(f'No hay cuenta ML con alias "{alias}"')
    client._ensure_token()
    token = client.account.access_token

    with _Run(alias, ORIGEN_ML_ADS, desde=desde, hasta=hasta) as run:
        r = eng._ads_get('/advertising/advertisers', token,
                         params={'product_id': 'PADS'}, api_version='1')
        advs = ((r['data'] or {}).get('advertisers') or []) if r['ok'] else []
        if not advs:
            run.errores.append({'error': f'sin anunciante de Product Ads (HTTP {r["status"]})'})
            return run.resultado()
        a = advs[0]
        base = (f"/marketplace/advertising/{a.get('site_id') or 'MLA'}"
                f"/advertisers/{a.get('advertiser_id')}/product_ads")
        camps, _ = eng._mkt_paginado(f'{base}/campaigns/search', token, {
            'date_from': desde.isoformat(), 'date_to': hasta.isoformat()})
        nombres = {c.get('id'): c.get('name') or '' for c in camps}

        dia = desde
        while dia <= hasta:
            anuncios, st = eng._mkt_paginado(f'{base}/ads/search', token, {
                'date_from': dia.isoformat(), 'date_to': dia.isoformat(), 'metrics': 'cost'})
            run.paginas += 1
            if st != 200 and not anuncios:
                run.errores.append({'dia': str(dia), 'error': f'HTTP {st}'})
                dia += timedelta(days=1)
                continue
            try:
                with session_scope() as s:
                    reglas = cargar_reglas(s)
                    for ad in anuncios:
                        costo = _dec((ad.get('metrics') or {}).get('cost')) or Decimal('0')
                        item = str(ad.get('item_id') or '')
                        if costo <= 0 or not item:
                            continue
                        run.leidos += 1
                        cid = ad.get('campaign_id')
                        est = upsert_movimiento(s, {
                            'cuenta_alias': alias, 'origen': ORIGEN_ML_ADS,
                            'external_id': f'ads-{dia.isoformat()}-{item}',
                            'fecha': datetime.combine(dia, datetime.min.time()),
                            'concepto': f'Product Ads — {(ad.get("title") or item)[:200]}',
                            'subtipo': 'ADS_CONSUMO', 'monto': -costo,
                            'item_id': item,
                            'proveedor': f'campaña {nombres.get(cid) or cid}'[:120],
                            'raw': {'campana_id': cid, 'campana': nombres.get(cid, '')},
                            'rubro_sugerido': 'ADS_ML',
                        }, reglas)
                        if est == 'nuevo':
                            run.nuevos += 1
                        elif est == 'actualizado':
                            run.actualizados += 1
            except Exception as e:
                run.errores.append({'dia': str(dia), 'error': str(e)[:250]})
            dia += timedelta(days=1)
        run.progreso(f'{run.nuevos} días/publicación nuevos')
        return run.resultado()


# ══════════════════════════════════════════════════════════════════════════════
# ORQUESTADOR
# ══════════════════════════════════════════════════════════════════════════════

def importar_todo(alias_ml: str, desde: date, hasta: date,
                  alias_mp: str = None, fuentes=None) -> dict:
    """
    Corre todos los importadores para un rango. Secuencial a propósito: la
    documentación de billing advierte que el paralelismo es la causa típica
    de los 429.
    """
    fuentes = fuentes or ('ordenes', 'billing', 'percepciones', 'mp')
    salida = {}

    if 'ordenes' in fuentes:
        try:
            salida['ordenes'] = importar_ml_ordenes(alias_ml, desde, hasta)
        except Exception as e:
            salida['ordenes'] = {'error': str(e)[:300]}

    if 'billing' in fuentes:
        try:
            salida['billing'] = importar_ml_billing(alias_ml, desde, hasta)
        except Exception as e:
            salida['billing'] = {'error': str(e)[:300]}

    if 'percepciones' in fuentes:
        try:
            salida['percepciones'] = importar_ml_percepciones(alias_ml, desde, hasta)
        except Exception as e:
            salida['percepciones'] = {'error': str(e)[:300]}

    if 'mp' in fuentes:
        destino = alias_mp or alias_ml
        try:
            salida['mp'] = importar_mp_pagos(destino, desde, hasta)
        except Exception as e:
            salida['mp'] = {'error': str(e)[:300]}

    if 'ads' in fuentes:
        try:
            salida['ads'] = importar_ads_consumo(alias_ml, max(desde, hasta - timedelta(days=89)), hasta)
        except Exception as e:
            salida['ads'] = {'error': str(e)[:300]}

    # Ventas nuevas sin CMV = resultado inflado. Se valúan en el acto.
    if 'ordenes' in fuentes:
        try:
            from modules.contabilidad_cierre import aplicar_cmv
            salida['cmv'] = aplicar_cmv(desde, hasta, alias_ml)
            from modules.contabilidad_cierre import aplicar_flex
            salida['flex'] = aplicar_flex(desde, hasta, alias_ml)
        except Exception as e:
            salida['cmv'] = {'error': str(e)[:300]}

    return salida
