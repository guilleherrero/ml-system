"""Impuestos por venta = lo que ML/MP le cobraron a la cuenta en el último período."""
from modules import precio_motor as pm
from modules import contabilidad as cont


def test_tasas_reales_por_cuenta(monkeypatch):
    fake = {
        'Novara': {'ventas_producto': 1000.0, 'por_rubro': [
            {'codigo': 'IIBB', 'total': -50.0}, {'codigo': 'PERCEP', 'total': -18.0}]},
        'BuyBox': {'ventas_producto': 1000.0, 'por_rubro': [{'codigo': 'IIBB', 'total': -30.0}]},
        'Vacia': {'ventas_producto': 0, 'por_rubro': []},
    }
    monkeypatch.setattr(cont, 'resumen', lambda d, h, alias: fake[alias])
    monkeypatch.setattr(pm, '_TASAS_REALES', {})
    monkeypatch.setattr(pm, '_IMP_CACHE', {'t': 0.0, 'v': None})
    assert pm.tasas_reales('Novara')['iibb'] == 5.0
    assert abs(pm.tasa_impuestos('Novara') - 0.068) < 1e-9
    assert abs(pm.tasa_impuestos('BuyBox') - 0.03) < 1e-9    # monotributo: sin percepción de IVA
    assert pm.tasas_reales('Vacia') is None                   # sin datos: cae a la config/defaults
