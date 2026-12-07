"""Dos clientes con copia vieja renuevan a la vez → una sola llamada a ML (bug 03/12/2026)."""
import json, os, sys, tempfile, threading, time
from datetime import datetime, timedelta
from unittest import mock
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
os.environ.pop('DATABASE_URL', None)
from core.account_manager import AccountManager

d = tempfile.mkdtemp(); path = os.path.join(d, 'accounts.json')
vencido = (datetime.now() - timedelta(minutes=1)).isoformat()
json.dump({'accounts': [
    {'alias': 'A', 'client_id': 'c', 'client_secret': 's', 'refresh_token': 'RT1',
     'access_token': 'AT1', 'token_expires_at': vencido},
    {'alias': 'B', 'client_id': 'c', 'client_secret': 's', 'refresh_token': 'RTB',
     'access_token': 'ATB', 'token_expires_at': vencido}]}, open(path, 'w'))

llamadas = []
def fake_post(url, data=None, **kw):
    llamadas.append(data['refresh_token']); time.sleep(0.2)
    n = len(llamadas) + 1
    r = mock.Mock(status_code=200)
    r.json.return_value = {'access_token': f'AT{n}', 'refresh_token': f'RT{n}', 'expires_in': 21600, 'user_id': 1}
    return r

m1, m2 = AccountManager(path), AccountManager(path)        # dos "procesos", copias viejas
c1, c2 = m1.get_client('A'), m2.get_client('A')
with mock.patch('core.ml_client.requests.post', fake_post):
    ts = [threading.Thread(target=c._ensure_token) for c in (c1, c2)]
    [t.start() for t in ts]; [t.join() for t in ts]

guardado = {a['alias']: a for a in json.load(open(path))['accounts']}
assert llamadas == ['RT1'], llamadas                          # una sola renovación, sin reuso
assert c1.account.access_token == c2.account.access_token == guardado['A']['access_token'] == 'AT2'
assert guardado['B']['access_token'] == 'ATB'                 # no pisó la otra cuenta
print('ok')
