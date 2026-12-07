"""
Cambios y Monitoreo: qué conviene cambiar en cada publicación y, después de
cambiarlo, si funcionó.

Todas las sugerencias salen de reglas con datos de ML y del libro de
Contabilidad: no se usa IA (no se paga nada por analizar).

Regla que manda: ninguna sugerencia de precio deja el margen por debajo de
MARGEN_MIN. El margen es el real del sistema:
    (precio − comisión y cuotas − cargo fijo − envío − impuestos − costo) ÷ precio
  - comisión + cuotas: /sites/MLA/listing_prices al precio de la publicación
  - cargo fijo: tramos de precio_motor.Cargos (verificados contra ML)
  - envío: lo que ML cobra por esta publicación (shipping_options/free);
    por debajo del umbral lo paga el comprador
  - impuestos: precio_motor.tasa_impuestos() (la misma de todo el sistema)
  - costo: costos.vigentes() (Contabilidad)

De dónde sale cada sugerencia:
  - Precio: competidores de la misma ficha de catálogo (/products/{id}/items)
    y price_to_win si la publicación compite en catálogo.
  - Título: búsquedas reales de compradores (autosuggest de ML) que faltan
    en el título, y palabras de relleno.
  - Descripción: largo y temas que los compradores preguntan seguido y la
    descripción no cubre; se propone sumar las respuestas que ya diste.
  - Fotos: cantidad y resolución (ML no informa si el fondo es blanco).
  - Ficha técnica: atributos importantes de la categoría sin completar.
  - Envío: Full si la publicación vende seguido; envío gratis si no lo ofrece.

Monitoreo compara, para cada cambio aplicado, los N días anteriores con los N
posteriores (N iguales, sin contar el día del cambio).
"""
from __future__ import annotations

import hashlib
import logging
import math
import re
import statistics
import threading
import time
import unicodedata
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone

from core.db_storage import db_load, db_save
from core.ml_client import MLApiError
from modules import inicio_dashboard as ini
from modules import precio_motor as pm

_logger = logging.getLogger(__name__)

MARGEN_MIN = 0.35
VIGENCIA_SUGERENCIAS = 24 * 3600
VIGENCIA_MONITOREO = 6 * 3600
DIAS_PRONTO = 7            # antes de esto, "Todavía es pronto"
VENTANA_MAX = 30           # días que se comparan como mucho a cada lado
UMBRAL_RESULTADO = 0.10    # ±10 % para decir que mejoró o empeoró
PEDIDOS_MIN_MEDIR = 3
DIAS_POSPONER = 7

TITULO_MAX = 60
FOTOS_MIN = 6
FOTO_LADO_MIN = 800
DESCRIPCION_MIN = 300
VENTAS_PARA_FULL = 10      # unidades en 30 días

TIPOS = ('precio', 'titulo', 'descripcion', 'fotos', 'atributos', 'envio')
NOMBRE_TIPO = {'precio': 'Precio', 'titulo': 'Título y palabras clave', 'descripcion': 'Descripción',
               'fotos': 'Fotos', 'atributos': 'Ficha técnica', 'envio': 'Envío y logística'}
PRIORIDADES = ('alta', 'media', 'baja')
APLICABLES = ('precio', 'titulo', 'descripcion')   # los demás no se pueden cambiar por API sin datos tuyos

RELLENO = ('oferta', 'ofertas', 'promo', 'promocion', 'liquidacion', 'envio gratis', 'gratis', 'imperdible',
           'mejor precio', 'el mejor', 'la mejor', 'calidad', 'excelente', 'super', 'increible', 'barato',
           'original', 'nuevo', 'nueva', 'garantia', 'cuotas', 'sin interes', 'hot sale', 'cyber', 'stock')
STOP = {'de', 'la', 'el', 'para', 'con', 'en', 'y', 'a', 'los', 'las', 'del', 'por', 'un', 'una', 'x', 'al'}

TEMAS = {
    'Medidas': ('medida', 'medidas', 'tamano', 'mide', 'largo', 'ancho', 'alto', 'dimension', 'cm '),
    'Talle': ('talle', 'talles', 'talla'),
    'Material': ('material', 'tela', 'acero', 'plastico', 'madera', 'algodon', 'silicona'),
    'Garantía': ('garantia',),
    'Compatibilidad': ('compatible', 'sirve para', 'funciona con', 'anda con'),
    'Batería y carga': ('bateria', 'pila', 'pilas', 'carga', 'cargador', 'autonomia', 'recargable'),
    'Voltaje y potencia': ('voltaje', '220', '110', 'watts', 'potencia', 'enchufe'),
    'Colores': ('color', 'colores'),
    'Factura': ('factura',),
    'Qué incluye': ('incluye', 'trae', 'viene con', 'contenido', 'accesorios'),
}

_ATRIBUTOS_ITEM = ('id,title,price,status,catalog_listing,catalog_product_id,secure_thumbnail,thumbnail,'
                   'permalink,listing_type_id,shipping,category_id,pictures,attributes,tags,family_id,'
                   'sold_quantity,available_quantity,seller_id')

_locks: dict = defaultdict(threading.Lock)
_progreso: dict = {}       # alias -> {'hecho', 'total', 'error'}
_memoria: dict = {}        # ruta -> (ts, valor)


# ── Utilidades ───────────────────────────────────────────────────────────────

def _norm(s: str) -> str:
    s = unicodedata.normalize('NFKD', (s or '').lower())
    s = ''.join(c for c in s if not unicodedata.combining(c))
    return re.sub(r'[^a-z0-9ñ ]+', ' ', s).strip()


def _palabras(s: str) -> list[str]:
    return [p for p in _norm(s).split() if p]


def _plata(v) -> str:
    return '$' + f'{float(v):,.0f}'.replace(',', '.')


def _pct(v) -> str:
    return f'{v * 100:.0f} %'.replace('.', ',')


def _safe(alias: str) -> str:
    return (alias or '').replace(' ', '_').replace('/', '-')


def _ruta_sugerencias(alias):
    return f'data/cambios_sugerencias_{_safe(alias)}.json'


def _ruta_registro(alias):
    return f'data/cambios_registro_{_safe(alias)}.json'


def _ruta_metricas(alias):
    return f'data/cambios_metricas_{_safe(alias)}.json'


def ahora_ar() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=3)


def id_sugerencia(item_id: str, tipo: str, sugerido) -> str:
    return hashlib.sha1(f'{item_id}|{tipo}|{sugerido}'.encode()).hexdigest()[:12]


# ── Margen ───────────────────────────────────────────────────────────────────

@dataclass
class Tarifa:
    """Lo que ML se queda en una publicación, para calcular el margen a otro precio."""
    comision: float                     # fracción: comisión + cuotas
    envio: float | None                 # lo que ML cobra por envío cuando lo paga el vendedor
    impuestos: float
    cargos: pm.Cargos = field(default_factory=pm.Cargos)
    envio_estimado: bool = False        # True si `envio` es el default y no el real de ML

    def fijo(self, precio: float) -> float:
        return pm.cargo_fijo(precio, replace(self.cargos, envio=0.0, envio_bajo_umbral=False))

    def envio_en(self, precio: float) -> float:
        if precio >= self.cargos.umbral_envio or self.cargos.envio_bajo_umbral:
            return self.envio if self.envio is not None else self.cargos.envio
        return 0.0


def ganancia(precio: float, costo: float, t: Tarifa) -> float:
    return precio * (1 - t.comision - t.impuestos) - t.fijo(precio) - t.envio_en(precio) - costo


def margen(precio: float, costo: float | None, t: Tarifa) -> float | None:
    if costo is None or not precio or precio <= 0:
        return None
    return ganancia(precio, costo, t) / precio


def precio_minimo(costo: float | None, t: Tarifa, m: float = MARGEN_MIN) -> float | None:
    """El precio más bajo (terminado en 999 si la cuenta redondea) con margen ≥ m.
    None si no hay costo o si ningún precio llega (comisión + impuestos + m ≥ 100 %)."""
    if costo is None:
        return None
    d = 1 - t.comision - t.impuestos - m
    if d <= 0:
        return None
    p = costo / d
    for _ in range(30):
        p = (costo + t.fijo(p) + t.envio_en(p)) / d
    p = math.ceil(p)
    for _ in range(200):
        r = pm.redondear_arriba(p, t.cargos)
        if margen(r, costo, t) >= m - 1e-9:
            return float(r)
        p = r + 1
    return None


def _baja(precio, t):
    return float(pm.redondear_abajo(precio, t.cargos))


# ── Sugerencias (reglas puras, sin ML) ───────────────────────────────────────

def _sug(item_id, tipo, prioridad, actual, sugerido, porque, impacto='', aplicable=None, **extra):
    return {'id': id_sugerencia(item_id, tipo, sugerido), 'item_id': item_id, 'tipo': tipo,
            'nombre_tipo': NOMBRE_TIPO[tipo], 'prioridad': prioridad, 'actual': actual,
            'sugerido': sugerido, 'porque': porque, 'impacto': impacto,
            'aplicable': (tipo in APLICABLES) if aplicable is None else aplicable, **extra}


def palancas(comp: dict | None, item: dict) -> list[str]:
    """Lo que se puede mejorar sin tocar el precio."""
    out = []
    sh = item.get('shipping') or {}
    boosts = {b.get('id'): b.get('status') for b in ((comp or {}).get('boosts') or []) if isinstance(b, dict)}
    if not sh.get('free_shipping') or boosts.get('free_shipping') == 'opportunity':
        out.append('ofrecer envío gratis')
    if sh.get('logistic_type') != 'fulfillment' or boosts.get('fulfillment') == 'opportunity':
        out.append('pasar a Full')
    if item.get('listing_type_id') != 'gold_pro' or boosts.get('installments_free') == 'opportunity':
        out.append('ofrecer cuotas sin interés')
    out.append('mejorar fotos y ficha técnica')
    return out


def sugerir_precio(item: dict, costo: float | None, t: Tarifa | None, comp: dict | None) -> list[dict]:
    """comp: {'precios': [precios de otros vendedores en la ficha], 'catalogo': bool,
    'ganando': bool|None, 'precio_para_ganar': float|None, 'boosts': [...]}"""
    iid, precio = item['id'], float(item.get('price') or 0)
    if not precio:
        return []
    if costo is None:
        return [_sug(iid, 'precio', 'alta', _plata(precio), 'Cargar el costo del producto',
                     'Sin el costo no se puede calcular el margen ni sugerir un precio que deje el 35 %.',
                     aplicable=False, enlace='/costos/wizard')]
    if t is None:
        return []
    comp = comp or {}
    pmin = precio_minimo(costo, t)
    m_act = margen(precio, costo, t)
    otros = sorted(p for p in (comp.get('precios') or []) if p)
    ptw = comp.get('precio_para_ganar')
    n = len(otros)

    def con_margen(nuevo):
        mn = margen(nuevo, costo, t)
        return {'margen_actual': m_act, 'margen_nuevo': mn, 'precio_minimo': pmin,
                'margen_texto': f'margen pasa de {_pct(m_act)} a {_pct(mn)}',
                'valor_actual': precio, 'valor_sugerido': nuevo}

    def no_competir(rival):
        return _sug(iid, 'precio', 'media', _plata(precio),
                    'No bajar: ' + ', '.join(palancas(comp, item)),
                    f'Hay quien vende a {_plata(rival)}, debajo de tu precio mínimo de {_plata(pmin)} '
                    f'(35 % de margen). No conviene competir por precio aquí.',
                    'Mejorar la oferta sin perder margen', aplicable=False, precio_minimo=pmin)

    if pmin is None:
        return [_sug(iid, 'precio', 'alta', _plata(precio), 'Revisar costo y modalidad',
                     'Con esta comisión e impuestos ningún precio llega al 35 % de margen.', aplicable=False)]

    if m_act < MARGEN_MIN - 1e-9:
        s = _sug(iid, 'precio', 'alta', _plata(precio), _plata(pmin),
                 f'El margen hoy es {_pct(m_act)}, debajo del 35 %. Este es el precio más bajo que lo cumple.'
                 + (f' Hay competidores desde {_plata(otros[0])}: no conviene competir por precio aquí.'
                    if otros and otros[0] < pmin else ''),
                 f'+{_plata(ganancia(pmin, costo, t) - ganancia(precio, costo, t))} de ganancia por venta',
                 **con_margen(pmin))
        return [s]

    if comp.get('catalogo') and comp.get('ganando') is False and ptw:
        if ptw >= pmin:
            nuevo = max(pmin, _baja(ptw, t)) if _baja(ptw, t) >= pmin else float(ptw)
            if nuevo < precio:
                return [_sug(iid, 'precio', 'alta', _plata(precio), _plata(nuevo),
                             f'Estás perdiendo la ficha de catálogo; ML pide {_plata(ptw)} para ganarla '
                             f'y con ese precio seguís arriba del 35 %.',
                             'Ganar la ficha: el que gana se lleva la mayoría de las ventas', **con_margen(nuevo))]
        else:
            return [no_competir(ptw)]

    if otros:
        lo, hi = otros[0], otros[-1]
        rango = f'entre {_plata(lo)} y {_plata(hi)}' if n > 1 else f'en {_plata(lo)}'
        if precio < lo * 0.97:
            nuevo = _baja(min(lo * 0.99, precio * 1.10), t)
            if nuevo >= precio * 1.03:
                sube = nuevo / precio - 1
                return [_sug(iid, 'precio', 'media', _plata(precio), _plata(nuevo),
                             f'{"Tus " + str(n) + " competidores están" if n > 1 else "Tu competidor está"} {rango}; '
                             f'podés subir {_pct(sube)} y seguir siendo el más barato.',
                             f'+{_plata(ganancia(nuevo, costo, t) - ganancia(precio, costo, t))} de ganancia por venta',
                             **con_margen(nuevo))]
        elif precio > hi * 1.05:
            medio = statistics.median(otros)
            if medio < pmin:
                return [no_competir(lo)]
            nuevo = max(pmin, _baja(medio, t))
            if nuevo <= precio * 0.97:
                return [_sug(iid, 'precio', 'media', _plata(precio), _plata(nuevo),
                             f'Sos el más caro de la ficha: {"tus " + str(n) + " competidores están" if n > 1 else "tu competidor está"} '
                             f'{rango}. Bajando al precio del medio seguís arriba del 35 %.',
                             'Más ventas por precio competitivo', **con_margen(nuevo))]
    return []


def sugerir_titulo(item: dict, busquedas: list[str], marcas_ajenas: set[str] = frozenset()) -> list[dict]:
    """busquedas: lo que escriben los compradores, de más a menos popular."""
    titulo = item.get('title') or ''
    if item.get('catalog_listing') or not titulo:
        return []
    limpio, relleno = quitar_relleno(titulo)
    tiene = set(_palabras(limpio))
    faltan, frases = [], []
    for b in busquedas:
        nuevas = [p for p in _palabras(b) if p not in tiene and p not in STOP and len(p) > 2
                  and not p.isdigit() and p not in marcas_ajenas and p not in faltan]
        if nuevas and len(faltan) < 3:
            frases.append(b)
            faltan.extend(nuevas[:3 - len(faltan)])
    nuevo = limpio
    agregadas = []
    palabras_tit = [w for w in limpio.split() if w[:1].isalpha()]
    mayus = palabras_tit and sum(w[0].isupper() for w in palabras_tit) > len(palabras_tit) / 2
    for p in faltan:
        if len(nuevo) + 1 + len(p) <= TITULO_MAX:
            nuevo = f'{nuevo} {p.capitalize() if mayus else p}'
            agregadas.append(p)
    if nuevo.strip() == titulo.strip() or (not agregadas and not relleno):
        return []
    partes = []
    if agregadas:
        partes.append('Los compradores buscan ' + ', '.join(f'«{f}»' for f in frases[:3])
                      + ' y a tu título le falta ' + ', '.join(f'«{p}»' for p in agregadas) + '.')
    if relleno:
        partes.append(', '.join(f'«{r}»' for r in relleno) + ' es relleno: no lo busca nadie y ML lo penaliza.')
    prioridad = 'alta' if agregadas and busquedas and frases and frases[0] == busquedas[0] else 'media'
    return [_sug(item['id'], 'titulo', prioridad, titulo, nuevo, ' '.join(partes),
                 'Aparecer en más búsquedas' if agregadas else 'Título más limpio',
                 valor_actual=titulo, valor_sugerido=nuevo)]


def quitar_relleno(titulo: str) -> tuple[str, list[str]]:
    """(título sin palabras de relleno, relleno encontrado). Respeta las palabras
    originales (tildes, mayúsculas): solo saca las que sobran."""
    orig = titulo.split()
    norm = [_norm(w) for w in orig]
    quitar, hallado = set(), []
    for r in sorted(RELLENO, key=lambda x: -len(x.split())):
        rs = r.split()
        for i in range(len(norm) - len(rs) + 1):
            if norm[i:i + len(rs)] == rs and not quitar & set(range(i, i + len(rs))):
                quitar |= set(range(i, i + len(rs)))
                if r not in hallado:
                    hallado.append(r)
    limpio = ' '.join(w for i, w in enumerate(orig) if i not in quitar)
    return re.sub(r'\s{2,}', ' ', limpio).strip(' -,.'), hallado


def temas_de(texto: str) -> set[str]:
    t = ' ' + _norm(texto) + ' '
    return {tema for tema, claves in TEMAS.items() if any(f' {_norm(k)} ' in t for k in claves)}


def sugerir_descripcion(item: dict, descripcion: str | None, preguntas: list[dict]) -> list[dict]:
    """preguntas: [{'texto', 'respuesta', 'fecha'}] respondidas de esta publicación."""
    if descripcion is None:
        return []
    cubre = temas_de(descripcion)
    por_tema = defaultdict(list)
    for q in preguntas:
        if q.get('respuesta'):
            for tema in temas_de(q.get('texto') or ''):
                por_tema[tema].append(q)
    faltan = sorted(((tema, qs) for tema, qs in por_tema.items() if len(qs) >= 2 and tema not in cubre),
                    key=lambda x: -len(x[1]))
    corta = len(descripcion.strip()) < DESCRIPCION_MIN
    if not faltan and not corta:
        return []
    iid = item['id']
    if faltan:
        bloque = ['', 'PREGUNTAS FRECUENTES']
        for tema, qs in faltan[:5]:
            q = max(qs, key=lambda x: x.get('fecha') or '')
            bloque += ['', f'- {q["texto"].strip()}', q['respuesta'].strip()]
        nuevo = (descripcion.rstrip() + '\n' + '\n'.join(bloque)).strip()
        detalle = ', '.join(f'{tema} ({len(qs)} preguntas)' for tema, qs in faltan[:5])
        porque = (f'Te preguntan seguido por {detalle} y la descripción no lo responde. '
                  'Se suman tus propias respuestas al final.')
        if corta:
            porque = f'La descripción es corta ({len(descripcion.strip())} caracteres). ' + porque
        return [_sug(iid, 'descripcion', 'alta' if len(faltan[0][1]) >= 3 or corta else 'media',
                     _resumen_texto(descripcion), _resumen_texto(nuevo), porque,
                     'Menos preguntas y más compras sin consultar',
                     valor_actual=descripcion, valor_sugerido=nuevo)]
    return [_sug(iid, 'descripcion', 'alta' if not descripcion.strip() else 'media',
                 _resumen_texto(descripcion) or 'Sin descripción',
                 'Completar: qué incluye, medidas, material, garantía y modo de uso',
                 f'La descripción tiene {len(descripcion.strip())} caracteres; las que venden bien explican '
                 'el producto completo y responden las dudas antes de que pregunten.',
                 'Menos preguntas y más compras sin consultar', aplicable=False)]


def _resumen_texto(t: str, n: int = 140) -> str:
    t = re.sub(r'\s+', ' ', t or '').strip()
    return t if len(t) <= n else t[:n].rsplit(' ', 1)[0] + '…'


def sugerir_fotos(item: dict) -> list[dict]:
    fotos = item.get('pictures') or []
    n = len(fotos)
    chicas = 0
    for f in fotos:
        try:
            lado = max(int(x) for x in (f.get('max_size') or f.get('size') or '0x0').split('x'))
        except ValueError:
            continue
        if lado and lado < FOTO_LADO_MIN:
            chicas += 1
    partes, prioridad = [], 'baja'
    if n < FOTOS_MIN:
        partes.append(f'Tiene {n} foto{"s" if n != 1 else ""}; ML recomienda al menos {FOTOS_MIN}.')
        prioridad = 'alta' if n < 3 else 'media'
    if chicas:
        partes.append(f'{chicas} foto{"s" if chicas > 1 else ""} de menos de {FOTO_LADO_MIN} px: '
                      'se ven borrosas y no permiten zoom.')
        prioridad = 'media' if prioridad == 'baja' else prioridad
    if not partes:
        return []
    sugerido = []
    if n < FOTOS_MIN:
        sugerido.append(f'Subir {FOTOS_MIN - n} foto{"s" if FOTOS_MIN - n > 1 else ""} más')
    if chicas:
        sugerido.append('reemplazar las de baja resolución (mín. 1200 px)')
    return [_sug(item['id'], 'fotos', prioridad, f'{n} fotos', ', '.join(sugerido).capitalize(),
                 ' '.join(partes) + ' La primera tiene que ser con fondo blanco.',
                 'Más clics desde la búsqueda', enlace=item.get('permalink'))]


def atributos_importantes(attrs_categoria: list[dict]) -> list[dict]:
    out = []
    for a in attrs_categoria or []:
        tags = a.get('tags') or {}
        if isinstance(tags, list):
            tags = {t: True for t in tags}
        if tags.get('hidden') or tags.get('read_only') or tags.get('fixed') or a.get('id') in ('SELLER_SKU', 'GTIN'):
            continue
        req = bool(tags.get('required') or tags.get('catalog_required') or tags.get('conditional_required'))
        if req or a.get('relevance') == 1:
            out.append({'id': a.get('id'), 'nombre': a.get('name') or a.get('id'), 'requerido': req})
    return out


def sugerir_atributos(item: dict, importantes: list[dict]) -> list[dict]:
    cargados = {a.get('id') for a in item.get('attributes') or []
                if (a.get('value_name') or a.get('value_id')) and str(a.get('value_id')) != '-1'}
    no_aplica = {a.get('id') for a in item.get('attributes') or [] if str(a.get('value_id')) == '-1'}
    faltan = [a for a in importantes if a['id'] not in cargados and a['id'] not in no_aplica]
    if not faltan:
        return []
    req = [a for a in faltan if a['requerido']]
    nombres = ', '.join(a['nombre'] for a in faltan[:8]) + ('…' if len(faltan) > 8 else '')
    return [_sug(item['id'], 'atributos', 'alta' if req else 'media',
                 f'{len(faltan)} sin completar', f'Completar: {nombres}',
                 (f'{len(req)} {"son obligatorios" if len(req) > 1 else "es obligatorio"} para la categoría o el catálogo. '
                  if req else '')
                 + 'Los compradores filtran por estos datos: si faltan, la publicación no aparece en esos filtros.',
                 'Aparecer en filtros y en el catálogo', enlace=item.get('permalink'))]


def sugerir_envio(item: dict, unidades_30d: int, umbral: float) -> list[dict]:
    sh = item.get('shipping') or {}
    out = []
    if sh.get('logistic_type') != 'fulfillment' and unidades_30d >= VENTAS_PARA_FULL:
        out.append(_sug(item['id'], 'envio', 'media', 'Sin Full', 'Pasar a Full',
                        f'Vendiste {unidades_30d} unidades en 30 días. Con Full llega en el día o al día siguiente, '
                        'y ML lo premia en la búsqueda y en la ficha de catálogo.',
                        'Más ventas por envío rápido'))
    if not sh.get('free_shipping') and float(item.get('price') or 0) < umbral:
        out.append(_sug(item['id'], 'envio', 'baja', 'Envío a cargo del comprador', 'Ofrecer envío gratis',
                        'Las publicaciones con envío gratis aparecen en ese filtro y con el sello. '
                        'Ojo: el costo del envío baja tu margen; revisalo en la Calculadora antes.',
                        'Más clics desde la búsqueda'))
    return out


def ordenar_items(items: list[dict]) -> list[dict]:
    peso = {'alta': 0, 'media': 1, 'baja': 2}
    for it in items:
        it['sugerencias'].sort(key=lambda s: (peso[s['prioridad']], TIPOS.index(s['tipo'])))
    return sorted(items, key=lambda it: (not it['sugerencias'], -len(it['sugerencias']),
                                         min((peso[s['prioridad']] for s in it['sugerencias']), default=3),
                                         -(it.get('unidades_30d') or 0)))


def filtrar_items(items: list[dict], ocultas: set, tipo='', prioridad='', q='') -> list[dict]:
    qn = _norm(q)
    out = []
    for it in items:
        if qn and qn not in _norm(it['titulo']) and qn.upper() != it['item_id']:
            continue
        sug = [s for s in it['sugerencias'] if s['id'] not in ocultas
               and (not tipo or s['tipo'] == tipo) and (not prioridad or s['prioridad'] == prioridad)]
        if (tipo or prioridad) and not sug:
            continue
        out.append({**it, 'sugerencias': sug})
    return ordenar_items(out)


# ── Lectura de ML ────────────────────────────────────────────────────────────

def _tarifa(client, item: dict, cargos: pm.Cargos) -> Tarifa | None:
    from core.fees import CUOTA_TAGS, costo_envio_item
    precio = float(item.get('price') or 0)
    params = {'price': precio or 10000, 'listing_type_id': item.get('listing_type_id') or 'gold_special',
              'category_id': item.get('category_id') or ''}
    tag = next((x for x in item.get('tags') or [] if x in CUOTA_TAGS), None)
    if tag:
        params['tags'] = tag
    det = None
    for _ in range(3):   # listing_prices falla de a ratos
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
    comision = (float(det.get('meli_percentage_fee') or det.get('percentage_fee') or 0)
                + float(det.get('financing_add_on_fee') or 0)) / 100
    envio = costo_envio_item(client, item) if (item.get('shipping') or {}).get('free_shipping') else None
    return Tarifa(comision=comision, envio=envio or None, impuestos=pm.tasa_impuestos(), cargos=cargos,
                  envio_estimado=not envio)


def _competencia(client, item: dict, uid) -> dict | None:
    cpid = item.get('catalog_product_id')
    out = {'catalogo': bool(item.get('catalog_listing')), 'precios': [], 'ganando': None,
           'precio_para_ganar': None, 'boosts': []}
    if cpid:
        try:
            data = client._get(f'/products/{cpid}/items', {'limit': 50}) or {}
            out['precios'] = [float(r['price']) for r in data.get('results') or []
                              if r.get('price') and str(r.get('seller_id')) != str(uid)]
        except MLApiError:
            pass
    if item.get('catalog_listing'):
        from modules import publicaciones_nuevo as pn
        ptw = pn.price_to_win(client, item['id']) or {}
        st = ptw.get('status')
        out['ganando'] = None if not st else st == 'winning'
        out['precio_para_ganar'] = ptw.get('price_to_win')
        out['boosts'] = ptw.get('boosts') or []
        out['estado_catalogo'] = st
    return out if (cpid or item.get('catalog_listing')) else None


def _descripcion(client, item_id) -> str | None:
    try:
        return ((client._get(f'/items/{item_id}/description') or {}).get('plain_text') or '')
    except MLApiError as e:
        return '' if e.status_code == 404 else None


def _preguntas(client, item_id) -> list[dict]:
    try:
        data = client._get('/questions/search', {'item': item_id, 'status': 'ANSWERED', 'limit': 50,
                                                 'api_version': 4, 'sort_fields': 'date_created',
                                                 'sort_types': 'DESC'}) or {}
    except MLApiError:
        return []
    return [{'texto': q.get('text') or '', 'respuesta': ((q.get('answer') or {}).get('text') or ''),
             'fecha': q.get('date_created') or ''} for q in data.get('questions') or []]


def _attrs_categoria(client, category_id, cache: dict) -> list[dict]:
    if not category_id:
        return []
    if category_id not in cache:
        try:
            cache[category_id] = atributos_importantes(client._get(f'/categories/{category_id}/attributes') or [])
        except MLApiError:
            cache[category_id] = []
    return cache[category_id]


def _busquedas(titulo: str) -> list[str]:
    from modules import diagnostico_keywords as dk
    out = []
    for semilla in dk.semillas_de(titulo)[:2]:
        frases, _ = dk.consultar_autosuggest(semilla, 8)
        out.extend(f for f in frases if f not in out)
    return out


def _marcas(category_id, cache):
    from modules import diagnostico_keywords as dk
    try:
        return dk.marcas_de_categoria(category_id, cache) | getattr(dk, '_MARCAS_FALLBACK', set())
    except Exception:
        return set()


def _marca_propia(item) -> set[str]:
    for a in item.get('attributes') or []:
        if a.get('id') == 'BRAND':
            return set(_palabras(a.get('value_name') or ''))
    return set()


def analizar_item(client, item: dict, *, costo, cargos, uid, unidades_30d, attrs_cache, marcas_cache) -> dict:
    t = _tarifa(client, item, cargos)
    comp = _competencia(client, item, uid)
    sug = sugerir_precio(item, costo, t, comp)
    if not item.get('catalog_listing'):
        marcas = _marcas(item.get('category_id'), marcas_cache) - _marca_propia(item)
        sug += sugerir_titulo(item, _busquedas(item.get('title') or ''), marcas)
    sug += sugerir_descripcion(item, _descripcion(client, item['id']), _preguntas(client, item['id']))
    sug += sugerir_fotos(item)
    sug += sugerir_atributos(item, _attrs_categoria(client, item.get('category_id'), attrs_cache))
    sug += sugerir_envio(item, unidades_30d, cargos.umbral_envio)
    precio = float(item.get('price') or 0)
    return {
        'item_id': item['id'], 'titulo': item.get('title') or '', 'precio': precio,
        'imagen': item.get('secure_thumbnail') or item.get('thumbnail'), 'permalink': item.get('permalink'),
        'catalogo': bool(item.get('catalog_listing')), 'unidades_30d': unidades_30d,
        'costo': costo, 'margen': margen(precio, costo, t) if t else None,
        'precio_minimo': precio_minimo(costo, t) if t else None,
        'envio_estimado': bool(t and t.envio_estimado),
        'ganando_catalogo': (comp or {}).get('ganando'),
        'sugerencias': sug,
    }


def leer_y_analizar(client, alias: str) -> dict:
    from modules import costos
    from modules import publicaciones_nuevo as pn
    from web.duplicador_routes import _cargos
    client._ensure_token()
    uid = client.account.user_id or (client.get_me() or {}).get('id')
    ids = pn.ids_publicaciones(client, uid)
    items = []
    for i in range(0, len(ids), 20):
        for e in client._get('/items', {'ids': ','.join(ids[i:i + 20]), 'attributes': _ATRIBUTOS_ITEM}) or []:
            b = e.get('body') or {}
            if b.get('id') and b.get('status') == 'active':
                items.append(b)
    try:
        cst = costos.vigentes()
    except Exception:
        cst = {}
    hoy = ini.hoy_ar()
    unidades = defaultdict(int)
    for v in ini.leer_ventas(hoy - timedelta(days=29), hoy, alias):
        unidades[v['item_id']] += v['cantidad']
    cargos, _ = _cargos(alias, None)
    attrs_cache, marcas_cache = {}, {}
    _progreso[alias] = {'hecho': 0, 'total': len(items), 'error': None}

    def uno(it):
        try:
            c = (cst.get(it['id']) or {}).get('costo')
            return analizar_item(client, it, costo=float(c) if c else None, cargos=cargos, uid=uid,
                                 unidades_30d=unidades.get(it['id'], 0), attrs_cache=attrs_cache,
                                 marcas_cache=marcas_cache)
        except Exception as e:      # una publicación rara no tira toda la cuenta
            _logger.warning('[cambios] %s: %r', it.get('id'), e)
            return None
        finally:
            _progreso[alias]['hecho'] += 1

    with ThreadPoolExecutor(6) as pool:
        filas = [f for f in pool.map(uno, items) if f]
    return {'actualizado': ahora_ar().isoformat(timespec='seconds'), 'ts': time.time(),
            'items': ordenar_items(filas)}


# ── Snapshot de sugerencias (en segundo plano) ───────────────────────────────

def sugerencias(alias: str) -> dict | None:
    snap = db_load(_ruta_sugerencias(alias))
    return snap if isinstance(snap, dict) and snap.get('items') is not None else None


def calculando(alias: str) -> dict | None:
    return _progreso.get(alias) if _locks[alias].locked() else None


def recalcular(client_fn, alias: str, esperar: bool = False) -> bool:
    """Lanza el análisis si no hay otro corriendo. True si lo lanzó."""
    lock = _locks[alias]
    if not lock.acquire(blocking=False):
        return False

    def correr():
        try:
            db_save(_ruta_sugerencias(alias), leer_y_analizar(client_fn(), alias))
            _progreso.pop(alias, None)
        except Exception as e:
            _logger.exception('[cambios] análisis %s', alias)
            _progreso[alias] = {**_progreso.get(alias, {}), 'error': str(e), 'exc': e,
                               'ts_error': time.time()}
        finally:
            lock.release()

    if esperar:
        correr()
    else:
        threading.Thread(target=correr, daemon=True).start()
    return True


def vencido(snap: dict | None) -> bool:
    return not snap or time.time() - float(snap.get('ts') or 0) > VIGENCIA_SUGERENCIAS


def buscar_sugerencia(snap: dict, sug_id: str) -> tuple[dict | None, dict | None]:
    for it in (snap or {}).get('items') or []:
        for s in it['sugerencias']:
            if s['id'] == sug_id:
                return it, s
    return None, None


def quitar_sugerencia(alias: str, sug_id: str) -> None:
    snap = sugerencias(alias)
    if not snap:
        return
    for it in snap['items']:
        it['sugerencias'] = [s for s in it['sugerencias'] if s['id'] != sug_id]
    snap['items'] = ordenar_items(snap['items'])
    db_save(_ruta_sugerencias(alias), snap)


# ── Registro: aplicados, descartados, pospuestos ─────────────────────────────

def registro(alias: str) -> dict:
    r = db_load(_ruta_registro(alias))
    r = r if isinstance(r, dict) else {}
    r.setdefault('cambios', [])
    r.setdefault('descartadas', {})
    r.setdefault('pospuestas', {})
    return r


def guardar_registro(alias: str, r: dict) -> None:
    db_save(_ruta_registro(alias), r)


def ocultas(r: dict, hoy: date | None = None) -> set:
    hoy = (hoy or ini.hoy_ar()).isoformat()
    return set(r['descartadas']) | {k for k, hasta in r['pospuestas'].items() if hasta > hoy}


def descartar(alias: str, sug_id: str) -> None:
    r = registro(alias)
    r['descartadas'][sug_id] = ini.hoy_ar().isoformat()
    guardar_registro(alias, r)


def posponer(alias: str, sug_id: str, dias: int = DIAS_POSPONER) -> str:
    r = registro(alias)
    hasta = (ini.hoy_ar() + timedelta(days=dias)).isoformat()
    r['pospuestas'][sug_id] = hasta
    guardar_registro(alias, r)
    return hasta


class NoSePuede(Exception):
    """El cambio no se aplica: el motivo es para la pantalla."""


def _precio_familia(client, item_id: str) -> list[str]:
    from modules import precio_variantes as pv
    try:
        return [v['id'] for v in pv.variantes(client, item_id) if v.get('sugerida')]
    except Exception as e:
        _logger.warning('[cambios] variantes de %s: %r', item_id, e)
        return [item_id]


def escribir(client, tipo: str, item_ids: list[str], valor) -> None:
    """Escribe en ML. valor: precio (float o {item_id: precio}), título o descripción."""
    for iid in item_ids:
        if tipo == 'precio':
            p = float(valor[iid] if isinstance(valor, dict) else valor)
            client._put(f'/items/{iid}', {'price': p})
            leido = float((client.get_item(iid) or {}).get('price') or 0)
            if abs(leido - p) > 0.5:
                raise NoSePuede(f'ML dejó {iid} en {_plata(leido)} en vez de {_plata(p)}.')
        elif tipo == 'titulo':
            client._put(f'/items/{iid}', {'title': valor})
        elif tipo == 'descripcion':
            client._put(f'/items/{iid}/description', {'plain_text': valor})
        else:
            raise NoSePuede('Este cambio se hace desde Mercado Libre.')


def _leer_actual(client, tipo, iid):
    if tipo == 'precio':
        return float((client.get_item(iid) or {}).get('price') or 0)
    if tipo == 'titulo':
        return (client.get_item(iid) or {}).get('title') or ''
    return _descripcion(client, iid) or ''


def _igual(tipo, a, b) -> bool:
    if tipo == 'precio':
        return abs(float(a or 0) - float(b or 0)) <= 0.5
    return (a or '').strip() == (b or '').strip()


def aplicar(client, alias: str, sug_id: str, por: str) -> dict:
    """Aplica una sugerencia ya confirmada y la deja en Monitoreo."""
    from modules import costos
    snap = sugerencias(alias)
    item, s = buscar_sugerencia(snap, sug_id)
    if not s:
        raise NoSePuede('La sugerencia ya no existe: actualizá la lista.')
    if not s.get('aplicable'):
        raise NoSePuede('Este cambio se hace desde Mercado Libre.')
    tipo, iid = s['tipo'], s['item_id']
    actual = _leer_actual(client, tipo, iid)
    if not _igual(tipo, actual, s['valor_actual']):
        raise NoSePuede('La publicación cambió desde que se armó la sugerencia: tocá Actualizar.')

    ids, antes = [iid], actual
    if tipo == 'precio':
        nuevo = float(s['valor_sugerido'])
        ids = _precio_familia(client, iid)
        try:
            cst = costos.vigentes()
        except Exception:
            cst = {}
        from web.duplicador_routes import _cargos
        t = _tarifa(client, client.get_item(iid), _cargos(alias, None)[0])
        if t is None:
            raise NoSePuede('ML no devolvió la comisión: probá de nuevo en un rato.')
        antes = {}
        for x in ids:
            c = (cst.get(x) or {}).get('costo') or item.get('costo')
            m = margen(nuevo, float(c) if c else None, t)
            if m is None or m < MARGEN_MIN - 1e-9:
                raise NoSePuede(f'Con {_plata(nuevo)} la variante {x} queda con margen '
                                f'{"desconocido" if m is None else _pct(m)}: no se aplica (mínimo 35 %).')
            antes[x] = float((client.get_item(x) or {}).get('price') or 0) if x != iid else actual
        despues = {x: nuevo for x in ids}
        escribir(client, 'precio', ids, despues)
    else:
        despues = s['valor_sugerido']
        escribir(client, tipo, ids, despues)

    cambio = {
        'id': f'{iid}-{int(time.time())}', 'fecha': ahora_ar().isoformat(timespec='seconds'),
        'dia': ini.hoy_ar().isoformat(), 'item_id': iid, 'items': ids, 'titulo': item['titulo'],
        'imagen': item.get('imagen'), 'tipo': tipo, 'nombre_tipo': NOMBRE_TIPO[tipo],
        'antes': antes, 'despues': despues, 'porque': s['porque'], 'por': por, 'estado': 'activo',
        'catalogo': item.get('catalogo'), 'ganando_antes': item.get('ganando_catalogo'),
    }
    r = registro(alias)
    r['cambios'].insert(0, cambio)
    guardar_registro(alias, r)
    quitar_sugerencia(alias, sug_id)
    _memoria.pop(_ruta_metricas(alias), None)
    return cambio


def revertir(client, alias: str, cambio_id: str, por: str) -> dict:
    r = registro(alias)
    c = next((x for x in r['cambios'] if x['id'] == cambio_id), None)
    if not c or c['estado'] != 'activo':
        raise NoSePuede('Ese cambio ya no está activo.')
    if c['tipo'] not in APLICABLES:
        raise NoSePuede('Este cambio se revierte desde Mercado Libre.')
    for iid in c['items']:
        actual = _leer_actual(client, c['tipo'], iid)
        esperado = c['despues'][iid] if isinstance(c['despues'], dict) else c['despues']
        if not _igual(c['tipo'], actual, esperado):
            raise NoSePuede(f'{iid} ya no tiene el valor que se aplicó (alguien lo cambió después): '
                            'no se revierte para no pisar ese cambio.')
    escribir(client, c['tipo'], c['items'], c['antes'])
    c.update(estado='revertido', revertido_fecha=ahora_ar().isoformat(timespec='seconds'), revertido_por=por)
    guardar_registro(alias, r)
    _memoria.pop(_ruta_metricas(alias), None)
    return c


# ── Monitoreo: antes y después ───────────────────────────────────────────────

def ventanas(dia: date, hoy: date) -> dict:
    """N días antes y N después del cambio (sin contar el día del cambio ni hoy,
    que está incompleto)."""
    despues = max(0, (hoy - dia).days - 1)
    n = min(despues, VENTANA_MAX)
    return {'n': n, 'dias_despues': despues,
            'antes': (dia - timedelta(days=n), dia - timedelta(days=1)) if n else None,
            'despues': (dia + timedelta(days=1), dia + timedelta(days=n)) if n else None,
            'grafico': (dia - timedelta(days=max(n, 7)), hoy - timedelta(days=1))}


def totales(serie: dict, desde: date, hasta: date) -> dict:
    tot = {'visitas': 0, 'unidades': 0, 'pedidos': 0, 'ingresos': 0.0, 'ganancia': None}
    d = desde
    gan = 0.0
    hay_gan = True
    while d <= hasta:
        x = serie.get(d.isoformat()) or {}
        tot['visitas'] += x.get('visitas') or 0
        tot['unidades'] += x.get('unidades') or 0
        tot['pedidos'] += x.get('pedidos') or 0
        tot['ingresos'] += x.get('ingresos') or 0
        if x.get('pedidos'):
            if x.get('ganancia') is None:
                hay_gan = False
            else:
                gan += x['ganancia']
        d += timedelta(days=1)
    tot['ganancia'] = gan if hay_gan else None
    tot['conversion'] = tot['pedidos'] / tot['visitas'] if tot['visitas'] else None
    tot['margen'] = (tot['ganancia'] / tot['ingresos']) if tot['ganancia'] is not None and tot['ingresos'] else None
    return tot


def resultado(antes: dict | None, despues: dict | None, dias_despues: int) -> dict:
    if dias_despues < DIAS_PRONTO or not antes or not despues:
        return {'estado': 'pronto', 'texto': f'Todavía es pronto ({dias_despues} de {DIAS_PRONTO} días)'}
    if antes['pedidos'] < PEDIDOS_MIN_MEDIR and despues['pedidos'] < PEDIDOS_MIN_MEDIR:
        return {'estado': 'neutro', 'texto': 'Pocas ventas para medir: se sigue mirando'}
    clave = 'ganancia' if antes['ganancia'] is not None and despues['ganancia'] is not None else 'ingresos'
    a, b = antes[clave], despues[clave]
    delta = (b - a) / abs(a) if a else (1.0 if b > 0 else 0.0)
    que, sube, baja = (('la ganancia', 'subió', 'bajó') if clave == 'ganancia'
                       else ('los ingresos', 'subieron', 'bajaron'))
    if delta >= UMBRAL_RESULTADO:
        return {'estado': 'funciona', 'texto': f'Está funcionando: {que} {sube} {_pct(delta)}', 'delta': delta}
    if delta <= -UMBRAL_RESULTADO:
        return {'estado': 'empeora', 'texto': f'Está empeorando: {que} {baja} {_pct(-delta)}', 'delta': delta}
    return {'estado': 'neutro', 'texto': f'Sin diferencia clara ({"+" if delta >= 0 else "−"}{_pct(abs(delta))})',
            'delta': delta}


def serie_diaria(ventas: list[dict], visitas: dict, costos_items: dict, tarifas_ok: bool = True) -> dict:
    """{dia: {visitas, unidades, pedidos, ingresos, ganancia}}. Ganancia con el
    margen del libro de Contabilidad por pedido (None si falta)."""
    out = defaultdict(lambda: {'visitas': 0, 'unidades': 0, 'pedidos': 0, 'ingresos': 0.0, 'ganancia': 0.0})
    for d, v in visitas.items():
        out[d]['visitas'] += v
    pedidos = defaultdict(set)
    for v in ventas:
        x = out[v['fecha']]
        x['unidades'] += v['cantidad']
        x['ingresos'] += v['monto']
        pedidos[v['fecha']].add(v['order_id'])
        g = costos_items.get((v['fecha'], v['item_id']))
        if g is None or x['ganancia'] is None:
            x['ganancia'] = None
        else:
            x['ganancia'] += g * v['monto']
    for d, ps in pedidos.items():
        out[d]['pedidos'] = len(ps)
    return dict(out)


def metricas_cambio(client, alias: str, c: dict, hoy: date) -> dict:
    """Antes/después, serie del gráfico y resultado de un cambio."""
    dia = date.fromisoformat(c['dia'])
    w = ventanas(dia, hoy)
    g0, g1 = w['grafico']
    ids = set(c['items'])
    ventas = [v for v in ini.leer_ventas(g0, g1, alias) if v['item_id'] in ids] if g1 >= g0 else []
    visitas = defaultdict(int)
    for iid in ids:
        try:
            for d, n in ini._serie_visitas(client, f'/items/{iid}/visits/time_window', g0, g1).items():
                visitas[d] += n
        except MLApiError as e:
            _logger.warning('[cambios] visitas %s: %r', iid, e)
    # margen por pedido: el del libro de Contabilidad para cada día con ventas
    marg = {}
    for (d0, d1) in filter(None, (w['antes'], w['despues'])):
        m = ini.margenes(d0, d1, alias)
        for iid in ids:
            x = m.get(iid) or {}
            d = d0
            while d <= d1:
                marg[(d.isoformat(), iid)] = None if x.get('sin_costo', True) or x.get('margen') is None else x['margen'] / 100
                d += timedelta(days=1)
    serie = serie_diaria(ventas, visitas, marg)
    antes = totales(serie, *w['antes']) if w['antes'] else None
    despues = totales(serie, *w['despues']) if w['despues'] else None
    res = resultado(antes, despues, w['dias_despues'])
    dias, d = [], g0
    while d <= g1:
        x = serie.get(d.isoformat()) or {}
        dias.append({'dia': d.isoformat(), 'visitas': x.get('visitas', 0), 'unidades': x.get('unidades', 0),
                     'ingresos': round(x.get('ingresos', 0)),
                     'conversion': round(x['pedidos'] / x['visitas'] * 100, 2) if x.get('visitas') else None})
        d += timedelta(days=1)
    catalogo = None
    if c.get('catalogo'):
        from modules import publicaciones_nuevo as pn
        st = (pn.price_to_win(client, c['item_id']) or {}).get('status')
        catalogo = {'antes': c.get('ganando_antes'), 'ahora': None if not st else st == 'winning'}
    extra = (despues['ingresos'] - antes['ingresos']) if res['estado'] == 'funciona' else 0.0
    return {'n': w['n'], 'antes': antes, 'despues': despues, 'resultado': res, 'serie': dias,
            'catalogo': catalogo, 'ingreso_extra': extra}


def monitoreo(client_fn, alias: str, forzar: bool = False) -> dict:
    """Cambios con sus métricas. Se recalcula cada VIGENCIA_MONITOREO."""
    ruta = _ruta_metricas(alias)
    r = registro(alias)
    hit = _memoria.get(ruta)
    guardado = hit[1] if hit else db_load(ruta)
    firma = [(c['id'], c['estado']) for c in r['cambios']]
    if (not forzar and isinstance(guardado, dict) and guardado.get('firma') == [list(x) for x in firma]
            and time.time() - float(guardado.get('ts') or 0) < VIGENCIA_MONITOREO):
        return guardado
    client = client_fn() if r['cambios'] else None
    hoy = ini.hoy_ar()
    metricas = {}
    for c in r['cambios']:
        try:
            metricas[c['id']] = metricas_cambio(client, alias, c, hoy)
        except Exception as e:
            _logger.warning('[cambios] métricas %s: %r', c['id'], e)
            metricas[c['id']] = {'error': 'No se pudieron leer las métricas de este cambio.'}
    out = {'ts': time.time(), 'actualizado': ahora_ar().isoformat(timespec='seconds'),
           'firma': [list(x) for x in firma], 'metricas': metricas}
    db_save(ruta, out)
    _memoria[ruta] = (time.time(), out)
    return out


def resumen(cambios: list[dict], metricas: dict) -> dict:
    activos = [c for c in cambios if c['estado'] == 'activo']
    est = [(metricas.get(c['id']) or {}).get('resultado', {}).get('estado') for c in activos]
    return {'activos': len(activos), 'funcionan': est.count('funciona'), 'empeoran': est.count('empeora'),
            'pronto': est.count('pronto'),
            'ingreso_extra': round(sum((metricas.get(c['id']) or {}).get('ingreso_extra') or 0 for c in activos))}
