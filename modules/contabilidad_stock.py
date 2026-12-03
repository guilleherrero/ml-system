"""
Stock valorizado: cuánto vale la mercadería que hay hoy, al costo y a la venta.

Criterio (un mismo producto suele tener varias publicaciones a distintos
precios, y ML les muestra a todas el MISMO stock físico):

  - Unidades: una sola vez por producto. Las publicaciones que comparten
    user_product_id comparten stock en ML: se toma el mayor, no la suma.
  - Costo: unidades × costo unitario cargado.
  - Valor de venta: unidades × precio al que REALMENTE se vendió en los
    últimos 30 días (promedio ponderado por ventas de sus publicaciones).
    Si no vendió, el precio más bajo publicado (lo conservador).
  - Neto: lo que quedaría después de comisión, cargo fijo, envío e
    impuestos, con el mismo criterio. Ganancia = neto − costo (sin publicidad).
"""


def _num(x) -> float:
    try:
        return float(x or 0)
    except (TypeError, ValueError):
        return 0.0


def valorizar(items: list) -> dict:
    """items: publicaciones del análisis diario de stock (data/stock_<alias>.json)."""
    # Mismo producto = mismo user_product_id, o mismo costo y mismo stock
    # exacto (publicaciones viejas que ML no vinculó pero muestran el mismo
    # stock físico: las 6 del cortador rojo con 39). ponytail: heurística;
    # dos productos distintos con igual costo y stock se juntarían (la
    # pantalla muestra qué publicaciones agrupó).
    items = [it for it in items if it.get('id')]
    padre = {it['id']: it['id'] for it in items}

    def raiz(x):
        while padre[x] != x:
            padre[x] = padre[padre[x]]
            x = padre[x]
        return x

    primero = {}
    for it in items:
        claves = [('up', it['user_product_id'])] if it.get('user_product_id') else []
        if _num(it.get('costo')) and int(_num(it.get('stock'))) > 0:
            claves.append(('cs', round(_num(it.get('costo')), 2), int(_num(it.get('stock')))))
        for c in claves:
            if c in primero:
                padre[raiz(it['id'])] = raiz(primero[c])
            else:
                primero[c] = it['id']
    grupos = {}
    for it in items:
        grupos.setdefault(raiz(it['id']), []).append(it)

    filas = []
    for pubs in grupos.values():
        stock = max(int(_num(p.get('stock'))) for p in pubs)
        if stock <= 0:
            continue
        vendidas = sum(_num(p.get('ventas_30d')) for p in pubs)
        if vendidas:
            precio = sum(_num(p.get('facturado_30d')) for p in pubs) / vendidas
            neto = sum(_num(p.get('neto')) * _num(p.get('ventas_30d')) for p in pubs) / vendidas
            criterio = 'vendido'
        else:
            barata = min(pubs, key=lambda p: _num(p.get('precio')) or float('inf'))
            precio, neto, criterio = _num(barata.get('precio')), _num(barata.get('neto')), 'menor'
        costo = max(_num(p.get('costo')) for p in pubs)
        precios = sorted({_num(p.get('precio')) for p in pubs if _num(p.get('precio'))})
        principal = max(pubs, key=lambda p: (_num(p.get('ventas_30d')), _num(p.get('stock'))))
        filas.append({
            'titulo': principal.get('titulo') or '', 'item_id': principal['id'],
            'publicaciones': [p['id'] for p in pubs], 'precios': precios,
            'unidades': stock, 'costo_unit': costo, 'sin_costo': not costo,
            'costo_total': stock * costo, 'precio': precio, 'venta_total': stock * precio,
            'neto_total': stock * neto, 'ganancia': stock * (neto - costo) if costo else None,
            'criterio': criterio, 'vendidas_30d': vendidas,
            'dias': stock / vendidas * 30 if vendidas else None,
        })
    filas.sort(key=lambda f: -f['costo_total'] if f['costo_total'] else -f['venta_total'])
    con_costo = [f for f in filas if not f['sin_costo']]
    total = {k: sum(f[k] for f in filas) for k in ('unidades', 'costo_total', 'venta_total', 'neto_total')}
    total['ganancia'] = sum(f['ganancia'] for f in con_costo)
    total['sin_costo'] = len(filas) - len(con_costo)
    total['repetidas'] = sum(len(f['publicaciones']) - 1 for f in filas)
    return {'filas': filas, 'total': total}


if __name__ == '__main__':
    # Tres publicaciones del mismo cortador (mismo stock físico) y un parche sin ventas
    r = valorizar([
        {'id': 'A', 'user_product_id': 'U1', 'stock': 39, 'costo': 14000, 'precio': 48000,
         'ventas_30d': 10, 'facturado_30d': 480000, 'neto': 30000},
        {'id': 'B', 'user_product_id': 'U1', 'stock': 39, 'costo': 14000, 'precio': 71000,
         'ventas_30d': 0, 'facturado_30d': 0, 'neto': 45000},
        {'id': 'C', 'user_product_id': 'U1', 'stock': 39, 'costo': 14000, 'precio': 55000,
         'ventas_30d': 10, 'facturado_30d': 560000, 'neto': 34000},
        {'id': 'D', 'stock': 10, 'costo': 1000, 'precio': 9000, 'neto': 6000},
        {'id': 'E', 'stock': 39, 'costo': 14000, 'precio': 75000, 'neto': 50000},   # sin UP, mismo stock
    ])
    f = {x['item_id']: x for x in r['filas']}
    assert f['A']['unidades'] == 39 or f['C']['unidades'] == 39       # no 117
    cort = f.get('A') or f['C']
    assert cort['precio'] == 52000 and cort['costo_total'] == 39 * 14000
    assert f['D']['criterio'] == 'menor' and f['D']['ganancia'] == 50000
    assert r['total']['repetidas'] == 3 and r['total']['unidades'] == 49
    print('ok')
