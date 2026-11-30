#!/usr/bin/env python3
"""
registrador.py - Grabadora de vuelo del bote.

Escribe en la Raspberry, no en la base. Es a proposito: el CSV de la base solo
tiene lo que llego por radio, y el radio se corta. Lo que queda en la Pi es el
registro completo de la campania, y se baja despues.

Cuatro flujos, porque tienen ritmos distintos y mezclarlos obliga a elegir el
mas rapido para todo:

    crudo.csv     una fila por ciclo de los sensores (~1 Hz). TODAS las
                  lecturas, no solo las de los waypoints: hoy el bote lee todo
                  el tiempo y se descarta lo que no cae en una muestra.
    nav.csv       navegacion y estado del vehiculo, a PERIODO_NAV.
    muestras.csv  las muestras SENS, con la linea cruda al lado de los campos
                  ya separados: si manana cambia el formato, la linea original
                  sigue ahi.
    radio.csv     lo que entro y salio por el enlace. Es el unico registro que
                  permite distinguir "la base no mando" de "mando y se perdio".

Y dos archivos mas:

    sesion.json   metadatos, incluido el estado de calibracion leido de los
                  propios circuitos al arrancar. Sin eso, dentro de un mes no
                  hay forma de saber con que calibracion se tomo la campania.
    eventos.log   lo que no es periodico: home fijado, timeouts, fallas.

Dos cosas que no son adorno:

1. Se hace flush y fsync cada PERIODO_FSYNC. La Pi tiene subvoltaje al arranque
   documentado (docs/estado_pruebas_2026-11-12.md) y un corte deja en el buffer
   todo lo no sincronizado. Sin fsync se pierden los ultimos minutos, que son
   justo los que interesan cuando algo salio mal.

2. Ninguna falla de escritura sube al llamador. La mision no puede depender del
   registro: si se llena el disco, el bote tiene que seguir navegando. Las
   fallas se cuentan y se avisan una sola vez.
"""
import datetime
import json
import os
import time

ORDEN = ("rtd", "ph", "ec", "do")

# La telemetria llega mucho mas rapido que esto, pero 2 Hz ya sobra para
# reconstruir la trayectoria de un bote que va a 1,2 m/s: son 60 cm entre filas.
PERIODO_NAV = 0.5

# Cada cuanto se fuerza la bajada a disco. 5 s es el peor caso de perdida.
PERIODO_FSYNC = 5.0

# ACTUAL_POS sale a la velocidad de la telemetria y su contenido ya esta en
# nav.csv. Se cuenta pero no se escribe, para que radio.csv siga siendo legible.
TX_NO_REGISTRADAS = ("ACTUAL_POS:",)

CAB_CRUDO = (["t", "iso", "ciclo"]
             + [f"{n}_{c}" for n in ORDEN for c in ("valor", "vcc", "err")]
             + ["temp_comp", "bus_vivo", "bus_fallas"])

CAB_NAV = ["t", "iso", "x", "y", "yaw", "x_rel", "y_rel", "lat", "lon",
           "x_sp", "y_sp", "estado", "bat_v", "bat_a", "bat_pct",
           "fix", "sats", "hdop", "vel", "modo", "armado"]

CAB_MUESTRAS = ["t", "iso", "x_sp", "y_sp", "temp", "ph", "ec", "do",
                "n", "estable", "lat", "lon", "err", "linea"]

CAB_RADIO = ["t", "iso", "dir", "linea"]


def _csv(campos):
    """Una fila CSV. Cualquier cosa que no sea numero va entre comillas."""
    salida = []
    for v in campos:
        if v is None:
            salida.append("")
        elif isinstance(v, bool):
            salida.append("1" if v else "0")
        elif isinstance(v, float):
            # %.12g y no repr(): los promedios de _promedios() salen con cola
            # binaria (7.407000000000001) y repr la escribe entera. 12 cifras
            # significativas limpian eso y alcanzan de sobra para una latitud,
            # que necesita nueve.
            salida.append("%.12g" % v)
        elif isinstance(v, int):
            salida.append(str(v))
        else:
            t = str(v).replace('"', "'")
            salida.append(f'"{t}"' if ("," in t or "\n" in t) else t)
    return ",".join(salida) + "\n"


class Registrador:
    """
    Una instancia por sesion. Crea su carpeta y abre sus archivos.

    Se usa asi:

        reg = Registrador()
        reg.abrir()
        ...
        reg.crudo(nodo.instantanea())      # barato: no toca el bus
        reg.nav(x=..., y=..., ...)         # se autolimita a PERIODO_NAV
        reg.muestra(linea_sens)
        reg.radio("rx", linea)
        reg.cerrar()
    """

    def __init__(self, base=None, periodo_nav=PERIODO_NAV,
                 periodo_fsync=PERIODO_FSYNC, etiqueta=None):
        aqui = os.path.dirname(os.path.abspath(__file__))
        raiz = base or os.path.join(aqui, "..", "..", "data", "sesiones")
        marca = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        nombre = f"sesion_{marca}" + (f"_{etiqueta}" if etiqueta else "")
        self.dir = os.path.abspath(os.path.join(raiz, nombre))

        self.periodo_nav = periodo_nav
        self.periodo_fsync = periodo_fsync

        self.t0 = time.time()
        self._fh = {}
        self._ultimo_nav = 0.0
        self._ultimo_fsync = 0.0
        self._ultimo_ciclo = None
        self._meta = {}

        self.filas = {"crudo": 0, "nav": 0, "muestras": 0, "radio": 0}
        self.tx_omitidas = 0
        self.fallas = 0
        self._falla_avisada = False
        self.activo = False

    # ---------- ciclo de vida ----------

    def abrir(self):
        """Crea la carpeta y escribe los encabezados. Si falla, queda inactivo."""
        try:
            os.makedirs(self.dir, exist_ok=True)
            for nombre, cab in (("crudo", CAB_CRUDO), ("nav", CAB_NAV),
                                ("muestras", CAB_MUESTRAS), ("radio", CAB_RADIO)):
                fh = open(os.path.join(self.dir, f"{nombre}.csv"), "a",
                          buffering=1, encoding="utf-8")
                if fh.tell() == 0:
                    fh.write(",".join(cab) + "\n")
                self._fh[nombre] = fh
            self._fh["eventos"] = open(os.path.join(self.dir, "eventos.log"), "a",
                                       buffering=1, encoding="utf-8")
            self.activo = True
            self.evento(f"sesion abierta en {self.dir}")
        except OSError as e:
            self.activo = False
            print(f"[registrador] no se pudo abrir {self.dir}: {e}")
        return self.activo

    def cerrar(self):
        # El evento va antes del volcado de metadatos, para que el conteo de
        # filas que queda en sesion.json incluya a este ultimo.
        self.evento("sesion cerrada")
        self.metadatos(cerrada=self._iso(), filas=dict(self.filas),
                       tx_omitidas=self.tx_omitidas, fallas=self.fallas,
                       duracion_s=round(time.time() - self.t0, 1))
        for fh in self._fh.values():
            try:
                fh.flush()
                os.fsync(fh.fileno())
                fh.close()
            except (OSError, ValueError):
                pass
        self._fh = {}
        self.activo = False

    # ---------- flujos ----------

    def crudo(self, inst):
        """
        Una fila por ciclo nuevo de los sensores.

        Se llama en cada vuelta del lazo principal, que gira cada 10 ms, asi que
        hay que filtrar: el contador de ciclos del Nodo dice si hay lectura
        nueva. Sin ese filtro se escribirian cien filas identicas por segundo.
        """
        if not self.activo or not inst:
            return
        ciclo = inst.get("ciclos")
        if ciclo is not None and ciclo == self._ultimo_ciclo:
            return
        self._ultimo_ciclo = ciclo

        por_nombre = {s["nombre"]: s for s in inst.get("sensores", [])}
        fila = [self._t(), self._iso(), ciclo]
        for n in ORDEN:
            s = por_nombre.get(n) or {}
            fila += [s.get("valor"), (s.get("meta") or {}).get("vcc"), s.get("error")]
        bus = inst.get("bus") or {}
        fila += [inst.get("temperatura"), bus.get("vivo"), bus.get("fallas")]
        self._fila("crudo", fila)

    def nav(self, **c):
        """Estado del vehiculo. Se autolimita: llamarla siempre es correcto."""
        if not self.activo:
            return
        ahora = time.time()
        if (ahora - self._ultimo_nav) < self.periodo_nav:
            return
        self._ultimo_nav = ahora
        self._fila("nav", [self._t(), self._iso()] + [c.get(k) for k in CAB_NAV[2:]])

    def muestra(self, linea):
        """
        Una muestra SENS, tal como se mando.

        Se guardan los campos separados y tambien la linea cruda. El parseo de
        aca puede quedar desactualizado si el formato cambia; la linea, no.
        """
        if not self.activo or not linea:
            return
        cruda = linea.strip()
        # Doce campos: x_sp,y_sp,t,temp,ph,ec,do,n,estable,lat,lon,err. El
        # ultimo es la lista de circuitos que fallaron y suele venir vacio, asi
        # que es facil contar once y perderlo justo cuando importa.
        campos = [None] * 12
        cuerpo = cruda[5:] if cruda.startswith("SENS:") else cruda
        partes = cuerpo.split(",")
        for i in range(min(len(partes), 12)):
            campos[i] = partes[i].strip() or None
        # campos[2] es el t del bote; se descarta porque esta fila ya lleva el
        # suyo, con la misma base de tiempo que los otros flujos.
        fila = ([self._t(), self._iso()] + campos[:2] + campos[3:12] + [cruda])
        self._fila("muestras", fila)

    def radio(self, direccion, linea):
        """'rx' o 'tx'. Lo unico que distingue 'no mando' de 'se perdio'."""
        if not self.activo or not linea:
            return
        cruda = linea.strip()
        if direccion == "tx" and cruda.startswith(TX_NO_REGISTRADAS):
            self.tx_omitidas += 1
            return
        self._fila("radio", [self._t(), self._iso(), direccion, cruda])

    def evento(self, texto):
        if not self.activo:
            return
        try:
            self._fh["eventos"].write(f"{self._iso()} {texto}\n")
            self.filas["eventos"] = self.filas.get("eventos", 0) + 1
        except (OSError, ValueError, KeyError):
            self._anotar_falla()

    # ---------- metadatos ----------

    def metadatos(self, **campos):
        """Mezcla y reescribe sesion.json. Se puede llamar varias veces."""
        if not self.activo:
            return
        self._meta.update(campos)
        self._meta.setdefault("abierta", self._iso(self.t0))
        try:
            ruta = os.path.join(self.dir, "sesion.json")
            with open(ruta, "w", encoding="utf-8") as fh:
                json.dump(self._meta, fh, indent=2, ensure_ascii=False,
                          default=str)
                fh.flush()
                os.fsync(fh.fileno())
        except OSError:
            self._anotar_falla()

    def estado_circuitos(self, inst):
        """
        Foto de los circuitos para sesion.json: calibracion, firmware y vcc.

        Esto es trazabilidad, no diagnostico. Dentro de un mes, mirando el CSV,
        la pregunta va a ser con que calibracion se tomo; la respuesta tiene que
        estar en la sesion, no en la memoria de nadie.
        """
        if not inst:
            return
        circuitos = {}
        for s in inst.get("sensores", []):
            meta = s.get("meta") or {}
            circuitos[s["nombre"]] = {
                "responde": meta.get("responde"),
                "cal": meta.get("cal"),
                "firmware": meta.get("firmware") or meta.get("version"),
                "vcc": meta.get("vcc"),
                "salidas": meta.get("salidas"),
                "error": s.get("error"),
            }
        self.metadatos(circuitos=circuitos)

    # ---------- interno ----------

    def _fila(self, flujo, campos):
        try:
            self._fh[flujo].write(_csv(campos))
            self.filas[flujo] += 1
        except (OSError, ValueError, KeyError):
            self._anotar_falla()
            return
        ahora = time.time()
        if (ahora - self._ultimo_fsync) >= self.periodo_fsync:
            self._ultimo_fsync = ahora
            self._sincronizar()

    def _sincronizar(self):
        for fh in self._fh.values():
            try:
                fh.flush()
                os.fsync(fh.fileno())
            except (OSError, ValueError):
                self._anotar_falla()

    def _anotar_falla(self):
        self.fallas += 1
        if not self._falla_avisada:
            self._falla_avisada = True
            print(f"[registrador] fallo escribiendo en {self.dir}; "
                  "la mision sigue, el registro queda incompleto")

    def _t(self):
        return round(time.time() - self.t0, 2)

    def _iso(self, t=None):
        return datetime.datetime.fromtimestamp(
            t if t is not None else time.time()).isoformat(timespec="milliseconds")

    def resumen(self):
        if not self.activo:
            return "registro INACTIVO"
        return (f"crudo {self.filas['crudo']} | nav {self.filas['nav']} | "
                f"muestras {self.filas['muestras']} | radio {self.filas['radio']}"
                + (f" | {self.fallas} fallas" if self.fallas else ""))
