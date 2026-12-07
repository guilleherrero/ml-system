"""
"Responder IA" de la sección Clientes: un borrador, nunca un envío.

La IA recibe SOLO los datos reales de la publicación (título, ficha técnica,
descripción, precio, stock, variantes, envío, garantía), lo que ese comprador
ya preguntó y las respuestas frecuentes de la publicación. Si falta un dato lo
marca con ⚠️ en el texto: la pantalla no deja enviar hasta completarlo.

Modelo: Claude Haiku 5.5 (US$0,10 / US$0,50 por millón de tokens de entrada /
salida): un borrador ronda los 3.000 tokens de entrada, menos de US$0,001.
"""
from __future__ import annotations

import json
import logging
import os

from core.ml_client import MLApiError
from modules import clientes as cl

_logger = logging.getLogger(__name__)

MODELO = 'claude-haiku-5-5'
MAX_DESCRIPCION = 4000
MAX_FICHA = 60

_ESQUEMA = {
    'type': 'object',
    'properties': {
        'respuesta': {'type': 'string'},
        'faltantes': {'type': 'array', 'items': {'type': 'string'}},
    },
    'required': ['respuesta', 'faltantes'],
    'additionalProperties': False,
}

_REGLAS = """Sos quien atiende las consultas de una tienda en Mercado Libre Argentina.
Escribís borradores que una persona revisa antes de enviar.

Reglas, todas obligatorias:
1. Empezá con un saludo: "¡Hola, {nombre}!" si te doy un nombre de pila creíble; si el nombre parece un apodo de usuario (letras y números, mayúsculas sueltas), usá solo "¡Hola!".
2. Respondé exactamente lo que se preguntó, en español rioplatense (vos), con tono amable y profesional. Si hay varias preguntas pendientes, respondelas todas en un solo texto.
3. Usá SOLO los datos de la publicación que te paso. Si para responder hace falta un dato que no está, NO lo inventes ni lo supongas: escribí en ese lugar "[⚠️ completar: <qué dato falta>]" y agregalo a "faltantes".
4. Nunca pongas teléfonos, emails, links, nombres de redes sociales ni ninguna forma de contacto fuera de Mercado Libre. No pidas que te escriban por otro medio.
5. Si hay stock y corresponde, invitá a comprar con naturalidad (por ejemplo, que hay stock para envío inmediato, solo si los datos lo confirman).
6. Terminá con un cierre cordial y la firma: "{firma}".
7. Máximo 900 caracteres. Sin emojis salvo la marca ⚠️ de la regla 3. No repitas el título completo de la publicación."""

_REGLAS_RECLAMO = """Sos quien atiende la posventa de una tienda en Mercado Libre Argentina.
Escribís un borrador de mensaje para el comprador dentro de un reclamo; una persona lo revisa antes de enviar.

Reglas, todas obligatorias:
1. Saludo cordial ("¡Hola!" o "¡Hola, {nombre}!" si el nombre parece de pila) y tono empático: el comprador tiene un problema.
2. Respondé a lo que plantea el comprador en el reclamo y sus mensajes. Proponé una solución concreta solo entre las acciones que te paso como disponibles (por ejemplo devolución o cambio); no prometas nada que no esté ahí.
3. Usá solo los datos que te paso. Si falta un dato necesario, escribí "[⚠️ completar: <qué dato falta>]" y agregalo a "faltantes". No inventes fechas, plazos ni números de seguimiento.
4. Nunca pongas teléfonos, emails, links ni formas de contacto fuera de Mercado Libre.
5. Terminá con un cierre cordial y la firma: "{firma}".
6. Máximo 900 caracteres. Sin emojis salvo la marca ⚠️."""


# ── Datos de la publicación ──────────────────────────────────────────────────

def datos_publicacion(client, item_id: str) -> str:
    """Texto con todo lo que la publicación dice de sí misma."""
    it = client._get(f'/items/{item_id}') or {}
    lineas = [f'Título: {it.get("title")}', f'Precio: $ {it.get("price")}',
              f'Condición: {"nuevo" if it.get("condition") == "new" else it.get("condition")}',
              f'Stock disponible: {it.get("available_quantity")}']
    envio = it.get('shipping') or {}
    lineas.append('Envío: ' + ', '.join(x for x in (
        'gratis' if envio.get('free_shipping') else 'a cargo del comprador',
        'Full (sale del depósito de Mercado Libre)' if envio.get('logistic_type') == 'fulfillment' else '',
        'retiro en persona disponible' if envio.get('local_pick_up') else '') if x))
    for t in it.get('sale_terms') or []:
        if t.get('value_name'):
            lineas.append(f'{t.get("name")}: {t.get("value_name")}')
    ficha = [f'- {a.get("name")}: {a.get("value_name")}' for a in it.get('attributes') or []
             if a.get('value_name') and a.get('id') not in ('ITEM_CONDITION',)][:MAX_FICHA]
    if ficha:
        lineas.append('Ficha técnica:\n' + '\n'.join(ficha))
    variantes = []
    for v in it.get('variations') or []:
        comb = ', '.join(f'{c.get("name")}: {c.get("value_name")}' for c in v.get('attribute_combinations') or [])
        variantes.append(f'- {comb} (stock {v.get("available_quantity")})')
    if variantes:
        lineas.append('Variantes:\n' + '\n'.join(variantes))
    try:
        desc = (client._get(f'/items/{item_id}/description') or {}).get('plain_text') or ''
    except MLApiError:
        desc = ''
    if desc.strip():
        lineas.append('Descripción:\n' + desc.strip()[:MAX_DESCRIPCION])
    return '\n'.join(lineas)


def frecuentes(client, alias: str, item_id: str, limite: int = 15) -> list[dict]:
    """Preguntas ya respondidas de la publicación (ML) + las archivadas acá."""
    out = []
    try:
        d = client._get('/questions/search', {'item': item_id, 'status': 'ANSWERED', 'api_version': 4,
                                              'limit': limite, 'sort_fields': 'date_created',
                                              'sort_types': 'DESC'}) or {}
        out = [{'pregunta': q.get('text'), 'respuesta': (q.get('answer') or {}).get('text')}
               for q in d.get('questions') or [] if (q.get('answer') or {}).get('text')]
    except MLApiError:
        pass
    vistos = {o['pregunta'] for o in out}
    out += [{'pregunta': m['pregunta'], 'respuesta': m['respuesta']}
            for m in cl.respondidas_item(alias, item_id) if m['pregunta'] not in vistos]
    return out[:limite]


# ── Llamada a la IA ──────────────────────────────────────────────────────────

def _llamar(sistema: str, usuario: str, on_tokens=None) -> dict:
    if not os.environ.get('ANTHROPIC_API_KEY'):
        raise cl.NoSePuede('Falta configurar la clave de la IA (ANTHROPIC_API_KEY).')
    import anthropic
    resp = anthropic.Anthropic().messages.create(
        model=MODELO, max_tokens=4000, system=sistema,
        messages=[{'role': 'user', 'content': usuario}],
        output_config={'effort': 'low', 'format': {'type': 'json_schema', 'schema': _ESQUEMA}})
    if on_tokens:
        try:
            on_tokens(MODELO, resp.usage.input_tokens, resp.usage.output_tokens)
        except Exception:
            pass
    if resp.stop_reason in ('refusal', 'max_tokens'):
        raise cl.NoSePuede('La IA no pudo armar el borrador. Probá "Generar otra".')
    texto = next((b.text for b in resp.content if b.type == 'text'), '')
    d = json.loads(texto)
    return armar(d)


def armar(d: dict) -> dict:
    """Borrador + avisos: los faltantes y cualquier regla de ML que no cumpla."""
    texto = (d.get('respuesta') or '').strip()
    faltan = [f for f in d.get('faltantes') or [] if f]
    avisos = [f'⚠️ No encontré este dato en la publicación, completalo antes de enviar: {f}' for f in faltan]
    avisos += [p for p in cl.revisar(texto) if 'completar' not in p.lower()]
    return {'texto': texto, 'avisos': avisos, 'faltantes': faltan}


def _historial(msgs: list[dict]) -> str:
    return '\n'.join(f'- Preguntó: {m.get("texto") or m.get("pregunta")}\n  Le respondimos: '
                     f'{m.get("respuesta")}' for m in msgs) or '(ninguna)'


def borrador_pregunta(client, alias: str, conv: dict, firma: str, anterior: str = '', on_tokens=None) -> dict:
    pub = datos_publicacion(client, conv['item_id'])
    faq = frecuentes(client, alias, conv['item_id'])
    pend = '\n'.join(f'- {q["texto"]}' for q in conv['pendientes'])
    usuario = (f'DATOS DE LA PUBLICACIÓN\n{pub}\n\n'
               f'RESPUESTAS FRECUENTES DE ESTA PUBLICACIÓN\n{_historial(faq)}\n\n'
               f'LO QUE ESTE COMPRADOR YA PREGUNTÓ ACÁ\n{_historial(conv.get("anteriores") or [])}\n\n'
               f'NOMBRE DEL COMPRADOR: {conv.get("comprador") or "(sin nombre)"}\n\n'
               f'PREGUNTA(S) A RESPONDER AHORA\n{pend}')
    if anterior:
        usuario += f'\n\nYa propusiste este borrador y se pidió otro distinto (mismos datos, otra redacción):\n{anterior}'
    sistema = _REGLAS.replace('{firma}', firma)
    return _llamar(sistema, usuario, on_tokens)


def borrador_reclamo(client, reclamo: dict, detalle: dict, firma: str, anterior: str = '', on_tokens=None) -> dict:
    pub = datos_publicacion(client, reclamo['item_id']) if reclamo.get('item_id') else '(sin datos)'
    quien = {'complainant': 'Comprador', 'respondent': 'Nosotros', 'mediator': 'Mercado Libre'}
    msgs = '\n'.join(f'- {quien.get(m.get("sender_role"), m.get("sender_role"))}: {m.get("message")}'
                     for m in sorted(detalle.get('mensajes') or [],
                                     key=lambda m: m.get('message_date') or m.get('date_created') or '')
                     if m.get('message'))
    acciones = ', '.join(a['nombre'] for a in reclamo.get('acciones') or []) or '(ninguna)'
    usuario = (f'PUBLICACIÓN\n{pub}\n\nRECLAMO\nMotivo: {reclamo.get("motivo")}\n'
               f'Título: {reclamo.get("titulo")}\nDescripción: {reclamo.get("descripcion") or ""}\n'
               f'En mediación de ML: {"sí" if reclamo.get("en_mediacion") else "no"}\n'
               f'ACCIONES DISPONIBLES PARA EL VENDEDOR: {acciones}\n\n'
               f'MENSAJES DEL RECLAMO\n{msgs or "(sin mensajes)"}\n\n'
               f'NOMBRE DEL COMPRADOR: {reclamo.get("comprador") or "(sin nombre)"}')
    if anterior:
        usuario += f'\n\nYa propusiste este borrador y se pidió otro distinto:\n{anterior}'
    return _llamar(_REGLAS_RECLAMO.replace('{firma}', firma), usuario, on_tokens)
