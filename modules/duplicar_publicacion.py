"""
Duplicar una publicación dentro de "Crear Publicaciones".

Copia una publicación propia al borrador del alta guiada (los mismos 9 pasos,
ya completos) para editarla y publicarla como una NUEVA. La original solo se
lee: ninguna función de este módulo escribe en ella.

Qué se copia: título, categoría, ficha técnica, fotos (se reutilizan por id,
sin bajarlas ni volver a subirlas: ML lo permite con el picture_id),
descripción, precio, tipo de publicación, envío, stock y garantía.
Qué no: ventas, preguntas, opiniones ni reputación (la nueva empieza de cero),
ni el código universal de producto (GTIN): una variante o un pack tienen otro.

El motivo del duplicado decide cómo se publica:
  - "tipo" (clásica ↔ premium) en cuentas User Products: ML lo permite como
    otra condición de venta del MISMO producto (POST /user-products/{UP}/items,
    como el Duplicador). Título, fotos y ficha salen del producto.
  - el resto: una publicación nueva con POST /items (la de Crear Publicaciones).
    Para "otra variante" se manda el mismo family_name, así ML la agrupa con la
    original como un color/talle más.
"""
from __future__ import annotations

import json
import logging
import os
import re
import time

from core.ml_client import MLApiError
from modules import crear_publicacion as cp
from modules.precio_variantes import escalon_de

_logger = logging.getLogger(__name__)

MOTIVOS = {
    'variante': 'Otra variante (color, talle, modelo)',
    'tipo': 'Otro tipo de publicación (clásica ↔ premium)',
    'pack': 'Pack o kit (x2, x3…)',
    'similar': 'Producto similar',
    'otro': 'Otro',
}
ATRIBUTOS_VARIANTE = ('COLOR', 'MAIN_COLOR', 'SIZE', 'FLAVOR', 'VOLUME_CAPACITY', 'UNITS_PER_PACK', 'MODEL')
NO_SE_COPIAN = {'GTIN', 'SELLER_SKU', 'ITEM_CONDITION', 'SELLER_PACKAGE_HEIGHT', 'SELLER_PACKAGE_WIDTH',
                'SELLER_PACKAGE_LENGTH', 'SELLER_PACKAGE_WEIGHT'}
MODELO_IA = 'claude-haiku-5-5'
_CACHE_LISTA: dict = {}           # alias -> (momento, filas)
CACHE_SEG = 600


def _norm(s) -> str:
    return re.sub(r'\s+', ' ', cp._norm(str(s or ''))).strip()


# ── Elegir la publicación ────────────────────────────────────────────────────

def listar(client, alias: str, refrescar: bool = False) -> list[dict]:
    """Activas y pausadas de la cuenta, con ventas de 30 días (más vendidas primero)."""
    hit = _CACHE_LISTA.get(alias)
    if hit and not refrescar and time.time() - hit[0] < CACHE_SEG:
        return hit[1]
    ids = []
    for estado in ('active', 'paused'):
        offset = 0
        while True:
            d = client.get_my_listings(limit=50, offset=offset, status=estado) or {}
            ids += [i for i in d.get('results') or [] if i not in ids]
            offset += 50
            if offset >= (d.get('paging') or {}).get('total', 0) or offset >= 1000:
                break
    try:
        from modules.stock_rentabilidad import _compute_item_stats, _get_all_orders_30d
        stats = _compute_item_stats(_get_all_orders_30d(client))
    except Exception as e:
        _logger.warning('[duplicar] ventas 30 días: %r', e)
        stats = {}
    filas = []
    for k in range(0, len(ids), 20):
        for e in client._get('/items', {'ids': ','.join(ids[k:k + 20]), 'attributes':
                             'id,title,price,status,catalog_listing,thumbnail,secure_thumbnail,'
                             'available_quantity,listing_type_id'}) or []:
            b = e.get('body') or {}
            if not b.get('id'):
                continue
            filas.append({'id': b['id'], 'titulo': b.get('title') or '', 'precio': b.get('price'),
                          'estado': b.get('status'), 'catalogo': bool(b.get('catalog_listing')),
                          'stock': b.get('available_quantity'),
                          'premium': b.get('listing_type_id') == 'gold_pro',
                          'foto': (b.get('secure_thumbnail') or b.get('thumbnail') or '').replace('http://', 'https://'),
                          'ventas_30d': int((stats.get(b['id']) or {}).get('units') or 0)})
    filas.sort(key=lambda f: (f['estado'] != 'active', -f['ventas_30d'], f['titulo']))
    _CACHE_LISTA[alias] = (time.time(), filas)
    return filas


def buscar(filas: list[dict], q: str) -> list[dict]:
    q = (q or '').strip()
    if not q:
        return filas
    if re.fullmatch(r'(?i)mla-?\d+', q):
        iid = q.upper().replace('-', '')
        return [f for f in filas if f['id'] == iid]
    palabras = _norm(q).split()
    return [f for f in filas if all(p in _norm(f['titulo']) for p in palabras)]


# ── Copiar ───────────────────────────────────────────────────────────────────

def _num(attr: dict, a_gramos=False):
    vs = attr.get('value_struct') or {}
    n, u = vs.get('number'), (vs.get('unit') or '').lower()
    if n is None:
        m = re.match(r'\s*([\d.,]+)\s*(\w*)', attr.get('value_name') or '')
        if not m:
            return ''
        n, u = float(m.group(1).replace(',', '.')), m.group(2).lower()
    n = float(n)
    if a_gramos and u == 'kg':
        n *= 1000
    if not a_gramos and u == 'mm':
        n /= 10
    if not a_gramos and u == 'm':
        n *= 100
    return round(n) if n >= 1 else n


def _lado(p: dict) -> int | None:
    try:
        return min(int(x) for x in (p.get('max_size') or p.get('size') or '').split('x'))
    except ValueError:
        return None


def copiar(client, alias: str, item_id: str, motivo: str | None = None) -> dict:
    """{'borrador': estado del alta guiada, 'avisos': [...]}. Solo lee la original."""
    item = client.get_item(item_id) or {}
    if not item.get('id'):
        raise cp.NoSePuede(f'No se encontró la publicación {item_id}.')
    yo = client.account.user_id or (client.get_me() or {}).get('id')
    if str(item.get('seller_id')) != str(yo):
        raise cp.NoSePuede(f'{item_id} no es una publicación de esta cuenta.')
    attrs = {a['id']: a for a in item.get('attributes') or [] if a.get('id')}
    avisos = []
    var = item.get('variations') or []
    if var:
        for c in var[0].get('attribute_combinations') or []:
            attrs[c['id']] = c
        avisos.append(f'La original tiene {len(var)} variantes dentro de la misma publicación. '
                      f'Se copia la primera ({", ".join(c.get("value_name") or "" for c in var[0].get("attribute_combinations") or [])}): '
                      'la nueva se publica sin variantes.')
    try:
        desc = (client._get(f'/items/{item_id}/description') or {}).get('plain_text') or ''
    except MLApiError:
        desc = ''
    try:
        cat = client._get(f"/categories/{item['category_id']}") or {}
    except MLApiError:
        cat = {}
    ruta = ' › '.join(p.get('name', '') for p in (cat.get('path_from_root') or [])[-2:])
    terms = {t.get('id'): t.get('value_name') for t in item.get('sale_terms') or []}
    garantia = terms.get('WARRANTY_TYPE') or 'Sin garantía'
    if garantia not in cp.GARANTIAS:
        garantia = 'Garantía de fábrica' if 'fábrica' in garantia.lower() else 'Garantía del vendedor'
    from modules.stock_rentabilidad import _load_costos
    costo = (_load_costos().get(item_id) or {}).get('costo')
    esc = escalon_de(item.get('listing_type_id'), item.get('tags'))
    pk = {'peso': _num(attrs['SELLER_PACKAGE_WEIGHT'], True) if 'SELLER_PACKAGE_WEIGHT' in attrs else '',
          'largo': _num(attrs['SELLER_PACKAGE_LENGTH']) if 'SELLER_PACKAGE_LENGTH' in attrs else '',
          'ancho': _num(attrs['SELLER_PACKAGE_WIDTH']) if 'SELLER_PACKAGE_WIDTH' in attrs else '',
          'alto': _num(attrs['SELLER_PACKAGE_HEIGHT']) if 'SELLER_PACKAGE_HEIGHT' in attrs else ''}
    fotos = [{'id': p['id'], 'url': p.get('secure_url') or p.get('url'), 'mini': p.get('secure_url') or p.get('url'),
              'lado': _lado(p), 'reutilizada': True} for p in item.get('pictures') or [] if p.get('id')]
    atributos = {aid: a.get('value_name') for aid, a in attrs.items()
                 if aid not in NO_SE_COPIAN and a.get('value_name')}
    if 'GTIN' in attrs and motivo != 'tipo':     # en otro tipo es el mismo producto: lo pone ML
        avisos.append('El código universal (GTIN/EAN) no se copia: una variante o un pack tienen otro. '
                      'Si es el mismo producto, cargalo en la ficha.')
    if item.get('catalog_listing'):
        avisos.append('La original es de catálogo: compite en una ficha de producto de ML. La copia se publica con '
                      'página propia (no entra a esa ficha ni hereda su posición). Las fotos de catálogo son de ML: '
                      'si ML no las acepta en la copia, subí las tuyas.')
    titulo = item.get('title') or ''
    b = {
        'paso': 1,
        'producto': {'nombre': item.get('family_name') or titulo, 'marca': atributos.get('BRAND', ''),
                     'modelo': atributos.get('MODEL', ''), 'costo': costo or ''},
        'condicion': item.get('condition') or 'new',
        'categoria': {'id': item.get('category_id'), 'nombre': cat.get('name') or item.get('category_id'),
                      'dominio': ruta},
        'catalogo': None, 'ia': None, 'titulo': titulo[:cp.TITULO_MAX], 'titulo_de_ia': False,
        'atributos': atributos, 'fotos': fotos, 'descripcion': desc,
        'modalidad': str(esc if esc is not None else 0), 'precio': item.get('price') or '', 'promo': 0,
        'paquete': pk, 'envio_gratis': bool((item.get('shipping') or {}).get('free_shipping')),
        'stock': item.get('available_quantity') or 1,
        'garantia': garantia, 'garantia_tiempo': terms.get('WARRANTY_TIME') or '90 días',
        'margen': None,
        'duplicado': {'motivo': None, 'unidades': 1, 'costo_unitario': costo or ''},
        'origen': {
            'item_id': item['id'], 'titulo': titulo, 'precio': item.get('price'),
            'modalidad': str(esc if esc is not None else 0), 'fotos': [f['id'] for f in fotos],
            'atributos': dict(atributos), 'variante': {k: atributos[k] for k in ATRIBUTOS_VARIANTE if atributos.get(k)},
            'categoria': item.get('category_id'), 'descripcion': desc, 'envio_gratis': bool((item.get('shipping') or {}).get('free_shipping')),
            'stock': item.get('available_quantity'), 'garantia': garantia,
            'garantia_tiempo': terms.get('WARRANTY_TIME') or '90 días',
            'catalogo': bool(item.get('catalog_listing')), 'user_product_id': item.get('user_product_id'),
            'family_name': item.get('family_name'), 'permalink': item.get('permalink'),
            'estado': item.get('status'), 'variaciones': len(var),
        },
    }
    if not costo:
        avisos.append('La original no tiene costo cargado: ponelo en el paso 1 para asegurar el 35 % de margen.')
    return {'borrador': b, 'avisos': avisos}


# ── Qué cambió y si quedó demasiado parecida ─────────────────────────────────

def diferencias(b: dict) -> dict:
    """{campo: True} de lo que es distinto a la original."""
    o = b.get('origen') or {}
    if not o:
        return {}
    a, ao = b.get('atributos') or {}, o.get('atributos') or {}
    return {
        'titulo': _norm(b.get('titulo')) != _norm(o.get('titulo')),
        'categoria': (b.get('categoria') or {}).get('id') != o.get('categoria'),
        'atributos': sorted(k for k in set(a) | set(ao) if _norm(a.get(k)) != _norm(ao.get(k))),
        'fotos': [f.get('id') for f in b.get('fotos') or []] != (o.get('fotos') or []),
        'descripcion': _norm(b.get('descripcion')) != _norm(o.get('descripcion')),
        'modalidad': str(b.get('modalidad')) != str(o.get('modalidad')),
        'precio': _precio(b.get('precio')) != _precio(o.get('precio')),
        'envio_gratis': bool(b.get('envio_gratis')) != bool(o.get('envio_gratis')),
        'stock': str(b.get('stock')) != str(o.get('stock')),
        'garantia': (b.get('garantia'), b.get('garantia_tiempo')) != (o.get('garantia'), o.get('garantia_tiempo')),
    }


def _precio(v):
    try:
        return round(float(v or 0), 2)
    except (TypeError, ValueError):
        return 0


def parecido(b: dict) -> dict | None:
    """Aviso si la copia queda casi igual a la original (ML puede pausar o
    penalizar publicaciones idénticas). None si no es un duplicado."""
    o = b.get('origen')
    if not o:
        return None
    d = diferencias(b)
    motivo = (b.get('duplicado') or {}).get('motivo')
    variante = {k: (b.get('atributos') or {}).get(k) for k in ATRIBUTOS_VARIANTE}
    misma_variante = all(_norm(variante.get(k)) == _norm((o.get('variante') or {}).get(k)) for k in ATRIBUTOS_VARIANTE)
    misma_principal = bool(b.get('fotos')) and (o.get('fotos') or [None])[0] == (b.get('fotos') or [{}])[0].get('id')
    iguales = []
    if not d['titulo']:
        iguales.append('el título')
    if not d['fotos']:
        iguales.append('las fotos')
    if not d['precio']:
        iguales.append('el precio')
    if misma_variante:
        iguales.append('la variante')
    identica = not d['titulo'] and not d['fotos'] and not d['precio'] and misma_variante
    if motivo == 'tipo':
        cambiar = [] if d['modalidad'] else ['el tipo de publicación (clásica ↔ premium)']
    elif motivo == 'variante':
        cambiar = (['el atributo de la variante (color, talle o modelo) en la ficha'] if misma_variante else []) + \
                  (['la foto principal (que muestre la variante nueva)'] if misma_principal else [])
    elif motivo == 'pack':
        unidades = int((b.get('duplicado') or {}).get('unidades') or 1)
        cambiar = (['las unidades del pack (2 o más)'] if unidades < 2 else []) + \
                  (['el título (que diga el pack, ej.: "x2")'] if not d['titulo'] else []) + \
                  (['el precio'] if not d['precio'] else [])
    else:
        cambiar = [x for x, igual in (('el título', not d['titulo']), ('la foto principal', misma_principal)) if igual]
    if motivo == 'tipo' and d['modalidad']:
        identica = False                 # mismo producto, otra condición de venta: ML lo permite
    if identica and not cambiar:
        cambiar = ['el título, las fotos o el precio']
    if not (identica or cambiar):
        return {'identica': False, 'iguales': iguales, 'cambiar': [], 'texto': ''}
    texto = ('⚠️ Mercado Libre puede pausar o penalizar publicaciones idénticas. Cambiá al menos '
             + _lista(cambiar) + '.')
    return {'identica': identica, 'iguales': iguales, 'cambiar': cambiar, 'texto': texto}


def _lista(xs: list[str]) -> str:
    return xs[0] if len(xs) == 1 else ', '.join(xs[:-1]) + ' y ' + xs[-1]


def misma_up(b: dict, vendedor_up: bool) -> bool:
    """Clásica ↔ premium en cuentas User Products: otra condición de venta del mismo producto."""
    return bool(vendedor_up and (b.get('duplicado') or {}).get('motivo') == 'tipo'
                and (b.get('origen') or {}).get('user_product_id') and not (b.get('origen') or {}).get('catalogo'))


def validar_duplicado(b: dict, vendedor_up: bool) -> list[str]:
    """Lo que impide publicar la copia (además de lo de cualquier alta)."""
    o, dup = b.get('origen') or {}, b.get('duplicado') or {}
    if not o:
        return []
    errores = []
    if dup.get('motivo') not in MOTIVOS:
        errores.append('Elegí el motivo del duplicado.')
    if dup.get('motivo') == 'tipo' and str(b.get('modalidad')) == str(o.get('modalidad')):
        errores.append('Para duplicar en otro tipo de publicación, elegí uno distinto al de la original en el paso 7.')
    if '⚠️ completar' in (b.get('descripcion') or ''):
        errores.append('La descripción tiene datos marcados con ⚠️ para completar.')
    if misma_up(b, vendedor_up) and (b.get('categoria') or {}).get('id') != o.get('categoria'):
        errores.append('En otro tipo de publicación del mismo producto la categoría no se puede cambiar.')
    return errores


# ── Publicar como otra condición de venta del mismo producto ────────────────

def publicar_condicion(client, alias: str, b: dict, listing_type: str, tag: str | None,
                       margen_real: float | None) -> dict:
    """POST /user-products/{UP}/items: el mismo producto (título, fotos y ficha
    del UP) con otro tipo de publicación. La original no se toca."""
    from modules import duplicador as dup
    o = b['origen']
    errores = validar_duplicado(b, True)
    if margen_real is None:
        errores.append('No se pudo calcular el margen (falta el costo o ML no devolvió las comisiones).')
    elif margen_real < cp.MARGEN_MIN - 1e-9:
        errores.append(f'Con este precio el margen queda en {round(margen_real * 100, 1)} %: el mínimo es 35 %.')
    if errores:
        raise cp.NoSePuede(' '.join(errores))
    existentes = dup.items_del_up(client, dup.seller_id(client), o['user_product_id'])
    ocupada = dup.condicion_ocupada(existentes, int(b['modalidad']))
    if ocupada:
        raise cp.NoSePuede(f'Ese producto ya tiene una publicación con ese tipo: {ocupada["id"]} '
                           f'({ocupada.get("status")}). ML no permite dos iguales del mismo producto.')
    if len(existentes) >= dup.MAX_ITEMS_POR_UP:
        raise cp.NoSePuede(f'Ese producto ya tiene {len(existentes)} publicaciones; ML permite hasta {dup.MAX_ITEMS_POR_UP}.')
    payload = {'price': float(b['precio']), 'category_id': o['categoria'], 'currency_id': 'ARS',
               'buying_mode': 'buy_it_now', 'listing_type_id': listing_type,
               'available_quantity': int(b.get('stock') or 1)}
    if tag:
        payload['tags'] = [tag]
    st = [{'id': 'WARRANTY_TYPE', 'value_name': b.get('garantia') or 'Sin garantía'}]
    if (b.get('garantia') or 'Sin garantía') != 'Sin garantía' and b.get('garantia_tiempo'):
        st.append({'id': 'WARRANTY_TIME', 'value_name': b['garantia_tiempo']})
    payload['sale_terms'] = st
    try:
        creado = client._post(f'/user-products/{o["user_product_id"]}/items', payload)
    except MLApiError as e:
        raise cp.NoSePuede(f'Mercado Libre rechazó la publicación: {cp._motivo_ml(str(e))}')
    iid = (creado or {}).get('id')
    if not iid:
        raise cp.NoSePuede(f'Mercado Libre no devolvió el número de publicación: {str(creado)[:200]}')
    aviso = None
    if (b.get('descripcion') or '').strip():
        try:
            client._post(f'/items/{iid}/description', {'plain_text': b['descripcion'].strip()})
        except MLApiError as e:
            aviso = f'La publicación se creó pero la descripción no se cargó: {cp._motivo_ml(str(e))}'
    costo = (b.get('producto') or {}).get('costo')
    if costo:
        try:
            from modules import costos
            costos.guardar(iid, float(costo), titulo=o.get('titulo'), alias=alias)
        except Exception as e:
            _logger.warning('[duplicar] costo de %s: %r', iid, e)
    return {'item_id': iid, 'permalink': creado.get('permalink'), 'estado': creado.get('status'), 'aviso': aviso}


# ── IA: título y descripción según el motivo ─────────────────────────────────

_ESQUEMA = {
    'type': 'object',
    'properties': {
        'titulos': {'type': 'array', 'items': {
            'type': 'object', 'properties': {'titulo': {'type': 'string'}, 'por_que': {'type': 'string'}},
            'required': ['titulo', 'por_que'], 'additionalProperties': False}},
        'descripcion': {'type': 'string'},
        'cambios': {'type': 'array', 'items': {'type': 'string'}},
    },
    'required': ['titulos', 'descripcion', 'cambios'],
    'additionalProperties': False,
}

_SISTEMA = """Adaptás una publicación de Mercado Libre Argentina que se va a duplicar.
Recibís la original y el motivo del duplicado. Devolvés:
- titulos: 3 opciones de título NUEVO, de hasta 60 caracteres, con las palabras que busca la gente
  (producto + marca/modelo + atributo clave). Tienen que ser claramente distintos del título original
  y reflejar el motivo: la variante nueva, el pack ("x2", "Pack 3 unidades"), el producto similar.
  Sin signos de exclamación, sin MAYÚSCULAS sostenidas, sin palabras como "oferta" o "envío gratis".
- descripcion: la descripción reescrita para la publicación nueva, solo texto plano, sin links,
  sin teléfonos ni mails. Usá SOLO datos que estén en la original o en los cambios indicados;
  si falta un dato necesario escribí [⚠️ completar: qué falta].
- cambios: hasta 4 sugerencias cortas de qué más cambiar para que ML no la vea igual a la original
  (por ejemplo foto principal, atributo de color, unidades por pack)."""


def adaptar_ia(b: dict, on_tokens=None) -> dict:
    if not os.environ.get('ANTHROPIC_API_KEY'):
        raise cp.NoSePuede('Falta configurar la clave de la IA (ANTHROPIC_API_KEY).')
    o, dup = b.get('origen') or {}, b.get('duplicado') or {}
    motivo = dup.get('motivo')
    if motivo not in MOTIVOS:
        raise cp.NoSePuede('Elegí primero el motivo del duplicado.')
    cambios_ficha = {k: v for k, v in (b.get('atributos') or {}).items()
                     if _norm(v) != _norm((o.get('atributos') or {}).get(k))}
    usuario = json.dumps({
        'motivo': MOTIVOS[motivo],
        'unidades_por_pack': dup.get('unidades') if motivo == 'pack' else None,
        'titulo_original': o.get('titulo'),
        'categoria': (b.get('categoria') or {}).get('nombre'),
        'ficha_original': dict(list((o.get('atributos') or {}).items())[:50]),
        'cambios_en_la_ficha': cambios_ficha,
        'descripcion_original': (o.get('descripcion') or '')[:4000],
        'nota_del_vendedor': (dup.get('nota') or '')[:500],
    }, ensure_ascii=False)
    import anthropic
    resp = anthropic.Anthropic().messages.create(
        model=MODELO_IA, max_tokens=3000, system=_SISTEMA, messages=[{'role': 'user', 'content': usuario}],
        output_config={'effort': 'low', 'format': {'type': 'json_schema', 'schema': _ESQUEMA}})
    if on_tokens:
        try:
            on_tokens(MODELO_IA, resp.usage.input_tokens, resp.usage.output_tokens)
        except Exception:
            pass
    if resp.stop_reason in ('refusal', 'max_tokens'):
        raise cp.NoSePuede('La IA no pudo armar la propuesta. Probá de nuevo.')
    d = json.loads(next((x.text for x in resp.content if x.type == 'text'), '{}'))
    return limpiar_ia(d, o.get('titulo'))


def limpiar_ia(d: dict, titulo_original: str) -> dict:
    vistos, titulos = {_norm(titulo_original)}, []
    for t in d.get('titulos') or []:
        x = re.sub(r'\s+', ' ', (t.get('titulo') or '')).strip()
        if x and _norm(x) not in vistos:
            vistos.add(_norm(x))
            titulos.append({'titulo': x, 'estrategia': t.get('por_que') or ''})
    return {'titulos': titulos, 'descripcion': (d.get('descripcion') or '').strip(),
            'cambios': [c for c in d.get('cambios') or [] if c][:4]}
