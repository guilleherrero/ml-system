"""
Crear Publicaciones: arma una publicación nueva de ML paso a paso.

No duplica herramientas:
  - Título, ficha técnica y descripción salen del mismo motor de "Optimizar
    con IA" (seo_optimizer.run_new_listing, el que usa también "Lanzar
    producto"). Cuesta plata (Claude): se corre solo cuando el usuario toca el
    botón, que muestra el costo antes.
  - El precio se calcula en la pantalla con el motor de la Calculadora
    (static/js/calculadora_motor.js + /calculadora/api/datos).
  - El margen mínimo se vuelve a verificar acá antes de publicar, con los
    cargos reales de ML a ESE precio (misma cuenta que Cambios y Monitoreo).

Los borradores se guardan por cuenta en db_storage.
"""
from __future__ import annotations

import logging
import os
import threading
import time
import unicodedata
import uuid
from dataclasses import dataclass

from core.db_storage import db_load, db_save
from core.ml_client import MLApiError
from modules import cambios_monitoreo as cm
from modules import precio_motor as pm

_logger = logging.getLogger(__name__)

MARGEN_MIN = cm.MARGEN_MIN
COSTO_IA_USD = 0.50          # estimado de una corrida de run_new_listing (Haiku + Opus)
FOTOS_RECOMENDADAS = 6
FOTO_LADO_MIN = 1200
TITULO_MAX = 60
DESCRIPCION_MIN = 500
GARANTIAS = ('Garantía del vendedor', 'Garantía de fábrica', 'Sin garantía')

IA_MAX_SEG = 12 * 60         # una corrida tarda 2 a 4 minutos; más que esto es que se cortó


def _safe(alias):
    return (alias or '').replace(' ', '_').replace('/', '-')


def _ruta(alias):
    return f'data/crear_borradores_{_safe(alias)}.json'


def _norm(s: str) -> str:
    s = unicodedata.normalize('NFKD', (s or '').lower())
    return ''.join(c for c in s if not unicodedata.combining(c) and (c.isalnum() or c == ' ')).strip()


# ── Borradores ───────────────────────────────────────────────────────────────

def borradores(alias: str) -> dict:
    d = db_load(_ruta(alias))
    return d if isinstance(d, dict) else {}


def guardar_borrador(alias: str, datos: dict) -> dict:
    todos = borradores(alias)
    bid = datos.get('id') or uuid.uuid4().hex[:10]
    datos = {**datos, 'id': bid, 'actualizado': cm.ahora_ar().isoformat(timespec='seconds')}
    todos[bid] = datos
    db_save(_ruta(alias), todos)
    return datos


def borrar_borrador(alias: str, bid: str) -> None:
    todos = borradores(alias)
    if todos.pop(bid, None) is not None:
        db_save(_ruta(alias), todos)


def lista_borradores(alias: str) -> list[dict]:
    out = [{'id': b['id'], 'nombre': (b.get('producto') or {}).get('nombre') or 'Sin nombre',
            'titulo': b.get('titulo') or '', 'paso': b.get('paso') or 1, 'actualizado': b.get('actualizado'),
            'publicada': b.get('publicada'), 'duplica': (b.get('origen') or {}).get('item_id')}
           for b in borradores(alias).values()]
    return sorted(out, key=lambda b: b['actualizado'] or '', reverse=True)


# ── Categoría y catálogo ─────────────────────────────────────────────────────

def categorias(client, texto: str) -> list[dict]:
    data = client._get('/sites/MLA/domain_discovery/search', {'q': texto, 'limit': 6}) or []
    vistos, out = set(), []
    for d in data:
        cid = d.get('category_id')
        if cid and cid not in vistos:
            vistos.add(cid)
            out.append({'id': cid, 'nombre': d.get('category_name') or cid, 'dominio': d.get('domain_name') or ''})
    return out


def productos_catalogo(client, texto: str, category_id: str = '') -> list[dict]:
    """Fichas de catálogo de ML que coinciden con el producto (para avisar)."""
    params = {'status': 'active', 'site_id': 'MLA', 'q': texto, 'limit': 5}
    if category_id:
        params['category_id'] = category_id
    try:
        data = client._get('/products/search', params) or {}
    except MLApiError as e:
        _logger.warning('[crear] catálogo: %s', e)
        return []
    out = []
    for r in data.get('results') or []:
        out.append({'id': r.get('id'), 'nombre': r.get('name') or '', 'dominio': r.get('domain_id') or '',
                    'foto': ((r.get('pictures') or [{}])[0] or {}).get('url')})
    return out


def competencia_catalogo(client, product_id: str) -> dict:
    """Precios de los que ya venden en la ficha y sus publicaciones (para la IA)."""
    try:
        data = client._get(f'/products/{product_id}/items', {'limit': 20}) or {}
    except MLApiError:
        return {'precios': [], 'competidores': []}
    filas = data.get('results') or []
    precios = sorted(float(r['price']) for r in filas if r.get('price'))
    ids = [r['item_id'] for r in filas if r.get('item_id')][:8]
    comps = []
    if ids:
        try:
            for e in client._get('/items', {'ids': ','.join(ids)}) or []:
                b = e.get('body') or {}
                if not b.get('id'):
                    continue
                sh = b.get('shipping') or {}
                comps.append({'id': b['id'], 'title': b.get('title') or '', 'price': b.get('price'),
                              'sold_quantity': b.get('sold_quantity'), 'photos_count': len(b.get('pictures') or []),
                              'attributes': b.get('attributes') or [], 'premium': b.get('listing_type_id') == 'gold_pro',
                              'free_ship': sh.get('free_shipping'), 'full_ship': sh.get('logistic_type') == 'fulfillment',
                              'permalink': b.get('permalink')})
        except MLApiError as e:
            _logger.warning('[crear] competidores de %s: %s', product_id, e)
    return {'precios': precios, 'competidores': comps}


def atributos_categoria(client, category_id: str) -> list[dict]:
    """Atributos que se cargan a mano, obligatorios primero."""
    out = []
    for a in client._get(f'/categories/{category_id}/attributes') or []:
        tags = a.get('tags') or {}
        if isinstance(tags, list):
            tags = {t: True for t in tags}
        if tags.get('hidden') or tags.get('read_only') or tags.get('fixed'):
            continue
        req = bool(tags.get('required') or tags.get('catalog_required'))
        cond = bool(tags.get('conditional_required'))
        out.append({
            'id': a.get('id'), 'nombre': a.get('name') or a.get('id'), 'tipo': a.get('value_type'),
            'requerido': req, 'condicional': cond, 'importante': a.get('relevance') == 1,
            'valores': [{'id': v.get('id'), 'nombre': v.get('name')} for v in (a.get('values') or [])][:300],
            'unidades': [u.get('name') or u.get('id') for u in (a.get('allowed_units') or [])],
            'unidad_def': a.get('default_unit'), 'max': a.get('value_max_length'),
            'variacion': bool(tags.get('allow_variations') or tags.get('variation_attribute')),
        })
    orden = lambda a: (not a['requerido'], not a['condicional'], not a['importante'], a['nombre'])
    return sorted(out, key=orden)


def porcentaje_ficha(attrs: list[dict], valores: dict) -> dict:
    lleno = lambda a: bool(str(valores.get(a['id']) or '').strip())
    req = [a for a in attrs if a['requerido']]
    imp = [a for a in attrs if a['requerido'] or a['condicional'] or a['importante']]
    return {'requeridos': sum(map(lleno, req)), 'total_requeridos': len(req),
            'importantes': sum(map(lleno, imp)), 'total_importantes': len(imp),
            'pct': round(100 * sum(map(lleno, imp)) / len(imp)) if imp else 100,
            'faltan_requeridos': [a['nombre'] for a in req if not lleno(a)]}


def mapear_ficha_ia(attrs: list[dict], ficha_ia: list[dict]) -> dict:
    """{attr_id: valor} a partir de lo que propuso la IA (por nombre de atributo)."""
    por_nombre = {_norm(a['nombre']): a for a in attrs}
    out = {}
    for f in ficha_ia or []:
        a = por_nombre.get(_norm(f.get('name') or ''))
        val = (f.get('value') or '').replace('[SUGERIR:', '').strip(' ]')
        if not a or not val or val.lower() in ('n/a', 'no aplica', '-'):
            continue
        if a['valores']:
            op = next((v for v in a['valores'] if _norm(v['nombre']) == _norm(val)), None)
            out[a['id']] = op['nombre'] if op else val
        else:
            out[a['id']] = val
    return out


# ── IA (motor de Optimizar con IA) ───────────────────────────────────────────

def _ruta_trabajo(tid: str) -> str:
    # Absoluta: db_storage usa la ruta como clave.
    return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'data', 'jobs', f'crear_ia_{tid}.json')


def lanzar_ia(client, idea: str, precio_esperado: float = 0, competidores: list | None = None) -> str:
    """Corre el motor en un hilo. El estado se guarda en la base y no en memoria:
    Render corre más de una copia del servidor y la consulta puede caer en otra
    distinta de la que lo lanzó (pasaba "Esa corrida ya no existe")."""
    tid = uuid.uuid4().hex
    trabajo = {'estado': 'corriendo', 'inicio': time.time()}
    db_save(_ruta_trabajo(tid), trabajo)

    def correr():
        from modules.seo_optimizer import run_new_listing
        try:
            r = run_new_listing(idea, client, expected_price=precio_esperado or 0,
                                competitor_products=competidores or None)
            plan = (r or {}).get('optimization_plan') or {}
            trabajo.update(estado='listo', resultado={
                'titulos': plan.get('titles') or [],
                'titulo_recomendado': plan.get('titulo_recomendado') or '',
                'motivo': plan.get('titulo_recomendado_motivo') or '',
                'ficha': plan.get('ficha_attrs') or [],
                'descripcion': plan.get('description') or '',
                'fotos': plan.get('fotos_recomendadas') or '',
                'alerta_catalogo': plan.get('alerta_catalogo') or '',
                'categoria': (r or {}).get('summary', {}).get('category') or '',
            })
        except Exception as e:
            _logger.exception('[crear] IA')
            trabajo.update(estado='error', error=str(e)[:300])
        try:
            db_save(_ruta_trabajo(tid), trabajo)
        except Exception:
            _logger.exception('[crear] no pude guardar el resultado de la IA')

    threading.Thread(target=correr, daemon=True).start()
    return tid


def estado_ia(tid: str) -> dict | None:
    t = db_load(_ruta_trabajo(tid)) if tid else None
    if not isinstance(t, dict):
        return None
    t['segundos'] = int(time.time() - t.get('inicio', time.time()))
    if t.get('estado') == 'corriendo' and t['segundos'] > IA_MAX_SEG:
        # El hilo murió (reinicio o actualización del servidor) sin guardar el resultado.
        t.update(estado='error', error='Se cortó porque el servidor se reinició mientras generaba. Volvé a generar.')
    return t


# ── Fotos ────────────────────────────────────────────────────────────────────

def subir_foto(client, contenido: bytes, nombre: str, mime: str) -> dict:
    import requests
    from core.ml_client import ML_API_BASE
    client._ensure_token()
    r = requests.post(f'{ML_API_BASE}/pictures/items/upload',
                      headers={'Authorization': f'Bearer {client.account.access_token}'},
                      files={'file': (nombre, contenido, mime)}, timeout=60)
    if not r.ok:
        raise ValueError(f'ML no aceptó la foto {nombre}: {r.text[:200]}')
    j = r.json() or {}
    vars_ = j.get('variations') or []
    grande = max(vars_, key=lambda v: _area(v.get('size')), default={})
    chica = min(vars_, key=lambda v: _area(v.get('size')), default={})
    return {'id': j.get('id'), 'url': grande.get('secure_url') or grande.get('url'),
            'mini': chica.get('secure_url') or chica.get('url'), 'max_size': j.get('max_size') or grande.get('size')}


def _area(size):
    try:
        w, h = (int(x) for x in (size or '0x0').split('x'))
        return w * h
    except ValueError:
        return 0


# ── Precio: margen real a un precio dado ─────────────────────────────────────

@dataclass
class Cobro:
    """Lo que ML cobra a UN precio exacto (no tramos): comisión, cargo fijo y envío reales."""
    comision: float           # fracción: comisión + cuotas
    fijo: float               # fixed_fee de listing_prices a este precio
    envio: float              # lo que paga el vendedor por el envío a este precio
    impuestos: float
    envio_estimado: bool = False

    def ganancia(self, precio: float, costo: float) -> float:
        return precio * (1 - self.comision - self.impuestos) - self.fijo - self.envio - costo

    def margen(self, precio: float, costo: float) -> float | None:
        return self.ganancia(precio, costo) / precio if precio > 0 else None


def cobro(client, alias, category_id, precio, listing_type, tag, dims: str,
          envio_gratis: bool = False) -> Cobro | None:
    """Lo que ML cobraría por una publicación que todavía no existe, a este precio."""
    from web.duplicador_routes import _cargos
    params = {'price': precio, 'listing_type_id': listing_type, 'category_id': category_id}
    if tag:
        params['tags'] = tag
    det = None
    for _ in range(3):
        try:
            r = client._get('/sites/MLA/listing_prices', params)
            d = r[0] if isinstance(r, list) and r else r
            det = (d or {}).get('sale_fee_details')
            if det:
                break
        except MLApiError:
            time.sleep(0.5)
    if not det:
        return None
    envio = None
    try:
        uid = client.account.user_id or (client.get_me() or {}).get('id')
        r = client._get(f'/users/{uid}/shipping_options/free', {
            'dimensions': dims, 'item_price': precio, 'listing_type_id': listing_type,
            'mode': 'me2', 'condition': 'new', 'logistic_type': 'drop_off'})
        envio = ((r.get('coverage') or {}).get('all_country') or {}).get('list_cost')
    except MLApiError:
        pass
    comision = (float(det.get('meli_percentage_fee') or det.get('percentage_fee') or 0)
                + float(det.get('financing_add_on_fee') or 0)) / 100
    c = _cargos(alias, None)[0]
    paga_vendedor = precio >= c.umbral_envio or c.envio_bajo_umbral or envio_gratis
    return Cobro(comision=comision, fijo=float(det.get('fixed_fee') or 0),
                 envio=(float(envio) if envio else c.envio) if paga_vendedor else 0.0,
                 impuestos=pm.tasa_impuestos(), envio_estimado=paga_vendedor and not envio)


# ── Puntaje de calidad (0–100) ───────────────────────────────────────────────

def puntaje(b: dict, attrs: list[dict] | None = None) -> dict:
    """Puntaje propio por reglas (ML no puntúa una publicación que no existe)."""
    faltan, pts = [], 0
    titulo = (b.get('titulo') or '').strip()
    if 25 <= len(titulo) <= TITULO_MAX:
        pts += 15
    elif titulo:
        pts += 7
        faltan.append('Título muy corto: usá hasta 60 caracteres con lo que busca la gente')
    else:
        faltan.append('Falta el título')
    if b.get('titulo_de_ia'):
        pts += 5
    else:
        faltan.append('El título no salió del análisis de palabras clave')
    fp = porcentaje_ficha(attrs or [], b.get('atributos') or {}) if attrs else {'pct': 0, 'faltan_requeridos': []}
    pts += round(25 * fp['pct'] / 100)
    if fp['faltan_requeridos']:
        faltan.append('Ficha técnica: faltan obligatorios (' + ', '.join(fp['faltan_requeridos'][:5]) + ')')
    elif fp['pct'] < 100:
        faltan.append(f'Ficha técnica al {fp["pct"]} %: completá los atributos importantes')
    fotos = b.get('fotos') or []
    pts += min(len(fotos), FOTOS_RECOMENDADAS) * 2.5
    if len(fotos) < FOTOS_RECOMENDADAS:
        faltan.append(f'Fotos: {len(fotos)} de {FOTOS_RECOMENDADAS} recomendadas')
    if fotos and fotos[0].get('fondo_blanco'):
        pts += 5
    elif fotos:
        faltan.append('La foto principal tiene que tener fondo blanco')
    chicas = [f for f in fotos if f.get('lado') and f['lado'] < FOTO_LADO_MIN]
    if fotos and not chicas:
        pts += 5
    elif chicas:
        faltan.append(f'{len(chicas)} foto(s) de menos de {FOTO_LADO_MIN} px')
    desc = (b.get('descripcion') or '').strip()
    if len(desc) >= DESCRIPCION_MIN:
        pts += 15
    elif desc:
        pts += 7
        faltan.append(f'Descripción corta ({len(desc)} caracteres)')
    else:
        faltan.append('Falta la descripción')
    m = b.get('margen')
    if m is not None and m >= MARGEN_MIN - 1e-9:
        pts += 10
    else:
        faltan.append('El precio no deja el 35 % de margen')
    if b.get('envio_gratis'):
        pts += 3
    if b.get('garantia') and b['garantia'] != 'Sin garantía':
        pts += 2
    else:
        faltan.append('Sin garantía: la mayoría de las compras la miran')
    return {'puntaje': int(min(100, round(pts))), 'faltan': faltan, 'ficha': fp}


# ── Publicar ─────────────────────────────────────────────────────────────────

class NoSePuede(Exception):
    pass


CONDICIONES = {'new': '2230284', 'used': '2230581', 'refurbished': '2230582'}


def es_vendedor_up(client) -> bool:
    """Los vendedores en el modelo User Products publican con family_name, no con title."""
    try:
        me = client.get_me() or {}
        return 'user_product_seller' in (me.get('tags') or [])
    except MLApiError:
        return False


def diagnostico_foto(client, picture_id: str, category_id: str, titulo: str) -> dict:
    """Revisión oficial de ML de la foto principal (fondo blanco, tamaño, logos)."""
    try:
        r = client._post('/moderations/pictures/diagnostic', {
            'picture_id': picture_id,
            'context': {'category_id': category_id, 'title': titulo or '', 'picture_type': 'thumbnail'}}) or {}
    except MLApiError as e:
        return {'ok': None, 'problemas': [], 'error': str(e)[:200]}
    problemas = []
    for d in r.get('diagnostics') or r.get('detections') or []:
        if isinstance(d, dict) and d.get('action') not in (None, 'empty'):
            problemas.append(d.get('wording') or d.get('message') or d.get('type') or str(d)[:120])
    ok = r.get('action') in (None, 'empty') and not problemas
    return {'ok': ok, 'problemas': problemas, 'fondo_blanco': ok or not any('blanco' in p.lower() for p in problemas)}


def armar_payload(b: dict, attrs: list[dict], listing_type: str, tag: str | None, up: bool = False) -> dict:
    por_id = {a['id']: a for a in attrs}
    atributos = []
    for aid, val in (b.get('atributos') or {}).items():
        val = str(val or '').strip()
        if not val or aid not in por_id:
            continue
        a = por_id[aid]
        op = next((v for v in a['valores'] if _norm(v['nombre']) == _norm(val)), None)
        atributos.append({'id': aid, 'value_id': op['id']} if op else {'id': aid, 'value_name': val})
    prod = b.get('producto') or {}
    ya = {x['id'] for x in atributos}
    if prod.get('marca') and 'BRAND' not in ya:
        atributos.append({'id': 'BRAND', 'value_name': prod['marca']})
    if prod.get('modelo') and 'MODEL' not in ya:
        atributos.append({'id': 'MODEL', 'value_name': prod['modelo']})
    pk = b.get('paquete') or {}
    for aid, k, u in (('SELLER_PACKAGE_HEIGHT', 'alto', 'cm'), ('SELLER_PACKAGE_WIDTH', 'ancho', 'cm'),
                      ('SELLER_PACKAGE_LENGTH', 'largo', 'cm'), ('SELLER_PACKAGE_WEIGHT', 'peso', 'g')):
        if pk.get(k) and aid not in ya:
            atributos.append({'id': aid, 'value_name': f'{pk[k]} {u}'})
    sale_terms = []
    g = b.get('garantia') or 'Sin garantía'
    sale_terms.append({'id': 'WARRANTY_TYPE', 'value_name': g})
    if g != 'Sin garantía' and b.get('garantia_tiempo'):
        sale_terms.append({'id': 'WARRANTY_TIME', 'value_name': b['garantia_tiempo']})
    cond = b.get('condicion') or 'new'
    if 'ITEM_CONDITION' not in ya and cond in CONDICIONES:
        atributos.append({'id': 'ITEM_CONDITION', 'value_id': CONDICIONES[cond]})
    payload = {
        'category_id': b['categoria']['id'],
        'price': float(b['precio']),
        'currency_id': 'ARS',
        'available_quantity': int(b.get('stock') or 1),
        'buying_mode': 'buy_it_now',
        'condition': cond,
        'listing_type_id': listing_type,
        'pictures': [{'id': f['id']} for f in b.get('fotos') or [] if f.get('id')],
        'attributes': atributos,
        'sale_terms': sale_terms,
        'shipping': {'mode': 'me2', 'local_pick_up': False, 'free_shipping': bool(b.get('envio_gratis'))},
    }
    # User Products: ML arma el título solo a partir de family_name + atributos;
    # mandar title junto a family_name da error.
    # Un duplicado de "otra variante" manda el family_name de la original para
    # que ML lo agrupe con ella.
    if up:
        payload['family_name'] = (b.get('family_name') or b.get('titulo') or '')[:TITULO_MAX]
    else:
        payload['title'] = (b.get('titulo') or '')[:TITULO_MAX]
    if tag:
        payload['tags'] = [tag]
    return payload


def validar(b: dict, attrs: list[dict], margen_real: float | None) -> list[str]:
    errores = []
    if not (b.get('titulo') or '').strip():
        errores.append('Falta el título.')
    if not (b.get('categoria') or {}).get('id'):
        errores.append('Falta la categoría.')
    if not b.get('fotos'):
        errores.append('Falta al menos una foto.')
    try:
        if float(b.get('precio') or 0) <= 0:
            errores.append('Falta el precio.')
    except (TypeError, ValueError):
        errores.append('El precio no es un número.')
    if '⚠️ completar' in (b.get('descripcion') or ''):
        errores.append('La descripción tiene datos marcados con ⚠️ para completar.')
    fp = porcentaje_ficha(attrs, b.get('atributos') or {})
    if fp['faltan_requeridos']:
        errores.append('Faltan atributos obligatorios: ' + ', '.join(fp['faltan_requeridos'][:6]) + '.')
    if margen_real is None:
        errores.append('No se pudo calcular el margen (falta el costo o ML no devolvió las comisiones).')
    elif margen_real < MARGEN_MIN - 1e-9:
        errores.append(f'Con este precio el margen queda en {cm._pct(margen_real)}: el mínimo es 35 %.')
    return errores


def publicar(client, alias: str, b: dict, attrs: list[dict], listing_type: str, tag: str | None,
             margen_real: float | None, up: bool | None = None) -> dict:
    errores = validar(b, attrs, margen_real)
    if errores:
        raise NoSePuede(' '.join(errores))
    if up is None:
        up = es_vendedor_up(client)
    payload = armar_payload(b, attrs, listing_type, tag, up)
    try:
        creado = client.create_item(payload)
    except MLApiError as e:
        raise NoSePuede(f'Mercado Libre rechazó la publicación: {_motivo_ml(str(e))}')
    iid = (creado or {}).get('id')
    if not iid:
        raise NoSePuede(f'Mercado Libre no devolvió el número de publicación: {str(creado)[:200]}')
    aviso = None
    if (b.get('descripcion') or '').strip():
        try:
            client._post(f'/items/{iid}/description', {'plain_text': b['descripcion'].strip()})
        except MLApiError as e:
            aviso = f'La publicación se creó pero la descripción no se cargó: {_motivo_ml(str(e))}'
    costo = (b.get('producto') or {}).get('costo')
    if costo:
        try:
            from modules import costos
            costos.guardar(iid, float(costo), titulo=creado.get('title') or b.get('titulo'), alias=alias)
        except Exception as e:
            _logger.warning('[crear] costo de %s: %r', iid, e)
    return {'item_id': iid, 'permalink': creado.get('permalink'), 'estado': creado.get('status'), 'aviso': aviso}


def _motivo_ml(texto: str) -> str:
    import json
    _, _, cuerpo = texto.partition(' failed: ')
    try:
        j = json.loads(cuerpo)
        causas = [c.get('message') for c in j.get('cause') or [] if isinstance(c, dict) and c.get('message')]
        return '; '.join(causas[:4]) or j.get('message') or cuerpo[:300]
    except ValueError:
        return (cuerpo or texto)[:300]
