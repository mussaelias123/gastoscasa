# =============================================================================
# ARCHIVO: tests/test_categorizar.py
# =============================================================================
#
# El popup "Categorizar" de /gastos: agrupado por nombre parecido, sugerencia
# por historial y categorizacion en lote. Y la regla que lo acompaña en /editar:
# corregir la categoria de un movimiento NO recalcula su monto_usd.
#
# Lo que se cuida: que un UPDATE en lote solo toque gastos del fondo que siguen
# en la categoria que el cliente creia, y que solo cambie UNA columna.
#
# COMO CORRER:
#       python -m unittest tests.test_categorizar -v
#
# =============================================================================

import unittest

from tests.test_validacion_movimientos import BaseMovimientos

import app as app_module
import database


def _mov(id_, descripcion, monto=1000.0, moneda='ars'):
    return {'id': id_, 'descripcion': descripcion, 'monto': monto, 'moneda': moneda}


def _uso(descripcion, categoria, veces=1):
    return {'descripcion': descripcion, 'categoria': categoria, 'veces': veces}


class TestAgrupado(unittest.TestCase):

    def agrupar(self, *descripciones):
        movs = [_mov(i, d) for i, d in enumerate(descripciones, 1)]
        grupos = app_module._agrupar_sin_categoria(movs, [])
        return sorted(sorted(f['descripcion'] for f in g['filas']) for g in grupos)

    def test_mismo_nombre(self):
        self.assertEqual(self.agrupar('Freshy', 'Freshy'), [['Freshy', 'Freshy']])

    def test_ignora_mayusculas_tildes_y_signos(self):
        self.assertEqual(len(self.agrupar('La Rústica', 'la rustica', 'LA  RÚSTICA!')), 1)

    def test_el_nombre_corto_junta_al_largo(self):
        self.assertEqual(self.agrupar('Freshy cena', 'Freshy'),
                         [['Freshy', 'Freshy cena']])

    def test_una_letra_de_diferencia(self):
        self.assertEqual(self.agrupar('Suchi', 'Sushi'), [['Suchi', 'Sushi']])

    def test_nombres_distintos_quedan_aparte(self):
        self.assertEqual(len(self.agrupar('Marvins', 'Freshy', 'Kiosco')), 3)

    def test_solo_palabras_enteras(self):
        self.assertEqual(len(self.agrupar('Casa', 'Casamiento')), 2)

    def test_un_articulo_suelto_no_se_traga_todo(self):
        self.assertEqual(len(self.agrupar('La', 'La Rústica pollo')), 2)

    def test_palabras_cortas_parecidas_no_se_juntan(self):
        self.assertEqual(len(self.agrupar('Gas', 'Bar', 'Pan')), 3)

    def test_con_numeros_no_vale_la_regla_de_una_letra(self):
        self.assertEqual(len(self.agrupar('Cuota 1', 'Cuota 2')), 2)

    def test_los_grupos_grandes_van_primero(self):
        movs = [_mov(1, 'Borris'), _mov(2, 'Marvins'), _mov(3, 'Marvins')]
        grupos = app_module._agrupar_sin_categoria(movs, [])
        self.assertEqual([g['nombre'] for g in grupos], ['Marvins', 'Borris'])

    def test_ninguna_fila_se_pierde_ni_se_duplica(self):
        nombres = ['Freshy', 'freshy cena', 'Freshi', 'Kiosco', 'Kiosko', '', '!!!', 'Suchi']
        movs = [_mov(i, d) for i, d in enumerate(nombres, 1)]
        grupos = app_module._agrupar_sin_categoria(movs, [])
        ids = sorted(f['id'] for g in grupos for f in g['filas'])
        self.assertEqual(ids, list(range(1, len(nombres) + 1)))


class TestSugerencia(unittest.TestCase):

    def sugerir(self, descripcion, *historial):
        grupo, = app_module._agrupar_sin_categoria([_mov(1, descripcion)], list(historial))
        return grupo['sugerida']

    def test_sin_historial_no_sugiere(self):
        self.assertIsNone(self.sugerir('Caminador'))

    def test_la_mas_usada(self):
        self.assertEqual(
            self.sugerir('Freshy', _uso('Freshy', 'Salud', 2),
                         _uso('freshy', 'Comida y bebida', 45)),
            'Comida y bebida')

    def test_suma_las_variantes_de_escritura(self):
        self.assertEqual(
            self.sugerir('Kiosco', _uso('Kiosco', 'Hogar', 5),
                         _uso('kiosco', 'Comida y bebida', 3),
                         _uso('KIOSCO', 'Comida y bebida', 3)),
            'Comida y bebida')

    def test_el_nombre_exacto_le_gana_al_parecido(self):
        self.assertEqual(
            self.sugerir('Suchi', _uso('Suchi', 'Comida y bebida', 1),
                         _uso('Sushi', 'Otros', 50)),
            'Comida y bebida')

    def test_sin_exacto_vale_el_parecido(self):
        self.assertEqual(self.sugerir('Sushi', _uso('Suchi', 'Comida y bebida')),
                         'Comida y bebida')

    def test_no_sugiere_fijo_ni_cambio_ni_categorias_viejas(self):
        for categoria in ('Fijo', 'Cambio', 'Laser'):
            with self.subTest(categoria=categoria):
                self.assertIsNone(self.sugerir('Netflix', _uso('Netflix', categoria, 9)))


class TestRutas(BaseMovimientos):

    def categorizar(self, ids, categoria='Salud', anterior='No Definido'):
        return self.client.post('/api/gastos/categorizar', data={
            'ids': ','.join(str(i) for i in ids),
            'categoria': categoria, 'anterior': anterior})

    def listar(self):
        r = self.client.get('/api/gastos/sin-categoria')
        self.assertEqual(r.status_code, 200)
        return r.get_json()

    def categoria_de(self, mov_id):
        return database.obtener_movimiento(mov_id)['categoria']

    # -- Listado ------------------------------------------------------------

    def test_trae_todos_los_meses_y_las_tres_formas_de_sin_categoria(self):
        ids = {
            self.sembrar(fecha='2024-01-10', categoria=None),
            self.sembrar(fecha='2025-06-10', categoria=''),
            self.sembrar(fecha='2026-09-10', categoria='No Definido'),
        }
        self.sembrar(categoria='Hogar')
        grupos = self.listar()['grupos']
        self.assertEqual({f['id'] for g in grupos for f in g['filas']}, ids)

    def test_no_trae_personales_ni_ingresos(self):
        self.sembrar(categoria='No Definido', personal=1)
        self.sembrar(categoria=None, tipo='ingreso')
        self.assertEqual(self.listar()['grupos'], [])

    def test_manda_montos_formateados_y_la_sugerencia(self):
        self.sembrar(descripcion='Freshy', categoria='Comida y bebida')
        self.sembrar(descripcion='Freshy', categoria=None, monto=30960.0)
        self.sembrar(descripcion='Freshy', categoria=None, monto=12.5, moneda='usd')
        grupo, = self.listar()['grupos']
        self.assertEqual(grupo['sugerida'], 'Comida y bebida')
        self.assertIn('$ 30.960', grupo['monto'])
        self.assertIn('USD 12,50', grupo['monto'])
        self.assertEqual({f['monto'] for f in grupo['filas']}, {'$ 30.960', 'USD 12,50'})

    def test_no_ofrece_fijo_ni_cambio(self):
        categorias = self.listar()['categorias']
        self.assertNotIn('Fijo', categorias)
        self.assertNotIn('Cambio', categorias)
        self.assertNotIn('No Definido', categorias)

    # -- Categorizar --------------------------------------------------------

    def test_categoriza_varios_de_una(self):
        ids = [self.sembrar(categoria=c) for c in (None, '', 'No Definido')]
        r = self.categorizar(ids)
        self.assertEqual(r.get_json(), {'ok': True, 'ids': ids})
        self.assertEqual({f['categoria'] for f in self.filas()}, {'Salud'})

    def test_cambia_solo_la_columna_categoria(self):
        mov_id = self.sembrar(categoria='No Definido', monto_usd=0.77,
                              cotizacion_usd_aplicada=1298.0, costo_envio=50.0)
        antes, = self.filas()
        self.categorizar([mov_id])
        despues, = self.filas()
        self.assertEqual(despues, {**antes, 'categoria': 'Salud'})

    def test_no_pisa_una_fila_que_ya_cambio(self):
        libre = self.sembrar(categoria='No Definido')
        ocupada = self.sembrar(categoria='Hogar')
        r = self.categorizar([libre, ocupada])
        self.assertEqual(r.get_json()['ids'], [libre])
        self.assertEqual(self.categoria_de(ocupada), 'Hogar')

    def test_no_toca_personales_ni_ingresos(self):
        personal = self.sembrar(categoria='No Definido', personal=1)
        ingreso = self.sembrar(categoria='No Definido', tipo='ingreso')
        r = self.categorizar([personal, ingreso])
        self.assertEqual(r.get_json()['ids'], [])
        self.assertEqual(self.categoria_de(personal), 'No Definido')
        self.assertEqual(self.categoria_de(ingreso), 'No Definido')

    def test_deshacer(self):
        mov_id = self.sembrar(categoria='No Definido')
        self.categorizar([mov_id])
        r = self.categorizar([mov_id], categoria='No Definido', anterior='Salud')
        self.assertEqual(r.get_json()['ids'], [mov_id])
        self.assertEqual(self.categoria_de(mov_id), 'No Definido')

    def test_rechaza_lo_invalido_sin_escribir(self):
        mov_id = self.sembrar(categoria='No Definido')
        antes = self.filas()
        casos = [
            {'ids': str(mov_id), 'categoria': 'Fijo', 'anterior': 'No Definido'},
            {'ids': str(mov_id), 'categoria': 'Cambio', 'anterior': 'No Definido'},
            {'ids': str(mov_id), 'categoria': '<b>x</b>', 'anterior': 'No Definido'},
            {'ids': str(mov_id), 'categoria': 'Salud', 'anterior': 'cualquiera'},
            {'ids': str(mov_id), 'categoria': 'Salud'},
            {'ids': '', 'categoria': 'Salud', 'anterior': 'No Definido'},
            {'ids': f'{mov_id},abc', 'categoria': 'Salud', 'anterior': 'No Definido'},
        ]
        for datos in casos:
            with self.subTest(datos=datos):
                r = self.client.post('/api/gastos/categorizar', data=datos)
                self.assertEqual(r.status_code, 400)
                self.assertEqual(self.filas(), antes)


class TestEditarConservaUsd(BaseMovimientos):
    """sembrar() deja AR$ 1.000 = USD 1 (cotizacion 1000)."""

    def setUp(self):
        super().setUp()
        self.mov_id = self.sembrar(categoria='No Definido')
        self.con_config(cotizacion_valor=2000.0)   # la de "hoy" es otra

    def editar(self, **cambios):
        datos = dict(monto='1000', categoria='Salud')
        datos.update(cambios)
        r = self.post_editar(self.mov_id, **datos)
        self.assertEqual(r.status_code, 302)
        return database.obtener_movimiento(self.mov_id)

    def test_cambiar_la_categoria_no_toca_el_usd(self):
        mov = self.editar()
        self.assertEqual(mov['categoria'], 'Salud')
        self.assertEqual(mov['monto_usd'], 1.0)
        self.assertEqual(mov['cotizacion_usd_aplicada'], 1000.0)

    def test_cambiar_descripcion_y_fecha_tampoco(self):
        mov = self.editar(descripcion='Otra cosa', fecha='2026-09-20')
        self.assertEqual(mov['monto_usd'], 1.0)

    def test_cambiar_el_monto_recalcula(self):
        mov = self.editar(monto='5000')
        self.assertEqual(mov['monto_usd'], 2.5)
        self.assertEqual(mov['cotizacion_usd_aplicada'], 2000.0)

    def test_cambiar_la_moneda_recalcula(self):
        mov = self.editar(moneda='usd')
        self.assertEqual(mov['monto_usd'], 1000.0)
        self.assertIsNone(mov['cotizacion_usd_aplicada'])

    def test_sin_cotizacion_se_puede_corregir_la_categoria(self):
        self.con_config(cotizacion_valor=0)
        self.assertEqual(self.editar()['categoria'], 'Salud')

    def test_si_no_tenia_usd_se_calcula(self):
        con = database.conectar()
        con.execute('UPDATE movimientos SET monto_usd = NULL WHERE id = ?', (self.mov_id,))
        con.commit()
        con.close()
        self.assertEqual(self.editar()['monto_usd'], 0.5)


if __name__ == '__main__':
    unittest.main()
