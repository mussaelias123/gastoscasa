# =============================================================================
# ARCHIVO: tests/test_ngrok_reintento.py
# =============================================================================
#
# Tests del reintento de ngrok (`_ngrok_con_reintento` en app.py).
#
# POR QUE EXISTE: caida de prod 2026-11-27. El servicio arranco sin red, el
# unico intento de ngrok fallo y la app quedo viva solo en localhost hasta un
# reinicio manual. Estos tests congelan:
#   1. Falla pasajera → reintenta, con esperas crecientes y tope.
#   2. Mientras falla, AVISO 1 vez por hora (no un renglon por intento).
#   3. Al conectar tras fallar → `OK: ngrok conectado al intento N.`
#   4. Sin token → NO reintenta (no se arregla solo).
#   5. `iniciar_ngrok` no bloquea: corre en hilo daemon.
#
# COMO CORRER:
#   python -m unittest tests.test_ngrok_reintento -v
#
# =============================================================================

import os
import sys
import unittest
import unittest.mock

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

import app as app_module  # noqa: E402


class _Reloj:
    """Reloj falso: avanza solo cuando `esperar` 'duerme'."""

    def __init__(self):
        self.t = 0.0
        self.esperas = []

    def esperar(self, s):
        self.esperas.append(s)
        self.t += s

    def ahora(self):
        return self.t


class TestNgrokReintento(unittest.TestCase):

    def correr(self, efectos, token='tok'):
        """Corre el reintento con `_ngrok_conectar` falso. Devuelve (ok, reloj, logs, llamadas)."""
        reloj = _Reloj()
        logs = []
        conectar = unittest.mock.Mock(side_effect=efectos)
        with unittest.mock.patch.object(app_module, '_ngrok_conectar', conectar), \
                unittest.mock.patch.object(app_module, 'log', logs.append):
            ok = app_module._ngrok_con_reintento(
                5000, token, 'x.ngrok-free.dev',
                esperar=reloj.esperar, reloj=reloj.ahora)
        return ok, reloj, logs, conectar

    def test_conecta_al_primero_sin_log(self):
        ok, reloj, logs, conectar = self.correr([None])
        self.assertTrue(ok)
        self.assertEqual(reloj.esperas, [])
        self.assertEqual(logs, [])
        self.assertEqual(conectar.call_count, 1)

    def test_sin_red_reintenta_hasta_conectar(self):
        sin_dns = Exception('lookup connect.us.ngrok-agent.com: no such host')
        ok, reloj, logs, conectar = self.correr([sin_dns] * 3 + [None])
        self.assertTrue(ok)
        self.assertEqual(conectar.call_count, 4)
        self.assertEqual(reloj.esperas, [15, 30, 60])
        self.assertEqual(logs[-1], 'OK: ngrok conectado al intento 4.')

    def test_esperas_con_tope(self):
        n = 9
        ok, reloj, _, _ = self.correr([Exception('x')] * n + [None])
        self.assertTrue(ok)
        self.assertEqual(reloj.esperas, [15, 30, 60, 120, 300, 300, 300, 300, 300])
        self.assertEqual(max(reloj.esperas), app_module._NGROK_ESPERAS[-1])

    def test_aviso_una_vez_por_hora(self):
        # 15+30+60+120 = 225 s; luego de a 300 s. ~3 h de falla.
        n = 4 + 36
        ok, reloj, logs, _ = self.correr([Exception('x')] * n + [None])
        self.assertTrue(ok)
        avisos = [l for l in logs if l.startswith('AVISO:')]
        horas = reloj.t / 3600
        self.assertGreaterEqual(len(avisos), int(horas))
        self.assertLessEqual(len(avisos), int(horas) + 1)
        self.assertIn('intento 1', avisos[0])
        self.assertIn('reintenta solo', avisos[0])

    def test_sin_token_no_reintenta(self):
        ok, reloj, logs, _ = self.correr(
            [app_module._NgrokSinArreglo('ngrok_authtoken está vacío')])
        self.assertFalse(ok)
        self.assertEqual(reloj.esperas, [])
        self.assertEqual(len(logs), 1)
        self.assertTrue(logs[0].startswith('AVISO:'))

    def test_conectar_real_sin_token_es_sin_arreglo(self):
        with self.assertRaises(app_module._NgrokSinArreglo):
            app_module._ngrok_conectar(5000, '', '')

    def test_iniciar_ngrok_va_en_hilo_daemon(self):
        with unittest.mock.patch.object(app_module.threading, 'Thread') as hilo:
            app_module.iniciar_ngrok(5000, 'tok', 'x.ngrok-free.dev')
        kwargs = hilo.call_args.kwargs
        self.assertIs(kwargs['target'], app_module._ngrok_con_reintento)
        self.assertEqual(kwargs['args'], (5000, 'tok', 'x.ngrok-free.dev'))
        self.assertTrue(kwargs['daemon'])
        hilo.return_value.start.assert_called_once()


if __name__ == '__main__':
    unittest.main()
