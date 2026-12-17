# Contexto: Backend (rutas Flask)

> Leer junto con `CLAUDE.md`. Este doc es para tareas que tocan `app.py`.

## Archivos del dominio
- `app.py` (~2500 líneas): rutas, schedulers, formatters Jinja, ngrok, backups, módulos Calendario, Lactancia, Rutina y Notificaciones.
- Imports clave: `database`, `auth`, `cotizacion`, `config`.

## Patrón general de ruta
1. Leer parámetros de `request.form` / `request.args`.
2. Si AJAX (`X-Requested-With: XMLHttpRequest`) → retornar `jsonify(...)`.
3. Si no → `redirect(url_for('gastos', mes=...))`.
4. Validar excepciones → en AJAX retornar `{'ok': False, 'error': str(e)}`. **`ValueError` = validación → 400** (mensaje para el usuario; el front lo muestra tal cual); otra excepción → 500. `/agregar` sigue esa convención; `/editar` atrapa `ValueError` y vuelve al formulario con el motivo (400).
## Mapa de rutas (actualizar al agregar/eliminar)

| Método | URL                       | Función               | Propósito                                        |
|--------|---------------------------|-----------------------|--------------------------------------------------|
| GET    | `/`                       | `index`               | Página Inicio (home): tarjeta Gastos (form movimiento) + tarjeta Saldos (partial completo `_tarjeta_saldos.html` compartido con /gastos → el context lleva `saldos` Y `gauges`, mismo `_calcular_gauges` que `gastos()`) + tarjeta Lactancia (`lac_home=_home_lactancia_payload()`, form compartido `_form_lactancia.html`) + tarjeta Calendario (`cal_home=_home_calendario_payload()`, 100% server-render) + tarjeta Rutina (`rut_home=_rut_payload(hoy, hoy)` — mismo helper que /rutina, rango de 1 día; el template lo inyecta como `window.RUT_DATOS` y lo renderiza home.js vía `window.Rutina.hoyAhora()`). |
| GET    | `/manifest.json`          | `manifest`            | Manifest de la PWA (`application/manifest+json`). Habilita el botón "Instalar" de Edge/Chrome y `display: standalone` (ventana propia, sin barra de direcciones). Va por ruta y no por `static/` por tres motivos: el `scope` tiene que colgar de la raíz, el Content-Type tiene que ser `application/manifest+json`, y `theme_color`/`background_color` se leen de `cfg.paleta_light` en caliente (siguen a Settings → Paleta). **Fuera del login**: el endpoint `manifest` está en `rutas_publicas` de `auth.py` — el navegador lo pide antes de que haya sesión. Íconos en `static/img/icon-*.png`. El **service worker** es la ruta `/sw.js` de la fila siguiente; el botón de instalar nunca lo necesitó. **Este manifest NO se cachea** y no por olvido: el SW atiende una lista blanca de `/static/`, así que esta ruta —que lee la paleta en caliente— queda afuera por construcción. |
| GET    | `/sw.js`                  | `service_worker`      | Service worker de la PWA (`application/javascript` + `Cache-Control: no-cache` explícito). **El default `sw_enabled=False` sirve la LÁPIDA** (un SW que borra todas las cachés, se desregistra y suelta el control; SIN fetch handler, o sea que la app queda IDÉNTICA). Con `True` sirve el SW real: precachea el esqueleto (`style.css` y `app.js` con el mismo `?v=` que emite `base.html`, más las 4 fuentes sin query) y atiende una **LISTA BLANCA** — solo GET, solo de este origen, solo bajo `/static/`, cache-first contra la URL completa. Las 13 páginas (que se renderizan acá **con los saldos adentro del HTML**), las rutas `/api/*`, el manifest, `/sw.js`, el login y el CSV quedan afuera **por construcción**: el endpoint que se escriba mañana nace protegido solo. ⚠ **No convertir esa lista blanca en lista negra** — `tests/test_sw.py` (clase `TestListaBlanca`) congela las guardas justamente porque esa falla sería silenciosa: un saldo viejo se ve igual que uno fresco. Qué entra y qué no, en `CONTEXT_FRONTEND.md`. Cuelga de la RAÍZ: un SW solo controla URLs bajo su propio path (desde `/static/` no controlaría ninguna página). El cuerpo sale de `templates/sw.js` leído como TEXTO PLANO (**nunca `render_template`**: dispararía todos los context processors —incluido el de notificaciones— en cada navegación, y Jinja se comería los `{{ }}` del JavaScript); el marcador `__VERSION__` se reemplaza a mano por `_static_version()`. **Fuera del login**: endpoint `service_worker` en `rutas_publicas` de `auth.py` — si cayera en el login, el navegador recibiría HTML donde espera JS. Se apaga EN CALIENTE desde `config.json` (`sw_enabled`), sin reiniciar el servicio. |
| POST   | `/api/push/alta`          | `api_push_alta`       | Guarda (o refresca) la suscripción push del navegador que hace el pedido → tabla `push_suscripciones`. **Esta ruta no manda ningún aviso**: solo guarda a quién avisarle. El envío vive en `/api/push/prueba` (a mano, por botón); los avisos AUTOMÁTICOS son de otra etapa y `push_enabled` sigue apagado. **La persona y el email salen de la SESIÓN** (`_persona_actual()` + `session['user_email']`), nunca del POST: si el cliente manda `persona=mari`, se ignora. Acepta los campos sueltos de un form Y el JSON de `PushSubscription.toJSON()` (claves anidadas en `keys`); el form gana. Repetir el alta con los mismos datos es un **no-op real en la base** (ver `CONTEXT_DB.md`: lo que evita el backup diario falso es que `creada` no se refresque). ⚠ **El endpoint se valida contra una LISTA BLANCA de hosts de push** (`_PUSH_HOSTS` / `_push_endpoint_valido`): fcm, Mozilla, Apple y `*.notify.windows.com`, comparando el hostname parseado y nunca un `startswith` sobre la URL. Es un dato guardado hoy, pero desde que se prenda el envío es un **destino al que el servidor le hace un POST** — y el servicio corre adentro de la red de casa. Sin la lista blanca, un alta con `https://192.168.1.1/admin` convierte cada aviso en un pedido a un host interno. Se rechazan además los caracteres de control, y el esquema y el host se normalizan a minúsculas para que el mismo teléfono no sea dos filas. Si un navegador estrena un host nuevo, el alta falla con mensaje claro y se agrega una línea. |
| POST   | `/api/push/baja`          | `api_push_baja`       | Borra la suscripción de ese navegador (form/JSON `endpoint`). Que el endpoint **no exista no es un error**: responde `{'ok': True, 'borradas': 0}` (el navegador puede pedir la baja de algo ya borrado desde otro lado). ⚠ **Borra SOLO lo propio**: el `DELETE` lleva `AND LOWER(user_email) = ?` con el email de la sesión. Sin eso alcanzaba con conocer el endpoint del otro para dejarlo sin avisos — un POST, sin nada en pantalla y sin vuelta atrás salvo re-suscribir el dispositivo. Mismo criterio que `_es_ajeno()` en los movimientos personales. |
| POST   | `/api/push/prueba`        | `api_push_prueba`     | Manda UN aviso de prueba a los navegadores de **quien lo pide** (filtra por el email de la sesión: nadie puede hacerle sonar el teléfono al otro). Es lo único que separa "el canal no anda" de "no hay nada que avisar" — sin esto, la primera vez que un aviso no llega hay que adivinar entre seis capas. ⚠ **NO mira `push_enabled`, y es a propósito**: ese flag apaga los avisos AUTOMÁTICOS, y esto es el diagnóstico del canal. Si lo respetara, para probar si el canal anda habría que prender antes los avisos automáticos. Respuestas: `200 {enviados}` · `409` este navegador no está suscripto · `503` faltan las claves VAPID (config a medio hacer, no un 500). Helpers: `_push_payload` / `_push_enviar` (`_PUSH_TIMEOUT=5` **va sí o sí**: `pywebpush` sin timeout se lo pasa a `requests` como `None` y el worker queda colgado para siempre; un 404/410 borra la fila muerta). Ver `CONTEXT_NOTIFICATIONS.md`. |
| GET    | `/gastos`                 | `gastos`              | Pantalla del módulo Gastos: saldos, formulario, tabla (ex `/`). |
| POST   | `/agregar`                | `agregar`             | Inserta movimiento (ingreso/gasto/cambio).       |
| POST   | `/eliminar/<id>`          | `eliminar`            | Borra movimiento por id. Lee el movimiento ANTES para dos cosas: rechazar con redirect si es personal de la otra persona (`_es_ajeno`) y, si era personal propio, volver a `/personal` en vez de a la tabla del fondo. |
| GET/POST | `/editar/<id>`          | `editar`              | Edición completa de movimiento. **Guarda de privacidad en las dos ramas** (`_es_ajeno`): un movimiento personal de la otra persona no se muestra ni se edita — los ids son una secuencia compartida con el fondo y bastaba escribir la URL. El POST lee `ambito_presente` (ver regla 7) y puede mover el movimiento de bolsillo; si queda personal vuelve a `/personal`. Un `ValueError` de validación re-renderiza el formulario con el mensaje (400), no tira 500. ⚠ `monto_usd` + `cotizacion_usd_aplicada` se conservan si no cambian `monto` ni `moneda`: recalcular siempre pisaba la cotización del día del gasto con la de hoy al corregir una categoría. |
| GET    | `/api/gastos/sin-categoria` | `api_gastos_sin_categoria` | Popup "Categorizar". Gastos del fondo sin categoría, TODAS las fechas, agrupados por descripción parecida (`_agrupar_sin_categoria`) + `sugerida` por historial. JSON `{ok, categorias, grupos:[{nombre, sugerida, monto, filas}]}`. |
| POST   | `/api/gastos/categorizar` | `api_gastos_categorizar` | Form `ids` (coma), `categoria`, `anterior`. Lista blanca `_CATEGORIAS_LOTE` + `No Definido` (deshacer); sin `Fijo` (mueve checklist) ni `Cambio` (sale del Resumen). Devuelve `{ok, ids}` = solo los que cambió. |
| GET    | `/resumen`                | `resumen`             | Dashboard con métricas mensuales.                |
| GET    | `/personal`               | `personal`            | Módulo Personal: la cuenta propia de quien está logueado (`_persona_actual`). **Misma estructura que `/gastos`** (`.layout-desktop`, mismos partials, form arriba y tarjeta de saldos abajo), con el resumen colgando debajo — por eso esta página sí scrollea. La tarjeta de saldos muestra **Personal / Núcleo**: se le arma a `_calcular_gauges` un dict con la MISMA forma que el del fondo (lo personal donde va `elias`, lo del núcleo donde va `mari`), así los partials y el helper se reusan sin una rama nueva y lo único propio son las etiquetas. ⚠ **"Núcleo" es la parte de ESA persona en el fondo** (`fondo[f'{persona}_ars']`), **no el fondo entero**: la tarjeta responde "cuánta plata tengo yo, y de esa cuánta es mía y cuánta la tengo pero es del núcleo". Sumar la del otro rompía las tres filas (bug 2026-09-19, fijado en `tests/test_personal.py`). Query `mes` (`YYYY-MM`) y `vista` (`mes` \| `ultimos100` \| `todos`). **No hay parámetro de persona**: la identidad sale de la sesión y cada uno ve solo lo suyo. El resumen de abajo es el mismo dashboard que `/resumen` (partial + `static/resumen.js`) y va con el historial COMPLETO (`movimientos_json`), no con el mes: su navegador de mes es del cliente y dibuja "últimos 6 meses". `gastos_fijos_json=[]` + `dash_fijos=False` esconden esa sección. |
| POST   | `/api/cotizacion/refresh` | `api_cotizacion_refresh` | Forzar refresh cotización USD. `ok=False` + `mensaje` también cuando el valor nuevo se RECHAZA (0, inválido, salto de más de ±50%): el valor anterior queda. Ver `CONTEXT_COTIZACION.md` § "Blindaje del dato". |
| GET    | `/api/metrics`            | `metrics`             | JSON con métricas (CPU, RAM, etc.).              |
| GET    | `/api/notificaciones`     | `api_notificaciones`  | JSON `{ok, total, items}`. Agrega todos los `NOTIF_PROVIDERS`. Ver `docs/CONTEXT_NOTIFICATIONS.md`. |
| GET    | `/api/saldos`             | `api_saldos`          | JSON `{saldos, gauges, historico, fecha}`. `?hasta=YYYY-MM-DD` = saldos a esa fecha; sin `hasta` = toda la DB. |
| GET/POST | `/settings`             | `settings`            | Ajustes. POST general guarda **solo** `app_name` y `factor_sueldo` (merge parcial; NO toca ngrok/OAuth/puerto). Otras acciones (form `accion`): `agregar_fijo`, `editar_fijo`, `eliminar_fijo`, `guardar_backup_dir`, `marcar_configurado`. |
| POST   | `/api/paleta`             | `api_paleta`          | Guarda `paleta_light` / `paleta_dark` desde Settings. |
| GET    | `/api/backups`            | `api_backups`         | JSON `{backups:[{archivo,etiqueta,size_mb}], carpeta}`. Lista backups `.db`. |
| POST   | `/api/backups/crear`      | `api_backups_crear`   | Crea backup manual de `fondo.db`. Form `descripcion` (opcional) → sufijo en el nombre. Devuelve `{ok,mensaje,backups}`. |
| POST   | `/api/backups/restaurar`  | `api_backups_restaurar` | Restaura `fondo.db` desde `archivo` (form). Hace copia `..._pre-restore.db` antes. |
| GET    | `/login`, `/auth/google`, `/auth/google/callback`, `/logout` | (blueprint `auth`) | OAuth Google. Ver `CONTEXT_AUTH.md`. |
| GET    | `/calendario`             | `calendario`          | Página del módulo Calendario (tareas del hogar). Context: `datos=_act_payload()`, `cal_areas=CAL_AREAS`, `cal_responsables=CAL_RESPONSABLES`. |
| GET    | `/api/actividades`        | `api_actividades`     | JSON `{'ok': True, **_act_payload()}`. |
| POST   | `/api/actividades/crear`  | `api_actividades_crear` | Alta. Valida con `_act_leer_form_comun`. |
| POST   | `/api/actividades/<id>/editar` | `api_actividades_editar` | Edición completa. Mismo validador que crear. |
| POST   | `/api/actividades/<id>/completar` | `api_actividades_completar` | Marca hecha (`fecha_hecha`); `repetir` decide si se archiva o repite. |
| POST   | `/api/actividades/<id>/reactivar` | `api_actividades_reactivar` | Reactiva una archivada. |
| POST   | `/api/actividades/<id>/eliminar` | `api_actividades_eliminar` | Borra la actividad y su historial. |
| GET    | `/lactancia`              | `lactancia`           | Página del módulo Lactancia (banco de leche). Context: `datos=_lac_payload()`. |
| GET    | `/api/lactancia`          | `api_lactancia`       | JSON `{'ok': True, **_lac_payload()}`. |
| POST   | `/api/lactancia/crear`    | `api_lactancia_crear` | Alta de partida. El destino (`ubicacion`) se elige en el form: heladera o freezer. Valida con `_lac_leer_form_alta` + `_lac_validar_capacidad`. |
| POST   | `/api/lactancia/<id>/cerrar` | `api_lactancia_cerrar` | Marca `usada` \| `descartada` (form `motivo`). `fecha_cierre` vacía → hoy. Form opcional `consumido_ml` (solo `usada`): ml que el bebé realmente tomó, 0..volumen; sin dato se asume que tomó todo. |
| POST   | `/api/lactancia/<id>/bajar` | `api_lactancia_bajar` | Baja una bolsa del freezer a la heladera para descongelar: crea una heladera `tipo='descongelada'` (vence a las N h de bajarla) y cierra la de freezer como `trasladada`. NO bloquea por vencimiento (los avisos son orientativos); `reabrir` sobre la de freezer deshace la bajada. |
| POST   | `/api/lactancia/recordatorio` | `api_lactancia_recordatorio` | Guarda el recordatorio nocturno: form `activo` (`1`/`0`) + `hora` (`HH:MM`). Escribe config y devuelve el payload fresco. |
| POST   | `/api/lactancia/bebe`     | `api_lactancia_bebe`  | Guarda el perfil del bebé: form `nombre` (≤40) + `fecha_nacimiento` (`YYYY-MM-DD`, opcional, no futura). Escribe config y devuelve el payload fresco. |
| POST   | `/api/lactancia/freezar`  | `api_lactancia_freezar` | Combina las heladeras tildadas (form `ids` CSV) en 1 partida de freezer: volumen sumado, extracción más vieja. Una partida VENCIDA se puede freezar igual, pero SOLO con `confirmar_vencidas=1` en el form (la usuaria declara que se pasó al freezer antes de vencerse y se cargó tarde en la app); sin ese flag, 400. Con 2 o más partidas exige que cada una lleve `combinar_min_horas` en heladera (mensaje con cuánto falta, vía `_horas_texto`); con una sola no aplica. Respeta el tope de bolsita. |
| POST   | `/api/lactancia/config`   | `api_lactancia_config` | Guarda el panel "Ajustes" (los 11 parámetros del módulo). **Solo toca los campos que lleguen**, así cada grupo de la pantalla se guarda por su cuenta. Valida rangos contra `config.LIMITES_LACTANCIA` + tres reglas de coherencia: ningún aviso puede ser mayor que el vencimiento que avisa. |
| GET    | `/descargar/dia-a-dia.csv`| `descargar_dia_a_dia` | Descarga la tabla día a día (`_lac_dia_a_dia`). BOM + separador `;` + fechas d/m/Y para que Excel en castellano la abra bien de una. |
| POST   | `/api/lactancia/<id>/reabrir` | `api_lactancia_reabrir` | Deshace un cierre. En una freezada, deshace la combinación COMPLETA (falla si la hija ya se cerró). |
| POST   | `/api/lactancia/<id>/editar` | `api_lactancia_editar` | Corrige volumen/notas/fecha/hora (ambas ubicaciones). |
| POST   | `/api/lactancia/<id>/eliminar` | `api_lactancia_eliminar` | Borrado definitivo. |
| GET    | `/rutina`                 | `rutina`              | Página del módulo Rutina. Context: `datos=_rut_payload(semana del server)`. |
| GET    | `/api/rutina`             | `api_rutina`          | JSON `{'ok': True, **_rut_payload(desde, hasta)}`. Query `desde`/`hasta` (fechas locales del CLIENTE; default semana del server). |
| POST   | `/api/rutina/ajustar`     | `api_rutina_ajustar`  | Upsert de un ajuste de horario. Form `fecha`, `etapa`, `item_id`, `inicio_min` (+ `desde`/`hasta` para la respuesta). Valida con `_rut_leer_form_ajuste`. |
| POST   | `/api/rutina/duracion`    | `api_rutina_duracion` | Estirar/encoger un ítem (drag estilo Teams). Form `fecha`, `etapa`, `item_id`, `dur_min` (5..720). Misma validación de ítems editables que `/ajustar`. |
| POST   | `/api/rutina/reset`       | `api_rutina_reset`    | Borra TODOS los ajustes de inicio Y duraciones de `fecha`+`etapa` ("↺ Plan original"). |
| POST   | `/api/rutina/soltar`      | `api_rutina_soltar`   | Borra el ajuste de UN ítem ("Soltar" del popover). Form `fecha`, `etapa`, `item_id`. En la rutina generada del bebé esa fila es lo que lo clava: sin ella vuelve a encadenarse. No toca la duración. |
| POST   | `/api/rutina/tarea/crear` | `api_rutina_tarea_crear` | Alta de tarea añadida (modo edición). Form `etapa`, `usuario`, `titulo`, `emoji`, `inicio_min` (0..1439), `dur` (5..720), `fecha` (`''` = permanente). Valida con `_rut_leer_form_tarea`. |
| POST   | `/api/rutina/tarea/borrar` | `api_rutina_tarea_borrar` | Baja definitiva de una tarea añadida (form `id`); limpia también sus ocultos/ajustes `c-<id>`. |
| POST   | `/api/rutina/ocultar`     | `api_rutina_ocultar`  | Quita un ítem de la rutina. Form `etapa`, `item_id`, `fecha` (`''` = siempre). |
| POST   | `/api/rutina/restaurar`   | `api_rutina_restaurar` | Deshace TODOS los quitados de un ítem (permanente y fechados). Form `etapa`, `item_id`. |
| POST   | `/api/rutina/miembro/crear` | `api_rutina_miembro_crear` | Alta de miembro. Form `nombre`, `rol`, `es_bebe`, `fecha_nacimiento`, `dibujo`, `color_token`, `ancla_min`, `acompanan` (ids separados por coma; solo bebés). Valida con `_rut_leer_form_miembro`. |
| POST   | `/api/rutina/miembro/editar` | `api_rutina_miembro_editar` | Edición completa (pide `id` + los campos de arriba + `activo`). |
| POST   | `/api/rutina/miembro/nocturnas` | `api_rutina_miembro_nocturnas` | Cuántas tomas de madrugada tiene un bebé. Form `id`, `n` (`-1` = las que sugiere su edad; `0..6` = fijadas a mano). Es el "− 2 +" de la franja Madrugada: escribe `rutina_miembros.noct_n` sin pasar por el form de Familia. |
| POST   | `/api/rutina/miembro/borrar` | `api_rutina_miembro_borrar` | Baja definitiva (form `id`); se lleva sus actividades y todos los ajustes de sus ítems. |
| POST   | `/api/rutina/actividad/crear` | `api_rutina_actividad_crear` | Alta de actividad con frecuencia. Form `miembro_id`, `titulo`, `dibujo`, `inicio_min` (0..1439), `dur_min` (5..720), `dias` (7 bits, LUNES primero), `meses` (12 bits), **`vig_desde`/`vig_hasta`**, `anual`, `nota`, `participantes` (ids separados por coma; con quién se comparte). Valida con `_rut_leer_form_actividad`. |
| POST   | `/api/rutina/actividad/editar` | `api_rutina_actividad_editar` | Edición completa (pide `id` + los campos de arriba + `activo`). |
| POST   | `/api/rutina/actividad/borrar` | `api_rutina_actividad_borrar` | Baja definitiva (form `id`); se lleva sus recesos, sus participantes y los ajustes de su ítem `a<id>`. |
| POST   | `/api/rutina/pausa/crear` | `api_rutina_pausa_crear` | Receso de una actividad (vacaciones). Form `actividad_id`, `vig_desde`, `vig_hasta` (las dos obligatorias), `anual`, `motivo`. Van por ruta aparte porque un receso necesita el id de la actividad, que no existe hasta guardarla. |
| POST   | `/api/rutina/pausa/borrar` | `api_rutina_pausa_borrar` | Saca un receso suelto (form `id`). No toca la actividad. |
| POST   | `/api/rutina/pendiente/crear` | `api_rutina_pendiente_crear` | Alta de **TAREA** (la lista que se tilda, tabla `rutina_pendientes`). Form `titulo` (1..60), `dibujo`, `repite` (0/1), `dias` (7 bits, solo si `repite=1`), `fecha` (solo si `repite=0`; vacío → hoy), `responsables` (ids separados por coma; puede ir vacío). La fecha de ALTA la pone el servidor: el cliente no puede mandarla como `desde` (ver el aviso de abajo). |
| POST   | `/api/rutina/pendiente/editar` | `api_rutina_pendiente_editar` | Edición (pide `id` + los campos de arriba + `activo`). No toca la fecha de alta. |
| POST   | `/api/rutina/pendiente/borrar` | `api_rutina_pendiente_borrar` | Baja definitiva (form `id`); se lleva los responsables y todo el historial de tildados. |
| POST   | `/api/rutina/pendiente/marcar` | `api_rutina_pendiente_marcar` | Tilda/destilda. Form `id`, `fechas` (una o dos, separadas por coma: un toque puede cerrar la ocurrencia de ayer arrastrada y la de hoy), `hecha` (0/1). |
| POST   | `/api/rutina/ajustes`     | `api_rutina_ajustes`  | Preferencias de la hoja → `config.json`. Form `hora_noche`, `hora_amanecer` (`HH:MM`, noche > amanecer), `cumple_activo`. |

> ⚠ **El rango de vigencia va como `vig_desde` / `vig_hasta`, NO como `desde` / `hasta`.** Esos dos nombres ya están tomados: `postAccion()` se los agrega a TODAS las mutaciones del módulo con la semana que se está mirando, y `_rut_parsear_rango()` la limita a 31 días. Con el nombre corto, una escuela del 1/3 al 15/12 se rechazaba con "Rango demasiado largo" — y como el rango se valida DESPUÉS de escribir, **la fila igual quedaba creada**. Por eso las cinco rutas nuevas llaman a `_rut_parsear_rango()` ANTES de tocar la base; las rutas viejas del módulo siguen con el orden anterior y comparten ese riesgo.

> ⚠ **Las dos rutas de push van PROTEGIDAS**: NO en `rutas_publicas` de `auth.py` (a diferencia de `manifest` y `service_worker`). Atan un endpoint a una persona: sin sesión no hay a quién atarlo; abiertas, cualquiera se anota a los avisos de la casa. Congelado en `tests/test_push_suscripciones.py`.

> **Nota**: rutas viejas `/git/*` (commit/log/restore como "backup") eliminadas. Restauraban **código**, no datos. Backup/restore ahora: nivel base de datos.

## Helpers internos clave
- `_calcular_monto_usd(monto, moneda, cfg)` → `(monto_usd, cotizacion_aplicada)`. Usa `cfg['cotizacion_valor']`. Si `moneda == 'usd'`, retorna `(monto, None)`. **Cotización ausente, 0, negativa o no finita → `ValueError`** (desde 2026-10; antes usaba 1.0 en silencio y guardaba un USD falso para siempre). Llamarla DENTRO del `try/except ValueError` y ANTES de escribir: en un cambio, las dos conversiones van antes de los dos INSERT.
- `_leer_movimiento_form(form, tipos_validos)` → dict normalizado. **Validación de entrada de `/agregar` y `/editar`** (desde 2026-10), con helpers `_form_texto`, `_form_opcion`, `_form_numero`, `_form_fecha`, `_form_cuotas`. Reglas: fecha `YYYY-MM-DD` real (2000–2100); descripción obligatoria ≤200, sin caracteres de control; persona ∈ `elias|mari`; moneda ∈ `ars|usd`; tipo ∈ `_MOV_TIPOS_ALTA` (con `cambio`) o `_MOV_TIPOS_EDICION`; montos finitos, ≥0 (hay gastos fijos en 0) y ≤1e12; cuotas 1..120; categoría ≤40 sin `< > "` ni control (**sin lista blanca**: hay categorías viejas, como `Laser`). Lanza `ValueError` → 400 y **no escribe nada**. No escapa: la descripción es texto libre y el escape es de la salida. Congelado en `tests/test_validacion_movimientos.py`.
- `_calcular_gauges(saldos, cotizacion_valor, historico=False)` → dict de los 3 gauges (ARS, USD, Total). Compartido por `index`, `gastos` y `api_saldos`. Con `historico=True` el gauge Total usa `ars_total_usd`/`usd_total_usd` (monto_usd congelado) en vez de valuar a la cotización vigente.
- `_gastos_fijos_json()` → **LISTA** (no un string) con los gastos fijos activos (`descripcion`, `es_cuota`, `cuota_actual`, `total_cuotas`) para `window.GASTOS_FIJOS` del form rápido. Compartido por `gastos` e `index`, que la imprimen con `{{ gastos_fijos_json | tojson }}`. ⚠ **Nunca `json.dumps(...)` + `| safe` dentro de un `<script>`**: no escapa `</script>`, y un gasto fijo llamado `</script><script>…` ejecutaba código (comprobado, 2026-10). `| tojson` escapa `< > & '`.
- `_persona_actual(cfg=None)` → `'elias' | 'mari'`. Quién mira la app: email de Google vía `auth.persona_de_email`. Con el bypass DEV (`dev@local`, sin mapear) decide la clave `persona_dev` de config; fallback `'elias'`. Es la ÚNICA fuente de identidad del módulo Personal — ahí la persona no se elige en un desplegable.
- `_es_ajeno(mov)` → `bool`. True si el movimiento es PERSONAL y de la otra persona. La guarda de `/editar` y `/eliminar`, que trabajan por id y sin ámbito. Acepta `None`. El fondo nunca entra (ahí `personal` es 0), así que no lo toca en nada.
- `_leer_personal_form(form, tipo, categoria)` → `bool`. Lee el checkbox "Personal" y valida la combinación; lanza `ValueError` con el texto que ve el usuario. Red de seguridad del servidor: el front ya deshabilita estas opciones, pero un POST sin JS tiene que fallar igual.
- `CATEGORIAS_VEDADAS_PERSONAL`: `{'sueldo': …, 'fijo': …}` — categoría → motivo del rechazo. **Un sueldo siempre entra al fondo** (lo que el factor deja afuera se deriva como ingreso personal, ver `CONTEXT_DB.md`); los fijos y las cuotas cuelgan de `gastos_fijos`, que no tiene persona ni ámbito.
- `_nav_mes(valor)` → `{'mes', 'mes_prev', 'mes_next', 'mes_nombre'}`. La barra de navegación de mes; valor vacío o con formato raro cae al mes actual. Extraído de `gastos()` cuando `/personal` necesitó la misma barra — misma cuenta, sin cambio de comportamiento. Constante `MESES_ES` a nivel módulo.
- `_personal_fila(mov)` / `_personal_fila_sueldo(fila)` / `_personal_movimientos(persona, mes, vista)`: la lista del módulo Personal = movimientos `personal=1` de esa persona **+ los restos de sueldo como filas sintéticas** (`sintetico: True`), mezclados y ordenados por `(fecha, id)` descendente. El `id` de una sintética es el del SUELDO REAL: el template lo usa para linkear a `/editar`, único lugar donde se toca. No se borran ni se editan desde `/personal`.
- `_pct_texto(valor)` → `'15'` / `'33,3'`. Porcentaje con coma decimal para el subtítulo de la fila sintética ("15 % de AR$ 1.000.000").
- `_sw_seccion(texto, nombre)` → str | `None`. Corta de `templates/sw.js` la mitad marcada con `// ==== INICIO <nombre> ====` … `// ==== FIN <nombre> ====` (`LAPIDA` o `ACTIVO`). `None` si faltan los marcadores.
- `_push_leer_suscripcion(con_claves=True)` → `(endpoint, p256dh, auth)`. Valida lo que manda el navegador: `endpoint` URL **https** de ≤1000 chars; `p256dh` 80..128 y `auth` 16..32 caracteres base64url (`_PUSH_CLAVE_RE`). Lanza `ValueError` → 400. Con `con_claves=False` (la baja) valida solo el endpoint. Lee de `request.form` y, si ahí no viene el endpoint, del JSON del body — incluida la forma anidada de `PushSubscription.toJSON()` (`{endpoint, keys: {p256dh, auth}}`). **Nada de esto es de confianza**: lo que llegue termina en una fila, en el dump lógico y en el backup diario, por eso hay topes de largo. El `user_agent` se recorta en la capa de datos (300 chars, `database._PUSH_UA_MAX`), de forma determinística para que el alta repetida siga siendo un no-op.
- `PUSH_AVISOS`: registry `[(clave, provider)]` de los providers que además pueden **despertar un teléfono**. Lista SEPARADA de `NOTIF_PROVIDERS` a propósito (la campana es pull; el push empuja): un provider entra acá con una línea explícita, nunca por estar en la campana. La `clave` prefija la clave de dedup para que dos providers con el mismo título y severidad no se pisen.
- `_push_avisos_ahora()` → `(avisos, sin_payload, fallados)`. Corre cada provider de `PUSH_AVISOS` aislado (try/except + `AVISO:`, igual que `_notificaciones()`) y agrupa los ítems por `(provider, severidad, titulo)`: **un aviso es un GRUPO, no un ítem** (3 partidas vencidas = 1 aviso, `cuerpo = "Lactancia · 3 avisos"`). ⚠ El `detalle` del ítem NO entra ni en la clave (cambia todos los días → flanco falso) ni en el cuerpo (lleva ml, y el cuerpo se lee en la pantalla bloqueada). ⚠ Los dos últimos valores NO son ruido: son lo que le permite al ciclo **no borrar de la memoria lo que no pudo mirar** — un provider que no contestó no dijo "ya no hay nada". Un provider que explota a la mitad descarta sus grupos parciales.
- `_push_estado_leer()` / `_push_estado_guardar(estado)` → `bool`: `push_estado.json` dentro de `_get_backup_dir()` (**no en `fondo.db`**: el hash del dump lógico dispararía un backup diario falso). Ilegible o corrupto → `{}` (se vuelve a sembrar en silencio). Escritura **atómica** (`.tmp` + `os.replace`); no loguea (lo decide el ciclo, que es el único que sabe si ya lo dijo hoy).
- `_push_seco_decir(token, mensaje)`: loguea como mucho 1 vez por día por token. El scheduler corre 144 veces por día: una condición persistente logueada por vuelta tapa justo el log que el ensayo vino a producir.
- `_push_ciclo()` → lista de claves nuevas. Una vuelta: avisos vigentes → siembra si no hay estado → **guarda** → recién ahí anuncia el flanco con `log("SECO: flanco push ...")`. Guarda las claves **vigentes** (no la unión: así el flanco descendente rearma) más las **arrastradas** de los providers que fallaron. ⚠ Guardar ANTES de anunciar no es un detalle de orden: al revés, un guardado que falla re-anuncia el mismo flanco cada 10 min para siempre, y un push no se puede desavisar. Marca como avisadas aunque esté en seco.
- `_SW_LAPIDA_EMERGENCIA`: la lápida escrita a mano en `app.py`. Se sirve si `templates/sw.js` no se puede leer o perdió los marcadores — **incluso con `sw_enabled=True`**: se falla del lado seguro, porque un SW apagado es un problema reversible y uno que sirve código viejo en el celular, no.
- `inject_config()`: context_processor, expone `cfg` a todos los templates — **RECORTADO** con `config.sin_secretos()` (se van `secret_key`, `google_client_secret`, `ngrok_authtoken`, `push_vapid_secreta`). ⚠ **REGLA: ninguna ruta pasa `cfg=` a `render_template`.** Un `cfg=` en la llamada PISA el recortado con el dict entero y vuelve a dejar los secretos a un `{{ cfg }}` de distancia. `/gastos` y `/settings` lo hacían y se les sacó. Hay un test que lo vigila (`tests/test_cfg_secretos.py`, vía la señal `template_rendered`), pero el que agrega una ruta nueva lee ESTE doc, no ese test. Detalle en `CONTEXT_CONFIG.md`.
- Filtros Jinja: `fmt_ars`, `fmt_usd`, `fmt_fecha`, `fmt_fecha_hora`, `dias_desde_fecha`. `fmt_ars`/`fmt_usd` devuelven `$ —` / `USD —` ante un valor no finito: una sola fila con infinito (p.ej. de un backup viejo restaurado) dejaba el Inicio y `/gastos` en 500.
- `PALETA_META`: lista `(key, nombre, uso)` con las 23 variables de paleta (incluye `texto-invertido` y `persona-leon`). Se pasa al template de Settings y se usa para validar `/api/paleta`. Orden coincide con la tabla de `CONTEXT_FRONTEND.md`.
- `_HEX_RE`: regex `^#[0-9a-fA-F]{6}$` para validar hex de la paleta.

## Módulo Calendario — constantes y helpers
Convención de datos: `intervalo_u` ∈ `dias|semanas|meses|anios`. Fechas TEXT `YYYY-MM-DD`. Cálculo de próxima fecha/estado vive acá a propósito, NO en `database.py` (capa de datos pura).
- `CAL_AREAS`: dict `{clave: (nombre, emoji)}` — `auto`, `casa`, `salud`, `documentos`, `mascotas`, `finanzas`, `hogar`.
- `CAL_RESPONSABLES`: dict `{clave: nombre}` — `familia`, `elias`, `mari`.
- `CAL_UNIDADES`: tupla `('dias', 'semanas', 'meses', 'anios')`.
- `_act_sumar_intervalo(fecha, n, unidad)` → `date`. Suma n unidades. Meses/años: clampea al último día del mes destino si el día no existe (31-ene +1 mes → 28/29-feb).
- `_act_proxima_fecha(act)` → `date | None`. Prioridad: `proxima_manual` > (`recurrente` y `ultima` → `ultima+intervalo`) > `ultima` > `None`.
- `_act_estado(act)` → `str`. `terminada` > sin próxima → `aldia` > `dias<0` → `vencida` > (`avisar` y `dias<=lead_dias`) → `proxima` > `aldia`.
- `_act_enriquecer(row)` → dict JSON-serializable: todos los campos de la fila + `proxima_fecha` (ISO/None) + `estado` + `dias_restantes` (int/None).
- `_act_payload()` → `{'actividades': [...enriquecidas], 'historial': [{'actividad_id','fecha_hecha'}...]}`. Fuente de TODAS las respuestas AJAX del módulo (fresco tras cada mutación).
- `_home_calendario_payload()` → `{'mes_nombre', 'hoy' (día int), 'semanas' (monthdayscalendar lunes-primero, 0 = celda vacía), 'dias' {dia: [estados]} con prioridad/dedup/tope-3 espejo de dotsDelDia() de calendario.js, 'pendientes' (vencida|proxima, vencidas primero + fecha asc, cap 6)}`. Proyección de `_act_payload()` para la tarjeta Calendario del Inicio — JAMÁS recalcula estado/próxima fecha. La consume `index()` (`cal_home`, render 100% Jinja sin JS).
- `_act_leer_form_comun(form)`: valida y arma kwargs para `database.agregar_actividad` / `editar_actividad`. Compartido por crear/editar.
- `_act_parsear_fecha_opcional(valor, campo)`: valida `''` o `YYYY-MM-DD`; lanza `ValueError` si es inválida.
- `_es_ajax()`: `request.headers.get('X-Requested-With') == 'XMLHttpRequest'`.

## Módulo Lactancia — constantes y helpers
Banco de leche materna (partidas de freezer y heladera). Vencimiento y estado se
calculan acá (NUNCA se almacenan: cambiar un parámetro en Ajustes recalcula todo
al refrescar). Capa de datos pura en `database.py` (tabla `lactancia_partidas`).
Timestamps naive locales (`datetime.now()`), consistentes con `_ahora_iso()`.
**Camino de la leche**: en el alta se ELIGE el destino (heladera o freezer; por
defecto heladera) y el vencimiento se calcula según ese destino. Además sigue
existiendo el paso de heladera a freezer por combinación de partidas tildadas
(`/api/lactancia/freezar`).

> La pantalla del módulo (template, CSS y JS) se trajo entera de la app suelta de
> banco de leche (`C:\Proyectos\lactancia`, publicada en
> `paralasmamas.pythonanywhere.com`). Lo que NO se trajo: el cambio
> español/inglés, las sugerencias por correo, la PWA y el sistema de cuentas
> propio. Las dos apps comparten las mismas 14 columnas de `lactancia_partidas`.

- `LAC_UBICACIONES = ('freezer', 'heladera')`; `LAC_MOTIVOS_CIERRE = ('usada', 'descartada', 'trasladada')`.
- `LAC_PARAMS_NUM` / `LAC_PARAMS_BOOL` → tuplas `(clave_corta, clave_config)` con los parámetros del panel Ajustes. Separadas porque castean distinto: en los numéricos un `0` es un valor válido (`combinar_min_horas = 0` significa "no me lo verifiques"), así que nunca se decide por verdadero/falso.
- `_lac_params(cfg=None)` → dict con los 11 parámetros de config con claves cortas (los 9 numéricos de `LAC_PARAMS_NUM` casteados a int + los 2 booleanos); fallback a DEFAULTS si vienen corruptos.
- `_lac_validar_capacidad(volumen_ml, params)` → lanza `ValueError` si la capacidad de bolsita está activada y el volumen no entra. La usan `crear` y `freezar`. Es un tope declarado por la usuaria, no una regla sanitaria: apagado por defecto.
- `_horas_texto(horas)` → `'40 min'` / `'2 h'` / `'2 h 20 min'`. Para el aviso de cuánto le falta a una partida para poder combinarse.
- `_lac_dia_de_vida(nac, dia)` / `_lac_dia_a_dia(hoy=None)` → base de la descarga CSV. Un renglón por cada día de vida (el día del parto es día 1 y mes 1, como en pediatría). "Extraído" cuenta SOLO la leche `fresca`: una combinada o una bajada es la misma leche cambiando de lugar, contarla otra vez la duplicaría.
- `_lac_muestras(partidas=None, bebe=None)` → una fila por EXTRACCIÓN REAL: `{id, fecha, hora|None, ml, dia_vida|None, mes_vida|None, dia_semana}` (0=lunes). Materia prima del gráfico "Explorar mis datos" del Resumen: con esa lista el navegador cruza cualquier par de variables sin volver a pedir nada (cambiar de eje = reagrupar en el cliente). MISMO criterio de `_lac_dia_a_dia`: solo `tipo` fresca (`(p.get('tipo') or 'fresca')`, así las filas viejas sin tipo no quedan afuera) — contar la combinada o la descongelada inflaría la producción. Las usadas y descartadas SÍ cuentan (se mira lo producido, no lo que queda). Ambos parámetros son opcionales para poder testearla pura; `_lac_payload()` le pasa lo que ya tiene y evita dos consultas. Tests: `tests/test_lactancia_muestras.py`.
- `_lac_consumos(partidas=None, bebe=None)` → una fila por BOLSITA QUE TOMÓ León: `{id, fecha, hora=None, ml, en_jardin, dia_vida|None, mes_vida|None, dia_semana}`. La segunda fuente del gráfico, con los MISMOS nombres de campo que `_lac_muestras` a propósito: así los ejes horizontales sirven para las dos sin una línea extra. Solo `motivo_cierre == 'usada'` (una descartada se tiró, una trasladada cambió de lugar). La fecha es la del **cierre**, no la de extracción — la pregunta es cuándo TOMÓ; de ahí salen también `dia_semana` y la edad. `hora` siempre `None`: el cierre guarda el día y nada más, y la pantalla usa eso para apagar los ejes por hora. `en_jardin` es lo que separa lo tomado en el jardín de lo tomado en casa. Al revés que en `_lac_muestras`, NO filtra por `tipo`: una bolsita se usa una sola vez. Tests: `tests/test_lactancia_consumos.py`.
- `_lac_consumido(p)` → ml que tomó de una bolsita 'usada': `consumido_ml` si se anotó, si no el volumen entero. Regla compartida por el KPI del tablero, `_lac_consumos` y `_lac_dia_a_dia` — estaba escrita tres veces, ahora vive acá.
- `_lac_extraccion_dt(p)` → `datetime` del momento real de extracción (`fecha_extraccion` + `hora_extraccion`; sin hora — solo legacy — cae a las 00:00 de ese día, fallback conservador). Espera dict.
- `_lac_vencimiento(p, params)` → `datetime`, desde la extracción real (issue #48; `cargada` = solo auditoría). Freezer: extracción + N meses (reusa `_act_sumar_intervalo`, clamp fin de mes) al fin del día 23:59:59 (usable el día que vence, igual que el Excel). Heladera: `_lac_extraccion_dt` + N horas — cruza medianoche sin caso especial. **Excepción `tipo='descongelada'`**: `cargada` + `descongelada_horas` — la leche bajada del freezer corre desde que se baja, no desde una extracción que puede ser de hace meses.
- `_lac_estado(p, params, ahora)` → cascada: `motivo_cierre` → ese estado > `vencida` > `vence_pronto` (ventana: freezer en días, heladera en horas; la `descongelada` usa `aviso_descongelada_horas`) > `disponible` | `en_heladera`.
- `_lac_horas_en_heladera(p, ahora)` / `_lac_freezable(p, params, ahora)` / `_lac_freezar_reciente(p, params, ahora)` → antigüedad en heladera (desde la EXTRACCIÓN; la `descongelada` desde `cargada`); si la partida TODAVÍA puede pasar al freezer (abierta, no vencida y **NO `descongelada`** — lo que ya estuvo congelado no se vuelve a congelar); y si lleva menos de `freezar_hasta_horas` (solo define el tildado por defecto del checkbox, no bloquea nada). `_lac_freezable` espera dict (no `sqlite3.Row`).
- **Recordatorio nocturno de bajar bolsitas** (aviso in-app, nunca bloquea): `_lac_recordatorio(cfg=None)` → `{activo, hora}` desde config (fallback a DEFAULTS si la hora viene corrupta). `_lac_bajo_leche_hoy(ahora)` → True si ya hay una partida `descongelada` con `cargada` de hoy (así el recordatorio se autolimpia al bajar algo). `_lac_recordatorio_pendiente(rec=None, ahora=None)` → True si: activo + ya pasó la hora de hoy + hay freezer ABIERTO para bajar + todavía no se bajó ninguna hoy. Lo consumen el provider de notificaciones y `_lac_payload()`.
- `_lac_bebe(cfg=None, ahora=None)` → `{nombre, fecha_nacimiento, edad_texto, mes_de_vida}`. `edad_texto` en meses **y días** ("2 meses y 9 días"; días sueltos vía `_act_sumar_intervalo` para clampear fin de mes); nombre vacío → `"el bebé"`. A propósito NO calcula nada médico (peso/estatura/cuánta leche "debería" tomar).
- `_lac_enriquecer(row, params, ahora)` → dict (incluye `tipo` y `consumido_ml`) + `vencimiento` (ISO), `estado`, `dias_restantes` (freezer) / `horas_restantes` + `horas_en_heladera` + `freezable` + `freezar_reciente` (heladera).
- `_lac_payload()` → `{'freezer': [FIFO], 'heladera': [FIFO], 'historial': [cerradas DESC], 'tablero': {...}, 'params': {...}, 'badge': int, 'recordatorio': {activo,hora,pendiente}, 'bebe': {nombre,fecha_nacimiento,edad_texto,mes_de_vida}, 'muestras': [_lac_muestras], 'consumos': [_lac_consumos]}`. FIFO = vencimiento asc, desempate por hora de extracción y luego id. Tablero: usables = disponible+vence_pronto (vencidas NO suman; la del jardín es leche sana de León, solo guardada allá, y como el jardín es una marca y no un estado ya viene contada acá); trasladadas no cuentan como usadas ni descartadas; heladera separada del freezer. Fuente de TODAS las respuestas AJAX del módulo.
  - **KPIs de ciclo de vida en `tablero`**: `producido_ml` (Σ volumen de las `fresca` — cada extracción UNA vez, ver CONTEXT_DB), `descongelada_ml`, `consumida_ml` (Σ `consumido_ml`, o el volumen si no se anotó) con su desglose `consumida_jardin_ml` / `consumida_fuera_ml` (por la marca `en_jardin` que quedó congelada al cerrar la bolsita; los dos suman siempre el total, y lo usado antes de que la marca existiera cae en "fuera"), `desperdicio_ml` (descartado + lo que sobró en usadas con consumo anotado), `heladera_fresca_ml` / `heladera_descongelada_ml`, y dos de **promedio móvil**: `bolsa_sugerida_ml` (promedio del consumo real anotado) y `dias_stock` (stock usable **de freezer + heladera** — el mismo de `stock_total_ml` — ÷ consumo diario de los últimos 7 días). Los dos últimos devuelven `None` cuando todavía no hay datos — el front muestra "—". **Trampa de la ventana de 7 días**: el consumo semanal es un generador con filtro, así que esa línea SOLO se ejecuta si hay alguna bolsita usada dentro de la ventana. Una base sin usadas recientes (dev) nunca la corre y una con usadas de esta semana (casa) sí — fue el 500 del 2026-09-09, que volteó TODAS las páginas porque el Inicio también pide este payload. Tests: `tests/test_lactancia_tablero.py`, con fechas relativas a hoy a propósito.
- `_home_lactancia_payload()` → `{'heladera': [...], 'freezer_primera': dict|None, 'params': {...}}`. Proyección de `_lac_payload()` para la tarjeta Lactancia del Inicio (todas las de heladera + la primera del freezer, FIFO). Solo recorta — JAMÁS reimplementa vencimientos/estados. La consume `index()` (`lac_home` → `window.LAC_HOME`). `params` viaja porque el form de alta del Inicio es el MISMO partial que el de `/lactancia`: lo necesita para pintar el vencimiento en vivo mientras se carga.
- Badge de nav propio (`_lac_badge_count()` / `inject_lactancia_badge` / `lac_badge`) **eliminado**: lo reemplaza el sistema genérico de notificaciones (`NOTIF_PROVIDERS`, `_notificaciones()`, `inject_notif_badge` → `notif_badge`). Ver `docs/CONTEXT_NOTIFICATIONS.md`. Provider de este módulo: `_notif_lactancia()`, definido junto a los demás helpers `_lac_*`.
- `_lac_parsear_volumen(valor)` / `_lac_parsear_extraccion(form)` / `_lac_parsear_fecha_cierre(valor)` / `_lac_leer_form_alta(form)`: validaciones (ValueError). Volumen int 1..2000; la extracción combinada (fecha + hora) no puede ser futura — es la base del vencimiento (issue #48); ambas ubicaciones exigen fecha/hora de extracción (`cargada` la pone el server, solo auditoría).

## Módulo Rutina — helpers
Rutina diaria de la FAMILIA con horarios en cascada. La familia vive en la base
(`rutina_miembros`) y se carga desde el menú de la propia hoja; sus actividades
en `rutina_actividades`. Para los miembros marcados como bebé la rutina no está
escrita en ningún lado: la GENERA el front (`static/rutina-sueno.js`) a partir
de la edad, del ancla (primera toma del día) y de la hora de inicio de la noche.
El backend persiste solo las DESVIACIONES: ajustes de horario por
`(fecha, etapa, item_id)` (`rutina_ajustes`), duraciones (`rutina_dur`), tareas
añadidas (`rutina_tareas`) e ítems quitados (`rutina_ocultos`), para sincronizar
ambos teléfonos. La cascada se calcula en el front. **La fecha-clave la define
SIEMPRE el cliente** (su fecha local): el server solo filtra por rango y hace
upsert/delete — así no hay ambigüedad de timezone. Convención `fecha = ''` en
tareas/ocultos = permanente (todos los días).
- `_RUT_ETAPA = 'plan'`; `_RUT_ETAPAS = ('plan', 'actual', 'tres', 'guarderia')` — las tres viejas solo se aceptan por las filas históricas (nunca se dropea nada). `_RUT_ROLES = ('mama','papa','hijo','otro')`; `_RUT_COLORES` = tokens de color válidos; `_RUT_ITEM_RE = ^[a-z0-9-]{1,40}$`.
- `_edad_desde(fecha_nacimiento, hoy=None)` → `{fecha_nacimiento, edad_texto, mes_de_vida, dias}`. **Compartido** con Lactancia (`_lac_bebe` lo usa): meses+días hasta los 2 años, después años+meses. Nunca lanza.
- `_rut_edad(fecha_nacimiento, hoy=None)` → lo anterior + `cumple_hoy` / `cumple_anios`. El 29/2 se festeja el 28/2 en los años no bisiestos.
- `_rut_miembros(hoy=None)` → la familia con la edad ya derivada, lista para la UI.
- `_rut_hora_a_min(valor, default)` → `'HH:MM'` a minutos; cae al default si viene basura.
- `_rut_config(cfg=None)` → `{hora_noche, hora_amanecer, noche_min, amanecer_min, cumple_activo}` desde `config.json`.
- `_rut_semana_servidor()` → `(desde, hasta)` ISO, domingo..sábado de la semana de hoy. Solo fallback cuando el cliente no manda rango.
- `_rut_parsear_fecha(valor, campo)` → valida `YYYY-MM-DD` real (strptime); ValueError. `_rut_parsear_fecha_opcional` acepta además `''` (= permanente).
- `_rut_parsear_rango(fuente)` → lee `desde`/`hasta` de form o query; default semana del server; rechaza rango invertido o >31 días.
- `_rut_payload(desde, hasta)` → `{'ajustes': {fecha: {etapa: {item_id: min}}}, 'duraciones': {misma forma, dur_min}, 'miembros': [...], 'actividades': [...], 'config': {...}, 'hoy', 'desde', 'hasta', 'tareas': [...], 'pendientes': [...], 'pendientes_hechas': [...], 'ocultos': [...], 'calendario': [...]}`. Fuente de TODAS las respuestas AJAX del módulo. ⚠ `tareas` y `pendientes` son cosas DISTINTAS que la UI llama igual: `tareas` = `rutina_tareas`, las sueltas CON horario de la línea de tiempo; `pendientes` = `rutina_pendientes`, la lista de Tareas que se tilda. ⚠ `pendientes_hechas` arranca **un día antes de `desde`**: una tarea que no se hizo ayer se arrastra a hoy, así que para saber si hay que mostrarla hace falta el estado de ayer — y el Inicio pide el payload con un rango de UN día. `calendario` = actividades del módulo Calendario (no terminadas) cuya `_act_proxima_fecha()` es HOY, como `{id, nombre, responsable}` — alimenta la tarjeta "Hoy por calendario" de /rutina (ofrece añadirlas a la rutina; NO toca el estado del Calendario).
- `_rut_miembro_id(valor, campo)` → valida contra los miembros activos. Reemplaza a la vieja tupla fija `('leon','mama','papa')`.
- `_rut_ids_lista(valor, campo, excluir=None, tope=8)` → `'3,7'` → `[3, 7]`. Lista de ids de miembros activos, sin repetidos y sin `excluir`; `''` → `[]`. Una sola query para todos (a diferencia de `_rut_miembro_id`, que valida uno). La usan `participantes` de una actividad y `acompanan` de un bebé.
- `_rut_leer_form_ajuste(form)` → `(fecha, etapa, item_id, inicio_min)`. `inicio_min` 0..2879 (las tomas nocturnas cruzan la medianoche). Ya NO hay ítems "derivados no editables": cada ítem tiene id propio y todos se ajustan igual.
- `_rut_leer_form_tarea(form)` → `(etapa, usuario, titulo, emoji, inicio_min, dur, fecha)`. `usuario` pasó a ser el id del miembro (la columna sigue siendo TEXT). Título 1..60 chars, emoji ≤8 chars, inicio 0..1439, dur 5..720.
- `_rut_leer_form_miembro(form)` → `(nombre, rol, es_bebe, fecha_nacimiento, dibujo, color_token, ancla_min, acompanan)`. Nombre 1..40; `es_bebe` solo con `rol='hijo'`; fecha no futura y **obligatoria si es bebé** (sin edad no hay ventana de sueño); `ancla_min` 0..1439. `acompanan` se **fuerza a `''` si `es_bebe=0`** (si no, destildar "es bebé" dejaría un dato fantasma que volvería a aplicarse al re-tildarla); se excluye el propio id y el tope es 3.
- `_rut_bits(valor, regex, campo, defecto)` → valida un patrón de frecuencia contra `_RUT_DIAS_RE` (`^[01]{7}$`) o `_RUT_MESES_RE` (`^[01]{12}$`). **Rechaza el todo-ceros**: una actividad sin ningún día (o sin ningún mes) no aparecería nunca y no habría forma de darse cuenta mirando la pantalla.
- `_rut_leer_rango_anual(form)` → `(desde, hasta, anual)` desde `vig_desde`/`vig_hasta`. Lo comparten actividades y recesos. ⚠ **Si `anual`, NO se comparan las fechas**: un rango anual puede cruzar el año nuevo (una temporada del 1/12 al 28/2 da `hasta < desde` y es válida); `dentroAnual()` en `rutina.js` ya contempla ese caso.
- `_rut_leer_form_pendiente(form)` → `(titulo, dibujo, repite, dias, fecha, responsables)`. Título 1..60. Bifurca ANTES de `_rut_bits`: con `repite=0` no lo llama y deja `dias='0000000'` (si lo llamara, el todo-ceros reventaría). `responsables` usa `_rut_ids_lista` **sin `excluir`** — una tarea no tiene dueño — y la lista vacía es válida (tarea de la casa).
- `_rut_fechas_lista(valor, campo, tope=3)` → `'2026-09-16,2026-09-17'` → lista de fechas válidas, sin repetidos y **ninguna posterior a mañana** (el reloj del teléfono puede estar corrido, pero de ahí a dejar cerrar febrero entero hay un trecho).
- `_rut_barrer_pendientes(hoy)` → corre `cerrar_pendientes_vencidas()` **una vez por día por proceso** (marcador en el global `_RUT_BARRIDO`; NSSM levanta un solo proceso). Lo llama `_rut_payload()`. ⚠ Es una ESCRITURA en un camino de lectura: por eso es idempotente, está acotado por `lookback` y va en `try/except` que nunca propaga — si el barrido falla, la rutina se tiene que ver igual.
- `_rut_leer_form_actividad(form)` → `(miembro_id, titulo, dibujo, inicio_min, dur_min, dias, meses, desde, hasta, anual, nota, participantes)`. Título 1..60, `inicio_min` 0..1439, `dur_min` 5..720, `nota` ≤200. El dueño se descarta de `participantes` (si no, la actividad saldría dos veces en su propia columna).
- `_rut_leer_form_pausa(form)` → `(actividad_id, desde, hasta, anual, motivo)`. Las dos fechas son obligatorias (a diferencia de la vigencia de una actividad, donde `''` = sin límite); `motivo` ≤60.

## Schedulers en hilo
- `iniciar_scheduler_backup()`: chequea cada hora; backup de `fondo.db` 1 vez/día y solo si cambiaron los datos (hash vs `ultimo_backup.json`). Detalle en `CONTEXT_DEPLOY.md`.
- `iniciar_scheduler_cotizacion()`: refresh cotización USD a horarios fijos.
- `iniciar_scheduler_push()` (hilo `push-scheduler`): el motor de avisos automáticos, una vuelta cada `_PUSH_INTERVALO = 600` s. **Ya está conectado al envío**, pero con `push_enabled` en `False` solo loguea `SECO: flanco push ...` lo que mandaría. Prendido manda con frenos (silencio, topes, intervalo entre tandas). Detalle completo en `CONTEXT_PUSH_MOTOR.md`.
- Los tres se inician en `run_flask()`. NO bloquean request loop.
- `iniciar_ngrok()` también es hilo (`ngrok-reintento`): reintenta hasta conectar, ya no bloquea el arranque. Detalle en `CONTEXT_DEPLOY.md` §ngrok.

## Helpers de backup
- `_DB_PATH = database.DB_PATH` (fuente única; ya no hay join hardcodeado a `gastos.db` en `app.py`).
- `_get_backup_dir()`: lee `backup_dir` de config en caliente (sin reiniciar). Si es ruta relativa, la resuelve contra la carpeta del proyecto. Si es vacía, usa `backups/`. **Pasa por `_validar_backup_dir`**: un valor inválido en config.json (editado a mano) NO se usa — cae a `backups` con un `AVISO:` por valor.
- `_validar_backup_dir(valor)` → ruta normalizada o `ValueError` (desde 2026-10). **Solo disco local**: rechaza todo lo que empieza con dos barras (UNC `\\srv\x`, `//srv/x`, `\\?\UNC\...`, `\\.\...`), unidades de red (`_unidad_es_remota` → `GetDriveTypeW == 4`), rutas relativas a una unidad (`C:carpeta`), `:` fuera de la letra, caracteres de control y `<>"|?*`, y más de 260 caracteres. Por qué: con una ruta de red el backup diario (la base entera) se escribía en una máquina ajena y, con el servicio corriendo como LocalSystem, Windows además le entregaba su credencial de red (NTLM). Lo usan Settings (al guardar: `flash` con el motivo y no guarda) y `_get_backup_dir` (al leer). Congelado en `tests/test_backup_dir.py`.
- `hacer_backup_db(motivo, descripcion=None)`: copia `fondo.db` → `fondo_<fecha>[_descripcion].db` y registra hash en `ultimo_backup.json`. Devuelve el nombre del archivo o `None` si falló.
- `_hash_datos_db(ruta)` / `_leer_estado_backup()` / `_guardar_estado_backup()`: detección de cambios (SHA-256 del dump lógico + json de estado).
- `_listar_backups()`: lista los `.db` de la carpeta (más nuevo primero) con `archivo`, `etiqueta` (incluye descripción si la hay), `size_mb`.
- Restore (`api_backups_restaurar`): valida nombre (anti path-traversal), guarda `fondo_<fecha>_pre-restore.db`, luego copia el elegido sobre `fondo.db` (API SQLite).
- Carpeta de backups editable desde Settings vía `accion='guardar_backup_dir'` (POST `/settings`).
- **Compat rename 2026-07** (`gastos.db` → `fondo.db`): `_listar_backups`, `_limpiar_backups_antiguos` y `_ultimo_backup_fecha` filtran por `('fondo_', 'gastos_')` (los dos prefijos rotan juntos por fecha). `_fecha_de_backup` usa regex `^(?:fondo|gastos)_(\d{4}-\d{2}-\d{2})` (ya no slicing de largo fijo, porque el prefijo cambió de longitud) — mismo contrato: `None` si el nombre no matchea.

## Compresión de respuestas (2026-09-21)
`Compress(app)` (flask-compress) justo después de crear la app en `app.py`, antes
de `init_auth`. Es un `after_request` global: comprime HTML, CSS, JS y JSON de
salida. **No hay nada que llamar por ruta** — anda solo.

- Config: toda por defecto. No se tocó `COMPRESS_MIMETYPES` porque la lista de
  fábrica ya cubre `text/javascript`, `text/css`, `text/html`, `application/json`
  y `application/manifest+json`, y deja afuera `.woff2` y `.png` (ya comprimidos).
- Mínimo 500 bytes: respuestas más chicas salen crudas (ej. `/api/saldos`, 445 b).
- Algoritmo lo elige el navegador: Chrome Android → `zstd`, Safari iPhone → `br`.
  **En archivos estáticos no se usa gzip**: flask-compress lo excluye del modo
  streaming (`COMPRESS_ALGORITHM_STREAMING`). HTML sí usa gzip si es
  lo único que acepta el cliente. Ningún navegador actual queda sin comprimir.
- Cache intacto: agrega `Vary: Accept-Encoding` y le pone sufijo de algoritmo al
  ETag (`"...:zstd"`), así la revalidación 304 sigue funcionando por algoritmo.
- Medido en dev: `/resumen` 155 KB → 21 KB, `style.css` 328 KB → 78 KB.

## Cabeceras de seguridad y CSP (2026-10)
Bloque "CABECERAS DE SEGURIDAD + POLÍTICA DE SCRIPTS" de `app.py`, justo después
de `init_auth`: un `after_request` global (`agregar_cabeceras_seguridad`) y un
context processor (`inject_csp_nonce`). **Nada que llamar por ruta** — anda
solo. El porqué de seguridad (amenaza por amenaza) vive en
`docs/CONTEXT_SEGURIDAD.md`; acá, lo que hay que saber para tocar `app.py` o un
template sin romperla. Tests: `tests/test_cabeceras_seguridad.py`.

- **En toda respuesta** (con `setdefault`: si una ruta pone la suya, se la queda):
  `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`,
  `Referrer-Policy: same-origin`, `Cross-Origin-Opener-Policy: same-origin` y
  `Permissions-Policy: camera=(), microphone=(), geolocation=(), payment=(), usb=()`
  (notificaciones y push **no** se bloquean: la app usa Web Push).
- **`Strict-Transport-Security: max-age=31536000`** solo si el pedido llegó por
  https: `X-Forwarded-Proto: https` del túnel (el primero de la lista si hay
  varios proxies) o TLS directo. Nunca en DEV (`http://localhost`).
- **`Content-Security-Policy`** solo en respuestas `text/html` (en JSON, estáticos,
  `/sw.js` y `/manifest.json` no significa nada; reciben las generales y
  conservan Content-Type y `Cache-Control`). Exactamente:
  `default-src 'self'; script-src 'self' 'nonce-<N>'; style-src 'self' 'unsafe-inline'; img-src 'self' data: https://*.googleusercontent.com; font-src 'self'; connect-src 'self'; manifest-src 'self'; worker-src 'self'; frame-src 'none'; frame-ancestors 'none'; object-src 'none'; base-uri 'self'; form-action 'self'`.
  `data:` en `img-src` por el favicon (SVG en un data-URI); `googleusercontent`
  por la foto de perfil de Google. Los tests comparan la cadena carácter por
  carácter: un cambio en `_csp_politica()` obliga a tocar el test a propósito.
- **`'unsafe-inline'` SOLO en estilos**: hay cientos de `style=""` y un `<style>`
  con la paleta. Lo que se bloquea es código; un estilo no ejecuta. Nunca
  agregarlo (ni `'unsafe-eval'`) a `script-src` para "arreglar" un bloqueo: se
  arregla el template.
- **Contrato del nonce con los templates**: `csp_nonce` (str) llega a TODOS los
  templates —también a `login.html`, que renderiza el blueprint `auth` y no
  extiende `base.html`— por `inject_csp_nonce`. Es un valor por pedido
  (`secrets.token_urlsafe(16)`, perezoso, guardado en `flask.g`): el template y
  la cabecera de ESE pedido leen el mismo. **Todo `<script>` inline lleva
  `nonce="{{ csp_nonce }}"`. Prohibidos: handlers inline (`onclick=`...), URLs
  `javascript:`, `eval()`, `new Function()` y `setTimeout('texto')`.** Si un
  template los trae el navegador los bloquea en silencio (el servidor ve un 200):
  se ve como un botón muerto y, en la consola, `Refused to execute inline
  script/event handler ... Content Security Policy`.
- **Tope por pedido: 1 MB** (`app.config['MAX_CONTENT_LENGTH']`). Un cuerpo más
  grande → `413` sin leerlo ni escribir temporales en disco (si viene por chunks,
  sin tamaño declarado, se corta al llegar al tope). Existe por `/logout`:
  es pública y lee `request.form`, y un multipart gigante sin tope se volcaba al
  disco sin login. Ninguna ruta recibe archivos y lo más grande que viaja es el
  form de la paleta (~2 KB). Si una ruta necesita más, se sube **solo para ella**
  (`request.max_content_length = ...`), no el tope global.

## Modo servicio (Windows)
`app.py` no tiene comandos de servicio propios. En producción NSSM envuelve
`python app.py` (mismo entry point que dev). Ver `docs/CONTEXT_DEPLOY.md`.

## Reglas específicas backend
1. **Toda ruta que muta DB debe responder a AJAX y a request normal** (formulario sin JS sigue funcionando).
2. **Cálculo USD**: usar `_calcular_monto_usd`. No reimplementar.
3. **Sueldo + factor**: si `tipo='ingreso'` y `categoria='sueldo'`, guardar `factor_aplicado = cfg['factor_sueldo']` (default 0.7). El cálculo de saldos lo aplica.
4. **Cuotas**: si `cuotas_checkbox` y `total_cuotas`, se crea fila en `gastos_fijos` con `es_cuota=1`. Categoría `Fijo` con `gasto_fijo` existente avanza la cuota.
5. **Cambio**: tipo `cambio` genera 2 inserts. Movimiento 1 = gasto en moneda origen. Movimiento 2 = ingreso en moneda destino. Categoría = `Cambio`.
6. **backup_dir**: clave config editable desde Settings. Default `"backups"` (relativo). `_get_backup_dir()` lo resuelve en caliente; cambio aplica sin reiniciar. **Solo carpetas de disco local** (`_validar_backup_dir`).
8. **Entrada validada, salida escapada** (2026-10): toda ruta que guarda datos del usuario valida en el servidor (enumerados por lista blanca, números finitos, fechas reales, largos máximos) con `ValueError` → 400 ANTES de escribir. Los datos que viajan a un `<script>` van con `| tojson`, nunca `| safe`. Ver `docs/CONTEXT_SEGURIDAD.md`.
7. **Checkbox "Personal"**: leerlo SIEMPRE con `_leer_personal_form`, nunca `request.form.get('personal')` a mano — ahí vive la validación. Con `es_personal` en `True`: no se guarda `factor_aplicado`, no se crean ni se avanzan cuotas, y el JSON lleva `personal` en la raíz → el front sabe que la fila NO va a la tabla del fondo. En `/editar` el form manda además `ambito_presente=1`: sin esa marca `personal=None` y la columna queda igual.

## Al modificar este dominio, actualizar:
- Esta tabla de rutas (sección "Mapa de rutas").
- Si cambia un helper, actualizar la sección "Helpers internos clave".
- Si cambia el flujo de un tipo de movimiento, actualizar "Reglas específicas backend".
