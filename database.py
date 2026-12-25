# =============================================================================
# ARCHIVO: database.py
# =============================================================================
#
# QUÉ ES ESTE ARCHIVO:
#   Este módulo se encarga de TODA la comunicación con la base de datos.
#   Contiene las funciones que ejecutan queries SQL: SELECT, INSERT, DELETE
#   y el cálculo dinámico de saldos.
#
# ROL EN EL PROYECTO:
#   Backend → Capa de datos (Data Layer)
#   Este archivo NO sabe nada del navegador, ni de las URLs, ni de HTML.
#   Solo sabe hablar con la base de datos. Eso es buena práctica: separar
#   responsabilidades. (En inglés: "Separation of Concerns")
#
# ANALOGÍA CON PLCs:
#   Es como un bloque de función (FB) dedicado a leer/escribir en la
#   memoria remanente o en una receta (recipe). El bloque no sabe quién
#   lo llama ni para qué: solo hace su trabajo de almacenar y recuperar datos.
#
# BASE DE DATOS UTILIZADA: SQLite
#   - SQLite es SQL estándar (como el que ya conocés), pero guardado en un
#     ARCHIVO LOCAL (.db) en lugar de en un servidor separado.
#   - No requiere instalar nada extra: viene incluido con Python.
#   - El archivo fondo.db se crea automáticamente la primera vez que
#     corrés la aplicación. (Renombrado de gastos.db en 2026-07; ver
#     _migrar_nombre_db_si_hace_falta() más abajo para la red de seguridad
#     que renombra automáticamente entornos que todavía tengan el nombre viejo.)
#
# MODELO DE DATOS:
#   Hay UNA tabla: movimientos.
#   Cada fila es un movimiento de dinero: ingreso o gasto, de una persona,
#   en una moneda. Los SALDOS no se guardan: se calculan sumando/restando
#   todos los movimientos en cada consulta. Esto garantiza que los saldos
#   siempre sean consistentes con el historial.
#
# =============================================================================

import sqlite3    # Librería estándar de Python para SQLite (ya viene incluida)
from contextlib import contextmanager
import os         # Para trabajar con rutas de archivos
import re         # Para validar el formato de fecha en calcular_saldos(hasta)
import datetime   # Para timestamps ISO en actividades (creado/actualizado/registrado)

from logutil import log  # logutil no importa nada del proyecto: sin riesgo de import circular


# =============================================================================
# CONFIGURACIÓN: Ruta del archivo de base de datos
# =============================================================================
#
# __file__ es una variable especial de Python que contiene la ruta de este
# archivo (database.py). Usamos eso para construir la ruta absoluta al
# archivo .db, de forma que funcione sin importar desde qué carpeta se ejecute.
#
DB_PATH = os.path.join(os.path.dirname(__file__), 'fondo.db')

# Nombre legacy (pre rename 2026-07). Ver _migrar_nombre_db_si_hace_falta().
_DB_PATH_LEGACY = os.path.join(os.path.dirname(__file__), 'gastos.db')


def _migrar_nombre_db_si_hace_falta():
    """
    Red de seguridad del rename de la base 2026-07 (gastos.db → fondo.db).

    En el flujo normal el rename ya se hizo a mano en cada entorno (dev y
    prod) antes de desplegar este cambio de código, así que en la práctica
    esta función es un NO-OP: ya existe fondo.db y no hace nada.

    Solo actúa si un entorno todavía no pasó por el rename manual: si existe
    el archivo viejo (gastos.db) pero NO el nuevo (fondo.db), lo renombra acá
    mismo, a nivel de módulo, ANTES de que cualquier conectar() abra la DB.

    JAMÁS pisa un fondo.db existente: si los dos archivos están presentes a
    la vez, no toca nada — solo deja un AVISO en el log para que se note y
    se resuelva a mano cuál es la DB vigente.
    """
    existe_nueva  = os.path.isfile(DB_PATH)
    existe_legacy = os.path.isfile(_DB_PATH_LEGACY)

    if existe_nueva and existe_legacy:
        log(f"AVISO: existen {os.path.basename(DB_PATH)} y {os.path.basename(_DB_PATH_LEGACY)} "
            f"a la vez — no se renombra nada automáticamente. Resolver a mano cuál es la DB vigente.")
        return

    if existe_legacy and not existe_nueva:
        os.rename(_DB_PATH_LEGACY, DB_PATH)
        # Nota: "->" en ASCII, no "→" — log() usa print() y en producción el
        # stdout redirigido por NSSM cae al codec cp1252 (no UTF-8 completo);
        # cp1252 sí tiene el em-dash "—" (ya usado en otros logs) pero NO la
        # flecha unicode, que rompería con UnicodeEncodeError.
        log(f"OK: DB renombrada automáticamente {os.path.basename(_DB_PATH_LEGACY)} -> "
            f"{os.path.basename(DB_PATH)} (fallback de seguridad del rename 2026-07).")


_migrar_nombre_db_si_hace_falta()


# =============================================================================
# FUNCIÓN: conectar()
# Propósito: Abre (o crea) la conexión con el archivo de base de datos.
# =============================================================================
#
# Cada vez que necesitamos hablar con la BD, abrimos una conexión,
# hacemos lo que necesitamos, y la cerramos. Es como abrir y cerrar
# un archivo de texto: no lo dejás abierto todo el tiempo.
#
def conectar():
    conn = sqlite3.connect(DB_PATH, detect_types=sqlite3.PARSE_DECLTYPES)

    # row_factory = sqlite3.Row hace que cada fila devuelta sea como un
    # diccionario: podés acceder a las columnas por nombre en vez de por índice.
    # En vez de fila[2], podés escribir fila['descripcion']. Más legible.
    conn.row_factory = sqlite3.Row

    return conn


@contextmanager
def _conexion(conn=None):
    """
    Conexión para UNA operación de escritura.
      conn=None → abre propia, commit al salir, cierra.
      conn dada → la usa tal cual, SIN commit ni cierre: la transacción es de
                  quien llama (importar Excel: entran todas las filas o ninguna).
    """
    if conn is not None:
        yield conn
        return
    propia = conectar()
    try:
        yield propia
        propia.commit()
    finally:
        propia.close()


# =============================================================================
# FUNCIÓN: inicializar_db()
# Propósito: Crea la tabla si no existe. Se llama una sola vez al iniciar.
# =============================================================================
#
# ESTRUCTURA DE LA TABLA movimientos:
#   id          → clave primaria autoincremental (identificador único)
#   fecha       → texto con formato 'YYYY-MM-DD'
#   descripcion → descripción libre del movimiento
#   persona     → quién hizo el movimiento: 'elias' o 'mari'
#   moneda      → en qué moneda: 'ars' (pesos) o 'usd' (dólares)
#   tipo        → 'ingreso' (suma al saldo) o 'gasto' (resta al saldo)
#   monto       → valor numérico, siempre positivo
#
def inicializar_db():
    conn = conectar()
    cursor = conn.cursor()

    cursor.execute('''
        CREATE TABLE IF NOT EXISTS movimientos (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            fecha           TEXT    NOT NULL,
            descripcion     TEXT    NOT NULL,
            persona         TEXT    NOT NULL,
            moneda          TEXT    NOT NULL,
            tipo            TEXT    NOT NULL,
            monto           REAL    NOT NULL,
            factor_aplicado REAL    DEFAULT NULL
        )
    ''')

    # Agregar columnas nuevas si no existen (para bases de datos ya existentes)
    # monto_usd: equivalente del movimiento en dólares, guardado al insertar/editar.
    # cotizacion_usd_aplicada: cotización ARS→USD usada al calcular monto_usd.
    #                          NULL para movimientos en USD (no hay conversión).
    # personal: 0 = movimiento del FONDO FAMILIAR (todo lo que existía hasta
    #           2026-09), 1 = cuenta personal de `persona`. El DEFAULT 0 hace
    #           que las filas viejas queden en el fondo sin backfill.
    #           NUNCA lleva factor_aplicado: un sueldo siempre entra al fondo
    #           (lo que el factor deja afuera se DERIVA, no se guarda — ver
    #           calcular_saldos_personales()).
    for columna, definicion in [
        ('categoria', 'TEXT'), ('costo_envio', 'REAL'), ('factor_aplicado', 'REAL'),
        ('cuota_numero', 'INTEGER'), ('cuota_total', 'INTEGER'),
        ('monto_usd', 'REAL'), ('cotizacion_usd_aplicada', 'REAL'),
        ('personal', 'INTEGER NOT NULL DEFAULT 0'),
    ]:
        try:
            cursor.execute(f'ALTER TABLE movimientos ADD COLUMN {columna} {definicion}')
        except Exception:
            pass  # La columna ya existe, ignorar el error

    cursor.execute('''
        CREATE TABLE IF NOT EXISTS gastos_fijos (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            descripcion TEXT    NOT NULL,
            activo      INTEGER NOT NULL DEFAULT 1
        )
    ''')

    # Migración: si la tabla tiene el esquema viejo (con columna 'persona'), recrearla
    cols = [row[1] for row in cursor.execute('PRAGMA table_info(gastos_fijos)').fetchall()]
    if 'persona' in cols:
        cursor.execute('DROP TABLE gastos_fijos')
        cursor.execute('''
            CREATE TABLE gastos_fijos (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                descripcion TEXT    NOT NULL,
                activo      INTEGER NOT NULL DEFAULT 1
            )
        ''')

    # Agregar columnas de cuotas a gastos_fijos si no existen
    for columna, definicion in [
        ('es_cuota', 'INTEGER DEFAULT 0'),
        ('total_cuotas', 'INTEGER'),
        ('cuota_actual', 'INTEGER DEFAULT 0'),
    ]:
        try:
            cursor.execute(f'ALTER TABLE gastos_fijos ADD COLUMN {columna} {definicion}')
        except Exception:
            pass  # La columna ya existe, ignorar el error

    # -------------------------------------------------------------------
    # Tabla actividades: tareas del hogar recurrentes (módulo Calendario).
    # Capa de datos pura: acá NO se calculan próximas fechas ni estados,
    # eso vive en app.py. Esta tabla solo guarda la definición de la tarea.
    # -------------------------------------------------------------------
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS actividades (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            nombre          TEXT    NOT NULL,
            area            TEXT    NOT NULL DEFAULT 'hogar',
            responsable     TEXT    NOT NULL DEFAULT 'familia',
            recurrente      INTEGER NOT NULL DEFAULT 1,
            intervalo_n     INTEGER,
            intervalo_u     TEXT,
            ultima          TEXT,
            proxima_manual  TEXT,
            avisar          INTEGER NOT NULL DEFAULT 1,
            lead_dias       INTEGER NOT NULL DEFAULT 14,
            uso_nota        TEXT    DEFAULT '',
            terminada       INTEGER NOT NULL DEFAULT 0,
            creado          TEXT,
            actualizado     TEXT
        )
    ''')

    # Tabla actividades_historial: registro de cada vez que se completó una actividad.
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS actividades_historial (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            actividad_id    INTEGER NOT NULL,
            fecha_hecha     TEXT    NOT NULL,
            registrado      TEXT
        )
    ''')

    # -------------------------------------------------------------------
    # Tabla lactancia_partidas: banco de leche materna (módulo Lactancia).
    # Una fila = una partida (bolsa de freezer o toma de heladera).
    # Capa de datos pura: acá NO se calculan vencimientos ni estados
    # (disponible / vence pronto / vencida), eso vive en app.py (_lac_*).
    # Las partidas cerradas (motivo_cierre no NULL) quedan en esta misma
    # tabla como historial: no hay tabla aparte.
    # -------------------------------------------------------------------
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS lactancia_partidas (
            id               INTEGER PRIMARY KEY AUTOINCREMENT,
            ubicacion        TEXT    NOT NULL,
            cargada          TEXT    NOT NULL,
            fecha_extraccion TEXT    NOT NULL,
            hora_extraccion  TEXT,
            volumen_ml       INTEGER NOT NULL,
            motivo_cierre    TEXT,
            fecha_cierre     TEXT,
            notas            TEXT    DEFAULT '',
            origen_id        INTEGER,
            actualizado      TEXT
        )
    ''')
    # ubicacion: 'freezer' | 'heladera'.
    # cargada: timestamp ISO del servidor al insertar, INMUTABLE. Solo
    #          auditoría — el vencimiento (ambas ubicaciones) se calcula
    #          desde fecha/hora de EXTRACCIÓN (issue #48).
    # hora_extraccion: 'HH:MM' (desempata FIFO; en heladera no se muestra).
    # motivo_cierre: NULL (abierta) | 'usada' | 'descartada' | 'trasladada'.
    # origen_id: en una heladera cerrada por traslado ('trasladada'), id de la
    #            partida de freezer que nació de la combinación (N heladeras
    #            → 1 freezer). Permite deshacer la combinación completa. En una
    #            FREEZER cerrada por traslado (bajada a descongelar), id de la
    #            heladera 'descongelada' que nació de ella (1 → 1, mismo undo).

    # Migración: columnas nuevas para bases ya existentes.
    #  tipo: 'fresca' (extracción directa a heladera) | 'congelada' (agregado
    #        de freezer, nace de combinar) | 'descongelada' (bajada del freezer
    #        a la heladera para descongelar). Base de KPIs y del vencimiento (la
    #        descongelada corre desde que se baja, no desde la extracción).
    #  consumido_ml: ml que León realmente tomó de la bolsa (solo 'usada';
    #        NULL = se asume que se consumió todo). Base del desperdicio.
    #  en_jardin: 1 si la bolsita está guardada en el freezer del JARDÍN maternal
    #        (back up por si algún día va menos leche). Sigue en el freezer y
    #        sigue contando como stock: lo único que cambia es que no la tenés
    #        en casa. NO es un cierre — la bolsita está viva y abierta — por eso
    #        es columna propia y no un motivo_cierre.
    for columna, definicion in [('tipo', 'TEXT'), ('consumido_ml', 'INTEGER'),
                                ('en_jardin', 'INTEGER DEFAULT 0')]:
        try:
            cursor.execute(f'ALTER TABLE lactancia_partidas ADD COLUMN {columna} {definicion}')
        except Exception:
            pass  # La columna ya existe, ignorar el error
    # Backfill del tipo en filas viejas (previas a esta columna): toda partida
    # de freezer es un agregado 'congelada'; toda partida de heladera nació de
    # una extracción directa 'fresca' (la descongelada es nueva, no hay viejas).
    cursor.execute(
        "UPDATE lactancia_partidas SET tipo = "
        "CASE WHEN ubicacion = 'freezer' THEN 'congelada' ELSE 'fresca' END "
        "WHERE tipo IS NULL"
    )

    # -------------------------------------------------------------------
    # Tabla rutina_ajustes: ajustes de horario del módulo Rutina.
    # Una fila = "el ítem X de la etapa Y empezó a los N minutos" en una
    # fecha concreta. Las definiciones de rutina (cadenas de ítems por
    # etapa) NO viven acá: son constantes JS en static/rutina.js; acá solo
    # se persisten los corrimientos para sincronizar ambos teléfonos.
    # -------------------------------------------------------------------
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS rutina_ajustes (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            fecha       TEXT    NOT NULL,
            etapa       TEXT    NOT NULL,
            item_id     TEXT    NOT NULL,
            inicio_min  INTEGER NOT NULL,
            actualizado TEXT,
            UNIQUE (fecha, etapa, item_id)
        )
    ''')
    # fecha: YYYY-MM-DD LOCAL del cliente (el teléfono define la fecha-clave).
    # etapa: 'actual' | 'tres' | 'guarderia'.
    # item_id: id del ítem editable ('siesta2', 't-noct1', 'gm-ext', ...).
    #          Los ids derivados de adultos vinculados a León (prefijos
    #          'mama-'/'papa-' que genera expandir() en el front) no son
    #          editables y NUNCA se persisten.
    # inicio_min: minutos desde 00:00, rango 0..2879 (las tomas nocturnas
    #             cruzan la medianoche: noche 19:35 + off 570 = 1745).
    # UNIQUE habilita el upsert (último ajuste gana).

    # -------------------------------------------------------------------
    # Tabla rutina_dur: duraciones ajustadas del módulo Rutina (estirar una
    # tarea desde su borde en la línea de tiempo, estilo Teams). Espejo de
    # rutina_ajustes pero para la DURACIÓN: una fila = "el ítem X de la
    # etapa Y dura N minutos" en una fecha concreta. "↺ Plan original"
    # las borra junto con los ajustes de inicio.
    # -------------------------------------------------------------------
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS rutina_dur (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            fecha       TEXT    NOT NULL,
            etapa       TEXT    NOT NULL,
            item_id     TEXT    NOT NULL,
            dur_min     INTEGER NOT NULL,
            actualizado TEXT,
            UNIQUE (fecha, etapa, item_id)
        )
    ''')

    # -------------------------------------------------------------------
    # Tabla rutina_tareas: tareas AÑADIDAS por el usuario al módulo Rutina
    # (botón "＋ Añadir tarea" del modo edición). Horario fijo (no entran
    # en la cascada). fecha = '' → permanente (todos los días de la etapa);
    # fecha = YYYY-MM-DD → solo ese día. Sentinela '' (no NULL) para que
    # los UNIQUE/queries no tengan casos especiales.
    # -------------------------------------------------------------------
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS rutina_tareas (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            etapa       TEXT    NOT NULL,
            usuario     TEXT    NOT NULL,
            titulo      TEXT    NOT NULL,
            emoji       TEXT    NOT NULL DEFAULT '',
            inicio_min  INTEGER NOT NULL,
            dur         INTEGER NOT NULL,
            fecha       TEXT    NOT NULL DEFAULT '',
            creado      TEXT
        )
    ''')
    # usuario: 'leon' | 'mama' | 'papa'. inicio_min: 0..1439. dur: minutos.

    # -------------------------------------------------------------------
    # Tabla rutina_ocultos: ítems QUITADOS de la rutina (botón ✕ del modo
    # edición). item_id puede ser un id del plan base ('siesta2'), un id
    # derivado de adulto ('mama-siesta1') o una tarea añadida ('c-12').
    # fecha = '' → quitado permanente; fecha = YYYY-MM-DD → solo ese día.
    # -------------------------------------------------------------------
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS rutina_ocultos (
            id       INTEGER PRIMARY KEY AUTOINCREMENT,
            etapa    TEXT    NOT NULL,
            item_id  TEXT    NOT NULL,
            fecha    TEXT    NOT NULL DEFAULT '',
            creado   TEXT,
            UNIQUE (etapa, item_id, fecha)
        )
    ''')

    # -------------------------------------------------------------------
    # Tabla rutina_miembros: la familia. Reemplaza los tres strings fijos
    # ('leon' | 'mama' | 'papa') que vivían hardcodeados en app.py y en
    # static/rutina.js. Ahora el usuario carga los miembros que quiera
    # desde el menú de /rutina.
    # -------------------------------------------------------------------
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS rutina_miembros (
            id               INTEGER PRIMARY KEY AUTOINCREMENT,
            nombre           TEXT    NOT NULL,
            rol              TEXT    NOT NULL,
            es_bebe          INTEGER NOT NULL DEFAULT 0,
            fecha_nacimiento TEXT    NOT NULL DEFAULT '',
            dibujo           TEXT    NOT NULL DEFAULT '',
            color_token      TEXT    NOT NULL DEFAULT '',
            ancla_min        INTEGER NOT NULL DEFAULT 390,
            orden            INTEGER NOT NULL DEFAULT 0,
            activo           INTEGER NOT NULL DEFAULT 1,
            creado           TEXT,
            actualizado      TEXT
        )
    ''')
    # rol: 'mama' | 'papa' | 'hijo' | 'otro'.
    # es_bebe: 1 → la rutina se GENERA sola desde las ventanas de sueño
    #          según la edad (static/rutina-sueno.js). 0 → solo actividades.
    # fecha_nacimiento: YYYY-MM-DD; '' = sin cargar (sin edad ni cumpleaños).
    #          Para un bebé es obligatoria: sin ella no hay ventana de sueño.
    # dibujo: clave de la librería de dibujos (PR3). '' = inicial del nombre.
    # color_token: nombre de var CSS sin el prefijo --color- ('persona-leon',
    #          'persona-mari', 'persona-elias', 'rut-p4'..'rut-p8').
    # ancla_min: SOLO bebés. Minutos desde 00:00 de la primera toma del día
    #          (la que ancla toda la rutina). 390 = 06:30.
    # activo: 0 = archivado. No se borra para no romper el histórico de
    #          rutina_ajustes/rutina_dur, que referencian ids de ítems
    #          derivados del miembro ('b<id>-siesta1').

    # Columnas agregadas después: quién acompaña a un bebé en sus tomas, y
    # cuántas tomas de madrugada mostrarle.
    # Antes era una regla escrita a mano en static/rutina.js ("las tomas de
    # León le ocupan la agenda a mamá"), que valía solo para esta familia y
    # solo mientras mamá no trabajara. Ahora es un dato de la ficha del bebé.
    # Es una columna y no una tabla puente porque es un atributo del miembro:
    # cardinalidad 0-3, siempre se lee junto al resto de la fila y nunca se
    # consulta sola. rutina_actividad_miembros no sirve acá: esa tabla es para
    # actividades CARGADAS, y las tomas son ítems GENERADOS ('b<id>-toma2')
    # que no tienen fila en ninguna tabla.
    for columna, definicion in [
        ('acompanan', "TEXT NOT NULL DEFAULT ''"),
        ('noct_n', 'INTEGER NOT NULL DEFAULT -1'),
    ]:
        try:
            cursor.execute(f'ALTER TABLE rutina_miembros ADD COLUMN {columna} {definicion}')
        except Exception:
            pass  # La columna ya existe, ignorar el error
    # acompanan: ids de miembros separados por coma ('2' o '2,3'). '' = nadie.
    #          Solo tiene sentido con es_bebe = 1; en el resto se fuerza ''.
    # noct_n:  cuántas tomas de madrugada mostrarle a ESTE bebé. -1 = las que
    #          sugiere la tabla de ventanas de sueño para su edad (el default).
    #          Existe porque lo esperable es un RANGO, no un número: a los 3
    #          meses la tabla dice 1-2 y hay bebés que piden tres. Se toca con
    #          el "− 2 +" de la franja Madrugada. Solo aplica con es_bebe = 1.

    # -------------------------------------------------------------------
    # Tabla rutina_actividades: actividades cargadas por el usuario, con su
    # frecuencia. Reemplaza rutina_tareas (que queda sin uso tras la
    # migración) y las agendas de adultos hardcodeadas en static/rutina.js.
    # La frecuencia se resuelve en tres capas combinables: días de la
    # semana → meses → rango de fechas (opcionalmente anual), menos los
    # recesos de rutina_pausas.
    # -------------------------------------------------------------------
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS rutina_actividades (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            miembro_id  INTEGER NOT NULL,
            titulo      TEXT    NOT NULL,
            dibujo      TEXT    NOT NULL DEFAULT '',
            inicio_min  INTEGER NOT NULL,
            dur_min     INTEGER NOT NULL,
            dias        TEXT    NOT NULL DEFAULT '1111111',
            meses       TEXT    NOT NULL DEFAULT '111111111111',
            desde       TEXT    NOT NULL DEFAULT '',
            hasta       TEXT    NOT NULL DEFAULT '',
            anual       INTEGER NOT NULL DEFAULT 0,
            nota        TEXT    NOT NULL DEFAULT '',
            activo      INTEGER NOT NULL DEFAULT 1,
            creado      TEXT,
            actualizado TEXT
        )
    ''')
    # miembro_id: dueño de la actividad (da el color y la línea de tiempo
    #          principal). Los participantes extra van en la tabla puente.
    # inicio_min: 0..1439. dur_min: 5..720.
    # dias:  7 chars '0'/'1', LUNES primero: L M X J V S D. '1111100' = L a V.
    # meses: 12 chars '0'/'1', enero primero.
    # desde/hasta: YYYY-MM-DD; '' = sin límite por ese lado.
    # anual: 1 → de desde/hasta se comparan SOLO día y mes, así "escuela del
    #          1/3 al 15/12" revive sola cada año sin recargarla.

    # -------------------------------------------------------------------
    # Tabla rutina_actividad_miembros: participantes extra de una actividad.
    # Ej.: "Teta" pertenece al bebé y suma a mamá → aparece en las dos
    # líneas de tiempo. El dueño (rutina_actividades.miembro_id) NO se
    # repite acá.
    # -------------------------------------------------------------------
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS rutina_actividad_miembros (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            actividad_id INTEGER NOT NULL,
            miembro_id   INTEGER NOT NULL,
            UNIQUE (actividad_id, miembro_id)
        )
    ''')

    # -------------------------------------------------------------------
    # Tabla rutina_pausas: recesos de una actividad (sub-rangos donde NO
    # va). Resuelve las vacaciones de invierno dentro del ciclo lectivo:
    # "escuela pausada del 15/7 al 26/7, todos los años".
    # Para faltar UN día suelto (feriado) se usa rutina_ocultos con fecha.
    # -------------------------------------------------------------------
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS rutina_pausas (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            actividad_id INTEGER NOT NULL,
            desde        TEXT    NOT NULL,
            hasta        TEXT    NOT NULL,
            anual        INTEGER NOT NULL DEFAULT 0,
            motivo       TEXT    NOT NULL DEFAULT ''
        )
    ''')

    # -------------------------------------------------------------------
    # Tabla rutina_pendientes: la lista de TAREAS del módulo Rutina (los
    # mandados del día: "ir a la verdulería", "preparar la mochila").
    #
    # ⚠ NO confundir con rutina_tareas, que es OTRA COSA y sigue viva:
    # aquellas son las tareas sueltas CON HORARIO que se agregan a la línea
    # de tiempo desde "✎ Editar". Estas no tienen hora, no se dibujan en la
    # rutina y se tildan cuando están hechas. La UI llama "Tareas" a ESTA
    # tabla; el nombre interno es `pendientes` para no pisar la anterior.
    # -------------------------------------------------------------------
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS rutina_pendientes (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            titulo      TEXT    NOT NULL,
            dibujo      TEXT    NOT NULL DEFAULT '',
            repite      INTEGER NOT NULL DEFAULT 0,
            dias        TEXT    NOT NULL DEFAULT '0000000',
            fecha       TEXT    NOT NULL DEFAULT '',
            desde       TEXT    NOT NULL DEFAULT '',
            hasta       TEXT    NOT NULL DEFAULT '',
            activo      INTEGER NOT NULL DEFAULT 1,
            creado      TEXT,
            actualizado TEXT
        )
    ''')
    # repite: 0 = tarea suelta (vale `fecha`), 1 = repetitiva (vale `dias`).
    # dias:  7 chars '0'/'1', LUNES primero, igual que rutina_actividades.
    #        Con repite = 0 queda '0000000'.
    # fecha: YYYY-MM-DD, solo con repite = 0. Con repite = 1 queda ''.
    # desde: fecha de ALTA, no es opcional. Sin ella, una tarea cargada el
    #        jueves figuraría como "no hecha" el lunes de la misma semana
    #        (el selector L-D deja mirar atrás) y el barrido de vencidas le
    #        inventaría ocurrencias que nunca existieron.
    # hasta: '' = abierta. Sin UI todavía; existe para archivar sin borrar.
    # Sin miembro_id: a diferencia de una actividad, una tarea no tiene
    #        dueño, tiene cero o más responsables (tabla puente de abajo).
    #        Cero responsables = tarea de la casa, la ve todo el mundo.

    cursor.execute('''
        CREATE TABLE IF NOT EXISTS rutina_pendiente_miembros (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            pendiente_id INTEGER NOT NULL,
            miembro_id   INTEGER NOT NULL,
            UNIQUE (pendiente_id, miembro_id)
        )
    ''')

    # -------------------------------------------------------------------
    # Tabla rutina_pendientes_hechas: una fila por OCURRENCIA cerrada.
    # `fecha` es el día que la tarea VENCÍA, no el día en que se tildó (eso
    # va en `hecha_en`): así el arrastre y el barrido hablan el mismo
    # idioma. El UNIQUE es lo que hace idempotente el tildado.
    # auto = 1 → la cerró el barrido por vencimiento, no una persona.
    # -------------------------------------------------------------------
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS rutina_pendientes_hechas (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            pendiente_id INTEGER NOT NULL,
            fecha        TEXT    NOT NULL,
            auto         INTEGER NOT NULL DEFAULT 0,
            hecha_en     TEXT,
            UNIQUE (pendiente_id, fecha)
        )
    ''')
    cursor.execute('''
        CREATE INDEX IF NOT EXISTS ix_pend_hechas_fecha
        ON rutina_pendientes_hechas (fecha)
    ''')

    # -------------------------------------------------------------------
    # Tabla push_suscripciones: a QUÉ NAVEGADORES avisarle.
    #
    # UNA FILA = UN NAVEGADOR, NO UNA PERSONA. El `endpoint` que devuelve
    # el navegador al suscribirse es la URL del buzón que abrió el servicio
    # de push (FCM, Mozilla, Apple) para ESE navegador en ESE dispositivo:
    # es único y no se repite, por eso es la PRIMARY KEY. De ahí se sigue
    # todo lo demás: si Mari entra en el Android de Elías, el endpoint es el
    # mismo de siempre y el alta PISA `persona`/`user_email` — el dueño del
    # buzón pasa a ser la última sesión que lo usó. Es lo correcto: quien
    # mire ese teléfono va a ver la notificación, sea de quien sea.
    #
    # p256dh / auth: las dos claves que el navegador genera para que el
    # servidor pueda CIFRAR el contenido del aviso (el servicio de push no
    # puede leerlo). Sin ellas el endpoint no sirve para nada.
    #
    # user_agent: recortado a 300 caracteres al guardar (ver
    # guardar_suscripcion_push). Es para poder distinguir un teléfono de
    # otro cuando haya que mirar por qué uno dejó de recibir avisos.
    #
    # NO HAY `ultimo_ok` NI CONTADOR DE FALLOS, y no es un olvido: esta
    # tabla entra en el dump lógico que hashea _hash_datos_db() (app.py)
    # para decidir si el día tuvo cambios que backupear. Un campo que se
    # reescriba en cada envío haría que el hash cambie todos los días y el
    # detector de backups quedaría inútil (backup diario falso, para
    # siempre). Misma razón por la que `creada` NO se refresca en el alta
    # repetida y por la que el upsert lleva WHERE.
    # -------------------------------------------------------------------
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS push_suscripciones (
            endpoint   TEXT PRIMARY KEY,
            p256dh     TEXT NOT NULL,
            auth       TEXT NOT NULL,
            persona    TEXT NOT NULL DEFAULT '',
            user_email TEXT NOT NULL DEFAULT '',
            user_agent TEXT NOT NULL DEFAULT '',
            creada     TEXT
        )
    ''')

    conn.commit()   # Confirma los cambios (como un "guardar")
    conn.close()    # Cierra la conexión


# =============================================================================
# FUNCIÓN: calcular_saldos()
# Propósito: Calcula los 4 saldos dinámicamente desde los movimientos.
# =============================================================================
#
# Los saldos NO están guardados en la BD. Se calculan siempre sumando los
# ingresos y restando los gastos de cada combinación persona/moneda.
#
# SQL equivalente (simplificado para elias/ars):
#   SELECT SUM(monto) FROM movimientos
#   WHERE persona='elias' AND moneda='ars' AND tipo='ingreso'
#
# Pero en vez de hacer 8 queries, hacemos una sola con GROUP BY y SUM
# condicional usando CASE WHEN. Más eficiente.
#
# Retorna: diccionario con las 4 claves originales + 4 totales en USD:
#   { 'elias_ars': float, 'elias_usd': float, 'mari_ars': float, 'mari_usd': float,
#     'elias_total_usd': float, 'mari_total_usd': float,
#     'ars_total_usd':   float, 'usd_total_usd':  float }
#
# Los totales en USD se calculan sumando la columna monto_usd (guardada al
# insertar/editar cada movimiento), por lo que reflejan la cotización histórica
# real al momento del movimiento y no dependen de la cotización actual.
# Se exponen dos agrupamientos:
#   - por persona: {elias_total_usd, mari_total_usd}
#   - por moneda origen: {ars_total_usd, usd_total_usd}
#     (útil para el gauge Total de la página de inicio).
#
def calcular_saldos(hasta=None):
    conn = conectar()
    cursor = conn.cursor()

    # Filtro opcional "saldos hasta una fecha" (inclusive). 'fecha' es TEXT
    # YYYY-MM-DD: la comparación de strings ISO ordena cronológicamente bien,
    # sin necesidad de parseo. hasta=None → sin filtro: agrega TODA la tabla
    # (comportamiento original intacto).
    # NOTA: filtro_fecha es un literal fijo (no dato de usuario); el valor
    # 'hasta' viaja por '?' parametrizado, así que no hay riesgo de inyección.
    # El fondo familiar son SOLO las filas con personal = 0. Las de la cuenta
    # personal de cada uno (personal = 1) no lo tocan nunca: por eso el filtro
    # es fijo y no un parámetro. Los saldos personales tienen su propia
    # función (calcular_saldos_personales), que además deriva el resto del
    # sueldo que el factor deja afuera del fondo.
    filtro_fecha = 'WHERE personal = 0'
    params = []
    if hasta and re.match(r'^\d{4}-\d{2}-\d{2}$', hasta):
        filtro_fecha += ' AND fecha <= ?'
        params = [hasta]

    # Query 1: saldos por persona y moneda en moneda nativa (interfaz original).
    # Para ingresos de categoría "sueldo" se usa el factor_aplicado guardado en la fila.
    # Si factor_aplicado es NULL (movimientos viejos sin factor), se usa el monto completo.
    cursor.execute(f'''
        SELECT persona,
               moneda,
               SUM(CASE
                       WHEN tipo = 'ingreso' AND LOWER(COALESCE(categoria, '')) = 'sueldo'
                            AND factor_aplicado IS NOT NULL
                           THEN monto * factor_aplicado
                       WHEN tipo = 'ingreso'
                           THEN monto
                       ELSE 0
                   END) AS ingresos,
               SUM(CASE WHEN tipo = 'gasto' THEN monto + COALESCE(costo_envio, 0) ELSE 0 END) AS gastos
        FROM movimientos
        {filtro_fecha}
        GROUP BY persona, moneda
    ''', params)
    filas = cursor.fetchall()

    # Query 2: saldos acumulados en USD agrupados por persona Y moneda.
    # Si monto_usd es NULL (pendiente de backfill), se ignora esa fila en el SUM.
    # Se replica el mismo criterio de factor_aplicado para sueldos.
    # El costo_envio se prorratea: costo_envio * (monto_usd / monto).
    cursor.execute(f'''
        SELECT persona,
               moneda,
               SUM(CASE
                       WHEN tipo = 'ingreso' AND LOWER(COALESCE(categoria, '')) = 'sueldo'
                            AND factor_aplicado IS NOT NULL
                           THEN COALESCE(monto_usd, 0) * factor_aplicado
                       WHEN tipo = 'ingreso'
                           THEN COALESCE(monto_usd, 0)
                       ELSE 0
                   END) AS ingresos_usd,
               SUM(CASE WHEN tipo = 'gasto'
                           THEN COALESCE(monto_usd, 0)
                                + (COALESCE(costo_envio, 0) *
                                   CASE WHEN monto > 0 AND monto_usd IS NOT NULL
                                        THEN monto_usd / monto ELSE 0 END)
                       ELSE 0
                   END) AS gastos_usd
        FROM movimientos
        {filtro_fecha}
        GROUP BY persona, moneda
    ''', params)
    filas_usd = cursor.fetchall()

    conn.close()

    # Inicializamos los saldos en 0 (por si no hay movimientos aún)
    saldos = {
        'elias_ars':       0.0,
        'elias_usd':       0.0,
        'mari_ars':        0.0,
        'mari_usd':        0.0,
        'elias_total_usd': 0.0,
        'mari_total_usd':  0.0,
        'ars_total_usd':   0.0,  # suma de monto_usd de movimientos en ARS (gauge Total)
        'usd_total_usd':   0.0,  # suma de monto_usd de movimientos en USD (gauge Total)
    }

    for fila in filas:
        clave = f"{fila['persona']}_{fila['moneda']}"
        if clave in saldos:
            # saldo = ingresos acumulados - gastos acumulados
            saldos[clave] = fila['ingresos'] - fila['gastos']

    for fila in filas_usd:
        saldo_usd = (fila['ingresos_usd'] or 0.0) - (fila['gastos_usd'] or 0.0)

        clave_persona = f"{fila['persona']}_total_usd"
        if clave_persona in saldos:
            saldos[clave_persona] += saldo_usd

        clave_moneda = f"{fila['moneda']}_total_usd"
        if clave_moneda in saldos:
            saldos[clave_moneda] += saldo_usd

    return saldos


# =============================================================================
# FUNCIÓN: obtener_movimientos(persona, moneda, pagina, por_pagina)
# Propósito: Trae los movimientos, con filtros opcionales y paginación.
# =============================================================================
#
# Si pagina=None devuelve todos los registros (útil para /resumen).
# Si pagina es un entero devuelve la página solicitada.
#
# Retorna: (lista_de_filas, total_de_registros)
#
def obtener_movimientos(persona=None, moneda=None, pagina=None, por_pagina=20, mes=None, limite=None,
                        ambito='fondo'):
    """
    `ambito` decide de qué bolsillo se leen los movimientos:
      - 'fondo'    (default) → solo el fondo familiar (personal = 0). Es el
                    comportamiento de siempre: ninguna llamada existente cambia.
      - 'personal' → solo la cuenta personal (personal = 1). Combinar con
                    `persona` para ver la de uno solo.
      - 'todos'    → sin filtro (hoy nadie lo usa; queda para reportes).
    """
    conn = conectar()

    condiciones = []
    parametros  = []

    if ambito == 'fondo':
        condiciones.append('personal = 0')
    elif ambito == 'personal':
        condiciones.append('personal = 1')
    elif ambito != 'todos':
        raise ValueError(f"ambito inválido: {ambito}")

    if persona:
        condiciones.append('persona = ?')
        parametros.append(persona)

    if moneda:
        condiciones.append('moneda = ?')
        parametros.append(moneda)

    if mes:
        condiciones.append("strftime('%Y-%m', fecha) = ?")
        parametros.append(mes)

    where = ('WHERE ' + ' AND '.join(condiciones)) if condiciones else ''

    # Total de registros para calcular páginas
    total = conn.execute(
        f'SELECT COUNT(*) FROM movimientos {where}', parametros
    ).fetchone()[0]

    query = f'''
        SELECT id, fecha, descripcion, persona, moneda, tipo, monto, categoria, costo_envio, factor_aplicado, cuota_numero, cuota_total, monto_usd, cotizacion_usd_aplicada, personal
        FROM movimientos
        {where}
        ORDER BY fecha DESC, id DESC
    '''

    if limite is not None:
        query += f' LIMIT {int(limite)}'
    elif pagina is not None and por_pagina:
        offset = (pagina - 1) * por_pagina
        query += f' LIMIT {por_pagina} OFFSET {offset}'

    movimientos = conn.execute(query, parametros).fetchall()
    conn.close()
    return movimientos, total


# =============================================================================
# FUNCIÓN: agregar_movimiento(fecha, descripcion, persona, moneda, tipo, monto)
# Propósito: Inserta un nuevo movimiento en la base de datos.
# =============================================================================
#
# SQL equivalente:
#   INSERT INTO movimientos (fecha, descripcion, persona, moneda, tipo, monto)
#   VALUES ('2024-03-15', 'Sueldo', 'elias', 'ars', 'ingreso', 500000.0)
#
def agregar_movimiento(fecha, descripcion, persona, moneda, tipo, monto, categoria=None, costo_envio=None, factor_aplicado=None, cuota_numero=None, cuota_total=None, monto_usd=None, cotizacion_usd_aplicada=None, personal=0, conn=None):
    """
    Inserta un nuevo movimiento en la base de datos.

    Los parámetros monto_usd y cotizacion_usd_aplicada se calculan en app.py
    antes de llamar a esta función (ver lógica en /agregar y /editar).
      - Si moneda=='usd' → monto_usd=monto, cotizacion_usd_aplicada=None.
      - Si moneda=='ars' → monto_usd=monto/cotizacion, cotizacion_usd_aplicada=cotizacion.

    personal: 0 = fondo familiar (default, comportamiento de siempre),
              1 = cuenta personal de `persona`. La validación de qué combina
              con qué (un personal nunca lleva factor ni cuotas) vive en app.py.

    conn: transacción ajena (ver _conexion).
    """
    with _conexion(conn) as c:
        return c.execute('''
            INSERT INTO movimientos (fecha, descripcion, persona, moneda, tipo, monto, categoria, costo_envio, factor_aplicado, cuota_numero, cuota_total, monto_usd, cotizacion_usd_aplicada, personal)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ''', (fecha, descripcion, persona, moneda, tipo, monto, categoria, costo_envio, factor_aplicado, cuota_numero, cuota_total, monto_usd, cotizacion_usd_aplicada, 1 if personal else 0)).lastrowid
    # Los ? se reemplazan en orden con los valores de la tupla.
    # Esto evita SQL Injection: nunca armar el string SQL con format() o +


def existe_movimiento_igual(fecha, descripcion, persona, moneda, tipo, monto, personal, conn=None):
    """True si ya hay un movimiento con los mismos datos en el mismo bolsillo."""
    with _conexion(conn) as c:
        return c.execute('''
            SELECT 1 FROM movimientos
            WHERE fecha = ? AND LOWER(descripcion) = LOWER(?) AND persona = ?
              AND moneda = ? AND tipo = ? AND ABS(monto - ?) < 0.005 AND personal = ?
            LIMIT 1
        ''', (fecha, descripcion, persona, moneda, tipo, monto, 1 if personal else 0)).fetchone() is not None


# =============================================================================
# FUNCIÓN: eliminar_movimiento(id)
# Propósito: Elimina un movimiento de la base de datos por su ID.
# =============================================================================
#
# SQL equivalente:
#   DELETE FROM movimientos WHERE id = 5
#
# ATENCIÓN: DELETE sin WHERE borraría TODA la tabla. El WHERE es crítico.
#
def eliminar_movimiento(id):
    conn = conectar()
    cursor = conn.cursor()

    cursor.execute('DELETE FROM movimientos WHERE id = ?', (id,))

    conn.commit()
    conn.close()


# =============================================================================
# FUNCIÓN: obtener_movimiento(id)
# Propósito: Devuelve un único movimiento por su ID (para el formulario editar).
# =============================================================================

def obtener_movimiento(id):
    conn = conectar()
    cursor = conn.cursor()

    cursor.execute('SELECT * FROM movimientos WHERE id = ?', (id,))
    mov = cursor.fetchone()

    conn.close()
    return mov


# =============================================================================
# FUNCIÓN: editar_movimiento(id, fecha, descripcion, persona, moneda, tipo, monto)
# Propósito: Actualiza todos los campos de un movimiento existente.
# =============================================================================
#
# SQL equivalente:
#   UPDATE movimientos SET fecha=?, descripcion=?, ... WHERE id=?
#

def editar_movimiento(id, fecha, descripcion, persona, moneda, tipo, monto, categoria=None, costo_envio=None, monto_usd=None, cotizacion_usd_aplicada=None, personal=None):
    """
    Actualiza un movimiento existente. Recalcula siempre monto_usd y
    cotizacion_usd_aplicada según la moneda/monto nuevos (pasados por app.py).

    personal=None (default) NO toca la columna: un formulario viejo que no
    manda el campo deja el movimiento donde estaba. Con 0/1 lo mueve de
    bolsillo (del fondo a la cuenta personal y viceversa).
    """
    conn = conectar()
    cursor = conn.cursor()

    if personal is None:
        cursor.execute('''
            UPDATE movimientos
            SET fecha=?, descripcion=?, persona=?, moneda=?, tipo=?, monto=?, categoria=?, costo_envio=?, monto_usd=?, cotizacion_usd_aplicada=?
            WHERE id=?
        ''', (fecha, descripcion, persona, moneda, tipo, monto, categoria, costo_envio, monto_usd, cotizacion_usd_aplicada, id))
    else:
        cursor.execute('''
            UPDATE movimientos
            SET fecha=?, descripcion=?, persona=?, moneda=?, tipo=?, monto=?, categoria=?, costo_envio=?, monto_usd=?, cotizacion_usd_aplicada=?, personal=?
            WHERE id=?
        ''', (fecha, descripcion, persona, moneda, tipo, monto, categoria, costo_envio, monto_usd, cotizacion_usd_aplicada, 1 if personal else 0, id))

    conn.commit()
    conn.close()


# =============================================================================
# FUNCIONES: Categorizar gastos en lote (popup "Categorizar" de /gastos)
# =============================================================================
#
# "Sin categoría" son tres cosas en la base: NULL, texto vacío y el 'No Definido'
# que pone el formulario. La expresión las junta en una sola. Es un literal fijo
# (no lleva datos de usuario), por eso se puede interpolar en el SQL.
#
# Las tres funciones miran SOLO gastos del fondo familiar (personal = 0).
_SQL_CATEGORIA_EFECTIVA = "COALESCE(NULLIF(TRIM(categoria), ''), 'No Definido')"


def obtener_gastos_sin_categoria():
    """Todos los gastos del fondo sin categoría, de cualquier fecha."""
    conn = conectar()
    filas = conn.execute(f'''
        SELECT id, fecha, descripcion, moneda, monto
        FROM movimientos
        WHERE personal = 0 AND tipo = 'gasto'
          AND {_SQL_CATEGORIA_EFECTIVA} = 'No Definido'
        ORDER BY fecha DESC, id DESC
    ''').fetchall()
    conn.close()
    return filas


def obtener_historial_categorias():
    """Cuántas veces se usó cada categoría con cada descripción (para sugerir)."""
    conn = conectar()
    filas = conn.execute(f'''
        SELECT descripcion, categoria, COUNT(*) AS veces
        FROM movimientos
        WHERE personal = 0 AND tipo = 'gasto'
          AND {_SQL_CATEGORIA_EFECTIVA} != 'No Definido'
        GROUP BY descripcion, categoria
    ''').fetchall()
    conn.close()
    return filas


def categorizar_movimientos(ids, categoria, anterior):
    """
    Pone `categoria` a los gastos del fondo `ids` que HOY están en `anterior`
    ('No Definido' incluye NULL y vacío). Devuelve los ids que cambió.

    El filtro por `anterior` es para no pisar lo que la otra persona haya
    categorizado mientras el popup estaba abierto, y sirve igual para deshacer
    (categoria='No Definido', anterior=la que se había puesto).

    Toca UNA columna. No pasa por editar_movimiento a propósito: monto_usd y
    cotizacion_usd_aplicada tienen que quedar como estaban.
    """
    if not ids:
        return []
    marcas = ','.join('?' * len(ids))
    conn = conectar()
    try:
        filas = conn.execute(f'''
            UPDATE movimientos
            SET categoria = ?
            WHERE id IN ({marcas})
              AND personal = 0 AND tipo = 'gasto'
              AND {_SQL_CATEGORIA_EFECTIVA} = ?
            RETURNING id
        ''', [categoria, *ids, anterior]).fetchall()
        conn.commit()
        return sorted(fila[0] for fila in filas)
    finally:
        conn.close()


# =============================================================================
# FUNCIONES: Cuenta personal (módulo Personal)
# =============================================================================
#
# La cuenta personal de cada uno se alimenta de DOS fuentes:
#
#   1. Movimientos cargados con el checkbox "Personal" tildado
#      (personal = 1). Plata que entra o sale de su bolsillo y NO toca el
#      fondo familiar.
#
#   2. El RESTO DEL SUELDO. Un sueldo siempre entra al fondo (no se puede
#      cargar un sueldo personal), pero el fondo se queda con
#      `monto * factor_aplicado`; el resto — `monto * (1 - factor_aplicado)` —
#      es plata de esa persona. NO se guarda como fila: se DERIVA acá.
#
#      Por qué derivado y no una segunda fila: la regla del proyecto es que
#      los saldos nunca se almacenan. Editar el sueldo actualiza las dos
#      cuentas solo, borrarlo lo saca de las dos, y el `factor_aplicado` que
#      ya está congelado en la fila hace que cambiar el factor en Settings no
#      reescriba la historia. Con una fila espejo habría que mantener a mano
#      una cascada de alta/edición/borrado y convivir con filas huérfanas.
#
#      Se excluyen los factores fuera de [0, 1): con factor = 1 el fondo se
#      queda con todo y el resto es cero (no hay nada que mostrar).


def calcular_saldos_personales(persona, hasta=None):
    """
    Saldos de la cuenta personal de UNA persona.

    Retorna `{'ars', 'usd', 'total_usd'}`. `total_usd` usa el `monto_usd`
    congelado en cada fila (cotización del día de carga), igual que los
    saldos del fondo — no revalúa a la cotización de hoy.

    `hasta='YYYY-MM-DD'` limita a los movimientos de esa fecha o anteriores.
    """
    conn = conectar()
    cursor = conn.cursor()

    filtro_fecha = ''
    extra = []
    if hasta and re.match(r'^\d{4}-\d{2}-\d{2}$', hasta):
        filtro_fecha = 'AND fecha <= ?'
        extra = [hasta]

    # ── Fuente 1: lo cargado como personal ────────────────────────────────
    # Mismo criterio que calcular_saldos() para gastos y prorrateo de envío.
    # Sin rama de sueldo: un movimiento personal nunca lleva factor_aplicado.
    cursor.execute(f'''
        SELECT moneda,
               SUM(CASE WHEN tipo = 'ingreso' THEN monto ELSE 0 END) AS ingresos,
               SUM(CASE WHEN tipo = 'gasto'
                        THEN monto + COALESCE(costo_envio, 0) ELSE 0 END) AS gastos,
               SUM(CASE WHEN tipo = 'ingreso'
                        THEN COALESCE(monto_usd, 0) ELSE 0 END) AS ingresos_usd,
               SUM(CASE WHEN tipo = 'gasto'
                        THEN COALESCE(monto_usd, 0)
                             + (COALESCE(costo_envio, 0) *
                                CASE WHEN monto > 0 AND monto_usd IS NOT NULL
                                     THEN monto_usd / monto ELSE 0 END)
                        ELSE 0 END) AS gastos_usd
        FROM movimientos
        WHERE personal = 1 AND persona = ? {filtro_fecha}
        GROUP BY moneda
    ''', [persona] + extra)
    filas = cursor.fetchall()

    # ── Fuente 2: el resto del sueldo que el factor deja fuera del fondo ──
    cursor.execute(f'''
        SELECT moneda,
               SUM(monto * (1 - factor_aplicado))                 AS resto,
               SUM(COALESCE(monto_usd, 0) * (1 - factor_aplicado)) AS resto_usd
        FROM movimientos
        WHERE personal = 0 AND persona = ?
          AND tipo = 'ingreso'
          AND LOWER(COALESCE(categoria, '')) = 'sueldo'
          AND factor_aplicado IS NOT NULL
          AND factor_aplicado >= 0 AND factor_aplicado < 1
          {filtro_fecha}
        GROUP BY moneda
    ''', [persona] + extra)
    filas_sueldo = cursor.fetchall()

    conn.close()

    saldos = {'ars': 0.0, 'usd': 0.0, 'total_usd': 0.0}

    for fila in filas:
        if fila['moneda'] in ('ars', 'usd'):
            saldos[fila['moneda']] += (fila['ingresos'] or 0.0) - (fila['gastos'] or 0.0)
        saldos['total_usd'] += (fila['ingresos_usd'] or 0.0) - (fila['gastos_usd'] or 0.0)

    for fila in filas_sueldo:
        if fila['moneda'] in ('ars', 'usd'):
            saldos[fila['moneda']] += (fila['resto'] or 0.0)
        saldos['total_usd'] += (fila['resto_usd'] or 0.0)

    return saldos


def obtener_sueldos_resto(persona, mes=None, limite=None):
    """
    Los sueldos del FONDO de una persona que dejaron un resto personal, con
    ese resto ya calculado por fila (`resto`, `resto_usd`).

    Materia prima de las filas sintéticas que el módulo Personal muestra en
    la lista de movimientos: no son filas reales, no se editan ni se borran
    desde ahí (se toca el sueldo, en Gastos). `id` es el del sueldo real.
    """
    conn = conectar()

    condiciones = ["personal = 0", "persona = ?", "tipo = 'ingreso'",
                   "LOWER(COALESCE(categoria, '')) = 'sueldo'",
                   "factor_aplicado IS NOT NULL",
                   "factor_aplicado >= 0", "factor_aplicado < 1"]
    parametros = [persona]

    if mes:
        condiciones.append("strftime('%Y-%m', fecha) = ?")
        parametros.append(mes)

    query = f'''
        SELECT id, fecha, descripcion, persona, moneda, monto, factor_aplicado,
               monto_usd, cotizacion_usd_aplicada,
               monto * (1 - factor_aplicado)                  AS resto,
               COALESCE(monto_usd, 0) * (1 - factor_aplicado) AS resto_usd
        FROM movimientos
        WHERE {' AND '.join(condiciones)}
        ORDER BY fecha DESC, id DESC
    '''
    if limite is not None:
        query += f' LIMIT {int(limite)}'

    filas = conn.execute(query, parametros).fetchall()
    conn.close()
    return filas


# =============================================================================
# FUNCIONES: Gastos Fijos (movimientos recurrentes esperados cada mes)
# =============================================================================

def obtener_gastos_fijos(solo_activos=True):
    conn = conectar()
    if solo_activos:
        filas = conn.execute(
            'SELECT * FROM gastos_fijos WHERE activo = 1 ORDER BY descripcion'
        ).fetchall()
    else:
        filas = conn.execute(
            'SELECT * FROM gastos_fijos ORDER BY activo DESC, descripcion'
        ).fetchall()
    conn.close()
    return filas


def agregar_gasto_fijo(descripcion):
    conn = conectar()
    cursor = conn.cursor()
    cursor.execute(
        'INSERT INTO gastos_fijos (descripcion) VALUES (?)',
        (descripcion,)
    )
    conn.commit()
    nuevo_id = cursor.lastrowid
    conn.close()
    return nuevo_id


def editar_gasto_fijo(id, descripcion, activo):
    conn = conectar()
    conn.execute(
        'UPDATE gastos_fijos SET descripcion=?, activo=? WHERE id=?',
        (descripcion, activo, id)
    )
    conn.commit()
    conn.close()


def eliminar_gasto_fijo(id):
    conn = conectar()
    conn.execute('DELETE FROM gastos_fijos WHERE id = ?', (id,))
    conn.commit()
    conn.close()


def agregar_gasto_fijo_cuotas(descripcion, total_cuotas, conn=None):
    """Crea un gasto fijo de tipo cuota (es_cuota=1), con cuota_actual=1."""
    with _conexion(conn) as c:
        return c.execute(
            'INSERT INTO gastos_fijos (descripcion, activo, es_cuota, total_cuotas, cuota_actual) VALUES (?, 1, 1, ?, 1)',
            (descripcion, total_cuotas)
        ).lastrowid


def obtener_gasto_fijo_por_descripcion(descripcion, conn=None):
    """Retorna el gasto fijo activo que coincide con la descripción (case-insensitive), o None."""
    with _conexion(conn) as c:
        return c.execute(
            'SELECT * FROM gastos_fijos WHERE LOWER(descripcion) = LOWER(?) AND activo = 1 LIMIT 1',
            (descripcion,)
        ).fetchone()


def avanzar_cuota(fijo_id, conn=None):
    """Incrementa cuota_actual del gasto fijo. Si llega a total_cuotas, lo elimina."""
    with _conexion(conn) as c:
        fijo = c.execute('SELECT * FROM gastos_fijos WHERE id = ?', (fijo_id,)).fetchone()
        if not fijo:
            return None
        nuevo_actual = (fijo['cuota_actual'] or 0) + 1
        if nuevo_actual >= fijo['total_cuotas']:
            c.execute('DELETE FROM gastos_fijos WHERE id = ?', (fijo_id,))
        else:
            c.execute('UPDATE gastos_fijos SET cuota_actual = ? WHERE id = ?', (nuevo_actual, fijo_id))
        return nuevo_actual


def verificar_gastos_fijos(mes):
    """
    Para cada gasto fijo activo, busca si existe un movimiento en el mes dado
    con categoria='Fijo' y descripción coincidente (case-insensitive).
    Retorna lista de dicts con {id, descripcion, encontrado, monto, persona, moneda}.
    """
    conn = conectar()
    fijos = conn.execute(
        'SELECT * FROM gastos_fijos WHERE activo = 1 ORDER BY descripcion'
    ).fetchall()

    resultado = []
    for fijo in fijos:
        es_cuota = fijo['es_cuota'] if fijo['es_cuota'] else 0
        if es_cuota:
            # Para cuotas: buscar cualquier movimiento con esa descripción y cuota_numero en el mes
            mov = conn.execute('''
                SELECT monto, persona, moneda FROM movimientos
                WHERE LOWER(descripcion) = LOWER(?)
                  AND cuota_numero IS NOT NULL
                  AND personal = 0
                  AND strftime('%Y-%m', fecha) = ?
                LIMIT 1
            ''', (fijo['descripcion'], mes)).fetchone()
        else:
            mov = conn.execute('''
                SELECT monto, persona, moneda FROM movimientos
                WHERE LOWER(categoria) = 'fijo'
                  AND LOWER(descripcion) = LOWER(?)
                  AND personal = 0
                  AND strftime('%Y-%m', fecha) = ?
                LIMIT 1
            ''', (fijo['descripcion'], mes)).fetchone()

        resultado.append({
            'id':           fijo['id'],
            'descripcion':  fijo['descripcion'],
            'encontrado':   mov is not None,
            'monto':        float(mov['monto']) if mov else None,
            'persona':      mov['persona'] if mov else None,
            'moneda':       mov['moneda'] if mov else None,
            'es_cuota':     es_cuota,
            'cuota_actual': fijo['cuota_actual'] if fijo['cuota_actual'] else 0,
            'total_cuotas': fijo['total_cuotas'],
        })

    conn.close()
    return resultado


# =============================================================================
# FUNCIONES: Actividades (tareas del hogar recurrentes, módulo Calendario)
# =============================================================================
#
# Capa de datos PURA: estas funciones no calculan próximas fechas ni estados
# (vencida, próxima, al día). Eso vive en app.py. Acá solo se guarda/lee/
# actualiza la definición de la actividad y su historial de completadas.
#

def _ahora_iso():
    """Timestamp ISO 8601 (sin microsegundos) para creado/actualizado/registrado."""
    return datetime.datetime.now().isoformat(timespec='seconds')


def obtener_actividades(incluir_terminadas=True):
    """Devuelve todas las actividades ordenadas por nombre."""
    conn = conectar()
    if incluir_terminadas:
        filas = conn.execute(
            'SELECT * FROM actividades ORDER BY nombre'
        ).fetchall()
    else:
        filas = conn.execute(
            'SELECT * FROM actividades WHERE terminada = 0 ORDER BY nombre'
        ).fetchall()
    conn.close()
    return filas


def obtener_actividad(actividad_id):
    """Devuelve una actividad por su id, o None si no existe."""
    conn = conectar()
    fila = conn.execute(
        'SELECT * FROM actividades WHERE id = ?', (actividad_id,)
    ).fetchone()
    conn.close()
    return fila


def agregar_actividad(nombre, area, responsable, recurrente, intervalo_n, intervalo_u,
                       ultima, proxima_manual, avisar, lead_dias, uso_nota):
    """Inserta una nueva actividad. Setea creado y actualizado al momento actual."""
    conn = conectar()
    cursor = conn.cursor()
    ahora = _ahora_iso()
    cursor.execute('''
        INSERT INTO actividades (
            nombre, area, responsable, recurrente, intervalo_n, intervalo_u,
            ultima, proxima_manual, avisar, lead_dias, uso_nota,
            terminada, creado, actualizado
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
    ''', (nombre, area, responsable, recurrente, intervalo_n, intervalo_u,
          ultima, proxima_manual, avisar, lead_dias, uso_nota, ahora, ahora))
    conn.commit()
    nuevo_id = cursor.lastrowid
    conn.close()
    return nuevo_id


def editar_actividad(actividad_id, nombre, area, responsable, recurrente, intervalo_n,
                      intervalo_u, ultima, proxima_manual, avisar, lead_dias, uso_nota):
    """Actualiza todos los campos editables de una actividad. Refresca actualizado."""
    conn = conectar()
    conn.execute('''
        UPDATE actividades
        SET nombre=?, area=?, responsable=?, recurrente=?, intervalo_n=?, intervalo_u=?,
            ultima=?, proxima_manual=?, avisar=?, lead_dias=?, uso_nota=?, actualizado=?
        WHERE id=?
    ''', (nombre, area, responsable, recurrente, intervalo_n, intervalo_u,
          ultima, proxima_manual, avisar, lead_dias, uso_nota, _ahora_iso(), actividad_id))
    conn.commit()
    conn.close()


def completar_actividad(actividad_id, fecha_hecha, repetir, intervalo_n=None, intervalo_u=None):
    """
    Marca una actividad como completada en fecha_hecha.

    Pasos:
      1. Inserta fila en actividades_historial (actividad_id, fecha_hecha, registrado=ahora).
      2. Actualiza la actividad: ultima=fecha_hecha, proxima_manual=NULL, actualizado=ahora.
      3. Si repetir=True: terminada=0, recurrente=1. Si vinieron intervalo_n/intervalo_u,
         los actualiza también (permite cambiar la frecuencia al completar).
      4. Si repetir=False: terminada=1 (se archiva, no vuelve a aparecer como pendiente).
    """
    conn = conectar()
    cursor = conn.cursor()
    ahora = _ahora_iso()

    cursor.execute('''
        INSERT INTO actividades_historial (actividad_id, fecha_hecha, registrado)
        VALUES (?, ?, ?)
    ''', (actividad_id, fecha_hecha, ahora))

    cursor.execute('''
        UPDATE actividades
        SET ultima=?, proxima_manual=NULL, actualizado=?
        WHERE id=?
    ''', (fecha_hecha, ahora, actividad_id))

    if repetir:
        if intervalo_n is not None and intervalo_u is not None:
            cursor.execute('''
                UPDATE actividades
                SET terminada=0, recurrente=1, intervalo_n=?, intervalo_u=?, actualizado=?
                WHERE id=?
            ''', (intervalo_n, intervalo_u, ahora, actividad_id))
        else:
            cursor.execute('''
                UPDATE actividades
                SET terminada=0, recurrente=1, actualizado=?
                WHERE id=?
            ''', (ahora, actividad_id))
    else:
        cursor.execute('''
            UPDATE actividades
            SET terminada=1, actualizado=?
            WHERE id=?
        ''', (ahora, actividad_id))

    conn.commit()
    conn.close()


def reactivar_actividad(actividad_id):
    """Reactiva una actividad archivada (terminada=0). Refresca actualizado."""
    conn = conectar()
    conn.execute('''
        UPDATE actividades SET terminada=0, actualizado=? WHERE id=?
    ''', (_ahora_iso(), actividad_id))
    conn.commit()
    conn.close()


def eliminar_actividad(actividad_id):
    """Elimina la actividad y todas sus filas de historial."""
    conn = conectar()
    conn.execute('DELETE FROM actividades_historial WHERE actividad_id = ?', (actividad_id,))
    conn.execute('DELETE FROM actividades WHERE id = ?', (actividad_id,))
    conn.commit()
    conn.close()


def obtener_historial(actividad_id=None):
    """
    Devuelve el historial de completadas, ordenado por fecha_hecha DESC.
    Si actividad_id es None, devuelve el historial de todas las actividades.
    """
    conn = conectar()
    if actividad_id is None:
        filas = conn.execute(
            'SELECT * FROM actividades_historial ORDER BY fecha_hecha DESC'
        ).fetchall()
    else:
        filas = conn.execute(
            'SELECT * FROM actividades_historial WHERE actividad_id = ? ORDER BY fecha_hecha DESC',
            (actividad_id,)
        ).fetchall()
    conn.close()
    return filas


# =============================================================================
# FUNCIONES: Partidas de leche (banco de leche, módulo Lactancia)
# =============================================================================
#
# Capa de datos PURA: estas funciones no calculan vencimientos ni estados
# (disponible, vence pronto, vencida). Eso vive en app.py (helpers _lac_*).
# Acá solo se guarda/lee/actualiza cada partida. Las cerradas (motivo_cierre
# no NULL) son el historial: viven en la misma tabla.
#

def obtener_partidas_lactancia(ubicacion=None):
    """Devuelve todas las partidas (orden crudo por fecha_extraccion, id).
    El orden FIFO definitivo (por vencimiento calculado) lo arma app.py."""
    conn = conectar()
    if ubicacion is None:
        filas = conn.execute(
            'SELECT * FROM lactancia_partidas ORDER BY fecha_extraccion, id'
        ).fetchall()
    else:
        filas = conn.execute(
            'SELECT * FROM lactancia_partidas WHERE ubicacion = ? ORDER BY fecha_extraccion, id',
            (ubicacion,)
        ).fetchall()
    conn.close()
    return filas


def obtener_partida_lactancia(partida_id):
    """Devuelve una partida por su id, o None si no existe."""
    conn = conectar()
    fila = conn.execute(
        'SELECT * FROM lactancia_partidas WHERE id = ?', (partida_id,)
    ).fetchone()
    conn.close()
    return fila


def agregar_partida_lactancia(ubicacion, fecha_extraccion, hora_extraccion, volumen_ml,
                              notas='', origen_id=None, tipo='fresca'):
    """Inserta una partida nueva y devuelve su id.

    `cargada` se setea SIEMPRE acá con el timestamp real del servidor (nunca
    viene del caller) y no se mueve jamás. Es solo auditoría: el vencimiento
    se calcula desde fecha/hora de extracción (issue #48).

    `tipo` por defecto 'fresca' porque toda alta es una extracción directa a
    la heladera; las 'congelada'/'descongelada' las crean combinar/bajar."""
    conn = conectar()
    cursor = conn.cursor()
    ahora = _ahora_iso()
    cursor.execute('''
        INSERT INTO lactancia_partidas (
            ubicacion, tipo, cargada, fecha_extraccion, hora_extraccion,
            volumen_ml, notas, origen_id, actualizado
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
    ''', (ubicacion, tipo, ahora, fecha_extraccion, hora_extraccion, volumen_ml,
          notas, origen_id, ahora))
    conn.commit()
    nuevo_id = cursor.lastrowid
    conn.close()
    return nuevo_id


def editar_partida_lactancia(partida_id, fecha_extraccion, hora_extraccion, volumen_ml, notas):
    """Actualiza los campos editables de una partida. NO toca `ubicacion` ni
    `cargada` (el traspaso de ubicación es trasladar_partida_lactancia)."""
    conn = conectar()
    conn.execute('''
        UPDATE lactancia_partidas
        SET fecha_extraccion=?, hora_extraccion=?, volumen_ml=?, notas=?, actualizado=?
        WHERE id=?
    ''', (fecha_extraccion, hora_extraccion, volumen_ml, notas, _ahora_iso(), partida_id))
    conn.commit()
    conn.close()


def marcar_jardin_lactancia(partida_id, en_jardin):
    """Marca (o desmarca) una bolsita como back up en el freezer del jardín.

    No es un cierre: la bolsita sigue abierta, en el freezer y contando como
    stock. Lo único que cambia es DÓNDE está guardada. La validación (que sea de
    freezer y esté abierta) vive en app.py, como con el resto de las mutaciones."""
    conn = conectar()
    conn.execute(
        'UPDATE lactancia_partidas SET en_jardin = ?, actualizado = ? WHERE id = ?',
        (1 if en_jardin else 0, _ahora_iso(), partida_id)
    )
    conn.commit()
    conn.close()


def cerrar_partida_lactancia(partida_id, motivo, fecha_cierre, notas=None, consumido_ml=None):
    """Cierra una partida como 'usada' o 'descartada' (la saca del stock sin
    borrarla). El cierre por traslado va por combinar/bajar.

    consumido_ml: ml que León realmente tomó de la bolsa (solo tiene sentido
    en 'usada'). NULL = no se anotó → se asume que se consumió todo. Se setea
    SIEMPRE (a NULL si no viene) para que un re-cierre no arrastre un valor
    viejo. `notas` se actualiza solo si viene (None = no tocar)."""
    conn = conectar()
    sets = ['motivo_cierre=?', 'fecha_cierre=?', 'consumido_ml=?', 'actualizado=?']
    args = [motivo, fecha_cierre, consumido_ml, _ahora_iso()]
    if notas is not None:
        sets.append('notas=?')
        args.append(notas)
    args.append(partida_id)
    conn.execute(f"UPDATE lactancia_partidas SET {', '.join(sets)} WHERE id=?", args)
    conn.commit()
    conn.close()


def combinar_partidas_lactancia(ids, fecha_extraccion, hora_extraccion, volumen_ml,
                                fecha_cierre):
    """
    Freeza en bloque: N partidas de heladera → 1 partida nueva de freezer.

    Pasos (una sola conexión/commit, operación atómica):
      1. Inserta la partida de freezer (volumen combinado, fecha/hora de
         extracción más vieja — las calcula el caller —, cargada=ahora).
      2. Cierra cada heladera de origen: motivo_cierre='trasladada',
         fecha_cierre, y origen_id = id de la partida nueva (el vínculo que
         permite deshacer la combinación completa).
    Devuelve el id de la partida nueva de freezer.
    """
    conn = conectar()
    cursor = conn.cursor()
    ahora = _ahora_iso()
    cursor.execute('''
        INSERT INTO lactancia_partidas (
            ubicacion, tipo, cargada, fecha_extraccion, hora_extraccion,
            volumen_ml, notas, origen_id, actualizado
        )
        VALUES ('freezer', 'congelada', ?, ?, ?, ?, '', NULL, ?)
    ''', (ahora, fecha_extraccion, hora_extraccion, volumen_ml, ahora))
    nuevo_id = cursor.lastrowid
    for partida_id in ids:
        cursor.execute('''
            UPDATE lactancia_partidas
            SET motivo_cierre='trasladada', fecha_cierre=?, origen_id=?, actualizado=?
            WHERE id=?
        ''', (fecha_cierre, nuevo_id, ahora, partida_id))
    conn.commit()
    conn.close()
    return nuevo_id


def bajar_partida_lactancia(freezer_id, fecha_cierre):
    """
    Baja una bolsa del FREEZER a la HELADERA para descongelar (el paso previo
    a que León se la lleve al jardín). Es el inverso de combinar, 1 → 1:

      1. Inserta una partida nueva de heladera tipo='descongelada', con el
         mismo volumen y datos de extracción de la bolsa de freezer. Su
         `cargada`=ahora es la base del vencimiento (la leche descongelada
         corre desde que se baja, no desde la extracción — la calcula app.py).
      2. Cierra la de freezer: motivo_cierre='trasladada', fecha_cierre y
         origen_id = id de la nueva heladera (el vínculo que permite deshacer
         la bajada con reabrir, mismo mecanismo que la combinación).

    Devuelve el id de la partida nueva de heladera. Operación atómica.
    """
    conn = conectar()
    try:
        cursor = conn.cursor()
        f = cursor.execute(
            'SELECT ubicacion, motivo_cierre, fecha_extraccion, hora_extraccion, '
            'volumen_ml, notas, en_jardin FROM lactancia_partidas WHERE id = ?', (freezer_id,)
        ).fetchone()
        if f is None:
            raise ValueError('La partida no existe.')
        if f['ubicacion'] != 'freezer':
            raise ValueError('Solo se pueden bajar bolsas del freezer.')
        if f['motivo_cierre'] is not None:
            raise ValueError('Esa bolsa ya no está en el freezer.')
        ahora = _ahora_iso()
        # La marca del jardín viaja con la leche: si el back up estaba allá y lo
        # descongelaron allá, la bolsita nueva sigue estando en el jardín. Si en
        # realidad volvió a casa, se destilda con el mismo botón.
        cursor.execute('''
            INSERT INTO lactancia_partidas (
                ubicacion, tipo, cargada, fecha_extraccion, hora_extraccion,
                volumen_ml, notas, origen_id, actualizado, en_jardin
            )
            VALUES ('heladera', 'descongelada', ?, ?, ?, ?, ?, NULL, ?, ?)
        ''', (ahora, f['fecha_extraccion'], f['hora_extraccion'],
              f['volumen_ml'], f['notas'], ahora, f['en_jardin'] or 0))
        nueva_id = cursor.lastrowid
        cursor.execute('''
            UPDATE lactancia_partidas
            SET motivo_cierre='trasladada', fecha_cierre=?, origen_id=?, actualizado=?
            WHERE id=?
        ''', (fecha_cierre, nueva_id, ahora, freezer_id))
        conn.commit()
        return nueva_id
    finally:
        conn.close()


def reabrir_partida_lactancia(partida_id):
    """
    Deshace el cierre de una partida (motivo_cierre=NULL, fecha_cierre=NULL).

    'usada'/'descartada': reabre esa partida y listo. 'trasladada' (freezada
    en una combinación): deshace la combinación COMPLETA — borra la partida
    de freezer hija (this.origen_id) y reabre TODAS las heladeras de esa
    combinación — pero solo si la hija sigue abierta: si ya se cerró (se usó
    o descartó), lanza ValueError y no toca nada. Si la hija fue eliminada a
    mano, reabre solo esta partida. Todo en una sola conexión/commit.
    """
    conn = conectar()
    try:
        cursor = conn.cursor()
        fila = cursor.execute(
            'SELECT motivo_cierre, origen_id FROM lactancia_partidas WHERE id = ?',
            (partida_id,)
        ).fetchone()
        if fila is None:
            raise ValueError('La partida no existe.')
        ahora = _ahora_iso()

        if fila['motivo_cierre'] == 'trasladada' and fila['origen_id']:
            hija = cursor.execute(
                'SELECT id, motivo_cierre FROM lactancia_partidas WHERE id = ?',
                (fila['origen_id'],)
            ).fetchone()
            if hija is not None:
                if hija['motivo_cierre'] is not None:
                    raise ValueError('No se puede reabrir: la partida freezada con esta leche ya se cerró.')
                cursor.execute('DELETE FROM lactancia_partidas WHERE id = ?', (hija['id'],))
                cursor.execute('''
                    UPDATE lactancia_partidas
                    SET motivo_cierre=NULL, fecha_cierre=NULL, origen_id=NULL, actualizado=?
                    WHERE origen_id=? AND motivo_cierre='trasladada'
                ''', (ahora, hija['id']))
                conn.commit()
                return

        cursor.execute('''
            UPDATE lactancia_partidas
            SET motivo_cierre=NULL, fecha_cierre=NULL, origen_id=NULL, actualizado=?
            WHERE id=?
        ''', (ahora, partida_id))
        conn.commit()
    finally:
        conn.close()


def eliminar_partida_lactancia(partida_id):
    """Elimina la partida definitivamente (corrección de cargas erróneas)."""
    conn = conectar()
    conn.execute('DELETE FROM lactancia_partidas WHERE id = ?', (partida_id,))
    conn.commit()
    conn.close()


# =============================================================================
# FUNCIONES: Ajustes de rutina (módulo Rutina)
# =============================================================================
#
# Capa de datos PURA: la cascada de horarios (re-encadenar los ítems que
# siguen a un ajuste) se calcula en el front (static/rutina.js). Acá solo
# se guardan/leen los corrimientos por (fecha, etapa, item_id).
#

def obtener_ajustes_rutina(desde, hasta):
    """Devuelve los ajustes con fecha en [desde, hasta] (strings YYYY-MM-DD)."""
    conn = conectar()
    filas = conn.execute('''
        SELECT fecha, etapa, item_id, inicio_min
        FROM rutina_ajustes
        WHERE fecha BETWEEN ? AND ?
    ''', (desde, hasta)).fetchall()
    conn.close()
    return filas


def guardar_ajuste_rutina(fecha, etapa, item_id, inicio_min):
    """Inserta o pisa el ajuste de un ítem (último ajuste gana)."""
    conn = conectar()
    conn.execute('''
        INSERT INTO rutina_ajustes (fecha, etapa, item_id, inicio_min, actualizado)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT (fecha, etapa, item_id) DO UPDATE SET
            inicio_min  = excluded.inicio_min,
            actualizado = excluded.actualizado
    ''', (fecha, etapa, item_id, inicio_min, _ahora_iso()))
    conn.commit()
    conn.close()


def borrar_ajustes_rutina(fecha, etapa):
    """Borra todos los ajustes de inicio Y de duración de una fecha+etapa
    (botón "↺ Plan original")."""
    conn = conectar()
    conn.execute(
        'DELETE FROM rutina_ajustes WHERE fecha = ? AND etapa = ?',
        (fecha, etapa)
    )
    conn.execute(
        'DELETE FROM rutina_dur WHERE fecha = ? AND etapa = ?',
        (fecha, etapa)
    )
    conn.commit()
    conn.close()


def borrar_ajuste_rutina(fecha, etapa, item_id):
    """Borra el ajuste de inicio de UN ítem ("Soltar" del popover). En la
    rutina generada de un bebé la fila de rutina_ajustes es lo que clava el
    bloque donde lo soltaron; sin ella vuelve a encadenarse solo. La duración
    (rutina_dur) NO se toca: estirar un bloque y fijarlo son dos cosas
    distintas."""
    conn = conectar()
    conn.execute(
        'DELETE FROM rutina_ajustes WHERE fecha = ? AND etapa = ? AND item_id = ?',
        (fecha, etapa, item_id)
    )
    conn.commit()
    conn.close()


def obtener_duraciones_rutina(desde, hasta):
    """Duraciones ajustadas con fecha en [desde, hasta] (strings YYYY-MM-DD)."""
    conn = conectar()
    filas = conn.execute('''
        SELECT fecha, etapa, item_id, dur_min
        FROM rutina_dur
        WHERE fecha BETWEEN ? AND ?
    ''', (desde, hasta)).fetchall()
    conn.close()
    return filas


def guardar_duracion_rutina(fecha, etapa, item_id, dur_min):
    """Inserta o pisa la duración de un ítem (última gana)."""
    conn = conectar()
    conn.execute('''
        INSERT INTO rutina_dur (fecha, etapa, item_id, dur_min, actualizado)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT (fecha, etapa, item_id) DO UPDATE SET
            dur_min     = excluded.dur_min,
            actualizado = excluded.actualizado
    ''', (fecha, etapa, item_id, dur_min, _ahora_iso()))
    conn.commit()
    conn.close()


# --- Tareas añadidas y ocultas (modo edición de la rutina) -------------------
# Convención de fecha: '' = permanente (todos los días); YYYY-MM-DD = solo ese
# día. Las permanentes se devuelven siempre; las fechadas solo si caen en rango.

def obtener_tareas_rutina(desde, hasta):
    """Tareas añadidas: permanentes + las fechadas dentro de [desde, hasta]."""
    conn = conectar()
    filas = conn.execute('''
        SELECT id, etapa, usuario, titulo, emoji, inicio_min, dur, fecha
        FROM rutina_tareas
        WHERE fecha = '' OR fecha BETWEEN ? AND ?
        ORDER BY inicio_min
    ''', (desde, hasta)).fetchall()
    conn.close()
    return filas


def crear_tarea_rutina(etapa, usuario, titulo, emoji, inicio_min, dur, fecha):
    """Alta de tarea añadida. fecha '' = permanente. Devuelve el id nuevo."""
    conn = conectar()
    cur = conn.execute('''
        INSERT INTO rutina_tareas (etapa, usuario, titulo, emoji, inicio_min, dur, fecha, creado)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
    ''', (etapa, usuario, titulo, emoji, inicio_min, dur, fecha, _ahora_iso()))
    tarea_id = cur.lastrowid
    conn.commit()
    conn.close()
    return tarea_id


def borrar_tarea_rutina(tarea_id):
    """Baja definitiva de una tarea añadida (y sus ocultos/ajustes/duraciones
    'c-<id>')."""
    conn = conectar()
    conn.execute('DELETE FROM rutina_tareas WHERE id = ?', (tarea_id,))
    item_id = f'c-{tarea_id}'
    conn.execute('DELETE FROM rutina_ocultos WHERE item_id = ?', (item_id,))
    conn.execute('DELETE FROM rutina_ajustes WHERE item_id = ?', (item_id,))
    conn.execute('DELETE FROM rutina_dur WHERE item_id = ?', (item_id,))
    conn.commit()
    conn.close()


def obtener_ocultos_rutina(desde, hasta):
    """Ítems quitados: permanentes + los fechados dentro de [desde, hasta]."""
    conn = conectar()
    filas = conn.execute('''
        SELECT etapa, item_id, fecha
        FROM rutina_ocultos
        WHERE fecha = '' OR fecha BETWEEN ? AND ?
    ''', (desde, hasta)).fetchall()
    conn.close()
    return filas


def ocultar_item_rutina(etapa, item_id, fecha):
    """Marca un ítem como quitado (fecha '' = siempre). Idempotente."""
    conn = conectar()
    conn.execute('''
        INSERT INTO rutina_ocultos (etapa, item_id, fecha, creado)
        VALUES (?, ?, ?, ?)
        ON CONFLICT (etapa, item_id, fecha) DO NOTHING
    ''', (etapa, item_id, fecha, _ahora_iso()))
    conn.commit()
    conn.close()


def restaurar_item_rutina(etapa, item_id):
    """Restaura un ítem quitado: borra TODOS sus ocultos (permanente y fechados)."""
    conn = conectar()
    conn.execute(
        'DELETE FROM rutina_ocultos WHERE etapa = ? AND item_id = ?',
        (etapa, item_id)
    )
    conn.commit()
    conn.close()


# =============================================================================
# FUNCIONES: Miembros de la familia (módulo Rutina)
# =============================================================================
#
# Capa de datos PURA. La edad, el cumpleaños y la generación de la rutina del
# bebé (ventanas de sueño) se calculan fuera: la edad en app.py (_rut_edad) y
# la rutina generada en el front (static/rutina-sueno.js).
#
# Los ítems de la línea de tiempo derivan su id del miembro:
#   'b<miembro_id>-siesta1', 'b<miembro_id>-toma2'  → generados del bebé
#   'a<actividad_id>'                               → actividades cargadas
# Por eso al borrar un miembro hay que limpiar a mano ajustes/duraciones/
# ocultos con ese prefijo: no hay foreign keys declaradas en este esquema.
#

def obtener_miembros_rutina(incluir_inactivos=False):
    """Miembros de la familia ordenados por `orden` y luego por id."""
    conn = conectar()
    sql = '''
        SELECT id, nombre, rol, es_bebe, fecha_nacimiento, dibujo,
               color_token, ancla_min, acompanan, noct_n, orden, activo
        FROM rutina_miembros
    '''
    if not incluir_inactivos:
        sql += ' WHERE activo = 1'
    sql += ' ORDER BY orden, id'
    filas = conn.execute(sql).fetchall()
    conn.close()
    return filas


def crear_miembro_rutina(nombre, rol, es_bebe, fecha_nacimiento, dibujo,
                         color_token, ancla_min, acompanan=''):
    """Alta de miembro. Se ubica al final (orden = máximo + 1). Devuelve el id."""
    conn = conectar()
    fila = conn.execute(
        'SELECT COALESCE(MAX(orden), -1) + 1 AS sig FROM rutina_miembros'
    ).fetchone()
    ahora = _ahora_iso()
    cur = conn.execute('''
        INSERT INTO rutina_miembros
            (nombre, rol, es_bebe, fecha_nacimiento, dibujo, color_token,
             ancla_min, acompanan, orden, activo, creado, actualizado)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
    ''', (nombre, rol, es_bebe, fecha_nacimiento, dibujo, color_token,
          ancla_min, acompanan, fila['sig'], ahora, ahora))
    miembro_id = cur.lastrowid
    conn.commit()
    conn.close()
    return miembro_id


def editar_miembro_rutina(miembro_id, nombre, rol, es_bebe, fecha_nacimiento,
                          dibujo, color_token, ancla_min, acompanan, activo):
    """Pisa todos los campos editables de un miembro."""
    conn = conectar()
    conn.execute('''
        UPDATE rutina_miembros
        SET nombre = ?, rol = ?, es_bebe = ?, fecha_nacimiento = ?,
            dibujo = ?, color_token = ?, ancla_min = ?, acompanan = ?,
            activo = ?, actualizado = ?
        WHERE id = ?
    ''', (nombre, rol, es_bebe, fecha_nacimiento, dibujo, color_token,
          ancla_min, acompanan, activo, _ahora_iso(), miembro_id))
    conn.commit()
    conn.close()


def fijar_nocturnas_rutina(miembro_id, noct_n):
    """Cuántas tomas de madrugada mostrarle a un bebé. -1 = las que sugiere su
    edad. Va por su propia función y NO adentro de editar_miembro_rutina porque
    se toca desde otro lado (el "− 2 +" de la franja Madrugada, no el form de
    Familia): así el form no la pisa ni tiene que arrastrarla escondida."""
    conn = conectar()
    conn.execute(
        'UPDATE rutina_miembros SET noct_n = ?, actualizado = ? WHERE id = ?',
        (noct_n, _ahora_iso(), miembro_id)
    )
    conn.commit()
    conn.close()


def borrar_miembro_rutina(miembro_id):
    """Baja definitiva de un miembro: sus actividades, sus participaciones en
    actividades ajenas, y los ajustes/duraciones/ocultos de todos los ítems
    derivados (los del bebé 'b<id>-*' y los de sus actividades 'a<id>')."""
    conn = conectar()

    # Ítems de las actividades que este miembro poseía ('a<actividad_id>').
    filas = conn.execute(
        'SELECT id FROM rutina_actividades WHERE miembro_id = ?', (miembro_id,)
    ).fetchall()
    for fila in filas:
        item_id = f"a{fila['id']}"
        conn.execute('DELETE FROM rutina_ajustes WHERE item_id = ?', (item_id,))
        conn.execute('DELETE FROM rutina_dur     WHERE item_id = ?', (item_id,))
        conn.execute('DELETE FROM rutina_ocultos WHERE item_id = ?', (item_id,))
        conn.execute(
            'DELETE FROM rutina_pausas WHERE actividad_id = ?', (fila['id'],)
        )
        conn.execute(
            'DELETE FROM rutina_actividad_miembros WHERE actividad_id = ?',
            (fila['id'],)
        )
    conn.execute('DELETE FROM rutina_actividades WHERE miembro_id = ?', (miembro_id,))

    # Participaciones en actividades de otros.
    conn.execute(
        'DELETE FROM rutina_actividad_miembros WHERE miembro_id = ?', (miembro_id,)
    )

    # Ítems generados si era un bebé ('b<miembro_id>-siesta1', ...).
    # miembro_id es un entero, así que el patrón nunca trae comodines.
    prefijo = f'b{int(miembro_id)}-%'
    for tabla in ('rutina_ajustes', 'rutina_dur', 'rutina_ocultos'):
        conn.execute(f'DELETE FROM {tabla} WHERE item_id LIKE ?', (prefijo,))

    # Si acompañaba a algún bebé en las tomas, sacarlo de esa lista. Es una
    # columna de ids empaquetados, así que la limpieza es a mano — misma
    # razón que el resto de las cascadas de esta función.
    for fila in conn.execute(
        "SELECT id, acompanan FROM rutina_miembros WHERE acompanan != ''"
    ).fetchall():
        ids = [x for x in fila['acompanan'].split(',') if x.strip()]
        quedan = [x for x in ids if x.strip() != str(miembro_id)]
        if len(quedan) != len(ids):
            conn.execute('UPDATE rutina_miembros SET acompanan = ? WHERE id = ?',
                         (','.join(quedan), fila['id']))

    conn.execute('DELETE FROM rutina_miembros WHERE id = ?', (miembro_id,))
    conn.commit()
    conn.close()


# =============================================================================
# FUNCIONES: Actividades con frecuencia (módulo Rutina)
# =============================================================================
#
# Qué días cae cada actividad NO se resuelve acá: la regla (días de la semana →
# meses → rango/anual → recesos) vive en actividadAplica() de static/rutina.js,
# porque el que sabe qué día está mirando el usuario es el cliente. Acá se
# guardan los datos crudos: `dias` son 7 chars '0'/'1' con LUNES primero y
# `meses` son 12 con enero primero.

def obtener_actividades_rutina():
    """Actividades activas con sus participantes extra y sus recesos.
    Devuelve dicts (no sqlite3.Row) porque llevan listas anidadas."""
    conn = conectar()
    filas = conn.execute('''
        SELECT id, miembro_id, titulo, dibujo, inicio_min, dur_min,
               dias, meses, desde, hasta, anual, nota, activo
        FROM rutina_actividades
        WHERE activo = 1
        ORDER BY inicio_min, id
    ''').fetchall()

    participantes = {}
    for fila in conn.execute(
        'SELECT actividad_id, miembro_id FROM rutina_actividad_miembros'
    ).fetchall():
        participantes.setdefault(fila['actividad_id'], []).append(fila['miembro_id'])

    pausas = {}
    for fila in conn.execute(
        'SELECT id, actividad_id, desde, hasta, anual, motivo FROM rutina_pausas'
    ).fetchall():
        # El `id` va sí o sí: es lo que le permite al editor borrar UN receso
        # suelto sin tocar los demás de la misma actividad.
        pausas.setdefault(fila['actividad_id'], []).append({
            'id': fila['id'],
            'desde': fila['desde'], 'hasta': fila['hasta'],
            'anual': bool(fila['anual']), 'motivo': fila['motivo'],
        })

    salida = []
    for fila in filas:
        act = dict(fila)
        act['anual'] = bool(act['anual'])
        act['activo'] = bool(act['activo'])
        act['participantes'] = participantes.get(act['id'], [])
        act['pausas'] = pausas.get(act['id'], [])
        salida.append(act)
    conn.close()
    return salida


def _escribir_participantes(conn, actividad_id, participantes):
    """Reescribe la tabla puente de una actividad EN LA MISMA CONEXIÓN (borra
    lo que había y vuelve a insertar). El dueño no va acá: si viniera en la
    lista, la actividad saldría dos veces en su propia línea de tiempo."""
    conn.execute('DELETE FROM rutina_actividad_miembros WHERE actividad_id = ?',
                 (actividad_id,))
    for miembro_id in participantes or ():
        conn.execute('''
            INSERT INTO rutina_actividad_miembros (actividad_id, miembro_id)
            VALUES (?, ?) ON CONFLICT (actividad_id, miembro_id) DO NOTHING
        ''', (actividad_id, miembro_id))


def crear_actividad_rutina(miembro_id, titulo, dibujo, inicio_min, dur_min,
                           dias, meses, desde, hasta, anual, nota,
                           participantes=()):
    """Alta de actividad. Devuelve el id: el editor lo necesita para poder
    colgarle recesos sin recargar la página."""
    conn = conectar()
    ahora = _ahora_iso()
    cur = conn.execute('''
        INSERT INTO rutina_actividades
            (miembro_id, titulo, dibujo, inicio_min, dur_min, dias, meses,
             desde, hasta, anual, nota, activo, creado, actualizado)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
    ''', (miembro_id, titulo, dibujo, inicio_min, dur_min, dias, meses,
          desde, hasta, anual, nota, ahora, ahora))
    actividad_id = cur.lastrowid
    _escribir_participantes(conn, actividad_id, participantes)
    conn.commit()
    conn.close()
    return actividad_id


def editar_actividad_rutina(actividad_id, miembro_id, titulo, dibujo,
                            inicio_min, dur_min, dias, meses, desde, hasta,
                            anual, nota, participantes, activo):
    """Pisa todos los campos editables de una actividad, incluida la lista de
    con quién se comparte."""
    conn = conectar()
    conn.execute('''
        UPDATE rutina_actividades
        SET miembro_id = ?, titulo = ?, dibujo = ?, inicio_min = ?, dur_min = ?,
            dias = ?, meses = ?, desde = ?, hasta = ?, anual = ?, nota = ?,
            activo = ?, actualizado = ?
        WHERE id = ?
    ''', (miembro_id, titulo, dibujo, inicio_min, dur_min, dias, meses,
          desde, hasta, anual, nota, activo, _ahora_iso(), actividad_id))
    _escribir_participantes(conn, actividad_id, participantes)
    conn.commit()
    conn.close()


def borrar_actividad_rutina(actividad_id):
    """Baja definitiva de una actividad: sus recesos, sus participantes y los
    ajustes/duraciones/ocultos de su ítem ('a<id>'). La cascada es a mano
    porque este esquema no declara foreign keys — mismo criterio que
    borrar_miembro_rutina()."""
    conn = conectar()
    item_id = f'a{int(actividad_id)}'
    conn.execute('DELETE FROM rutina_ajustes WHERE item_id = ?', (item_id,))
    conn.execute('DELETE FROM rutina_dur     WHERE item_id = ?', (item_id,))
    conn.execute('DELETE FROM rutina_ocultos WHERE item_id = ?', (item_id,))
    conn.execute('DELETE FROM rutina_pausas WHERE actividad_id = ?', (actividad_id,))
    conn.execute(
        'DELETE FROM rutina_actividad_miembros WHERE actividad_id = ?',
        (actividad_id,)
    )
    conn.execute('DELETE FROM rutina_actividades WHERE id = ?', (actividad_id,))
    conn.commit()
    conn.close()


def actividad_rutina_existe(actividad_id):
    """True si la actividad existe (activa o no). Lo usan las rutas para
    validar el id antes de escribir un receso."""
    conn = conectar()
    fila = conn.execute(
        'SELECT 1 FROM rutina_actividades WHERE id = ?', (actividad_id,)
    ).fetchone()
    conn.close()
    return fila is not None


def crear_pausa_rutina(actividad_id, desde, hasta, anual, motivo):
    """Receso de una actividad (las vacaciones de invierno de la escuela).
    Para faltar UN día suelto está rutina_ocultos con fecha, que es otra cosa."""
    conn = conectar()
    cur = conn.execute('''
        INSERT INTO rutina_pausas (actividad_id, desde, hasta, anual, motivo)
        VALUES (?, ?, ?, ?, ?)
    ''', (actividad_id, desde, hasta, anual, motivo))
    pausa_id = cur.lastrowid
    conn.commit()
    conn.close()
    return pausa_id


def borrar_pausa_rutina(pausa_id):
    """Saca un receso suelto. No toca la actividad."""
    conn = conectar()
    conn.execute('DELETE FROM rutina_pausas WHERE id = ?', (pausa_id,))
    conn.commit()
    conn.close()


# =============================================================================
# FUNCIONES: Tareas (módulo Rutina)
# =============================================================================
#
# ⚠ Estas son las TAREAS de la UI, la tabla `rutina_pendientes`. Las funciones
# *_tarea_rutina() de más arriba son OTRA COSA (las tareas sueltas con horario
# de la línea de tiempo, tabla `rutina_tareas`). Ver el comentario del
# CREATE TABLE en crear_tablas().
#
# Igual que con las actividades, qué día cae cada tarea NO se resuelve acá: la
# regla vive en pendienteDebe() de static/rutina.js, porque el que sabe qué día
# está mirando el usuario es el cliente. La ÚNICA excepción es
# cerrar_pendientes_vencidas(), que escribe y por eso no puede depender de que
# alguien abra el navegador el día justo: ahí la regla está escrita de nuevo en
# Python. Si cambiás una, cambiá la otra.

def obtener_pendientes_rutina():
    """Tareas activas con sus responsables. Devuelve dicts (no sqlite3.Row)
    porque llevan una lista anidada."""
    conn = conectar()
    filas = conn.execute('''
        SELECT id, titulo, dibujo, repite, dias, fecha, desde, hasta, activo
        FROM rutina_pendientes
        WHERE activo = 1
        ORDER BY id
    ''').fetchall()

    responsables = {}
    for fila in conn.execute(
        'SELECT pendiente_id, miembro_id FROM rutina_pendiente_miembros'
    ).fetchall():
        responsables.setdefault(fila['pendiente_id'], []).append(fila['miembro_id'])

    salida = []
    for fila in filas:
        p = dict(fila)
        p['repite'] = bool(p['repite'])
        p['activo'] = bool(p['activo'])
        p['responsables'] = responsables.get(p['id'], [])
        salida.append(p)
    conn.close()
    return salida


def obtener_pendientes_hechas(desde, hasta):
    """Ocurrencias cerradas cuya FECHA DE VENCIMIENTO cae en [desde, hasta].

    ⚠ Quien llama tiene que pedir un día ANTES del primero que se va a mostrar:
    el arrastre necesita saber si la ocurrencia de ayer está cerrada. Lo hace
    _rut_payload() en app.py."""
    conn = conectar()
    filas = conn.execute('''
        SELECT pendiente_id, fecha, auto
        FROM rutina_pendientes_hechas
        WHERE fecha BETWEEN ? AND ?
    ''', (desde, hasta)).fetchall()
    conn.close()
    return filas


def _escribir_responsables(conn, pendiente_id, responsables):
    """Reescribe la tabla puente de una tarea EN LA MISMA CONEXIÓN (borra lo
    que había y vuelve a insertar). Lista vacía es válida: es una tarea de la
    casa, sin dueño, y la ve todo el mundo."""
    conn.execute('DELETE FROM rutina_pendiente_miembros WHERE pendiente_id = ?',
                 (pendiente_id,))
    for miembro_id in responsables or ():
        conn.execute('''
            INSERT INTO rutina_pendiente_miembros (pendiente_id, miembro_id)
            VALUES (?, ?) ON CONFLICT (pendiente_id, miembro_id) DO NOTHING
        ''', (pendiente_id, miembro_id))


def crear_pendiente_rutina(titulo, dibujo, repite, dias, fecha, desde,
                           responsables=()):
    """Alta de tarea. Devuelve el id."""
    conn = conectar()
    ahora = _ahora_iso()
    cur = conn.execute('''
        INSERT INTO rutina_pendientes
            (titulo, dibujo, repite, dias, fecha, desde, hasta, activo,
             creado, actualizado)
        VALUES (?, ?, ?, ?, ?, ?, '', 1, ?, ?)
    ''', (titulo, dibujo, repite, dias, fecha, desde, ahora, ahora))
    pendiente_id = cur.lastrowid
    _escribir_responsables(conn, pendiente_id, responsables)
    conn.commit()
    conn.close()
    return pendiente_id


def editar_pendiente_rutina(pendiente_id, titulo, dibujo, repite, dias, fecha,
                            responsables, activo):
    """Pisa los campos editables de una tarea, incluidos los responsables.
    NO toca `desde`: la fecha de alta es histórica, moverla reescribiría el
    pasado (el barrido de vencidas la usa como piso)."""
    conn = conectar()
    conn.execute('''
        UPDATE rutina_pendientes
        SET titulo = ?, dibujo = ?, repite = ?, dias = ?, fecha = ?,
            activo = ?, actualizado = ?
        WHERE id = ?
    ''', (titulo, dibujo, repite, dias, fecha, activo, _ahora_iso(),
          pendiente_id))
    _escribir_responsables(conn, pendiente_id, responsables)
    conn.commit()
    conn.close()


def borrar_pendiente_rutina(pendiente_id):
    """Baja definitiva de una tarea: se lleva sus responsables y todo su
    historial de tildados. La cascada es a mano porque este esquema no declara
    foreign keys — mismo criterio que borrar_actividad_rutina()."""
    conn = conectar()
    conn.execute('DELETE FROM rutina_pendientes_hechas WHERE pendiente_id = ?',
                 (pendiente_id,))
    conn.execute('DELETE FROM rutina_pendiente_miembros WHERE pendiente_id = ?',
                 (pendiente_id,))
    conn.execute('DELETE FROM rutina_pendientes WHERE id = ?', (pendiente_id,))
    conn.commit()
    conn.close()


def pendiente_rutina_existe(pendiente_id):
    """True si la tarea existe (activa o no). Lo usan las rutas para validar el
    id antes de escribir."""
    conn = conectar()
    fila = conn.execute(
        'SELECT 1 FROM rutina_pendientes WHERE id = ?', (pendiente_id,)
    ).fetchone()
    conn.close()
    return fila is not None


def marcar_pendiente_rutina(pendiente_id, fechas, hecha):
    """Tilda o destilda ocurrencias de una tarea, todo en una transacción.

    `fechas` es una LISTA porque un solo toque puede estar cerrando dos
    ocurrencias: la de ayer (que se arrastró) y la de hoy. Si cerrara solo una,
    una tarea de todos los días no desaparecería al tildarla.

    Es idempotente en los dos sentidos (el UNIQUE lo garantiza): tildar algo ya
    tildado no hace nada, destildar algo que no estaba tampoco. Si la ocurrencia
    la había cerrado el barrido (auto = 1), tildarla a mano la pasa a auto = 0:
    la marcó una persona."""
    conn = conectar()
    ahora = _ahora_iso()
    for fecha in fechas or ():
        if hecha:
            conn.execute('''
                INSERT INTO rutina_pendientes_hechas
                    (pendiente_id, fecha, auto, hecha_en)
                VALUES (?, ?, 0, ?)
                ON CONFLICT (pendiente_id, fecha)
                DO UPDATE SET auto = 0, hecha_en = excluded.hecha_en
            ''', (pendiente_id, fecha, ahora))
        else:
            conn.execute('''
                DELETE FROM rutina_pendientes_hechas
                WHERE pendiente_id = ? AND fecha = ?
            ''', (pendiente_id, fecha))
    conn.commit()
    conn.close()


def _pendiente_vence(p, fecha):
    """¿La tarea `p` vence el día `fecha` (YYYY-MM-DD)? Espejo en Python de
    pendienteDebe() de static/rutina.js. Si tocás una, tocá la otra."""
    if not p['activo']:
        return False
    if not p['repite']:
        # La suelta tiene UNA fecha explícita y manda ella: `desde`/`hasta`
        # existen para acotar a las repetitivas, que si no reclamarían días
        # anteriores a su propia alta.
        return fecha == p['fecha']
    if p['desde'] and fecha < p['desde']:
        return False
    if p['hasta'] and fecha > p['hasta']:
        return False
    dias = p['dias'] or ''
    if len(dias) != 7:
        return False
    # weekday(): lunes = 0, que es justo el orden en que se guarda `dias`.
    return dias[datetime.date.fromisoformat(fecha).weekday()] == '1'


def cerrar_pendientes_vencidas(hoy, lookback_dias=45):
    """La tarea del día D se ve D y D+1. Si al llegar a D+2 sigue sin tildar,
    se da por realizada sola (fila con auto = 1) y deja de arrastrarse.

    Idempotente: se puede llamar mil veces por día sin efecto (el UNIQUE de
    rutina_pendientes_hechas). Devuelve cuántas cerró, para el log.

    El `lookback` está acotado a propósito: sin tope, una base con meses de
    historia dispararía miles de INSERT la primera vez que corre, y una tarea
    de hace tres meses ya no le importa a nadie."""
    tope = (datetime.date.fromisoformat(hoy) - datetime.timedelta(days=2)).isoformat()
    piso = (datetime.date.fromisoformat(hoy) - datetime.timedelta(days=lookback_dias)).isoformat()
    if tope < piso:
        return 0

    pendientes = obtener_pendientes_rutina()
    if not pendientes:
        return 0

    conn = conectar()
    ahora = _ahora_iso()
    cerradas = 0
    dia = datetime.date.fromisoformat(piso)
    fin = datetime.date.fromisoformat(tope)
    while dia <= fin:
        fecha = dia.isoformat()
        for p in pendientes:
            if not _pendiente_vence(p, fecha):
                continue
            cur = conn.execute('''
                INSERT INTO rutina_pendientes_hechas
                    (pendiente_id, fecha, auto, hecha_en)
                VALUES (?, ?, 1, ?)
                ON CONFLICT (pendiente_id, fecha) DO NOTHING
            ''', (p['id'], fecha, ahora))
            if cur.rowcount > 0:
                cerradas += cur.rowcount
        dia += datetime.timedelta(days=1)
    conn.commit()
    conn.close()
    return cerradas


# =============================================================================
# SUSCRIPCIONES PUSH (tabla push_suscripciones)
# Propósito: guardar a qué navegadores avisarle. NO manda nada.
# =============================================================================
#
# El envío en sí (pywebpush) es de una etapa posterior y NO vive acá:
# `database.py` es capa de datos pura.
#
# EL LARGO DEL user_agent: lo elige el cliente, así que se recorta. Un UA de
# 50 KB entraría entero a la fila, al dump lógico y al backup diario, para
# cero beneficio. El recorte es determinístico (siempre los primeros 300
# caracteres) justamente para que un alta repetida siga dando el MISMO valor y
# el upsert de abajo siga siendo un no-op.

_PUSH_UA_MAX = 300


def guardar_suscripcion_push(endpoint, p256dh, auth, persona, user_email, user_agent=''):
    """
    Alta (o refresco) de la suscripción de UN navegador. Devuelve True si de
    verdad escribió algo, False si fue un no-op.

    ⚠ LO QUE PROTEGE EL DETECTOR DE BACKUPS ES QUE `creada` NO ESTÉ EN EL
    `SET`. Esa es la línea importante de acá abajo, y conviene tenerlo claro
    porque no es lo que parece.

    `_hash_datos_db()` (app.py) hashea el DUMP LÓGICO: ve el CONTENIDO de las
    filas, no las escrituras. Un UPDATE que reescribe exactamente los mismos
    valores deja la fila idéntica y el hash quieto. Medido: sin el WHERE hay
    diez UPDATE reales por diez altas repetidas y el hash igual no se mueve.
    El que lo movería es `creada`, porque sería un valor NUEVO en cada alta —
    y el navegador re-manda su suscripción en cada arranque. Ahí sí
    `_scheduler_backup` vería "datos nuevos" todos los días y generaría un
    backup diario FALSO para siempre, rompiendo lo único que hoy distingue un
    día con movimientos de uno sin.

    Entonces: si mañana se suma un `ultimo_ok` o un contador de fallos que se
    refresque después de cada envío, NO alcanza con este WHERE — ese UPDATE es
    otro y va por fuera de este `ON CONFLICT`. Sería exactamente el backup
    diario falso que esta tabla se cuidó de no provocar.

    EL `WHERE` SIGUE VALIENDO, por otra razón: evita diez escrituras inútiles
    por sesión (lock, WAL, I/O) y es lo que permite devolver si escribió de
    verdad. Pero no es el que cuida el hash.

    `persona` y `user_email` los pone el SERVIDOR (ver `_persona_actual()` en
    app.py); acá llegan ya resueltos. Se pisan a propósito en cada alta: el
    dueño del buzón es la última sesión que lo usó.
    """
    ua = (user_agent or '')[:_PUSH_UA_MAX]
    conn = conectar()
    cur = conn.execute('''
        INSERT INTO push_suscripciones
            (endpoint, p256dh, auth, persona, user_email, user_agent, creada)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (endpoint) DO UPDATE SET
            p256dh     = excluded.p256dh,
            auth       = excluded.auth,
            persona    = excluded.persona,
            user_email = excluded.user_email,
            user_agent = excluded.user_agent
        WHERE push_suscripciones.p256dh     IS NOT excluded.p256dh
           OR push_suscripciones.auth       IS NOT excluded.auth
           OR push_suscripciones.persona    IS NOT excluded.persona
           OR push_suscripciones.user_email IS NOT excluded.user_email
           OR push_suscripciones.user_agent IS NOT excluded.user_agent
    ''', (endpoint, p256dh, auth, persona, user_email, ua, _ahora_iso()))
    escribio = cur.rowcount > 0
    conn.commit()
    conn.close()
    return escribio


def borrar_suscripcion_push(endpoint, user_email=None):
    """
    Baja de un navegador. Devuelve cuántas filas borró (0 = no estaba).

    Que no esté NO es un error: el navegador puede mandar la baja de algo que
    ya se borró de este lado (otro logout, otra pestaña, un reinstall). Quien
    llama responde ok igual.

    `user_email` ACOTA el borrado a lo propio, y la ruta siempre lo manda. Sin
    eso, cualquiera de los dos podía dar de baja el teléfono del otro con solo
    conocer su endpoint: un POST y al otro le dejan de llegar los avisos, sin
    nada en pantalla que lo explique y sin forma de volver atrás salvo
    re-suscribir el dispositivo. Es el mismo criterio que `_es_ajeno()` en los
    movimientos personales. Se deja opcional para el borrado interno (el de
    `logout`, que ya filtra por email).
    """
    conn = conectar()
    if user_email:
        cur = conn.execute(
            'DELETE FROM push_suscripciones '
            'WHERE endpoint = ? AND LOWER(user_email) = LOWER(?)',
            (endpoint, user_email),
        )
    else:
        cur = conn.execute(
            'DELETE FROM push_suscripciones WHERE endpoint = ?', (endpoint,)
        )
    borradas = cur.rowcount
    conn.commit()
    conn.close()
    return borradas


def borrar_suscripciones_push_de_email(user_email):
    """
    Borra todas las suscripciones de una cuenta. Devuelve cuántas borró.

    Es la red de seguridad del logout (auth.py): quien se va de un navegador
    deja de recibir ahí los avisos de su cuenta. Un `user_email` vacío no
    borra NADA — si no, un logout sin sesión se llevaría puestas las filas que
    quedaron sin email.
    """
    email = (user_email or '').strip().lower()
    if not email:
        return 0
    conn = conectar()
    cur = conn.execute(
        'DELETE FROM push_suscripciones WHERE LOWER(user_email) = ?', (email,)
    )
    borradas = cur.rowcount
    conn.commit()
    conn.close()
    return borradas


def obtener_suscripciones_push(persona=None):
    """Las suscripciones guardadas, todas o las de una persona. Orden estable."""
    conn = conectar()
    if persona:
        filas = conn.execute(
            'SELECT * FROM push_suscripciones WHERE persona = ? ORDER BY creada, endpoint',
            (persona,)
        ).fetchall()
    else:
        filas = conn.execute(
            'SELECT * FROM push_suscripciones ORDER BY creada, endpoint'
        ).fetchall()
    conn.close()
    return filas
