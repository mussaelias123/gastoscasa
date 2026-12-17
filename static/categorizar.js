/*
================================================================================
ARCHIVO: static/categorizar.js  —  popup "Categorizar" de /gastos
================================================================================
Muestra TODOS los gastos del fondo sin categoría (no solo los del mes que se
está mirando), agrupados por descripción parecida, y los categoriza sin
recargar la página.

  GET  /api/gastos/sin-categoria  → grupos + sugerencias (agrupa el servidor)
  POST /api/gastos/categorizar    → ids + categoria + anterior

Cada fila guarda en `categoria` lo que ya quedó en la base (null = pendiente).
Todo cambio se manda con `anterior` = lo que creemos que hay ahora: el servidor
solo toca las filas que siguen así, y si alguna cambió por otro lado se vuelve
a pedir la lista.

Todo el DOM se arma con createElement + textContent: no hay HTML que escapar.
================================================================================
*/
(function () {
    var SIN = 'No Definido';

    var boton = document.getElementById('btn-categorizar');
    var modal = document.getElementById('modal-categorizar');
    if (!boton || !modal) return;

    var lista    = document.getElementById('cat-lista');
    var titulos  = document.getElementById('cat-titulos');
    var contador = document.getElementById('cat-contador');
    var error    = document.getElementById('cat-error');
    var btnTodas = document.getElementById('cat-aceptar-todas');
    var btnCerrar = document.getElementById('cat-cerrar');

    var grupos = [];
    var categorias = [];
    var ocupado = false;

    // ── Red ────────────────────────────────────────────────────────────────

    function leerJson(respuesta) {
        return respuesta.json().catch(function () {
            // Sesión vencida: en vez de JSON llega la página de login.
            throw new Error('No se pudo hablar con el servidor. Recargá la página.');
        }).then(function (datos) {
            if (!datos.ok) throw new Error(datos.error || 'No se pudo guardar.');
            return datos;
        });
    }

    function cargar() {
        return fetch('/api/gastos/sin-categoria', { cache: 'no-store' })
            .then(leerJson)
            .then(function (datos) {
                categorias = datos.categorias;
                grupos = datos.grupos;
                grupos.forEach(function (g) {
                    g.abierto = false;
                    g.filas.forEach(function (f) { f.categoria = null; });
                });
            });
    }

    function mandar(filas, categoria, anterior) {
        var datos = new URLSearchParams();
        datos.set('ids', filas.map(function (f) { return f.id; }).join(','));
        datos.set('categoria', categoria);
        datos.set('anterior', anterior);
        return fetch('/api/gastos/categorizar', {
            method: 'POST',
            headers: { 'X-Requested-With': 'XMLHttpRequest' },
            body: datos
        }).then(leerJson).then(function (respuesta) {
            filas.forEach(function (f) {
                if (respuesta.ids.indexOf(f.id) === -1) return;
                f.categoria = categoria === SIN ? null : categoria;
                actualizarTabla(f.id, categoria);
            });
            return filas.length - respuesta.ids.length;
        });
    }

    // Aplica una lista de cambios [{filas, categoria}]. Se agrupan por
    // (categoría nueva, categoría actual) porque cada POST lleva un `anterior`.
    function aplicar(cambios) {
        if (ocupado) return;
        var pedidos = {};
        cambios.forEach(function (c) {
            c.filas.forEach(function (f) {
                var anterior = f.categoria || SIN;
                if (anterior === c.categoria) return;
                var clave = c.categoria + '\n' + anterior;
                (pedidos[clave] = pedidos[clave] ||
                    { filas: [], categoria: c.categoria, anterior: anterior }).filas.push(f);
            });
        });

        ocupado = true;
        error.hidden = true;
        render();

        var sinTocar = 0;
        Object.keys(pedidos).reduce(function (cadena, clave) {
            var p = pedidos[clave];
            return cadena
                .then(function () { return mandar(p.filas, p.categoria, p.anterior); })
                .then(function (n) { sinTocar += n; });
        }, Promise.resolve()).then(function () {
            if (!sinTocar) return;
            return cargar().then(function () {
                avisar('Algunos gastos habían cambiado por otro lado. Actualicé la lista.');
            });
        }).catch(function (e) {
            avisar(e.message);
        }).then(function () {
            ocupado = false;
            render();
        });
    }

    // La fila de la tabla de atrás, si está en la vista actual.
    function actualizarTabla(id, categoria) {
        var fila = document.querySelector('#tabla-movimientos tr[data-id="' + id + '"]');
        if (!fila || fila.classList.contains('fila-editando')) return;
        fila.dataset.categoria = categoria;
        var celda = fila.querySelector('td[data-label="Categoría"]');
        if (celda) celda.textContent = categoria;
    }

    function avisar(mensaje) {
        error.textContent = mensaje;
        error.hidden = false;
    }

    // ── Pantalla ───────────────────────────────────────────────────────────

    function crear(etiqueta, clase, texto) {
        var el = document.createElement(etiqueta);
        if (clase) el.className = clase;
        if (texto !== undefined) el.textContent = texto;
        return el;
    }

    function pendientes(filas) {
        return filas.filter(function (f) { return !f.categoria; });
    }

    function guardadas(filas) {
        return filas.filter(function (f) { return f.categoria; });
    }

    function desplegable(valor, textoVacio, nombre, alElegir) {
        var select = crear('select', 'cat-select');
        select.setAttribute('aria-label', 'Categoría de ' + nombre);
        select.disabled = ocupado;
        if (!valor) {
            var vacia = crear('option', '', textoVacio);
            vacia.value = '';
            vacia.disabled = true;
            vacia.selected = true;
            select.appendChild(vacia);
        }
        categorias.forEach(function (c) {
            var opcion = crear('option', '', c);
            opcion.value = c;
            opcion.selected = c === valor;
            select.appendChild(opcion);
        });
        select.addEventListener('change', function () { alElegir(select.value); });
        return select;
    }

    function accion(filas, sugerida, nombre) {
        var celda = crear('span', 'cat-accion');
        var faltan = pendientes(filas);
        var listas = guardadas(filas);
        if (faltan.length && sugerida) {
            var ok = crear('button', 'btn btn-acento cat-btn', '✓');
            ok.type = 'button';
            ok.title = 'Aceptar “' + sugerida + '”';
            ok.setAttribute('aria-label', 'Aceptar ' + sugerida + ' para ' + nombre);
            ok.disabled = ocupado;
            ok.addEventListener('click', function () {
                aplicar([{ filas: faltan, categoria: sugerida }]);
            });
            celda.appendChild(ok);
        } else if (listas.length) {
            var deshacer = crear('button', 'cat-deshacer', 'Deshacer');
            deshacer.type = 'button';
            deshacer.disabled = ocupado;
            deshacer.addEventListener('click', function () {
                aplicar([{ filas: listas, categoria: SIN }]);
            });
            celda.appendChild(deshacer);
        }
        return celda;
    }

    function lineaGrupo(grupo) {
        var varias = grupo.filas.length > 1;
        var faltan = pendientes(grupo.filas);
        var fila = crear('div', 'cat-fila cat-grupo');

        if (varias) {
            var abrirBtn = crear('button', 'cat-toggle', grupo.abierto ? '▾' : '▸');
            abrirBtn.type = 'button';
            abrirBtn.setAttribute('aria-expanded', String(grupo.abierto));
            abrirBtn.setAttribute('aria-label', 'Ver los gastos de ' + grupo.nombre);
            abrirBtn.addEventListener('click', function () {
                grupo.abierto = !grupo.abierto;
                render();
            });
            fila.appendChild(abrirBtn);
        } else {
            fila.appendChild(crear('span', 'cat-toggle'));
        }

        var nombre = crear('span', 'cat-desc', grupo.nombre);
        if (varias) nombre.appendChild(crear('span', 'cat-cantidad', ' (' + grupo.filas.length + ')'));
        fila.appendChild(nombre);
        fila.appendChild(crear('span', 'cat-monto', grupo.monto));

        var valor = null, vacio = 'Elegir…';
        if (faltan.length) {
            valor = grupo.sugerida;
        } else {
            var distintas = grupo.filas.map(function (f) { return f.categoria; })
                .filter(function (c, i, todas) { return todas.indexOf(c) === i; });
            if (distintas.length === 1) valor = distintas[0];
            else vacio = 'Varias';
        }
        // Con pendientes, el desplegable del grupo toca solo esas (no pisa lo
        // que se le puso a una fila suelta). Sin pendientes, cambia todas.
        fila.appendChild(desplegable(valor, vacio, grupo.nombre, function (elegida) {
            aplicar([{ filas: faltan.length ? faltan : grupo.filas, categoria: elegida }]);
        }));
        fila.appendChild(accion(grupo.filas, grupo.sugerida, grupo.nombre));

        if (!faltan.length) fila.classList.add('cat-guardada');
        else if (grupo.sugerida) fila.classList.add('cat-sugerida');
        return fila;
    }

    function lineaGasto(grupo, gasto) {
        var fila = crear('div', 'cat-fila cat-gasto');
        fila.appendChild(crear('span', 'cat-toggle'));
        fila.appendChild(crear('span', 'cat-desc', gasto.descripcion));
        fila.appendChild(crear('span', 'cat-monto', gasto.monto));
        fila.appendChild(desplegable(gasto.categoria || grupo.sugerida, 'Elegir…',
            gasto.descripcion, function (elegida) {
                aplicar([{ filas: [gasto], categoria: elegida }]);
            }));
        fila.appendChild(accion([gasto], grupo.sugerida, gasto.descripcion));
        if (gasto.categoria) fila.classList.add('cat-guardada');
        else if (grupo.sugerida) fila.classList.add('cat-sugerida');
        return fila;
    }

    function render() {
        lista.textContent = '';
        var total = 0, faltan = 0, sugeridas = 0;
        grupos.forEach(function (grupo) {
            var n = pendientes(grupo.filas).length;
            total += grupo.filas.length;
            faltan += n;
            if (grupo.sugerida) sugeridas += n;
            lista.appendChild(lineaGrupo(grupo));
            if (grupo.abierto && grupo.filas.length > 1) {
                grupo.filas.forEach(function (g) { lista.appendChild(lineaGasto(grupo, g)); });
            }
        });

        titulos.hidden = !total;
        if (!total) {
            lista.appendChild(crear('p', 'cat-vacio', 'No hay gastos sin categoría.'));
            contador.textContent = '';
        } else if (!faltan) {
            contador.textContent = 'Todo categorizado';
        } else {
            contador.textContent = faltan === total
                ? total + (total === 1 ? ' gasto' : ' gastos')
                : 'Quedan ' + faltan + ' de ' + total;
        }
        btnTodas.hidden = !sugeridas;
        btnTodas.disabled = ocupado;
        btnTodas.textContent = 'Aceptar sugeridas (' + sugeridas + ')';
    }

    // ── Abrir y cerrar ─────────────────────────────────────────────────────

    function abrir() {
        modal.hidden = false;
        error.hidden = true;
        grupos = [];
        lista.textContent = '';
        lista.appendChild(crear('p', 'cat-vacio', 'Cargando…'));
        titulos.hidden = true;
        btnTodas.hidden = true;
        contador.textContent = '';
        btnCerrar.focus();
        cargar().then(render).catch(function (e) {
            lista.textContent = '';
            avisar(e.message);
        });
    }

    function cerrar() {
        modal.hidden = true;
        boton.focus();
    }

    boton.addEventListener('click', abrir);
    btnCerrar.addEventListener('click', cerrar);
    modal.addEventListener('click', function (e) {
        if (e.target === modal) cerrar();
    });
    document.addEventListener('keydown', function (e) {
        if (e.key === 'Escape' && !modal.hidden) cerrar();
    });

    btnTodas.addEventListener('click', function () {
        aplicar(grupos
            .filter(function (g) { return g.sugerida; })
            .map(function (g) { return { filas: pendientes(g.filas), categoria: g.sugerida }; }));
    });
})();
