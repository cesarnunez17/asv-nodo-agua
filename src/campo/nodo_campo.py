#!/usr/bin/env python3
"""
nodo_campo.py - Servicio de medicion del nodo de calidad de agua a bordo.

Reutiliza el Nodo de la plataforma de calibracion: un unico hilo duenio del bus
I2C que lee los cuatro EZO sin parar y mantiene por sensor una ventana con las
ultimas lecturas. Encima de eso, esta clase agrega la maquina de estados de la
mision:

    navegando  -> el bote va hacia la consigna
    midiendo   -> llego; se abre la ventana y se espera a que las lecturas se
                  queden quietas, con un techo de tiempo
    esperando  -> ya mando la medicion y sostiene posicion hasta que la base le
                  mande una consigna distinta

El lazo principal de asv_code.py llama a actualizar() en cada vuelta. Esa
llamada es barata: no toca el bus, solo mira la ventana que el hilo ya lleno.

No usa la red. La medicion sale por el mismo enlace de telemetria que ya usa el
bote, como una linea mas junto a ACTUAL_POS.
"""
import math
import os
import sys
import time

AQUI = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(AQUI, "..", "calib"))
from nodo import SENSORES, Nodo, estabilidad  # noqa: E402

# Radio alrededor de la consigna dentro del cual se considera que llego. La
# base usa 0.5 m para su propio control; aca conviene algo mas holgado porque
# el bote oscila alrededor del punto mientras sostiene posicion con viento.
RADIO_LLEGADA = 3.0

# Techo de la ventana de medicion. Si las lecturas se quedan quietas antes, se
# manda antes; si a los 90 s todavia se mueven, se manda igual y se marca la
# muestra como no asentada.
VENTANA_MAX = 90.0

# Cuantas lecturas finales se promedian para armar la muestra.
N_PROMEDIO = 5

# Cada cuanto se reenvia la medicion mientras no llega consigna nueva, por si
# la linea se perdio en el radio.
REENVIO = 10.0

# Tolerancia para decidir si la base mando una consigna distinta.
EPS_CONSIGNA = 0.05

ORDEN = ("rtd", "ph", "ec", "do")


def _dist(x, y, sp):
    return math.hypot(x - sp[0], y - sp[1])


def _distinta(a, b):
    if a is None or b is None:
        return a is not b
    return abs(a[0] - b[0]) > EPS_CONSIGNA or abs(a[1] - b[1]) > EPS_CONSIGNA


def _num(v, d):
    return "nan" if v is None else f"{v:.{d}f}"


class ServicioCampo:
    """Maquina de estados de la medicion a bordo."""

    def __init__(self, emitir, radio=RADIO_LLEGADA, ventana_max=VENTANA_MAX):
        self.nodo = Nodo()
        self.emitir = emitir
        self.radio = radio
        self.ventana_max = ventana_max

        self.estado = "navegando"
        self.consigna = None
        self.t_ventana = None
        self.t_chequeo = None
        self.t_envio = None
        self.linea = None
        self.enviadas = 0

    # ---------- ciclo de vida ----------

    def arrancar(self):
        self.nodo.abrir()
        self.nodo.arrancar()

    def parar(self):
        self.nodo.parar()

    # ---------- lazo principal ----------

    def actualizar(self, x_rel, y_rel, consigna, lat=None, lon=None):
        """
        Se llama en cada vuelta del lazo de asv_code.py.

        consigna es (x, y) en metros relativos al origen, o None si la base
        todavia no mando ninguna.
        """
        ahora = time.time()

        if consigna is None:
            return

        # Consigna nueva: arranca de cero, sin importar en que estado estaba.
        if _distinta(consigna, self.consigna):
            self.consigna = tuple(consigna)
            self.estado = "navegando"
            self.t_ventana = None
            self.t_chequeo = None
            self.linea = None

        if self.estado == "navegando":
            if _dist(x_rel, y_rel, self.consigna) <= self.radio:
                # Al llegar hay que tirar lo acumulado: esas lecturas se
                # tomaron mientras el bote venia navegando, en otro punto del
                # lago. Si se dejan, contaminan tanto la decision de
                # estabilidad como el promedio de la muestra.
                self._vaciar_ventanas()
                self.estado = "midiendo"
                self.t_ventana = ahora
                self.t_chequeo = None

        elif self.estado == "midiendo":
            # El lazo de asv_code.py gira cada 10 ms; mirar la estabilidad cien
            # veces por segundo no aporta nada, porque los sensores entregan
            # una lectura por segundo.
            if self.t_chequeo is not None and (ahora - self.t_chequeo) < 1.0:
                return
            self.t_chequeo = ahora
            quieto = self._todo_quieto()
            vencio = (ahora - self.t_ventana) >= self.ventana_max
            if quieto or vencio:
                self.linea = self._armar_sens(ahora, quieto, lat, lon)
                self.emitir(self.linea)
                self.t_envio = ahora
                self.enviadas += 1
                self.estado = "esperando"

        elif self.estado == "esperando":
            # La medicion es la senial de llegada: si se perdio en el radio, la
            # base nunca manda el punto siguiente y el bote queda plantado.
            if self.linea and (ahora - self.t_envio) >= REENVIO:
                self.emitir(self.linea)
                self.t_envio = ahora

    # ---------- medicion ----------

    def _vaciar_ventanas(self):
        with self.nodo._mutex:
            for n in SENSORES:
                self.nodo.ventanas[n].clear()

    def _todo_quieto(self):
        """Todos los circuitos que responden tienen que estar quietos."""
        d = self.nodo.instantanea()
        vivos = [s for s in d["sensores"] if s["meta"].get("responde")]
        if not vivos:
            return False
        return all(s["estabilidad"]["estable"] for s in vivos)

    def _promedios(self):
        with self.nodo._mutex:
            ventanas = {n: list(self.nodo.ventanas[n]) for n in SENSORES}
            errores = {n: self.nodo.error[n] for n in SENSORES}
        salida = {}
        for n in SENSORES:
            v = ventanas[n][-N_PROMEDIO:]
            salida[n] = (sum(v) / len(v)) if v else None
        return salida, errores

    def _armar_sens(self, ahora, quieto, lat, lon):
        """
        SENS:x_sp,y_sp,t,temp,ph,ec,do,n,estable,lat,lon,err

        Lleva la consigna en la que se midio para que la base pueda aparear la
        muestra con el punto que mando, aunque lleguen fuera de orden.
        """
        p, errores = self._promedios()
        fallan = ";".join(n for n in ORDEN if errores.get(n))
        return ("SENS:"
                f"{self.consigna[0]:.2f},{self.consigna[1]:.2f},"
                f"{ahora - _ARRANQUE:.1f},"
                f"{_num(p['rtd'], 2)},{_num(p['ph'], 3)},"
                f"{_num(p['ec'], 1)},{_num(p['do'], 2)},"
                f"{N_PROMEDIO},{1 if quieto else 0},"
                f"{_num(lat, 7)},{_num(lon, 7)},{fallan}\n")

    # ---------- diagnostico ----------

    def resumen(self):
        d = self.nodo.instantanea()
        vivos = sum(1 for s in d["sensores"] if s["meta"].get("responde"))
        return (f"{self.estado} | circuitos {vivos}/4 | muestras {self.enviadas}"
                f" | bus {'ok' if d['bus']['vivo'] else 'caido'}")


_ARRANQUE = time.time()
