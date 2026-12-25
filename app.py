# =============================================================================
# ARCHIVO: app.py
# =============================================================================
#
# QUÉ ES ESTE ARCHIVO:
#   Es el BACKEND principal. Es el "servidor web" de nuestra aplicación.
#   Define qué URLs existen, qué hacer cuando el navegador las pide,
#   y qué respuesta enviar de vuelta.
#
# MODELO DE NEGOCIO:
#   2 personas: Elías y Mari
#   2 monedas:  AR$ (pesos) y USD (dólares)
#   4 saldos:   elias_ars, elias_usd, mari_ars, mari_usd
#   Los saldos se calculan dinámicamente sumando ingresos y restando gastos.
#
# MODOS DE EJECUCIÓN:
#   - Normal/Dev:  python app.py   (lo levanta también NSSM en producción)
#   - Servicio:    NSSM envuelve `python app.py` (no hay comandos de servicio
#                  propios; ver docs/CONTEXT_DEPLOY.md).
#
# CÓMO CORRER ESTE PROGRAMA:
#   1. Abrir terminal en la carpeta gastos-casa/
#   2. pip install -r requirements.txt  (solo la primera vez)
#   3. python app.py
#   4. Abrir Chrome en http://localhost:5000
#   5. Para detenerlo: Ctrl+C
#
# =============================================================================

import sys
sys.stdout.reconfigure(encoding='utf-8')

import io
import math
import os
import secrets
import threading
import time
import unicodedata
import zipfile
from datetime import datetime, timedelta, date

CONFIG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'config.json')

# -----------------------------------------------------------------------------
# Carpeta base del proyecto: templates/ y static/ viven junto a este .py.
# -----------------------------------------------------------------------------
BASE_DIR = os.path.dirname(os.path.abspath(__file__))

import re as _re
from flask import (Flask, render_template, request, redirect, url_for, jsonify,
                   flash, Response, send_file)
# `g` va con alias, igual que `flask_session` más abajo: con una letra sola, el
# primer `for g in gauges:` de cualquier función la taparía sin avisar.
from flask import g as flask_g
from flask_compress import Compress
import database
import config
import cotizacion
import psutil
from logutil import log


# =============================================================================
# METADATA DE LA PALETA — usada por la página Settings para renderizar las tablas
# =============================================================================
# Orden y textos siguen la tabla de docs/CONTEXT_FRONTEND.md.
# Las claves coinciden con las de cfg.paleta_light / cfg.paleta_dark.
PALETA_META = [
    ("acento",         "Acento",            "Botones primarios, links, focus ring"),
    ("acento-oscuro",  "Acento oscuro",     "Hover de botones, fondo nav"),
    ("fondo",          "Fondo",             "Fondo general"),
    ("superficie",     "Superficie",        "Tarjetas, inputs, modales"),
    ("texto",          "Texto",             "Texto principal"),
    ("texto-muted",    "Texto muted",       "Texto secundario"),
    ("texto-invertido","Texto invertido",   "Texto sobre botones de color (acento, peligro, éxito)"),
    ("borde",          "Borde",             "Bordes, separadores"),
    ("exito",          "Éxito",             "Ingresos, OK, semáforo verde"),
    ("alerta",         "Alerta",            "Pendiente, advertencia"),
    ("peligro",        "Peligro",           "Eliminar, error, saldo negativo"),
    ("exito-suave",    "Éxito suave",       "Fondo badge OK"),
    ("alerta-suave",   "Alerta suave",      "Fondo badge alerta"),
    ("peligro-suave",  "Peligro suave",     "Fondo badge error"),
    ("persona-elias",  "Persona — Elías",   "Identificador visual Elías"),
    ("persona-mari",   "Persona — Mari",    "Identificador visual Mari"),
    ("persona-leon",   "Persona — León",    "Identificador visual León (rutina, lactancia)"),
    ("moneda-ars",     "Moneda — AR$",      "Badge AR$, gauge total ARS"),
    ("moneda-usd",     "Moneda — USD",      "Badge USD, gauge total USD"),
    ("deco-1",         "Deco 1",            "Barra de título (header)"),
    ("deco-2",         "Deco 2",            "Barra de navegación"),
    ("deco-3",         "Deco 3",            "Separadores, iconos secundarios"),
    ("deco-4",         "Deco 4",            "Hover backgrounds, divisores ligeros"),
]

_HEX_RE = _re.compile(r'^#[0-9a-fA-F]{6}$')


# =============================================================================
# MÓDULO CALENDARIO — constantes y helpers de fecha/estado
# Propósito: tareas del hogar recurrentes (actividades). La capa de datos pura
# vive en database.py (tablas actividades / actividades_historial); acá vive
# el cálculo de próxima fecha y estado (vencida/próxima/al día), a propósito
# fuera de database.py (ver docs/CONTEXT_DB.md).
# =============================================================================

CAL_AREAS = {
    'auto':       ('Auto',       '🚗'),
    'casa':       ('Casa',       '🏠'),
    'salud':      ('Salud',      '🩺'),
    'documentos': ('Documentos', '📄'),
    'mascotas':   ('Mascotas',   '🐾'),
    'finanzas':   ('Finanzas',   '💳'),
    'hogar':      ('Hogar',      '🔧'),
}
CAL_RESPONSABLES = {'familia': 'Familia', 'elias': 'Elías', 'mari': 'Mari'}
CAL_UNIDADES = ('dias', 'semanas', 'meses', 'anios')


def _act_sumar_intervalo(fecha, n, unidad):
    """Suma n unidades (dias|semanas|meses|anios) a una fecha `date`.

    Para meses/años: si el día no existe en el mes destino, clampea al
    último día de ese mes (ej. 31-ene +1 mes → 28/29-feb)."""
    import calendar

    if unidad == 'dias':
        return fecha + timedelta(days=n)
    if unidad == 'semanas':
        return fecha + timedelta(weeks=n)

    if unidad == 'meses':
        total_meses = (fecha.month - 1) + n
        anio  = fecha.year + total_meses // 12
        mes   = total_meses % 12 + 1
    elif unidad == 'anios':
        anio = fecha.year + n
        mes  = fecha.month
    else:
        raise ValueError(f"Unidad de intervalo inválida: {unidad}")

    ultimo_dia = calendar.monthrange(anio, mes)[1]
    dia = min(fecha.day, ultimo_dia)
    return fecha.replace(year=anio, month=mes, day=dia)


def _act_proxima_fecha(act):
    """Calcula la próxima fecha (date) de una actividad, o None si no aplica.

    Prioridad:
      1. proxima_manual → esa fecha (fija, para únicas o override manual).
      2. recurrente y ultima → ultima + intervalo.
      3. ultima (no recurrente, sin próxima manual) → esa fecha.
      4. Ninguno de los anteriores → None.
    """
    proxima_manual = act.get('proxima_manual')
    if proxima_manual:
        return datetime.strptime(str(proxima_manual), '%Y-%m-%d').date()

    ultima = act.get('ultima')
    if act.get('recurrente') and ultima:
        fecha_ultima = datetime.strptime(str(ultima), '%Y-%m-%d').date()
        n = act.get('intervalo_n')
        u = act.get('intervalo_u')
        if n and u:
            return _act_sumar_intervalo(fecha_ultima, int(n), u)
        return fecha_ultima

    if ultima:
        return datetime.strptime(str(ultima), '%Y-%m-%d').date()

    return None


def _act_estado(act):
    """Estado de una actividad: 'terminada' | 'vencida' | 'proxima' | 'aldia'."""
    from datetime import date

    if act.get('terminada'):
        return 'terminada'

    proxima = _act_proxima_fecha(act)
    if proxima is None:
        return 'aldia'

    dias = (proxima - date.today()).days
    if dias < 0:
        return 'vencida'
    if act.get('avisar') and dias <= int(act.get('lead_dias') or 0):
        return 'proxima'
    return 'aldia'


def _act_enriquecer(row):
    """Convierte una fila de `actividades` en dict serializable JSON,
    agregando proxima_fecha (ISO|None), estado y dias_restantes (int|None)."""
    from datetime import date

    act = dict(row)
    proxima = _act_proxima_fecha(act)
    dias_restantes = (proxima - date.today()).days if proxima is not None else None

    act['proxima_fecha']  = proxima.isoformat() if proxima is not None else None
    act['estado']         = _act_estado(act)
    act['dias_restantes'] = dias_restantes
    return act


def _act_payload():
    """Payload completo del módulo Calendario: actividades enriquecidas + historial.

    Usado por GET /api/actividades y por TODAS las mutaciones (el cliente
    re-renderiza todo con la respuesta fresca)."""
    actividades = [_act_enriquecer(a) for a in database.obtener_actividades()]
    historial = [
        {'actividad_id': h['actividad_id'], 'fecha_hecha': h['fecha_hecha']}
        for h in database.obtener_historial()
    ]
    return {'actividades': actividades, 'historial': historial}


def _home_calendario_payload():
    """Proyección de _act_payload() para la tarjeta Calendario del Inicio
    (mini mes con puntitos + lista de pendientes, 100% server-render).

    JAMÁS recalcula estado/próxima fecha: _act_enriquecer/_act_estado son la
    única fuente. Devuelve:
      - mes_nombre: 'Julio 2026' (es-AR, como fmtMesAnio del módulo).
      - hoy: día del mes (int).
      - semanas: monthdayscalendar del mes actual (lunes primero, 0 = celda
        vacía) — mismo arranque de semana que la grilla de /calendario.
      - dias: {dia_int: [estados]} — espejo de mapaPorDia() + dotsDelDia()
        de calendario.js: próxima fecha de actividades activas (estado
        vencida|proxima|aldia) + 'hecha' del historial; por día se dedupe
        con prioridad vencida → proxima → hecha → aldia y tope de 3 puntos.
      - pendientes: no terminadas con estado vencida|proxima, vencidas
        primero y luego proxima_fecha asc (mismo orden que renderAgenda),
        cap 6. Ítems: id, nombre, estado, proxima_fecha, dias_restantes."""
    import calendar as _calendar   # alias: no pisar la función de ruta `calendario`
    from datetime import date

    hoy = date.today()
    datos = _act_payload()
    prefijo_mes = hoy.strftime('%Y-%m')

    crudos = {}   # dia_int → [estados sin dedup]
    def _sumar(iso, estado):
        if iso and str(iso)[:7] == prefijo_mes:
            crudos.setdefault(int(str(iso)[8:10]), []).append(estado)

    pendientes = []
    for a in datos['actividades']:
        if a.get('terminada'):
            continue
        if a.get('proxima_fecha'):
            _sumar(a['proxima_fecha'], a['estado'])
        if a['estado'] in ('vencida', 'proxima'):
            pendientes.append({
                'id':             a['id'],
                'nombre':         a['nombre'],
                'estado':         a['estado'],
                'proxima_fecha':  a['proxima_fecha'],
                'dias_restantes': a['dias_restantes'],
            })
    for h in datos['historial']:
        _sumar(h.get('fecha_hecha'), 'hecha')

    ORDEN_PUNTOS = ('vencida', 'proxima', 'hecha', 'aldia')
    dias = {d: [e for e in ORDEN_PUNTOS if e in ests][:3]
            for d, ests in crudos.items()}

    pendientes.sort(key=lambda p: (0 if p['estado'] == 'vencida' else 1,
                                   p['proxima_fecha'] or ''))
    pendientes = pendientes[:6]

    MESES_ES = ['Enero', 'Febrero', 'Marzo', 'Abril', 'Mayo', 'Junio',
                'Julio', 'Agosto', 'Septiembre', 'Octubre', 'Noviembre', 'Diciembre']
    return {
        'mes_nombre': f"{MESES_ES[hoy.month - 1]} {hoy.year}",
        'hoy':        hoy.day,
        'semanas':    _calendar.Calendar(firstweekday=0).monthdayscalendar(hoy.year, hoy.month),
        'dias':       dias,
        'pendientes': pendientes,
    }


# =============================================================================
# MÓDULO LACTANCIA — constantes y helpers de vencimiento/estado
# Propósito: banco de leche materna (partidas de freezer y heladera). La capa
# de datos pura vive en database.py (tabla lactancia_partidas); acá vive el
# cálculo de vencimiento y estado (disponible / vence pronto / vencida), a
# propósito fuera de database.py, igual que el módulo Calendario. Vencimiento
# y estado NUNCA se almacenan: cambiar un parámetro en Settings recalcula
# todo al refrescar (mismo comportamiento que el Excel que reemplaza).
# =============================================================================

LAC_UBICACIONES = ('freezer', 'heladera')
LAC_MOTIVOS_CIERRE = ('usada', 'descartada', 'trasladada')


# Los parámetros que la usuaria ajusta desde el panel "Ajustes" de /lactancia.
# Numéricos y booleanos van por separado porque castean distinto: en los
# numéricos un 0 es un valor válido (combinar_min_horas = 0 significa "no me
# lo verifiques"), así que nunca se decide por verdadero/falso.
LAC_PARAMS_NUM = (
    ('freezer_meses',            'lactancia_freezer_meses'),
    ('heladera_horas',           'lactancia_heladera_horas'),
    ('descongelada_horas',       'lactancia_descongelada_horas'),
    ('aviso_freezer_dias',       'lactancia_aviso_freezer_dias'),
    ('aviso_heladera_horas',     'lactancia_aviso_heladera_horas'),
    ('aviso_descongelada_horas', 'lactancia_aviso_descongelada_horas'),
    ('freezar_hasta_horas',      'lactancia_freezar_hasta_horas'),
    ('combinar_min_horas',       'lactancia_combinar_min_horas'),
    ('bolsa_capacidad_ml',       'lactancia_bolsa_capacidad_ml'),
)

LAC_PARAMS_BOOL = (
    ('bolsa_capacidad_activa', 'lactancia_bolsa_capacidad_activa'),
    ('pedir_confirmacion',     'lactancia_pedir_confirmacion'),
)


def _lac_params(cfg=None):
    """Devuelve los parámetros de conservación/aviso del módulo con claves
    cortas (las que viajan al front dentro de `params`). Si un valor viene
    corrupto en config.json, cae al DEFAULT."""
    if cfg is None:
        cfg = config.cargar_config(CONFIG_FILE)
    params = {}
    for corta, clave in LAC_PARAMS_NUM:
        try:
            params[corta] = int(cfg.get(clave, config.DEFAULTS[clave]))
        except (TypeError, ValueError):
            params[corta] = config.DEFAULTS[clave]
    for corta, clave in LAC_PARAMS_BOOL:
        valor = cfg.get(clave, config.DEFAULTS[clave])
        params[corta] = bool(valor)
    return params


def _lac_extraccion_dt(p):
    """Momento real de extracción (datetime): `fecha_extraccion` +
    `hora_extraccion`. Sin hora (solo filas legacy: alta y editar la exigen),
    cae a las 00:00 de ese día — el fallback conservador: nunca le regala
    vida útil a la leche."""
    fecha = datetime.strptime(str(p['fecha_extraccion']), '%Y-%m-%d')
    hora = (p.get('hora_extraccion') or '').strip()
    if hora:
        h, m = hora.split(':')
        return fecha.replace(hour=int(h), minute=int(m))
    return fecha


def _lac_vencimiento(p, params):
    """Vencimiento (datetime) de una partida, SIEMPRE desde la extracción
    real (la leche se degrada desde que se extrae, no desde que se carga en
    la app — issue #48; `cargada` queda como metadato de auditoría).

    Freezer: extracción + N meses (clamp fin de mes vía _act_sumar_intervalo),
    al fin del día (23:59:59): la partida es usable el día que vence, igual
    que el Excel (HOY() > vencimiento). Heladera: extracción (fecha + hora) +
    N horas — corre por timestamp, así que cruza medianoche sin caso
    especial."""
    from datetime import time
    if p['ubicacion'] == 'freezer':
        extraccion = datetime.strptime(str(p['fecha_extraccion']), '%Y-%m-%d').date()
        venc_dia = _act_sumar_intervalo(extraccion, params['freezer_meses'], 'meses')
        return datetime.combine(venc_dia, time(23, 59, 59))
    # Leche descongelada (bajada del freezer): la vida útil corre desde que se
    # baja (`cargada`), no desde la extracción, que puede ser de hace meses.
    if p.get('tipo') == 'descongelada':
        return datetime.fromisoformat(p['cargada']) + timedelta(hours=params['descongelada_horas'])
    return _lac_extraccion_dt(p) + timedelta(hours=params['heladera_horas'])


def _lac_estado(p, params, ahora):
    """Estado de una partida, en cascada (mismo espíritu que el Excel):
    cierre manual (usada/descartada/trasladada) > vencida > vence_pronto >
    disponible (freezer) | en_heladera (heladera).

    El jardín NO es un estado: es la marca `en_jardin`, que vale en las DOS
    ubicaciones —la bolsita puede estar de back up en el freezer del jardín o ya
    descongelada en la heladera de allá, que es lo que pasa el día que León se
    va con una bolsita bajada acá— y que la pantalla dibuja SIEMPRE como una
    etiqueta 🏫 aparte de esta pastilla.

    Antes también era un estado, y eso hacía que la misma bolsita se viera de
    dos formas distintas según el día: si un aviso de vencimiento le ganaba en
    la cascada, el jardín pasaba a decirse con la etiqueta; si no, con la
    pastilla. Y encima, mientras la pastilla decía "En el jardín", dejaba de
    decir lo único que solo ella puede decir: si a esa leche le queda tiempo o
    no. Un dato, un lugar: acá el estado, en la etiqueta el dónde."""
    if p.get('motivo_cierre'):
        return p['motivo_cierre']
    venc = _lac_vencimiento(p, params)
    if ahora > venc:
        return 'vencida'
    if p['ubicacion'] == 'freezer':
        dias = (venc.date() - ahora.date()).days
        return 'vence_pronto' if dias <= params['aviso_freezer_dias'] else 'disponible'
    horas = (venc - ahora).total_seconds() / 3600
    umbral = (params['aviso_descongelada_horas'] if p.get('tipo') == 'descongelada'
              else params['aviso_heladera_horas'])
    return 'vence_pronto' if horas <= umbral else 'en_heladera'


def _lac_horas_en_heladera(p, ahora):
    """Horas transcurridas desde que la leche entró a la heladera. Para leche
    fresca es desde la extracción (issue #48); para la descongelada, desde que
    se bajó del freezer (`cargada`), que es cuando arranca su vida útil."""
    base = (datetime.fromisoformat(p['cargada']) if p.get('tipo') == 'descongelada'
            else _lac_extraccion_dt(p))
    return (ahora - base).total_seconds() / 3600


def _lac_freezable(p, params, ahora):
    """True si una partida de heladera todavía puede pasar al freezer: debe
    estar abierta, no vencida y NO ser leche descongelada (la que ya estuvo
    congelada no se vuelve a congelar). Sin tope de antigüedad — el usuario
    decide caso a caso (ver `_lac_freezar_reciente` para el default del check)."""
    if p['ubicacion'] != 'heladera' or p.get('motivo_cierre') or p.get('tipo') == 'descongelada':
        return False
    return _lac_estado(p, params, ahora) != 'vencida'


def _lac_freezar_reciente(p, params, ahora):
    """True si la partida lleva menos de `freezar_hasta_horas` en la heladera.
    Solo define si el checkbox arranca tildado por defecto — no bloquea nada,
    una partida más vieja sigue siendo freezable si el usuario la tilda."""
    return _lac_horas_en_heladera(p, ahora) < params['freezar_hasta_horas']


def _lac_enriquecer(row, params, ahora):
    """Convierte una fila de `lactancia_partidas` en dict serializable JSON,
    agregando vencimiento (ISO), estado, dias_restantes (solo freezer) y
    horas_restantes + horas_en_heladera + freezable + freezar_reciente (solo
    heladera). Los textos relativos ("vence en 5 h") los arma el JS."""
    p = dict(row)
    venc = _lac_vencimiento(p, params)
    p['vencimiento'] = venc.isoformat(timespec='seconds')
    p['estado'] = _lac_estado(p, params, ahora)
    # Las filas viejas (previas a la columna) traen NULL: el front espera un
    # booleano firme para decidir si dibuja la etiqueta del jardín.
    p['en_jardin'] = bool(p.get('en_jardin'))
    if p['ubicacion'] == 'freezer':
        p['dias_restantes'] = (venc.date() - ahora.date()).days
        p['horas_restantes'] = None
    else:
        p['dias_restantes'] = None
        p['horas_restantes'] = int((venc - ahora).total_seconds() // 3600)
        p['horas_en_heladera'] = int(_lac_horas_en_heladera(p, ahora))
        p['freezable'] = _lac_freezable(p, params, ahora)
        p['freezar_reciente'] = _lac_freezar_reciente(p, params, ahora)
    return p


def _lac_payload():
    """Payload completo del módulo Lactancia: listas FIFO + historial +
    tablero + params + badge. Usado por GET /lactancia, GET /api/lactancia y
    TODAS las mutaciones (el cliente re-renderiza todo con datos frescos).

    FIFO = vencimiento ascendente; desempate freezer por hora de extracción y
    luego id (dos extracciones el mismo día salen en orden). La heladera va
    SEPARADA de los totales de freezer, igual que el Excel."""
    params = _lac_params()
    ahora = datetime.now()
    partidas = [_lac_enriquecer(f, params, ahora)
                for f in database.obtener_partidas_lactancia()]

    abiertas = [p for p in partidas if not p['motivo_cierre']]
    freezer = sorted((p for p in abiertas if p['ubicacion'] == 'freezer'),
                     key=lambda p: (p['vencimiento'], p['hora_extraccion'] or '', p['id']))
    heladera = sorted((p for p in abiertas if p['ubicacion'] == 'heladera'),
                      key=lambda p: (p['vencimiento'], p['id']))
    historial = sorted((p for p in partidas if p['motivo_cierre']),
                       key=lambda p: (p['fecha_cierre'] or '', p['id']), reverse=True)

    # "Usables" = disponible + vence_pronto (las vencidas NO suman al stock). La
    # del jardín cuenta igual: es leche sana de León, solo que guardada allá —
    # y como el jardín es una marca y no un estado, ya viene contada acá.
    usables = [p for p in freezer if p['estado'] in ('disponible', 'vence_pronto')]
    heladera_vigente = [p for p in heladera if p['estado'] in ('en_heladera', 'vence_pronto')]

    # KPIs de ciclo de vida. Se calculan sobre TODAS las partidas (abiertas +
    # historial). La producción ("litros de amor") cuenta SOLO las 'fresca':
    # cada extracción entra una vez como fresca; la 'congelada' y la
    # 'descongelada' son la MISMA leche movida, no producción nueva (si no,
    # se contaría 2-3 veces al freezar y descongelar).
    usadas = [p for p in partidas if p['motivo_cierre'] == 'usada']
    # Desperdicio = todo lo descartado + lo que sobró en bolsas usadas con
    # consumo real anotado (sin anotar → no se puede saber, no suma).
    desperdicio_ml = (
        sum(p['volumen_ml'] for p in partidas if p['motivo_cierre'] == 'descartada')
        + sum(p['volumen_ml'] - p['consumido_ml'] for p in usadas if p.get('consumido_ml') is not None)
    )
    # Tamaño sugerido de bolsita: promedio de lo que León realmente tomó en las
    # bolsas con consumo anotado. Se auto-ajusta con cada dato nuevo (ej. de la
    # maestra). Sin datos todavía → None (el front muestra "según consumo").
    con_consumo = [p['consumido_ml'] for p in usadas if p.get('consumido_ml') is not None]
    bolsa_sugerida_ml = round(sum(con_consumo) / len(con_consumo)) if con_consumo else None
    # Días de stock: stock usable del freezer / consumo diario promedio de la
    # última semana (promedio móvil de 7 días). Sin consumo en la ventana → None
    # (todavía no se puede estimar; empieza cuando León tome de las bolsitas).
    def _fecha_cierre(p):
        try:
            return datetime.strptime(str(p['fecha_cierre']), '%Y-%m-%d').date()
        except (TypeError, ValueError):
            return None
    ventana = ahora.date() - timedelta(days=6)
    consumo_semana = sum(_lac_consumido(p) for p in usadas
                         if _fecha_cierre(p) and _fecha_cierre(p) >= ventana)
    # El stock total (y para cuántos días alcanza) se mide sobre TODA la leche
    # que León tiene para tomar: freezer + heladera + la que está de back up en
    # el jardín — el jardín no es una ubicación aparte, es una marca sobre esas
    # dos, así que ya viene contada acá. El resto del tablero sigue separando
    # freezer y heladera (son stocks de naturaleza distinta); estos dos KPI son
    # la excepción a propósito.
    stock_usable_ml = (sum(p['volumen_ml'] for p in usables)
                       + sum(p['volumen_ml'] for p in heladera_vigente))
    dias_stock = int(stock_usable_ml / (consumo_semana / 7)) if consumo_semana else None

    tablero = {
        'freezer_bolsas':        len(usables),
        'freezer_ml':            sum(p['volumen_ml'] for p in usables),
        'freezer_vence_pronto':  sum(1 for p in freezer if p['estado'] == 'vence_pronto'),
        'freezer_vencidas':      sum(1 for p in freezer if p['estado'] == 'vencida'),
        'freezer_proximo_venc':  min((p['vencimiento'] for p in usables), default=None),
        # Lo que está en el jardín, esté congelado allá o ya descongelado en su
        # heladera (ya viene contado arriba, en el freezer o en la heladera
        # según corresponda; se muestra aparte para saber qué NO hay en casa).
        'jardin_bolsas':         sum(1 for p in usables + heladera_vigente if p['en_jardin']),
        'jardin_ml':             sum(p['volumen_ml'] for p in usables + heladera_vigente
                                     if p['en_jardin']),
        # Las trasladadas no cuentan como usadas ni descartadas: la leche
        # sigue existiendo, solo cambió de ubicación.
        'usadas_total':          sum(1 for p in partidas if p['motivo_cierre'] == 'usada'),
        'descartadas_total':     sum(1 for p in partidas if p['motivo_cierre'] == 'descartada'),
        'heladera_bolsas':       len(heladera_vigente),
        'heladera_ml':           sum(p['volumen_ml'] for p in heladera_vigente),
        'heladera_proximo_venc': min((p['vencimiento'] for p in heladera_vigente), default=None),
        # De lo vigente en heladera, cuánto es leche descongelada (bajada del
        # freezer) vs fresca — para diferenciar los dos tipos en la vista.
        'heladera_descongelada_ml': sum(p['volumen_ml'] for p in heladera_vigente
                                        if p.get('tipo') == 'descongelada'),
        'heladera_fresca_ml':       sum(p['volumen_ml'] for p in heladera_vigente
                                        if p.get('tipo') != 'descongelada'),
        # KPIs de ciclo de vida (totales históricos; los cortes por mes de
        # vida de León y los promedios móviles se agregan en el front).
        'producido_ml':          sum(p['volumen_ml'] for p in partidas if p.get('tipo') == 'fresca'),
        'descongelada_ml':       sum(p['volumen_ml'] for p in partidas if p.get('tipo') == 'descongelada'),
        'consumida_ml':          sum(_lac_consumido(p) for p in usadas),
        # El desglose del KPI de arriba: DÓNDE tomó esa leche. La marca del
        # jardín queda congelada al cerrar la bolsita (después ya no se puede
        # tocar), así que dice dónde estaba la leche cuando León la tomó. Lo que
        # se usó antes de que la marca existiera cuenta como fuera del jardín:
        # es el único dato que hay. Los dos suman exactamente 'consumida_ml'.
        'consumida_jardin_ml':   sum(_lac_consumido(p) for p in usadas if p['en_jardin']),
        'consumida_fuera_ml':    sum(_lac_consumido(p) for p in usadas
                                     if not p['en_jardin']),
        'desperdicio_ml':        desperdicio_ml,
        'stock_total_bolsas':    len(usables) + len(heladera_vigente),
        'stock_total_ml':        stock_usable_ml,
        'dias_stock':            dias_stock,          # None = aún sin datos
        'bolsa_sugerida_ml':     bolsa_sugerida_ml,   # None = aún sin datos
    }
    badge = sum(1 for p in abiertas if p['estado'] in ('vencida', 'vence_pronto'))

    rec = _lac_recordatorio()
    recordatorio = {**rec, 'pendiente': _lac_recordatorio_pendiente(rec, ahora)}
    bebe = _lac_bebe(ahora=ahora)

    return {'freezer': freezer, 'heladera': heladera, 'historial': historial,
            'tablero': tablero, 'params': params, 'badge': badge,
            'recordatorio': recordatorio, 'bebe': bebe,
            'muestras': _lac_muestras(partidas, bebe),
            'consumos': _lac_consumos(partidas, bebe)}


def _home_lactancia_payload():
    """Proyección de _lac_payload() para la tarjeta Lactancia del Inicio:
    TODAS las partidas de heladera + la PRIMERA del freezer (FIFO: la que se
    consumiría a continuación). Solo recorta el payload completo — JAMÁS
    reimplementa vencimientos/estados (viven en los helpers _lac_*).

    `params` viaja también porque el form de alta del Inicio es el MISMO partial
    que el de /lactancia: necesita los tiempos para pintar el vencimiento en
    vivo mientras se carga."""
    datos = _lac_payload()
    return {'heladera': datos['heladera'],
            'freezer_primera': datos['freezer'][0] if datos['freezer'] else None,
            'params': datos['params']}


def _lac_parsear_volumen(valor):
    """Valida el volumen en ml: entero 1..2000 (las bolsas Lansinoh son de
    180 ml; el tope generoso cubre cualquier contenedor). Lanza ValueError."""
    try:
        volumen = int(str(valor if valor is not None else '').strip())
    except ValueError:
        raise ValueError("El volumen (ml) debe ser un número entero.")
    if not 1 <= volumen <= 2000:
        raise ValueError("El volumen debe estar entre 1 y 2000 ml.")
    return volumen


def _lac_parsear_extraccion(form):
    """Valida fecha (YYYY-MM-DD) y hora (HH:MM) de extracción. El momento
    combinado fecha+hora no puede ser futuro (es la base del vencimiento,
    issue #48). Devuelve (fecha, hora). Lanza ValueError."""
    fecha = (form.get('fecha_extraccion') or '').strip()
    try:
        datetime.strptime(fecha, '%Y-%m-%d')
    except ValueError:
        raise ValueError(f"Fecha de extracción inválida: {fecha}")
    hora = (form.get('hora_extraccion') or '').strip()
    try:
        datetime.strptime(hora, '%H:%M')
    except ValueError:
        raise ValueError(f"Hora de extracción inválida: {hora}")
    if datetime.fromisoformat(f"{fecha}T{hora}") > datetime.now():
        raise ValueError("La extracción (fecha + hora) no puede ser futura.")
    return fecha, hora


def _lac_parsear_fecha_cierre(valor):
    """'' o ausente → hoy. Si viene, valida YYYY-MM-DD no futura. Lanza ValueError."""
    from datetime import date
    valor = (valor or '').strip()
    if not valor:
        return date.today().isoformat()
    try:
        fecha_dt = datetime.strptime(valor, '%Y-%m-%d').date()
    except ValueError:
        raise ValueError(f"Fecha de cierre inválida: {valor}")
    if fecha_dt > date.today():
        raise ValueError("La fecha de cierre no puede ser futura.")
    return valor


def _lac_leer_form_alta(form):
    """Lee y valida el alta de una partida. Devuelve dict listo para
    database.agregar_partida_lactancia. Lanza ValueError.

    El flujo estándar es a heladera (toda extracción entra por ahí, con su
    fecha/hora de extracción — base del vencimiento en AMBAS ubicaciones,
    issue #48; el momento de carga lo pone el servidor en `cargada`, solo
    auditoría). Al freezar la combinación, la extracción más vieja define el
    vencimiento de freezer."""
    ubicacion = form.get('ubicacion', '')
    if ubicacion not in LAC_UBICACIONES:
        raise ValueError(f"Ubicación inválida: {ubicacion}")

    volumen_ml = _lac_parsear_volumen(form.get('volumen_ml'))
    notas = (form.get('notas') or '').strip()[:200]
    fecha, hora = _lac_parsear_extraccion(form)
    return dict(ubicacion=ubicacion, fecha_extraccion=fecha, hora_extraccion=hora,
                volumen_ml=volumen_ml, notas=notas)


def _lac_consumido(p):
    """Ml que León TOMÓ de una bolsita cerrada como 'usada'.

    Si se anotó cuánto tomó de verdad, va ese número; si no, se asume que tomó la
    bolsita entera. Vive acá afuera y no adentro de _lac_payload porque la misma
    regla la usan el KPI del tablero, la fuente del gráfico y la tabla día a día:
    escrita tres veces, algún día iban a decir tres cosas."""
    return p['consumido_ml'] if p.get('consumido_ml') is not None else p['volumen_ml']


def _lac_dia_de_vida(nac, dia):
    """(día de vida, mes de vida) de una fecha, o (None, None) sin nacimiento.

    El día del parto es el DÍA 1 y el MES 1 (así se cuenta en pediatría), y el
    mes cambia el mismo número de día de cada mes (14/05 → 14/06 = mes 2)."""
    if nac is None or dia < nac:
        return None, None
    meses = (dia.year - nac.year) * 12 + (dia.month - nac.month)
    if dia.day < nac.day:
        meses -= 1
    return (dia - nac).days + 1, max(meses, 0) + 1


def _lac_muestras(partidas=None, bebe=None):
    """Una fila por EXTRACCIÓN REAL: la materia prima del gráfico del Resumen.

    Cada fila es una vez que se sacó leche: cuándo (fecha, hora y día de la
    semana), cuánta, y qué edad tenía el bebé ese día. Con esa lista el
    navegador puede cruzar cualquier par de variables —hora contra volumen, día
    de la semana contra cantidad, lo que sea— sin volver a preguntarle nada al
    servidor: cambiar de eje no es un pedido más, es reagrupar lo que ya tiene.

    Cuenta SOLO la leche FRESCA, el mismo criterio de _lac_dia_a_dia. Una bolsa
    freezada (varias de heladera combinadas en una) o una bajada a descongelar
    es la MISMA leche cambiando de lugar: si se contara otra vez, los mismos
    mililitros aparecerían dos y tres veces y el gráfico mentiría.

    Una bolsita ya usada o descartada SÍ cuenta: esa extracción existió igual, y
    acá se mira lo que se produjo, no lo que queda guardado.

    Sin fecha de nacimiento cargada, dia_vida y mes_vida quedan en None (la
    pantalla deshabilita esos ejes; nada se rompe). Lo mismo con la hora: la
    app la pide siempre, pero en la base puede faltar.
    """
    if partidas is None:
        partidas = database.obtener_partidas_lactancia()
    if bebe is None:
        bebe = _lac_bebe()
    try:
        nac = datetime.strptime(bebe['fecha_nacimiento'], '%Y-%m-%d').date()
    except ValueError:
        nac = None

    muestras = []
    for fila in partidas:
        p = dict(fila)
        if (p.get('tipo') or 'fresca') != 'fresca':
            continue
        try:
            dia = datetime.strptime(str(p['fecha_extraccion']), '%Y-%m-%d').date()
        except (TypeError, ValueError):
            continue
        dia_vida, mes_vida = _lac_dia_de_vida(nac, dia)
        muestras.append({
            'id':         p['id'],
            'fecha':      dia.isoformat(),
            'hora':       (p.get('hora_extraccion') or '').strip() or None,
            'ml':         p['volumen_ml'],
            'dia_vida':   dia_vida,
            'mes_vida':   mes_vida,
            'dia_semana': dia.weekday(),      # 0 = lunes … 6 = domingo
        })
    return muestras


def _lac_consumos(partidas=None, bebe=None):
    """Una fila por BOLSITA QUE TOMÓ León: la otra materia prima del gráfico.

    Hermana de _lac_muestras, y con los MISMOS nombres de campo a propósito: así
    los ejes horizontales (fecha, día de la semana, día de vida…) sirven para las
    dos listas sin una línea extra. Lo único que se agrega es `en_jardin`, que es
    lo que después permite separar lo que tomó en el jardín de lo que tomó en
    casa.

    La fecha es la del CIERRE —el día en que se marcó la bolsita como usada—, no
    la de extracción: acá la pregunta es cuándo TOMÓ, no cuándo se sacó. Es el
    mismo criterio que usa _lac_dia_a_dia.

    Solo cuentan las 'usada'. Una descartada se tiró y una trasladada apenas
    cambió de lugar: ninguna de las dos se la tomó nadie. Y al revés que en
    _lac_muestras, acá NO se filtra por tipo: una bolsita se usa una sola vez, no
    hay forma de contar dos veces los mismos mililitros.

    `hora` viaja siempre en None: el cierre guarda el día y nada más. La pantalla
    lo sabe y deshabilita los ejes por hora cuando se mira lo tomado.
    """
    if partidas is None:
        partidas = database.obtener_partidas_lactancia()
    if bebe is None:
        bebe = _lac_bebe()
    try:
        nac = datetime.strptime(bebe['fecha_nacimiento'], '%Y-%m-%d').date()
    except ValueError:
        nac = None

    consumos = []
    for fila in partidas:
        p = dict(fila)
        if p.get('motivo_cierre') != 'usada':
            continue
        try:
            dia = datetime.strptime(str(p['fecha_cierre']), '%Y-%m-%d').date()
        except (TypeError, ValueError):
            continue
        dia_vida, mes_vida = _lac_dia_de_vida(nac, dia)
        consumos.append({
            'id':         p['id'],
            'fecha':      dia.isoformat(),
            'hora':       None,
            'ml':         _lac_consumido(p),
            'en_jardin':  bool(p.get('en_jardin')),
            'dia_vida':   dia_vida,
            'mes_vida':   mes_vida,
            'dia_semana': dia.weekday(),      # 0 = lunes … 6 = domingo
        })
    return consumos


def _lac_dia_a_dia(hoy=None):
    """Un renglón por cada día de vida del bebé: qué se extrajo y qué tomó.

    Es la base de la descarga. Cada renglón mira el día completo:
      - ml extraídos: lo que se sacó ESE día. Solo cuenta la leche FRESCA: una
        bolsa combinada (freezada) o una bajada a descongelar es la MISMA leche
        cambiando de lugar, contarla otra vez la duplicaría.
      - ml tomados: lo de las bolsitas marcadas "usada" ese día. Si se anotó
        cuánto tomó de verdad, va ese número; si no, lo que tenía la bolsita
        (mismo criterio que la tarjeta "Consumida por" del Resumen).
      - ml descartados: lo de las bolsitas tiradas ese día.

    Sin fecha de nacimiento cargada la tabla igual sale: arranca en el primer
    movimiento y las columnas de día/mes de vida quedan vacías."""
    from datetime import date
    if hoy is None:
        hoy = date.today()
    partidas = [dict(f) for f in database.obtener_partidas_lactancia()]
    bebe = _lac_bebe()
    try:
        nac = datetime.strptime(bebe['fecha_nacimiento'], '%Y-%m-%d').date()
    except (TypeError, ValueError):
        nac = None

    def _fecha(valor):
        try:
            return datetime.strptime(str(valor), '%Y-%m-%d').date()
        except (TypeError, ValueError):
            return None

    extraido, tomado, descartado = {}, {}, {}
    movimientos = []
    for p in partidas:
        f_ex = _fecha(p['fecha_extraccion'])
        if f_ex:
            movimientos.append(f_ex)
            if (p.get('tipo') or 'fresca') == 'fresca':
                extraido[f_ex] = extraido.get(f_ex, 0) + p['volumen_ml']
        f_ci = _fecha(p.get('fecha_cierre'))
        if f_ci:
            movimientos.append(f_ci)
            if p.get('motivo_cierre') == 'usada':
                tomado[f_ci] = tomado.get(f_ci, 0) + _lac_consumido(p)
            elif p.get('motivo_cierre') == 'descartada':
                descartado[f_ci] = descartado.get(f_ci, 0) + p['volumen_ml']

    candidatas = [d for d in [nac] + movimientos if d is not None]
    desde = min(candidatas) if candidatas else hoy
    hasta = max([hoy] + movimientos) if movimientos else hoy

    filas = []
    dia = desde
    while dia <= hasta:
        dia_vida, mes_vida = _lac_dia_de_vida(nac, dia)
        filas.append({
            'fecha': dia.isoformat(),
            'dia_vida': dia_vida,
            'mes_vida': mes_vida,
            'extraido_ml': extraido.get(dia, 0),
            'tomado_ml': tomado.get(dia, 0),
            'descartado_ml': descartado.get(dia, 0),
        })
        dia += timedelta(days=1)

    return {
        'filas': filas,
        'bebe': bebe,
        'desde': desde.isoformat(),
        'hasta': hasta.isoformat(),
        'totales': {
            'extraido_ml': sum(f['extraido_ml'] for f in filas),
            'tomado_ml': sum(f['tomado_ml'] for f in filas),
            'descartado_ml': sum(f['descartado_ml'] for f in filas),
        },
    }


def _horas_texto(horas):
    """Horas (float) → texto corto para un mensaje: '40 min', '2 h', '2 h 20 min'.
    Se usa en el aviso de cuánto le falta a una partida para poder combinarse."""
    minutos = max(1, int(round(horas * 60)))
    h, m = divmod(minutos, 60)
    if not h:
        return f"{m} min"
    return f"{h} h" if not m else f"{h} h {m} min"


def _lac_validar_capacidad(volumen_ml, params):
    """Si la capacidad de bolsita está activada, no deja pasar un volumen que
    no entre en una bolsita. Es un tope declarado por la usuaria en Ajustes,
    no una regla sanitaria: apagado por defecto. Lanza ValueError."""
    if not params.get('bolsa_capacidad_activa'):
        return
    tope = params['bolsa_capacidad_ml']
    if volumen_ml > tope:
        raise ValueError(
            f"Son {volumen_ml} ml y tus bolsitas son de {tope} ml. "
            "Cambiá la capacidad en Ajustes o repartilo en varias bolsitas.")


# =============================================================================
# NOTIFICACIONES — EL ESTÁNDAR DE NÚCLEO PARA AVISAR
# =============================================================================
#
# ⚠ ESTE DOMINIO ES DE NÚCLEO, NO DE UN MÓDULO. Que hoy los únicos providers
# sean los de Lactancia es un dato de hoy, no la arquitectura: mañana avisa
# Gastos, Rutina, o un módulo que todavía no existe. TODOS avisan por acá, con
# el mismo contrato, el mismo canal y el mismo código. Un módulo NO escribe su
# propia campana ni su propio badge — escribe un provider y lo registra.
#
# (Antes cada módulo tenía su badge propio, `lac_badge`, y había que tocar el
# header cada vez que uno quería avisar algo. Se eliminó por eso.)
#
# UN PROVIDER es una función sin argumentos que devuelve una lista de ítems con
# el contrato CERRADO de 7 claves: modulo, modulo_nombre, icono, titulo,
# detalle, url, severidad.
#
# PARA SUMAR UNO, el procedimiento completo está en
# docs/CONTEXT_NOTIFICATIONS.md §3. En resumen: escribir `_notif_<modulo>()`,
# agregarlo a NOTIF_PROVIDERS (campana) y —solo si de verdad amerita despertar
# a alguien— a PUSH_AVISOS (teléfono). Nada más: ni la ruta, ni el context
# processor, ni el frontend se tocan.
#
# LAS DOS REGLAS QUE MÁS SE ROMPEN (§4 del doc):
#
#   1. EL `titulo` ES LA IDENTIDAD DEL AVISO Y TIENE QUE SER ESTABLE. El push
#      deduplica por (provider, severidad, titulo). Un título con un número
#      adentro —"3 tareas pendientes", "Vence el 12/05"— genera una clave nueva
#      cada vez que ese número cambia, y eso es un teléfono sonando de nuevo
#      por lo mismo. Lo que cambia va en `detalle`, que no entra en ninguna
#      clave ni viaja en el push.
#
#   2. EL PROVIDER TIENE QUE SER BARATO. Corre en CADA render de CADA página
#      (el context processor `inject_notif_badge`) y además cada 10 minutos en
#      el hilo de push. Una query pesada o una API externa sin caché se paga en
#      todas las pantallas de la app.
#
# Un provider roto NUNCA tumba la campana: `_notificaciones()` lo aísla con un
# try/except propio y lo loguea con AVISO.
# =============================================================================

def _notif_lactancia():
    """Provider de notificaciones del módulo Lactancia: 1 ítem por partida
    ABIERTA (sin motivo_cierre) cuyo estado sea 'vencida' o 'vence_pronto'.
    Reusa _lac_params()/_lac_enriquecer() tal cual — el cálculo de
    vencimiento/estado vive únicamente en los helpers _lac_* (NUNCA se
    reimplementa acá). Orden interno: vencidas primero, luego por vencer;
    dentro de cada grupo, por vencimiento ascendente."""
    params = _lac_params()
    ahora = datetime.now()
    partidas = [_lac_enriquecer(f, params, ahora)
                for f in database.obtener_partidas_lactancia()
                if not f['motivo_cierre']]
    relevantes = [p for p in partidas if p['estado'] in ('vencida', 'vence_pronto')]
    relevantes.sort(key=lambda p: (0 if p['estado'] == 'vencida' else 1, p['vencimiento']))

    def _dias_texto(n):
        return f"{n} día" if n == 1 else f"{n} días"

    items = []
    for p in relevantes:
        vencida = p['estado'] == 'vencida'
        if p['ubicacion'] == 'freezer':
            dias = abs(p['dias_restantes'])
            if vencida:
                tiempo = 'venció hoy' if dias == 0 else f'venció hace {_dias_texto(dias)}'
            else:
                tiempo = 'vence hoy' if dias == 0 else f'vence en {_dias_texto(dias)}'
            # Si está de back up en el jardín, avisarlo: hay que ir a buscarla
            # allá, no está en casa.
            ubicacion_txt = 'Freezer del jardín 🏫' if p['en_jardin'] else 'Freezer'
        else:
            tiempo = 'venció' if vencida else f"vence en {p['horas_restantes']} h"
            ubicacion_txt = 'Heladera del jardín 🏫' if p['en_jardin'] else 'Heladera'
        items.append({
            'modulo':        'lactancia',
            'modulo_nombre': 'Lactancia',
            'icono':         '🍼',
            'titulo':        'Partida vencida' if vencida else 'Partida por vencer',
            'detalle':       f"{ubicacion_txt} · {p['volumen_ml']} ml · {tiempo}",
            'url':           '/lactancia',
            'severidad':     'peligro' if vencida else 'alerta',
        })
    return items


def _lac_recordatorio(cfg=None):
    """Config del recordatorio nocturno de "bajar bolsitas": activo (modo
    jardín on/off) y hora (HH:MM). Claves faltantes o corruptas → DEFAULTS."""
    if cfg is None:
        cfg = config.cargar_config(CONFIG_FILE)
    activo = bool(cfg.get('lactancia_recordatorio_activo',
                          config.DEFAULTS['lactancia_recordatorio_activo']))
    hora = str(cfg.get('lactancia_recordatorio_hora',
                       config.DEFAULTS['lactancia_recordatorio_hora']))
    try:
        datetime.strptime(hora, '%H:%M')
    except ValueError:
        hora = config.DEFAULTS['lactancia_recordatorio_hora']
    dias_txt = cfg.get('lactancia_recordatorio_dias') or config.DEFAULTS['lactancia_recordatorio_dias']
    try:
        dias = {int(d) for d in str(dias_txt).split(',') if d.strip() != ''}
    except ValueError:
        dias = set(range(7))
    return {'activo': activo, 'hora': hora, 'dias': sorted(dias)}


def _lac_bajo_leche_hoy(ahora):
    """True si YA se bajó al menos una bolsa a descongelar hoy (hay una partida
    'descongelada' con `cargada` de hoy). Así el recordatorio se autolimpia
    cuando la usuaria efectivamente baja algo."""
    hoy = ahora.date()
    for f in database.obtener_partidas_lactancia('heladera'):
        p = dict(f)
        if p.get('tipo') == 'descongelada':
            try:
                if datetime.fromisoformat(p['cargada']).date() == hoy:
                    return True
            except (TypeError, ValueError):
                pass
    return False


def _lac_recordatorio_pendiente(rec=None, ahora=None):
    """True si el recordatorio de bajar bolsitas está VIGENTE ahora: activo, ya
    pasó la hora de hoy, hay leche ABIERTA en el freezer para bajar, y todavía
    no se bajó ninguna hoy. Es solo un aviso — nunca bloquea nada."""
    if ahora is None:
        ahora = datetime.now()
    if rec is None:
        rec = _lac_recordatorio()
    if not rec['activo']:
        return False
    manana = ahora.date() + timedelta(days=1)
    if manana.weekday() not in rec.get('dias', range(7)):
        return False
    hh, mm = rec['hora'].split(':')
    hora_dt = ahora.replace(hour=int(hh), minute=int(mm), second=0, microsecond=0)
    if ahora < hora_dt:
        return False
    hay_freezer = any(not f['motivo_cierre']
                      for f in database.obtener_partidas_lactancia('freezer'))
    if not hay_freezer:
        return False
    return not _lac_bajo_leche_hoy(ahora)


def _notif_recordatorio_bajar():
    """Provider: recordatorio nocturno de bajar bolsitas del freezer a la
    heladera (para el día siguiente de jardín). Aviso in-app (la campana); el
    ping al celular con la app cerrada llega con la futura app instalable."""
    if not _lac_recordatorio_pendiente():
        return []
    rec = _lac_recordatorio()
    return [{
        'modulo':        'lactancia',
        'modulo_nombre': 'Lactancia',
        'icono':         '🌙',
        'titulo':        'Bajá bolsitas para mañana',
        'detalle':       f"Pasá leche del freezer a la heladera para que se descongele "
                         f"(recordatorio de las {rec['hora']}).",
        'url':           '/lactancia',
        'severidad':     'alerta',
    }]


def _edad_desde(fecha_nacimiento, hoy=None):
    """Edad derivada de una fecha de nacimiento 'YYYY-MM-DD'.

    Lo usan el perfil del bebé de Lactancia (_lac_bebe) y la ficha de cada
    miembro de Rutina (_rut_edad), que necesitan lo mismo: un texto legible
    y el mes de vida. Devuelve dict con claves siempre presentes; si la fecha
    es inválida, vacía o futura, todo queda en None/'' (nunca lanza).

    Formato del texto: hasta los 2 años se cuenta en meses y días ("2 meses y
    9 días"), porque a esa edad el detalle importa; después, en años y meses.
    """
    fnac = str(fecha_nacimiento or '').strip()
    vacio = {'fecha_nacimiento': fnac, 'edad_texto': '',
             'mes_de_vida': None, 'dias': None}
    try:
        nac = datetime.strptime(fnac, '%Y-%m-%d').date()
    except ValueError:
        return vacio

    # Acepta datetime o date; por default, ahora.
    if hoy is None:
        hoy = datetime.now()
    if isinstance(hoy, datetime):
        hoy = hoy.date()
    dias = (hoy - nac).days
    if dias < 0:
        return vacio

    meses = (hoy.year - nac.year) * 12 + (hoy.month - nac.month)
    if hoy.day < nac.day:
        meses -= 1
    meses = max(meses, 0)
    # Días sueltos desde el último "cumple-mes" (clamp fin de mes vía
    # _act_sumar_intervalo, el mismo helper que usa el vencimiento).
    dias_resto = (hoy - _act_sumar_intervalo(nac, meses, 'meses')).days

    def _plur(n, sing, plur):
        return f"{n} {sing}" if n == 1 else f"{n} {plur}"

    if meses < 24:
        partes = []
        if meses:
            partes.append(_plur(meses, 'mes', 'meses'))
        if dias_resto or not meses:
            partes.append(_plur(dias_resto, 'día', 'días'))
        edad_texto = ' y '.join(partes)
    else:
        anios, resto = divmod(meses, 12)
        edad_texto = _plur(anios, 'año', 'años')
        if resto:
            edad_texto += ' y ' + _plur(resto, 'mes', 'meses')

    return {'fecha_nacimiento': fnac, 'edad_texto': edad_texto,
            'mes_de_vida': meses + 1, 'dias': dias}   # el 1er mes de vida es el mes 1


def _lac_bebe(cfg=None, ahora=None):
    """Perfil del bebé para la UI: nombre (se usa en los textos) + fecha de
    nacimiento, con la edad y el mes de vida derivados. A propósito NO guarda
    ni calcula nada médico (peso, estatura, cuánta leche "debería" tomar)."""
    if cfg is None:
        cfg = config.cargar_config(CONFIG_FILE)
    if ahora is None:
        ahora = datetime.now()
    nombre = (str(cfg.get('bebe_nombre', config.DEFAULTS['bebe_nombre'])).strip()
              or 'el bebé')
    edad = _edad_desde(cfg.get('bebe_fecha_nacimiento',
                               config.DEFAULTS['bebe_fecha_nacimiento']), ahora)
    return {'nombre': nombre, 'fecha_nacimiento': edad['fecha_nacimiento'],
            'edad_texto': edad['edad_texto'], 'mes_de_vida': edad['mes_de_vida']}


# El registry de la CAMPANA. Sumar un provider acá es todo lo que hace falta
# para que aparezca en el header, en el badge y en /api/notificaciones.
# Que hoy los dos sean de Lactancia es circunstancial: acá entra cualquier
# módulo (ver el encabezado del bloque y CONTEXT_NOTIFICATIONS.md §3).
NOTIF_PROVIDERS = [_notif_lactancia, _notif_recordatorio_bajar]


# Los providers que además pueden DESPERTAR UN TELÉFONO. Es una lista SEPARADA
# de NOTIF_PROVIDERS a propósito, y no un flag adentro del ítem: no todo lo que
# merece un puntito en la campana merece hacerle sonar el celular a alguien. La
# campana es PULL (se evalúa cuando alguien la mira, y si nadie la mira no pasa
# nada); el push EMPUJA, y del otro lado hay una persona que puede estar
# durmiendo. Un provider entra a este canal con una línea explícita acá, nunca
# por estar en la campana.
#
# La clave del primer elemento de la tupla PREFIJA la clave de deduplicación
# (ver `_push_avisos_ahora`): dos providers distintos pueden tener un ítem con
# el mismo título y la misma severidad, y sin el prefijo se pisarían entre
# ellos — uno de los dos no avisaría nunca.
PUSH_AVISOS = [
    ('lactancia', _notif_lactancia),
    ('recordatorio_bajar', _notif_recordatorio_bajar),
]


def _notificaciones():
    """Agrega los ítems de TODOS los providers de NOTIF_PROVIDERS. Cada
    provider corre aislado: si uno falla, se loguea (AVISO) y se sigue con
    los demás — un módulo roto nunca tumba la campana. Orden final: peligro
    → alerta → info; el sort es estable, así que respeta el orden interno de
    cada provider y el orden de NOTIF_PROVIDERS entre módulos distintos con
    la misma severidad."""
    items = []
    for provider in NOTIF_PROVIDERS:
        try:
            items.extend(provider())
        except Exception as e:
            log(f"AVISO: provider de notificaciones '{provider.__name__}' falló: {e}")
    orden_severidad = {'peligro': 0, 'alerta': 1, 'info': 2}
    items.sort(key=lambda it: orden_severidad.get(it['severidad'], 3))
    return items


# =============================================================================
# HELPER: _calcular_monto_usd(monto, moneda, cfg)
# Propósito: Centraliza la conversión ARS→USD al insertar/editar movimientos.
# =============================================================================
#
# - Si moneda == 'usd' → (monto, None)                       (no hay conversión)
# - Si moneda == 'ars' → (monto/cotizacion, cotizacion)      (se guarda la tasa)
#
# La cotización se toma de config.json ('cotizacion_valor'), que se refresca
# 1 vez por día desde dolarapi.com vía el módulo cotizacion.py.
#
# SIN COTIZACIÓN VÁLIDA NO SE CALCULA NADA: ausente, 0, negativa, no numérica o
# no finita (NaN, infinito) lanza ValueError y el movimiento NO se guarda.
# Antes se usaba 1.0 en silencio ("guardia defensiva"), y eso escribía para
# siempre un monto_usd FALSO (AR$ 1.500.000 quedaban como USD 1.500.000) sin que
# nada avisara: el monto_usd alimenta el Resumen y el gauge Total, y una vez
# guardado no se distingue de uno bueno. Un 400 que se ve es mejor que un dato
# malo que no. Ojo con NaN: `nan <= 0` es False, así que el `<= 0` solo no lo
# atrapa y hace falta el `isfinite`. Este es el ÚLTIMO resguardo; el origen de
# la cotización se blinda en cotizacion.py.
#
# Quien lo llame tiene que estar adentro de un try/except ValueError y llamarlo
# ANTES de escribir en la base (`agregar` y `editar` lo hacen así; en un cambio,
# las dos conversiones van antes de los dos INSERT para no dejar medio cambio).
#
_MSG_SIN_COTIZACION = ('No hay una cotización del dólar válida para convertir el '
                       'monto. Actualizala desde Settings y probá de nuevo.')


def _calcular_monto_usd(monto, moneda, cfg):
    """Retorna (monto_usd, cotizacion_usd_aplicada) para un movimiento nuevo/editado.

    Lanza ValueError (mensaje para el usuario) si hace falta convertir y no hay
    una cotización utilizable."""
    if moneda == 'usd':
        return float(monto), None
    try:
        cot = float(cfg.get('cotizacion_valor'))
    except (TypeError, ValueError):
        cot = None  # ausente (None) o basura ('abc'): se trata igual que un 0
    if cot is None or not math.isfinite(cot) or cot <= 0:
        raise ValueError(_MSG_SIN_COTIZACION)
    monto_usd = float(monto) / cot
    if not math.isfinite(monto_usd):
        # Una cotización diminuta (1e-320) desborda el cociente a infinito.
        raise ValueError(_MSG_SIN_COTIZACION)
    return monto_usd, cot


# =============================================================================
# MÓDULO PERSONAL — identidad y validación del checkbox "Personal"
# =============================================================================
#
# QUÉ ES: cada uno tiene, además del fondo familiar, una cuenta propia. Un
# movimiento cargado con el checkbox "Personal" tildado (columna
# `movimientos.personal = 1`) NO toca el fondo: no mueve sus saldos, no sale
# en su tabla ni en su Resumen.
#
# DE QUIÉN ES LA CUENTA: la define la cuenta de Google con la que se entró
# (`auth.PERSONAS_POR_EMAIL`), NO un desplegable. Cada uno ve solo la suya.
#
# EL SUELDO: no se puede cargar un sueldo personal. Un sueldo siempre entra
# al fondo y se le aplica el factor; lo que el factor deja afuera se DERIVA
# como ingreso de la cuenta personal (ver database.calcular_saldos_personales).
# Por eso un movimiento personal nunca lleva `factor_aplicado`.
#
# TAMPOCO cuotas ni categoría "Fijo": las dos cuelgan de la tabla
# `gastos_fijos`, que es del fondo familiar y no tiene persona ni ámbito.
# Queda para una versión siguiente.

# Categorías que NO existen en la cuenta personal, con el motivo para el aviso.
CATEGORIAS_VEDADAS_PERSONAL = {
    'sueldo': 'Un sueldo siempre entra al fondo familiar. La parte que el '
              'factor deja afuera aparece sola en tu cuenta personal.',
    'fijo':   'Los gastos fijos son del fondo familiar.',
}


def _persona_actual(cfg=None):
    """
    Qué persona ('elias' | 'mari') está mirando la app, según su sesión.

    En PROD sale del email de Google. Con el bypass DEV la sesión es
    `dev@local`, que no está mapeado: ahí manda la clave `persona_dev` de
    config.json (cambiarla permite probar la vista de Mari sin OAuth).
    """
    from flask import session as flask_session
    from auth import persona_de_email

    persona = persona_de_email(flask_session.get('user_email'))
    if persona:
        return persona

    if cfg is None:
        cfg = config.cargar_config(CONFIG_FILE)
    persona_dev = (cfg.get('persona_dev') or '').strip().lower()
    return persona_dev if persona_dev in ('elias', 'mari') else 'elias'


def _es_ajeno(mov):
    """
    True si `mov` es un movimiento PERSONAL de la otra persona.

    Existe porque `/editar/<id>` y `/eliminar/<id>` trabajan por id, sin
    ámbito. Los ids son una sola secuencia compartida con el fondo, y /gastos
    imprime los del fondo en el HTML: los huecos de la secuencia son
    justamente los personales, así que alcanzaba con escribir `/editar/102` a
    mano para leer el gasto personal del otro. El fondo es compartido y ahí no
    aplica (cualquiera edita cualquier cosa, es la idea); la cuenta personal es
    lo contrario, y `/personal` promete "solo vos ves esta pantalla".

    Acepta None (movimiento inexistente) para poder llamarla sin guardas.
    """
    if mov is None:
        return False
    return bool(mov['personal']) and mov['persona'] != _persona_actual()


def _leer_personal_form(form, tipo, categoria):
    """
    Lee el checkbox "Personal" del formulario y valida que la combinación
    tenga sentido. Retorna `bool`. Lanza ValueError con un mensaje para el
    usuario si se pidió algo que la cuenta personal no admite.

    El front ya deshabilita estas opciones al tildar "Personal"; esto es la
    red de seguridad del servidor (un POST sin JS tiene que fallar igual).
    """
    if form.get('personal') != '1':
        return False

    motivo = CATEGORIAS_VEDADAS_PERSONAL.get((categoria or '').strip().lower())
    if motivo:
        raise ValueError(motivo)

    # "Cambio" mueve plata entre monedas de la MISMA cuenta: es válido en
    # personal. Lo que no puede pasar es que arrastre cuotas.
    if tipo not in ('gasto', 'ingreso', 'cambio'):
        raise ValueError(f'Tipo no válido para un movimiento personal: {tipo}')

    return True


# =============================================================================
# VALIDACIÓN DE MOVIMIENTOS — lo que aceptan /agregar y /editar
# =============================================================================
#
# POR QUÉ EXISTE: las dos rutas guardaban cualquier cosa tal como llegaba.
# Comprobado a mano: `monto=1e999` es un infinito válido para float() y se
# guardaba; después `fmt_ars` tiraba OverflowError y el Inicio y /gastos
# quedaban en 500 hasta borrar esa fila a mano desde la base. También entraban
# personas, monedas y tipos inventados, montos negativos, una fecha con comillas
# y HTML y una categoría con etiquetas. Lo que se guarda se vuelve a leer en
# cada pantalla, así que el filtro va en la ENTRADA.
#
# QUÉ NO HACE: no escapa. La descripción es texto libre y puede llevar comillas
# o `<` (un "Cuota <Zara>" es legítimo); escapar es trabajo de la SALIDA (Jinja
# y `esc()` en el JS). Acá solo se cierra lo que no tiene ningún uso legítimo.
# La categoría es casi un enumerado, pero NO se compara contra la lista del
# desplegable: hay categorías viejas en la base ('Laser') que ya no están en la
# lista actual y se tienen que poder seguir editando. Se le prohíben `<`, `>` y
# `"` y listo.
#
# Cada helper lanza ValueError con el texto que ve el usuario (el front lo
# muestra tal cual; ver la convención en CONTEXT_BACKEND.md). El rechazo es
# TOTAL: ante un campo inválido no se escribe nada en la base.

# Categorías por tipo. ÚNICA definición: de acá salen los desplegables del form
# y de la edición (viajan a app.js por `<body data-categorias>`), las del popup
# Categorizar (`_CATEGORIAS_LOTE`) y las del Excel de importar.
CATEGORIAS = {
    'gasto':   ('No Definido', 'Fijo', 'Comida y bebida', 'Entretenimiento',
                'Salud', 'Transporte', 'Servicios', 'Ropa', 'Hogar', 'Educación',
                'Turismo', 'Cambio', 'Mascotas', 'Familia/Amigos', 'Otros'),
    'ingreso': ('Sueldo', 'Láser', 'Venta', 'Cambio', 'Otros'),
}

_MOV_PERSONAS      = ('elias', 'mari')
_MOV_MONEDAS       = ('ars', 'usd')
_MOV_TIPOS_ALTA    = ('ingreso', 'gasto', 'cambio')
_MOV_TIPOS_EDICION = ('ingreso', 'gasto')   # el form de edición no ofrece 'cambio'

_MOV_FECHA_RE      = _re.compile(r'[0-9]{4}-[0-9]{2}-[0-9]{2}')   # [0-9], no \d: \d acepta dígitos de otros alfabetos
_MOV_ANIOS         = (2000, 2100)
_MOV_DESC_MAX      = 200    # el form ya trae maxlength=200
_MOV_CATEGORIA_MAX = 40
_MOV_MONTO_MAX     = 1e12   # el campo del form tiene 16 caracteres: nada legítimo se acerca
_MOV_CUOTAS_MAX    = 120

# Caracteres de control: C0 (\x00-\x1f), DEL y C1 (\x7f-\x9f), más los
# separadores de línea y de párrafo de Unicode (U+2028 y U+2029), que cortan un
# literal de JavaScript en los navegadores viejos. No se prohíbe el resto de la
# categoría "format": el ZWJ (U+200D) arma los emojis compuestos.
_MOV_CONTROL_RE = _re.compile(r'[\x00-\x1f\x7f-\x9f\u2028\u2029]')
_MOV_CATEGORIA_PROHIBIDOS_RE = _re.compile(r'[\x00-\x1f\x7f-\x9f\u2028\u2029<>"]')


def _form_texto(form, campo, etiqueta, maximo, obligatorio=True,
                prohibidos=_MOV_CONTROL_RE):
    """
    Texto libre de una línea. Devuelve el valor SIN espacios en los bordes, o
    None si es opcional y vino vacío. `etiqueta` lleva el artículo ('la
    descripción') para armar las frases.

    Los caracteres prohibidos se buscan en el valor CRUDO, antes del strip(): un
    salto de línea al final no es un espacio sobrante sino un request armado a
    mano — ningún <input type="text"> lo manda.
    """
    crudo = form.get(campo) or ''
    if prohibidos.search(crudo):
        raise ValueError(f'{etiqueta.capitalize()} tiene caracteres no permitidos.')
    texto = crudo.strip()
    if not texto:
        if obligatorio:
            raise ValueError(f'Falta {etiqueta}.')
        return None
    if len(texto) > maximo:
        raise ValueError(
            f'{etiqueta.capitalize()} no puede tener más de {maximo} caracteres.')
    return texto


def _form_opcion(form, campo, validos, mensaje):
    """
    Valor de un desplegable: tiene que ser EXACTAMENTE uno de `validos` (sin
    strip ni lower: son enumerados, no texto libre). Ausente e inválido dan el
    mismo `mensaje`.
    """
    valor = form.get(campo)
    if valor not in validos:
        raise ValueError(mensaje)
    return valor


def _form_numero(form, campo, etiqueta, obligatorio=True):
    """
    Importe: número FINITO entre 0 y _MOV_MONTO_MAX. Devuelve float, o None si
    es opcional y vino vacío. Cero vale (hay gastos fijos de monto 0).

    `float()` solo no alcanza: acepta 'nan', 'inf' y '1e999' (que da infinito),
    y los tres pasaban derechos hasta la base.
    """
    valor = (form.get(campo) or '').strip()
    if not valor:
        if obligatorio:
            raise ValueError(f'Falta {etiqueta}.')
        return None
    try:
        numero = float(valor)
    except ValueError:
        numero = math.nan   # 'abc', '12,5': se rechaza igual que un NaN
    if not math.isfinite(numero):
        raise ValueError(f'{etiqueta.capitalize()} no es un número válido.')
    if numero < 0:
        raise ValueError(f'{etiqueta.capitalize()} no puede ser negativo.')
    if numero > _MOV_MONTO_MAX:
        raise ValueError(f'{etiqueta.capitalize()} es demasiado grande.')
    return numero + 0.0   # un '-0' queda como 0.0 y no como -0.0


def _form_fecha(form):
    """
    Fecha del movimiento: `YYYY-MM-DD` de un día que existe, año 2000-2100.
    Devuelve el texto tal cual llegó (ya es canónico).

    Se mira el formato ANTES de strptime porque strptime es más permisivo de lo
    que la base tolera: acepta '2026-9-5', y una fecha sin ceros no ordena ni
    entra en los filtros por mes (`LIKE '2026-09%'`) que usa database.py.
    """
    fecha = form.get('fecha') or ''
    if not fecha:
        raise ValueError('Falta la fecha.')
    if not _MOV_FECHA_RE.fullmatch(fecha):     # fullmatch: `$` dejaría pasar un '\n' final
        raise ValueError('La fecha no es válida.')
    try:
        dia = datetime.strptime(fecha, '%Y-%m-%d')
    except ValueError:
        raise ValueError('La fecha no es válida (ese día no existe).') from None
    if not _MOV_ANIOS[0] <= dia.year <= _MOV_ANIOS[1]:
        raise ValueError(
            f'La fecha tiene que estar entre los años {_MOV_ANIOS[0]} y {_MOV_ANIOS[1]}.')
    return fecha


def _form_cuotas(form):
    """Cantidad de cuotas: opcional; si viene, un entero entre 1 y _MOV_CUOTAS_MAX."""
    valor = (form.get('total_cuotas') or '').strip()
    if not valor:
        return None
    if not _re.fullmatch(r'[0-9]{1,3}', valor) or not 1 <= int(valor) <= _MOV_CUOTAS_MAX:
        raise ValueError(
            f'La cantidad de cuotas tiene que ser un entero entre 1 y {_MOV_CUOTAS_MAX}.')
    return int(valor)


def _leer_movimiento_form(form, tipos_validos):
    """
    Lee y valida el formulario de un movimiento. Lo comparten /agregar y
    /editar, así las dos aceptan exactamente lo mismo. Lanza ValueError con el
    texto que ve el usuario.

    Devuelve un dict normalizado y COMPLETO (las claves que no aplican valen
    None): fecha, descripcion, persona, moneda, tipo, monto, categoria,
    costo_envio, total_cuotas, persona_final, moneda_final, monto_final.

    `tipos_validos` decide si 'cambio' entra (el alta sí, la edición no).

    En un cambio se validan los campos `_final` y NO categoría, envío ni cuotas:
    la categoría de un cambio la fija el server ('Cambio') y lo demás no se usa,
    así que lo que mande el form ahí ni se guarda ni se devuelve.
    """
    datos = {
        'fecha':       _form_fecha(form),
        'descripcion': _form_texto(form, 'descripcion', 'la descripción',
                                   _MOV_DESC_MAX),
        'persona':     _form_opcion(form, 'persona', _MOV_PERSONAS,
                                    'Elegí una persona válida.'),
        'moneda':      _form_opcion(form, 'moneda', _MOV_MONEDAS,
                                    'Elegí una moneda válida.'),
        'tipo':        _form_opcion(form, 'tipo', tipos_validos,
                                    'Elegí un tipo válido.'),
        'monto':       _form_numero(form, 'monto', 'el monto'),
        'categoria': None, 'costo_envio': None, 'total_cuotas': None,
        'persona_final': None, 'moneda_final': None, 'monto_final': None,
    }

    if datos['tipo'] == 'cambio':
        datos['persona_final'] = _form_opcion(
            form, 'persona_final', _MOV_PERSONAS, 'Elegí una persona final válida.')
        datos['moneda_final'] = _form_opcion(
            form, 'moneda_final', _MOV_MONEDAS, 'Elegí una moneda final válida.')
        # Sin monto final vale el monto, SOLO con la misma moneda (el form
        # esconde el campo). Con monedas distintas es obligatorio: si no,
        # AR$ 150.000 entraban como USD 150.000.
        monto_final = _form_numero(form, 'monto_final', 'el monto final',
                                   obligatorio=datos['moneda'] != datos['moneda_final'])
        datos['monto_final'] = datos['monto'] if monto_final is None else monto_final
    else:
        datos['categoria'] = _form_texto(
            form, 'categoria', 'la categoría', _MOV_CATEGORIA_MAX,
            obligatorio=False, prohibidos=_MOV_CATEGORIA_PROHIBIDOS_RE)
        datos['costo_envio'] = _form_numero(
            form, 'costo_envio', 'el costo de envío', obligatorio=False)
        datos['total_cuotas'] = _form_cuotas(form)

    return datos


def _leer_alta_form(form):
    """
    Un alta completa: `_leer_movimiento_form` + checkboxes "Personal" y "En
    cuotas". Lo comparten /agregar e importar Excel. Agrega `personal` (bool);
    `total_cuotas` queda en None si no corresponde (cuota destildada, o
    personal: `gastos_fijos` es del fondo y no tiene persona).
    """
    datos = _leer_movimiento_form(form, _MOV_TIPOS_ALTA)
    datos['personal'] = _leer_personal_form(form, datos['tipo'], datos['categoria'])
    if datos['personal'] or form.get('cuotas_checkbox') != '1':
        datos['total_cuotas'] = None
    return datos


def _guardar_movimiento(datos, cfg, conn=None):
    """
    Da de alta UN movimiento ya validado (`_leer_alta_form`). ÚNICO camino de
    alta: lo usan /agregar y, fila por fila, importar Excel.

    Devuelve (movimiento, movimiento2): dicts con lo guardado. movimiento2 =
    entrada de un cambio; None en gasto/ingreso.
    `conn`: transacción ajena (ver database._conexion). Las conversiones a USD
    van ANTES del primer INSERT: sin cotización (ValueError) no queda nada a
    medias.
    """
    fecha, descripcion = datos['fecha'], datos['descripcion']
    persona, moneda    = datos['persona'], datos['moneda']
    tipo, monto        = datos['tipo'], datos['monto']
    es_personal        = datos['personal']

    monto_usd, cotizacion_aplicada = _calcular_monto_usd(monto, moneda, cfg)

    # ── Tipo "cambio": 2 movimientos (salida + entrada), cada uno con SU moneda ──
    if tipo == 'cambio':
        persona_final = datos['persona_final']
        moneda_final  = datos['moneda_final']
        monto_final   = datos['monto_final']
        monto_usd_2, cotizacion_2 = _calcular_monto_usd(monto_final, moneda_final, cfg)

        id1 = database.agregar_movimiento(
            fecha, descripcion, persona, moneda, 'gasto', monto,
            categoria='Cambio',
            monto_usd=monto_usd, cotizacion_usd_aplicada=cotizacion_aplicada,
            personal=es_personal, conn=conn)
        id2 = database.agregar_movimiento(
            fecha, descripcion, persona_final, moneda_final, 'ingreso', monto_final,
            categoria='Cambio',
            monto_usd=monto_usd_2, cotizacion_usd_aplicada=cotizacion_2,
            personal=es_personal, conn=conn)
        return {
            'id': id1, 'fecha': fecha, 'descripcion': descripcion,
            'persona': persona, 'moneda': moneda, 'tipo': 'cambio',
            'monto': monto, 'categoria': 'Cambio', 'costo_envio': 0,
            'factor_aplicado': None, 'cuota_numero': None, 'cuota_total': None,
            'personal': es_personal,
        }, {
            'id': id2, 'persona': persona_final, 'moneda': moneda_final,
            'monto': monto_final,
        }

    # ── Tipo "gasto" o "ingreso" ──
    categoria    = datos['categoria']
    total_cuotas = datos['total_cuotas']

    # Factor de sueldo: solo en el fondo. Un sueldo personal no existe
    # (_leer_personal_form lo rechaza); la condición queda explícita igual
    # porque es la regla de negocio.
    factor_aplicado = None
    if not es_personal and tipo == 'ingreso' and (categoria or '').lower() == 'sueldo':
        factor_aplicado = cfg.get('factor_sueldo', 0.7)

    cuota_numero = cuota_total = fijo_cuota_id = None
    if total_cuotas:
        cuota_numero, cuota_total = 1, total_cuotas
    elif not es_personal and (categoria or '').lower() == 'fijo':
        fijo = database.obtener_gasto_fijo_por_descripcion(descripcion, conn=conn)
        if fijo and fijo['es_cuota']:
            cuota_numero  = (fijo['cuota_actual'] or 0) + 1
            cuota_total   = fijo['total_cuotas']
            fijo_cuota_id = fijo['id']

    nuevo_id = database.agregar_movimiento(
        fecha, descripcion, persona, moneda, tipo, monto, categoria,
        datos['costo_envio'], factor_aplicado, cuota_numero, cuota_total,
        monto_usd, cotizacion_aplicada, personal=es_personal, conn=conn)

    # Acciones post-insert de cuotas
    if total_cuotas:
        database.agregar_gasto_fijo_cuotas(descripcion, total_cuotas, conn=conn)
    elif fijo_cuota_id is not None:
        database.avanzar_cuota(fijo_cuota_id, conn=conn)

    return {
        'id': nuevo_id, 'fecha': fecha, 'descripcion': descripcion,
        'persona': persona, 'moneda': moneda, 'tipo': tipo, 'monto': monto,
        'categoria': categoria or 'No Definido',
        'costo_envio': datos['costo_envio'] or 0,
        'factor_aplicado': factor_aplicado,
        'cuota_numero': cuota_numero, 'cuota_total': cuota_total,
        'personal': es_personal,
    }, None


app = Flask(__name__,
            template_folder=os.path.join(BASE_DIR, 'templates'),
            static_folder=os.path.join(BASE_DIR, 'static'))
app.config['TEMPLATES_AUTO_RELOAD'] = True  # Recargar templates sin reiniciar

# ── Tope de tamaño por pedido: 1 MB ──────────────────────────────────────────
# Un pedido con el cuerpo más grande que esto se corta con 413. Si declara su
# tamaño (`Content-Length`, el caso de todo navegador) ni se lee: no se escribe
# NADA en disco. Si viene sin tamaño, por chunks, se corta al llegar al tope.
#
# POR QUÉ HACE FALTA: sin tope, Flask lee el cuerpo entero de cualquier pedido
# que toque `request.form`. Con un multipart, las partes "archivo" se vuelcan a
# un temporal del disco apenas pasan los 500 KB. `/logout` es PÚBLICA (está en
# `rutas_publicas` de auth.py) y lee `request.form`, así que cualquiera, sin
# login, podía llenar los temporales del servidor con un solo POST gigante.
#
# POR QUÉ 1 MB ALCANZA: la única ruta que recibe archivos es la de importar
# Excel, y 1000 filas pesan ~100 KB. Si alguna vez una ruta necesita más (una foto), se sube el tope PARA ESA RUTA con
# `request.max_content_length = ...` (Flask ≥ 3.1) y no acá, que es el de todas.
app.config['MAX_CONTENT_LENGTH'] = 1 * 1024 * 1024

# ── Compresión de respuestas ─────────────────────────────────────────────────
# Comprime el HTML, el CSS, el JS y los JSON antes de mandarlos por la red.
#
# QUÉ PASABA ANTES: todo navegador avisa en cada pedido que sabe descomprimir
# (manda la cabecera `Accept-Encoding`). El servidor lo ignoraba y respondía
# crudo. Es mandar la carpeta entera del proyecto en vez del .zip.
#
# CUÁNTO AHORRA (medido acá, con gzip; brotli comprime todavía un poco más):
#   style.css   328 KB → 73 KB   (-78%)
#   rutina.js   199 KB → 50 KB   (-75%)
#   /resumen    155 KB → 19 KB   (-88%)
#
# NO TOCA NADA MÁS: el navegador descomprime solo, la página se ve igual y no
# cambia una línea de HTML, CSS ni JS. El túnel ngrok tampoco comprimía, así
# que el ahorro se nota igual desde afuera de casa.
#
# QUÉ NO COMPRIME (y está bien): las fuentes .woff2 y los PNG de los íconos ya
# vienen comprimidos de fábrica — comprimirlos de nuevo no achica nada y gasta
# CPU al pedo. La lista por defecto de flask-compress ya los deja afuera, igual
# que las respuestas de menos de 500 bytes.
Compress(app)

# ── Autenticación con Google OAuth ───────────────────────────────────────────
# init_auth() configura: secret_key persistente, OAuth con Google,
# middleware before_request que protege TODAS las rutas.
from auth import init_auth
init_auth(app, CONFIG_FILE)


# =============================================================================
# CABECERAS DE SEGURIDAD + POLÍTICA DE SCRIPTS (CSP CON NONCE)
# =============================================================================
#
# QUÉ ES: lo que la app le pide al NAVEGADOR que haga —y que no haga— con cada
# respuesta. Hasta 2026-10 no mandaba ninguna cabecera de seguridad.
#
# LA QUE IMPORTA ES `Content-Security-Policy`: dice de dónde puede salir el
# CÓDIGO de una página. La política de abajo deja correr los scripts de este
# mismo origen y los <script> inline que lleven el nonce de ESE pedido, y nada
# más. Un <script> colado en un dato (la descripción de un gasto, el nombre de
# una actividad), un `onclick=` inyectado o un `javascript:` quedan MUERTOS
# aunque algún día se olvide un escape. Es la segunda llave: la primera es que
# los datos entren validados y salgan escapados (ver CONTEXT_SEGURIDAD.md).
#
# CONTRATO CON LOS TEMPLATES (si se rompe, el navegador bloquea EN SILENCIO y
# lo único que se ve es un error en la consola, no en la pantalla):
#   * Todo <script> inline lleva `nonce="{{ csp_nonce }}"`. La variable llega a
#     TODOS los templates —también a login.html, que no extiende base.html—
#     por `inject_csp_nonce`.
#   * Prohibidos: handlers inline (`onclick=`, `onsubmit=`...), URLs
#     `javascript:`, `eval()`, `new Function()` y `setTimeout('texto')`. La
#     lógica va en archivos de static/ y los eventos se enganchan con
#     `addEventListener`.
#
# POR QUÉ `'unsafe-inline'` SOLO EN ESTILOS: la app tiene cientos de `style=""`
# y un <style> con la paleta que arma base.html. Lo que hay que bloquear es
# código, y un estilo no ejecuta código; con `img-src` y `font-src` cerrados a
# este origen, un estilo inyectado tampoco tiene a dónde mandar un dato.
#
# EL RESTO DE LA POLÍTICA, directiva por directiva (cada una está por algo):
#   img-src  `data:`  → el favicon es un SVG dentro de un data-URI.
#            `*.googleusercontent.com` → la foto de perfil de Google.
#   frame-src / frame-ancestors / object-src 'none' → ni la app se embebe en el
#            sitio de otro (clickjacking) ni embebe nada ella.
#   base-uri / form-action 'self' → un <base> o un <form> inyectado no puede
#            redirigir los links ni mandar los datos a otro lado.
#   worker-src / manifest-src 'self' → el service worker y el manifest de la PWA.
#
# `setdefault` EN TODAS: una ruta que ponga su propia cabecera se la queda.
# `/sw.js` y `/manifest.json` reciben las generales pero NO la CSP —no son
# HTML— y siguen siendo lo que eran: su Content-Type y el `Cache-Control:
# no-cache` del service worker no cambian.
# =============================================================================

# Cámara, micrófono, ubicación, pagos y USB: la app no usa ninguno. Las
# notificaciones y el push quedan AFUERA a propósito: sí los usa (Web Push), y
# bloquearlos mataría los avisos del teléfono.
_PERMISSIONS_POLICY = 'camera=(), microphone=(), geolocation=(), payment=(), usb=()'

# Un año. Sin `includeSubDomains` ni `preload`: el dominio de ngrok no es
# nuestro, y comprometer a sus subdominios no es cosa de esta app.
_HSTS = 'max-age=31536000'


def _csp_politica(nonce):
    """
    El valor de `Content-Security-Policy` para un pedido, con su nonce. Un solo
    lugar para la política: los tests la comparan carácter por carácter contra
    una copia escrita a mano, así que un cambio acá sin querer salta.
    """
    return '; '.join((
        "default-src 'self'",
        f"script-src 'self' 'nonce-{nonce}'",
        "style-src 'self' 'unsafe-inline'",
        "img-src 'self' data: https://*.googleusercontent.com",
        "font-src 'self'",
        "connect-src 'self'",
        "manifest-src 'self'",
        "worker-src 'self'",
        "frame-src 'none'",
        "frame-ancestors 'none'",
        "object-src 'none'",
        "base-uri 'self'",
        "form-action 'self'",
    ))


def _csp_nonce():
    """
    El nonce de ESTE pedido. Aleatorio, uno por pedido, y perezoso: nace la
    primera vez que alguien lo pide (el template o la cabecera) y queda en
    `flask.g`, así que ambos leen el MISMO valor. Un nonce que la cabecera y el
    template no comparten bloquea todos los scripts de la página.

    `g` vive lo que dura el pedido, por eso el valor no se repite entre pedidos:
    un nonce reutilizable es una contraseña que el atacante ya conoce.
    """
    nonce = flask_g.get('csp_nonce')
    if not nonce:
        nonce = secrets.token_urlsafe(16)
        flask_g.csp_nonce = nonce
    return nonce


def _llego_por_https():
    """
    True si el navegador pidió esto por https.

    Detrás del túnel de ngrok el pedido llega a Flask en http plano; lo que
    dice cómo lo mandó el navegador es `X-Forwarded-Proto` (ngrok lo pone). En
    DEV (http://localhost) no hay proxy ni cabecera, y da False. Si hay varios
    proxies la cabecera trae una lista ("https, http"): manda el primero, que
    es el del navegador. `request.is_secure` cubre el día que Flask sirva TLS
    directo.
    """
    proto = (request.headers.get('X-Forwarded-Proto') or '').split(',')[0]
    return proto.strip().lower() == 'https' or request.is_secure


@app.context_processor
def inject_csp_nonce():
    """Expone `csp_nonce` a TODOS los templates (ver el contrato arriba)."""
    return {'csp_nonce': _csp_nonce()}


@app.after_request
def agregar_cabeceras_seguridad(resp):
    """
    Cabeceras de seguridad en TODAS las respuestas, y la CSP solo en las HTML
    (una política es del documento: en un JSON o en un .css no significa nada).
    """
    h = resp.headers
    # El navegador respeta el Content-Type que dijimos, no el que adivine. Sin
    # esto, un archivo servido como texto podría ejecutarse como script.
    h.setdefault('X-Content-Type-Options', 'nosniff')
    # Mismo efecto que `frame-ancestors 'none'`, para los navegadores viejos que
    # no leen la CSP.
    h.setdefault('X-Frame-Options', 'DENY')
    # Los links a otro sitio no se llevan la URL de la app. `same-origin`
    # (y no `no-referrer`) deja el referer entre páginas propias.
    h.setdefault('Referrer-Policy', 'same-origin')
    h.setdefault('Permissions-Policy', _PERMISSIONS_POLICY)
    # Una ventana de otro origen no puede quedar con una referencia a esta.
    h.setdefault('Cross-Origin-Opener-Policy', 'same-origin')
    if _llego_por_https():
        h.setdefault('Strict-Transport-Security', _HSTS)
    if resp.mimetype == 'text/html':
        h.setdefault('Content-Security-Policy', _csp_politica(_csp_nonce()))
    return resp


# =============================================================================
# FILTROS DE TEMPLATE — Formateo de montos
# =============================================================================
#
# Los filtros de Jinja2 se usan en los templates con la sintaxis:
#   {{ valor | fmt_ars }}   →  $ 1.250.000
#   {{ valor | fmt_usd }}   →  USD 1.250,50
#
# Se registran con el decorador @app.template_filter('nombre_filtro').
#

@app.context_processor
def inject_config():
    """
    Expone `cfg` (y el usuario de la sesión) a TODOS los templates.

    `cfg` va RECORTADO: `sin_secretos()` saca las claves cuyo nombre las marca
    como secretas —`secret_key`, `google_client_secret`, `ngrok_authtoken`,
    `push_vapid_secreta`— antes de que el dict cruce a Jinja. El criterio y el
    por qué están en `config.py` (`MARCADORES_SECRETOS`); en dos renglones: acá
    viajaba la config ENTERA, y aunque hoy ningún template imprime un secreto,
    un `{{ cfg }}` de más los mandaba al HTML. El recorte lo hace imposible en
    vez de improbable.

    Lo que SÍ sigue viajando es todo lo que las páginas usan (`app_name`,
    `first_run`, `factor_sueldo`, `cotizacion_*`, las dos paletas, `sw_enabled`)
    y la clave PÚBLICA de VAPID, que es pública por definición: el navegador la
    necesita para suscribirse al push. Sale por el data-attribute del <body>
    de `base.html`.
    """
    from flask import session as flask_session
    return {
        'cfg': config.sin_secretos(config.cargar_config(CONFIG_FILE)),
        'user_email': flask_session.get('user_email', ''),
        'user_name': flask_session.get('user_name', ''),
        'user_photo': flask_session.get('user_photo', ''),
        # Quién está mirando ('elias' | 'mari'). Lo usa el form de movimiento
        # para saber, tras un alta personal, si mandar a /personal (es la
        # cuenta propia) o quedarse donde está (se cargó en la del otro).
        'persona_actual': _persona_actual(),
        # Van en el <body> de base.html; las lee app.js.
        'categorias_mov': CATEGORIAS,
        # mtime de los estáticos → cache-busting automático: el navegador
        # recarga style.css/app.js cuando cambian, sin Ctrl+F5.
        'static_version': _static_version(),
    }


@app.context_processor
def inject_notif_badge():
    """Expone `notif_badge` (cantidad total de notificaciones activas de
    TODOS los módulos, vía _notificaciones()) a todos los templates, para el
    contador de la campana en el header. Con red de seguridad: un fallo acá
    jamás debe romper el render de una página."""
    try:
        return {'notif_badge': len(_notificaciones())}
    except Exception:
        return {'notif_badge': 0}


# Cuánto vale la versión calculada antes de volver a mirar el disco. 10 s es
# el punto medio: en DEV el cambio se ve casi al toque (recargar dos veces en
# el peor caso) y en PROD la app deja de recorrer static/ en cada render.
_STATIC_VER_TTL = 10


def _static_version():
    """
    Número de versión de los estáticos para el cache-busting (`?v=` en
    base.html). Siempre devuelve un str.

    POR QUÉ MIRA TODO static/ Y NO UNA LISTA ESCRITA A MANO: la lista se
    olvida. Con `resumen.js` ya pasó: se cambiaba el archivo, la versión no se
    movía y el navegador seguía sirviendo la copia vieja. Y además de los .js
    acá cuelgan las fuentes (`static/fonts/`) y los PNG de la PWA, que una
    lista de scripts nunca iba a cubrir. Son ~19 archivos y 1 MB: el paseo por
    el disco no se nota, y con el memo de abajo pasa una vez cada 10 s.

    POR QUÉ EL FALLBACK ES LA HORA Y NO '0': esta misma versión va a ser la
    del caché del service worker. Un '0' fijo deja a todos los clientes
    pegados para siempre a la misma versión, sin forma de destrabarlos desde
    el servidor. La hora rompe el caché de más un rato, pero nunca clava a
    nadie. Y el camino al fallback es real: `max()` de una lista vacía
    revienta.
    """
    # Reloj monótono para la ventana del memo: no lo corre un cambio de hora
    # del sistema. El de abajo, en cambio, es `time.time()` porque ahí hace
    # falta un número que siempre crezca, no un intervalo.
    ahora = time.monotonic()
    memo = getattr(_static_version, '_memo', None)
    if memo and ahora < memo[0]:
        return memo[1]

    try:
        mtimes = []
        for carpeta, subcarpetas, archivos in os.walk(app.static_folder):
            # __pycache__ y las carpetas ocultas no se sirven al navegador: si
            # entraran, un .pyc recién escrito movería la versión sin que haya
            # cambiado nada de lo que el cliente descarga.
            subcarpetas[:] = [d for d in subcarpetas
                              if d != '__pycache__' and not d.startswith('.')]
            for nombre in archivos:
                # Mismo criterio que las carpetas, pero para archivos sueltos.
                # En Windows el Explorer deja `desktop.ini` y `Thumbs.db` en
                # cualquier carpeta que se mire (static/img/ es candidata), y
                # un editor abierto deja `.style.css.swp`. Ninguno se sirve:
                # si contaran, cambiar la vista de una carpeta le rompería el
                # caché a los dos teléfonos.
                if (nombre.startswith('.')
                        or nombre.lower() in ('desktop.ini', 'thumbs.db')
                        or nombre.endswith(('~', '.swp', '.bak', '.tmp'))):
                    continue
                try:
                    mtimes.append(os.path.getmtime(os.path.join(carpeta, nombre)))
                except OSError:
                    # Desapareció entre listar la carpeta y leerlo: un editor
                    # que guarda escribiendo un temporal y renombrando deja esa
                    # ventana abierta. Se saltea ese archivo; los otros 18
                    # mtimes siguen siendo buenos. Abortar el cálculo entero
                    # por uno sería mandar la versión al fallback de gusto.
                    pass

        # El service worker (`templates/sw.js`) vive FUERA de static/, así que
        # se suma aparte: si se edita, la versión se mueve. Eso importa porque
        # este mismo número va a ser el nombre de su caché. El try/except queda
        # por si algún día se mueve o se borra — la lápida de emergencia de
        # /sw.js cubre ese caso del otro lado.
        try:
            mtimes.append(os.path.getmtime(os.path.join(BASE_DIR, 'templates', 'sw.js')))
        except OSError:
            pass

        if not mtimes:
            raise ValueError('static/ vacío')

        version = str(int(max(mtimes)))
    except Exception:
        # La hora, nunca un valor fijo (ver el POR QUÉ de arriba).
        #
        # Y SE MEMOIZA, igual que el camino feliz: mientras dure la falla, a
        # todos les toca la MISMA versión inventada por 10 s. Sin memo, cada
        # render devolvería un número distinto y el navegador se re-bajaría
        # todo a cada paso — con el service worker encima, un caché nuevo por
        # segundo. Memoizarlo no reintroduce el problema del '0': al vencer la
        # ventana el número vuelve a avanzar, así que nadie queda clavado.
        version = str(int(time.time()))

    # El memo también garantiza que dos llamadas seguidas den lo MISMO: si no,
    # el ?v= de style.css y el de app.js podrían diferir en la misma página.
    _static_version._memo = (ahora + _STATIC_VER_TTL, version)
    return version


@app.template_filter('fmt_ars')
def fmt_ars(valor):
    """
    Formatea un número como pesos argentinos.
    Ejemplo: 1250000.0  →  $ 1.250.000
             -50000.0   →  $ -50.000

    Un valor no finito (infinito o NaN) sale como `$ —`. La entrada ya los
    rechaza (`_leer_movimiento_form`), pero un backup viejo restaurado puede
    traer una fila así, y `round(inf)` tira OverflowError: sin esta guarda, UNA
    fila rota dejaba el Inicio y /gastos en 500 para todos.
    """
    if not math.isfinite(valor):
        return '$ —'
    signo = '-' if valor < 0 else ''
    # {:,} en Python usa coma como separador de miles: 1,250,000
    # .replace(',', '.') lo convierte al estilo argentino: 1.250.000
    entero = f"{abs(round(valor)):,}".replace(',', '.')
    return f"$ {signo}{entero}"


@app.template_filter('fmt_fecha')
def fmt_fecha(valor):
    """
    Convierte fecha ISO (YYYY-MM-DD) a formato argentino (DD/MM/AAAA).
    Ejemplo: '2026-03-24' → '24/03/2026'
    """
    try:
        partes = str(valor).split('-')
        return f"{partes[2]}/{partes[1]}/{partes[0]}"
    except Exception:
        return str(valor)


@app.template_filter('fmt_usd')
def fmt_usd(valor):
    """
    Formatea un número como dólares con 2 decimales, estilo argentino.
    Ejemplo: 1250.50   →  USD 1.250,50
             -300.0    →  USD -300,00

    No finito → `USD —` (mismo motivo que en `fmt_ars`).
    """
    if not math.isfinite(valor):
        return 'USD —'
    signo = '-' if valor < 0 else ''
    # {:,.2f} → "1,250.50" (estilo anglosajón)
    # Luego intercambiamos punto y coma al estilo argentino:
    #   coma → X (temporal)  →  punto → coma  →  X → punto
    n = f"{abs(valor):,.2f}"
    n = n.replace(',', 'X').replace('.', ',').replace('X', '.')
    return f"USD {signo}{n}"


@app.template_filter('fmt_fecha_hora')
def fmt_fecha_hora(valor):
    """
    Convierte un datetime ISO (YYYY-MM-DDTHH:MM:SS[...]) a formato argentino
    'DD/MM/AAAA HH:MM'. Si el input es sólo fecha (YYYY-MM-DD), devuelve
    DD/MM/AAAA. Si no se puede parsear, devuelve el valor original como string.
    """
    if not valor:
        return ''
    s = str(valor)
    try:
        # Soportar tanto 'YYYY-MM-DDTHH:MM:SS' como 'YYYY-MM-DD HH:MM:SS'
        fecha_part = s.split('T')[0].split(' ')[0]
        hora_part  = s.split('T')[1] if 'T' in s else (s.split(' ')[1] if ' ' in s else '')
        partes_f = fecha_part.split('-')
        fecha_arg = f"{partes_f[2]}/{partes_f[1]}/{partes_f[0]}"
        if hora_part:
            # Tomar sólo HH:MM
            hhmm = hora_part[:5]
            return f"{fecha_arg} {hhmm}"
        return fecha_arg
    except Exception:
        return s


@app.template_global('dias_desde_fecha')
def dias_desde_fecha(fecha_str):
    """
    Retorna la cantidad de días transcurridos desde una fecha dada hasta hoy.
    Acepta 'YYYY-MM-DD' o ISO datetime. Si no se puede parsear, retorna un
    número grande (99999) para que la lógica del template trate la situación
    como "muy viejo / desconocido".
    """
    if not fecha_str:
        return 99999
    try:
        s = str(fecha_str).split('T')[0].split(' ')[0]
        fecha = datetime.strptime(s, '%Y-%m-%d').date()
        return (datetime.now().date() - fecha).days
    except Exception:
        return 99999


# =============================================================================
# HELPER: _calcular_gauges(saldos, cotizacion_valor, historico=False)
# Propósito: arma el dict de los 3 gauges de distribución (ARS, USD, Total).
#   Compartido por '/' (Inicio), '/gastos' y la API '/api/saldos'.
# =============================================================================
def _calcular_gauges(saldos, cotizacion_valor, historico=False):
    """Distribución para los 3 gauges circulares.

    - ARS / USD: Elías vs Mari en cada moneda (exacto, valores nativos).
    - Total: ARS vs USD de toda la caja.
        · historico=False: valúa los pesos a la cotización vigente
          (distribución *actual* de la caja).
        · historico=True: usa la suma de monto_usd congelado por fila
          (ars_total_usd vs usd_total_usd), fiel al valor de cada fecha,
          sin inventar una cotización anacrónica que no guardamos.
    """
    def _gauge(a, b):
        """(pct_a, pct_b) normalizados a 100, usando solo valores ≥ 0."""
        pa, pb = max(float(a), 0), max(float(b), 0)
        total = pa + pb
        if total <= 0:
            return 0.0, 0.0
        return round(pa / total * 100, 2), round(pb / total * 100, 2)

    cotizacion_valor = float(cotizacion_valor or 1.0)
    g_ars = _gauge(saldos['elias_ars'], saldos['mari_ars'])
    g_usd = _gauge(saldos['elias_usd'], saldos['mari_usd'])

    if historico:
        g_total = _gauge(saldos.get('ars_total_usd', 0.0),
                         saldos.get('usd_total_usd', 0.0))
    else:
        total_ars = float(saldos.get('elias_ars', 0.0)) + float(saldos.get('mari_ars', 0.0))
        total_usd = float(saldos.get('elias_usd', 0.0)) + float(saldos.get('mari_usd', 0.0))
        total_ars_en_usd = (total_ars / cotizacion_valor) if cotizacion_valor > 0 else 0.0
        g_total = _gauge(total_ars_en_usd, total_usd)

    return {
        'ars':   {'elias': g_ars[0],   'mari':  g_ars[1]},
        'usd':   {'elias': g_usd[0],   'mari':  g_usd[1]},
        'total': {'ars':   g_total[0], 'usd':   g_total[1]},
        # Valor informativo que el frontend muestra como "1 USD = AR$ X".
        'cotizacion': int(cotizacion_valor),
        # El frontend usa esto para ocultar la tasa "@ $X/USD" en modo histórico.
        'historico':  historico,
    }


# =============================================================================
# HELPER: gastos fijos activos → JSON para el form rápido (window.GASTOS_FIJOS)
# Compartido por /gastos y / (Inicio): ambos renderizan el form de movimiento.
# =============================================================================

def _gastos_fijos_json():
    """LISTA (no un string JSON) con los gastos fijos activos (descripcion +
    datos de cuota) que el frontend usa para poblar el select de descripciones
    cuando la categoría es 'Fijo' (variable global GASTOS_FIJOS en app.js).

    Devuelve la lista y NO `json.dumps(...)` a propósito: el template la
    imprime con `{{ gastos_fijos_json | tojson }}`, que escapa `<`, `>`, `&` y
    `'`. Un string de `json.dumps` entra al <script> con `| safe` y no escapa
    nada: un gasto fijo llamado `</script><script>alert(1)</script>` cerraba el
    <script> y ejecutaba código en /gastos y en el Inicio. (Comprobado.) El
    nombre del helper quedó por compatibilidad."""
    fijos_activos = database.obtener_gastos_fijos(solo_activos=True)
    return [
        {
            'descripcion': f['descripcion'],
            'es_cuota':    f['es_cuota'] or 0,
            'cuota_actual': f['cuota_actual'] or 0,
            'total_cuotas': f['total_cuotas'],
        }
        for f in fijos_activos
    ]


# =============================================================================
# RUTA: Inicio — home de la app con lo más usado de cada módulo
# URL: http://localhost:5000/
# =============================================================================

@app.route('/')
def index():
    """Inicio: home de la app. Tarjetas Gastos (form de movimiento),
    Saldos (tarjeta completa compartida con /gastos vía _tarjeta_saldos.html:
    título + selector de fecha + tabla + gauges → necesita `gauges` en el
    context, mismo cálculo que gastos()), Lactancia (cargar extracción +
    consumir partidas), Calendario (mini mes + pendientes, 100%
    server-render) y Rutina (qué hace cada uno AHORA + qué viene después:
    rut_home = _rut_payload de HOY, rango de 1 día — mismo helper que
    /rutina; lo consume rutina.js vía window.RUT_DATOS y lo renderiza
    home.js con window.Rutina.hoyAhora). `cfg` llega vía inject_config."""
    from datetime import date
    cfg    = config.cargar_config(CONFIG_FILE)
    saldos = database.calcular_saldos()

    # ── Gauges de distribución (mismo cálculo que /gastos) ────────────────────
    cotizacion_valor = float(cfg.get('cotizacion_valor') or 1.0)
    gauges = _calcular_gauges(saldos, cotizacion_valor)

    hoy_iso = date.today().isoformat()
    return render_template('index.html',
                           saldos=saldos,
                           gauges=gauges,
                           gastos_fijos_json=_gastos_fijos_json(),
                           lac_home=_home_lactancia_payload(),
                           cal_home=_home_calendario_payload(),
                           rut_home=_rut_payload(hoy_iso, hoy_iso))


# =============================================================================
# RUTA: PWA — manifest de instalación (ventana propia, sin barra de dirección)
# URL: GET /manifest.json
# =============================================================================
#
# QUÉ HABILITA: que Edge/Chrome muestren el botón "Instalar" en la barra de
# direcciones y que la app abra como ventana propia (`display: standalone`).
#
# POR QUÉ ES UNA RUTA Y NO UN ARCHIVO SUELTO EN static/:
#   a. Tiene que colgar de la RAÍZ. El `scope` de un manifest no puede subir
#      de carpeta: servido desde /static/ el scope máximo sería /static/.
#   b. El Content-Type tiene que ser `application/manifest+json`. Flask sirve
#      los estáticos como `application/json` y algunos validadores chillan.
#   c. Los colores salen de `paleta_light` EN CALIENTE, así siguen lo que se
#      guarde en Settings → Paleta. Cero hex escrito a mano acá (regla 1).
#
# FUERA DEL LOGIN: el endpoint 'manifest' está listado en `rutas_publicas` de
# auth.py. El navegador pide el manifest antes de que haya sesión; si cayera
# en el redirect al login leería el HTML del login como manifest, y no habría
# botón de instalar. Los PNG ya son públicos: viven en static/.
#
# EL SERVICE WORKER ES OTRA RUTA (/sw.js, acá abajo) y el botón de instalar
# nunca lo necesitó. ESTE MANIFEST NO SE CACHEA, y no por olvido: el service
# worker atiende una LISTA BLANCA de /static/, así que esta ruta —que arma los
# colores leyendo la paleta EN CALIENTE— queda afuera por construcción, igual
# que las páginas y las rutas /api/*. Nadie tiene que acordarse de excluirla.
# =============================================================================

@app.route('/manifest.json')
def manifest():
    import json
    cfg     = config.cargar_config(CONFIG_FILE)
    paleta  = cfg.get('paleta_light') or {}
    oscura  = cfg.get('paleta_dark') or {}

    datos = {
        'id':          '/',
        'name':        'Núcleo',
        'short_name':  'Núcleo',
        'description': 'Nuestra familia: gastos, lactancia, calendario y rutina.',
        'start_url':   '/',
        'scope':       '/',
        'display':     'standalone',
        'lang':        'es-AR',
        'dir':         'ltr',
        # Barra de título de la ventana = el color del banner superior. El
        # `.site-header` es vidrio (`--color-superficie` al 62%), y un manifest
        # no sabe de `color-mix`: se usa el color base de ese banner.
        #
        # Va el valor OSCURO a propósito (pedido del usuario, 2026-08-26). Este
        # color lo usa el sistema para pintar el marco ANTES de que cargue la
        # página; recién ahí el MutationObserver de `base.html` lo ajusta al
        # tema real. Arrancar oscuro y pasar a claro molesta menos que al
        # revés, y con el tema en dark —el caso habitual acá— ya no hay salto:
        # el color de arranque es exactamente el que va a quedar.
        'theme_color':      oscura.get('superficie'),
        'background_color': paleta.get('fondo'),
        'icons': [
            {'src':   url_for('static', filename='img/icon-192.png'),
             'sizes': '192x192', 'type': 'image/png', 'purpose': 'any'},
            {'src':   url_for('static', filename='img/icon-512.png'),
             'sizes': '512x512', 'type': 'image/png', 'purpose': 'any'},
            # Maskable: va a sangre y con ~10% de aire, porque Android recorta
            # el ícono con la forma del launcher (círculo, gota, rombo).
            {'src':   url_for('static', filename='img/icon-512-maskable.png'),
             'sizes': '512x512', 'type': 'image/png', 'purpose': 'maskable'},
        ],
    }

    # Si a la paleta le faltara una clave, mejor omitir el campo que mandar
    # null: un color inválido invalida el manifest entero y se cae el botón.
    datos = {k: v for k, v in datos.items() if v is not None}

    return Response(json.dumps(datos, ensure_ascii=False, indent=2),
                    mimetype='application/manifest+json')


# =============================================================================
# RUTA: PWA — service worker (+ su interruptor de apagado)
# URL: GET /sw.js
# =============================================================================
#
# QUÉ SIRVE: una de las dos mitades de `templates/sw.js`. Ese archivo NO es un
# template Jinja aunque viva en templates/ (leer su encabezado): se lee como
# TEXTO PLANO y se le reemplaza el marcador `__VERSION__` por
# `_static_version()`, la misma versión que usa el cache-busting de los
# estáticos.
#
# POR QUÉ NO SE USA render_template():
#   a. Dispara TODOS los context processors, incluido `inject_notif_badge`,
#      que evalúa las notificaciones de todos los módulos (varias queries +
#      leer config.json). El navegador re-pide /sw.js en CADA navegación para
#      chequear si cambió: con render_template, cada carga de página pagaría
#      DOS veces la cuenta de notificaciones.
#   b. Jinja se comería cualquier `{{ }}` o `{# #}` que aparezca dentro del
#      JavaScript y devolvería un archivo roto.
#
# POR QUÉ ES UNA RUTA Y NO UN ARCHIVO EN static/: mismo argumento que el
# manifest de arriba, pero acá es una condición dura del navegador. Un service
# worker solo controla las URLs que cuelgan de su propio path: servido desde
# /static/sw.js su alcance máximo sería /static/ y no controlaría NINGUNA
# página. Tiene que colgar de la RAÍZ.
#
# CACHE-CONTROL EXPLÍCITO (`no-cache`): no significa "no lo guardes", significa
# "guardalo pero revalidá SIEMPRE antes de usarlo". Es la contracara del
# `updateViaCache: 'none'` del registro en base.html: si el archivo quedara
# cacheado por HTTP, el chequeo de actualización compararía contra la copia
# vieja y el service worker podría quedar pegado hasta 24 h. Un kill switch que
# tarda un día en llegar no es un kill switch.
#
# FUERA DEL LOGIN: el endpoint 'service_worker' está en `rutas_publicas` de
# auth.py. Si cayera en el redirect al login, el navegador recibiría el HTML
# del login donde espera JavaScript y el registro falla con "unsupported MIME
# type (text/html)". Es PEOR que el caso del manifest porque se repite en cada
# navegación. No expone nada: es código, sin datos de la familia adentro.
#
# DOS MODOS, según `sw_enabled` de config.json (se cambia EN CALIENTE, sin
# deploy ni reinicio, porque `cargar_config()` lee el disco en cada llamada):
#   * False (default) → LÁPIDA: un SW que borra las cachés, se desregistra y
#     suelta el control. Sin fetch handler, así que la app queda idéntica.
#   * True            → el SW real: precachea el esqueleto (CSS, JS global y
#     fuentes) y atiende una LISTA BLANCA — solo GET, solo de este origen,
#     solo bajo /static/. Las 13 páginas (que se renderizan ACÁ, con los saldos
#     YA ADENTRO del HTML), las rutas /api/*, el manifest, este mismo /sw.js,
#     el login y el CSV quedan afuera POR CONSTRUCCIÓN: la ruta que se escriba
#     mañana nace protegida sin que nadie tenga que acordarse de excluirla.
#     El porqué está escrito adentro de `templates/sw.js`; lo que NO se puede
#     hacer es convertir esa lista blanca en lista negra (tests/test_sw.py la
#     congela).
# =============================================================================

# Lápida de EMERGENCIA. Es la misma idea que la mitad LAPIDA de
# `templates/sw.js`, escrita acá a mano para el caso en que ese archivo no se
# pueda leer (se borró, se renombró, un permiso raro en PROD, se le tocaron los
# marcadores). Duplicar estas pocas líneas es a propósito: si el ÚNICO camino
# de apagado dependiera de un archivo del disco, un archivo faltante dejaría a
# los clientes clavados con el service worker viejo y sin forma de rescatarlos
# desde el servidor. Va sin comentarios y en una sola pieza para que sea
# difícil de romper.
_SW_LAPIDA_EMERGENCIA = """self.addEventListener('install', function () { self.skipWaiting(); });
self.addEventListener('activate', function (evento) {
    evento.waitUntil(Promise.resolve()
        .then(function () { return typeof caches === 'undefined' ? null : caches.keys(); })
        .then(function (nombres) {
            return Promise.all((nombres || []).map(function (n) { return caches.delete(n); }));
        })
        .catch(function () { })
        .then(function () { return self.registration.unregister(); })
        .then(function () { return self.clients.claim(); })
        .catch(function () { }));
});
"""


def _sw_seccion(texto, nombre):
    """
    Corta de `templates/sw.js` la mitad marcada con
    `// ==== INICIO <nombre> ====` ... `// ==== FIN <nombre> ====`.
    Devuelve `None` si los marcadores no están (archivo editado a mano, mitad
    borrada sin querer): quien llama decide qué hacer con esa falla, y acá la
    decisión es servir la lápida.

    Es un corte por texto y no un `import` ni un parser: el archivo es
    JavaScript, Python no lo entiende, y lo único que necesitamos es quedarnos
    con un pedazo.
    """
    ini = texto.find('// ==== INICIO %s ====' % nombre)
    fin = texto.find('// ==== FIN %s ====' % nombre)
    if ini == -1 or fin == -1 or fin <= ini:
        return None
    return texto[ini:fin]


# El navegador re-pide /sw.js en CADA navegación para chequear si cambió. Si
# algo está roto, loguearlo en cada request llena `logs/` con la misma línea
# repetida justo el día que hay que abrirlo para entender qué pasó. Se avisa
# una vez, y se vuelve a habilitar el aviso recién cuando el archivo se lee
# bien de nuevo.
_sw_aviso_dado = False


@app.route('/sw.js')
def service_worker():
    global _sw_aviso_dado

    cfg = config.cargar_config(CONFIG_FILE)
    # `is True` y no verdad de Python. Este flag no tiene UI a propósito: se
    # edita a mano en config.json, apurado y con la app rota. Todos los valores
    # de alrededor son strings, así que el reflejo es escribir `"false"` entre
    # comillas — que es un string no vacío, o sea VERDADERO, y prendería el
    # service worker que se quería apagar, sin ningún error que lo explique.
    # Cualquier cosa que no sea el booleano JSON `true` cae en la lápida, que
    # es el lado seguro. Mismo criterio que `auth_disabled is True` en auth.py.
    modo = 'ACTIVO' if cfg.get('sw_enabled') is True else 'LAPIDA'

    cuerpo = None
    motivo = None
    try:
        # Se abre en binario y se decodifica a mano tolerando bytes raros. Con
        # `encoding='utf-8'` un archivo guardado en ANSI tira UnicodeDecodeError
        # — que NO es OSError, así que se escapaba del except y la ruta salía
        # 500. Y este archivo tiene acentos y vive en Windows, donde
        # `Set-Content` sin `-Encoding utf8` escribe en el codepage del sistema:
        # el caso no es hipotético.
        #
        # Un 500 acá es PEOR que servir la lápida: el navegador da el chequeo de
        # actualización por fallido y deja vivo el service worker que ya tenía
        # instalado. O sea, exactamente el teléfono clavado del que esta ruta
        # tiene que poder rescatar.
        with open(os.path.join(BASE_DIR, 'templates', 'sw.js'), 'rb') as f:
            cuerpo = _sw_seccion(f.read().decode('utf-8', errors='replace'), modo)
        if cuerpo is None:
            motivo = 'faltan los marcadores'
    except Exception as e:
        motivo = str(e)

    # No alcanza con que la sección exista: tiene que tener algo adentro, y si
    # es la lápida, tiene que saber suicidarse. Si alguien vacía esa mitad y
    # deja los marcadores puestos (un merge mal resuelto, un editor que se come
    # un bloque), `_sw_seccion` devuelve el marcador solo — un string no vacío —
    # y el apagado quedaría roto EN SILENCIO: el navegador acepta el archivo,
    # reinstala, y no pasa nada. Es justo el modo de falla contra el que se
    # escribió la lápida de emergencia.
    if (cuerpo is None or not cuerpo.strip()
            or (modo == 'LAPIDA' and 'unregister' not in cuerpo)):
        # Fallar SIEMPRE del lado seguro: se sirve la LÁPIDA incluso con el flag
        # pidiendo el SW activo. Un service worker que se apaga solo es un
        # problema visible y reversible (se vuelve a prender); uno que se queda
        # sirviendo código viejo en el teléfono de Mari, no.
        if not _sw_aviso_dado:
            log(f"AVISO: /sw.js sirve la lápida de emergencia "
                f"(modo pedido: {modo}; motivo: {motivo or 'la sección quedó vacía'}). "
                f"Este aviso sale una sola vez hasta que el archivo vuelva a leerse bien.")
            _sw_aviso_dado = True
        cuerpo = _SW_LAPIDA_EMERGENCIA
    else:
        _sw_aviso_dado = False

    # El reemplazo va a mano, sin Jinja (ver el POR QUÉ de arriba). `.replace`
    # de un marcador que no está no rompe nada: devuelve el texto igual.
    cuerpo = cuerpo.replace('__VERSION__', _static_version())

    resp = Response(cuerpo, mimetype='application/javascript')
    resp.headers['Cache-Control'] = 'no-cache'
    return resp


# =============================================================================
# PUSH: a quién avisarle (tabla push_suscripciones)
# =============================================================================
#
# ACÁ NO SE MANDA NINGÚN AVISO. Estas dos rutas solo guardan y borran el
# "buzón" que el navegador abre en el servicio de push (FCM / Mozilla /
# Apple). El envío vive más abajo, en su propio bloque, y el motor que
# decide cuándo, más abajo todavía.
#
# LAS DOS VAN PROTEGIDAS (NO entran en `rutas_publicas` de auth.py). Son
# justamente las que atan un endpoint a una persona: sin sesión no hay a quién
# atarlo, y abiertas dejarían que cualquiera se anote para recibir los avisos
# de esta casa.
#
# UNA SUSCRIPCIÓN ES DE UN NAVEGADOR, NO DE UNA PERSONA — ver el comentario de
# la tabla en database.py.

# Largos y formas de lo que manda el navegador. Nada de esto es de confianza:
# un POST puede traer cualquier cosa, y lo que llegue termina en una fila, en
# el dump lógico y en el backup diario.
_PUSH_ENDPOINT_MAX = 1000          # los reales andan por 200-400 caracteres
_PUSH_CLAVE_RE = _re.compile(r'^[A-Za-z0-9_\-]+=*$')   # base64url, con o sin relleno

# Los únicos hosts a los que se le puede mandar un aviso.
#
# POR QUÉ UNA LISTA BLANCA Y POR QUÉ ACÁ: hoy el endpoint es un dato guardado y
# no molesta a nadie. Desde que se prenda el envío, ese string es un destino al
# que el servidor le hace un POST — y el servicio corre adentro de la red de
# casa. Un endpoint dado de alta como `https://192.168.1.1/admin` convierte cada
# aviso en un pedido del servidor a un host interno que desde afuera no se
# alcanza; uno apuntando afuera recibe los avisos de la familia (cifrados, pero
# con los metadatos: cuándo, cuántos, a quién). Se valida acá, que es cuando el
# dato entra, y no allá, que es cuando ya es tarde.
#
# Si algún día un navegador estrena un host nuevo, el alta falla con un mensaje
# claro en pantalla y se agrega una línea acá. Falla visible y barata, que es
# lo contrario de descubrirlo cuando los avisos dejan de llegar.
_PUSH_HOSTS = (
    'fcm.googleapis.com',                    # Chrome, Edge, Android
    'android.googleapis.com',                # FCM viejo, todavía en la vuelta
    'updates.push.services.mozilla.com',     # Firefox
    'web.push.apple.com',                    # Safari / iOS (el de Mari)
)
_PUSH_HOSTS_SUFIJO = (
    '.notify.windows.com',                   # WNS, un subdominio por región
)


def _push_endpoint_valido(endpoint):
    """
    Devuelve el endpoint normalizado, o tira `ValueError` si no es de un
    servicio de push conocido.

    Se compara el HOSTNAME parseado, nunca un `startswith` sobre la URL entera:
    `https://fcm.googleapis.com.evil.com/x` empieza con el host bueno y no lo es.
    """
    from urllib.parse import urlparse

    try:
        partes = urlparse(endpoint)
    except ValueError:
        raise ValueError("El endpoint de la suscripción no es una URL válida.")

    # https y nada más: los cuatro servicios lo sirven así y no existe un
    # endpoint http. El esquema se normaliza a minúsculas para que `HTTPS://` y
    # `https://` no terminen siendo dos filas para el mismo teléfono.
    if partes.scheme.lower() != 'https' or not partes.hostname:
        raise ValueError("El endpoint de la suscripción tiene que ser una URL https.")

    host = partes.hostname.lower()
    if host not in _PUSH_HOSTS and not host.endswith(_PUSH_HOSTS_SUFIJO):
        raise ValueError(
            "El endpoint no es de un servicio de push conocido. "
            "Si es un navegador nuevo, hay que sumar su host a _PUSH_HOSTS.")

    return partes._replace(scheme='https', netloc=partes.netloc.lower()).geturl()


def _push_leer_suscripcion(con_claves=True):
    """
    Lee la suscripción del POST y la valida. Devuelve `(endpoint, p256dh, auth)`
    (las claves vienen `''` si `con_claves=False`, que es el caso de la baja).

    Acepta las DOS formas a propósito: los campos sueltos de un form (como el
    resto de la app) y el JSON que sale de `PushSubscription.toJSON()`, que
    trae las claves anidadas en `keys`. Así el front de la etapa que viene
    puede mandar la suscripción tal cual se la dio el navegador, sin
    desarmarla. El form gana si están los dos.

    Lanza `ValueError` con el motivo (→ 400).
    """
    datos = request.form
    if not datos or not (datos.get('endpoint') or '').strip():
        cuerpo = request.get_json(silent=True)
        if not isinstance(cuerpo, dict):
            cuerpo = {}
        claves = cuerpo.get('keys')
        if not isinstance(claves, dict):
            claves = {}
        datos = {
            'endpoint': cuerpo.get('endpoint') or '',
            'p256dh':   cuerpo.get('p256dh') or claves.get('p256dh') or '',
            'auth':     cuerpo.get('auth') or claves.get('auth') or '',
        }

    endpoint = str(datos.get('endpoint') or '').strip()
    if not endpoint:
        raise ValueError("Falta el endpoint de la suscripción.")
    if len(endpoint) > _PUSH_ENDPOINT_MAX:
        raise ValueError("El endpoint de la suscripción es demasiado largo.")
    # Sin caracteres de control. Un \r\n acá termina en un cliente HTTP cuando
    # se empiece a mandar de verdad, y un \x00 va a la fila, al dump lógico y
    # a todos los backups.
    if any(c < ' ' or c == '\x7f' for c in endpoint):
        raise ValueError("El endpoint de la suscripción tiene caracteres inválidos.")

    endpoint = _push_endpoint_valido(endpoint)

    if not con_claves:
        return endpoint, '', ''

    # Sin el relleno base64. La MISMA clave con y sin '=' son dos strings
    # distintos, y el upsert compara strings: alternar entre las dos formas
    # sería una escritura real cada vez, sin que haya cambiado nada.
    p256dh = str(datos.get('p256dh') or '').strip().rstrip('=')
    auth   = str(datos.get('auth') or '').strip().rstrip('=')
    # p256dh = punto P-256 sin comprimir (65 bytes → 87-88 chars base64url).
    # auth   = 16 bytes de secreto (→ 22-24 chars). Los rangos van holgados
    # para no pelearse con el relleno, pero acotados: sin ellas el aviso no se
    # puede cifrar, y una clave "cualquier cosa" es una fila que no va a
    # funcionar nunca.
    for valor, campo, minimo, maximo in (
        (p256dh, 'p256dh', 80, 128),
        (auth,   'auth',   16,  32),
    ):
        if not valor:
            raise ValueError(f"Falta la clave {campo} de la suscripción.")
        if not (minimo <= len(valor) <= maximo) or not _PUSH_CLAVE_RE.match(valor):
            raise ValueError(f"La clave {campo} de la suscripción no tiene el formato esperado.")

    return endpoint, p256dh, auth


@app.route('/api/push/alta', methods=['POST'])
def api_push_alta():
    """
    Guarda (o refresca) la suscripción del navegador que hace el pedido.

    LA PERSONA Y EL EMAIL SALEN DE LA SESIÓN, NUNCA DEL POST. Si el cliente
    manda `persona=mari`, se ignora: el POST lo escribe el navegador y puede
    decir cualquier cosa. La identidad la resuelve `_persona_actual()`, que
    además ya contempla el bypass DEV (ahí el email es `dev@local`, que no
    está mapeado, y manda la clave `persona_dev` de config.json).

    Repetir el alta con los mismos datos es un no-op REAL en la base — ver
    `guardar_suscripcion_push()` en database.py y el porqué del WHERE.
    """
    from flask import session as flask_session
    try:
        endpoint, p256dh, auth = _push_leer_suscripcion()
        cfg = config.cargar_config(CONFIG_FILE)
        persona = _persona_actual(cfg)
        user_email = (flask_session.get('user_email') or '').strip().lower()
        database.guardar_suscripcion_push(
            endpoint, p256dh, auth, persona, user_email,
            request.headers.get('User-Agent', ''),
        )
        if _es_ajax():
            return jsonify({'ok': True, 'persona': persona})
        return redirect(url_for('index'))
    except ValueError as e:
        if _es_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 400
        return redirect(url_for('index'))
    except Exception as e:
        log(f"ERROR: alta de suscripción push falló: {e}")
        if _es_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 500
        return redirect(url_for('index'))


@app.route('/api/push/baja', methods=['POST'])
def api_push_baja():
    """
    Borra la suscripción de este navegador.

    Que el endpoint NO exista no es un error: el navegador puede pedir la baja
    de algo que ya se borró de este lado (un logout desde otro lado, otra
    pestaña, la app reinstalada). Responde `ok` igual, con `borradas` para el
    que quiera mirarlo.

    SOLO SE BORRA LO PROPIO: el email sale de la sesión y acota el DELETE. Sin
    eso alcanzaba con conocer el endpoint del otro para dejarlo sin avisos.
    """
    from flask import session as flask_session
    try:
        endpoint, _, _ = _push_leer_suscripcion(con_claves=False)
        user_email = (flask_session.get('user_email') or '').strip().lower()
        borradas = database.borrar_suscripcion_push(endpoint, user_email)
        if _es_ajax():
            return jsonify({'ok': True, 'borradas': borradas})
        return redirect(url_for('index'))
    except ValueError as e:
        if _es_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 400
        return redirect(url_for('index'))
    except Exception as e:
        log(f"ERROR: baja de suscripción push falló: {e}")
        if _es_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 500
        return redirect(url_for('index'))


# =============================================================================
# PUSH: mandar un aviso de verdad (pywebpush)
# =============================================================================
#
# ACÁ SÍ SE MANDA. Es lo único de este dominio que le habla al servicio de
# push, y tiene DOS disparadores, ninguno más:
#
#   1. El botón "Mandarme un aviso de prueba" de Settings (abajo). Es el
#      diagnóstico del canal y NO mira `push_enabled`, a propósito.
#   2. El motor de avisos automáticos, más abajo en este mismo archivo
#      (`_push_ciclo`). Ese SÍ mira `push_enabled`, y encima tiene frenos
#      propios: horas de silencio y topes por vuelta y por día.
#
# Un tercer llamador a `_push_enviar()` sería, por definición, un camino de
# envío que nadie revisó. Hay un test que los cuenta
# (`TestUnSoloCaminoDeEnvio` en tests/test_push_suscripciones.py).
#
# ┌──────────────────────────────────────────────────────────────────────────┐
# │ LA REGLA DEL PAYLOAD:  EL AVISO NUNCA LLEVA PLATA.                       │
# └──────────────────────────────────────────────────────────────────────────┘
#
# Un push se lee en la PANTALLA BLOQUEADA: sin desbloquear el teléfono, sin
# sesión, y lo ve cualquiera que esté cerca — en la mesa, en el colectivo, en
# la mano de un nene. Así que el payload no lleva montos, ni saldos, ni
# nombres de banco, ni de quién es la cuenta. Lleva el QUÉ y un LINK; la plata
# se mira adentro de la app, con sesión.
#
# Eso NO se deja a criterio de cada uno: el payload lo arma `_push_payload()`,
# que tiene tres claves y ninguna más. Un aviso que quiera decir "entraron
# $50.000" tiene que decir "entró un movimiento" y linkear a /gastos. La misma
# regla está escrita en el handler `push` de templates/sw.js, que es donde el
# texto termina apareciendo en la pantalla de alguien.

# Las ÚNICAS claves que cruzan al teléfono. Cerrada a propósito: si mañana
# hace falta una cuarta, que sea una decisión con esta lista delante.
_PUSH_PAYLOAD_CLAVES = ('titulo', 'cuerpo', 'url')

# Cuánto se espera a cada servicio de push antes de darlo por perdido. VA SÍ O
# SÍ: `pywebpush` sin `timeout` explícito se lo pasa a `requests` como `None`,
# o sea SIN límite. Un FCM que no contesta dejaba el worker de Flask colgado
# para siempre y la página girando del otro lado.
_PUSH_TIMEOUT = 3

# Y un techo para la tanda entera, porque el de arriba es POR teléfono y los
# envíos van de a uno: con cuatro dispositivos mudos (Elías y Mari, celular y
# notebook) eran 20 segundos de un solo request, con el botón clavado en
# "Mandando...". Justo el diagnóstico que tiene que contestar rápido era el que
# más tardaba. Pasado el techo se corta y se devuelve lo que se alcanzó a
# mandar: los que quedaron afuera se reintentan en el próximo aviso.
_PUSH_TOPE_TANDA = 10

# Cuánto guarda el servicio el aviso si el teléfono está apagado. Un minuto:
# esto es una prueba de canal, y un "andá a Settings" que llega media hora
# después no le sirve a nadie. Los avisos de verdad elegirán el suyo.
_PUSH_TTL = 60


class _PushSinClaves(Exception):
    """Faltan las VAPID (o el contacto) en config.json. NO es un error de
    programa: es una config incompleta, y se contesta como tal."""


def _push_payload(titulo, cuerpo, url):
    """
    El JSON que viaja al teléfono. TRES claves, ni una más (ver la regla de
    arriba). `url` va RELATIVA (`/settings`, `/lactancia`): la resuelve el
    service worker contra su propio origen.

    POR QUÉ RELATIVA Y NO ABSOLUTA: el servidor no sabe su propia dirección
    pública. `cfg["ngrok_domain"]` es un hostname pelado, sin esquema, y en
    DEV está vacío; armar la absoluta acá sería adivinar, y el aviso quedaría
    pegado al dominio que había el día que se escribió. El service worker, en
    cambio, sabe de dónde salió.
    """
    url = (url or '/').strip() or '/'
    if not url.startswith('/'):
        raise ValueError("La url del aviso tiene que ser relativa (empezar con '/').")
    return {
        'titulo': str(titulo or 'Núcleo'),
        'cuerpo': str(cuerpo or ''),
        'url': url,
    }


def _push_claves_vapid(cfg=None):
    """
    Devuelve `(secreta, contacto)` listas para firmar, o tira `_PushSinClaves`
    con un texto que dice QUÉ falta y cómo arreglarlo.

    ESTÁ SEPARADA DEL ENVÍO PARA QUE SE PUEDA PREGUNTAR ANTES. El
    motor de avisos automáticos guarda el estado (las claves ya avisadas)
    ANTES de mandar nada, porque un guardado que falla después de mandar
    reanuncia el mismo flanco cada 10 minutos para siempre. Pero si las VAPID
    están rotas, guardar primero significaría marcar como "avisado" algo que
    no sonó en ningún lado — y el día que se arregle el config.json el motor
    diría "ya avisé todo" sin que nunca hubiera sonado nada. Con la validación
    acá afuera, el motor pregunta primero, no guarda y deja el flanco
    pendiente. El envío la sigue llamando igual: es la misma puerta.

    (Escrita sin paréntesis a propósito donde se la nombra en prosa: hay un
    test que CUENTA las apariciones de `_push_enviar` seguido de paréntesis
    para que no aparezca un camino de envío nuevo sin que nadie lo decida.)
    """
    cfg = cfg if cfg is not None else config.cargar_config(CONFIG_FILE)
    secreta = (cfg.get('push_vapid_secreta') or '').strip()
    publica = (cfg.get('push_vapid_publica') or '').strip()
    contacto = (cfg.get('push_contacto_mailto') or '').strip()
    if not secreta or not publica or not contacto:
        raise _PushSinClaves(
            "Faltan las claves VAPID. Generarlas con "
            "`python TempScripts/generar_vapid.py` y pegar "
            "push_vapid_publica, push_vapid_secreta y push_contacto_mailto "
            "en config.json.")

    # Que la clave ESTÉ no quiere decir que SIRVA. Una mal copiada, truncada o
    # con un salto de línea adentro revienta al deserializarla, y eso pasaba
    # adentro del bucle de envío: caía en el except de cada teléfono, la ruta
    # terminaba en el 502 genérico y le decía a la persona "probá desactivar y
    # volver a activar los avisos". O sea, la mandaba a re-suscribir el
    # teléfono por un problema que está en el config.json del servidor — y por
    # más que lo hiciera, iba a fallar igual. Se chequea UNA vez, antes de
    # empezar, y una clave rota se contesta igual que una clave ausente.
    try:
        from py_vapid import Vapid
        Vapid.from_string(secreta)
    except Exception as e:
        raise _PushSinClaves(
            "La clave VAPID está cargada pero no es válida "
            f"({type(e).__name__}). Regenerar el par con "
            "`python TempScripts/generar_vapid.py` y pegarlo de nuevo en "
            "config.json.")
    return secreta, contacto


def _push_enviar(filas, payload, cfg=None, ttl=None):
    """
    Manda `payload` a cada suscripción de `filas`. Devuelve
    `(enviados, borradas)`.

    Tira `_PushSinClaves` si el par VAPID o el contacto no están cargados —
    que es una config a medio hacer, no una falla, y se contesta con un
    mensaje que dice qué hacer en vez de un 500 que no dice nada.

    `ttl` en segundos: cuánto guarda el servicio de push el aviso si el
    teléfono está apagado. Sin pasarlo va `_PUSH_TTL`, el del botón de
    prueba; los avisos automáticos mandan el suyo (`_PUSH_TTL_AVISO`), que es
    mucho más largo y está justificado allá abajo.

    UN ENVÍO QUE FALLA NO FRENA A LOS DEMÁS: son teléfonos distintos y el de
    Mari no tiene por qué quedarse sin aviso porque el de Elías se rompió.

    404 / 410 = SUSCRIPCIÓN MUERTA, y el servicio de push lo dice así: la app
    se desinstaló, se limpiaron los datos del navegador, el buzón caducó. Esa
    fila no va a funcionar NUNCA MÁS, así que se borra acá mismo. Si no, cada
    envío futuro la reintenta, paga el timeout y ensucia el log para siempre.
    Cualquier otro error (un 500 del servicio, la red caída) se loguea y se
    deja la fila quieta: eso puede andar la próxima.
    """
    import json
    from pywebpush import webpush, WebPushException

    secreta, contacto = _push_claves_vapid(cfg)
    ttl = _PUSH_TTL if ttl is None else ttl

    cuerpo = json.dumps(payload, ensure_ascii=False)
    enviados = 0
    borradas = 0
    arranque = time.monotonic()

    for fila in filas:
        if time.monotonic() - arranque > _PUSH_TOPE_TANDA:
            log(f"AVISO: se cortó la tanda de push por tiempo "
                f"({enviados} enviados, quedaron sin intentar los demás).")
            break
        endpoint = fila['endpoint']
        suscripcion = {
            'endpoint': endpoint,
            # Las claves se guardan SIN el relleno base64 (ver
            # `_push_leer_suscripcion`). `pywebpush` lo repone solo antes de
            # decodificar, así que van tal cual salieron de la base.
            'keys': {'p256dh': fila['p256dh'], 'auth': fila['auth']},
        }
        try:
            webpush(
                subscription_info=suscripcion,
                data=cuerpo,
                vapid_private_key=secreta,
                # `aud` y `exp` los completa pywebpush solo, a partir del
                # endpoint. Acá va únicamente el `sub`: a quién le reclama el
                # servicio de push si la app se manda una macana.
                vapid_claims={'sub': contacto},
                ttl=ttl,
                timeout=_PUSH_TIMEOUT,
            )
            enviados += 1
        except WebPushException as e:
            # `status_code` es una property de la excepción que sabe leer tanto
            # una respuesta de `requests` como una de `aiohttp`. Va adentro de
            # un try porque es código que corre sobre una respuesta que ya
            # salió mal: si ahí adentro explota algo, el envío igual tiene que
            # seguir con los demás teléfonos.
            try:
                estado = e.status_code
            except Exception:
                estado = getattr(getattr(e, 'response', None), 'status_code', None)
            if estado in (404, 410):
                try:
                    borradas += database.borrar_suscripcion_push(
                        endpoint, fila['user_email'])
                except Exception as e2:
                    log(f"AVISO: no se pudo borrar la suscripción muerta: {e2}")
                log(f"AVISO: suscripción push muerta ({estado}), se borró la fila.")
            else:
                # El endpoint NO se loguea: es el buzón de un teléfono, y quien
                # lo tiene puede mandarle avisos a ese aparato. El log se lee,
                # se copia y se manda por chat.
                #
                # ⚠ POR ESO TAMPOCO VA LA EXCEPCIÓN CRUDA. `requests` mete la
                # URL COMPLETA en el texto de sus errores ("Max retries exceeded
                # with url: /fcm/send/<endpoint>"), así que un `{e}` pelado
                # filtraba el endpoint justo en el caso más común: la red que se
                # cayó. Va el tipo, que es lo único que sirve para diagnosticar.
                log(f"AVISO: no se pudo mandar el push "
                    f"(estado {estado}, {type(e).__name__}).")
        except Exception as e:
            log(f"AVISO: falló el envío de un push ({type(e).__name__}).")

    return enviados, borradas


@app.route('/api/push/prueba', methods=['POST'])
def api_push_prueba():
    """
    Manda un aviso de prueba a los navegadores de QUIEN LO PIDE.

    PARA QUÉ EXISTE: es lo único que separa "el canal no anda" de "no hay nada
    que avisar". Sin esto, la primera vez que un aviso no llega hay que
    adivinar entre seis capas —permiso del navegador, service worker
    registrado, suscripción viva, claves VAPID, el servicio de push, la ruta
    que manda— y se van dos horas. Con esto, o llega o dice por qué no.

    PROTEGIDA (no está en `rutas_publicas`) y ACOTADA A LO PROPIO: se le manda
    solo a las suscripciones del email de la sesión. Nadie puede hacerle sonar
    el teléfono al otro, ni siquiera con sesión válida.

    ⚠ NO MIRA `push_enabled`, Y ES A PROPÓSITO. Ese flag apaga los avisos
    AUTOMÁTICOS (los que van a correr solos en la etapa del scheduler); este
    botón no es un aviso automático, es el diagnóstico del canal. Si
    respetara el flag, para probar si el canal anda habría que prender antes
    los avisos automáticos — o sea, encender la cosa que uno todavía no sabe
    si funciona, que es exactamente al revés de lo que hay que hacer. Y no
    puede molestar a nadie: lo dispara un click, va solo a los dispositivos de
    quien lo apretó, y manda UN aviso por click.

    Respuestas (siempre JSON, nunca un 500 por config a medias):
      200 {'ok': True,  'enviados': n}
      409 {'ok': False, 'error': ...}   este navegador no está suscripto
      503 {'ok': False, 'error': ...}   faltan las claves VAPID
    """
    from flask import session as flask_session
    email = (flask_session.get('user_email') or '').strip().lower()

    try:
        # Por EMAIL y no por persona: lo que se está probando es el canal de
        # la cuenta que está logueada. En DEV el email es `dev@local`, que es
        # el mismo con el que se guardó el alta, así que también funciona.
        filas = [f for f in database.obtener_suscripciones_push()
                 if (f['user_email'] or '').strip().lower() == email]
    except Exception as e:
        log(f"ERROR: no se pudieron leer las suscripciones push: {e}")
        return jsonify({'ok': False, 'error': 'No se pudieron leer las suscripciones.'}), 500

    if not filas:
        return jsonify({
            'ok': False,
            'error': 'Todavía no hay ningún dispositivo suscripto en esta cuenta. '
                     'Activá los avisos primero.',
        }), 409

    payload = _push_payload(
        'Núcleo',
        'Si ves esto, los avisos funcionan.',
        '/settings',
    )

    try:
        enviados, borradas = _push_enviar(filas, payload)
    except _PushSinClaves as e:
        # Config a medio hacer, NO un error de programa: 503 con el texto que
        # dice qué falta. Un 500 acá mandaba a buscar el bug adentro del
        # código cuando lo que faltaba era pegar tres líneas en config.json.
        return jsonify({'ok': False, 'error': str(e)}), 503
    except Exception as e:
        log(f"ERROR: el aviso de prueba falló: {e}")
        return jsonify({'ok': False, 'error': 'No se pudo mandar el aviso.'}), 500

    if not enviados:
        return jsonify({
            'ok': False,
            'enviados': 0,
            'borradas': borradas,
            'error': 'No se pudo entregar el aviso en ningún dispositivo. '
                     'Probá desactivar y volver a activar los avisos.',
        }), 502

    return jsonify({'ok': True, 'enviados': enviados, 'borradas': borradas})




# =============================================================================
# PUSH: el motor que decide CUÁNDO avisar (y los frenos que lo sujetan)
# =============================================================================
#
# Esto es lo único de este dominio que corre SOLO, sin que nadie apriete nada.
#
# ┌──────────────────────────────────────────────────────────────────────────┐
# │ TODO ESTE BLOQUE SALE DE UNA SOLA FRASE:  UN PUSH NO SE PUEDE DESAVISAR. │
# └──────────────────────────────────────────────────────────────────────────┘
#
# Un mail de más se borra, un puntito de más en la campana se ignora. Un
# teléfono que sonó a las 3 de la mañana ya sonó, y el que se quemó con dos
# noches de pitidos apaga los avisos para siempre — y ahí no se pierde un
# aviso, se pierde el canal. De ahí salen el interruptor, las horas de
# silencio, los dos topes y el TTL corto: todos frenan hacia el mismo lado.
#
# EL INTERRUPTOR: `push_enabled` (config.json, leído EN CALIENTE en cada
# vuelta, igual que `backup_dir`). Apagado —el caso de hoy— el motor hace
# exactamente lo mismo que hacía en el ensayo en seco: decide qué avisaría,
# lo escribe en el log con el token `SECO: flanco push` y marca el estado,
# pero no toca la red ni la tabla de suscripciones. Prendido, manda de verdad.
# EL CAMINO ES EL MISMO hasta el último metro (flanco, arrastre, siembra,
# guardar-antes-de-anunciar): si fueran dos caminos distintos, el que se
# probó 72 horas no sería el que se enciende.
#
# ⚠ LOS FRENOS SOLO ACTÚAN ENCENDIDO. En seco se marcan y se loguean TODOS los
# flancos, sin silencio ni topes: el ensayo existe para medir la frecuencia
# BRUTA, y un ensayo que ya viene recortado no contesta la pregunta que se le
# hace.
#
# ┌──────────────────────────────────────────────────────────────────────────┐
# │ LA CAMPANA ES UN NIVEL. EL PUSH ES UN FLANCO.                            │
# └──────────────────────────────────────────────────────────────────────────┘
#
# Los providers contestan "¿hay algo?" cada vez que alguien mira: son una
# señal de NIVEL, y mientras la partida siga vencida van a contestar que sí
# para siempre. Si mandáramos el nivel, sonaría el teléfono cada 10 minutos
# diciendo lo mismo. Así que se manda el FLANCO ASCENDENTE: suena cuando
# aparece algo que la vuelta anterior no estaba. Cuando la señal se va (flanco
# descendente) no suena nada, pero la señal queda REARMADA para la próxima.
#
# Es exactamente una detección de flanco de PLC, con la marca de memoria en un
# archivo en vez de en una M.

# Cada cuánto da una vuelta el motor. 10 minutos: los avisos de este proyecto
# son de los que se miden en horas (una partida que vence, un recordatorio de
# las 21:00), así que afinar más no cambia nada y solo agrega vueltas. Y en
# seco, cada vuelta es una fila potencial en el log.
_PUSH_INTERVALO = 600

# Dónde queda la marca de memoria del detector de flancos.
_PUSH_ESTADO_ARCHIVO = 'push_estado.json'

# ── Los frenos ───────────────────────────────────────────────────────────────

# Cuántos avisos como mucho salen en UNA vuelta. Tres: es lo que se puede
# mirar de un vistazo en la pantalla bloqueada. Lo que no entra NO SE MARCA, o
# sea que sigue siendo flanco ascendente y sale en la vuelta siguiente — 10
# minutos después. Es un goteo, no un descarte: el mismo mecanismo que las
# horas de silencio.
#
# POR QUÉ HACE FALTA: los avisos no llegan de a uno. Un provider que se
# desbloquea después de una semana rota, o una tanda de partidas que vencen el
# mismo día, es UNA vuelta con diez flancos juntos. Sin tope, eso son diez
# notificaciones seguidas en el mismo minuto, que es exactamente la forma en
# que la gente aprende a apagar los avisos.
_PUSH_TOPE_VUELTA = 3

# Y el techo del día. Ocho: más que eso ya no es un aviso, es un ruido de
# fondo, y el valor de un push está en que sea raro. Pasado el tope no se
# manda nada más hasta que cambie el día — y, otra vez, lo retenido no se
# marca: sigue pendiente.
_PUSH_TOPE_DIA = 8

# Cuánto guarda el servicio de push un aviso AUTOMÁTICO si el teléfono está
# apagado o sin señal. Es DISTINTO del `_PUSH_TTL = 60` del botón de prueba, y
# tiene que serlo: aquel es un diagnóstico que se mira en el momento ("andá a
# Settings"), y llegar media hora tarde no le sirve a nadie. Estos avisos, en
# cambio, tienen que aguantar el bache real de todos los días — el subte, la
# notebook cerrada un rato, el celu en modo avión durante una siesta —, y eso
# se mide en horas.
#
# DOS HORAS, y el techo importa tanto como el piso:
#   · Pasado ese rato el aviso deja de describir el AHORA. "Bajá bolsitas para
#     mañana" apareciendo a las 3 de la madrugada no es el mismo mensaje que
#     era a las 21:00; es un aviso que confunde más de lo que sirve.
#   · Y acota cuánto puede colarse un aviso HACIA la noche. Lo último que sale
#     antes del silencio se manda 22:29; con dos horas, en un teléfono que
#     estaba apagado no puede sonar más tarde de las 00:29. Con un TTL de un
#     día entero las horas de silencio no servirían para nada: el servicio de
#     push se las saltearía por nosotros, entregando a las 4 de la mañana algo
#     que nosotros tuvimos el cuidado de no mandar a esa hora.
#
# ⚠ CONSECUENCIA, Y HAY QUE TENERLA CLARA: si el TTL vence con el teléfono
# apagado, ese aviso SE PERDIÓ — la clave ya quedó marcada como avisada y no
# vuelve a sonar. NO es información perdida: el dato sigue estando en la
# campana, adentro de la app, que es donde vive. EL PUSH ES UN EMPUJÓN, NO EL
# REGISTRO. Esa frase es la que justifica todo lo demás de este bloque:
# perder un aviso es barato, mandar uno de más no se deshace.
_PUSH_TTL_AVISO = 7200


# Lo ya dicho hoy: `token -> fecha`. Un scheduler que corre 144 veces por día
# no puede loguear una condición persistente en cada vuelta: un módulo roto
# una semana son 1000 líneas idénticas, y el ensayo en seco existe justo para
# poder LEER este log. Mismo criterio que `_aviso_sin_cambios` en el scheduler
# de backup, pero con un token por cosa en vez de un global por cosa.
_push_seco_dicho = {}


def _push_seco_decir(token, mensaje, ahora=None):
    """Loguea `mensaje` como mucho UNA vez por día por `token`. Devuelve si
    lo dijo. Lo que se repite todos los días es una condición que sigue rota,
    no una novedad."""
    hoy = (ahora or datetime.now()).date()
    if _push_seco_dicho.get(token) == hoy:
        return False
    _push_seco_dicho[token] = hoy
    log(mensaje)
    return True


def _push_encendido(cfg=None):
    """
    ¿Están prendidos los avisos automáticos?

    UN SOLO LUGAR EN TODO EL PROGRAMA LEE `push_enabled`, y es este. Un flag de
    pánico consultado desde varios lados es un flag que apaga algunas cosas y
    otras no — el peor resultado posible para un interruptor que se toca
    justamente cuando algo ya salió mal. Hay un test que cuenta las lecturas
    (`TestUnSoloCaminoDeEnvio`).

    Se lee EN CALIENTE, nunca al importar: apagarlo tiene que ser editar
    `config.json`, sin deploy y sin reiniciar el servicio. `is True` y no un
    `bool()` por lo mismo que `sw_enabled`: un `"false"` entre comillas es un
    string no vacío y prendería los avisos.
    """
    cfg = cfg if cfg is not None else config.cargar_config(CONFIG_FILE)
    return cfg.get('push_enabled') is True


def _push_horas_silencio(cfg=None):
    """
    `(desde, hasta)` en "HH:MM". Una hora corrupta cae al DEFAULT, igual que
    en `_lac_recordatorio()`: un typo en config.json no puede tumbar el hilo
    ni —peor— dejar la noche sin protección.

    ⚠ SE DEVUELVE NORMALIZADA (`strftime` después del `strptime`), Y ESO NO ES
    PROLIJIDAD. `%H` acepta UN SOLO DÍGITO: `strptime("7:00", "%H:%M")` no
    tira nada, así que validar sin normalizar dejaba pasar `"7:00"` tal cual.
    Y `_push_en_silencio()` compara STRINGS, apoyándose en que midan lo mismo:
    con `desde="22:30"` y `hasta="7:00"`, `'2' < '7'` da True, la ventana se
    lee como si NO cruzara la medianoche, y el resultado medido es silencio a
    las 23:00 pero NO a las 02:00 ni a las 06:59. O sea: el teléfono suena a
    las tres de la mañana, con un config.json que se ve perfecto y sin una
    sola línea en el log. Escribir "7:00" en vez de "07:00" es la forma
    natural de escribir las siete, y este archivo se edita a mano porque las
    horas de silencio no tienen UI. Una línea acá lo cierra.
    """
    if cfg is None:
        cfg = config.cargar_config(CONFIG_FILE)
    horas = []
    for clave in ('push_silencio_desde', 'push_silencio_hasta'):
        txt = str(cfg.get(clave, config.DEFAULTS[clave]))
        try:
            txt = datetime.strptime(txt.strip(), '%H:%M').strftime('%H:%M')
        except ValueError:
            txt = config.DEFAULTS[clave]
        horas.append(txt)
    return horas[0], horas[1]


def _push_en_silencio(ahora, cfg=None):
    """
    True si a esta hora no se manda nada.

    ⚠ LA VENTANA CRUZA LA MEDIANOCHE, y ahí está el único bug posible de esta
    función. 22:30–07:00 NO es `desde <= hora <= hasta`: escrito así no
    silencia NUNCA, porque no hay ninguna hora que sea a la vez mayor que
    22:30 y menor que 07:00. Es `hora >= desde` **O** `hora < hasta`, y esa
    rama es la que corre todas las noches de verdad. La otra (una ventana que
    no cruza, tipo 13:00–15:00) está igual porque el día que alguien la
    configure así tiene que andar sin que nadie se acuerde de esto.
    Comparación de strings "HH:MM", que para horas de largo fijo ordena igual
    que los números y evita convertir de ida y de vuelta.

    LAS DOS HORAS IGUALES = VENTANA VACÍA, o sea NUNCA hay silencio. Es la
    decisión explícita porque el caso es ambiguo (podría ser "silencio las 24
    horas") y el otro significado apagaría los avisos enteros con un typo, en
    silencio y sin que nadie se entere. Para no recibir nada está
    `push_enabled`, que se ve.
    """
    desde, hasta = _push_horas_silencio(cfg)
    if desde == hasta:
        return False
    actual = ahora.strftime('%H:%M')
    if desde < hasta:
        return desde <= actual < hasta
    return actual >= desde or actual < hasta


def _push_ttl_efectivo(ahora, cfg=None):
    """
    Cuánto puede guardar el servicio de push este aviso: `_PUSH_TTL_AVISO`,
    pero NUNCA más allá del arranque de las horas de silencio.

    POR QUÉ: el freno del silencio actúa sobre el ENVÍO, y el envío no es la
    entrega. Un aviso que sale 22:29 con TTL de 2 h y encuentra el teléfono
    apagado se lo queda FCM, y lo entrega cuando el teléfono vuelve — a las
    00:29, dos horas adentro de la ventana que existe justo para que eso no
    pase. Recortando el TTL, si el teléfono no estaba, el aviso muere en la
    puerta del silencio. Y morir ahí es el lado barato: el dato sigue en la
    campana, que es dónde vive.

    Con la ventana vacía (las dos horas iguales) no hay nada que recortar.
    """
    desde, hasta = _push_horas_silencio(cfg)
    if desde == hasta:
        return _PUSH_TTL_AVISO
    hh, mm = desde.split(':')
    arranque = ahora.replace(hour=int(hh), minute=int(mm), second=0,
                             microsecond=0)
    if arranque <= ahora:
        arranque += timedelta(days=1)
    faltan = int((arranque - ahora).total_seconds())
    return max(1, min(_PUSH_TTL_AVISO, faltan))


def _push_avisos_ahora():
    """
    Los avisos VIGENTES en este momento. Devuelve tres cosas:

      avisos      {clave: payload}  — los que se podrían mandar
      sin_payload {clave}           — nivel alto pero el payload no se pudo armar
      fallados    {clave_provider}  — providers que no contestaron esta vuelta

    Las dos últimas parecen ruido y son justo lo contrario: las necesita el
    ciclo para NO borrar de la memoria lo que no pudo mirar. Ver el arrastre
    en `_push_ciclo()`.

    Cada provider de PUSH_AVISOS corre AISLADO (try/except propio, igual que
    en `_notificaciones()`): uno roto se loguea y se sigue con los demás —
    nunca tumba el canal entero.

    UN AVISO ES UN GRUPO, NO UN ÍTEM. Los ítems se agrupan por
    `(provider, severidad, título)`: tres partidas vencidas son UN aviso, no
    tres. Es deliberado — el payload no lleva plata ni detalle, así que tres
    pushes que dicen "Partida vencida" y linkean todos a /lactancia son tres
    veces el mismo aviso y ninguna información extra. El detalle se mira
    adentro de la app.

    ⚠ EL CAMPO `detalle` NO ENTRA NI EN LA CLAVE NI EN EL CUERPO, y esto es lo
    más fácil de arruinar de todo el bloque:
      - En la CLAVE no va porque `detalle` dice "vence en 3 días", y mañana
        dice "vence en 2 días". Si formara parte de la clave, cada día
        aparecería una clave "nueva" para la MISMA bolsita: flanco ascendente
        falso, y el teléfono sonando todas las mañanas por algo de lo que ya
        avisó.
      - En el CUERPO no va porque ahí adentro viaja el volumen en ml, y el
        cuerpo se lee en la pantalla bloqueada. Es la regla del payload.
    El conteo `n` sí puede ir en el cuerpo: no es plata, y el cuerpo no forma
    parte de la clave, así que si cambia no dispara nada.
    """
    grupos = {}
    fallados = set()
    for clave_provider, provider in PUSH_AVISOS:
        # Los grupos de CADA provider se arman aparte y recién se fusionan si
        # el provider terminó. Un provider que explota a la mitad ya contó
        # algunos ítems, y esos a medias no son "lo que hay": o contesta
        # entero, o no contestó.
        propios = {}
        try:
            for it in (provider() or []):
                clave = f"{clave_provider}|{it['severidad']}|{it['titulo']}"
                grupo = propios.get(clave)
                if grupo is None:
                    propios[clave] = {
                        'titulo': it['titulo'],
                        'modulo_nombre': it['modulo_nombre'],
                        'url': it['url'],
                        'n': 1,
                    }
                else:
                    grupo['n'] += 1
        except Exception as e:
            fallados.add(clave_provider)
            # Una línea por día por provider, no una por vuelta: esto corre
            # 144 veces al día, y un módulo roto una semana serían 1000 líneas
            # idénticas tapando el log del ensayo. Y va el TIPO de excepción,
            # no el texto: un error de sqlite puede arrastrar valores de la
            # fila que lo rompió.
            _push_seco_decir(
                f"provider-roto:{clave_provider}",
                f"AVISO: Motor de push: provider '{clave_provider}' falló "
                f"({type(e).__name__}); sus avisos no se evalúan esta vuelta. "
                f"Se reintenta cada {_PUSH_INTERVALO // 60} min; esta línea "
                f"sale 1 vez por día mientras siga roto.")
            continue
        grupos.update(propios)

    avisos = {}
    sin_payload = set()
    for clave, g in grupos.items():
        cuerpo = (g['modulo_nombre'] if g['n'] == 1
                  else f"{g['modulo_nombre']} · {g['n']} avisos")
        # El aviso pasa SÍ O SÍ por `_push_payload()`, aunque en seco no se
        # mande: es el único lugar donde se validan las tres claves y la url
        # relativa. Si se armara el dict a mano "porque total no sale", el día
        # que se encienda saldría sin pasar por ninguna de las dos reglas.
        try:
            avisos[clave] = _push_payload(g['titulo'], cuerpo, g['url'])
        except Exception as e:
            # El nivel está ALTO igual (el ítem existe), solo que no se puede
            # armar el aviso. Por eso la clave se devuelve aparte y el ciclo la
            # cuenta como vigente: si se dejara caer, el día que se arregle la
            # url volvería a ser flanco ascendente de algo que nunca dejó de
            # estar pasando.
            sin_payload.add(clave)
            _push_seco_decir(
                f"payload-roto:{clave}",
                f"AVISO: Motor de push: aviso descartado [{clave}] "
                f"({type(e).__name__}); no se puede armar el payload. "
                f"1 línea por día mientras siga así.")
    return avisos, sin_payload, fallados


# ── La marca de memoria: push_estado.json ────────────────────────────────────
#
# POR QUÉ UN JSON Y NO UNA TABLA EN fondo.db (es contraintuitivo, por eso está
# escrito): el detector de backups compara el hash del DUMP LÓGICO de la base
# (`_hash_datos_db`). Si el estado del push viviera en una tabla, CADA vuelta
# del scheduler que escribiera algo cambiaría ese hash, y el backup diario se
# dispararía todos los días por un movimiento de datos que no hizo nadie. Un
# backup diario falso, todos los días, para siempre.
#
# Va junto a los backups (`_get_backup_dir()`) porque esa carpeta ya está en
# .gitignore (`backups/` y `backupsdev/`), así que el archivo no ensucia el
# worktree.

def _push_estado_leer():
    """Lee push_estado.json (las claves ya avisadas), o `{}` si no está o no
    se puede leer. Un archivo corrupto se comporta igual que uno ausente: se
    vuelve a sembrar en silencio, que es mucho más barato que inventar una
    tanda de avisos."""
    import json
    ruta = os.path.join(_get_backup_dir(), _PUSH_ESTADO_ARCHIVO)
    try:
        with open(ruta, encoding='utf-8') as f:
            estado = json.load(f)
        return estado if isinstance(estado, dict) else {}
    except Exception:
        return {}


def _push_estado_guardar(estado):
    """Persiste push_estado.json junto a los backups. Devuelve True si quedó
    escrito. NO loguea: quien decide si esto merece una línea es el ciclo, que
    es el único que sabe si ya lo dijo hoy.

    ESCRITURA ATÓMICA (.tmp + os.replace) y no un `open('w')` directo: el
    `open('w')` trunca el archivo ANTES de escribir, así que un corte de luz o
    un servicio que se reinicia en ese milisegundo deja un push_estado.json
    vacío o partido. Eso se lee como "no hay estado" y re-siembra — que en
    seco no se nota, pero encendido significa perder la memoria de todo lo ya
    avisado. `os.replace` es atómico también en Windows."""
    import json
    carpeta = _get_backup_dir()
    ruta = os.path.join(carpeta, _PUSH_ESTADO_ARCHIVO)
    tmp = ruta + '.tmp'
    try:
        # La carpeta de backups puede no existir todavía (máquina nueva, o
        # backup_dir recién cambiado en Settings): el scheduler de push arranca
        # antes de que se haya hecho el primer backup, que es quien la crea.
        os.makedirs(carpeta, exist_ok=True)
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(estado, f, ensure_ascii=False, indent=2)
        os.replace(tmp, ruta)
        return True
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        return False


def _push_ciclo(ahora=None):
    """
    Una vuelta completa del motor. Devuelve la lista de claves ANUNCIADAS en
    esta vuelta (las que dispararon flanco ascendente y además pasaron los
    frenos) — devuelve algo para poder testearla y para que el script de
    TempScripts la muestre. `ahora` se puede pasar para congelar el reloj en
    los tests; en producción lo pone la función.

    EL INTERRUPTOR SE LEE EN CALIENTE, en cada vuelta, no al importar: apagar
    los avisos tiene que ser editar `config.json`, sin deploy y sin reiniciar
    el servicio. Un flag leído al arranque no es un kill switch, es una
    constante con nombre de flag.

    APAGADO (hoy) ES EXACTAMENTE EL ENSAYO EN SECO: mismo flanco, mismo
    arrastre, misma siembra, mismo marcado, misma línea `SECO: flanco push`.
    Lo único que no pasa es el envío. Esto NO es negociable: el ensayo tiene
    que poder seguir corriendo en producción tal cual después de esta etapa,
    y el camino que se midió 72 horas tiene que ser el mismo que se enciende.

    ENCENDIDO SE AGREGAN LOS FRENOS, y todos frenan hacia el mismo lado —
    hacia no mandar:
      · HORAS DE SILENCIO. Un flanco entre las 22:30 y las 07:00 no se manda
        Y NO SE MARCA, así que sigue siendo flanco ascendente en la vuelta
        siguiente. NO HAY COLA: a las 07:00 el motor vuelve a leer el nivel
        REAL, y si la condición se fue durante la noche ese aviso no sale
        nunca. Nadie se despierta con la novedad de algo que ya se resolvió.
      · TOPES por vuelta y por día. Lo que no entra tampoco se marca: gotea
        de a `_PUSH_TOPE_VUELTA` cada 10 minutos. Y NINGÚN TOPE ES SILENCIOSO:
        si se retiene algo, el log lo dice (una vez por día lo que dura horas,
        porque el scheduler corre 144 veces).
      · CLAVES VAPID rotas o ausentes: no se manda, NO SE MARCA, y se avisa
        una vez por día. Ver el comentario en el propio camino.
    Lo retenido sale de las claves que se guardan: el estado pasa a ser
    `vigentes - retenidas`. Ese resto es todo el mecanismo del diferimiento,
    y no hay una sola línea de cola en ningún lado.

    LA SIEMBRA (primera vuelta): si no hay estado previo, se guarda el set
    actual y NO se anuncia NADA, ni siquiera en seco. Es el bit de "primer
    scan" del PLC. Sin esto, el primer arranque después de un deploy tomaría
    todo lo que ya estaba pendiente —que pueden ser semanas de cosas— como
    recién aparecido, y el día que esto se encienda de verdad eso sería una
    tanda de avisos de golpe en el teléfono de alguien apenas se reinicia el
    servicio.

    SE MARCAN COMO AVISADAS AUNQUE ESTEMOS EN SECO. El punto del ensayo es
    medir CUÁNTOS flancos por día hay; si no se marcaran, la misma clave se
    reportaría cada 10 minutos y el log no diría nada útil.

    LO QUE SE GUARDA SON LAS CLAVES VIGENTES AHORA, NO LA UNIÓN CON LAS VIEJAS.
    Así el flanco descendente rearma solo: si una clave desaparece sale del
    set, y si vuelve dentro de un mes vuelve a ser flanco ascendente. Guardar
    la unión sería una señal que se enclava y no se suelta nunca.

    PERO "NO CONTESTÓ" NO ES "YA NO HAY NADA", y confundir esas dos cosas es el
    peor bug que puede tener este bloque. Si `_notif_lactancia` levanta
    `database is locked` una sola vuelta —pasa: el hilo lee mientras alguien
    guarda un movimiento o mientras `hacer_backup_db()` copia la base— el
    provider devuelve nada, y guardar "nada" borraría de la memoria las tres
    partidas vencidas que siguen vencidas. Diez minutos después el provider
    anda de nuevo y las MISMAS partidas vuelven a ser flanco ascendente. En
    seco eso infla el número que se va a leer a las 72 h para decidir si esto
    se enciende; encendido, es un teléfono sonando por algo de lo que ya avisó.
    Por eso las claves de un provider que falló se ARRASTRAN desde el estado
    anterior: el nivel de ese provider quedó en DESCONOCIDO, no en bajo. El
    prefijo del provider está en la clave justo para que esto sea una línea.

    PRIMERO SE GUARDA, DESPUÉS SE ANUNCIA. Al revés, un guardado que falla
    (backup_dir en un disco que se desenchufó, permisos, antivirus con el
    archivo tomado) deja el estado viejo en disco y el mismo flanco se
    reanuncia cada 10 minutos para siempre. En este orden, lo peor que pasa es
    perder un aviso — que es el lado barato: el aviso sigue estando en la
    campana, que es donde vive el dato. Un push que no llegó no es información
    perdida; un push repetido cada 10 minutos no se puede desavisar.

    Y POR ESO LAS VAPID SE PREGUNTAN ANTES DE GUARDAR (`_push_claves_vapid`),
    en vez de dejar que el envío reviente después. Ver el porqué en el
    camino de envío, unas líneas más abajo.
    """
    ahora = ahora or datetime.now()
    cfg = config.cargar_config(CONFIG_FILE)
    encendido = _push_encendido(cfg)

    avisos, sin_payload, fallados = _push_avisos_ahora()
    estado_previo = _push_estado_leer()
    previas = estado_previo.get('avisadas')
    sanos = len(PUSH_AVISOS) - len(fallados)

    conocidas = set(previas) if isinstance(previas, list) else set()
    arrastradas = {c for c in conocidas if c.split('|', 1)[0] in fallados}
    vigentes = sorted(set(avisos) | sin_payload | arrastradas)

    # El contador del día vive en el MISMO archivo que las claves avisadas, y
    # se resetea cuando cambia `dia`. ⚠ Tiene que tolerar un push_estado.json
    # de la etapa anterior, que no tiene ninguna de las dos claves: en
    # producción el archivo YA EXISTE con la forma vieja, y un motor que
    # explota la primera vuelta después de un deploy es un motor que no
    # arranca nunca. Sin `dia` se lo trata como un día distinto, o sea se
    # arranca el conteo en cero. Es el default seguro: el tope diario nace
    # entero, no a medias.
    hoy = ahora.date().isoformat()
    enviados_hoy = estado_previo.get('enviados_hoy')
    if estado_previo.get('dia') != hoy or not isinstance(enviados_hoy, int):
        enviados_hoy = 0

    # CUÁNDO salió la última tanda, para que el tope por vuelta no se evapore
    # cuando el servicio reinicia (ver el freno 'muy-seguido'). Ilegible o
    # ausente = "hace mucho", igual que se tolera el archivo de la etapa
    # anterior: el default seguro acá es dejar mandar, porque lo contrario
    # sería un motor que nunca arranca.
    try:
        ultima_tanda = datetime.fromisoformat(estado_previo['ultima_tanda'])
    except (KeyError, TypeError, ValueError):
        ultima_tanda = None

    diferidas = {}         # clave -> primer día que se la retuvo (diagnóstico)

    def _guardar(claves, enviados, tanda=None):
        """Guarda solo si algo cambió. Sin esto serían 144 escrituras por día
        del mismo contenido, y `backup_dir` puede apuntar a una carpeta
        sincronizada. Devuelve si el estado en disco quedó al día.

        `tanda` solo viene cuando esta vuelta MANDÓ algo: es la marca que lee
        el freno 'muy-seguido', y tiene que decir cuándo sonó un teléfono por
        última vez, no cuándo corrió el hilo."""
        marca = (tanda or ultima_tanda)
        marca_txt = marca.isoformat(timespec='seconds') if marca else None
        if (isinstance(previas, list) and claves == sorted(previas)
                and estado_previo.get('dia') == hoy
                and estado_previo.get('enviados_hoy') == enviados
                and estado_previo.get('ultima_tanda') == marca_txt
                and (estado_previo.get('diferidas') or {}) == (diferidas or {})):
            return True
        if _push_estado_guardar({
                'avisadas': claves,
                'actualizado': ahora.isoformat(timespec='seconds'),
                'dia': hoy,
                'enviados_hoy': enviados,
                'ultima_tanda': marca_txt,
                'diferidas': diferidas}):
            return True
        _push_seco_decir(
            'estado-no-guardado',
            f"AVISO: Motor de push: no se pudo guardar {_PUSH_ESTADO_ARCHIVO} "
            f"en {_get_backup_dir()}. Sin memoria de flancos no se anuncia "
            f"nada. Revisar backup_dir. (1 línea por día.)", ahora)
        return False

    if not isinstance(previas, list):
        # Primera vuelta: se siembra y no se anuncia NADA. Ojo con el mensaje:
        # NO dice "se sembró" si el guardado falló, porque entonces la vuelta
        # siguiente vuelve a entrar por acá y el log afirmaría 144 veces por
        # día haber sembrado algo que nunca se escribió.
        if _guardar(vigentes, 0):
            log(f"OK: Motor de push: sin estado previo (archivo ausente o "
                f"ilegible); sembrado con {len(vigentes)} aviso(s) "
                f"vigente(s). Esta vuelta no anuncia nada.")
        return []

    candidatas = [c for c in vigentes if c not in conocidas and c in avisos]

    # ── Los frenos ──────────────────────────────────────────────────────────
    #
    # `retenidas` es lo que NO se va a marcar: eso, y nada más, es todo el
    # diferimiento. No hay cola, no hay archivo de pendientes, no hay nada que
    # se pueda corromper — lo retenido sigue siendo flanco ascendente porque
    # el estado no lo vio pasar, y la vuelta siguiente lo vuelve a evaluar
    # contra el nivel REAL. Si mientras tanto la condición se resolvió, ese
    # aviso no existe más y nunca suena.
    retenidas = []
    filas = []
    motivo = None          # por qué se retuvo, para la ÚNICA línea de más abajo
    detalle_motivo = ''
    if not encendido:
        # En seco no hay frenos: el ensayo mide la frecuencia BRUTA.
        a_mandar = candidatas
    elif _push_en_silencio(ahora, cfg):
        a_mandar = []
        retenidas = candidatas
        motivo = 'silencio'
    elif (ultima_tanda is not None
            and (ahora - ultima_tanda).total_seconds() < _PUSH_INTERVALO):
        # ⚠ EL TOPE POR VUELTA ES POR LLAMADA, NO POR TIEMPO, y sin esto se
        # evapora en el único momento en que hace falta. `_push_ciclo()` corre
        # una vez por ARRANQUE de proceso (el `sleep` va al final), así que un
        # servicio que reinicia en loop —el puerto tomado por un python viejo,
        # NSSM reintentando cada 30 s, un reboot con arranques encadenados—
        # dispara una vuelta completa por reinicio. Medido: 8 flancos vigentes
        # salen 3 + 3 + 2 en SESENTA SEGUNDOS, contra 3 + 3 + 2 en media hora,
        # que es todo el punto del goteo. El tope diario aguanta (no pasa de 8)
        # pero el teléfono igual tira ocho notificaciones seguidas desde una
        # app que ni siquiera está sirviendo páginas.
        a_mandar = []
        retenidas = candidatas
        motivo = 'muy-seguido'
    else:
        cupo = min(_PUSH_TOPE_VUELTA, max(0, _PUSH_TOPE_DIA - enviados_hoy))
        a_mandar = candidatas[:cupo]
        retenidas = candidatas[cupo:]
        motivo = ('tope-dia' if enviados_hoy + len(a_mandar) >= _PUSH_TOPE_DIA
                  else 'tope-vuelta')

    if encendido and a_mandar:
        # ⚠ LAS VAPID SE PREGUNTAN ACÁ, ANTES DE GUARDAR, y no se descubren
        # cuando `_push_enviar()` reviente. Si se marcaran las claves y recién
        # después saltara `_PushSinClaves`, el estado iría consumiendo EN
        # SILENCIO todos los flancos mientras la config está rota, y el día
        # que alguien la arregle el motor diría "ya avisé todo" — sin que
        # nunca hubiera sonado nada en ningún teléfono, y sin una sola pista
        # de que faltó algo. Dejando el flanco pendiente, lo primero que pasa
        # después de arreglar el config.json es un aviso de verdad, que es
        # además la prueba de que el canal anda. Y la tanda que se acumuló
        # mientras tanto no es un problema: la sujetan los topes y las horas
        # de silencio, que es para lo que están.
        try:
            _push_claves_vapid(cfg)
        except _PushSinClaves as e:
            retenidas = candidatas
            a_mandar = []
            motivo = 'sin-claves'
            detalle_motivo = str(e)

    if encendido and a_mandar:
        # A TODAS LAS SUSCRIPCIONES, sin filtrar por persona. ES UNA DECISIÓN,
        # NO UN DESCUIDO: es una casa de dos, y lo que se avisa hoy —leche que
        # se vence, bolsitas para bajar— le importa a los dos por igual;
        # además el payload no lleva nada privado (esa es la regla del
        # payload). El día que aparezca un aviso que sea de UNO SOLO, el lugar
        # donde se filtra es acá, y esta línea es la que hay que venir a
        # cambiar.
        try:
            filas = list(database.obtener_suscripciones_push())
        except Exception as e:
            filas = []
            detalle_motivo = type(e).__name__
        if not filas:
            # Nadie activó los avisos todavía (o la tabla no se pudo leer).
            # Tampoco se marca: no sonó en ningún lado, así que el nivel
            # sigue siendo una novedad para el primero que se suscriba.
            retenidas = candidatas
            a_mandar = []
            motivo = ('suscripciones-ilegibles' if detalle_motivo
                      else 'sin-dispositivos')

    # ⚠ Un aviso cuyo payload no se pudo armar tampoco se da por avisado.
    # Es el MISMO criterio que el de las VAPID, y sin esta línea quedaba
    # aplicado al revés: `candidatas` exige `c in avisos`, así que una clave
    # de `sin_payload` no era candidata, no entraba en `retenidas`, y por lo
    # tanto sí entraba en `marcadas` — quemada para siempre sin haber sonado
    # nunca. El día que alguien arregle la url del provider, esa clave ya
    # figura como avisada y no vuelve a ser flanco.
    if encendido:
        retenidas = list(retenidas) + [c for c in sorted(sin_payload)
                                       if c not in conocidas]

    # ── Recién acá se dice por qué se retuvo ──────────────────────────
    #
    # DESPUÉS de todos los frenos, no adentro de cada uno. Cuando la línea del
    # tope vivía arriba, se escribía ANTES de los gates de VAPID y de
    # dispositivos — que después podían vaciar `a_mandar`. Con las VAPID rotas
    # y 5 flancos vigentes, el log decía "salen 3 aviso(s)" 144 veces por día
    # con `enviados_hoy` clavado en cero: 144 líneas afirmando enviíos que
    # nunca ocurrieron, y cualquier conteo de "cuántos salieron" arruinado.
    #
    # El TOKEN LLEVA LAS CLAVES RETENIDAS, no solo el motivo. Con un token fijo
    # ('silencio'), el segundo aviso que se retiene la misma noche no dejaba
    # NI UNA línea: el token ya estaba gastado y el latido también. Así, un
    # set NUEVO de retenidas vuelve a hablar, y el mismo set repetido 144 veces
    # sigue diciendo una sola cosa. Van las CLAVES, que no llevan plata.
    if retenidas and motivo:
        claves_txt = ', '.join(retenidas)
        if motivo == 'silencio':
            desde, hasta = _push_horas_silencio(cfg)
            texto = (f"OK: Motor de push: {len(retenidas)} aviso(s) en horas de "
                     f"silencio ({desde}–{hasta}): {claves_txt}. Se vuelven a "
                     f"evaluar después de las {hasta} — y salen SOLO si a esa "
                     f"hora la condición sigue siendo cierta.")
        elif motivo == 'muy-seguido':
            texto = (f"OK: Motor de push: {len(retenidas)} aviso(s) esperan el "
                     f"intervalo (la vuelta anterior fue hace menos de "
                     f"{_PUSH_INTERVALO // 60} min; el servicio reinició): "
                     f"{claves_txt}.")
        elif motivo == 'tope-dia':
            texto = (f"AVISO: Motor de push: tope de {_PUSH_TOPE_DIA} avisos "
                     f"del día; quedan {len(retenidas)} para mañana: "
                     f"{claves_txt}.")
        elif motivo == 'sin-claves':
            texto = (f"AVISO: Motor de push: {detalle_motivo} Los "
                     f"{len(retenidas)} aviso(s) quedan PENDIENTES (no se "
                     f"marcan) y salen cuando la config esté completa: "
                     f"{claves_txt}.")
        elif motivo == 'suscripciones-ilegibles':
            texto = (f"AVISO: Motor de push: no se pudieron leer las "
                     f"suscripciones ({detalle_motivo}); {len(retenidas)} "
                     f"aviso(s) quedan pendientes: {claves_txt}.")
        elif motivo == 'sin-dispositivos':
            texto = (f"AVISO: Motor de push: push_enabled está prendido pero "
                     f"no hay ningún dispositivo suscripto; {len(retenidas)} "
                     f"aviso(s) quedan pendientes: {claves_txt}.")
        else:
            texto = (f"AVISO: Motor de push: salen {len(a_mandar)} aviso(s) "
                     f"(tope de {_PUSH_TOPE_VUELTA} por vuelta); "
                     f"{len(retenidas)} para la vuelta que viene: {claves_txt}.")
        _push_seco_decir(f"{motivo}:{claves_txt}", texto + " (1 línea por día.)",
                         ahora)

    retenidas_set = set(retenidas)
    marcadas = [c for c in vigentes if c not in retenidas_set]

    # ── El diferimiento CRÓNICO ─────────────────────────────────────────────
    #
    # Hay un aviso que, sin esto, no sale NUNCA y nadie se entera jamás.
    # `_lac_recordatorio_pendiente()` solo es cierto entre la hora configurada
    # y la medianoche (a las 00:10 vuelve a ser "todavía no"). Esa hora es un
    # campo de Settings. Si alguien la pone en 23:00 y el silencio arranca
    # 22:30: a las 23:00 el flanco se retiene, a las 00:00 la condición
    # DESAPARECE, y a las 07:00 no queda nada que evaluar. Simulado día tras
    # día: cero envíos, para siempre, en silencio.
    #
    # El diferimiento no puede dejar de ser lo que es —no hay cola, y esa es
    # su virtud— así que lo que se guarda acá es PURO DIAGNÓSTICO: desde qué
    # día se viene reteniendo cada clave. De acá NO se manda nada; solo se
    # habla. Una clave que se retiene dos días distintos ya no es "esta noche
    # está callado", es una ventana que no se cruza nunca, y eso hay que
    # poder verlo sin leer el código.
    previas_dif = estado_previo.get('diferidas')
    if not isinstance(previas_dif, dict):
        previas_dif = {}
    diferidas = {c: previas_dif.get(c, hoy) for c in retenidas}
    cronicas = sorted(c for c, desde_dia in diferidas.items() if desde_dia < hoy)
    if cronicas:
        _push_seco_decir(
            'cronicas:' + ','.join(cronicas),
            f"AVISO: Motor de push: {len(cronicas)} aviso(s) vienen de días "
            f"anteriores sin poder salir: "
            + '; '.join(f"[{c}] desde el {diferidas[c]}" for c in cronicas)
            + ". Si la condición solo es cierta adentro de las horas de "
              "silencio, no va a salir nunca: revisar las dos horas.", ahora)

    # El contador del día cuenta AVISOS MANDADOS, así que en seco no se mueve:
    # el ensayo no gasta cupo. Y se suma ANTES de mandar, no después: un envío
    # que falla igual consumió el aviso (la clave ya quedó marcada), y el
    # error que se quiere evitar es el de mandar de más.
    enviados_total = enviados_hoy + (len(a_mandar) if encendido else 0)
    if not _guardar(marcadas, enviados_total,
                    ahora if (encendido and a_mandar) else None):
        return []

    # ── Recién acá se anuncia ───────────────────────────────────────────────
    #
    # En seco, el log ES el entregable: `SECO: flanco push` es el token
    # contable, y el resto de las líneas de este bloque NO lleva la palabra
    # "seco" ni siquiera adentro de otra, porque `Select-String` de PowerShell
    # ignora mayúsculas y un "en seco" en la línea de latido haría que el
    # conteo del ensayo salga multiplicado. Campos con nombre y comillas: el
    # `|` ya está ocupado separando la clave.
    #
    # Encendido, la línea cambia de token (`PUSH: aviso mandado`) para que las
    # dos etapas no se confundan al contar, y agrega en cuántos dispositivos
    # entró. El payload es EL MISMO objeto que se venía logueando en seco.
    for clave in a_mandar:
        p = avisos[clave]
        if not encendido:
            log(f"SECO: flanco push [{clave}] -> titulo=\"{p['titulo']}\" "
                f"cuerpo=\"{p['cuerpo']}\" url={p['url']} "
                f"(vigentes ahora: {len(vigentes)})")
            continue
        if not filas:
            # `_push_enviar` borra las filas muertas (404/410) de la base, pero
            # `filas` es una copia local: sin esto, los avisos 2 y 3 de la
            # tanda reintentaban endpoints que el aviso 1 ya había dado de
            # baja, y pagaban el timeout de cada uno para nada.
            log(f"AVISO: Motor de push: [{clave}] no sale, no quedó ningún "
                f"dispositivo vivo en esta tanda.")
            continue
        try:
            # El TTL es el de los avisos, no el del botón de prueba, y además
            # recortado contra el arranque del silencio: ver
            # `_push_ttl_efectivo()`.
            enviados, borradas = _push_enviar(filas, p, cfg,
                                              ttl=_push_ttl_efectivo(ahora, cfg))
        except Exception as e:
            # Ya está marcado como avisado y no se deshace. Se acepta a
            # propósito: reintentar es el camino a mandar dos veces lo mismo,
            # y el dato sigue estando en la campana. Un push que no llegó no
            # es información perdida.
            log(f"AVISO: Motor de push: no se pudo mandar [{clave}] "
                f"({type(e).__name__}); el aviso sigue en la campana.")
            continue
        if borradas:
            # `_push_enviar` devuelve CUÁNTAS borró, no cuáles, así que la
            # lista se vuelve a leer de la base en vez de adivinar.
            try:
                filas = list(database.obtener_suscripciones_push())
            except Exception:
                filas = []
        # ⚠ EL TOKEN CAMBIA SI NO ENTRÓ EN NINGUNO. "aviso mandado (entregado
        # en 0 dispositivo(s))" se contradice a sí mismo en la misma línea, y
        # es justo la línea que alguien va a grepear para contestar "¿por qué
        # no me llegó el aviso de anoche?". La clave queda avisada igual — eso
        # no se deshace — pero el log no miente al respecto.
        log(f"PUSH: aviso {'mandado' if enviados else 'SIN ENTREGAR'} "
            f"[{clave}] -> titulo=\"{p['titulo']}\" "
            f"cuerpo=\"{p['cuerpo']}\" url={p['url']} "
            f"(entregado en {enviados} dispositivo(s), "
            f"{enviados_total}/{_PUSH_TOPE_DIA} hoy)")

    # Las vueltas SIN novedad no loguean: son 144 por día y taparían las que
    # importan. Pero el silencio total de un hilo de fondo es indistinguible de
    # un hilo muerto, así que queda UNA línea por día — y lleva la salud de los
    # providers, porque "0 avisos vigentes" dice exactamente lo mismo estando
    # todo tranquilo que estando ciego.
    #
    # ⚠ La condición mira `candidatas`, NO `a_mandar`. Con `a_mandar` el latido
    # salía también cuando los frenos habían retenido TODO, y entonces decía
    # "sin flancos nuevos" habiendo cinco pendientes — contradiciendo, en el
    # mismo día y a veces en la línea de al lado, al aviso de "quedaron en
    # horas de silencio". El latido tiene que poder leerse solo y no mentir.
    if not candidatas:
        _push_seco_decir(
            'latido',
            f"OK: Motor de push ({'encendido' if encendido else 'en ensayo'}): "
            f"sin flancos nuevos; {len(vigentes)} aviso(s) vigente(s); "
            f"providers OK {sanos}/{len(PUSH_AVISOS)}.", ahora)

    return a_mandar


def _scheduler_push():
    """
    Hilo de fondo del motor de avisos: una vuelta cada `_PUSH_INTERVALO`.
    Manda o solo loguea según `push_enabled`, que se lee adentro de la vuelta
    —nunca acá— para que apagarlo no necesite reiniciar el servicio.

    TODO el cuerpo va adentro del try: un hilo de fondo que se muere no le
    avisa a nadie: no hay request que falle, no hay pantalla que quede en
    blanco. Simplemente deja de pasar algo, y se nota semanas después.

    El `sleep` va AL FINAL, nunca al principio, para que la primera vuelta
    corra al arrancar el servicio (mismo criterio que `_scheduler_backup`).
    """
    while True:
        try:
            _push_ciclo()
        except Exception as e:
            log(f"AVISO: Error en scheduler de push: {e}")
        time.sleep(_PUSH_INTERVALO)


def iniciar_scheduler_push():
    """Arranca el hilo del detector de flancos (la primera vuelta corre
    enseguida, y en un estado sembrado no anuncia nada)."""
    hilo = threading.Thread(target=_scheduler_push, daemon=True, name='push-scheduler')
    hilo.start()


# =============================================================================
# RUTA: Módulo Gastos — Saldos + formulario + tabla de movimientos (ex /)
# URL: http://localhost:5000/gastos
# =============================================================================

MESES_ES = ['Enero','Febrero','Marzo','Abril','Mayo','Junio',
            'Julio','Agosto','Septiembre','Octubre','Noviembre','Diciembre']


def _nav_mes(valor):
    """
    Navegador de mes: `'2026-09'` → `{'mes', 'mes_prev', 'mes_next',
    'mes_nombre'}`. Un valor vacío o con formato raro cae al mes actual.

    Extraído de `gastos()` cuando `/personal` necesitó la misma barra. Es la
    misma cuenta de siempre, sin cambios de comportamiento.
    """
    from datetime import date

    mes_actual = date.today().strftime('%Y-%m')
    mes = valor or mes_actual
    if not _re.match(r'^\d{4}-\d{2}$', mes):
        mes = mes_actual

    year, month = int(mes[:4]), int(mes[5:])
    prev_month = month - 1 if month > 1 else 12
    prev_year  = year if month > 1 else year - 1
    next_month = month + 1 if month < 12 else 1
    next_year  = year if month < 12 else year + 1

    return {
        'mes':        mes,
        'mes_prev':   f"{prev_year:04d}-{prev_month:02d}",
        'mes_next':   f"{next_year:04d}-{next_month:02d}",
        'mes_nombre': f"{MESES_ES[month - 1]} {year}",
    }


@app.route('/gastos')
def gastos():
    cfg    = config.cargar_config(CONFIG_FILE)
    saldos = database.calcular_saldos()

    # ── Gauges de distribución (helper compartido con /api/saldos) ────────────
    cotizacion_valor = float(cfg.get('cotizacion_valor') or 1.0)
    gauges = _calcular_gauges(saldos, cotizacion_valor)

    nav = _nav_mes(request.args.get('mes'))
    mes, mes_prev, mes_next, mes_nombre = (
        nav['mes'], nav['mes_prev'], nav['mes_next'], nav['mes_nombre'])

    vista = request.args.get('vista', 'mes')
    if vista == 'ultimos100':
        movimientos, total = database.obtener_movimientos(limite=100)
    elif vista == 'todos':
        movimientos, total = database.obtener_movimientos()
    else:
        vista = 'mes'
        movimientos, total = database.obtener_movimientos(mes=mes)

    checklist = database.verificar_gastos_fijos(mes)

    gastos_fijos_json = _gastos_fijos_json()

    # OJO: `cfg` NO se pasa acá. Llega solo, y RECORTADO, por el context
    # processor `inject_config()`. Pasarlo a mano lo pisaría con el dict
    # completo —secretos incluidos— y saltearía el recorte sin que nada avise.
    # Regla: `cfg` entra a los templates por UN solo lugar.
    return render_template('gastos.html',
        saldos=saldos,
        movimientos=movimientos,
        mes=mes,
        mes_prev=mes_prev,
        mes_next=mes_next,
        mes_nombre=mes_nombre,
        total_movimientos=total,
        checklist=checklist,
        gastos_fijos_json=gastos_fijos_json,
        vista=vista,
        gauges=gauges,
    )


# =============================================================================
# RUTA: API — saldos a una fecha (JSON, para recalcular sin recargar)
# URL: GET /api/saldos?hasta=YYYY-MM-DD   (sin 'hasta' = toda la base)
# =============================================================================
@app.route('/api/saldos')
def api_saldos():
    try:
        hasta = (request.args.get('hasta') or '').strip()
        # 'hasta' inválido o vacío → None: agrega toda la base (modo actual).
        if not _re.match(r'^\d{4}-\d{2}-\d{2}$', hasta):
            hasta = None

        cfg = config.cargar_config(CONFIG_FILE)
        cotizacion_valor = float(cfg.get('cotizacion_valor') or 1.0)
        saldos = database.calcular_saldos(hasta)
        gauges = _calcular_gauges(saldos, cotizacion_valor, historico=bool(hasta))

        return jsonify({
            'ok':        True,
            'saldos':    saldos,
            'gauges':    gauges,
            'historico': bool(hasta),
            'fecha':     hasta,
        })
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 500


# =============================================================================
# RUTA: Agregar un movimiento nuevo
# URL: http://localhost:5000/agregar
# Método: POST (solo recibe datos del formulario, no muestra página)
# =============================================================================

@app.route('/agregar', methods=['POST'])
def agregar():
    try:
        # Todo lo que llega del form se lee y se valida ACÁ, de una vez: un
        # campo ausente o inválido es un ValueError (400), no un KeyError (500).
        datos = _leer_alta_form(request.form)
        movimiento, movimiento2 = _guardar_movimiento(
            datos, config.cargar_config(CONFIG_FILE))

        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            saldos = database.calcular_saldos()
            respuesta = {
                'ok': True,
                # `personal` arriba de todo para que el front decida rápido:
                # una fila personal NO se agrega a la tabla del fondo.
                'personal': datos['personal'],
                'movimiento': movimiento,
                'saldos': {k: float(v) for k, v in saldos.items()},
            }
            if movimiento2:
                respuesta['movimiento2'] = movimiento2
            return jsonify(respuesta)

        mes = request.form.get('mes', '')
        return redirect(url_for('gastos', mes=mes) if mes else url_for('gastos'))

    except ValueError as e:
        # Validación (un campo inválido o ausente, un sueldo marcado como
        # personal, la falta de una cotización válida): el mensaje es para el
        # usuario y va con 400, no con 500 — misma convención que el resto de
        # los módulos. El front lo muestra tal cual. Sin AJAX se redirige. Las
        # validaciones y la conversión a USD corren ANTES del primer INSERT,
        # así que un rechazo no deja nada escrito.
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return jsonify({'ok': False, 'error': str(e)}), 400
        mes = request.form.get('mes', '')
        return redirect(url_for('gastos', mes=mes) if mes else url_for('gastos'))
    except Exception as e:
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return jsonify({'ok': False, 'error': str(e)}), 500
        mes = request.form.get('mes', '')
        return redirect(url_for('gastos', mes=mes) if mes else url_for('gastos'))


# =============================================================================
# RUTA: Eliminar un movimiento
# URL: http://localhost:5000/eliminar/3
# Método: POST
# =============================================================================

@app.route('/eliminar/<int:id>', methods=['POST'])
def eliminar(id):
    # De qué bolsillo era, ANTES de borrarlo: define a dónde volver. Sin esto,
    # borrar algo desde /personal (el form sin JS hace POST y redirect) dejaba
    # al usuario en /gastos, donde ese movimiento ni aparece.
    mov = database.obtener_movimiento(id)

    # La cuenta personal del otro tampoco se borra desde acá (ver _es_ajeno).
    if _es_ajeno(mov):
        return redirect(url_for('personal'))

    era_personal = bool(mov['personal']) if mov is not None else False

    database.eliminar_movimiento(id)

    if era_personal:
        return redirect(url_for('personal', mes=request.args.get('mes', '') or None))
    mes = request.args.get('mes', '')
    return redirect(url_for('gastos', mes=mes) if mes else url_for('gastos'))


# =============================================================================
# RUTA: Editar un movimiento existente
# URL: http://localhost:5000/editar/3
# Métodos: GET (mostrar formulario) y POST (guardar cambios)
# =============================================================================

@app.route('/editar/<int:id>', methods=['GET', 'POST'])
def editar(id):
    # La cuenta personal del otro no se mira ni se toca desde acá (ver
    # _es_ajeno). El fondo sigue igual: ahí `personal` es 0 y nunca entra.
    if _es_ajeno(database.obtener_movimiento(id)):
        return redirect(url_for('personal'))

    if request.method == 'POST':
        try:
            # Mismas reglas que /agregar (ver _leer_movimiento_form), salvo que
            # la edición no admite 'cambio'. Un campo ausente es un ValueError
            # con mensaje, no el 400 pelado de Werkzeug.
            datos       = _leer_movimiento_form(request.form, _MOV_TIPOS_EDICION)
            fecha       = datos['fecha']
            descripcion = datos['descripcion']
            persona     = datos['persona']
            moneda      = datos['moneda']
            tipo        = datos['tipo']
            monto       = datos['monto']
            categoria   = datos['categoria']
            costo_envio = datos['costo_envio']

            # Ámbito: el form de edición manda `ambito_presente=1` para
            # distinguir "el usuario dejó el checkbox destildado" de "este
            # form ni sabe que existe". Sin esa marca, `personal=None` deja el
            # movimiento donde estaba (editar_movimiento no toca la columna).
            es_personal = None
            if request.form.get('ambito_presente') == '1':
                es_personal = _leer_personal_form(request.form, tipo, categoria)

            # monto_usd es "cuántos dólares eran ESE día": se recalcula solo si
            # cambió lo que se convierte (monto o moneda). Corregir una
            # categoría o una descripción no puede pisarlo con la cotización
            # de hoy. El recálculo va ADENTRO del try: sin cotización válida
            # lanza ValueError y el movimiento queda como estaba.
            previo = database.obtener_movimiento(id)
            if (previo is not None and previo['monto_usd'] is not None
                    and previo['monto'] == monto and previo['moneda'] == moneda):
                monto_usd           = previo['monto_usd']
                cotizacion_aplicada = previo['cotizacion_usd_aplicada']
            else:
                cfg_actual = config.cargar_config(CONFIG_FILE)
                monto_usd, cotizacion_aplicada = _calcular_monto_usd(monto, moneda, cfg_actual)
        except ValueError as e:
            # Validación (un campo inválido, un sueldo marcado como personal,
            # la falta de una cotización válida). Se vuelve al formulario con
            # el motivo en vez de tirar un 500: el doc promete que este mensaje
            # lo lee el usuario.
            mov = database.obtener_movimiento(id)
            if mov is None:
                return redirect(url_for('gastos'))
            return render_template('editar.html', mov=mov, error=str(e)), 400

        database.editar_movimiento(id, fecha, descripcion, persona, moneda, tipo, monto, categoria, costo_envio, monto_usd, cotizacion_aplicada, personal=es_personal)

        # Si quedó personal, volver a /personal: en la tabla del fondo no
        # aparece y parecería que se perdió.
        if es_personal:
            return redirect(url_for('personal'))
        mes = request.form.get('mes', '') or request.args.get('mes', '')
        return redirect(url_for('gastos', mes=mes) if mes else url_for('gastos'))
    else:
        mov = database.obtener_movimiento(id)
        if mov is None:
            return redirect(url_for('gastos'))
        return render_template('editar.html', mov=mov)


# =============================================================================
# CATEGORIZAR EN LOTE — el popup "Categorizar" de /gastos
# =============================================================================

_SIN_CATEGORIA = 'No Definido'

# Lo que ofrece el popup: las categorías de gasto menos tres. 'No Definido' es lo
# que se está sacando; 'Fijo' mueve el checklist de gastos fijos; 'Cambio' saca
# el gasto de los totales del Resumen. Esas dos últimas se ponen de a una, con
# el lápiz.
_CATEGORIAS_LOTE = tuple(c for c in CATEGORIAS['gasto']
                         if c not in (_SIN_CATEGORIA, 'Fijo', 'Cambio'))


def _clave_descripcion(texto):
    """Descripción normalizada para comparar: sin tildes, mayúsculas ni signos."""
    plano = unicodedata.normalize('NFKD', str(texto or ''))
    plano = ''.join(c for c in plano if not unicodedata.combining(c))
    return ' '.join(_re.sub(r'[\W_]+', ' ', plano.casefold()).split())


def _a_una_letra(a, b):
    """True si `a` pasa a ser `b` cambiando, agregando o sacando UN carácter."""
    if abs(len(a) - len(b)) > 1:
        return False
    if len(a) > len(b):
        a, b = b, a
    i = 0
    while i < len(a) and a[i] == b[i]:
        i += 1
    if len(a) == len(b):
        return a[i + 1:] == b[i + 1:]
    return a[i:] == b[i + 1:]


def _claves_parecidas(a, b):
    """
    True si dos claves (ver _clave_descripcion) son "el mismo comercio":
    iguales, una es el comienzo en palabras enteras de la otra ('freshy' y
    'freshy cena'), o difieren en una letra ('suchi' y 'sushi').

    Los mínimos de largo son para que 'la' no se trague todo lo que empieza con
    'la', ni se junten palabras cortas que se parecen de casualidad.
    """
    if a == b:
        return True
    corta, larga = sorted((a, b), key=len)
    if len(corta) >= 4 and larga.startswith(corta + ' '):
        return True
    return (len(corta) >= 5 and a[0] == b[0]
            and not any(c.isdigit() for c in a + b)
            and _a_una_letra(a, b))


def _agrupar_sin_categoria(movs, historial):
    """
    Junta los gastos sin categoría por descripción parecida y le pone a cada
    grupo la categoría que más se usó antes con ese nombre.

    movs:      filas con id, descripcion, moneda, monto.
    historial: filas con descripcion, categoria, veces.
    Devuelve [{'nombre', 'sugerida' (o None), 'filas'}], los grupos más
    grandes primero.
    """
    por_clave = {}
    for mov in movs:
        por_clave.setdefault(_clave_descripcion(mov['descripcion']), []).append(mov)

    # De la clave más corta a la más larga, así 'freshy' ya existe cuando llega
    # 'freshy cena'. Se compara solo contra la semilla del grupo (su primera
    # clave): comparando contra cualquier miembro, los parecidos se encadenan.
    grupos = []
    for clave in sorted(por_clave, key=lambda k: (len(k), k)):
        for grupo in grupos:
            if _claves_parecidas(grupo['claves'][0], clave):
                grupo['claves'].append(clave)
                break
        else:
            grupos.append({'claves': [clave]})

    usos = {}
    for fila in historial:
        if fila['categoria'] not in _CATEGORIAS_LOTE:
            continue
        cuenta = usos.setdefault(_clave_descripcion(fila['descripcion']), {})
        cuenta[fila['categoria']] = cuenta.get(fila['categoria'], 0) + fila['veces']

    resultado = []
    for grupo in grupos:
        # El mismo nombre manda; recién si nunca se usó, vale uno parecido.
        fuentes = [k for k in grupo['claves'] if k in usos]
        if not fuentes:
            fuentes = [k for k in usos if _claves_parecidas(grupo['claves'][0], k)]
        votos = {}
        for k in fuentes:
            for categoria, veces in usos[k].items():
                votos[categoria] = votos.get(categoria, 0) + veces
        sugerida = min(votos, key=lambda c: (-votos[c], c)) if votos else None

        filas = [m for k in grupo['claves'] for m in por_clave[k]]
        nombres = [m['descripcion'] for m in por_clave[grupo['claves'][0]]]
        resultado.append({
            'nombre':   max(sorted(set(nombres)), key=nombres.count),
            'sugerida': sugerida,
            'filas':    filas,
        })

    resultado.sort(key=lambda g: (-len(g['filas']), _clave_descripcion(g['nombre'])))
    return resultado


@app.route('/api/gastos/sin-categoria')
def api_gastos_sin_categoria():
    try:
        grupos = _agrupar_sin_categoria(database.obtener_gastos_sin_categoria(),
                                        database.obtener_historial_categorias())
        salida = []
        for grupo in grupos:
            totales, filas = {}, []
            for mov in grupo['filas']:
                formato = fmt_ars if mov['moneda'] == 'ars' else fmt_usd
                totales[formato] = totales.get(formato, 0) + mov['monto']
                filas.append({'id': mov['id'],
                              'descripcion': mov['descripcion'] or '',
                              'monto': formato(mov['monto'])})
            salida.append({
                'nombre':   grupo['nombre'] or '',
                'sugerida': grupo['sugerida'],
                'monto':    ' + '.join(f(total) for f, total in totales.items()),
                'filas':    filas,
            })
        return jsonify({'ok': True, 'categorias': list(_CATEGORIAS_LOTE),
                        'grupos': salida})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 500


@app.route('/api/gastos/categorizar', methods=['POST'])
def api_gastos_categorizar():
    try:
        validas = (_SIN_CATEGORIA,) + _CATEGORIAS_LOTE
        categoria = _form_opcion(request.form, 'categoria', validas,
                                 'Elegí una categoría válida.')
        anterior = _form_opcion(request.form, 'anterior', validas,
                                'La categoría anterior no es válida.')
        crudo = request.form.get('ids') or ''
        if not _re.fullmatch(r'[0-9]{1,12}(,[0-9]{1,12}){0,4999}', crudo):
            raise ValueError('La lista de movimientos no es válida.')
        ids = [int(x) for x in crudo.split(',')]

        cambiados = database.categorizar_movimientos(ids, categoria, anterior)
        return jsonify({'ok': True, 'ids': cambiados})
    except ValueError as e:
        return jsonify({'ok': False, 'error': str(e)}), 400
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 500


# =============================================================================
# IMPORTAR EXCEL — el popup "Bulk import" de /gastos
# =============================================================================
#
# Un Excel = muchos /agregar. Columna = campo del form, mismo nombre, mismos
# valores: cada fila arma el dict que mandaría el formulario y pasa por
# `_leer_alta_form` + `_guardar_movimiento`. Regla nueva de alta → va AHÍ, no acá.
#
# Previsualizar = importar de verdad en una transacción y deshacerla. Lo que se
# ve es lo que se carga (cuotas, factor de sueldo), sin una segunda lógica.
#
# Todo o nada: una fila con error → no se guarda ninguna.

_IMPORTAR_FILAS_MAX = 1000
_IMPORTAR_DESCOMPRIMIDO_MAX = 20 * 1024 * 1024   # un .xlsx es un zip: 1 MB puede inflar a GB
_IMPORTAR_HOJA = 'movimientos'

# (columna, obligatoria, valores, qué va, ejemplo). ORDEN = el de la plantilla.
_IMPORTAR_COLUMNAS = (
    ('fecha', 'sí', 'fecha', 'Día del movimiento.', date(2026, 9, 15)),
    ('descripcion', 'sí', f'texto, hasta {_MOV_DESC_MAX} letras',
     'Con categoria Fijo: el mismo nombre que tiene el gasto fijo.', 'Supermercado'),
    ('tipo', 'sí', ', '.join(_MOV_TIPOS_ALTA),
     'cambio = pasar plata de una moneda o persona a otra.', 'gasto'),
    ('moneda', 'sí', ', '.join(_MOV_MONEDAS), 'ars = pesos, usd = dólares.', 'ars'),
    ('monto', 'sí', 'número, sin signo',
     'Siempre positivo: si suma o resta lo dice el tipo. El equivalente en '
     'dólares usa la cotización del momento de importar, no la de la fecha.', 15000.50),
    ('categoria', 'sí (en cambio: vacía)', 'las del desplegable, según el tipo',
     'Elegir primero el tipo.', 'Comida y bebida'),
    ('persona', 'sí', ', '.join(_MOV_PERSONAS), 'De quién es el movimiento.', 'mari'),
    ('personal', 'no', '0, 1',
     '1 = va a la cuenta personal de esa persona. 0 o vacía = fondo familiar.', 0),
    ('costo_envio', 'no', 'número', 'Solo gasto.', None),
    ('total_cuotas', 'no', f'entero, 1 a {_MOV_CUOTAS_MAX}',
     'Solo gasto en cuotas: carga la cuota 1 y crea el gasto fijo. El monto es '
     'el de una cuota.', None),
    ('persona_final', 'solo en cambio', ', '.join(_MOV_PERSONAS), 'Quién recibe.', None),
    ('moneda_final', 'solo en cambio', ', '.join(_MOV_MONEDAS), 'En qué moneda recibe.', None),
    ('monto_final', 'solo en cambio entre monedas', 'número', 'Cuánto recibe.', None),
)
_IMPORTAR_NOMBRES     = tuple(c[0] for c in _IMPORTAR_COLUMNAS)
_IMPORTAR_OBLIGATORIAS = ('fecha', 'descripcion', 'tipo', 'moneda', 'monto',
                          'categoria', 'persona')
_IMPORTAR_NUMERICAS   = ('monto', 'costo_envio', 'total_cuotas', 'monto_final')

# Columnas que en cada tipo van vacías. /agregar las ignora (el form las
# esconde); acá llena = error, porque casi seguro está mal el tipo.
_IMPORTAR_FINALES = ('persona_final', 'moneda_final', 'monto_final')
_IMPORTAR_NO_VAN = {
    'gasto':   _IMPORTAR_FINALES,
    'ingreso': ('costo_envio', 'total_cuotas') + _IMPORTAR_FINALES,
    'cambio':  ('categoria', 'costo_envio', 'total_cuotas'),
}


def _plantilla_importar():
    """El .xlsx vacío, en un BytesIO. Se genera: siempre al día con las categorías."""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.datavalidation import DataValidation

    libro  = Workbook()
    hoja   = libro.active
    hoja.title = _IMPORTAR_HOJA
    ayuda  = libro.create_sheet('Explicaciones')
    listas = libro.create_sheet('Listas')
    listas.sheet_state = 'hidden'

    fuente  = Font(bold=True, color='FFFFFF')
    oscuro  = PatternFill('solid', fgColor='1F4E78')   # obligatorias
    claro   = PatternFill('solid', fgColor='7F7F7F')   # opcionales
    anchos  = {'descripcion': 38, 'categoria': 18}
    letra   = {n: get_column_letter(i) for i, n in enumerate(_IMPORTAR_NOMBRES, 1)}
    ultima  = _IMPORTAR_FILAS_MAX + 1

    # Hoja 1: solo encabezados. Sin filas de ejemplo: se importarían.
    for nombre in _IMPORTAR_NOMBRES:
        celda = hoja[f'{letra[nombre]}1']
        celda.value, celda.font = nombre, fuente
        celda.fill = oscuro if nombre in _IMPORTAR_OBLIGATORIAS else claro
        columna = hoja.column_dimensions[letra[nombre]]
        columna.width = anchos.get(nombre, 14)
        if nombre == 'fecha':
            columna.number_format = 'dd/mm/yyyy'
        elif nombre in ('monto', 'costo_envio', 'monto_final'):
            columna.number_format = '#,##0.00'
    hoja.freeze_panes = 'A2'

    for i, tipo in enumerate(('gasto', 'ingreso'), 1):
        for fila, categoria in enumerate(CATEGORIAS[tipo], 1):
            listas.cell(fila, i, categoria)

    def validar(nombres, mensaje, **regla):
        dv = DataValidation(allow_blank=True, showErrorMessage=True,
                            errorTitle='Valor no válido', error=mensaje, **regla)
        for n in nombres:
            dv.add(f'{letra[n]}2:{letra[n]}{ultima}')
        hoja.add_data_validation(dv)

    def lista(*valores):
        return {'type': 'list', 'formula1': '"' + ','.join(valores) + '"'}

    validar(['tipo'], 'Elegí un tipo de la lista.', **lista(*_MOV_TIPOS_ALTA))
    validar(['moneda', 'moneda_final'], 'Elegí ars o usd.', **lista(*_MOV_MONEDAS))
    validar(['persona', 'persona_final'], 'Elegí elias o mari.', **lista(*_MOV_PERSONAS))
    validar(['personal'], '1 = cuenta personal, 0 = fondo familiar.', **lista('0', '1'))
    n_gasto, n_ingreso = len(CATEGORIAS['gasto']), len(CATEGORIAS['ingreso'])
    validar(['categoria'], 'Elegí una categoría de la lista (depende del tipo).',
            type='list',
            formula1=f'IF(${letra["tipo"]}2="ingreso",Listas!$B$1:$B${n_ingreso},'
                     f'Listas!$A$1:$A${n_gasto})')
    validar(['fecha'], 'Tiene que ser una fecha.', type='date', operator='between',
            formula1=f'DATE({_MOV_ANIOS[0]},1,1)', formula2=f'DATE({_MOV_ANIOS[1]},12,31)')
    validar(['monto', 'costo_envio', 'monto_final'], 'Tiene que ser un número, sin signo.',
            type='decimal', operator='greaterThanOrEqual', formula1='0')
    validar(['total_cuotas'], f'Un entero entre 1 y {_MOV_CUOTAS_MAX}.', type='whole',
            operator='between', formula1='1', formula2=str(_MOV_CUOTAS_MAX))

    ayuda.append(('columna', 'obligatoria', 'valores', 'qué va', 'ejemplo'))
    for fila in _IMPORTAR_COLUMNAS:
        ayuda.append(fila)
    ayuda.append(())
    ayuda.append((f'Los datos van en la hoja "{_IMPORTAR_HOJA}", un movimiento por fila '
                  f'(hasta {_IMPORTAR_FILAS_MAX}). No cambies los nombres de las columnas.',))
    for ancho, col in zip((16, 28, 34, 70, 18), 'ABCDE'):
        ayuda.column_dimensions[col].width = ancho
    for celda in ayuda[1]:
        celda.font, celda.fill = fuente, oscuro
    for fila in ayuda.iter_rows(min_row=2, max_row=len(_IMPORTAR_COLUMNAS) + 1):
        for celda in fila:
            celda.alignment = Alignment(wrap_text=True, vertical='top', horizontal='left')
            if isinstance(celda.value, date):
                celda.number_format = 'dd/mm/yyyy'

    salida = io.BytesIO()
    libro.save(salida)
    salida.seek(0)
    return salida


def _leer_excel_importar(archivo):
    """
    .xlsx → [(número de fila en Excel, {columna: valor crudo})], sin las filas
    vacías. ValueError si el archivo entero no sirve (no es Excel, falta una
    columna, sobra una desconocida, sin filas, demasiadas).
    """
    from openpyxl import load_workbook

    datos = io.BytesIO(archivo.read())
    try:
        with zipfile.ZipFile(datos) as z:
            descomprimido = sum(i.file_size for i in z.infolist())
    except zipfile.BadZipFile:
        raise ValueError('El archivo tiene que ser un Excel .xlsx.') from None
    if descomprimido > _IMPORTAR_DESCOMPRIMIDO_MAX:
        raise ValueError('El Excel es demasiado grande.')

    try:
        # data_only: el resultado de las fórmulas, no el texto de la fórmula.
        libro = load_workbook(datos, read_only=True, data_only=True)
        hoja = (libro[_IMPORTAR_HOJA] if _IMPORTAR_HOJA in libro.sheetnames
                else libro.worksheets[0])
        hoja.reset_dimensions()   # hay programas que la declaran mal y se perderían filas
        filas = [(n, f) for n, f in enumerate(hoja.iter_rows(values_only=True), 1)
                 if any(v is not None and str(v).strip() for v in f)]
    except Exception:
        raise ValueError('No se pudo leer el Excel. Usá el template.') from None

    if not filas or filas[0][0] != 1:
        raise ValueError('La primera fila tiene que ser la de los nombres de las columnas.')
    encabezado = [str(v).strip() if v is not None else '' for v in filas[0][1]]
    nombres = [n for n in encabezado if n]
    faltan  = [n for n in _IMPORTAR_OBLIGATORIAS if n not in nombres]
    sobran  = [n for n in nombres if n not in _IMPORTAR_NOMBRES]
    if faltan:
        raise ValueError('Faltan columnas: ' + ', '.join(faltan) + '. Usá el template.')
    if sobran:
        raise ValueError('Hay columnas que no existen: ' + ', '.join(sobran) + '.')
    if len(set(nombres)) != len(nombres):
        raise ValueError('Hay columnas repetidas.')

    # Solo las columnas con nombre: una nota suelta al costado no es un movimiento.
    salida = []
    for n, fila in filas[1:]:
        crudo = {c: v for c, v in zip(encabezado, fila)
                 if c and v is not None and str(v).strip()}
        if crudo:
            salida.append((n, crudo))
    if not salida:
        raise ValueError('El Excel no tiene movimientos cargados.')
    if len(salida) > _IMPORTAR_FILAS_MAX:
        raise ValueError(f'Son {len(salida)} movimientos: el máximo es '
                         f'{_IMPORTAR_FILAS_MAX} por archivo.')
    return salida


def _celda_importar(valor):
    """Valor de una celda → el texto que mandaría el formulario."""
    if valor is None:
        return ''
    if isinstance(valor, date):                 # datetime también es date
        return valor.isoformat()[:10]
    if isinstance(valor, float) and valor.is_integer():
        valor = int(valor)
    return str(valor)


def _leer_fila_importar(crudo):
    """
    Una fila → datos validados, con `_leer_alta_form`. Encima, lo que en
    pantalla garantiza el form (desplegables, campos escondidos) y en una celda
    no lo garantiza nadie. ValueError con el motivo.
    """
    for columna in _IMPORTAR_NUMERICAS:
        valor = crudo.get(columna)
        # Texto no: "1.234" escrito como texto se leería 1,234.
        if valor is not None and (isinstance(valor, bool)
                                  or not isinstance(valor, (int, float))):
            raise ValueError(f'{columna} tiene que ser un número, no un texto.')

    form = {n: _celda_importar(crudo.get(n)) for n in _IMPORTAR_NOMBRES}
    if form['personal'] not in ('', '0', '1'):
        raise ValueError('personal tiene que ser 0 o 1.')
    form['cuotas_checkbox'] = '1' if form['total_cuotas'] else ''

    datos = _leer_alta_form(form)
    tipo = datos['tipo']
    for columna in _IMPORTAR_NO_VAN[tipo]:
        if form[columna]:
            raise ValueError(f'{columna} no va en un movimiento de tipo {tipo}.')
    if datos['personal'] and form['total_cuotas']:
        raise ValueError('Las cuotas son del fondo familiar: no van en un movimiento personal.')
    if tipo != 'cambio':
        if not datos['categoria']:
            raise ValueError('Falta la categoría.')
        if datos['categoria'] not in CATEGORIAS[tipo]:
            raise ValueError(f'La categoría "{datos["categoria"]}" no existe para un {tipo}.')
    return datos


def _fmt_monto(monto, moneda):
    return fmt_ars(monto) if moneda == 'ars' else fmt_usd(monto)


def _detalle_importar(mov, mov2):
    """Lo que no entra en las columnas de la vista previa, en frases cortas."""
    detalle = []
    if mov2:
        nombre = 'Elías' if mov2['persona'] == 'elias' else 'Mari'
        detalle.append(f'→ {nombre} recibe {_fmt_monto(mov2["monto"], mov2["moneda"])}')
    if mov['personal']:
        detalle.append('Cuenta personal')
    if mov['factor_aplicado'] is not None:
        entra = _fmt_monto(mov['monto'] * mov['factor_aplicado'], mov['moneda'])
        detalle.append(f'Al fondo entran {entra} (× {mov["factor_aplicado"]})')
    if mov['costo_envio']:
        detalle.append(f'Envío {_fmt_monto(mov["costo_envio"], mov["moneda"])}')
    if mov['cuota_numero']:
        detalle.append(f'Cuota {mov["cuota_numero"]}/{mov["cuota_total"]}')
    return detalle


def _importar_movimientos(filas, escribir):
    """
    Pasa todas las filas por el alta normal en UNA transacción. Commit solo si
    `escribir` y ninguna falló; si no, se deshace. Devuelve lo que muestra la
    vista previa: {'filas', 'errores', 'repetidos', 'totales'}.
    """
    cfg = config.cargar_config(CONFIG_FILE)
    yo  = _persona_actual(cfg)
    salida, errores, repetidos, totales = [], 0, 0, {}
    conn = database.conectar()
    try:
        for n, crudo in filas:
            try:
                datos = _leer_fila_importar(crudo)
                # Repetido = aviso, no error: dos gastos iguales el mismo día
                # existen. Contra la cuenta personal del OTRO no se avisa: sería
                # contarle a uno qué cargó el otro (ver _es_ajeno).
                repetido = (
                    not (datos['personal'] and datos['persona'] != yo)
                    and database.existe_movimiento_igual(
                        datos['fecha'], datos['descripcion'], datos['persona'],
                        datos['moneda'],
                        'gasto' if datos['tipo'] == 'cambio' else datos['tipo'],
                        datos['monto'], datos['personal'], conn=conn))
                mov, mov2 = _guardar_movimiento(datos, cfg, conn=conn)
            except ValueError as e:
                errores += 1
                fila = {c: _celda_importar(crudo.get(c)) for c in
                        ('fecha', 'descripcion', 'persona', 'moneda', 'tipo',
                         'categoria', 'monto')}
                salida.append(dict(fila, fila=n, error=str(e), repetido=False, detalle=[],
                                   fecha=fmt_fecha(fila['fecha'])))
                continue

            repetidos += repetido
            if mov['tipo'] != 'cambio':
                clave = (mov['tipo'], mov['moneda'])
                totales[clave] = totales.get(clave, 0) + mov['monto']
            salida.append({
                'fila': n, 'error': None, 'repetido': repetido,
                'fecha': fmt_fecha(mov['fecha']), 'descripcion': mov['descripcion'],
                'persona': mov['persona'], 'moneda': mov['moneda'], 'tipo': mov['tipo'],
                'categoria': mov['categoria'],
                'monto': _fmt_monto(mov['monto'], mov['moneda']),
                'detalle': _detalle_importar(mov, mov2),
            })
        if escribir and not errores:
            conn.commit()
        else:
            conn.rollback()
    finally:
        conn.close()   # sin commit, cerrar también deshace

    return {
        'filas': salida, 'errores': errores, 'repetidos': repetidos,
        'totales': [f'{nombre}: ' + ' + '.join(
                        _fmt_monto(totales[tipo, m], m) for m in _MOV_MONEDAS
                        if (tipo, m) in totales)
                    for tipo, nombre in (('gasto', 'Gastos'), ('ingreso', 'Ingresos'))
                    if any(t == tipo for t, _ in totales)],
    }


@app.route('/descargar/template-gastos.xlsx')
def descargar_template_gastos():
    respuesta = send_file(
        _plantilla_importar(), as_attachment=True,
        download_name='nucleo-importar-movimientos.xlsx',
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    respuesta.headers['Cache-Control'] = 'no-store'
    return respuesta


@app.route('/api/gastos/importar', methods=['POST'])
def api_gastos_importar():
    """
    Form multipart: `archivo` (.xlsx) y `confirmar` ('1' = guardar; si no, vista
    previa). Con errores no guarda nada: `importados` = 0 y vuelve la misma
    vista previa con los motivos.
    """
    try:
        archivo = request.files.get('archivo')
        if archivo is None:
            raise ValueError('Elegí un archivo Excel.')
        filas = _leer_excel_importar(archivo)
        resultado = _importar_movimientos(filas, escribir=False)
        importados = 0
        if request.form.get('confirmar') == '1' and not resultado['errores']:
            hacer_backup_db('manual', 'antes de importar excel')
            resultado = _importar_movimientos(filas, escribir=True)
            importados = 0 if resultado['errores'] else len(filas)
        return jsonify({'ok': True, 'importados': importados, **resultado})
    except ValueError as e:
        return jsonify({'ok': False, 'error': str(e)}), 400
    except Exception as e:
        log(f'ERROR: importar Excel: {e}')
        return jsonify({'ok': False, 'error': str(e)}), 500


# =============================================================================
# RUTA: Página de resumen
# URL: http://localhost:5000/resumen
# =============================================================================

@app.route('/resumen')
def resumen():
    _cfg                = config.cargar_config(CONFIG_FILE)
    saldos              = database.calcular_saldos()
    cotizacion_valor    = float(_cfg.get('cotizacion_valor') or 1.0)
    movimientos, _total = database.obtener_movimientos()
    gastos_fijos        = database.obtener_gastos_fijos()
    movimientos_json    = [
        {
            'id':          int(m['id']),
            'fecha':       str(m['fecha']),
            'descripcion': str(m['descripcion']),
            'persona':     str(m['persona']),
            'moneda':      str(m['moneda']),
            'tipo':        str(m['tipo']),
            'monto':       float(m['monto']),
            'categoria':   str(m['categoria']) if m['categoria'] else None,
            'costo_envio': float(m['costo_envio']) if m['costo_envio'] else None,
            # Equivalente en USD calculado al insertar/editar (cotización histórica).
            # Puede ser None en movimientos previos al backfill.
            'monto_usd':                float(m['monto_usd']) if m['monto_usd'] is not None else None,
            'cotizacion_usd_aplicada':  float(m['cotizacion_usd_aplicada']) if m['cotizacion_usd_aplicada'] is not None else None,
        }
        for m in movimientos
    ]
    gastos_fijos_json = [
        {
            'id':           int(gf['id']),
            'descripcion':  str(gf['descripcion']),
            'activo':       bool(gf['activo']),
            'es_cuota':     bool(gf['es_cuota']),
            'total_cuotas': int(gf['total_cuotas']) if gf['total_cuotas'] else None,
            'cuota_actual': int(gf['cuota_actual']) if gf['cuota_actual'] else None,
        }
        for gf in gastos_fijos
    ]
    return render_template('resumen.html', saldos=saldos,
                           movimientos_json=movimientos_json,
                           gastos_fijos_json=gastos_fijos_json,
                           cotizacion_valor=cotizacion_valor)


# =============================================================================
# MÓDULO PERSONAL — la cuenta propia de cada uno
# URL: GET /personal   (una sola página: movimientos arriba, resumen abajo)
# =============================================================================
#
# QUÉ MUESTRA: los movimientos cargados con el checkbox "Personal" tildado,
# de la persona que está logueada (`_persona_actual`), MÁS el resto del
# sueldo que el factor deja afuera del fondo.
#
# Ese resto NO es una fila de la base: se deriva. Acá se lo convierte en una
# FILA SINTÉTICA para que se vea en la lista como cualquier otro ingreso,
# marcada con `sintetico: True`. No se puede editar ni borrar desde esta
# pantalla — se toca el sueldo real, en Gastos —, y su `id` ES el del sueldo
# real justamente para poder linkearlo.
#
# PRIVACIDAD: cada uno ve solo lo suyo. No hay parámetro de persona en la
# URL a propósito: la identidad sale de la sesión y nada más.
#
# SIN patrón de página sin scroll (`.layout-desktop`): esta hoja SÍ scrollea,
# el resumen vive abajo de todo.


def _personal_fila(mov):
    """Un movimiento personal real, listo para el template."""
    return {
        'id':           int(mov['id']),
        'fecha':        str(mov['fecha']),
        'descripcion':  str(mov['descripcion']),
        'persona':      str(mov['persona']),
        'moneda':       str(mov['moneda']),
        'tipo':         str(mov['tipo']),
        'monto':        float(mov['monto']),
        'categoria':    str(mov['categoria']) if mov['categoria'] else None,
        'costo_envio':  float(mov['costo_envio']) if mov['costo_envio'] else None,
        'monto_usd':    float(mov['monto_usd']) if mov['monto_usd'] is not None else None,
        'sintetico':    False,
    }


def _personal_fila_sueldo(fila):
    """
    El resto de un sueldo, como fila sintética de la cuenta personal.

    `id` es el del SUELDO REAL (fila del fondo): el template lo usa para
    mandar a editarlo allá, que es el único lugar donde se toca.
    """
    return {
        'id':           int(fila['id']),
        'fecha':        str(fila['fecha']),
        'descripcion':  'Sueldo · parte personal',
        'persona':      str(fila['persona']),
        'moneda':       str(fila['moneda']),
        'tipo':         'ingreso',
        'monto':        float(fila['resto']),
        'categoria':    'Sueldo',
        'costo_envio':  None,
        'monto_usd':    float(fila['resto_usd'] or 0.0),
        'sintetico':    True,
        # Para el subtítulo: "15 % de AR$ 1.000.000". Se guarda el porcentaje
        # ya redondeado (sin decimales si es redondo, con uno si no) porque en
        # Jinja formatear un número en castellano es más engorroso que acá.
        'sueldo_monto': float(fila['monto']),
        'resto_pct':    _pct_texto((1 - float(fila['factor_aplicado'])) * 100),
    }


def _pct_texto(valor):
    """`15.0` → `'15'`; `33.33` → `'33,3'`. Coma decimal, como toda la app."""
    redondeado = round(valor, 1)
    if abs(redondeado - round(redondeado)) < 0.05:
        return str(int(round(redondeado)))
    return f'{redondeado:.1f}'.replace('.', ',')


def _personal_movimientos(persona, mes=None, vista='mes'):
    """
    La lista de la cuenta personal: movimientos propios + sueldos derivados,
    mezclados y ordenados por fecha descendente (desempate por id, igual que
    `obtener_movimientos`). Retorna `(filas, total)`.
    """
    mes_filtro = mes if vista == 'mes' else None
    limite     = 100 if vista == 'ultimos100' else None

    reales = database.obtener_movimientos(
        persona=persona, mes=mes_filtro, limite=limite, ambito='personal')[0]
    sueldos = database.obtener_sueldos_resto(persona, mes=mes_filtro, limite=limite)

    filas = ([_personal_fila(m) for m in reales] +
             [_personal_fila_sueldo(s) for s in sueldos])
    filas.sort(key=lambda f: (f['fecha'], f['id']), reverse=True)

    if limite is not None:
        filas = filas[:limite]
    return filas, len(filas)


@app.route('/personal')
def personal():
    cfg     = config.cargar_config(CONFIG_FILE)
    persona = _persona_actual(cfg)

    nav   = _nav_mes(request.args.get('mes'))
    vista = request.args.get('vista', 'mes')
    if vista not in ('mes', 'ultimos100', 'todos'):
        vista = 'mes'

    movimientos, total = _personal_movimientos(persona, nav['mes'], vista)

    # ── Saldos: la MISMA tarjeta de /gastos, con otras dos filas ──────────
    # `_tarjeta_saldos.html` y sus gauges comparan dos mitades (A vs B) en
    # cada moneda. Acá las mitades son "Personal" (la cuenta propia) y
    # "Núcleo" (lo que esta persona tiene DENTRO del fondo familiar).
    #
    # ⚠ "Núcleo" es la parte de ESTA persona en el fondo (`elias_ars` o
    # `mari_ars`), NO el fondo entero. La pregunta que responde la tarjeta es
    # "cuánta plata tengo yo en total, y de esa cuánta es mía y cuánta la
    # tengo pero es del núcleo" — sumar la plata del otro rompía las tres
    # filas: Núcleo mostraba el total de la casa y Total daba una cifra que
    # no era de nadie. (Bug del 2026-09-19.)
    #
    # Se le arma a `_calcular_gauges` un dict con la MISMA forma que el del
    # fondo, poniendo lo personal donde va `elias` y lo del núcleo donde va
    # `mari`. Así los dos partials y el helper de gauges se reusan tal cual,
    # sin una rama nueva adentro: lo propio de esta pantalla son las etiquetas.
    personal_saldos = database.calcular_saldos_personales(persona)
    fondo           = database.calcular_saldos()
    nucleo_ars      = fondo[f'{persona}_ars']
    nucleo_usd      = fondo[f'{persona}_usd']

    saldos_gauge = {
        'elias_ars':       personal_saldos['ars'],
        'elias_usd':       personal_saldos['usd'],
        'mari_ars':        nucleo_ars,
        'mari_usd':        nucleo_usd,
        'elias_total_usd': personal_saldos['total_usd'],
        'mari_total_usd':  fondo[f'{persona}_total_usd'],
        # `ars_total_usd`/`usd_total_usd` a propósito NO van: los usa
        # `_calcular_gauges` solo en modo histórico, que en esta pantalla no
        # existe (no hay selector de fecha), y los del fondo serían de la casa
        # entera. El helper los lee con `.get(..., 0.0)`.
    }
    cotizacion_valor = float(cfg.get('cotizacion_valor') or 1.0)

    # "Personal" se pinta del color de la persona logueada (esa plata es suya),
    # así que su clase de color ES la persona; "Núcleo" lleva el morado del
    # acento, el color de la marca. En los relojes de AR$ y USD la porción
    # propia toma en cambio el color de ESA moneda (`clase_ars`/`clase_usd`):
    # así cada reloj se lee como "cuánto de este peso/dólar es mío".
    filas_saldos = [
        {'clave': 'personal', 'etiqueta': 'Personal', 'clase': persona,
         'ars': personal_saldos['ars'], 'usd': personal_saldos['usd']},
        {'clave': 'nucleo',   'etiqueta': 'Núcleo',   'clase': 'nucleo',
         'ars': nucleo_ars,   'usd': nucleo_usd},
    ]

    # El resumen de abajo es el MISMO dashboard que /resumen (partial
    # `_dashboard_resumen.html` + `static/resumen.js`), alimentado con los
    # movimientos personales de TODA la base — no los del mes: el navegador
    # de mes del dashboard es del cliente y necesita el historial completo
    # para dibujar los "últimos 6 meses".
    #
    # `gastos_fijos` va vacío y la sección se esconde (`dash_fijos=False`):
    # los fijos cuelgan de la tabla `gastos_fijos`, que es del fondo familiar.
    historial, _ = _personal_movimientos(persona, vista='todos')

    return render_template(
        'personal.html',
        persona=persona,
        persona_nombre=('Elías' if persona == 'elias' else 'Mari'),
        saldos=saldos_gauge,
        filas_saldos=filas_saldos,
        saldos_a={'etiqueta': 'Personal', 'clase': persona,
                  'clase_ars': 'ars', 'clase_usd': 'usd'},
        saldos_b={'etiqueta': 'Núcleo',   'clase': 'nucleo'},
        saldos_fecha=False,
        gauges=_calcular_gauges(saldos_gauge, cotizacion_valor),
        cotizacion_valor=cotizacion_valor,
        movimientos=movimientos,
        total_movimientos=total,
        vista=vista,
        movimientos_json=historial,
        gastos_fijos_json=[],
        dash_fijos=False,
        **nav)


# =============================================================================
# MÓDULO CALENDARIO — rutas (tareas del hogar)
# =============================================================================
#
# GET  /calendario                          → página completa (template la hace frontend-dev)
# GET  /api/actividades                     → payload fresco (JSON)
# POST /api/actividades/crear               → alta
# POST /api/actividades/<id>/editar         → edición completa
# POST /api/actividades/<id>/completar      → marcar hecha (repetir o archivar)
# POST /api/actividades/<id>/reactivar      → reactivar archivada
# POST /api/actividades/<id>/eliminar       → borrado (con su historial)
#
# Todas las mutaciones responden AJAX con {'ok': True, **_act_payload()} —
# el cliente re-renderiza todo con datos frescos. Errores: {'ok': False,
# 'error': str(e)}, 400 (validación) / 500 (excepción). No-AJAX: redirect.

def _es_ajax():
    return request.headers.get('X-Requested-With') == 'XMLHttpRequest'


def _act_parsear_fecha_opcional(valor, nombre_campo):
    """Valida que `valor` sea '' o 'YYYY-MM-DD'. Lanza ValueError si es inválida."""
    valor = (valor or '').strip()
    if not valor:
        return None
    try:
        datetime.strptime(valor, '%Y-%m-%d')
    except ValueError:
        raise ValueError(f"Fecha inválida en '{nombre_campo}': {valor}")
    return valor


def _act_leer_form_comun(form):
    """Lee y valida los campos comunes a crear/editar. Devuelve dict listo
    para pasar a database.agregar_actividad / editar_actividad (mismo orden
    de parámetros salvo el id)."""
    nombre = (form.get('nombre') or '').strip()
    if not nombre:
        raise ValueError("El nombre es obligatorio.")

    area = form.get('area', '')
    if area not in CAL_AREAS:
        raise ValueError(f"Área inválida: {area}")

    responsable = form.get('responsable', '')
    if responsable not in CAL_RESPONSABLES:
        raise ValueError(f"Responsable inválido: {responsable}")

    recurrente = 1 if form.get('recurrente') == '1' else 0

    intervalo_n = None
    intervalo_u = form.get('intervalo_u') or None
    if recurrente:
        if intervalo_u not in CAL_UNIDADES:
            raise ValueError(f"Unidad de intervalo inválida: {intervalo_u}")
        intervalo_n_str = (form.get('intervalo_n') or '').strip()
        try:
            intervalo_n = int(intervalo_n_str)
        except ValueError:
            raise ValueError("El intervalo debe ser un número entero.")
        if intervalo_n <= 0:
            raise ValueError("El intervalo debe ser mayor a 0.")
    elif intervalo_u is not None and intervalo_u not in CAL_UNIDADES:
        raise ValueError(f"Unidad de intervalo inválida: {intervalo_u}")

    ultima = _act_parsear_fecha_opcional(form.get('ultima'), 'ultima')
    proxima_manual = _act_parsear_fecha_opcional(form.get('proxima_manual'), 'proxima_manual')

    avisar = 1 if form.get('avisar') == '1' else 0

    lead_dias_str = (form.get('lead_dias') or '').strip()
    try:
        lead_dias = int(lead_dias_str) if lead_dias_str else 0
    except ValueError:
        raise ValueError("lead_dias debe ser un número entero.")
    if lead_dias < 0:
        raise ValueError("lead_dias no puede ser negativo.")

    uso_nota = (form.get('uso_nota') or '').strip() or None

    return dict(
        nombre=nombre, area=area, responsable=responsable,
        recurrente=recurrente, intervalo_n=intervalo_n, intervalo_u=intervalo_u,
        ultima=ultima, proxima_manual=proxima_manual,
        avisar=avisar, lead_dias=lead_dias, uso_nota=uso_nota,
    )


@app.route('/calendario')
def calendario():
    return render_template('calendario.html',
        datos=_act_payload(),
        cal_areas=CAL_AREAS,
        cal_responsables=CAL_RESPONSABLES,
    )


@app.route('/api/actividades')
def api_actividades():
    return jsonify({'ok': True, **_act_payload()})


@app.route('/api/actividades/crear', methods=['POST'])
def api_actividades_crear():
    try:
        datos = _act_leer_form_comun(request.form)
        database.agregar_actividad(**datos)
        if _es_ajax():
            return jsonify({'ok': True, **_act_payload()})
        return redirect(url_for('calendario'))
    except ValueError as e:
        if _es_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 400
        return redirect(url_for('calendario'))
    except Exception as e:
        if _es_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 500
        return redirect(url_for('calendario'))


@app.route('/api/actividades/<int:id>/editar', methods=['POST'])
def api_actividades_editar(id):
    try:
        if database.obtener_actividad(id) is None:
            raise ValueError(f"No existe la actividad {id}.")
        datos = _act_leer_form_comun(request.form)
        database.editar_actividad(id, **datos)
        if _es_ajax():
            return jsonify({'ok': True, **_act_payload()})
        return redirect(url_for('calendario'))
    except ValueError as e:
        if _es_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 400
        return redirect(url_for('calendario'))
    except Exception as e:
        if _es_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 500
        return redirect(url_for('calendario'))


@app.route('/api/actividades/<int:id>/completar', methods=['POST'])
def api_actividades_completar(id):
    from datetime import date
    try:
        if database.obtener_actividad(id) is None:
            raise ValueError(f"No existe la actividad {id}.")

        fecha_hecha = (request.form.get('fecha_hecha') or '').strip()
        if not fecha_hecha:
            raise ValueError("fecha_hecha es obligatoria.")
        try:
            fecha_hecha_dt = datetime.strptime(fecha_hecha, '%Y-%m-%d').date()
        except ValueError:
            raise ValueError(f"Fecha inválida en 'fecha_hecha': {fecha_hecha}")
        if fecha_hecha_dt > date.today():
            raise ValueError("fecha_hecha no puede ser futura.")

        repetir = request.form.get('repetir') == '1'

        intervalo_n = None
        intervalo_u = request.form.get('intervalo_u') or None
        if intervalo_u is not None or (request.form.get('intervalo_n') or '').strip():
            if intervalo_u not in CAL_UNIDADES:
                raise ValueError(f"Unidad de intervalo inválida: {intervalo_u}")
            intervalo_n_str = (request.form.get('intervalo_n') or '').strip()
            try:
                intervalo_n = int(intervalo_n_str)
            except ValueError:
                raise ValueError("El intervalo debe ser un número entero.")
            if intervalo_n <= 0:
                raise ValueError("El intervalo debe ser mayor a 0.")

        database.completar_actividad(id, fecha_hecha, repetir, intervalo_n, intervalo_u)
        if _es_ajax():
            return jsonify({'ok': True, **_act_payload()})
        return redirect(url_for('calendario'))
    except ValueError as e:
        if _es_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 400
        return redirect(url_for('calendario'))
    except Exception as e:
        if _es_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 500
        return redirect(url_for('calendario'))


@app.route('/api/actividades/<int:id>/reactivar', methods=['POST'])
def api_actividades_reactivar(id):
    try:
        if database.obtener_actividad(id) is None:
            raise ValueError(f"No existe la actividad {id}.")
        database.reactivar_actividad(id)
        if _es_ajax():
            return jsonify({'ok': True, **_act_payload()})
        return redirect(url_for('calendario'))
    except ValueError as e:
        if _es_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 400
        return redirect(url_for('calendario'))
    except Exception as e:
        if _es_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 500
        return redirect(url_for('calendario'))


@app.route('/api/actividades/<int:id>/eliminar', methods=['POST'])
def api_actividades_eliminar(id):
    try:
        if database.obtener_actividad(id) is None:
            raise ValueError(f"No existe la actividad {id}.")
        database.eliminar_actividad(id)
        if _es_ajax():
            return jsonify({'ok': True, **_act_payload()})
        return redirect(url_for('calendario'))
    except ValueError as e:
        if _es_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 400
        return redirect(url_for('calendario'))
    except Exception as e:
        if _es_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 500
        return redirect(url_for('calendario'))


# =============================================================================
# MÓDULO LACTANCIA — rutas (banco de leche)
# =============================================================================
#
# GET  /lactancia                        → página completa
# GET  /api/lactancia                    → payload fresco (JSON)
# POST /api/lactancia/crear              → alta (flujo estándar: heladera)
# POST /api/lactancia/<id>/cerrar        → marcar usada o descartada
# POST /api/lactancia/freezar            → combinar heladeras tildadas → 1 freezer
# POST /api/lactancia/<id>/reabrir       → deshacer un cierre (traslado: completo)
# POST /api/lactancia/<id>/editar        → corregir volumen/fecha/hora/notas
# POST /api/lactancia/<id>/eliminar      → borrado definitivo
#
# Mismo contrato que Calendario: mutaciones responden AJAX con
# {'ok': True, **_lac_payload()} (el cliente re-renderiza todo). Errores:
# {'ok': False, 'error': str(e)}, 400 (validación) / 500. No-AJAX: redirect.

@app.route('/lactancia')
def lactancia():
    return render_template('lactancia.html', datos=_lac_payload())


@app.route('/api/lactancia')
def api_lactancia():
    return jsonify({'ok': True, **_lac_payload()})


@app.route('/api/lactancia/crear', methods=['POST'])
def api_lactancia_crear():
    try:
        datos = _lac_leer_form_alta(request.form)
        _lac_validar_capacidad(datos['volumen_ml'], _lac_params())
        database.agregar_partida_lactancia(**datos)
        if _es_ajax():
            return jsonify({'ok': True, **_lac_payload()})
        return redirect(url_for('lactancia'))
    except ValueError as e:
        if _es_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 400
        return redirect(url_for('lactancia'))
    except Exception as e:
        if _es_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 500
        return redirect(url_for('lactancia'))


@app.route('/api/lactancia/<int:id>/cerrar', methods=['POST'])
def api_lactancia_cerrar(id):
    try:
        partida = database.obtener_partida_lactancia(id)
        if partida is None:
            raise ValueError(f"No existe la partida {id}.")
        if partida['motivo_cierre']:
            raise ValueError("La partida ya está cerrada.")

        motivo = request.form.get('motivo', '')
        if motivo not in ('usada', 'descartada'):
            raise ValueError(f"Motivo de cierre inválido: {motivo}")

        fecha_cierre = _lac_parsear_fecha_cierre(request.form.get('fecha_cierre'))
        notas = (request.form.get('notas') or '').strip()[:200] or None

        # Consumo real de León (opcional, solo 'usada'): cuántos ml tomó de la
        # bolsa. El resto es desperdicio. Sin dato = se asume que tomó todo.
        consumido_ml = None
        if motivo == 'usada':
            crudo = (request.form.get('consumido_ml') or '').strip()
            if crudo:
                try:
                    consumido_ml = int(crudo)
                except ValueError:
                    raise ValueError("El consumo (ml) debe ser un número entero.")
                if not 0 <= consumido_ml <= partida['volumen_ml']:
                    raise ValueError(
                        f"El consumo debe estar entre 0 y {partida['volumen_ml']} ml "
                        "(lo que tenía la bolsa).")

        database.cerrar_partida_lactancia(id, motivo, fecha_cierre, notas, consumido_ml)
        if _es_ajax():
            return jsonify({'ok': True, **_lac_payload()})
        return redirect(url_for('lactancia'))
    except ValueError as e:
        if _es_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 400
        return redirect(url_for('lactancia'))
    except Exception as e:
        if _es_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 500
        return redirect(url_for('lactancia'))


@app.route('/api/lactancia/<int:id>/jardin', methods=['POST'])
def api_lactancia_jardin(id):
    """Marca o desmarca una partida como que está en el jardín.

    Vale en las dos ubicaciones: el back up congelado que queda en el freezer de
    allá, y la bolsita que se bajó acá y se fue con León. No cierra nada ni la
    mueve de lista: sigue contando como stock. Lo único que cambia es que no la
    tenemos en casa. Es reversible con el mismo botón (volvió a casa), así que
    no pide fecha ni confirmación."""
    try:
        partida = database.obtener_partida_lactancia(id)
        if partida is None:
            raise ValueError(f"No existe la partida {id}.")
        if partida['motivo_cierre']:
            raise ValueError("La partida ya está cerrada.")

        en_jardin = (request.form.get('en_jardin') or '').strip() == '1'
        database.marcar_jardin_lactancia(id, en_jardin)
        if _es_ajax():
            return jsonify({'ok': True, **_lac_payload()})
        return redirect(url_for('lactancia'))
    except ValueError as e:
        if _es_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 400
        return redirect(url_for('lactancia'))
    except Exception as e:
        if _es_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 500
        return redirect(url_for('lactancia'))


@app.route('/api/lactancia/freezar', methods=['POST'])
def api_lactancia_freezar():
    """Freezar en bloque: combina las partidas de heladera tildadas en UNA
    partida nueva de freezer (volumen = suma; fecha/hora de extracción = la
    más vieja, que es la que define el vencimiento — criterio conservador).
    Acción SIEMPRE manual (botón), nunca automática."""
    from datetime import date
    try:
        params = _lac_params()
        ahora = datetime.now()
        crudo = (request.form.get('ids') or '').strip()
        try:
            ids = [int(x) for x in crudo.split(',') if x.strip()]
        except ValueError:
            raise ValueError(f"Ids inválidos: {crudo}")
        if not ids:
            raise ValueError("Tildá al menos una partida de heladera para freezar.")

        # Una partida VENCIDA igual se puede freezar, pero solo si la usuaria
        # confirma que en la realidad se pasó al freezer antes de vencerse
        # (caso típico: se freezó a término y se cargó en la app más tarde).
        # Sin esa confirmación explícita, se rechaza como antes.
        confirmar_vencidas = request.form.get('confirmar_vencidas') == '1'
        partidas = []
        vencidas = 0
        for pid in ids:
            row = database.obtener_partida_lactancia(pid)
            if row is None:
                raise ValueError(f"No existe la partida {pid}.")
            p = dict(row)  # los helpers _lac_* esperan dict (no sqlite3.Row)
            if p['ubicacion'] != 'heladera':
                raise ValueError("Solo se freezan partidas de heladera.")
            if p['motivo_cierre']:
                raise ValueError("Una de las partidas tildadas ya está cerrada.")
            if not _lac_freezable(p, params, ahora):
                vencidas += 1   # acá solo puede ser por vencida (lo demás ya se validó)
            partidas.append(p)

        if vencidas and not confirmar_vencidas:
            raise ValueError(
                "Hay partidas vencidas entre las tildadas: confirmá que se pasaron "
                "al freezer antes de vencerse para poder freezarlas."
            )

        # Para juntar DOS o más extracciones en una misma bolsita las dos tienen
        # que estar a la misma temperatura, así que cada una necesita un mínimo
        # de horas en la heladera. Con una sola partida no aplica (no se mezcla
        # nada) y con el parámetro en 0 la usuaria pidió que no lo verifiquemos.
        if len(partidas) >= 2 and params['combinar_min_horas'] > 0:
            minimo = params['combinar_min_horas']
            for p in partidas:
                horas = _lac_horas_en_heladera(p, ahora)
                if horas < minimo:
                    falta = minimo - horas
                    raise ValueError(
                        f"La bolsita de {p['volumen_ml']} ml lleva "
                        f"{_horas_texto(horas)} en la heladera y para juntarla con "
                        f"otra necesita {minimo} h. Faltan {_horas_texto(falta)}.")

        volumen_ml = sum(p['volumen_ml'] for p in partidas)
        if volumen_ml > 2000:
            raise ValueError("El volumen combinado supera los 2000 ml; freezá en tandas.")
        _lac_validar_capacidad(volumen_ml, params)

        # La más vieja: fecha asc, luego hora asc (hora NULL primero = conservador)
        mas_vieja = min(partidas,
                        key=lambda p: (p['fecha_extraccion'], p['hora_extraccion'] or ''))
        database.combinar_partidas_lactancia(
            ids, mas_vieja['fecha_extraccion'], mas_vieja['hora_extraccion'],
            volumen_ml, date.today().isoformat())
        if _es_ajax():
            return jsonify({'ok': True, **_lac_payload()})
        return redirect(url_for('lactancia'))
    except ValueError as e:
        if _es_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 400
        return redirect(url_for('lactancia'))
    except Exception as e:
        if _es_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 500
        return redirect(url_for('lactancia'))


@app.route('/api/lactancia/<int:id>/bajar', methods=['POST'])
def api_lactancia_bajar(id):
    """Baja una bolsa del freezer a la heladera para descongelar: crea una
    partida de heladera tipo 'descongelada' (vence a las N horas de bajarla,
    no desde la extracción) y cierra la de freezer como trasladada. Como todo
    aviso del módulo, el vencimiento NO bloquea: una bolsa que 'vence pronto' o
    ya venció igual se puede bajar — la usuaria decide."""
    from datetime import date
    try:
        database.bajar_partida_lactancia(id, date.today().isoformat())
        if _es_ajax():
            return jsonify({'ok': True, **_lac_payload()})
        return redirect(url_for('lactancia'))
    except ValueError as e:
        if _es_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 400
        return redirect(url_for('lactancia'))
    except Exception as e:
        if _es_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 500
        return redirect(url_for('lactancia'))


@app.route('/api/lactancia/recordatorio', methods=['POST'])
def api_lactancia_recordatorio():
    """Guarda la config del recordatorio nocturno de bajar bolsitas: activo
    (modo jardín) + hora (HH:MM). Devuelve el payload fresco para re-renderizar
    y refrescar la campana."""
    try:
        activo = request.form.get('activo') in ('1', 'true', 'on', 'True')
        hora = (request.form.get('hora') or '').strip()
        try:
            datetime.strptime(hora, '%H:%M')
        except ValueError:
            raise ValueError("La hora del recordatorio debe ser HH:MM (ej. 21:00).")
        cambios = {
            'lactancia_recordatorio_activo': activo,
            'lactancia_recordatorio_hora':   hora,
        }
        dias_raw = request.form.get('dias')
        if dias_raw is not None:
            try:
                dias = sorted({int(d) for d in dias_raw.split(',') if d.strip() != ''})
            except ValueError:
                raise ValueError("Los días del recordatorio no son válidos.")
            if any(d < 0 or d > 6 for d in dias):
                raise ValueError("Los días del recordatorio no son válidos.")
            cambios['lactancia_recordatorio_dias'] = ','.join(str(d) for d in dias)
        config.guardar_config(cambios, CONFIG_FILE)
        if _es_ajax():
            return jsonify({'ok': True, **_lac_payload()})
        return redirect(url_for('lactancia'))
    except ValueError as e:
        if _es_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 400
        return redirect(url_for('lactancia'))
    except Exception as e:
        if _es_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 500
        return redirect(url_for('lactancia'))


@app.route('/api/lactancia/bebe', methods=['POST'])
def api_lactancia_bebe():
    """Guarda el perfil del bebé: nombre + fecha de nacimiento (YYYY-MM-DD,
    opcional, no futura). Devuelve el payload fresco para re-renderizar."""
    try:
        nombre = (request.form.get('nombre') or '').strip()[:40]
        fnac = (request.form.get('fecha_nacimiento') or '').strip()
        if fnac:
            try:
                nac = datetime.strptime(fnac, '%Y-%m-%d').date()
            except ValueError:
                raise ValueError("La fecha de nacimiento debe ser una fecha válida (día/mes/año).")
            if nac > datetime.now().date():
                raise ValueError("La fecha de nacimiento no puede ser futura.")
        config.guardar_config({
            'bebe_nombre': nombre,           # vacío → la UI usa "el bebé"
            'bebe_fecha_nacimiento': fnac,
        }, CONFIG_FILE)
        if _es_ajax():
            return jsonify({'ok': True, **_lac_payload()})
        return redirect(url_for('lactancia'))
    except ValueError as e:
        if _es_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 400
        return redirect(url_for('lactancia'))
    except Exception as e:
        if _es_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 500
        return redirect(url_for('lactancia'))


# ── Descarga: la tabla día a día, para abrir en Excel ────────────────────────
# Un renglón por cada día de vida de León (aunque ese día no haya pasado nada),
# así se puede mirar la evolución completa y hacer gráficos aparte.
# Detalles que hacen que Excel la abra bien de una: empieza con la marca
# invisible (BOM) — sin eso rompe los acentos — y el separador es ';', que es
# lo que espera el Excel en castellano. Las fechas en día/mes/año.
def _csv_campo(valor, sep):
    """Un valor listo para el CSV: se entrecomilla solo si hace falta."""
    texto = '' if valor is None else str(valor)
    if any(c in texto for c in (sep, '"', '\n', '\r')):
        return '"' + texto.replace('"', '""') + '"'
    return texto


@app.route('/descargar/dia-a-dia.csv')
def descargar_dia_a_dia():
    tabla = _lac_dia_a_dia()
    sep = ';'

    def dmy(iso):
        d = datetime.strptime(iso, '%Y-%m-%d').date()
        return f"{d.day:02d}/{d.month:02d}/{d.year}"

    encabezados = ['Fecha', 'Día de vida', 'Mes de vida',
                   'ml extraídos', 'ml tomados', 'ml descartados']
    lineas = [sep.join(_csv_campo(h, sep) for h in encabezados)]
    for f in tabla['filas']:
        lineas.append(sep.join(_csv_campo(v, sep) for v in (
            dmy(f['fecha']), f['dia_vida'], f['mes_vida'],
            f['extraido_ml'], f['tomado_ml'], f['descartado_ml'],
        )))
    t = tabla['totales']
    lineas.append(sep.join(_csv_campo(v, sep) for v in (
        'Totales', '', '',
        t['extraido_ml'], t['tomado_ml'], t['descartado_ml'],
    )))

    csv = '\ufeff' + '\r\n'.join(lineas) + '\r\n'
    nombre = f"lactancia-dia-a-dia-{datetime.now().date().isoformat()}.csv"
    return Response(csv, mimetype='text/csv', headers={
        'Content-Disposition': f'attachment; filename="{nombre}"',
        'Cache-Control': 'no-store',
    })


@app.route('/api/lactancia/config', methods=['POST'])
def api_lactancia_config():
    """Guarda el panel "Ajustes" del módulo: tiempos de conservación, ventanas
    de aviso, mínimo para combinar, capacidad de bolsitas y confirmaciones.

    Solo se tocan los campos que vengan en el formulario, así que cada grupo de
    la pantalla puede guardarse por su cuenta sin pisar el resto."""
    try:
        campos = {}

        for corto, clave in LAC_PARAMS_NUM:
            if corto not in request.form:
                continue
            crudo = (request.form.get(corto) or '').strip()
            try:
                valor = int(crudo)
            except ValueError:
                raise ValueError(f"«{corto.replace('_', ' ')}» tiene que ser un número entero.")
            minimo, maximo = config.LIMITES_LACTANCIA[corto]
            if not minimo <= valor <= maximo:
                raise ValueError(
                    f"«{corto.replace('_', ' ')}» tiene que estar entre {minimo} y {maximo}.")
            campos[clave] = valor

        for corto, clave in LAC_PARAMS_BOOL:
            if corto in request.form:
                campos[clave] = request.form.get(corto) in ('1', 'true', 'on', 'True')

        if not campos:
            raise ValueError("No llegó ninguna configuración para guardar.")

        # Coherencia: avisar ANTES de que venza, no después. Se valida sobre la
        # mezcla de lo guardado y lo que llega, porque el formulario puede mandar
        # un solo grupo (ej. cambiar el aviso sin tocar el vencimiento).
        nuevos = {**_lac_params(), **{c: campos[k] for c, k in LAC_PARAMS_NUM if k in campos}}
        if nuevos['aviso_heladera_horas'] > nuevos['heladera_horas']:
            raise ValueError("El aviso de la heladera no puede ser mayor que el "
                             "tiempo de vencimiento en la heladera.")
        if nuevos['aviso_descongelada_horas'] > nuevos['descongelada_horas']:
            raise ValueError("El aviso de la leche descongelada no puede ser mayor "
                             "que su tiempo de vencimiento.")
        if nuevos['aviso_freezer_dias'] > nuevos['freezer_meses'] * 30:
            raise ValueError("El aviso del freezer no puede ser mayor que el tiempo "
                             "de vencimiento en el freezer.")

        config.guardar_config(campos, CONFIG_FILE)
        if _es_ajax():
            return jsonify({'ok': True, **_lac_payload()})
        return redirect(url_for('lactancia'))
    except ValueError as e:
        if _es_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 400
        return redirect(url_for('lactancia'))
    except Exception as e:
        if _es_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 500
        return redirect(url_for('lactancia'))


@app.route('/api/lactancia/<int:id>/reabrir', methods=['POST'])
def api_lactancia_reabrir(id):
    try:
        partida = database.obtener_partida_lactancia(id)
        if partida is None:
            raise ValueError(f"No existe la partida {id}.")
        if not partida['motivo_cierre']:
            raise ValueError("La partida no está cerrada.")
        database.reabrir_partida_lactancia(id)
        if _es_ajax():
            return jsonify({'ok': True, **_lac_payload()})
        return redirect(url_for('lactancia'))
    except ValueError as e:
        if _es_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 400
        return redirect(url_for('lactancia'))
    except Exception as e:
        if _es_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 500
        return redirect(url_for('lactancia'))


@app.route('/api/lactancia/<int:id>/editar', methods=['POST'])
def api_lactancia_editar(id):
    try:
        partida = database.obtener_partida_lactancia(id)
        if partida is None:
            raise ValueError(f"No existe la partida {id}.")

        volumen_ml = _lac_parsear_volumen(request.form.get('volumen_ml'))
        notas = (request.form.get('notas') or '').strip()[:200]
        # Fecha/hora de extracción editables en ambas ubicaciones — corregirlas
        # recalcula el vencimiento (la extracción es su base, issue #48).
        # `cargada` sigue inmutable (auditoría).
        fecha, hora = _lac_parsear_extraccion(request.form)

        database.editar_partida_lactancia(id, fecha, hora, volumen_ml, notas)
        if _es_ajax():
            return jsonify({'ok': True, **_lac_payload()})
        return redirect(url_for('lactancia'))
    except ValueError as e:
        if _es_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 400
        return redirect(url_for('lactancia'))
    except Exception as e:
        if _es_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 500
        return redirect(url_for('lactancia'))


@app.route('/api/lactancia/<int:id>/eliminar', methods=['POST'])
def api_lactancia_eliminar(id):
    try:
        if database.obtener_partida_lactancia(id) is None:
            raise ValueError(f"No existe la partida {id}.")
        database.eliminar_partida_lactancia(id)
        if _es_ajax():
            return jsonify({'ok': True, **_lac_payload()})
        return redirect(url_for('lactancia'))
    except ValueError as e:
        if _es_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 400
        return redirect(url_for('lactancia'))
    except Exception as e:
        if _es_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 500
        return redirect(url_for('lactancia'))


# =============================================================================
# MÓDULO RUTINA — helpers (rutina diaria de la familia)
# =============================================================================
#
# La FAMILIA vive en la base (tabla rutina_miembros): el usuario la carga desde
# el menú de /rutina. Para los miembros marcados como bebé, la rutina se GENERA
# en el front a partir de las ventanas de sueño según la edad
# (static/rutina-sueno.js); para el resto sale de sus actividades.
# Acá solo se persisten los AJUSTES de horario por (fecha, etapa, item_id) para
# que ambos teléfonos vean lo mismo. La cascada de horarios se calcula en el
# front. La fecha-clave la define SIEMPRE el cliente (su fecha local): el server
# solo filtra por rango y hace upsert/delete — así no hay ambigüedad de
# timezone entre server y teléfonos.

# La columna `etapa` sobrevive al rework: las tres etapas viejas quedan
# aceptadas solo para no romper filas históricas de rutina_ajustes/rutina_dur/
# rutina_ocultos (nunca se dropea nada, ver docs/CONTEXT_DB.md). Todo lo que
# escribe el front nuevo usa 'plan'.
_RUT_ETAPA = 'plan'
_RUT_ETAPAS = ('plan', 'actual', 'tres', 'guarderia')
_RUT_ITEM_RE = _re.compile(r'^[a-z0-9-]{1,40}$')

_RUT_ROLES = ('mama', 'papa', 'hijo', 'otro')

# Tokens de color por miembro (nombre de la var CSS sin el prefijo --color-).
# Los tres primeros son los que ya usaba la app; los rut-p* se definen en el
# bloque scoped de Rutina en static/style.css.
_RUT_COLORES = ('persona-leon', 'persona-mari', 'persona-elias',
                'rut-p4', 'rut-p5', 'rut-p6', 'rut-p7', 'rut-p8',
                'rut-p9', 'rut-p10', 'rut-p11', 'rut-p12',
                'rut-p13', 'rut-p14', 'rut-p15', 'rut-p16')
# ⚠ Esta lista vive TRES veces y las tres tienen que coincidir: acá (valida lo
# que entra), COLOR_CICLO en static/rutina.js (arma los círculos para elegir) y
# las vars --color-rut-p* en static/style.css (los pinta). Si agregás un color
# y te olvidás de alguna, el síntoma cambia según cuál: el backend lo rechaza
# con "Color inválido", el círculo no aparece, o aparece transparente.

# Frecuencia de una actividad, tal como la guarda la base: 7 chars '0'/'1' con
# LUNES primero (la grilla de la UI arranca en lunes, no en domingo) y 12 chars
# con enero primero. Quién los interpreta es actividadAplica() en rutina.js.
_RUT_DIAS_RE = _re.compile(r'^[01]{7}$')
_RUT_MESES_RE = _re.compile(r'^[01]{12}$')


def _rut_semana_servidor():
    """Domingo..sábado (ISO) de la semana que contiene a hoy. Solo fallback
    para cuando el cliente no manda rango (p.ej. GET /rutina inicial)."""
    from datetime import date
    hoy = date.today()
    desde = hoy - timedelta(days=(hoy.weekday() + 1) % 7)  # weekday(): lunes=0
    return desde.isoformat(), (desde + timedelta(days=6)).isoformat()


def _rut_parsear_fecha(valor, campo):
    """Valida que `valor` sea 'YYYY-MM-DD' real (rechaza 2026-02-31)."""
    valor = (valor or '').strip()
    try:
        datetime.strptime(valor, '%Y-%m-%d')
    except ValueError:
        raise ValueError(f"Fecha inválida en '{campo}': {valor}")
    return valor


def _rut_parsear_rango(fuente):
    """Lee desde/hasta (form o query). Default: semana del servidor.
    Tope de 31 días como defensa contra rangos absurdos."""
    desde = fuente.get('desde')
    hasta = fuente.get('hasta')
    if not desde or not hasta:
        return _rut_semana_servidor()
    desde = _rut_parsear_fecha(desde, 'desde')
    hasta = _rut_parsear_fecha(hasta, 'hasta')
    if hasta < desde:
        raise ValueError("Rango inválido: 'hasta' es anterior a 'desde'.")
    dias = (datetime.strptime(hasta, '%Y-%m-%d') - datetime.strptime(desde, '%Y-%m-%d')).days
    if dias > 31:
        raise ValueError("Rango demasiado largo (máximo 31 días).")
    return desde, hasta


def _rut_edad(fecha_nacimiento, hoy=None):
    """Edad de un miembro + datos de cumpleaños para la tarjeta de saludo.

    Reusa _edad_desde (el mismo cálculo que el perfil del bebé de Lactancia) y
    le suma lo propio de Rutina: si hoy cumple y cuántos cumple. El "cumple
    hoy" del 29/2 se resuelve el 28/2 en los años no bisiestos, así no se saltea.
    """
    if hoy is None:
        hoy = date.today()
    if isinstance(hoy, datetime):
        hoy = hoy.date()

    edad = _edad_desde(fecha_nacimiento, hoy)
    edad['cumple_hoy'] = False
    edad['cumple_anios'] = None
    if edad['dias'] is None:
        return edad

    nac = datetime.strptime(edad['fecha_nacimiento'], '%Y-%m-%d').date()
    dia_cumple = nac.day
    if nac.month == 2 and nac.day == 29:
        try:
            date(hoy.year, 2, 29)
        except ValueError:
            dia_cumple = 28
    if hoy.month == nac.month and hoy.day == dia_cumple:
        edad['cumple_hoy'] = True
        edad['cumple_anios'] = hoy.year - nac.year
    return edad


def _rut_miembros(hoy=None):
    """La familia, con la edad y el cumpleaños ya derivados para la UI."""
    salida = []
    for fila in database.obtener_miembros_rutina():
        m = dict(fila)
        m['es_bebe'] = bool(m['es_bebe'])
        m['activo'] = bool(m['activo'])
        m.update(_rut_edad(m['fecha_nacimiento'], hoy))
        salida.append(m)
    return salida


def _rut_hora_a_min(valor, default_min):
    """'HH:MM' → minutos desde 00:00. Si viene basura, cae al default."""
    try:
        h, m = str(valor or '').strip().split(':')
        minutos = int(h) * 60 + int(m)
    except (ValueError, AttributeError):
        return default_min
    return minutos if 0 <= minutos <= 1439 else default_min


def _rut_config(cfg=None):
    """Preferencias de la hoja: inicio de la noche y del día (las usan el motor
    de ventanas de sueño y el fondo día/noche) + interruptor de cumpleaños."""
    if cfg is None:
        cfg = config.cargar_config(CONFIG_FILE)
    hora_noche = str(cfg.get('rutina_hora_noche',
                             config.DEFAULTS['rutina_hora_noche']) or '').strip()
    hora_amanecer = str(cfg.get('rutina_hora_amanecer',
                                config.DEFAULTS['rutina_hora_amanecer']) or '').strip()
    return {
        'hora_noche': hora_noche or config.DEFAULTS['rutina_hora_noche'],
        'hora_amanecer': hora_amanecer or config.DEFAULTS['rutina_hora_amanecer'],
        'noche_min': _rut_hora_a_min(hora_noche, 1200),
        'amanecer_min': _rut_hora_a_min(hora_amanecer, 390),
        'cumple_activo': bool(cfg.get('rutina_cumple_activo',
                                      config.DEFAULTS['rutina_cumple_activo'])),
    }


# Marcador del barrido de tareas vencidas: corre una sola vez por día por
# proceso (NSSM levanta uno solo). Va en memoria y no en config.json porque
# perderlo no cuesta nada: cerrar_pendientes_vencidas() es idempotente.
_RUT_BARRIDO = {'fecha': None}


def _rut_barrer_pendientes(hoy):
    """Cierra las tareas que ya vencieron (ver cerrar_pendientes_vencidas()).

    ⚠ Es una ESCRITURA en un camino de lectura: lo llama _rut_payload(), que
    también atiende GETs. Por eso es idempotente, está acotado por lookback y
    va envuelto en try/except que nunca propaga: si el barrido falla, la rutina
    se tiene que ver igual."""
    if _RUT_BARRIDO['fecha'] == hoy:
        return
    _RUT_BARRIDO['fecha'] = hoy
    try:
        n = database.cerrar_pendientes_vencidas(hoy)
        if n:
            log(f"OK: {n} tarea(s) de rutina cerrada(s) sola(s) por vencimiento.")
    except Exception as e:
        log(f"AVISO: el barrido de tareas de rutina falló: {e}")


def _rut_payload(desde, hasta):
    """Ajustes del rango como dict anidado: fecha → etapa → item_id → minutos.
    Incluye también la familia (con edades), las preferencias de la hoja, las
    tareas añadidas, los ítems quitados (modo edición) y las actividades del
    Calendario cuya próxima fecha es HOY (para la tarjeta "Hoy por calendario",
    que ofrece añadirlas a la rutina).

    ⚠ Dos claves hablan de cosas distintas que la UI llama igual:
      - `tareas`     → rutina_tareas: las sueltas CON HORARIO de la línea de
                       tiempo (botón "✎ Editar").
      - `pendientes` → rutina_pendientes: la LISTA DE TAREAS que se tilda, la
                       que el usuario ve como "Tareas". No lleva hora.

    ⚠ `pendientes_hechas` arranca un día ANTES de `desde`: una tarea que no se
    hizo ayer se arrastra a hoy, así que para saber si hay que mostrarla hace
    falta el estado de ayer. Sin eso el arrastre miente en el Inicio, que pide
    el payload con un rango de UN día (desde == hasta == hoy)."""
    from datetime import date, timedelta
    hoy = date.today().isoformat()
    _rut_barrer_pendientes(hoy)
    ayer_del_rango = (date.fromisoformat(desde) - timedelta(days=1)).isoformat()
    ajustes = {}
    for fila in database.obtener_ajustes_rutina(desde, hasta):
        ajustes.setdefault(fila['fecha'], {}) \
               .setdefault(fila['etapa'], {})[fila['item_id']] = fila['inicio_min']
    duraciones = {}
    for fila in database.obtener_duraciones_rutina(desde, hasta):
        duraciones.setdefault(fila['fecha'], {}) \
                  .setdefault(fila['etapa'], {})[fila['item_id']] = fila['dur_min']
    calendario = []
    for a in database.obtener_actividades(incluir_terminadas=False):
        act = _act_enriquecer(a)
        if act['proxima_fecha'] == hoy:
            calendario.append({'id': act['id'], 'nombre': act['nombre'],
                               'responsable': act['responsable']})
    return {'ajustes': ajustes, 'duraciones': duraciones, 'hoy': hoy,
            'desde': desde, 'hasta': hasta,
            'miembros': _rut_miembros(),
            'actividades': database.obtener_actividades_rutina(),
            'config': _rut_config(),
            'tareas': [dict(f) for f in database.obtener_tareas_rutina(desde, hasta)],
            'pendientes': database.obtener_pendientes_rutina(),
            'pendientes_hechas': [
                dict(f) for f in
                database.obtener_pendientes_hechas(ayer_del_rango, hasta)
            ],
            'ocultos': [dict(f) for f in database.obtener_ocultos_rutina(desde, hasta)],
            'calendario': calendario}


def _rut_parsear_fecha_opcional(valor, campo):
    """'' = permanente (todos los días); si no, fecha YYYY-MM-DD válida."""
    valor = (valor or '').strip()
    if valor == '':
        return ''
    return _rut_parsear_fecha(valor, campo)


def _rut_miembro_id(valor, campo='miembro_id'):
    """Valida que `valor` sea el id de un miembro activo de la familia.
    Reemplaza a la vieja tupla fija ('leon', 'mama', 'papa')."""
    try:
        miembro_id = int(str(valor or '').strip())
    except ValueError:
        raise ValueError(f"{campo} debe ser el id de un miembro.")
    ids = {fila['id'] for fila in database.obtener_miembros_rutina()}
    if miembro_id not in ids:
        raise ValueError(f"No existe un miembro activo con id {miembro_id}.")
    return miembro_id


def _rut_ids_lista(valor, campo, excluir=None, tope=8):
    """'3,7' → [3, 7]: lista de ids de miembros activos, sin repetidos y sin
    `excluir` (el dueño de la actividad, o el propio bebé). Vacío → []. Una
    sola query para todos, a diferencia de _rut_miembro_id(), que valida uno.
    Lo usan los participantes de una actividad compartida y la lista de quién
    acompaña a un bebé en las tomas."""
    crudo = str(valor or '').strip()
    if not crudo:
        return []
    ids = {fila['id'] for fila in database.obtener_miembros_rutina()}
    salida = []
    for parte in crudo.split(','):
        parte = parte.strip()
        if not parte:
            continue
        try:
            miembro_id = int(parte)
        except ValueError:
            raise ValueError(f"{campo} debe ser una lista de ids de miembros.")
        if miembro_id not in ids:
            raise ValueError(f"No existe un miembro activo con id {miembro_id}.")
        if excluir is not None and miembro_id == int(excluir):
            continue
        if miembro_id not in salida:
            salida.append(miembro_id)
    if len(salida) > tope:
        raise ValueError(f"Demasiados en {campo} (máximo {tope}).")
    return salida


def _rut_leer_form_tarea(form):
    """Valida el form de /api/rutina/tarea/crear. Lanza ValueError si falla."""
    etapa = (form.get('etapa') or '').strip()
    if etapa not in _RUT_ETAPAS:
        raise ValueError(f"Etapa inválida: {etapa}")
    # `usuario` pasó de ser un string fijo a ser el id del miembro. La columna
    # sigue siendo TEXT, así que se guarda el id como string.
    usuario = str(_rut_miembro_id(form.get('usuario'), 'usuario'))
    titulo = (form.get('titulo') or '').strip()
    if not 1 <= len(titulo) <= 60:
        raise ValueError("El título debe tener entre 1 y 60 caracteres.")
    emoji = (form.get('emoji') or '').strip()[:8]   # emoji compuestos ocupan varios chars
    try:
        inicio_min = int(form.get('inicio_min', ''))
    except ValueError:
        raise ValueError("inicio_min debe ser un entero (minutos desde 00:00).")
    if not 0 <= inicio_min <= 1439:
        raise ValueError(f"inicio_min fuera de rango (0..1439): {inicio_min}")
    try:
        dur = int(form.get('dur', ''))
    except ValueError:
        raise ValueError("dur debe ser un entero (minutos).")
    if not 5 <= dur <= 720:
        raise ValueError(f"Duración fuera de rango (5..720): {dur}")
    fecha = _rut_parsear_fecha_opcional(form.get('fecha'), 'fecha')
    return etapa, usuario, titulo, emoji, inicio_min, dur, fecha


def _rut_leer_form_ajuste(form):
    """Valida el form de /api/rutina/ajustar. Lanza ValueError si algo falla."""
    fecha = _rut_parsear_fecha(form.get('fecha'), 'fecha')
    etapa = (form.get('etapa') or '').strip()
    if etapa not in _RUT_ETAPAS:
        raise ValueError(f"Etapa inválida: {etapa}")
    item_id = (form.get('item_id') or '').strip()
    if not _RUT_ITEM_RE.match(item_id):
        raise ValueError(f"item_id inválido: {item_id}")
    # Ya no hay ítems "derivados no editables": con la familia en la base, cada
    # ítem tiene id propio ('b<miembro>-siesta1' generado, 'a<actividad>'
    # cargado) y todos se ajustan igual. Una actividad compartida es UN solo
    # ítem: moverla desde cualquiera de las dos rutinas la mueve en ambas, que
    # es lo que se espera de "la teta involucra al bebé y a mamá".
    try:
        inicio_min = int(form.get('inicio_min', ''))
    except ValueError:
        raise ValueError("inicio_min debe ser un entero (minutos desde 00:00).")
    if not 0 <= inicio_min <= 2879:
        raise ValueError(f"inicio_min fuera de rango (0..2879): {inicio_min}")
    return fecha, etapa, item_id, inicio_min


def _rut_leer_form_miembro(form):
    """Valida el form de alta/edición de un miembro de la familia."""
    nombre = (form.get('nombre') or '').strip()
    if not 1 <= len(nombre) <= 40:
        raise ValueError("El nombre debe tener entre 1 y 40 caracteres.")

    rol = (form.get('rol') or '').strip()
    if rol not in _RUT_ROLES:
        raise ValueError(f"Rol inválido: {rol}")

    es_bebe = 1 if (form.get('es_bebe') or '').strip() in ('1', 'true', 'on') else 0
    if es_bebe and rol != 'hijo':
        raise ValueError("Solo un hijo puede marcarse como bebé.")

    fecha_nacimiento = _rut_parsear_fecha_opcional(
        form.get('fecha_nacimiento'), 'fecha_nacimiento')
    if fecha_nacimiento:
        nac = datetime.strptime(fecha_nacimiento, '%Y-%m-%d').date()
        if nac > date.today():
            raise ValueError("La fecha de nacimiento no puede ser futura.")
    elif es_bebe:
        # Sin fecha no hay edad, y sin edad no hay ventana de sueño: la rutina
        # del bebé no se podría generar.
        raise ValueError("Para un bebé hace falta la fecha de nacimiento.")

    dibujo = (form.get('dibujo') or '').strip()[:30]

    color_token = (form.get('color_token') or '').strip()
    if color_token and color_token not in _RUT_COLORES:
        raise ValueError(f"Color inválido: {color_token}")

    try:
        ancla_min = int(form.get('ancla_min', '390') or 390)
    except ValueError:
        raise ValueError("ancla_min debe ser un entero (minutos desde 00:00).")
    if not 0 <= ancla_min <= 1439:
        raise ValueError(f"ancla_min fuera de rango (0..1439): {ancla_min}")

    # Quién lo acompaña en las tomas. Solo tiene sentido en un bebé: si se
    # destilda "es bebé" se fuerza '' en vez de dejar el dato colgado, que
    # volvería a aplicarse solo si algún día se vuelve a tildar.
    propio = str(form.get('id') or '').strip()
    acompanan = ''
    if es_bebe:
        ids = _rut_ids_lista(form.get('acompanan'), 'acompanan',
                             excluir=propio if propio.isdigit() else None, tope=3)
        acompanan = ','.join(str(i) for i in ids)

    return (nombre, rol, es_bebe, fecha_nacimiento, dibujo, color_token,
            ancla_min, acompanan)


def _rut_bits(valor, regex, campo, defecto):
    """Valida un patrón de frecuencia ('1111100' / '111111111111').
    Rechaza el todo-ceros: una actividad sin ningún día (o sin ningún mes) no
    aparecería NUNCA y no habría forma de darse cuenta mirando la pantalla."""
    bits = (valor or '').strip() or defecto
    if not regex.match(bits):
        raise ValueError(f"{campo} inválido: {bits}")
    if '1' not in bits:
        raise ValueError(f"Elegí al menos un {campo}.")
    return bits


def _rut_leer_form_actividad(form):
    """Valida el form de alta/edición de una actividad con frecuencia."""
    miembro_id = _rut_miembro_id(form.get('miembro_id'))

    titulo = (form.get('titulo') or '').strip()
    if not 1 <= len(titulo) <= 60:
        raise ValueError("El título debe tener entre 1 y 60 caracteres.")

    # La librería de dibujos vive en el front; acá solo se guarda la clave (o
    # el emoji suelto). dibujoHtml() cae con gracia si no la reconoce.
    dibujo = (form.get('dibujo') or '').strip()[:30]

    try:
        inicio_min = int(form.get('inicio_min', ''))
    except ValueError:
        raise ValueError("inicio_min debe ser un entero (minutos desde 00:00).")
    if not 0 <= inicio_min <= 1439:
        raise ValueError(f"inicio_min fuera de rango (0..1439): {inicio_min}")

    try:
        dur_min = int(form.get('dur_min', ''))
    except ValueError:
        raise ValueError("dur_min debe ser un entero (minutos).")
    if not 5 <= dur_min <= 720:
        raise ValueError(f"Duración fuera de rango (5..720): {dur_min}")

    dias = _rut_bits(form.get('dias'), _RUT_DIAS_RE, 'día de la semana', '1111111')
    meses = _rut_bits(form.get('meses'), _RUT_MESES_RE, 'mes', '111111111111')

    desde, hasta, anual = _rut_leer_rango_anual(form)

    nota = (form.get('nota') or '').strip()[:200]

    # Con quién se comparte. El dueño se descarta si viniera en la lista: la
    # actividad ya sale en su línea de tiempo y se duplicaría.
    participantes = _rut_ids_lista(form.get('participantes'), 'participantes',
                                   excluir=miembro_id)

    return (miembro_id, titulo, dibujo, inicio_min, dur_min, dias, meses,
            desde, hasta, anual, nota, participantes)


def _rut_leer_rango_anual(form):
    """Rango de vigencia + repetición anual. Lo comparten las actividades y los
    recesos, con la MISMA regla en los dos lados.

    ⚠ Los campos se llaman `vig_desde` / `vig_hasta` y NO `desde` / `hasta`:
    esos dos ya están tomados por el rango de la SEMANA QUE SE ESTÁ MIRANDO, que
    postAccion() le agrega a todas las mutaciones del módulo y que
    _rut_parsear_rango() limita a 31 días. Con el nombre corto, una escuela del
    1/3 al 15/12 se rechazaba con "Rango demasiado largo"."""
    desde = _rut_parsear_fecha_opcional(form.get('vig_desde'), 'desde')
    hasta = _rut_parsear_fecha_opcional(form.get('vig_hasta'), 'hasta')
    anual = 1 if (form.get('anual') or '').strip() in ('1', 'true', 'on') else 0
    # ⚠ Si es anual NO se comparan: un rango anual puede cruzar el año nuevo
    # (una temporada de verano del 1/12 al 28/2 es válida y da hasta < desde).
    # dentroAnual() en rutina.js ya contempla ese caso.
    if not anual and desde and hasta and hasta < desde:
        raise ValueError("La fecha de fin no puede ser anterior a la de inicio.")
    return desde, hasta, anual


def _rut_leer_form_pausa(form):
    """Valida el form de alta de un receso (las vacaciones de la escuela)."""
    try:
        actividad_id = int(str(form.get('actividad_id') or '').strip())
    except ValueError:
        raise ValueError("actividad_id debe ser el id de una actividad.")
    if not database.actividad_rutina_existe(actividad_id):
        raise ValueError(f"No existe una actividad con id {actividad_id}.")

    desde, hasta, anual = _rut_leer_rango_anual(form)
    if not desde or not hasta:
        raise ValueError("Un receso necesita fecha de inicio y de fin.")

    motivo = (form.get('motivo') or '').strip()[:60]
    return actividad_id, desde, hasta, anual, motivo


# =============================================================================
# MÓDULO RUTINA — rutas
# =============================================================================
#
# GET  /rutina             → página completa (ajustes de la semana actual)
# GET  /api/rutina         → payload fresco; query desde/hasta (fechas del cliente)
# POST /api/rutina/ajustar → upsert de un ajuste (fecha, etapa, item_id, inicio_min)
# POST /api/rutina/reset   → borra los ajustes de fecha+etapa ("↺ Plan original")
# POST /api/rutina/soltar  → borra el ajuste de UN ítem ("Soltar" del popover)
#
# Mismo contrato que Lactancia: mutaciones responden AJAX con
# {'ok': True, **_rut_payload(desde, hasta)} (el cliente re-renderiza todo).
# Errores: {'ok': False, 'error': str(e)}, 400 (validación) / 500. No-AJAX:
# redirect. Los POST reciben también desde/hasta para responder el rango
# que el cliente tiene en pantalla.

@app.route('/rutina')
def rutina():
    desde, hasta = _rut_semana_servidor()
    return render_template('rutina.html', datos=_rut_payload(desde, hasta))


@app.route('/api/rutina')
def api_rutina():
    try:
        desde, hasta = _rut_parsear_rango(request.args)
        return jsonify({'ok': True, **_rut_payload(desde, hasta)})
    except ValueError as e:
        return jsonify({'ok': False, 'error': str(e)}), 400
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 500


@app.route('/api/rutina/ajustar', methods=['POST'])
def api_rutina_ajustar():
    try:
        fecha, etapa, item_id, inicio_min = _rut_leer_form_ajuste(request.form)
        database.guardar_ajuste_rutina(fecha, etapa, item_id, inicio_min)
        if _es_ajax():
            desde, hasta = _rut_parsear_rango(request.form)
            return jsonify({'ok': True, **_rut_payload(desde, hasta)})
        return redirect(url_for('rutina'))
    except ValueError as e:
        if _es_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 400
        return redirect(url_for('rutina'))
    except Exception as e:
        if _es_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 500
        return redirect(url_for('rutina'))


@app.route('/api/rutina/duracion', methods=['POST'])
def api_rutina_duracion():
    """Estirar/encoger un ítem en la línea de tiempo (drag estilo Teams).
    Misma validación que /ajustar (mismos ítems editables); dur 5..720."""
    try:
        fecha = _rut_parsear_fecha(request.form.get('fecha'), 'fecha')
        etapa = (request.form.get('etapa') or '').strip()
        if etapa not in _RUT_ETAPAS:
            raise ValueError(f"Etapa inválida: {etapa}")
        item_id = (request.form.get('item_id') or '').strip()
        if not _RUT_ITEM_RE.match(item_id):
            raise ValueError(f"item_id inválido: {item_id}")
        try:
            dur_min = int(request.form.get('dur_min', ''))
        except ValueError:
            raise ValueError("dur_min debe ser un entero (minutos).")
        if not 5 <= dur_min <= 720:
            raise ValueError(f"dur_min fuera de rango (5..720): {dur_min}")
        database.guardar_duracion_rutina(fecha, etapa, item_id, dur_min)
        if _es_ajax():
            desde, hasta = _rut_parsear_rango(request.form)
            return jsonify({'ok': True, **_rut_payload(desde, hasta)})
        return redirect(url_for('rutina'))
    except ValueError as e:
        if _es_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 400
        return redirect(url_for('rutina'))
    except Exception as e:
        if _es_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 500
        return redirect(url_for('rutina'))


@app.route('/api/rutina/reset', methods=['POST'])
def api_rutina_reset():
    try:
        fecha = _rut_parsear_fecha(request.form.get('fecha'), 'fecha')
        etapa = (request.form.get('etapa') or '').strip()
        if etapa not in _RUT_ETAPAS:
            raise ValueError(f"Etapa inválida: {etapa}")
        database.borrar_ajustes_rutina(fecha, etapa)
        if _es_ajax():
            desde, hasta = _rut_parsear_rango(request.form)
            return jsonify({'ok': True, **_rut_payload(desde, hasta)})
        return redirect(url_for('rutina'))
    except ValueError as e:
        if _es_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 400
        return redirect(url_for('rutina'))
    except Exception as e:
        if _es_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 500
        return redirect(url_for('rutina'))


@app.route('/api/rutina/soltar', methods=['POST'])
def api_rutina_soltar():
    """Borra el ajuste de UN ítem: lo "suelta" y vuelve a acomodarse solo.
    Es el complemento de /ajustar en la rutina generada de un bebé, donde la
    fila de rutina_ajustes es lo que convierte al bloque en un pin. Sin esto,
    la única forma de deshacer un bloque fijado era "↺ Plan original", que
    borra los ajustes de TODO el día."""
    try:
        fecha = _rut_parsear_fecha(request.form.get('fecha'), 'fecha')
        etapa = (request.form.get('etapa') or '').strip()
        if etapa not in _RUT_ETAPAS:
            raise ValueError(f"Etapa inválida: {etapa}")
        item_id = (request.form.get('item_id') or '').strip()
        if not _RUT_ITEM_RE.match(item_id):
            raise ValueError(f"item_id inválido: {item_id}")
        database.borrar_ajuste_rutina(fecha, etapa, item_id)
        if _es_ajax():
            desde, hasta = _rut_parsear_rango(request.form)
            return jsonify({'ok': True, **_rut_payload(desde, hasta)})
        return redirect(url_for('rutina'))
    except ValueError as e:
        if _es_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 400
        return redirect(url_for('rutina'))
    except Exception as e:
        if _es_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 500
        return redirect(url_for('rutina'))


# --- Modo edición: tareas añadidas y quitadas --------------------------------
# POST /api/rutina/tarea/crear  → alta (fecha '' = permanente, o YYYY-MM-DD)
# POST /api/rutina/tarea/borrar → baja definitiva de una tarea añadida
# POST /api/rutina/ocultar      → quita un ítem (base, derivado o añadido)
# POST /api/rutina/restaurar    → deshace TODOS los quitados de un ítem

@app.route('/api/rutina/tarea/crear', methods=['POST'])
def api_rutina_tarea_crear():
    try:
        etapa, usuario, titulo, emoji, inicio_min, dur, fecha = \
            _rut_leer_form_tarea(request.form)
        database.crear_tarea_rutina(etapa, usuario, titulo, emoji, inicio_min, dur, fecha)
        if _es_ajax():
            desde, hasta = _rut_parsear_rango(request.form)
            return jsonify({'ok': True, **_rut_payload(desde, hasta)})
        return redirect(url_for('rutina'))
    except ValueError as e:
        if _es_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 400
        return redirect(url_for('rutina'))
    except Exception as e:
        if _es_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 500
        return redirect(url_for('rutina'))


@app.route('/api/rutina/tarea/borrar', methods=['POST'])
def api_rutina_tarea_borrar():
    try:
        try:
            tarea_id = int(request.form.get('id', ''))
        except ValueError:
            raise ValueError("id de tarea inválido.")
        database.borrar_tarea_rutina(tarea_id)
        if _es_ajax():
            desde, hasta = _rut_parsear_rango(request.form)
            return jsonify({'ok': True, **_rut_payload(desde, hasta)})
        return redirect(url_for('rutina'))
    except ValueError as e:
        if _es_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 400
        return redirect(url_for('rutina'))
    except Exception as e:
        if _es_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 500
        return redirect(url_for('rutina'))


@app.route('/api/rutina/ocultar', methods=['POST'])
def api_rutina_ocultar():
    try:
        etapa = (request.form.get('etapa') or '').strip()
        if etapa not in _RUT_ETAPAS:
            raise ValueError(f"Etapa inválida: {etapa}")
        item_id = (request.form.get('item_id') or '').strip()
        # A diferencia de /ajustar, acá SÍ se aceptan ids derivados de adultos
        # ('mama-*'/'papa-*'): quitar una fila vinculada es válido.
        if not _RUT_ITEM_RE.match(item_id):
            raise ValueError(f"item_id inválido: {item_id}")
        fecha = _rut_parsear_fecha_opcional(request.form.get('fecha'), 'fecha')
        database.ocultar_item_rutina(etapa, item_id, fecha)
        if _es_ajax():
            desde, hasta = _rut_parsear_rango(request.form)
            return jsonify({'ok': True, **_rut_payload(desde, hasta)})
        return redirect(url_for('rutina'))
    except ValueError as e:
        if _es_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 400
        return redirect(url_for('rutina'))
    except Exception as e:
        if _es_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 500
        return redirect(url_for('rutina'))


@app.route('/api/rutina/restaurar', methods=['POST'])
def api_rutina_restaurar():
    try:
        etapa = (request.form.get('etapa') or '').strip()
        if etapa not in _RUT_ETAPAS:
            raise ValueError(f"Etapa inválida: {etapa}")
        item_id = (request.form.get('item_id') or '').strip()
        if not _RUT_ITEM_RE.match(item_id):
            raise ValueError(f"item_id inválido: {item_id}")
        database.restaurar_item_rutina(etapa, item_id)
        if _es_ajax():
            desde, hasta = _rut_parsear_rango(request.form)
            return jsonify({'ok': True, **_rut_payload(desde, hasta)})
        return redirect(url_for('rutina'))
    except ValueError as e:
        if _es_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 400
        return redirect(url_for('rutina'))
    except Exception as e:
        if _es_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 500
        return redirect(url_for('rutina'))


# --- Familia y preferencias de la hoja --------------------------------------
# POST /api/rutina/miembro/crear  → alta (nombre, rol, es_bebe, fecha_nacimiento,
#                                    acompanan = quién lo acompaña en las tomas…)
# POST /api/rutina/miembro/editar → edición completa (pide id)
# POST /api/rutina/miembro/nocturnas → cuántas tomas de madrugada (id, n;
#                                    n = -1 → las que sugiere la edad)
# POST /api/rutina/miembro/borrar → baja definitiva + limpieza de sus ítems
# POST /api/rutina/ajustes        → hora de inicio de noche / amanecer / cumples
# Mismo contrato AJAX que el resto del módulo.

@app.route('/api/rutina/miembro/crear', methods=['POST'])
def api_rutina_miembro_crear():
    try:
        datos = _rut_leer_form_miembro(request.form)
        database.crear_miembro_rutina(*datos)
        if _es_ajax():
            desde, hasta = _rut_parsear_rango(request.form)
            return jsonify({'ok': True, **_rut_payload(desde, hasta)})
        return redirect(url_for('rutina'))
    except ValueError as e:
        if _es_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 400
        return redirect(url_for('rutina'))
    except Exception as e:
        if _es_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 500
        return redirect(url_for('rutina'))


@app.route('/api/rutina/miembro/editar', methods=['POST'])
def api_rutina_miembro_editar():
    try:
        miembro_id = _rut_miembro_id(request.form.get('id'), 'id')
        nombre, rol, es_bebe, fnac, dibujo, color, ancla, acompanan = \
            _rut_leer_form_miembro(request.form)
        activo = 0 if (request.form.get('activo') or '1').strip() == '0' else 1
        database.editar_miembro_rutina(miembro_id, nombre, rol, es_bebe, fnac,
                                       dibujo, color, ancla, acompanan, activo)
        if _es_ajax():
            desde, hasta = _rut_parsear_rango(request.form)
            return jsonify({'ok': True, **_rut_payload(desde, hasta)})
        return redirect(url_for('rutina'))
    except ValueError as e:
        if _es_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 400
        return redirect(url_for('rutina'))
    except Exception as e:
        if _es_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 500
        return redirect(url_for('rutina'))


@app.route('/api/rutina/miembro/nocturnas', methods=['POST'])
def api_rutina_miembro_nocturnas():
    """Cuántas tomas de madrugada mostrarle a un bebé ("− 2 +" de la franja
    Madrugada). `n` = -1 → las que sugiere su edad; 0..6 → las que diga el
    usuario. El tope es sanidad, no medicina: seis despertares con toma ya es
    más de lo que la tabla espera del recién nacido (3-4)."""
    try:
        miembro_id = _rut_miembro_id(request.form.get('id'), 'id')
        try:
            n = int(str(request.form.get('n') or '').strip())
        except ValueError:
            raise ValueError('n debe ser un entero (-1 = automático).')
        if n < -1 or n > 6:
            raise ValueError(f'n fuera de rango (-1..6): {n}')
        database.fijar_nocturnas_rutina(miembro_id, n)
        if _es_ajax():
            desde, hasta = _rut_parsear_rango(request.form)
            return jsonify({'ok': True, **_rut_payload(desde, hasta)})
        return redirect(url_for('rutina'))
    except ValueError as e:
        if _es_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 400
        return redirect(url_for('rutina'))
    except Exception as e:
        if _es_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 500
        return redirect(url_for('rutina'))


@app.route('/api/rutina/miembro/borrar', methods=['POST'])
def api_rutina_miembro_borrar():
    """Baja definitiva. Se lleva puestas sus actividades y todos los ajustes
    de horario de sus ítems (ver borrar_miembro_rutina en database.py)."""
    try:
        miembro_id = _rut_miembro_id(request.form.get('id'), 'id')
        database.borrar_miembro_rutina(miembro_id)
        if _es_ajax():
            desde, hasta = _rut_parsear_rango(request.form)
            return jsonify({'ok': True, **_rut_payload(desde, hasta)})
        return redirect(url_for('rutina'))
    except ValueError as e:
        if _es_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 400
        return redirect(url_for('rutina'))
    except Exception as e:
        if _es_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 500
        return redirect(url_for('rutina'))


# --- Actividades con frecuencia ---------------------------------------------
# POST /api/rutina/actividad/crear  → alta (miembro, título, horario, días, meses,
#                                     participantes = con quién se comparte…)
# POST /api/rutina/actividad/editar → edición completa (pide id)
# POST /api/rutina/actividad/borrar → baja definitiva + limpieza de su ítem 'a<id>'
# POST /api/rutina/pausa/crear      → receso de una actividad (vacaciones)
# POST /api/rutina/pausa/borrar     → saca un receso suelto (pide id)
# Mismo contrato AJAX que el resto del módulo. Los recesos van por rutas aparte
# porque necesitan el id de la actividad, que no existe hasta guardarla.

@app.route('/api/rutina/actividad/crear', methods=['POST'])
def api_rutina_actividad_crear():
    try:
        # ⚠ El rango de la VISTA se valida ANTES de escribir. Las rutas viejas
        # del módulo lo hacen después, y eso significa que un rango inválido
        # devuelve 400 con el alta YA hecha: el usuario ve un error y la fila
        # igual quedó. Pasó de verdad mientras se armaba este editor.
        rango = _rut_parsear_rango(request.form)
        datos = _rut_leer_form_actividad(request.form)
        database.crear_actividad_rutina(*datos)
        if _es_ajax():
            return jsonify({'ok': True, **_rut_payload(*rango)})
        return redirect(url_for('rutina'))
    except ValueError as e:
        if _es_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 400
        return redirect(url_for('rutina'))
    except Exception as e:
        if _es_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 500
        return redirect(url_for('rutina'))


@app.route('/api/rutina/actividad/editar', methods=['POST'])
def api_rutina_actividad_editar():
    try:
        try:
            actividad_id = int(str(request.form.get('id') or '').strip())
        except ValueError:
            raise ValueError("id debe ser el id de una actividad.")
        if not database.actividad_rutina_existe(actividad_id):
            raise ValueError(f"No existe una actividad con id {actividad_id}.")
        rango = _rut_parsear_rango(request.form)   # antes de escribir, ver /crear
        datos = _rut_leer_form_actividad(request.form)
        activo = 0 if (request.form.get('activo') or '1').strip() == '0' else 1
        database.editar_actividad_rutina(actividad_id, *datos, activo)
        if _es_ajax():
            return jsonify({'ok': True, **_rut_payload(*rango)})
        return redirect(url_for('rutina'))
    except ValueError as e:
        if _es_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 400
        return redirect(url_for('rutina'))
    except Exception as e:
        if _es_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 500
        return redirect(url_for('rutina'))


@app.route('/api/rutina/actividad/borrar', methods=['POST'])
def api_rutina_actividad_borrar():
    """Baja definitiva. Se lleva sus recesos y los ajustes de horario de su
    ítem (ver borrar_actividad_rutina en database.py)."""
    try:
        try:
            actividad_id = int(str(request.form.get('id') or '').strip())
        except ValueError:
            raise ValueError("id debe ser el id de una actividad.")
        if not database.actividad_rutina_existe(actividad_id):
            raise ValueError(f"No existe una actividad con id {actividad_id}.")
        rango = _rut_parsear_rango(request.form)   # antes de escribir, ver /crear
        database.borrar_actividad_rutina(actividad_id)
        if _es_ajax():
            return jsonify({'ok': True, **_rut_payload(*rango)})
        return redirect(url_for('rutina'))
    except ValueError as e:
        if _es_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 400
        return redirect(url_for('rutina'))
    except Exception as e:
        if _es_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 500
        return redirect(url_for('rutina'))


@app.route('/api/rutina/pausa/crear', methods=['POST'])
def api_rutina_pausa_crear():
    try:
        rango = _rut_parsear_rango(request.form)   # antes de escribir, ver /crear
        datos = _rut_leer_form_pausa(request.form)
        database.crear_pausa_rutina(*datos)
        if _es_ajax():
            return jsonify({'ok': True, **_rut_payload(*rango)})
        return redirect(url_for('rutina'))
    except ValueError as e:
        if _es_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 400
        return redirect(url_for('rutina'))
    except Exception as e:
        if _es_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 500
        return redirect(url_for('rutina'))


@app.route('/api/rutina/pausa/borrar', methods=['POST'])
def api_rutina_pausa_borrar():
    try:
        try:
            pausa_id = int(str(request.form.get('id') or '').strip())
        except ValueError:
            raise ValueError("id debe ser el id de un receso.")
        rango = _rut_parsear_rango(request.form)   # antes de escribir, ver /crear
        database.borrar_pausa_rutina(pausa_id)
        if _es_ajax():
            return jsonify({'ok': True, **_rut_payload(*rango)})
        return redirect(url_for('rutina'))
    except ValueError as e:
        if _es_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 400
        return redirect(url_for('rutina'))
    except Exception as e:
        if _es_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 500
        return redirect(url_for('rutina'))


# =============================================================================
# RUTAS: Tareas del módulo Rutina (tabla rutina_pendientes)
# =============================================================================
#
# ⚠ Son las "Tareas" de la UI: la lista que se tilda, sin horario. NO confundir
# con /api/rutina/tarea/crear y /borrar de más arriba, que son las tareas
# sueltas CON horario de la línea de tiempo (tabla rutina_tareas).
#
# Mismo contrato que las actividades: POST con request.form, el rango de la
# semana visible se parsea ANTES de escribir, y la respuesta AJAX es el payload
# completo para que el cliente no tenga que pedirlo de nuevo.

def _rut_leer_form_pendiente(form):
    """Valida el form de alta/edición de una tarea. Devuelve la tupla que
    consume database.crear_pendiente_rutina()."""
    titulo = (form.get('titulo') or '').strip()
    if not 1 <= len(titulo) <= 60:
        raise ValueError("El título debe tener entre 1 y 60 caracteres.")

    # Igual que en actividades: acá solo se guarda la clave del dibujo (o el
    # emoji suelto), la librería vive en el front.
    dibujo = (form.get('dibujo') or '').strip()[:30]

    repite = 1 if (form.get('repite') or '').strip() in ('1', 'true', 'on') else 0
    if repite:
        # _rut_bits rechaza el todo-ceros, que es justo lo que queremos: una
        # tarea que se repite pero sin ningún día no aparecería nunca.
        dias = _rut_bits(form.get('dias'), _RUT_DIAS_RE, 'día de la semana', '1111111')
        fecha = ''
    else:
        # Sin repetición es para un día solo: el que venga, o hoy.
        dias = '0000000'
        fecha = _rut_parsear_fecha_opcional(form.get('fecha'), 'fecha') \
            or date.today().isoformat()

    # Cero responsables es válido: es una tarea de la casa y la ve todo el
    # mundo, incluso con el filtro de la familia puesto.
    responsables = _rut_ids_lista(form.get('responsables'), 'responsables')

    return (titulo, dibujo, repite, dias, fecha, responsables)


def _rut_fechas_lista(valor, campo, tope=3):
    """'2026-09-16,2026-09-17' → ['2026-09-16', '2026-09-17']: las ocurrencias
    que cierra (o reabre) un solo toque. Sin repetidos y sin futuro más allá de
    mañana — el reloj del teléfono puede estar corrido, pero de ahí a dejar
    cerrar febrero entero hay un trecho."""
    crudo = (valor or '').strip()
    if not crudo:
        raise ValueError(f"{campo}: hace falta al menos una fecha.")
    limite = (date.today() + timedelta(days=1)).isoformat()
    fechas = []
    for parte in crudo.split(','):
        parte = parte.strip()
        if not parte:
            continue
        fecha = _rut_parsear_fecha(parte, campo)
        if fecha > limite:
            raise ValueError(f"{campo}: {fecha} todavía no llegó.")
        if fecha not in fechas:
            fechas.append(fecha)
    if not fechas:
        raise ValueError(f"{campo}: hace falta al menos una fecha.")
    if len(fechas) > tope:
        raise ValueError(f"{campo}: demasiadas fechas (máximo {tope}).")
    return fechas


@app.route('/api/rutina/pendiente/crear', methods=['POST'])
def api_rutina_pendiente_crear():
    try:
        rango = _rut_parsear_rango(request.form)   # antes de escribir, ver actividad/crear
        titulo, dibujo, repite, dias, fecha, responsables = \
            _rut_leer_form_pendiente(request.form)
        # `desde` es la fecha de ALTA y la pone el servidor: el cliente no la
        # puede mandar con ese nombre porque postAccion() ya usa desde/hasta
        # para el rango de la semana visible (ver _rut_leer_rango_anual).
        database.crear_pendiente_rutina(titulo, dibujo, repite, dias, fecha,
                                        date.today().isoformat(), responsables)
        if _es_ajax():
            return jsonify({'ok': True, **_rut_payload(*rango)})
        return redirect(url_for('rutina'))
    except ValueError as e:
        if _es_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 400
        return redirect(url_for('rutina'))
    except Exception as e:
        if _es_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 500
        return redirect(url_for('rutina'))


@app.route('/api/rutina/pendiente/editar', methods=['POST'])
def api_rutina_pendiente_editar():
    try:
        try:
            pendiente_id = int(str(request.form.get('id') or '').strip())
        except ValueError:
            raise ValueError("id debe ser el id de una tarea.")
        if not database.pendiente_rutina_existe(pendiente_id):
            raise ValueError(f"No existe una tarea con id {pendiente_id}.")
        rango = _rut_parsear_rango(request.form)   # antes de escribir
        titulo, dibujo, repite, dias, fecha, responsables = \
            _rut_leer_form_pendiente(request.form)
        activo = 0 if (request.form.get('activo') or '1').strip() in ('0', 'false') else 1
        database.editar_pendiente_rutina(pendiente_id, titulo, dibujo, repite,
                                         dias, fecha, responsables, activo)
        if _es_ajax():
            return jsonify({'ok': True, **_rut_payload(*rango)})
        return redirect(url_for('rutina'))
    except ValueError as e:
        if _es_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 400
        return redirect(url_for('rutina'))
    except Exception as e:
        if _es_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 500
        return redirect(url_for('rutina'))


@app.route('/api/rutina/pendiente/borrar', methods=['POST'])
def api_rutina_pendiente_borrar():
    try:
        try:
            pendiente_id = int(str(request.form.get('id') or '').strip())
        except ValueError:
            raise ValueError("id debe ser el id de una tarea.")
        rango = _rut_parsear_rango(request.form)   # antes de escribir
        database.borrar_pendiente_rutina(pendiente_id)
        if _es_ajax():
            return jsonify({'ok': True, **_rut_payload(*rango)})
        return redirect(url_for('rutina'))
    except ValueError as e:
        if _es_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 400
        return redirect(url_for('rutina'))
    except Exception as e:
        if _es_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 500
        return redirect(url_for('rutina'))


@app.route('/api/rutina/pendiente/marcar', methods=['POST'])
def api_rutina_pendiente_marcar():
    """Tilda o destilda una tarea. `fechas` puede traer DOS días: la ocurrencia
    de ayer que se arrastró y la de hoy. Un solo toque cierra las dos."""
    try:
        try:
            pendiente_id = int(str(request.form.get('id') or '').strip())
        except ValueError:
            raise ValueError("id debe ser el id de una tarea.")
        if not database.pendiente_rutina_existe(pendiente_id):
            raise ValueError(f"No existe una tarea con id {pendiente_id}.")
        fechas = _rut_fechas_lista(request.form.get('fechas'), 'fechas')
        hecha = (request.form.get('hecha') or '').strip() in ('1', 'true', 'on')
        rango = _rut_parsear_rango(request.form)   # antes de escribir
        database.marcar_pendiente_rutina(pendiente_id, fechas, hecha)
        if _es_ajax():
            return jsonify({'ok': True, **_rut_payload(*rango)})
        return redirect(url_for('rutina'))
    except ValueError as e:
        if _es_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 400
        return redirect(url_for('rutina'))
    except Exception as e:
        if _es_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 500
        return redirect(url_for('rutina'))


@app.route('/api/rutina/ajustes', methods=['POST'])
def api_rutina_ajustes():
    """Preferencias de la hoja (van a config.json, no a la base): hora de
    inicio de la noche y del amanecer + interruptor de la tarjeta de cumple."""
    try:
        noche = (request.form.get('hora_noche') or '').strip()
        amanecer = (request.form.get('hora_amanecer') or '').strip()
        for etiqueta, valor in (('hora_noche', noche), ('hora_amanecer', amanecer)):
            try:
                datetime.strptime(valor, '%H:%M')
            except ValueError:
                raise ValueError(f"Hora inválida en '{etiqueta}': {valor}")
        if _rut_hora_a_min(noche, -1) <= _rut_hora_a_min(amanecer, -1):
            raise ValueError("La noche tiene que empezar después del amanecer.")
        cumple = (request.form.get('cumple_activo') or '').strip() in ('1', 'true', 'on')
        config.guardar_config({
            'rutina_hora_noche': noche,
            'rutina_hora_amanecer': amanecer,
            'rutina_cumple_activo': cumple,
        }, CONFIG_FILE)
        if _es_ajax():
            desde, hasta = _rut_parsear_rango(request.form)
            return jsonify({'ok': True, **_rut_payload(desde, hasta)})
        return redirect(url_for('rutina'))
    except ValueError as e:
        if _es_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 400
        return redirect(url_for('rutina'))
    except Exception as e:
        if _es_ajax():
            return jsonify({'ok': False, 'error': str(e)}), 500
        return redirect(url_for('rutina'))


# =============================================================================
# RUTA: Refresco manual de la cotización del dólar
# URL: POST http://localhost:5000/api/cotizacion/refresh
# =============================================================================
#
# Llama a cotizacion.refrescar_cache(CONFIG_FILE), que consulta dolarapi.com
# y actualiza config.json con el valor nuevo (o deja el anterior si la API
# falla, marcando cotizacion_ok=false).
#
# Respuesta JSON:
#   {
#     "ok":                        bool,    # True si la API respondió
#     "mensaje":                   str,     # Mensaje legible
#     "valor":                     float|null,  # Cotización vigente en config
#     "fecha":                     str|null,    # Fecha del valor (YYYY-MM-DD)
#     "cotizacion_ok":             bool,    # Mismo valor que "ok"
#     "cotizacion_ultimo_intento": str,     # Timestamp del último intento
#   }
#
@app.route('/api/cotizacion/refresh', methods=['POST'])
def api_cotizacion_refresh():
    ok, mensaje = cotizacion.refrescar_cache(CONFIG_FILE)
    cfg = config.cargar_config(CONFIG_FILE)
    return jsonify({
        'ok':                        ok,
        'mensaje':                   mensaje,
        'valor':                     cfg.get('cotizacion_valor'),
        'fecha':                     cfg.get('cotizacion_fecha'),
        'cotizacion_ok':             cfg.get('cotizacion_ok', False),
        'cotizacion_ultimo_intento': cfg.get('cotizacion_ultimo_intento'),
    })


# =============================================================================
# RUTA: Métricas del proceso
# URL: http://localhost:5000/api/metrics
# =============================================================================

@app.route('/api/metrics')
def metrics():
    proc = psutil.Process(os.getpid())
    with proc.oneshot():
        cpu = proc.cpu_percent(interval=0.1)
        mem = proc.memory_info()
        mem_mb = mem.rss / 1024 / 1024
        mem_percent = proc.memory_percent()

    host_cpu = psutil.cpu_percent(interval=0.1)
    host_mem = psutil.virtual_memory()

    return jsonify({
        "proceso": {
            "cpu_percent":     round(cpu, 1),
            "memoria_mb":      round(mem_mb, 1),
            "memoria_percent": round(mem_percent, 1),
            "pid":             os.getpid()
        },
        "host": {
            "cpu_percent":       round(host_cpu, 1),
            "memoria_total_mb":  round(host_mem.total / 1024 / 1024),
            "memoria_usada_mb":  round(host_mem.used / 1024 / 1024),
            "memoria_percent":   round(host_mem.percent, 1)
        }
    })


# =============================================================================
# RUTA: Notificaciones (campana genérica del header)
# URL: GET http://localhost:5000/api/notificaciones
# =============================================================================
#
# Agrega los ítems de TODOS los providers registrados en NOTIF_PROVIDERS (ver
# docs/CONTEXT_NOTIFICATIONS.md). Solo lectura, sin parámetros.
#
@app.route('/api/notificaciones')
def api_notificaciones():
    items = _notificaciones()
    return jsonify({'ok': True, 'total': len(items), 'items': items})


# =============================================================================
# RUTA: Página de configuración
# URL: http://localhost:5000/settings
# =============================================================================

@app.route('/settings', methods=['GET', 'POST'])
def settings():
    cfg = config.cargar_config(CONFIG_FILE)
    if request.method == 'POST':
        accion = request.form.get('accion')

        if accion == 'marcar_configurado':
            config.guardar_config({'first_run': False}, CONFIG_FILE)
            flash('Marcado como configurado. Reiniciá la app para aplicar los cambios.')
            return redirect(url_for('settings'))

        if accion == 'agregar_fijo':
            desc = request.form.get('descripcion_fijo', '').strip()
            if desc:
                database.agregar_gasto_fijo(desc)
                flash(f'Gasto fijo "{desc}" agregado.')
            return redirect(url_for('settings') + '#gastos-fijos')

        if accion == 'eliminar_fijo':
            fijo_id = request.form.get('fijo_id', type=int)
            if fijo_id:
                database.eliminar_gasto_fijo(fijo_id)
                flash('Gasto fijo eliminado.')
            return redirect(url_for('settings') + '#gastos-fijos')

        if accion == 'editar_fijo':
            fijo_id = request.form.get('fijo_id', type=int)
            desc    = request.form.get('descripcion_fijo', '').strip()
            activo  = 1 if request.form.get('activo') == 'on' else 0
            if fijo_id and desc:
                database.editar_gasto_fijo(fijo_id, desc, activo)
                flash('Gasto fijo actualizado.')
            return redirect(url_for('settings') + '#gastos-fijos')

        if accion == 'guardar_backup_dir':
            # Solo disco local: ver _validar_backup_dir. Si no pasa, NO se
            # guarda nada y se dice por qué (el motivo es texto fijo, nunca
            # el valor que mandaron).
            try:
                carpeta = _validar_backup_dir(request.form.get('backup_dir', ''))
            except ValueError as e:
                flash(f'No se guardó la carpeta de backups. {e}', 'error')
                return redirect(url_for('settings') + '#backup-db')
            config.guardar_config({'backup_dir': carpeta}, CONFIG_FILE)
            flash('Carpeta de backups guardada.')
            return redirect(url_for('settings') + '#backup-db')

        # Los parámetros del banco de leche NO se configuran acá: viven en el
        # panel "Ajustes" de /lactancia (POST /api/lactancia/config), que se
        # trajo entero de la app suelta. Settings ya no los toca.

        # Guardado general: solo campos visibles en la UI de Settings.
        # ngrok / OAuth / puerto se manejan fuera (config.json) y NO se tocan acá:
        # config.guardar_config hace merge parcial, así que las claves ausentes
        # conservan su valor previo.
        nuevos = {
            'app_name':      request.form.get('app_name', cfg.get('app_name', 'Gastos Casa')).strip(),
            'factor_sueldo': float(request.form.get('factor_sueldo', cfg.get('factor_sueldo', 0.7))),
        }
        config.guardar_config(nuevos, CONFIG_FILE)
        flash('Configuración guardada.')
        return redirect(url_for('settings'))

    fijos = database.obtener_gastos_fijos(solo_activos=False)
    # `cfg` NO se pasa acá: llega RECORTADO por `inject_config()` (ver el
    # comentario de /gastos y `config.sin_secretos`). Esta página es la más
    # riesgosa de todas —es la que imprime valores de config en <input>— así
    # que es justo la que no puede tener su propia copia del dict entero.
    return render_template('settings.html', fijos=fijos, paleta_meta=PALETA_META)


# =============================================================================
# RUTA: Guardar paleta de colores desde Settings
# URL: POST http://localhost:5000/api/paleta
# =============================================================================
#
# Recibe JSON:
#   {"paleta_light": {"acento": "#...", ...}, "paleta_dark": {"acento": "#...", ...}}
#
# Valida que todos los valores sean hex de 6 dígitos (#rrggbb) y que las claves
# coincidan con las definidas en PALETA_META. Guarda en config.json.
# El render de Jinja en base.html aplica los valores al recargar.
#
@app.route('/api/paleta', methods=['POST'])
def api_paleta():
    try:
        data = request.get_json(silent=True) or {}
        light = data.get('paleta_light') or {}
        dark  = data.get('paleta_dark')  or {}

        claves = {k for k, _, _ in PALETA_META}

        def _validar(d, nombre):
            if not isinstance(d, dict):
                raise ValueError(f"{nombre} no es un objeto válido")
            for k, v in d.items():
                if k not in claves:
                    raise ValueError(f"Clave desconocida en {nombre}: {k}")
                if not isinstance(v, str) or not _HEX_RE.match(v):
                    raise ValueError(f"Color inválido en {nombre}.{k}: {v}")

        _validar(light, 'paleta_light')
        _validar(dark,  'paleta_dark')

        cfg_actual = config.cargar_config(CONFIG_FILE)
        paleta_light_nueva = dict(cfg_actual.get('paleta_light', {}))
        paleta_dark_nueva  = dict(cfg_actual.get('paleta_dark', {}))
        paleta_light_nueva.update(light)
        paleta_dark_nueva.update(dark)

        config.guardar_config({
            'paleta_light': paleta_light_nueva,
            'paleta_dark':  paleta_dark_nueva,
        }, CONFIG_FILE)

        return jsonify({'ok': True, 'mensaje': 'Paleta guardada.'})
    except ValueError as e:
        return jsonify({'ok': False, 'mensaje': str(e)}), 400
    except Exception as e:
        return jsonify({'ok': False, 'mensaje': str(e)}), 500


# =============================================================================
# RUTAS: Backups de la base de datos (desde Settings)
# =============================================================================
#
# - GET  /api/backups            → lista los backups .db de la carpeta.
# - POST /api/backups/crear      → crea un backup manual de fondo.db.
# - POST /api/backups/restaurar  → restaura un backup elegido sobre fondo.db,
#                                   guardando antes una copia de seguridad del
#                                   estado actual (fondo_<fecha>_pre-restore.db).
#
# Compat: los backups viejos, de antes del rename 2026-07 (gastos.db →
# fondo.db), tienen prefijo `gastos_` en vez de `fondo_`. Se listan, rotan y
# reconocen igual que los nuevos — ver _listar_backups/_limpiar_backups_antiguos/
# _fecha_de_backup, todos con el patrón `(?:fondo|gastos)_`.

def _listar_backups():
    """Lista los backups .db de la carpeta configurada, del más nuevo al más viejo."""
    import re
    backup_dir = _get_backup_dir()
    items = []
    try:
        for f in os.listdir(backup_dir):
            if not (f.startswith(('fondo_', 'gastos_')) and f.endswith('.db')):
                continue
            ruta = os.path.join(backup_dir, f)
            try:
                size_mb = round(os.path.getsize(ruta) / 1024 / 1024, 2)
                mtime   = os.path.getmtime(ruta)
            except OSError:
                continue
            etiqueta = datetime.fromtimestamp(mtime).strftime('%Y-%m-%d %H:%M')
            if '_pre-restore' in f:
                etiqueta += ' (previo a un restore)'
            else:
                # Descripción de backup manual: lo que sigue a fondo_FECHA_HORA_
                # (o gastos_FECHA_HORA_ en backups viejos pre-rename).
                m = re.match(r'^(?:fondo|gastos)_\d{4}-\d{2}-\d{2}_\d{2}-\d{2}_(.+)\.db$', f)
                if m:
                    etiqueta += f' — {m.group(1)}'
            items.append({'archivo': f, 'etiqueta': etiqueta, 'size_mb': size_mb, '_mtime': mtime})
    except OSError:
        pass
    items.sort(key=lambda x: x['_mtime'], reverse=True)
    for it in items:
        it.pop('_mtime', None)
    return items


@app.route('/api/backups')
def api_backups():
    return jsonify({'ok': True, 'backups': _listar_backups(), 'carpeta': _get_backup_dir()})


@app.route('/api/backups/crear', methods=['POST'])
def api_backups_crear():
    descripcion = request.form.get('descripcion', '').strip()
    nombre = hacer_backup_db('backup manual', descripcion or None)
    if nombre:
        return jsonify({'ok': True, 'mensaje': f'Backup creado: {nombre}', 'backups': _listar_backups()})
    return jsonify({'ok': False, 'mensaje': 'No se pudo crear el backup. Revisá la carpeta de backups.'}), 500


@app.route('/api/backups/restaurar', methods=['POST'])
def api_backups_restaurar():
    import sqlite3
    archivo = request.form.get('archivo', '').strip()

    # Validación anti path-traversal: solo nombre de archivo, sin separadores.
    if not archivo or os.path.basename(archivo) != archivo or not archivo.endswith('.db'):
        return jsonify({'ok': False, 'mensaje': 'Nombre de backup inválido.'}), 400

    backup_dir = _get_backup_dir()
    origen     = os.path.join(backup_dir, archivo)
    if not os.path.isfile(origen):
        return jsonify({'ok': False, 'mensaje': 'El backup elegido no existe.'}), 404

    try:
        os.makedirs(backup_dir, exist_ok=True)

        # 1) Copia de seguridad del estado actual antes de pisar nada.
        if os.path.isfile(_DB_PATH):
            sello  = datetime.now().strftime('%Y-%m-%d_%H-%M-%S')
            seguro = os.path.join(backup_dir, f'fondo_{sello}_pre-restore.db')
            src = sqlite3.connect(_DB_PATH)
            dst = sqlite3.connect(seguro)
            src.backup(dst)
            src.close()
            dst.close()
            log(f"OK: Backup de seguridad pre-restore: {os.path.basename(seguro)}")

        # 2) Restaurar: copiar el backup elegido sobre fondo.db (API SQLite).
        src = sqlite3.connect(origen)
        dst = sqlite3.connect(_DB_PATH)
        src.backup(dst)
        src.close()
        dst.close()
        log(f"OK: Base de datos restaurada desde {archivo}")

        return jsonify({
            'ok': True,
            'mensaje': f'Datos restaurados desde {archivo}. Se guardó una copia previa por las dudas. Recargá la página.',
            'backups': _listar_backups(),
        })
    except Exception as e:
        log(f"ERROR: Restore de DB falló: {e}")
        return jsonify({'ok': False, 'mensaje': f'No se pudo restaurar: {e}'}), 500


# =============================================================================
# BACKUP AUTOMÁTICO DE LA BASE DE DATOS
# =============================================================================
#
# - Se ejecuta una vez por día (primer chequeo del día que encuentre pendiente).
# - Solo crea archivo si los datos cambiaron desde el último backup (se compara
#   el hash del dump lógico contra el guardado en ultimo_backup.json).
# - Si el servicio estaba apagado, lo corre al arrancar.
# - Guarda los últimos 10 backups en la carpeta backups/.
# - Usa la API nativa de SQLite para copiar en caliente (sin cerrar la DB).

_BASE_DIR_BACKUP = os.path.dirname(os.path.abspath(__file__))
_DB_PATH         = database.DB_PATH
_MAX_BACKUPS     = 10


# ── Carpeta de backups: SOLO DISCO LOCAL ─────────────────────────────────────
#
# POR QUÉ: `backup_dir` sale de un formulario (Settings → `guardar_backup_dir`)
# y de config.json, y se usaba tal cual. Con una ruta de red
# (`\\servidor\carpeta`) el backup diario —la base ENTERA, con todos los
# movimientos de la casa— se escribía en un servidor ajeno, sin que se note: el
# listado de backups sigue andando porque lee la misma carpeta. Y como el
# servicio de PROD corre como LocalSystem, Windows además le entrega al
# servidor su credencial de red (NTLM) al abrir esa ruta.
#
# QUÉ SE ADMITE: una ruta relativa (`backups`, `backupsdev`: se resuelve contra
# la carpeta del proyecto) o una absoluta con letra de unidad LOCAL. PROD usa
# `C:\Users\elias\OneDrive\BackupsFondo`: es disco local que OneDrive
# sincroniza aparte, y tiene que seguir andando.
#
# QUÉ SE RECHAZA: lo que empieza con dos barras (UNC `\\srv\x`, `//srv/x` y, de
# yapa, `\\?\UNC\...` y `\\.\...`: rutas de dispositivo); una unidad de red
# (`Z:\` mapeada); una ruta relativa a una unidad (`C:carpeta`, que
# os.path.join resuelve contra el directorio actual de OTRA unidad y pisa la
# base del proyecto); los dos puntos fuera de la letra de unidad; los caracteres
# de control y los que Windows no admite en una ruta (`<>"|?*`, típicamente una
# ruta pegada con las comillas de "Copiar como ruta"); y más de 260 caracteres.
#
# SE APLICA EN DOS PUNTOS: al GUARDAR (Settings: se avisa el motivo y no se
# guarda) y al LEER (`_get_backup_dir`: config.json se puede editar a mano y
# esa ruta no pasó por Settings).

_BACKUP_DIR_DEFAULT = 'backups'
_BACKUP_DIR_MAX     = 260   # MAX_PATH de Windows
_BACKUP_DIR_PROHIBIDOS_RE = _re.compile(r'[\x00-\x1f\x7f-\x9f\u2028\u2029<>"|?*]')
_backup_dir_avisados = set()   # valores inválidos de config.json ya avisados (anti-spam)


def _unidad_es_remota(raiz):
    """True si `raiz` ('C:\\') es una unidad de red (DRIVE_REMOTE = 4).

    Solo Windows: en otro sistema no hay letras de unidad y devuelve False.
    GetDriveTypeW consulta la tabla de unidades del sistema; no hace entrada y
    salida contra la unidad, así que no se cuelga con una de red desconectada."""
    if os.name != 'nt':
        return False
    import ctypes
    return ctypes.windll.kernel32.GetDriveTypeW(raiz) == 4


def _validar_backup_dir(valor):
    """Valida y normaliza la carpeta de backups (ver el bloque de arriba).

    Devuelve el texto sin espacios en los bordes; vacío → 'backups' (el default).
    Lanza ValueError con el motivo, listo para mostrárselo al usuario. Los
    mensajes son texto fijo: no repiten la ruta que mandaron."""
    if valor is None:
        valor = ''
    if not isinstance(valor, str):
        raise ValueError('La carpeta de backups tiene que ser un texto.')
    ruta = valor.strip()
    if not ruta:
        return _BACKUP_DIR_DEFAULT

    # Dos separadores seguidos al principio, en cualquier combinación: Windows
    # trata `/` y `\` igual, así que `//srv`, `\\srv`, `\/srv` y `/\srv` son
    # todos UNC. Cubre también `\\?\UNC\...` y `\\.\...`. Va PRIMERO, antes del
    # largo y de los caracteres: `\\?\UNC\...` también tiene un `?`, y tiene que
    # rechazarse por lo que es (una ruta de red), con el mensaje que lo explica.
    if len(ruta) >= 2 and ruta[0] in '\\/' and ruta[1] in '\\/':
        raise ValueError(
            'Solo se admiten carpetas de este equipo: una ruta de red o de '
            'dispositivo mandaría los backups a otra máquina.')

    if len(ruta) > _BACKUP_DIR_MAX:
        raise ValueError(
            f'La ruta es demasiado larga (máximo {_BACKUP_DIR_MAX} caracteres).')
    if _BACKUP_DIR_PROHIBIDOS_RE.search(ruta):
        raise ValueError('La ruta tiene caracteres que no se admiten en una carpeta.')

    resto = ruta
    if _re.match(r'[A-Za-z]:', ruta):
        if len(ruta) < 3 or ruta[2] not in '\\/':
            raise ValueError(
                'La ruta no puede ser relativa a una unidad (C:carpeta): '
                'usá la ruta completa, con la barra (C:\\carpeta).')
        # La raíz se arma normalizada ('Z:\'), sea cual sea la barra y la
        # capitalización que escribieron: la API pide la barra invertida final.
        if _unidad_es_remota(ruta[0].upper() + ':\\'):
            raise ValueError(
                f'La unidad {ruta[0].upper()}: es de red. Solo se admiten '
                'carpetas de un disco local.')
        resto = ruta[2:]
    if ':' in resto:
        raise ValueError(
            'La ruta tiene ":" donde no corresponde (solo va en la letra de unidad).')
    return ruta


def _get_backup_dir():
    """Resuelve la carpeta de backups leyendo config en caliente.

    Un `backup_dir` inválido (config.json editado a mano: ruta de red, etc.) NO
    se usa: cae al default y se loguea un AVISO, una sola vez por valor
    (esta función se llama desde los schedulers y desde casi cada ruta de
    backups; un AVISO por llamada taparía el log)."""
    cfg = config.cargar_config(CONFIG_FILE)
    raw = cfg.get('backup_dir', _BACKUP_DIR_DEFAULT) or _BACKUP_DIR_DEFAULT
    try:
        raw = _validar_backup_dir(raw)
    except ValueError as e:
        clave = str(raw)
        if clave not in _backup_dir_avisados:
            _backup_dir_avisados.add(clave)
            log(f"AVISO: backup_dir inválido en config.json ({e}) {clave!r}; "
                f"se usa '{_BACKUP_DIR_DEFAULT}'.")
        raw = _BACKUP_DIR_DEFAULT
    if os.path.isabs(raw):
        return raw
    return os.path.join(_BASE_DIR_BACKUP, raw)


def _hash_datos_db(ruta_db):
    """SHA-256 del dump lógico de una DB SQLite.

    Se hashea el dump (no el archivo binario) porque SQLite puede tocar
    bytes internos sin que cambien los datos."""
    import sqlite3
    import hashlib
    con = sqlite3.connect(ruta_db)
    try:
        h = hashlib.sha256()
        for linea in con.iterdump():
            h.update(linea.encode('utf-8'))
        return h.hexdigest()
    finally:
        con.close()


def _leer_estado_backup():
    """Lee ultimo_backup.json (archivo, fecha y hash del último backup), o {}."""
    import json
    ruta = os.path.join(_get_backup_dir(), 'ultimo_backup.json')
    try:
        with open(ruta, encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return {}


def _guardar_estado_backup(estado):
    """Persiste ultimo_backup.json junto a los backups. Falla con AVISO, no rompe."""
    import json
    ruta = os.path.join(_get_backup_dir(), 'ultimo_backup.json')
    try:
        with open(ruta, 'w', encoding='utf-8') as f:
            json.dump(estado, f, ensure_ascii=False, indent=2)
    except Exception as e:
        log(f"AVISO: No se pudo guardar ultimo_backup.json: {e}")


def _slug_descripcion(texto):
    """Convierte la descripción del backup en sufijo seguro para nombre de archivo."""
    import re
    slug = re.sub(r'[^\w\-]+', '-', (texto or '').strip()).strip('-')
    return slug[:40]


def hacer_backup_db(motivo='programado', descripcion=None):
    """Copia la base de datos al directorio de backups usando la API de SQLite.

    Si viene descripción (backup manual), se agrega al final del nombre:
    fondo_<fecha>_<descripcion>.db. Devuelve el nombre creado, o None si falló."""
    import sqlite3
    backup_dir = _get_backup_dir()
    try:
        os.makedirs(backup_dir, exist_ok=True)
        ahora     = datetime.now().strftime('%Y-%m-%d_%H-%M')
        slug      = _slug_descripcion(descripcion)
        dest      = os.path.join(backup_dir, f"fondo_{ahora}{('_' + slug) if slug else ''}.db")
        origen    = sqlite3.connect(_DB_PATH)
        respaldo  = sqlite3.connect(dest)
        origen.backup(respaldo)
        origen.close()
        respaldo.close()
        # El hash se calcula sobre el archivo recién copiado, no sobre la DB
        # viva: si entra un movimiento entre la copia y el hash, el hash queda
        # "viejo" y el próximo chequeo hace backup de más (nunca de menos).
        try:
            _guardar_estado_backup({
                'archivo': os.path.basename(dest),
                'creado':  datetime.now().isoformat(timespec='seconds'),
                'hash':    _hash_datos_db(dest),
            })
        except Exception as e:
            log(f"AVISO: No se pudo registrar el hash del backup: {e}")
        log(f"OK: Backup de DB ({motivo}): {os.path.basename(dest)}")
        _limpiar_backups_antiguos()
        return os.path.basename(dest)
    except Exception as e:
        log(f"ERROR: Backup de DB falló: {e}")
        return None


def _limpiar_backups_antiguos():
    """Elimina los backups fechados más viejos si hay más de _MAX_BACKUPS.

    Los archivos sin fecha en el nombre quedan fuera de la rotación.
    fondo_ y gastos_ (backups viejos pre-rename) rotan juntos por fecha.

    IMPORTANTE: NO ordenar por el nombre crudo del archivo. Con prefijos
    mixtos, 'fondo_...' es lexicográficamente MENOR que 'gastos_...' (f < g),
    así que un `sorted()` directo pone TODOS los fondo_* antes que TODOS los
    gastos_*, sin importar la fecha real — el backup más nuevo puede leerse
    como "el más viejo" y la rotación lo borra (bug real visto en vivo:
    fondo_2026-07-13_15-18_post-rename-fondo.db borrado al crearse, con 10
    gastos_* de fechas viejas todavía en la carpeta). Por eso se ordena por
    una CLAVE sin el prefijo: el resto del nombre (YYYY-MM-DD_HH-MM...) sí
    ordena cronológicamente como string, prefijo aparte."""
    import re
    backup_dir = _get_backup_dir()
    try:
        archivos = sorted(
            (f for f in os.listdir(backup_dir)
             if f.startswith(('fondo_', 'gastos_')) and f.endswith('.db') and _fecha_de_backup(f) is not None),
            key=lambda f: re.sub(r'^(?:fondo|gastos)_', '', f)
        )
        while len(archivos) > _MAX_BACKUPS:
            os.remove(os.path.join(backup_dir, archivos.pop(0)))
    except Exception as e:
        log(f"AVISO: No se pudieron limpiar backups viejos: {e}")


def _fecha_de_backup(nombre):
    """Extrae la fecha de un nombre fondo_YYYY-MM-DD*.db o gastos_YYYY-MM-DD*.db
    (compat backups viejos pre-rename 2026-07), o None si no la tiene.

    Usa regex en vez de slicing de largo fijo, porque el prefijo ya no mide
    siempre lo mismo ('fondo_' vs 'gastos_'). Archivos renombrados a mano
    (ej. gastos_PreGitHub.db) devuelven None: no cuentan como backup
    programado ni entran en la rotación."""
    import re
    m = re.match(r'^(?:fondo|gastos)_(\d{4}-\d{2}-\d{2})', nombre)
    if not m:
        return None
    try:
        return datetime.strptime(m.group(1), '%Y-%m-%d').date()
    except ValueError:
        return None


def _ultimo_backup_fecha():
    """Devuelve la fecha del backup fechado más reciente, o None si no hay ninguno."""
    backup_dir = _get_backup_dir()
    try:
        fechas = [
            _fecha_de_backup(f)
            for f in os.listdir(backup_dir)
            if f.startswith(('fondo_', 'gastos_')) and f.endswith('.db')
        ]
        fechas = [f for f in fechas if f is not None]
        return max(fechas) if fechas else None
    except Exception:
        return None


_aviso_sin_cambios = None  # última fecha en que se logueó "sin cambios" (evita 24 líneas/día)


def _scheduler_backup():
    """
    Hilo de fondo: comprueba cada hora si toca hacer backup.
    Regla: si todavía no se hizo backup hoy Y los datos cambiaron desde el
    último backup → hacerlo. Si no hubo cambios, sigue chequeando cada hora:
    un movimiento cargado a la tarde genera backup ese mismo día.
    La primera vuelta corre al arrancar, así cubre días en que el servicio estuvo apagado.
    """
    global _aviso_sin_cambios
    while True:
        try:
            hoy    = datetime.now().date()
            ultimo = _ultimo_backup_fecha()
            if ultimo is None:
                # Sin backups fechados en la carpeta: backupear sí o sí,
                # aunque el json diga que los datos no cambiaron.
                hacer_backup_db('primer backup')
            elif ultimo < hoy:
                if _hash_datos_db(_DB_PATH) != _leer_estado_backup().get('hash'):
                    hacer_backup_db('diario programado')
                elif _aviso_sin_cambios != hoy:
                    log("OK: Backup omitido hoy: sin cambios en los datos desde el último backup.")
                    _aviso_sin_cambios = hoy
        except Exception as e:
            log(f"AVISO: Error en scheduler de backup: {e}")
        time.sleep(3600)  # revisar cada hora


def iniciar_scheduler_backup():
    """Arranca el hilo del backup diario (la primera vuelta corre enseguida)."""
    hilo = threading.Thread(target=_scheduler_backup, daemon=True, name='backup-scheduler')
    hilo.start()


# =============================================================================
# SCHEDULER DE COTIZACIÓN DEL DÓLAR
# =============================================================================
#
# - Al arrancar el servicio: SIEMPRE refresca la cotización (en hilo separado).
# - Durante la ejecución: refresca automáticamente todos los días a las
#   horas indicadas en HORAS_REFRESH_COTIZACION (08:00 y 17:00).
# - Si la API falla, el último valor cacheado en config.json se mantiene.
# - Se reintenta cada 15 min después de un fallo en una hora programada,
#   para cubrir el caso de que dolarapi.com esté caído justo a esa hora.
#

HORAS_REFRESH_COTIZACION = [8, 17]   # horas (0-23) en las que refrescar diariamente
REINTENTO_FALLO_SEGUNDOS = 15 * 60   # si falla en hora programada, reintentar a los 15 min


def _proximo_horario_refresh(ahora):
    """
    Dado un datetime 'ahora', devuelve el próximo datetime en el que toca
    refrescar (la próxima hora de HORAS_REFRESH_COTIZACION, hoy o mañana).
    """
    candidatos = []
    for h in HORAS_REFRESH_COTIZACION:
        candidato_hoy = ahora.replace(hour=h, minute=0, second=0, microsecond=0)
        if candidato_hoy > ahora:
            candidatos.append(candidato_hoy)
        else:
            candidatos.append(candidato_hoy + timedelta(days=1))
    return min(candidatos)


def _scheduler_cotizacion():
    """
    Hilo de fondo: duerme hasta el próximo horario programado y refresca.
    Si falla, reintenta en REINTENTO_FALLO_SEGUNDOS.
    """
    while True:
        try:
            ahora    = datetime.now()
            proximo  = _proximo_horario_refresh(ahora)
            segundos = max(1, int((proximo - ahora).total_seconds()))
            time.sleep(segundos)

            ok, mensaje = cotizacion.refrescar_cache(CONFIG_FILE)
            log(f"{'OK' if ok else 'AVISO'}: Scheduler cotización: {mensaje}")

            if not ok:
                time.sleep(REINTENTO_FALLO_SEGUNDOS)
                ok2, mensaje2 = cotizacion.refrescar_cache(CONFIG_FILE)
                log(f"{'OK' if ok2 else 'AVISO'}: Reintento cotización: {mensaje2}")
        except Exception as e:
            log(f"AVISO: Error en scheduler de cotización: {e}")
            time.sleep(REINTENTO_FALLO_SEGUNDOS)


def iniciar_scheduler_cotizacion():
    """
    Arranca el scheduler de cotización. SIEMPRE dispara un refresh inmediato
    al iniciar el servicio (en hilo separado, no bloqueante), y luego refresca
    diariamente a las horas de HORAS_REFRESH_COTIZACION.
    """
    def _refresh_inicial():
        ok, mensaje = cotizacion.refrescar_cache(CONFIG_FILE)
        log(f"{'OK' if ok else 'AVISO'}: Cotización al inicio: {mensaje}")

    threading.Thread(
        target=_refresh_inicial,
        daemon=True,
        name='cotizacion-inicial'
    ).start()

    hilo = threading.Thread(target=_scheduler_cotizacion, daemon=True, name='cotizacion-scheduler')
    hilo.start()


# =============================================================================
# INICIO DE LA APLICACIÓN
# =============================================================================

# ── ngrok con reintento ──────────────────────────────────────────────────────
# Caída 2026-11-27: el servicio arrancó con la PC todavía sin red (DNS no
# resolvía `connect.us.ngrok-agent.com`). Antes había UN intento: falló, quedó
# Flask vivo en localhost y prod caído desde afuera hasta reinicio manual.
# Ahora hilo aparte reintenta hasta conectar.
# - Esperas crecientes, tope 5 min: red que vuelve en 1 min → túnel en ~1 min.
# - Log 1 vez por hora mientras falla: cada intento dura ~15 s (timeout de
#   pyngrok) y el agente de ngrok ya escribe su propio error en stderr.
# - Sin token o sin pyngrok NO se reintenta: no se arreglan solos.
# - pyngrok mata el proceso ngrok que falló al arrancar → el próximo intento
#   arranca limpio.
_NGROK_ESPERAS = (15, 30, 60, 120, 300)   # segundos; después queda en la última
_NGROK_AVISO_CADA = 3600                  # segundos entre AVISO mientras falla


class _NgrokSinArreglo(Exception):
    """Falla que reintentar no arregla (sin token, sin pyngrok)."""


def _ngrok_politica(valor):
    """Valida `ngrok_traffic_policy` de config.json. Devuelve dict o None (sin política).

    Fondo no interpreta la política: la pasa tal cual a ngrok. Solo exige que sea
    un objeto JSON. Ausente, null o `{}` → sin política (sin aviso). Cualquier otro
    tipo → `AVISO:` y el túnel arranca SIN política: una clave mal escrita nunca
    debe dejar a Fondo caído desde afuera.
    """
    if valor is None or valor == {}:
        return None
    if not isinstance(valor, dict):
        log(f"AVISO: ngrok_traffic_policy debe ser un objeto JSON (es {type(valor).__name__}): "
            "el túnel arranca SIN política.")
        return None
    return valor


def _ngrok_conectar(port, authtoken, domain='', traffic_policy=None):
    """UN intento de túnel. Lanza `_NgrokSinArreglo` o la excepción de pyngrok."""
    if not authtoken:
        raise _NgrokSinArreglo("ngrok habilitado pero ngrok_authtoken está vacío en config.json.")
    try:
        from pyngrok import ngrok, conf
    except ImportError:
        raise _NgrokSinArreglo(f"pyngrok no esta instalado. La app sigue en http://localhost:{port}")

    conf.get_default().auth_token = authtoken
    opciones = {}
    if domain:
        opciones['hostname'] = domain
    if traffic_policy:
        opciones['traffic_policy'] = traffic_policy
    ngrok.connect(port, "http", **opciones)


def _ngrok_con_reintento(port, authtoken, domain='', traffic_policy=None, esperar=time.sleep, reloj=time.monotonic):
    """Reintenta `_ngrok_conectar` hasta que conecte. True conectado, False sin arreglo.

    `esperar` y `reloj` inyectables para los tests (sin dormir de verdad).
    """
    intento = 0
    ultimo_aviso = None
    while True:
        intento += 1
        try:
            _ngrok_conectar(port, authtoken, domain, traffic_policy)
        except _NgrokSinArreglo as e:
            log(f"AVISO: {e}")
            return False
        except Exception as e:
            espera = _NGROK_ESPERAS[min(intento - 1, len(_NGROK_ESPERAS) - 1)]
            ahora = reloj()
            if ultimo_aviso is None or ahora - ultimo_aviso >= _NGROK_AVISO_CADA:
                log(f"AVISO: ngrok no pudo iniciarse (intento {intento}): {e} "
                    f"— reintenta solo, próximo en {espera} s.")
                ultimo_aviso = ahora
            esperar(espera)
            continue
        if intento > 1:
            log(f"OK: ngrok conectado al intento {intento}.")
        return True


def iniciar_ngrok(port, authtoken, domain='', traffic_policy=None):
    """Abre el túnel ngrok en hilo aparte, con reintento. No bloquea el arranque.

    `traffic_policy`: valor crudo de `ngrok_traffic_policy` (se valida acá, una vez).
    """
    politica = _ngrok_politica(traffic_policy)
    threading.Thread(
        target=_ngrok_con_reintento,
        args=(port, authtoken, domain, politica),
        daemon=True,
        name='ngrok-reintento'
    ).start()


@app.errorhandler(404)
def pagina_no_encontrada(e):
    return render_template('404.html'), 404


@app.errorhandler(405)
def metodo_no_permitido(e):
    return render_template('405.html'), 405


def run_flask():
    """
    Inicializa la DB, lee la config y arranca el servidor Flask.
    Se usa tanto en modo normal como en modo servicio Windows.
    """
    database.inicializar_db()
    iniciar_scheduler_backup()
    iniciar_scheduler_cotizacion()
    iniciar_scheduler_push()

    cfg = config.cargar_config(CONFIG_FILE)
    port = cfg.get('port', 5000)

    if cfg.get('first_run', True):
        host = '127.0.0.1'
        modo = 'first_run — solo localhost, completar Settings'
    elif cfg.get('ngrok_enabled', False) and 'DEV' not in cfg.get('app_name', ''):
        host = '127.0.0.1'
        iniciar_ngrok(port, cfg.get('ngrok_authtoken', ''), cfg.get('ngrok_domain', ''),
                      cfg.get('ngrok_traffic_policy'))
        modo = 'producción — expuesta vía ngrok'
    elif 'DEV' in cfg.get('app_name', '') or cfg.get('auth_disabled', False):
        host = '127.0.0.1'
        modo = 'DEV / auth_disabled'
        log("AVISO: modo DEV / auth_disabled — la app solo escucha en localhost (no se expone a la red).")
    else:
        host = '0.0.0.0'
        modo = 'red local'

    horas_str = ', '.join(f"{h:02d}:00" for h in HORAS_REFRESH_COTIZACION)
    # El estado del push va en la línea de arranque porque es lo primero que se
    # mira al abrir el log: "¿esto está mandando avisos de verdad o todavía
    # no?". Se lee del cfg, no de una constante, así que dice lo que va a pasar
    # de verdad — el flag se puede haber cambiado sin que nadie toque el código.
    push_modo = ('avisos push ACTIVOS' if _push_encendido(cfg)
                 else 'avisos push en ensayo, sin mandar')
    log(f"OK: App iniciada — DB {os.path.basename(database.DB_PATH)} lista; backup automático diario; "
          f"cotización al inicio + diario a {horas_str}; "
          f"{push_modo} (cada {_PUSH_INTERVALO // 60} min); "
          f"servidor en http://localhost:{port} (modo {modo}).")

    app.run(debug=False, host=host, port=port, use_reloader=False)


# =============================================================================
# PUNTO DE ENTRADA
# =============================================================================
#
# En producción NSSM envuelve este mismo `python app.py` (no hay comandos de
# servicio propios). En desarrollo se corre igual, a mano. Ver CONTEXT_DEPLOY.md.

if __name__ == '__main__':
    run_flask()
