# =============================================================================
# ARCHIVO: tests/test_importar_excel.py
# =============================================================================
#
# El popup "Bulk import" de /gastos: plantilla, vista previa e importacion.
#
# Lo que se cuida: que una fila del Excel guarde EXACTAMENTE lo que guarda
# /agregar, que la vista previa no escriba nada, y que una fila mala no deje
# media importacion en la base.
#
# COMO CORRER:
#       python -m unittest tests.test_importar_excel -v
#
# =============================================================================

import io
import unittest.mock
import zipfile
from datetime import date, datetime

from openpyxl import Workbook, load_workbook

from tests.test_validacion_movimientos import BaseMovimientos

import app as app_module
import database

COLUMNAS = list(app_module._IMPORTAR_NOMBRES)


def _fila(**cambios):
    fila = dict(fecha=date(2026, 9, 15), descripcion='Supermercado', tipo='gasto',
                moneda='ars', monto=15000.5, categoria='Comida y bebida', persona='mari')
    fila.update(cambios)
    return fila


def _cambio(**cambios):
    return _fila(**{**dict(tipo='cambio', categoria=None, monto=150000,
                           persona_final='elias', moneda_final='usd', monto_final=100),
                    **cambios})


def _excel(*filas, columnas=COLUMNAS, hoja='movimientos'):
    libro = Workbook()
    ws = libro.active
    ws.title = hoja
    ws.append(columnas)
    for f in filas:
        ws.append([f.get(c) for c in columnas])
    salida = io.BytesIO()
    libro.save(salida)
    return salida.getvalue()


class BaseImportar(BaseMovimientos):

    def setUp(self):
        super().setUp()
        # Sin esto, cada test dejaria un backup en la carpeta de la maquina.
        parche = unittest.mock.patch.object(app_module, 'hacer_backup_db')
        self.backup = parche.start()
        self.addCleanup(parche.stop)

    def mandar(self, contenido, confirmar=False, nombre='x.xlsx'):
        datos = {'archivo': (io.BytesIO(contenido), nombre)}
        if confirmar:
            datos['confirmar'] = '1'
        return self.client.post('/api/gastos/importar', data=datos,
                                content_type='multipart/form-data')

    def previa(self, *filas):
        r = self.mandar(_excel(*filas))
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        return r.get_json()

    def importar(self, *filas):
        r = self.mandar(_excel(*filas), confirmar=True)
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        return r.get_json()

    def motivo(self, **cambios):
        """El error de la unica fila del Excel."""
        return self.previa(_fila(**cambios))['filas'][0]['error']


class TestIgualQueAgregar(BaseImportar):
    """Cada caso se carga por los dos caminos y tiene que quedar la misma fila."""

    CASOS = {
        'gasto': _fila(),
        'dolares': _fila(moneda='usd', monto=12.34),
        'envio': _fila(costo_envio=500),
        'sueldo': _fila(tipo='ingreso', categoria='Sueldo', monto=1000000),
        'personal': _fila(personal=1),
        'personal en cero': _fila(personal=0),
        'cuotas': _fila(total_cuotas=6),
        'fijo': _fila(categoria='Fijo', descripcion='Netflix'),
        'cambio de moneda': _cambio(),
        'cambio de persona': _cambio(moneda_final='ars', monto_final=None),
        'cambio personal': _cambio(personal=1, persona_final='mari'),
    }

    def _vaciar(self):
        con = database.conectar()
        con.execute('DELETE FROM movimientos')
        con.execute('DELETE FROM gastos_fijos')
        con.execute("DELETE FROM sqlite_sequence")
        con.commit()
        con.close()

    def test_misma_fila(self):
        for nombre, fila in self.CASOS.items():
            with self.subTest(nombre):
                self._vaciar()
                form = {k: str(v) for k, v in fila.items() if v is not None}
                if 'total_cuotas' in form:
                    form['cuotas_checkbox'] = '1'
                r = self.post_agregar(datos=form)
                self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
                esperado = self.filas(), self.filas('gastos_fijos')

                self._vaciar()
                self.assertEqual(self.importar(fila)['importados'], 1)
                obtenido = self.filas(), self.filas('gastos_fijos')
                self.assertEqual(obtenido, esperado)

    def test_dos_cuotas_del_mismo_fijo_avanzan_de_a_una(self):
        """La segunda fila tiene que ver lo que hizo la primera, sin commit."""
        database.agregar_gasto_fijo_cuotas('Heladera', 6)
        fila = _fila(descripcion='Heladera', categoria='Fijo')
        self.importar(fila, _fila(**{**fila, 'fecha': date(2026, 10, 15)}))
        self.assertEqual([f['cuota_numero'] for f in self.filas()], [2, 3])
        self.assertEqual(self.filas('gastos_fijos')[0]['cuota_actual'], 3)


class TestPreviaYTodoONada(BaseImportar):

    def test_la_previa_no_escribe(self):
        r = self.previa(_fila(), _fila(total_cuotas=3, descripcion='Tele'), _cambio())
        self.assertEqual(r['importados'], 0)
        self.assertEqual((r['errores'], len(r['filas'])), (0, 3))
        self.assertEqual(self.filas(), [])
        self.assertEqual(self.filas('gastos_fijos'), [])
        self.backup.assert_not_called()

    def test_una_fila_mala_frena_todas(self):
        r = self.importar(_fila(), _fila(total_cuotas=3), _fila(monto=-1))
        self.assertEqual((r['importados'], r['errores']), (0, 1))
        self.assertEqual(r['filas'][2]['fila'], 4)
        self.assertIn('no puede ser negativo', r['filas'][2]['error'])
        self.assertEqual(self.filas(), [])
        self.assertEqual(self.filas('gastos_fijos'), [])
        self.backup.assert_not_called()

    def test_un_fallo_a_mitad_de_la_escritura_deshace_todo(self):
        real, llamadas = database.agregar_movimiento, []

        def falla_en_la_ultima(*a, **k):
            llamadas.append(1)
            if len(llamadas) == 4:      # 2 de la previa + 2 de la escritura
                raise RuntimeError('disco')
            return real(*a, **k)

        with unittest.mock.patch.object(database, 'agregar_movimiento', falla_en_la_ultima):
            r = self.mandar(_excel(_fila(), _fila()), confirmar=True)
        self.assertEqual(r.status_code, 500)
        self.assertEqual(self.filas(), [])

    def test_hace_un_backup_antes_de_escribir(self):
        self.backup.side_effect = lambda *a: self.assertEqual(self.filas(), [])
        self.importar(_fila())
        self.backup.assert_called_once()

    def test_sin_cotizacion_es_un_error_de_la_fila(self):
        self.con_config(cotizacion_valor=0)
        r = self.importar(_fila(moneda='usd'), _fila())
        self.assertIsNone(r['filas'][0]['error'])
        self.assertTrue(r['filas'][1]['error'])
        self.assertEqual(self.filas(), [])

    def test_totales_y_detalle(self):
        r = self.previa(_fila(monto=1000), _fila(monto=500),
                        _fila(tipo='ingreso', categoria='Sueldo', monto=1000), _cambio())
        self.assertEqual(r['totales'], ['Gastos: $ 1.500', 'Ingresos: $ 1.000'])
        self.assertEqual(r['filas'][2]['detalle'], ['Al fondo entran $ 700 (× 0.7)'])
        self.assertEqual(r['filas'][3]['detalle'], ['→ Elías recibe USD 100,00'])


class TestRepetidos(BaseImportar):

    def test_avisa_pero_deja_importar(self):
        self.importar(_fila())
        r = self.importar(_fila(descripcion='SUPERMERCADO'), _fila(monto=1))
        self.assertEqual([f['repetido'] for f in r['filas']], [True, False])
        self.assertEqual(r['importados'], 2)

    def test_tambien_dentro_del_mismo_excel(self):
        r = self.previa(_fila(), _fila())
        self.assertEqual([f['repetido'] for f in r['filas']], [False, True])

    def test_un_cambio_repetido(self):
        self.importar(_cambio())
        self.assertEqual(self.previa(_cambio())['repetidos'], 1)

    def test_otro_bolsillo_no_es_repetido(self):
        self.importar(_fila(persona='elias'))
        self.assertEqual(self.previa(_fila(persona='elias', personal=1))['repetidos'], 0)

    def test_no_delata_la_cuenta_personal_del_otro(self):
        """La sesion es de Elias: no puede averiguar que cargo Mari en la suya."""
        self.importar(_fila(personal=1), _fila(personal=1, persona='elias'))
        r = self.previa(_fila(personal=1), _fila(personal=1, persona='elias'))
        self.assertEqual([f['repetido'] for f in r['filas']], [False, True])


class TestFilasInvalidas(BaseImportar):

    def test_motivos(self):
        casos = [
            (dict(fecha=None), 'Falta la fecha'),
            (dict(fecha='15/09/2026'), 'La fecha no es válida'),
            (dict(fecha=46280), 'La fecha no es válida'),
            (dict(descripcion=None), 'Falta la descripción'),
            (dict(tipo='Gasto'), 'Elegí un tipo válido'),
            (dict(moneda='AR$'), 'Elegí una moneda válida'),
            (dict(persona=None), 'Elegí una persona válida'),
            (dict(monto=None), 'Falta el monto'),
            (dict(monto='1.234'), 'monto tiene que ser un número'),   # float('1.234') = 1,234
            (dict(monto=True), 'monto tiene que ser un número'),
            (dict(categoria=None), 'Falta la categoría'),
            (dict(categoria='Comida'), 'La categoría "Comida" no existe'),
            (dict(categoria='Sueldo'), 'no existe para un gasto'),
            (dict(personal='SI'), 'personal tiene que ser 0 o 1'),
            (dict(personal=1, categoria='Fijo'), 'Los gastos fijos son del fondo'),
            (dict(personal=1, total_cuotas=3), 'Las cuotas son del fondo'),
            (dict(total_cuotas=2.5), 'La cantidad de cuotas'),
            (dict(monto_final=5), 'monto_final no va en un movimiento de tipo gasto'),
            (dict(tipo='ingreso', categoria='Otros', costo_envio=5), 'costo_envio no va'),
        ]
        for cambios, texto in casos:
            with self.subTest(**{k: str(v) for k, v in cambios.items()}):
                self.assertIn(texto, self.motivo(**cambios) or '(sin error)')

    def test_motivos_de_un_cambio(self):
        for cambios, texto in [
            (dict(categoria='Otros'), 'categoria no va'),
            (dict(persona_final=None), 'Elegí una persona final'),
            (dict(monto_final=None), 'Falta el monto final'),
        ]:
            with self.subTest(**{k: str(v) for k, v in cambios.items()}):
                self.assertIn(texto, self.motivo(**_cambio(**cambios)) or '(sin error)')

    def test_celdas_que_valen(self):
        for cambios, columna, esperado in [
            (dict(fecha=datetime(2026, 9, 15, 23, 59)), 'fecha', '2026-09-15'),
            (dict(fecha='2026-09-15'), 'fecha', '2026-09-15'),
            (dict(descripcion=1234), 'descripcion', '1234'),
            (dict(monto=0), 'monto', 0.0),
            (dict(personal='1'), 'personal', 1),
            (dict(total_cuotas=3.0), 'cuota_total', 3),
        ]:
            with self.subTest(**{k: str(v) for k, v in cambios.items()}):
                self.assertEqual(self.importar(_fila(**cambios))['importados'], 1)
                self.assertEqual(self.filas()[-1][columna], esperado)


class TestArchivo(BaseImportar):

    def rechazo(self, contenido):
        r = self.mandar(contenido, confirmar=True)
        self.assertEqual(r.status_code, 400)
        self.assertEqual(self.filas(), [])
        return r.get_json()['error']

    def test_lo_que_no_es_un_excel(self):
        self.assertIn('.xlsx', self.rechazo(b'fecha;monto\n'))
        self.assertIn('.xlsx', self.rechazo(b''))
        otro_zip = io.BytesIO()
        with zipfile.ZipFile(otro_zip, 'w') as z:
            z.writestr('hola.txt', 'hola')
        self.assertIn('No se pudo leer', self.rechazo(otro_zip.getvalue()))

    def test_un_zip_bomba_no_se_abre(self):
        bomba = io.BytesIO()
        with zipfile.ZipFile(bomba, 'w', zipfile.ZIP_DEFLATED) as z:
            z.writestr('xl/workbook.xml', b'0' * (21 * 1024 * 1024))
        self.assertIn('demasiado grande', self.rechazo(bomba.getvalue()))

    def test_sin_archivo(self):
        r = self.client.post('/api/gastos/importar')
        self.assertEqual(r.status_code, 400)

    def test_columnas(self):
        sin_monto = [c for c in COLUMNAS if c != 'monto']
        self.assertIn('Faltan columnas: monto', self.rechazo(_excel(_fila(), columnas=sin_monto)))
        self.assertIn('no existen: nota', self.rechazo(_excel(_fila(), columnas=COLUMNAS + ['nota'])))
        self.assertIn('repetidas', self.rechazo(_excel(_fila(), columnas=COLUMNAS + ['monto'])))
        self.assertIn('no tiene movimientos', self.rechazo(_excel()))

    def test_el_orden_y_las_opcionales_no_importan(self):
        columnas = list(reversed(app_module._IMPORTAR_OBLIGATORIAS))
        r = self.mandar(_excel(_fila(), columnas=columnas, hoja='Hoja1'), confirmar=True)
        self.assertEqual(r.get_json()['importados'], 1)

    def test_las_filas_vacias_se_saltean_y_el_numero_es_el_de_excel(self):
        r = self.previa({}, _fila(), {'descripcion': '  '}, _fila(monto=1))
        self.assertEqual([f['fila'] for f in r['filas']], [3, 5])

    def test_el_tope_de_filas(self):
        with unittest.mock.patch.object(app_module, '_IMPORTAR_FILAS_MAX', 2):
            self.assertIn('Son 3 movimientos', self.rechazo(_excel(_fila(), _fila(), _fila())))

    def test_sin_login_no_se_importa_ni_se_baja_la_plantilla(self):
        with self.client.session_transaction() as sesion:
            sesion.clear()
        self.assertNotEqual(self.mandar(_excel(_fila()), confirmar=True).status_code, 200)
        self.assertNotEqual(self.client.get('/descargar/template-gastos.xlsx').status_code, 200)
        self.assertEqual(self.filas(), [])


class TestPlantilla(BaseImportar):

    def bajar(self):
        r = self.client.get('/descargar/template-gastos.xlsx')
        self.assertEqual(r.status_code, 200)
        self.assertIn('attachment', r.headers['Content-Disposition'])
        return r.data

    def test_vacia_no_tiene_movimientos(self):
        """Los ejemplos van en la hoja Explicaciones: no se importan."""
        r = self.mandar(self.bajar())
        self.assertIn('no tiene movimientos', r.get_json()['error'])

    def test_completada_se_importa(self):
        libro = load_workbook(io.BytesIO(self.bajar()))
        hoja = libro['movimientos']
        for f, fila in enumerate((_fila(), _cambio()), 2):
            for c, columna in enumerate([x.value for x in hoja[1]], 1):
                hoja.cell(f, c, fila.get(columna))
        salida = io.BytesIO()
        libro.save(salida)
        self.assertEqual(self.mandar(salida.getvalue(), confirmar=True).get_json()['importados'], 2)

    def test_los_ejemplos_de_la_ayuda_valen(self):
        ejemplo = {c[0]: c[4] for c in app_module._IMPORTAR_COLUMNAS}
        self.assertEqual(self.importar(ejemplo)['importados'], 1)

    def test_las_listas_salen_de_CATEGORIAS(self):
        listas = load_workbook(io.BytesIO(self.bajar()))['Listas']
        for i, tipo in enumerate(('gasto', 'ingreso')):
            columna = tuple(f[i] for f in listas.values if f[i] is not None)
            self.assertEqual(columna, app_module.CATEGORIAS[tipo])


class TestPantalla(BaseImportar):

    def test_el_boton_solo_esta_en_gastos(self):
        for ruta, esta in (('/gastos', True), ('/', False), ('/personal', False)):
            with self.subTest(ruta):
                html = self.client.get(ruta).get_data(as_text=True)
                self.assertEqual('id="btn-importar"' in html, esta)

    def test_las_categorias_viajan_en_el_body(self):
        html = self.client.get('/gastos').get_data(as_text=True)
        esperado = app_module.app.json.dumps(app_module.CATEGORIAS)
        crudo = html.split("data-categorias='")[1].split("'")[0]
        self.assertEqual(app_module.app.json.loads(crudo),
                         app_module.app.json.loads(esperado))


if __name__ == '__main__':
    unittest.main()
