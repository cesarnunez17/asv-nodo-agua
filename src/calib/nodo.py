#!/usr/bin/env python3
"""
nodo.py - Acceso serializado a los circuitos EZO del nodo de calidad de agua.

Un unico hilo es dueno del bus I2C: lee los cuatro sensores en ciclo continuo y,
entre lecturas, ejecuta los comandos que se le encolan. Asi nunca se superponen
dos transacciones sobre el mismo bus.

Por cada sensor mantiene una ventana con las ultimas lecturas. Esa ventana es lo
que permite decidir si la lectura esta quieta antes de calibrar; los datasheets
de Atlas son categoricos al respecto: "Never do a blind calibration!".
"""
import collections
import csv
import datetime
import fcntl
import os
import queue
import statistics
import sys
import threading
import time

AQUI = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(AQUI, "..", "sensors"))
from ezo_i2c import EZO, EZOError  # noqa: E402

SENSORES = ("rtd", "ph", "do", "ec")

ETIQUETA = {"rtd": "Temperatura", "ph": "pH", "do": "Oxigeno disuelto",
            "ec": "Conductividad"}
UNIDAD = {"rtd": "C", "ph": "", "do": "mg/L", "ec": "uS/cm"}
DECIMALES = {"rtd": 2, "ph": 3, "do": 2, "ec": 1}

# Ventana de estabilidad: cuantas muestras se miran hacia atras.
VENTANA = 10

# Dispersion maxima admitida dentro de la ventana, en unidades del sensor.
#
# Hay DOS umbrales por sensor, porque vigilar y calibrar no preguntan lo mismo.
# Los datasheets de Atlas no dan ningun numero: dicen "esperar a que se
# estabilice" y nada mas.
#
# VIGILANCIA ("esta lectura significa algo ahora?") ocurre en agua real, que se
# mueve. Sale del percentil 90 de la dispersion medida en ventanas de 10
# muestras durante la corrida de una hora del 13-11-2026, con las cuatro sondas
# en una jarra de agua de canilla:
#     temperatura  p90 = 0.021 C     pH  p90 = 0.19     oxigeno  p90 = 0.13 mg/L
TOLERANCIA = {"rtd": 0.05, "ph": 0.20, "do": 0.15}

# CALIBRACION ("puedo capturar este punto sin meterle error?") ocurre dentro de
# un buffer, un patron o al aire: medios estables por diseno, mucho mas quietos
# que el agua del lago. Pedirles la tolerancia de vigilancia seria aceptar un
# punto flojo pudiendo capturar uno bueno. Base de cada uno:
#     temperatura  0.05   ya alcanzado en la jarra, holgado frente a +/-0.14
#                         de exactitud del circuito
#     pH           0.02   resolucion de un pH-metro de laboratorio; la
#                         exactitud del circuito (+/-0.002) es inalcanzable
#                         porque el ruido viene de la sonda, no del chip
#     oxigeno      0.05   exactitud del circuito, alcanzable en aire
# Revisar los tres contra medicion real cuando haya buffers.
TOLERANCIA_CAL = {"rtd": 0.05, "ph": 0.02, "do": 0.05}

# El EC usa tolerancia relativa porque su escala cambia con la solucion: no es
# lo mismo 12880 que 80000 uS/cm. 1 % es la mitad de la exactitud del circuito
# (+/-2 %). Sin medicion propia todavia, porque durante aquella hora leyo 0.0;
# revisar con el patron de 12880.
TOLERANCIA_EC_REL = 0.01
TOLERANCIA_EC_MIN = 1.0

# Secuencias de calibracion, en el orden que exige cada circuito.
# Fuente: datasheets EZO de Atlas Scientific (pH v13, EC v5.4, DO, RTD).
#   - pH:  "The first calibration point must be the Midpoint (pH 7)."
#   - EC:  "Dry calibration must always be done first!"
#   - DO:  el aire primero; el cero es opcional y necesita solucion de cero.
#   - RTD: un solo punto, contra una referencia.
# 'valor' = valor nominal editable: los patrones cambian con la temperatura y
# el operador tiene que poder poner el de su botella.
SECUENCIAS = {
    "ph": [
        {"id": "mid", "titulo": "Punto medio, pH 7", "cmd": "Cal,mid,{v}", "valor": 7.00,
         "instruccion": "Enjuaga la sonda con agua destilada y metela en el buffer de "
                        "pH 7. Agitala suave unos segundos y espera 1 a 2 minutos.",
         "aviso": "Rehacer este punto borra los de pH 4 y pH 10."},
        {"id": "low", "titulo": "Punto bajo, pH 4", "cmd": "Cal,low,{v}", "valor": 4.00,
         "instruccion": "Enjuaga con agua destilada y pasa al buffer de pH 4. No "
                        "devuelvas la solucion usada a la botella."},
        {"id": "high", "titulo": "Punto alto, pH 10", "cmd": "Cal,high,{v}", "valor": 10.00,
         "instruccion": "Enjuaga con agua destilada y pasa al buffer de pH 10."},
    ],
    "ec": [
        {"id": "dry", "titulo": "Seco", "cmd": "Cal,dry", "valor": None,
         "instruccion": "La sonda tiene que estar completamente seca, al aire. "
                        "Este punto va primero y se hace una sola vez.",
         "aviso": "Es obligatorio y tiene que ir antes que los otros dos."},
        {"id": "low", "titulo": "Punto bajo", "cmd": "Cal,low,{v}", "valor": 12880,
         "instruccion": "Sumerge la sonda en el patron de 12880 uS/cm y sacudila "
                        "dentro del liquido para soltar el aire atrapado.",
         "aviso": "Si la lectura es 0, revisa la conexion: no se puede calibrar a cero."},
        {"id": "high", "titulo": "Punto alto", "cmd": "Cal,high,{v}", "valor": 80000,
         "instruccion": "Enjuaga y pasa al patron de 80000 uS/cm, sacudiendo para "
                        "soltar el aire."},
    ],
    "do": [
        {"id": "air", "titulo": "Aire", "cmd": "Cal", "valor": None,
         "instruccion": "Saca la sonda del agua, seca el exterior y dejala al aire "
                        "hasta que la lectura se quede quieta. No desenrosques la tapa.",
         "aviso": "Despues de calibrar deberia leer entre 9,09 y 9,1 mg/L."},
        {"id": "zero", "titulo": "Cero", "cmd": "Cal,0", "valor": None, "opcional": True,
         "instruccion": "Sumerge la sonda en la solucion de cero oxigeno y revuelve "
                        "para soltar el aire atrapado.",
         "aviso": "Opcional. Solo hace falta si vas a medir por debajo de 1 mg/L."},
    ],
    "rtd": [
        {"id": "punto", "titulo": "Un punto", "cmd": "Cal,{v}", "valor": 50.00,
         "instruccion": "Pone la sonda junto al termometro de referencia en la misma "
                        "agua, espera que las dos lecturas se asienten y escribi aca "
                        "lo que marca la referencia.",
         "aviso": "Atlas recomienda rehacerlo cada tres anios."},
    ],
}

COLUMNAS_LOG = ["timestamp", "sensor", "paso", "comando", "valor_nominal",
                "lectura_antes", "temperatura", "dispersion", "tolerancia",
                "estable", "forzado", "respuesta", "cal_despues", "slope_despues"]

INTERVALO = 1.0          # s de descanso entre ciclos completos de lectura
CICLOS_POR_COMPENSAR = 10  # cada cuantos ciclos se reenvia T a ph/ec/do
CICLOS_POR_REINTENTO = 30  # cada cuantos ciclos se reintenta un circuito mudo
RUTA_CERROJO = os.path.join(AQUI, "..", "..", "run", "ezo.lock")
RUTA_LOG = os.path.join(AQUI, "..", "..", "data", "calibraciones", "calibraciones.csv")


def tolerancia(nombre, valores, modo="vigilancia"):
    """
    Dispersion maxima admitida para considerar estable a este sensor.

    modo="vigilancia" para el tablero, modo="calibracion" para capturar un
    punto. Ver el comentario de las dos tablas arriba.
    """
    if nombre == "ec":
        media = abs(statistics.mean(valores)) if valores else 0.0
        return max(TOLERANCIA_EC_MIN, media * TOLERANCIA_EC_REL)
    tabla = TOLERANCIA_CAL if modo == "calibracion" else TOLERANCIA
    return tabla[nombre]


def estabilidad(nombre, valores, modo="vigilancia"):
    """
    Decide si la lectura esta quieta.

    Pide dos cosas a la vez: que la dispersion de la ventana sea chica y que no
    haya una tendencia sostenida. Lo segundo importa porque una lectura puede
    estar apretada y derivando igual, que es lo que vimos con el oxigeno.
    """
    datos = list(valores)
    tol = tolerancia(nombre, datos, modo)
    if len(datos) < VENTANA:
        return {"estable": False, "motivo": "pocas muestras",
                "dispersion": None, "tendencia": None, "tolerancia": tol,
                "muestras": len(datos)}

    dispersion = max(datos) - min(datos)
    mitad = len(datos) // 2
    tendencia = statistics.mean(datos[mitad:]) - statistics.mean(datos[:mitad])

    if dispersion > tol:
        motivo = "oscila"
    elif abs(tendencia) > tol / 2:
        motivo = "deriva"
    else:
        motivo = ""

    return {"estable": motivo == "", "motivo": motivo,
            "dispersion": dispersion, "tendencia": tendencia,
            "tolerancia": tol, "muestras": len(datos)}


class CerrojoBus:
    """
    Cerrojo de archivo para que el monitor de campo y la app de calibracion no
    usen el bus al mismo tiempo. Es consultivo: solo funciona si los dos
    programas lo respetan.
    """

    def __init__(self, ruta=RUTA_CERROJO):
        self.ruta = os.path.abspath(ruta)
        self._fh = None

    def tomar(self):
        os.makedirs(os.path.dirname(self.ruta), exist_ok=True)
        fh = open(self.ruta, "a+")
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fh.seek(0)
            self.duenio = fh.read().strip() or "otro proceso"
            fh.close()
            return False
        fh.seek(0)
        fh.truncate()
        fh.write(str(os.getpid()))
        fh.flush()
        self._fh = fh
        self.duenio = str(os.getpid())
        return True

    def soltar(self):
        if self._fh is not None:
            fcntl.flock(self._fh, fcntl.LOCK_UN)
            self._fh.close()
            self._fh = None


class Nodo:
    """Estado del nodo y unico punto de acceso al bus."""

    def __init__(self):
        self.ezos = {}
        self.meta = {n: {} for n in SENSORES}
        self.ventanas = {n: collections.deque(maxlen=VENTANA) for n in SENSORES}
        self.ultimo = {n: None for n in SENSORES}
        self.error = {n: None for n in SENSORES}
        self.temperatura = None
        self.cola = queue.Queue()
        self.ciclos = 0
        self.arrancado = None
        self.latido = None       # ultima vuelta completa del hilo del bus
        self.fallas = 0          # vueltas que terminaron en excepcion
        self.ultima_falla = None
        self._parar = threading.Event()
        self._hilo = None
        self._mutex = threading.Lock()

    # ---------- bus ----------

    def abrir(self):
        for nombre in SENSORES:
            try:
                self.ezos[nombre] = EZO(nombre)
            except OSError as e:
                self.error[nombre] = f"no se pudo abrir el bus: {e}"

    def _q(self, nombre, cmd, espera=None):
        """
        Consulta tolerante. Solo la llama el hilo del bus.

        Atrapa tambien OSError: si el i4 se desconecta, el bus devuelve un error
        de entrada/salida y la app tiene que seguir viva igual.
        """
        ez = self.ezos.get(nombre)
        if ez is None:
            return None
        try:
            return ez.query(cmd, espera=espera)
        except (EZOError, OSError):
            return None
        except Exception as e:
            # Esta funcion es el punto tolerante del driver: nada que pase aca
            # abajo puede tumbar el hilo del bus. Se anota para que se vea.
            self._anotar_falla(e)
            return None

    def _leer_meta(self, nombre):
        """Metadatos lentos: identidad, alimentacion y estado de calibracion."""
        info = self._q(nombre, "i")
        if info is None:
            self.error[nombre] = "no responde"
            return {"responde": False}

        self.error[nombre] = None
        estado = self._q(nombre, "Status")
        meta = {
            "responde": True,
            "firmware": info.split(",")[-1] if "," in info else info,
            "info": info,
            "status": estado,
            "vcc": _vcc(estado),
            "cal": self._q(nombre, "Cal,?"),
        }
        if nombre == "ph":
            meta["slope"] = self._q(nombre, "Slope,?")
        if nombre == "ec":
            meta["k"] = self._q(nombre, "K,?")
            meta["salidas"] = _salidas(self._q(nombre, "O,?"))
        if nombre == "do":
            meta["salidas"] = _salidas(self._q(nombre, "O,?"))
        return meta

    def refrescar_meta(self, nombre=None):
        """Encola una relectura de metadatos y espera el resultado."""
        objetivo = [nombre] if nombre else list(SENSORES)
        return self.encolar(("meta", objetivo), timeout=30.0)

    def encolar(self, trabajo, timeout=20.0):
        """Mete un trabajo en la cola del hilo del bus y espera la respuesta."""
        respuesta = queue.Queue(maxsize=1)
        self.cola.put((trabajo, respuesta))
        try:
            return respuesta.get(timeout=timeout)
        except queue.Empty:
            return {"ok": False, "detalle": "el bus no respondio a tiempo"}

    def comando(self, nombre, cmd):
        """Envia un comando crudo a un circuito. Usado por la calibracion."""
        return self.encolar(("cmd", nombre, cmd), timeout=30.0)

    # ---------- calibracion ----------

    def calibrar(self, nombre, paso_id, valor=None, forzado=False):
        """
        Ejecuta un paso de calibracion y lo deja registrado.

        Antes de mandar el comando mira si la lectura esta quieta. Si no lo
        esta, no calibra, salvo que el operador lo pida expresamente; en ese
        caso queda anotado como forzado. Los datasheets de Atlas repiten lo
        mismo en los cuatro circuitos: "Never do a blind calibration!".
        """
        paso = next((p for p in SECUENCIAS.get(nombre, []) if p["id"] == paso_id), None)
        if paso is None:
            return {"ok": False, "detalle": "paso desconocido"}

        with self._mutex:
            ventana = list(self.ventanas[nombre])
            lectura = self.ultimo[nombre]
            temperatura = self.temperatura
        est = estabilidad(nombre, ventana, "calibracion")

        if not est["estable"] and not forzado:
            return {"ok": False, "bloqueado": True, "estabilidad": est,
                    "detalle": "la lectura todavia no esta quieta"}

        if paso["valor"] is None:
            valor = None
            cmd = paso["cmd"]
        else:
            if valor is None:
                valor = paso["valor"]
            cmd = paso["cmd"].format(v=valor)

        salida = self.comando(nombre, cmd)
        with self._mutex:
            meta = dict(self.meta.get(nombre, {}))

        self._registrar({
            "timestamp": datetime.datetime.now().isoformat(timespec="seconds"),
            "sensor": nombre,
            "paso": paso_id,
            "comando": cmd,
            "valor_nominal": "" if valor is None else valor,
            "lectura_antes": "" if lectura is None else lectura,
            "temperatura": "" if temperatura is None else round(temperatura, 2),
            "dispersion": "" if est["dispersion"] is None else round(est["dispersion"], 4),
            "tolerancia": round(est["tolerancia"], 4),
            "estable": int(bool(est["estable"])),
            "forzado": int(bool(forzado and not est["estable"])),
            "respuesta": salida.get("respuesta") or salida.get("detalle") or "",
            "cal_despues": meta.get("cal") or "",
            "slope_despues": meta.get("slope") or "",
        })

        salida["estabilidad"] = est
        salida["forzado"] = bool(forzado and not est["estable"])
        salida["meta"] = meta
        return salida

    def borrar_calibracion(self, nombre):
        salida = self.comando(nombre, "Cal,clear")
        with self._mutex:
            meta = dict(self.meta.get(nombre, {}))
        self._registrar({
            "timestamp": datetime.datetime.now().isoformat(timespec="seconds"),
            "sensor": nombre, "paso": "clear", "comando": "Cal,clear",
            "valor_nominal": "", "lectura_antes": "", "temperatura": "",
            "dispersion": "", "tolerancia": "", "estable": "", "forzado": "",
            "respuesta": salida.get("respuesta") or salida.get("detalle") or "",
            "cal_despues": meta.get("cal") or "",
            "slope_despues": meta.get("slope") or "",
        })
        salida["meta"] = meta
        return salida

    def _registrar(self, fila):
        """Una linea por paso de calibracion. Es material de tesis."""
        try:
            ruta = os.path.abspath(RUTA_LOG)
            os.makedirs(os.path.dirname(ruta), exist_ok=True)
            nuevo = not os.path.exists(ruta)
            with open(ruta, "a", newline="") as fh:
                escritor = csv.DictWriter(fh, fieldnames=COLUMNAS_LOG)
                if nuevo:
                    escritor.writeheader()
                escritor.writerow(fila)
        except OSError as e:
            self._anotar_falla(e)

    def leer_registro(self, nombre=None, n=12):
        """Ultimas lineas del registro, para mostrarlas en la pantalla."""
        try:
            with open(os.path.abspath(RUTA_LOG), newline="") as fh:
                filas = list(csv.DictReader(fh))
        except OSError:
            return []
        if nombre:
            filas = [f for f in filas if f.get("sensor") == nombre]
        return filas[-n:][::-1]

    # ---------- hilo ----------

    def arrancar(self):
        self.arrancado = time.time()
        self._hilo = threading.Thread(target=self._ciclo, daemon=True)
        self._hilo.start()

    def parar(self):
        self._parar.set()
        if self._hilo:
            self._hilo.join(timeout=5.0)

    def _ciclo(self):
        # El bus es de este hilo y de nadie mas, asi que las transacciones no
        # necesitan candado. El mutex solo protege el estado compartido, y se
        # toma por instantes para no demorar a las peticiones web.
        leido = False
        while not self._parar.is_set():
            # Este hilo no puede morir: si muere, la app queda mostrando datos
            # viejos sin avisar. Cualquier sorpresa se anota y se sigue. La
            # lectura inicial de metadatos tambien va adentro, porque si el bus
            # falla justo al arrancar hay que reintentarla, no rendirse.
            try:
                if not leido:
                    arranque = {nombre: self._leer_meta(nombre) for nombre in SENSORES}
                    with self._mutex:
                        self.meta = arranque
                    self._normalizar_salidas()
                    leido = True
                self._una_vuelta()
            except Exception as e:
                self._anotar_falla(e)
                time.sleep(1.0)
            time.sleep(INTERVALO)

    def _normalizar_salidas(self):
        """
        El proyecto trabaja con cuatro variables y nada mas.

        El EZO-EC puede venir entregando tambien TDS, salinidad y gravedad
        especifica, que derivan de la conductividad y no se usan. Se apagan una
        sola vez al arrancar, sin preguntar: no es una decision del operador,
        es la configuracion correcta del nodo.
        """
        meta = self.meta.get("ec", {})
        if not meta.get("responde"):
            return
        if not [x for x in meta.get("salidas", []) if x != "EC"]:
            return
        for cmd in ("O,EC,1", "O,TDS,0", "O,S,0", "O,SG,0"):
            self._q("ec", cmd)
        nueva = self._leer_meta("ec")
        with self._mutex:
            self.meta["ec"] = nueva

    def _anotar_falla(self, e):
        with self._mutex:
            self.fallas += 1
            self.ultima_falla = f"{type(e).__name__}: {e}"

    def _una_vuelta(self):
        self._atender_cola()

        # Un circuito marcado como mudo pudo haber fallado por un bache del bus
        # y no por estar ausente de verdad. Se lo reintenta cada tanto en vez de
        # darlo por perdido hasta que alguien apriete "Releer circuitos".
        if self.ciclos % CICLOS_POR_REINTENTO == 0:
            for nombre in SENSORES:
                if not self.meta.get(nombre, {}).get("responde"):
                    meta = self._leer_meta(nombre)
                    with self._mutex:
                        self.meta[nombre] = meta

        if self.ciclos % CICLOS_POR_COMPENSAR == 0 and self.temperatura is not None:
            for nombre in ("ph", "ec", "do"):
                self._q(nombre, f"T,{self.temperatura:.2f}")

        for nombre in SENSORES:
            if not self.meta.get(nombre, {}).get("responde"):
                continue
            valor = _primer_float(self._q(nombre, "R"))
            with self._mutex:
                if valor is None:
                    self.error[nombre] = "lectura invalida"
                else:
                    self.error[nombre] = None
                    self.ultimo[nombre] = valor
                    self.ventanas[nombre].append(valor)
                    if nombre == "rtd":
                        self.temperatura = valor

        with self._mutex:
            self.ciclos += 1
            self.latido = time.time()

    def _atender_cola(self):
        while True:
            try:
                trabajo, respuesta = self.cola.get_nowait()
            except queue.Empty:
                return
            try:
                resultado = self._ejecutar(trabajo)
            except Exception as e:  # el hilo del bus nunca debe morir
                resultado = {"ok": False, "detalle": str(e)}
            respuesta.put(resultado)

    def _ejecutar(self, trabajo):
        tipo = trabajo[0]

        if tipo == "meta":
            leidos = {nombre: self._leer_meta(nombre) for nombre in trabajo[1]}
            with self._mutex:
                self.meta.update(leidos)
            return {"ok": True}

        if tipo == "cmd":
            _, nombre, cmd = trabajo
            ez = self.ezos.get(nombre)
            if ez is None:
                return {"ok": False, "detalle": f"{nombre.upper()} no disponible"}
            try:
                salida = {"ok": True, "comando": cmd,
                          "respuesta": ez.query(cmd, espera=1.6, timeout=15.0)}
            except EZOError as e:
                salida = {"ok": False, "comando": cmd, "detalle": str(e)}
            # Tras cualquier comando se relee el estado real del circuito, en
            # vez de dar por hecho que quedo grabado.
            meta = self._leer_meta(nombre)
            with self._mutex:
                self.meta[nombre] = meta
                self.ventanas[nombre].clear()
            return salida

        return {"ok": False, "detalle": f"trabajo desconocido: {tipo}"}

    # ---------- lectura de estado ----------

    def instantanea(self):
        """Estado completo, listo para serializar a JSON."""
        with self._mutex:
            sensores = []
            for nombre in SENSORES:
                meta = dict(self.meta.get(nombre, {}))
                valores = list(self.ventanas[nombre])
                sensores.append({
                    "nombre": nombre,
                    "etiqueta": ETIQUETA[nombre],
                    "unidad": UNIDAD[nombre],
                    "decimales": DECIMALES[nombre],
                    "valor": self.ultimo[nombre],
                    "historial": valores,
                    "estabilidad": estabilidad(nombre, valores),
                    "estabilidad_cal": estabilidad(nombre, valores, "calibracion"),
                    "error": self.error[nombre],
                    "meta": meta,
                })
            return {
                "sensores": sensores,
                "temperatura": self.temperatura,
                "ciclos": self.ciclos,
                "segundos": None if self.arrancado is None else time.time() - self.arrancado,
                "bus": {
                    "vivo": self.latido is not None and (time.time() - self.latido) < 15.0,
                    "desde_latido": None if self.latido is None else time.time() - self.latido,
                    "fallas": self.fallas,
                    "ultima_falla": self.ultima_falla,
                },
            }


def _vcc(status):
    """'?STATUS,P,3.78' -> 3.78"""
    try:
        return float(status.split(",")[-1])
    except (AttributeError, ValueError):
        return None


def _salidas(texto):
    """'?O,EC,TDS,S,SG' -> ['EC','TDS','S','SG']"""
    if not texto:
        return []
    return [x.strip().upper() for x in texto.split(",")[1:] if x.strip()]


def _primer_float(texto):
    try:
        return float(texto.split(",")[0])
    except (AttributeError, ValueError, IndexError):
        return None
