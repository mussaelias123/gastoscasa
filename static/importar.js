/*
================================================================================
ARCHIVO: static/importar.js  —  popup "Bulk import" de /gastos
================================================================================
Elegir Excel → vista previa → Importar. Lee y valida el SERVIDOR; acá solo se
muestra lo que contesta.

  POST /api/gastos/importar  (archivo)               → vista previa, no guarda
  POST /api/gastos/importar  (archivo, confirmar=1)  → guarda todo o nada

El archivo se lee a memoria al elegirlo y se mandan ESOS bytes las dos veces: si
el Excel se vuelve a guardar en el medio, se importa lo que se vio.

DOM con createElement + textContent: no hay HTML que escapar.
================================================================================
*/
(function () {
    var MAX_BYTES = 1000 * 1000;   // tope del servidor: 1 MB por pedido (app.py)
    var PERSONAS = { elias: 'Elías', mari: 'Mari' };
    var MONEDAS  = { ars: 'AR$', usd: 'USD' };
    var TIPOS    = { gasto: 'Gasto', ingreso: 'Ingreso', cambio: 'Cambio' };

    var boton = document.getElementById('btn-importar');
    var modal = document.getElementById('modal-importar');
    if (!boton || !modal) return;

    var entrada     = document.getElementById('imp-archivo');
    var btnElegir   = document.getElementById('imp-elegir');
    var btnImportar = document.getElementById('imp-importar');
    var btnCerrar   = document.getElementById('imp-cerrar');
    var nombre      = document.getElementById('imp-nombre');
    var resumen     = document.getElementById('imp-resumen');
    var error       = document.getElementById('imp-error');
    var titulos     = document.getElementById('imp-titulos');
    var lista       = document.getElementById('imp-lista');

    var archivo = null;      // {bytes: Blob, nombre} de la vista previa actual
    var ocupado = false;
    var importado = false;   // ya se guardó: al cerrar, recargar la página

    function crear(etiqueta, clase, texto) {
        var el = document.createElement(etiqueta);
        if (clase) el.className = clase;
        if (texto !== undefined) el.textContent = texto;
        return el;
    }

    function mensaje(texto) {
        titulos.hidden = true;
        lista.textContent = '';
        lista.appendChild(crear('p', 'cat-vacio', texto));
    }

    function avisar(texto) {
        error.textContent = texto || '';
        error.hidden = !texto;
    }

    function trabajar(si) {
        ocupado = si;
        btnElegir.disabled = si;
        btnImportar.disabled = si;
        btnCerrar.disabled = si;
    }

    function plural(n, uno, varios) { return n + ' ' + (n === 1 ? uno : varios); }

    // ── Red ────────────────────────────────────────────────────────────────

    function mandar(confirmar) {
        var datos = new FormData();
        datos.append('archivo', archivo.bytes, archivo.nombre);
        if (confirmar) datos.append('confirmar', '1');
        return fetch('/api/gastos/importar', {
            method: 'POST',
            headers: { 'X-Requested-With': 'XMLHttpRequest' },
            body: datos
        }).then(function (respuesta) {
            return respuesta.json().catch(function () {
                // Sesión vencida: en vez de JSON llega la página de login.
                throw new Error('No se pudo hablar con el servidor. Recargá la página.');
            });
        }).then(function (r) {
            if (!r.ok) throw new Error(r.error || 'No se pudo leer el Excel.');
            return r;
        });
    }

    // ── Vista previa ───────────────────────────────────────────────────────

    function badge(clase, valor, nombres) {
        // En una fila con error el valor puede ser cualquier texto: va sin badge.
        if (!Object.prototype.hasOwnProperty.call(nombres, valor)) return crear('span', '', valor);
        var color = (clase === 'moneda' ? 'badge-moneda-' : 'badge-') + valor;
        return crear('span', 'badge-' + clase + ' ' + color, nombres[valor]);
    }

    function linea(f) {
        var fila = crear('div', 'imp-fila');
        fila.appendChild(crear('span', 'imp-numero', String(f.fila)));
        fila.appendChild(crear('span', 'imp-fecha', f.fecha));

        var desc = crear('span', 'imp-desc', f.descripcion);
        var notas = f.detalle.slice();
        if (f.repetido) notas.push('⚠ Ya hay uno igual');
        if (notas.length) desc.appendChild(crear('span', 'imp-nota', notas.join(' · ')));
        if (f.error) desc.appendChild(crear('span', 'imp-nota imp-motivo', f.error));
        fila.appendChild(desc);

        var info = crear('span', 'imp-info');
        if (f.persona) info.appendChild(badge('persona', f.persona, PERSONAS));
        if (f.moneda)  info.appendChild(badge('moneda', f.moneda, MONEDAS));
        if (f.tipo)    info.appendChild(badge('tipo', f.tipo, TIPOS));
        fila.appendChild(info);

        fila.appendChild(crear('span', 'imp-categoria', f.categoria));
        fila.appendChild(crear('span', 'imp-monto', f.monto));

        if (f.error) fila.classList.add('imp-con-error');
        else if (f.repetido) fila.classList.add('imp-repetida');
        return fila;
    }

    function mostrar(r) {
        lista.textContent = '';
        titulos.hidden = false;
        // Primero lo que hay que mirar: errores, repetidos, el resto.
        function peso(f) { return f.error ? 0 : (f.repetido ? 1 : 2); }
        r.filas.slice().sort(function (a, b) {
            return peso(a) - peso(b) || a.fila - b.fila;
        }).forEach(function (f) { lista.appendChild(linea(f)); });

        var partes = [plural(r.filas.length, 'movimiento', 'movimientos')].concat(r.totales);
        if (r.repetidos) partes.push(plural(r.repetidos, 'posible repetido', 'posibles repetidos'));
        resumen.textContent = partes.join(' · ');

        avisar(r.errores
            ? plural(r.errores, 'fila tiene un error', 'filas tienen errores') +
              '. Corregí el Excel y volvé a elegirlo: hasta entonces no se carga nada.'
            : '');
        btnImportar.hidden = r.errores > 0;
        btnImportar.textContent = 'Importar ' + r.filas.length;
    }

    function previsualizar(elegido) {
        limpiar();
        nombre.textContent = elegido.name;
        if (elegido.size > MAX_BYTES) {
            avisar('El archivo es demasiado grande (máximo 1 MB).');
            return;
        }
        trabajar(true);
        mensaje('Leyendo…');
        elegido.arrayBuffer().then(function (bytes) {
            archivo = { bytes: new Blob([bytes]), nombre: elegido.name };
            return mandar(false);
        }).then(mostrar).catch(function (e) {
            limpiar();
            nombre.textContent = elegido.name;
            avisar(e.message);
        }).then(function () { trabajar(false); });
    }

    function importar() {
        if (ocupado || !archivo) return;
        trabajar(true);
        avisar('');
        mandar(true).then(function (r) {
            if (!r.importados) { mostrar(r); return; }
            limpiar();
            importado = true;
            btnElegir.hidden = true;
            mensaje('✓ ' + plural(r.importados, 'movimiento importado.', 'movimientos importados.'));
        }).catch(function (e) {
            avisar(e.message);
        }).then(function () {
            trabajar(false);
            if (importado) btnCerrar.focus();
        });
    }

    // ── Abrir y cerrar ─────────────────────────────────────────────────────

    function limpiar() {
        archivo = null;
        nombre.textContent = '';
        resumen.textContent = '';
        btnImportar.hidden = true;
        avisar('');
        mensaje('Descargá el template, completalo y elegí el Excel. ' +
                'Antes de guardar vas a ver todo lo que se carga.');
    }

    function abrir() {
        limpiar();
        modal.hidden = false;
        btnElegir.focus();
    }

    function cerrar() {
        if (ocupado) return;
        if (importado) { window.location.reload(); return; }
        modal.hidden = true;
        boton.focus();
    }

    boton.addEventListener('click', abrir);
    btnCerrar.addEventListener('click', cerrar);
    btnImportar.addEventListener('click', importar);
    btnElegir.addEventListener('click', function () { entrada.click(); });
    entrada.addEventListener('change', function () {
        var elegido = entrada.files[0];
        entrada.value = '';   // si no, volver a elegir el mismo Excel no avisa
        if (elegido) previsualizar(elegido);
    });
    modal.addEventListener('click', function (e) {
        if (e.target === modal) cerrar();
    });
    document.addEventListener('keydown', function (e) {
        if (e.key === 'Escape' && !modal.hidden) cerrar();
    });
})();
