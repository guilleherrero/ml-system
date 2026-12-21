"""
Vigía de memoria: deja anotado qué estaba corriendo cuando la memoria subió.

Render reinicia el servicio cuando pasa su límite de memoria (un OOM kill no
deja rastro en la app). Un hilo mide la memoria cada 5 s y, cada vez que
marca un máximo nuevo (de a 25 MB), guarda en la base qué pedidos y tareas
estaban en curso. Después del reinicio, /api/memoria muestra los máximos
previos: el último registrado antes del corte señala al culpable.
"""
import itertools
import os
import threading
import time
from contextlib import contextmanager
from datetime import datetime

RUTA = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                    'data', 'memoria_picos.json')
PASO_MB = 25
_en_curso: dict[int, tuple[str, float]] = {}
_lock = threading.Lock()
_ids = itertools.count()
_arrancado = False


def rss_mb() -> float:
    """Memoria residente actual del proceso, en MB (Linux; 0 si no hay /proc)."""
    try:
        with open('/proc/self/status') as f:
            for linea in f:
                if linea.startswith('VmRSS:'):
                    return int(linea.split()[1]) / 1024
    except OSError:
        pass
    return 0.0


@contextmanager
def en_curso(nombre: str):
    """Marca `nombre` (ruta o tarea) como en ejecución mientras dura el bloque."""
    clave = empezar(nombre)
    try:
        yield
    finally:
        terminar(clave)


def empezar(nombre: str) -> int:
    clave = next(_ids)
    with _lock:
        _en_curso[clave] = (nombre, time.time())
    return clave


def terminar(clave) -> None:
    with _lock:
        _en_curso.pop(clave, None)


def _vigilar():
    from core.db_storage import db_load, db_save
    pico = 0.0
    arranque = datetime.now().isoformat(timespec='seconds')
    while True:
        time.sleep(5)
        try:
            mb = rss_mb()
            if mb < pico + PASO_MB:
                continue
            pico = mb
            ahora = time.time()
            with _lock:
                activos = [f'{n} ({int(ahora - t)} s)' for n, t in _en_curso.values()]
            datos = db_load(RUTA) or {'picos': []}
            datos['picos'].append({
                'ts': datetime.now().isoformat(timespec='seconds'),
                'arranque': arranque, 'mb': round(mb), 'en_curso': activos,
            })
            datos['picos'] = datos['picos'][-200:]
            db_save(RUTA, datos)
        except Exception:
            pass


def arrancar_vigia() -> None:
    global _arrancado
    if _arrancado or not os.path.exists('/proc/self/status'):
        return
    _arrancado = True
    threading.Thread(target=_vigilar, name='vigia-memoria', daemon=True).start()
