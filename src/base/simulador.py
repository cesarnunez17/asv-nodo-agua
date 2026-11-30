#!/usr/bin/env python3
"""
simulador.py - Botes virtuales para probar la mision sin hardware.

Imita lo que hace asv_code.py junto con nodo_campo.py: recibe consignas,
navega hacia ellas, al llegar se queda midiendo un rato y manda una linea
SENS. Habla exactamente el mismo protocolo que los botes de verdad, asi que
la PC base no se entera de la diferencia.

Las lecturas salen de un campo sintetico con focos de contaminacion. La firma
que arma es la clasica de un lago eutrofizado: donde sube la conductividad,
baja el oxigeno disuelto.
"""
import math
import random
import threading
import time

# Igual que en el bote de verdad.
RADIO_LLEGADA = 3.0
VENTANA_MAX = 90.0
N_PROMEDIO = 5

VEL_CRUCERO = 1.2       # m/s
PERIODO_POS = 0.5       # s entre ACTUAL_POS


class CampoSintetico:
    """
    Focos gaussianos de contaminacion sobre el area.

    No pretende ser un modelo del lago: solo tiene que producir un campo con
    estructura espacial, para ver si el proceso gaussiano la reconstruye.
    """

    def __init__(self, area, n_focos=3, semilla=7):
        rnd = random.Random(semilla)
        x0, x1, y0, y1 = area.caja()
        self.focos = []
        for _ in range(n_focos):
            self.focos.append({
                "x": rnd.uniform(x0, x1),
                "y": rnd.uniform(y0, y1),
                "radio": rnd.uniform(0.15, 0.35) * max(x1 - x0, y1 - y0),
                "fuerza": rnd.uniform(0.5, 1.0),
            })
        self.x0, self.x1, self.y0, self.y1 = x0, x1, y0, y1

    def intensidad(self, x, y):
        """0 en agua limpia, hacia 1 en el centro de un foco."""
        total = 0.0
        for f in self.focos:
            d2 = (x - f["x"]) ** 2 + (y - f["y"]) ** 2
            total += f["fuerza"] * math.exp(-d2 / (2 * f["radio"] ** 2))
        return min(1.0, total)

    def valores(self, x, y):
        c = self.intensidad(x, y)
        # Gradiente suave de temperatura de norte a sur, mas el calentamiento
        # de las zonas con mas actividad.
        frac = (x - self.x0) / max(1.0, self.x1 - self.x0)
        return {
            "temp": 27.5 + 1.8 * frac + 0.9 * c,
            "ph": 7.6 - 0.9 * c,
            "ec": 180.0 + 520.0 * c,
            "do": 8.4 - 5.6 * c,
        }


class BoteVirtual:
    """Un bote de mentira que habla el protocolo de los de verdad."""

    def __init__(self, ident, campo, salida, inicio=(0.0, 0.0),
                 origen=(-25.3100000, -57.2900000), acelerar=1.0, semilla=0,
                 desvio=(0.0, 0.0)):
        self.id = ident
        self.campo = campo
        self.salida = salida          # funcion que recibe cada linea emitida
        self.x, self.y = inicio
        self.origen = origen
        # Desplazamiento del HOME de este bote respecto del origen del area.
        # El bote no lo usa para navegar —navega en su propio NED— pero si
        # para saber en que punto del area esta midiendo de verdad.
        self.desvio = desvio
        self.acelerar = max(1.0, float(acelerar))
        self.rnd = random.Random(semilla)

        self.consigna = None
        self.estado = "navegando"
        self.t_ventana = None
        self.t_pos = 0.0
        self.t_tele = 0.0
        self.t0_bat = time.time()
        self.asentado_en = None
        self._parar = threading.Event()
        self._hilo = None
        self._anuncio = False

    # ---------- protocolo ----------

    def recibir(self, texto):
        """La base manda las consignas como 'x,y'."""
        for linea in texto.splitlines():
            linea = linea.strip()
            if "," not in linea:
                continue
            try:
                x, y = [float(v) for v in linea.split(",")]
            except ValueError:
                continue
            if self.consigna is None or _dist((x, y), self.consigna) > 0.05:
                self.consigna = (x, y)
                self.estado = "navegando"
                self.t_ventana = None

    def _emitir(self, linea):
        self.salida(self.id, linea)

    # ---------- marcha ----------

    def arrancar(self):
        self._hilo = threading.Thread(target=self._ciclo, daemon=True)
        self._hilo.start()

    def parar(self):
        self._parar.set()

    def _ciclo(self):
        paso = 0.1
        while not self._parar.is_set():
            self._una_vuelta(paso * self.acelerar)
            time.sleep(paso)

    def _una_vuelta(self, dt):
        if not self._anuncio:
            self._emitir(f"HOME:{self.origen[0]:.7f},{self.origen[1]:.7f}\n")
            self._anuncio = True

        if self.consigna is not None and self.estado == "navegando":
            self._mover(dt)

        ahora = time.time()
        if ahora - self.t_pos >= PERIODO_POS:
            yaw = self._rumbo()
            self._emitir(f"ACTUAL_POS:{self.x:.2f},{self.y:.2f},{yaw:.2f}\n")
            self.t_pos = ahora

        if ahora - self.t_tele >= 2.0:
            self.t_tele = ahora
            self._emitir(self._tele())

        if self.consigna is None:
            return

        if self.estado == "navegando":
            if _dist((self.x, self.y), self.consigna) <= RADIO_LLEGADA:
                self.estado = "midiendo"
                self.t_ventana = 0.0
                # Cada punto tarda distinto en asentarse, como en el agua real.
                self.asentado_en = self.rnd.uniform(12.0, 70.0)
                if self.rnd.random() < 0.15:
                    self.asentado_en = VENTANA_MAX + 1  # no llega a asentarse

        elif self.estado == "midiendo":
            self.t_ventana += dt
            if self.t_ventana >= min(self.asentado_en, VENTANA_MAX):
                quieto = self.asentado_en <= VENTANA_MAX
                self._emitir(self._sens(quieto))
                self.estado = "esperando"

    def _tele(self):
        """Bateria que se va gastando, GPS con fijo 3D y modo Offboard."""
        horas = (time.time() - self.t0_bat) * self.acelerar / 3600.0
        pct = max(5, int(round(96 - 38 * horas)))
        volt = 12.6 - 1.9 * (1 - pct / 100.0) + self.rnd.gauss(0, 0.02)
        amp = (6.5 if self.estado == "navegando" else 1.6) + self.rnd.gauss(0, 0.15)
        vel = VEL_CRUCERO if self.estado == "navegando" else 0.0
        offboard = 6 << 16
        return ("TELE:%.3f,%.2f,%d,3,%d,%.2f,%.2f,1,%d\n"
                % (volt, amp, pct, self.rnd.choice((13, 14, 14, 15)),
                   0.8 + self.rnd.random() * 0.3, vel, offboard))

    def _mover(self, dt):
        dx = self.consigna[0] - self.x
        dy = self.consigna[1] - self.y
        d = math.hypot(dx, dy)
        if d < 1e-6:
            return
        avance = min(d, VEL_CRUCERO * dt)
        self.x += dx / d * avance
        self.y += dy / d * avance
        # Un poco de deriva, para que la traza no sea una recta perfecta.
        self.x += self.rnd.gauss(0, 0.05)
        self.y += self.rnd.gauss(0, 0.05)

    def _rumbo(self):
        if self.consigna is None:
            return 0.0
        return math.degrees(math.atan2(self.consigna[1] - self.y,
                                       self.consigna[0] - self.x))

    def _sens(self, quieto):
        v = self.campo.valores(self.x + self.desvio[0], self.y + self.desvio[1])
        ruido = {"temp": 0.02, "ph": 0.03, "ec": 3.0, "do": 0.06}
        if not quieto:
            ruido = {k: r * 6 for k, r in ruido.items()}
        lat = self.origen[0] + self.x / 111320.0
        lon = self.origen[1] + self.y / (111320.0 * math.cos(math.radians(self.origen[0])))
        # El GPS tiene su propio error, de unos pocos metros.
        lat += self.rnd.gauss(0, 3.0) / 111320.0
        lon += self.rnd.gauss(0, 3.0) / 111320.0
        return ("SENS:"
                f"{self.consigna[0]:.2f},{self.consigna[1]:.2f},{time.time() % 10000:.1f},"
                f"{v['temp'] + self.rnd.gauss(0, ruido['temp']):.2f},"
                f"{v['ph'] + self.rnd.gauss(0, ruido['ph']):.3f},"
                f"{v['ec'] + self.rnd.gauss(0, ruido['ec']):.1f},"
                f"{v['do'] + self.rnd.gauss(0, ruido['do']):.2f},"
                f"{N_PROMEDIO},{1 if quieto else 0},"
                f"{lat:.7f},{lon:.7f},\n")


class EnlaceSimulado:
    """
    Se usa igual que el enlace serie real: la base le pide las lineas que
    llegaron y le manda consignas. Del otro lado hay un bote virtual.
    """

    def __init__(self, bote):
        self.bote = bote
        self.id = bote.id
        self._buzon = []
        self._mutex = threading.Lock()
        bote.salida = self._recibir_del_bote

    def _recibir_del_bote(self, ident, linea):
        with self._mutex:
            self._buzon.append(linea)

    def lineas(self):
        with self._mutex:
            fuera, self._buzon = self._buzon, []
        return [x.strip() for x in fuera if x.strip()]

    def enviar(self, texto):
        self.bote.recibir(texto)

    def cerrar(self):
        self.bote.parar()


def _dist(a, b):
    return math.hypot(a[0] - b[0], a[1] - b[1])
