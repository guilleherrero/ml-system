"""
Consultas múltiples de ML: /items?ids= y /users?ids= → /items/bulk y /users/bulk.

ML dio de baja los multiget viejos (aviso en developers.mercadolibre.com.ar,
"Ítems y Búsquedas": migrar antes del 25/10/2026). Desde diciembre 2026
responden 403 "Resource deprecated - client no longer allowed to consume this
resource". El reemplazo cambia tres cosas:
  - la ruta: /items/bulk?ids= y /users/bulk?ids=
  - la selección de campos lleva prefijo: attributes=body.id,body.price
  - cada elemento trae `status_code` en vez de `code` (y el id en la raíz)

Hay ~35 lugares del sistema que llaman al multiget viejo, con MLClient o con
`requests` directo. En vez de tocar cada uno (y que el próximo que se escriba
vuelva a usar el viejo), la traducción se hace en un solo punto: se envuelve
`requests.Session.request` (que usan tanto `requests.get` como MLClient) y solo
se tocan los pedidos GET a api.mercadolibre.com/items o /users con `ids`. La
respuesta se devuelve con `code` además de `status_code`, así el código que
lee `e['code']` sigue andando.
"""
from __future__ import annotations

import json
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import requests

_HOST = 'api.mercadolibre.com'
_RUTAS = {'/items': '/items/bulk', '/users': '/users/bulk'}


def _prefijar(attrs: str) -> str:
    return ','.join(a if a.startswith('body.') else f'body.{a}'
                    for a in (x.strip() for x in attrs.split(',')) if a)


def traducir(url: str, params) -> tuple[str, object, bool]:
    """(url, params, traducido). Solo cambia multigets de ítems o usuarios de ML."""
    partes = urlsplit(url)
    ruta = partes.path.rstrip('/')
    if partes.netloc != _HOST or ruta not in _RUTAS:
        return url, params, False
    query = dict(parse_qsl(partes.query, keep_blank_values=True))
    p = dict(params) if isinstance(params, dict) else ({} if params is None else None)
    if p is None:                       # lista de tuplas u otro formato: no se toca
        return url, params, False
    if 'ids' not in query and 'ids' not in p:
        return url, params, False
    for d in (query, p):
        if d.get('attributes'):
            d['attributes'] = _prefijar(str(d['attributes']))
    nueva = urlunsplit((partes.scheme, partes.netloc, _RUTAS[ruta], urlencode(query), partes.fragment))
    return nueva, p, True


def normalizar(datos):
    """Agrega `code` (el nombre viejo) a cada elemento que trae `status_code`."""
    if isinstance(datos, list):
        for e in datos:
            if isinstance(e, dict) and 'status_code' in e and 'code' not in e:
                e['code'] = e['status_code']
    return datos


_original = requests.Session.request


def _request(self, method, url, params=None, **kw):
    traducido = False
    if str(method).upper() == 'GET' and isinstance(url, str):
        url, params, traducido = traducir(url, params)
    resp = _original(self, method, url, params=params, **kw)
    if traducido and resp.ok:
        try:
            resp._content = json.dumps(normalizar(resp.json())).encode()
        except ValueError:
            pass
    return resp


def instalar() -> None:
    if requests.Session.request is not _request:
        requests.Session.request = _request


instalar()
