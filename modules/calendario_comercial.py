"""
Calendario comercial — fechas clave de Argentina con conteo regresivo.

Extraído de modules/radar_oportunidades.py en Sprint 5.4 al eliminar el
Radar de Nichos. La parte de calendario sigue siendo usada por:
  - web/app.py → build_calendario() helper (/panel y sugerencias); el Inicio usa proximas_fechas()
  - CLI: python main.py calendario
"""

from datetime import date, timedelta

from rich.console import Console
from rich.panel import Panel
from rich.rule import Rule
from rich.table import Table
from rich import box

console = Console()


def _nth_weekday_of_month(year: int, month: int, weekday: int, n: int) -> date:
    """Devuelve el n-ésimo día de la semana del mes. weekday: 0=lunes, 6=domingo."""
    d = date(year, month, 1)
    first_wd = d.weekday()
    delta = (weekday - first_wd) % 7
    target = d + timedelta(days=delta + (n - 1) * 7)
    return target


def _last_weekday_of_month(year: int, month: int, weekday: int) -> date:
    """Último día de la semana en el mes dado."""
    if month == 12:
        last = date(year + 1, 1, 1) - timedelta(days=1)
    else:
        last = date(year, month + 1, 1) - timedelta(days=1)
    delta = (last.weekday() - weekday) % 7
    return last - timedelta(days=delta)


def _black_friday(year: int) -> date:
    """El viernes siguiente al 4to jueves de noviembre (Acción de Gracias de EE.UU.)."""
    return _nth_weekday_of_month(year, 11, 3, 4) + timedelta(days=1)


def _build_calendario(year: int) -> list[dict]:
    """Genera las fechas comerciales clave para el año dado.

    `ideas`: 2 o 3 jugadas concretas para MercadoLibre (las muestra el Inicio
    al tocar la fecha)."""
    return [
        {
            "nombre":  "Año Nuevo",
            "fecha":   date(year, 1, 1),
            "icono":   "🥂",
            "consejo": "Semana floja de compras: liquidar lo que sobró de diciembre.",
            "ideas": [
                "Liquidación de stock de fin de año: bajá precio a lo que rota lento antes de pagar almacenamiento Full.",
                "Promo de \"Año nuevo, vida nueva\" en productos de cuidado personal y fitness.",
            ],
        },
        {
            "nombre":  "Reyes Magos",
            "fecha":   date(year, 1, 6),
            "icono":   "👑",
            "consejo": "Regalos para chicos; el envío tiene que llegar antes del 6.",
            "ideas": [
                "Destacá en el título y la portada \"llega antes de Reyes\" en lo que está en Full o Flex.",
                "Kits regalo (2 productos juntos) con un precio menor que comprarlos por separado.",
                "Publicidad en Product Ads sólo del 1 al 5 de enero sobre los más vendidos de diciembre.",
            ],
        },
        {
            "nombre":  "San Valentín",
            "fecha":   date(year, 2, 14),
            "icono":   "💝",
            "consejo": "Regalos, accesorios, indumentaria. Activá descuentos 10 días antes.",
            "ideas": [
                "Descuento del 10–15 % con la campaña de ML de San Valentín (sumate desde Promociones).",
                "Packs \"para regalar\" (2 unidades o combinados) con precio por unidad más bajo.",
                "Portadas con estética de regalo en tus 3 productos con más visitas.",
            ],
        },
        {
            "nombre":  "Día de la Mujer",
            "fecha":   date(year, 3, 8),
            "icono":   "💜",
            "consejo": "Indumentaria, cuidado personal, accesorios. Publicaciones específicas.",
            "ideas": [
                "Promo en cuidado personal e indumentaria femenina la semana previa.",
                "Kits de bienestar armados con productos que ya vendés.",
            ],
        },
        {
            "nombre":  "Hot Sale",
            "fecha":   _nth_weekday_of_month(year, 5, 0, 2),  # 2do lunes de mayo
            "icono":   "🔥",
            "consejo": "El evento más grande del año. Preparar stock 45 días antes. Activar descuentos.",
            "ideas": [
                "Inscribí los más vendidos en la campaña oficial de Hot Sale con descuento real (subí el precio de lista con tiempo, nunca la semana antes).",
                "Asegurá stock en Full 15 días antes: en el evento las publicaciones sin Full pierden visibilidad.",
                "Subí el presupuesto de Product Ads de a 20 % por día durante el evento, sólo en lo que convierte.",
            ],
        },
        {
            "nombre":  "Día del Padre",
            "fecha":   _nth_weekday_of_month(year, 6, 6, 3),  # 3er domingo de junio
            "icono":   "👔",
            "consejo": "Herramientas, indumentaria, electrónica. Preparar stock 30 días antes.",
            "ideas": [
                "Descuento del 10 % en lo que encaja como regalo para hombres.",
                "Kits regalo con precio cerrado y portada de regalo.",
            ],
        },
        {
            "nombre":  "Día del Amigo",
            "fecha":   date(year, 7, 20),
            "icono":   "🤝",
            "consejo": "Regalos variados, juegos. Oportunidad de liquidar stock acumulado.",
            "ideas": [
                "\"Llevá 2 y pagá menos\": precio por cantidad en los productos de regalo chico.",
                "Liquidá stock de invierno acumulado con descuento visible.",
            ],
        },
        {
            "nombre":  "Día del Niño",
            "fecha":   _nth_weekday_of_month(year, 8, 6, 2),  # 2do domingo de agosto
            "icono":   "🧸",
            "consejo": "Juguetes, ropa infantil, accesorios bebé. Mayor evento del 2do semestre.",
            "ideas": [
                "Sumate a la campaña de ML del Día del Niño con los juguetes y artículos infantiles.",
                "Stock en Full 10 días antes para llegar a tiempo.",
            ],
        },
        {
            "nombre":  "Día de la Madre",
            "fecha":   _nth_weekday_of_month(year, 10, 6, 3),  # 3er domingo de octubre
            "icono":   "💐",
            "consejo": "Accesorios, cuidado personal, ropa. Preparar stock y publicidad 3 semanas antes.",
            "ideas": [
                "Campaña de Product Ads 3 semanas antes en cuidado personal, fajas y accesorios.",
                "Kits regalo para mamá con precio cerrado y portada de regalo.",
                "Cuotas sin interés en los productos de ticket alto la semana previa.",
            ],
        },
        {
            "nombre":  "Cyber Monday",
            "fecha":   _nth_weekday_of_month(year, 11, 0, 1),  # 1er lunes de noviembre (Argentina)
            "icono":   "💻",
            "consejo": "Segundo evento más grande. Precios agresivos. Stock asegurado.",
            "ideas": [
                "Inscribí los más vendidos en la campaña oficial de CyberMonday con descuento real.",
                "Stock en Full 15 días antes y Product Ads con presupuesto subido de a 20 %.",
                "Cuotas sin interés en lo de ticket alto: es lo que más busca el comprador del evento.",
            ],
        },
        {
            "nombre":  "Black Friday",
            "fecha":   _black_friday(year),
            "icono":   "🖤",
            "consejo": "Cada año más fuerte en Argentina; cae a fin de noviembre, antes de las fiestas.",
            "ideas": [
                "Descuentos en lo que no entró en CyberMonday, para no competir con vos mismo.",
                "Arrancá la venta de regalos navideños con envío \"llega antes de Navidad\".",
            ],
        },
        {
            "nombre":  "Navidad",
            "fecha":   date(year, 12, 24),
            "icono":   "🎄",
            "consejo": "Regalos en todas las categorías. Pico de ventas. Envíos Full recomendados.",
            "ideas": [
                "Destacá \"llega antes de Navidad\" en lo que está en Full o Flex.",
                "Kits regalo (2 o 3 productos) con precio menor que por separado.",
                "Revisá stock de los 10 más vendidos: quedarte sin stock la semana del 15 cuesta posicionamiento.",
            ],
        },
    ]


def proximas_fechas(hoy: date, cantidad: int = 5) -> list[dict]:
    """Las próximas fechas a partir de hoy (incluido), de la más cercana a la
    más lejana. Las que ya pasaron no aparecen: se reemplazan por la del año
    siguiente."""
    eventos = []
    for anio in (hoy.year, hoy.year + 1):
        for ev in _build_calendario(anio):
            dias = (ev["fecha"] - hoy).days
            if dias >= 0:
                eventos.append({**ev, "dias": dias})
    eventos.sort(key=lambda e: e["dias"])
    vistos, out = set(), []
    for ev in eventos:
        if ev["nombre"] in vistos:
            continue
        vistos.add(ev["nombre"])
        out.append(ev)
        if len(out) == cantidad:
            break
    return out


def _acciones_por_dias(dias: int) -> str:
    if dias < 0:
        return "[dim]ya pasó[/dim]"
    if dias == 0:
        return "[red bold]¡HOY![/red bold]"
    if dias <= 7:
        return "[red]Revisá stock y precios AHORA[/red]"
    if dias <= 15:
        return "[yellow]Activar publicidad y revisar precios[/yellow]"
    if dias <= 30:
        return "[cyan]Preparar stock y optimizar publicaciones[/cyan]"
    if dias <= 60:
        return "[green]Planificar pedidos a proveedores[/green]"
    return "[dim]Sin acción inmediata[/dim]"


def _dias_label(dias: int) -> str:
    if dias < 0:
        return f"[dim]hace {abs(dias)}d[/dim]"
    if dias == 0:
        return "[red bold]HOY[/red bold]"
    if dias <= 7:
        return f"[red bold]{dias} días[/red bold]"
    if dias <= 15:
        return f"[red]{dias} días[/red]"
    if dias <= 30:
        return f"[yellow]{dias} días[/yellow]"
    return f"[green]{dias} días[/green]"


def run_calendario():
    today = date.today()
    year  = today.year

    console.print(Rule("[bold cyan]Calendario de ventas — Argentina[/bold cyan]"))
    console.print()

    eventos = []
    for ev in _build_calendario(year):
        dias = (ev["fecha"] - today).days
        if dias < -7:
            proximas = [e for e in _build_calendario(year + 1) if e["nombre"] == ev["nombre"]]
            if proximas:
                prox = proximas[0]
                dias = (prox["fecha"] - today).days
                eventos.append({**prox, "dias": dias})
            else:
                eventos.append({**ev, "dias": dias})
        else:
            eventos.append({**ev, "dias": dias})

    eventos.sort(key=lambda e: e["dias"])

    table = Table(box=box.ROUNDED, show_header=True, header_style="bold", expand=True)
    table.add_column("",          width=3)
    table.add_column("Evento",    min_width=22)
    table.add_column("Fecha",     min_width=12, justify="center")
    table.add_column("Faltan",    min_width=10, justify="right")
    table.add_column("Acción recomendada", ratio=2)

    for ev in eventos:
        dias = ev["dias"]
        table.add_row(
            ev["icono"],
            ev["nombre"],
            ev["fecha"].strftime("%d/%m/%Y"),
            _dias_label(dias),
            _acciones_por_dias(dias),
        )

    console.print(table)

    urgentes = [e for e in eventos if 0 <= e["dias"] <= 30]
    if urgentes:
        ev = urgentes[0]
        console.print(Panel(
            f"  {ev['icono']}  [bold]{ev['nombre']}[/bold] — {ev['dias']} días\n\n"
            f"  {ev['consejo']}",
            title="[bold yellow]⚡ Próximo evento importante[/bold yellow]",
            border_style="yellow",
            padding=(0, 2),
        ))

    console.print()
