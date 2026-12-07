"""
Clientes: reputación, reclamos y preguntas, en una sola pantalla.

Reutiliza modules/postventa.py (lectura de reclamos, detalle, acciones) para
que el Inicio y esta pantalla muestren exactamente lo mismo.

Reputación
  - Color actual, MercadoLíder y las 3 métricas con los límites oficiales MLA
    de cada color (developers.mercadolibre.com.ar "Reputación de vendedores",
    revisado 07/12/2026).
  - Distancia al límite: cuántos casos más entran antes de bajar de color y
    cuántas ventas limpias faltan para subir.
  - Tendencia: ML no da historial, así que se guarda una foto por día.

Reclamos
  - Los que esperan una acción nuestra, por vencimiento. Al cerrarse dejan de
    venir de ML y pasan al archivo (no se borran): sirve para ver qué
    productos generan más reclamos.

Preguntas
  - Sin responder, agrupadas por conversación (comprador + publicación) con
    todo lo que ese comprador preguntó antes en esa publicación. Lo respondido
    se archiva (la IA lo usa de contexto).
"""
from __future__ import annotations

import math
import re
import time
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone

from core.db_storage import db_load, db_save
from core.ml_client import MLApiError
from modules import postventa as pv

AR = timezone(timedelta(hours=-3))

# ── Reputación ───────────────────────────────────────────────────────────────

# Límites MLA por color (fracción de ventas). Arriba de naranja: rojo.
LIMITES = {
    'claims':                {'lider': 0.01,  'verde': 0.015, 'amarillo': 0.03,  'naranja': 0.06},
    'cancellations':         {'lider': 0.005, 'verde': 0.01,  'amarillo': 0.025, 'naranja': 0.03},
    'delayed_handling_time': {'lider': 0.08,  'verde': 0.10,  'amarillo': 0.15,  'naranja': 0.22},
}
COLORES = ('verde', 'amarillo', 'naranja', 'rojo')
CASO = {'claims': ('reclamo', 'reclamos'), 'cancellations': ('cancelación', 'cancelaciones'),
        'delayed_handling_time': ('despacho con demora', 'despachos con demora')}
NIVELES = {'5_green': 'verde', '4_light_green': 'verde claro', '3_yellow': 'amarillo',
           '2_orange': 'naranja', '1_red': 'rojo'}
RANGO_NIVEL = {'1_red': 1, '2_orange': 2, '3_yellow': 3, '4_light_green': 4, '5_green': 5}
LIDER = {'silver': 'MercadoLíder', 'gold': 'MercadoLíder Gold', 'platinum': 'MercadoLíder Platinum'}
DIAS_TENDENCIA = 30
DIAS_HISTORIAL = 120


def color_de(clave: str, tasa: float) -> str:
    for c in ('verde', 'amarillo', 'naranja'):
        if tasa <= LIMITES[clave][c] + 1e-12:
            return c
    return 'rojo'


def _casos(clave, n):
    s, p = CASO[clave]
    return f'{n} {s if n == 1 else p}'


def distancia(clave: str, valor: int, tasa: float, base: int) -> dict:
    """Cuántos casos más entran sin bajar de color y cuántas ventas sin
    problemas hacen falta para subir uno."""
    color = color_de(clave, tasa)
    out = {'color': color, 'lider': tasa <= LIMITES[clave]['lider'] + 1e-12,
           'quedan': None, 'baja_a': None, 'sube_a': None, 'ventas_para_subir': None, 'cerca': False}
    if not base:
        return out
    if color != 'rojo':
        permitidos = math.floor(LIMITES[clave][color] * base + 1e-9)
        out['quedan'] = max(0, permitidos - valor)
        out['baja_a'] = COLORES[COLORES.index(color) + 1]
        out['cerca'] = out['quedan'] <= 1
    if color != 'verde':
        mejor = COLORES[COLORES.index(color) - 1]
        necesarias = math.ceil(valor / LIMITES[clave][mejor] - 1e-9)
        out['sube_a'] = mejor
        out['ventas_para_subir'] = max(0, necesarias - base)
    return out


def texto_distancia(clave: str, d: dict) -> str:
    partes = []
    if d['quedan'] is not None:
        n = d['quedan'] + 1
        partes.append(f'{_casos(clave, n)} más y pasás a {d["baja_a"]}' if d['quedan'] == 0 or n <= 3
                      else f'Entran {_casos(clave, d["quedan"])} más sin bajar de {d["color"]}')
    if d['sube_a']:
        partes.append(f'para volver a {d["sube_a"]} hacen falta ~{d["ventas_para_subir"]} ventas sin '
                      f'{CASO[clave][1]} (o que venzan casos del período)')
    t = '; '.join(partes)
    return t[:1].upper() + t[1:] if t else ''


def resumen(rep: dict) -> dict:
    """Color, MercadoLíder, métricas con su color y la distancia al límite."""
    base = pv.resumen_reputacion(rep)
    metricas = []
    for m in base['metricas']:
        tasa = m['tasa_pct'] / 100
        d = distancia(m['clave'], int(m['valor'] or 0), tasa, int(m['base'] or 0))
        metricas.append({**m, **d, 'texto': texto_distancia(m['clave'], d),
                         'limites': {k: round(v * 100, 2) for k, v in LIMITES[m['clave']].items()}})
    nivel = rep.get('level_id')
    peligro = min((m for m in metricas if m['quedan'] is not None), key=lambda m: m['quedan'], default=None)
    return {'nivel': nivel, 'color': NIVELES.get(nivel, 'sin color'), 'rango': RANGO_NIVEL.get(nivel, 0),
            'lider': LIDER.get(rep.get('power_seller_status') or '', None),
            'protegido_hasta': base['protegido_hasta'], 'nivel_real': base['nivel_real'],
            'ventas': base['ventas_periodo'],
            'periodo': ((rep.get('metrics') or {}).get('sales') or {}).get('period'),
            'metricas': metricas,
            'alerta': peligro['texto'] if peligro and peligro['cerca'] else None}


def _ruta_hist(alias):
    return f'data/clientes_reputacion_{_safe(alias)}.json'


def _safe(alias):
    return (alias or '').replace(' ', '_').replace('/', '-')


def guardar_foto(alias: str, res: dict, hoy: date) -> dict:
    h = db_load(_ruta_hist(alias))
    h = h if isinstance(h, dict) else {}
    h[hoy.isoformat()] = {'nivel': res['nivel'], 'tasas': {m['clave']: m['tasa_pct'] for m in res['metricas']}}
    corte = (hoy - timedelta(days=DIAS_HISTORIAL)).isoformat()
    h = {k: v for k, v in h.items() if k >= corte}
    db_save(_ruta_hist(alias), h)
    return h


def tendencia(hist: dict, hoy: date, actual: dict, dias: int = DIAS_TENDENCIA) -> dict:
    """Compara con la foto más cercana a hace `dias` días (o la más vieja que haya)."""
    objetivo = (hoy - timedelta(days=dias)).isoformat()
    viejas = sorted(k for k in hist if k < hoy.isoformat())
    if not viejas:
        return {'estado': 'sin_datos', 'texto': 'Se empieza a medir hoy: la tendencia aparece en unos días.'}
    previas = [k for k in viejas if k <= objetivo]
    ref = previas[-1] if previas else viejas[0]
    antes = hist[ref]
    r0, r1 = RANGO_NIVEL.get(antes.get('nivel'), 0), RANGO_NIVEL.get(actual['nivel'], 0)
    suma = 0.0   # métricas: positivo = empeoró
    for m in actual['metricas']:
        t0 = (antes.get('tasas') or {}).get(m['clave'])
        if t0 is not None:
            suma += (m['tasa_pct'] - t0) / max(m['limite_pct'], 0.01)
    estado = ('mejoro' if r1 > r0 else 'empeoro' if r1 < r0 else
              'empeoro' if suma > 0.1 else 'mejoro' if suma < -0.1 else 'igual')
    desde = f'desde el {ref[8:10]}/{ref[5:7]}'
    txt = {'mejoro': 'Mejoró', 'empeoro': 'Empeoró', 'igual': 'Sin cambios'}[estado] + ' ' + desde
    if r1 != r0:
        txt += f' (de {NIVELES.get(antes.get("nivel"), "?")} a {NIVELES.get(actual["nivel"], "?")})'
    return {'estado': estado, 'texto': txt, 'desde': ref, 'parcial': not previas}


def reputacion(client, alias: str) -> dict:
    u = client._get(f'/users/{pv._uid(client)}')
    res = resumen(u.get('seller_reputation') or {})
    hoy = datetime.now(AR).date()
    res['tendencia'] = tendencia(guardar_foto(alias, res, hoy), hoy, res)
    res['cuenta'] = u.get('nickname')
    return res


# ── Datos de publicaciones (foto, título) ────────────────────────────────────

def items_basicos(client, ids) -> dict:
    out = {}
    ids = [i for i in dict.fromkeys(ids) if i]
    for i in range(0, len(ids), 20):
        try:
            data = client._get('/items', {'ids': ','.join(ids[i:i + 20]),
                                          'attributes': 'id,title,secure_thumbnail,thumbnail,permalink,price,'
                                                        'available_quantity,status'}) or []
        except MLApiError:
            continue
        for e in data:
            b = e.get('body') or {}
            if b.get('id'):
                out[b['id']] = {'titulo': b.get('title'), 'imagen': b.get('secure_thumbnail') or b.get('thumbnail'),
                                'permalink': b.get('permalink'), 'precio': b.get('price'),
                                'stock': b.get('available_quantity'), 'estado': b.get('status')}
    return out


def apodos(client, ids, cache={}) -> dict:  # noqa: B006 — cache de proceso a propósito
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


# ── Reclamos ─────────────────────────────────────────────────────────────────

def _ruta_reclamos(alias):
    return f'data/clientes_reclamos_{_safe(alias)}.json'


def ordenar_reclamos(rs: list[dict]) -> list[dict]:
    lejos = '9999'
    return sorted(rs, key=lambda r: (not r.get('me_toca'), r.get('vence') or lejos))


def sincronizar(registro: dict, abiertos: list[dict], ahora: str) -> dict:
    """Los que ya no vienen abiertos pasan al archivo con la fecha de cierre."""
    reg = {'abiertos': dict(registro.get('abiertos') or {}), 'cerrados': list(registro.get('cerrados') or [])}
    ids = {r['id'] for r in abiertos}
    for cid, r in list(reg['abiertos'].items()):
        if cid not in ids:
            reg['cerrados'].insert(0, {**r, 'cerrado': ahora})
            del reg['abiertos'][cid]
    for r in abiertos:
        previo = reg['abiertos'].get(r['id']) or {}
        reg['abiertos'][r['id']] = {k: r.get(k) for k in ('id', 'orden', 'producto', 'item_id', 'comprador',
                                                           'motivo', 'creado', 'imagen')} | \
            {'visto': previo.get('visto') or ahora}
    reg['cerrados'] = reg['cerrados'][:1000]
    return reg


def productos_con_reclamos(reg: dict, top: int = 5) -> list[dict]:
    todos = list(reg.get('abiertos', {}).values()) + list(reg.get('cerrados') or [])
    cnt = Counter(r.get('item_id') for r in todos if r.get('item_id'))
    nombre = {r['item_id']: r.get('producto') for r in todos if r.get('item_id')}
    motivos = defaultdict(Counter)
    for r in todos:
        if r.get('item_id'):
            motivos[r['item_id']][r.get('motivo') or 'Otro'] += 1
    return [{'item_id': i, 'producto': nombre.get(i), 'reclamos': n,
             'motivo': motivos[i].most_common(1)[0][0]} for i, n in cnt.most_common(top)]


def reclamos(client, alias: str) -> dict:
    rs = pv.reclamos_abiertos(client)
    info = items_basicos(client, [r.get('item_id') for r in rs])
    ahora = datetime.now(AR)
    for r in rs:
        i = info.get(r.get('item_id')) or {}
        r['imagen'] = i.get('imagen')
        r['permalink'] = i.get('permalink')
        r['horas_restantes'] = pv.horas_hasta(r['vence']) if r.get('vence') else None
    reg = sincronizar(db_load(_ruta_reclamos(alias)) or {}, rs, ahora.isoformat(timespec='seconds'))
    db_save(_ruta_reclamos(alias), reg)
    rs = ordenar_reclamos(rs)
    return {'pendientes': [r for r in rs if r.get('me_toca')], 'esperando': [r for r in rs if not r.get('me_toca')],
            'archivados': reg['cerrados'][:50], 'total_archivados': len(reg['cerrados']),
            'productos': productos_con_reclamos(reg)}


# ── Preguntas ────────────────────────────────────────────────────────────────

MAX_PREGUNTAS = 500
LARGO_MAX = 2000


def _ruta_respondidas(alias):
    return f'data/clientes_respondidas_{_safe(alias)}.json'


def _q(q: dict) -> dict:
    a = q.get('answer') or {}
    return {'id': str(q.get('id')), 'texto': (q.get('text') or '').strip(), 'fecha': q.get('date_created'),
            'estado': q.get('status'),
            'respuesta': (a.get('text') or '').strip() or None, 'respuesta_fecha': a.get('date_created')}


def sin_responder(client) -> list[dict]:
    uid = pv._uid(client)
    out, offset = [], 0
    while offset < MAX_PREGUNTAS:
        d = client._get('/questions/search', {'seller_id': uid, 'status': 'UNANSWERED', 'api_version': 4,
                                              'limit': 50, 'offset': offset,
                                              'sort_fields': 'date_created', 'sort_types': 'ASC'}) or {}
        qs = d.get('questions') or []
        out += qs
        offset += 50
        if len(qs) < 50 or offset >= (d.get('total') or 0):
            break
    return out


def agrupar(preguntas: list[dict]) -> list[dict]:
    """Una conversación por comprador + publicación, la más vieja primero."""
    grupos = {}
    for q in preguntas:
        comp = str((q.get('from') or {}).get('id') or '')
        clave = f'{comp}-{q.get("item_id")}'
        g = grupos.setdefault(clave, {'id': clave, 'comprador_id': comp, 'item_id': q.get('item_id'),
                                      'pendientes': []})
        g['pendientes'].append(_q(q))
    for g in grupos.values():
        g['pendientes'].sort(key=lambda x: x['fecha'] or '')
        g['desde'] = g['pendientes'][0]['fecha']
    return sorted(grupos.values(), key=lambda g: g['desde'] or '')


def historial_comprador(client, item_id: str, comprador_id: str) -> list[dict]:
    try:
        d = client._get('/questions/search', {'item': item_id, 'from': comprador_id, 'api_version': 4,
                                              'limit': 50, 'sort_fields': 'date_created', 'sort_types': 'ASC'}) or {}
    except MLApiError:
        return []
    return [_q(q) for q in d.get('questions') or [] if q.get('status') == 'ANSWERED']


_RE_CONV = re.compile(r'^(\d+)-(ML[A-Z]\d+)$')


def conversacion(client, conv_id: str) -> dict:
    """La conversación leída de nuevo de ML (no se confía en lo que manda el navegador)."""
    m = _RE_CONV.match(conv_id or '')
    if not m:
        raise NoSePuede('Conversación inválida.')
    comp, item = m.groups()
    d = client._get('/questions/search', {'item': item, 'from': comp, 'api_version': 4, 'limit': 50,
                                          'sort_fields': 'date_created', 'sort_types': 'ASC'}) or {}
    qs = d.get('questions') or []
    pend = [_q(q) for q in qs if q.get('status') == 'UNANSWERED']
    if not pend:
        raise NoSePuede('Esta conversación ya no tiene preguntas sin responder. Actualizá la lista.')
    nick = apodos(client, [comp]).get(comp)
    return {'id': conv_id, 'comprador_id': comp, 'item_id': item, 'comprador': nick or 'Comprador',
            'pendientes': pend, 'anteriores': [_q(q) for q in qs if q.get('status') == 'ANSWERED']}


def _clave(alias, qid):
    from modules import inicio_dashboard as ini
    return ini.clave('pregunta', alias, qid)


def sin_quitadas(convs: list[dict], alias: str, archivados: dict) -> list[dict]:
    """Saca las preguntas quitadas a mano (acá o con "Marcar como resuelto" en
    el Inicio). Una pregunta nueva del mismo comprador tiene otro id: reaparece."""
    out = []
    for c in convs:
        pend = [q for q in c['pendientes'] if _clave(alias, q['id']) not in archivados]
        if pend:
            out.append({**c, 'pendientes': pend, 'desde': pend[0]['fecha']})
    return out


def quitar(alias: str, conv: dict) -> list[str]:
    """Saca la conversación de pendientes sin responder en ML."""
    from modules import inicio_dashboard as ini
    claves = []
    for q in conv['pendientes']:
        k = _clave(alias, q['id'])
        ini.archivar({'key': k, 'tipo': 'pregunta', 'alias': alias, 'id': q['id'], 'cliente': conv.get('comprador'),
                      'texto': q['texto'], 'producto': (conv.get('producto') or {}).get('titulo')})
        claves.append(k)
    return claves


def volver(alias: str, claves: list[str]) -> int:
    from modules import inicio_dashboard as ini
    pref = f'pregunta:{alias}:'
    return sum(ini.desarchivar(k) for k in claves if isinstance(k, str) and k.startswith(pref))


def preguntas(client, alias: str) -> list[dict]:
    from modules import inicio_dashboard as ini
    convs = sin_quitadas(agrupar(sin_responder(client)), alias, ini.archivados())
    info = items_basicos(client, [c['item_id'] for c in convs])
    nicks = apodos(client, [c['comprador_id'] for c in convs])
    ahora = datetime.now(timezone.utc)
    for c in convs:
        c.update({'producto': info.get(c['item_id']) or {}, 'comprador': nicks.get(c['comprador_id']) or 'Comprador',
                  'anteriores': historial_comprador(client, c['item_id'], c['comprador_id']),
                  'horas': -(pv.horas_hasta(c['desde'], ahora) or 0)})
        time.sleep(0.03)
    return convs


# ── Respuesta: reglas de ML y envío ──────────────────────────────────────────

_RE_EMAIL = re.compile(r'[\w.+-]+@[\w-]+\.[\w.]+')
_RE_URL = re.compile(r'(https?://|www\.)\S+|\b[\w-]+\.(com|net|org|ar)(\.ar)?\b', re.I)
_RE_TEL = re.compile(r'(?<![\d$.,])(?:\+?\d[\s\-]?){8,}(?![\d.,])')
_RE_WSP = re.compile(r'whats\s*app|wsp\b|wpp\b|telegram|instagram|facebook', re.I)
MARCA = '⚠️'


def revisar(texto: str) -> list[str]:
    """Problemas que impiden enviar: vacío, largo, datos de contacto o un dato a completar."""
    t = (texto or '').strip()
    probs = []
    if not t:
        return ['La respuesta está vacía.']
    if len(t) > LARGO_MAX:
        probs.append(f'Tiene {len(t)} caracteres: ML acepta hasta {LARGO_MAX}.')
    if _RE_EMAIL.search(t):
        probs.append('Tiene un email: ML no permite datos de contacto.')
    if _RE_URL.search(t):
        probs.append('Tiene un link o página externa: ML no lo permite.')
    if _RE_TEL.search(t):
        probs.append('Parece tener un teléfono: ML no permite datos de contacto.')
    if _RE_WSP.search(t):
        probs.append('Menciona WhatsApp u otra red: ML no lo permite.')
    if MARCA in t or '[COMPLETAR' in t.upper():
        probs.append('Falta completar un dato marcado con ⚠️.')
    return probs


class NoSePuede(Exception):
    pass


def responder(client, alias: str, conv: dict, texto: str, por: str) -> list[str]:
    """Publica la respuesta en cada pregunta pendiente de la conversación (la
    pantalla ya pidió confirmación). Devuelve los ids respondidos."""
    probs = revisar(texto)
    if probs:
        raise NoSePuede(' '.join(probs))
    hechas = []
    for q in conv['pendientes']:
        qid = pv._num(q['id'], 'Pregunta')
        try:
            client._post('/answers', {'question_id': int(qid), 'text': texto.strip()})
            hechas.append(qid)
        except MLApiError as e:
            if hechas:
                break
            raise NoSePuede('Mercado Libre no aceptó la respuesta: ' + _msg(e))
    archivar_respuesta(alias, conv, texto.strip(), hechas, por)
    return hechas


def _msg(e) -> str:
    from modules.promociones import error_legible
    return error_legible(e)


def archivar_respuesta(alias: str, conv: dict, texto: str, ids: list[str], por: str) -> None:
    d = db_load(_ruta_respondidas(alias))
    d = d if isinstance(d, dict) else {}
    ahora = datetime.now(AR).isoformat(timespec='seconds')
    c = d.setdefault(conv['id'], {'item_id': conv.get('item_id'), 'comprador_id': conv.get('comprador_id'),
                                  'comprador': conv.get('comprador'), 'mensajes': []})
    for q in conv['pendientes']:
        if q['id'] in ids:
            c['mensajes'].append({'pregunta': q['texto'], 'fecha': q['fecha'], 'respuesta': texto,
                                  'respondida': ahora, 'por': por})
    c['mensajes'] = c['mensajes'][-50:]
    db_save(_ruta_respondidas(alias), d)


def respondidas_item(alias: str, item_id: str, limite: int = 15) -> list[dict]:
    d = db_load(_ruta_respondidas(alias)) or {}
    out = [m for c in d.values() if c.get('item_id') == item_id for m in c.get('mensajes') or []]
    return sorted(out, key=lambda m: m.get('respondida') or '', reverse=True)[:limite]


# ── Firma de la tienda ───────────────────────────────────────────────────────

def _ruta_config(alias):
    return f'data/clientes_config_{_safe(alias)}.json'


def firma(alias: str, por_defecto: str = '') -> str:
    c = db_load(_ruta_config(alias)) or {}
    return (c.get('firma') or por_defecto or alias).strip()


def guardar_firma(alias: str, texto: str) -> str:
    t = re.sub(r'\s+', ' ', texto or '').strip()[:60]
    if not t:
        raise NoSePuede('La firma no puede quedar vacía.')
    if revisar(t) and any('contacto' in p or 'link' in p or 'WhatsApp' in p for p in revisar(t)):
        raise NoSePuede('La firma no puede tener datos de contacto ni links.')
    c = db_load(_ruta_config(alias)) or {}
    c['firma'] = t
    db_save(_ruta_config(alias), c)
    return t


def reclamo_completo(client, claim_id) -> tuple[dict, dict]:
    """(reclamo, detalle) leídos de nuevo de ML, para el borrador de la IA."""
    det = pv.detalle_reclamo(client, claim_id)
    claim = det['claim']
    cid = claim.get('id')
    detail = pv._get_o_vacio(client, f'{pv.CLAIMS}/{cid}/detail')
    orden = (pv._get_o_vacio(client, f'/orders/{claim.get("resource_id")}')
             if claim.get('resource') == 'order' else {})
    it = ((orden.get('order_items') or [{}])[0].get('item') or {})
    r = {'id': str(cid), 'item_id': it.get('id'), 'producto': it.get('title'),
         'comprador': (orden.get('buyer') or {}).get('nickname'),
         'titulo': detail.get('title'), 'descripcion': detail.get('description'),
         **pv.urgencia_reclamo(claim, detail, {})}
    return r, det
