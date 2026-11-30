#!/usr/bin/env python3
"""
mision.py - Logica de la mision en la PC base.

Mantiene el estado de cada bote, recibe las mediciones, las registra y
actualiza un proceso gaussiano por parametro. Decide el siguiente punto.

Dos modos, con la misma maquinaria:
  - ruta fija: los puntos salen de una lista preparada de antemano
  - autonomo: los elige un planificador (pendiente; engancha en siguiente_punto)

Coordenadas: todo el trabajo se hace en metros relativos al punto de largada,
que es el marco NED que ya usan los botes y es consistente dentro de una misma
mision. La latitud y longitud viajan con cada muestra solo para ubicarla en el
mapa y para el registro; el GPS deriva y no sirve como marco de trabajo.

Con mas de un bote hay dos mecanismos independientes contra el choque:

  1. Sectorizacion. El area se parte en tantos sectores de area equivalente
     como botes haya, y cada bote recorre solo el suyo. Los caminos no pueden
     cruzarse porque los sectores no se solapan. Es la linea de DARP (Kapoutsis
     et al.), el estandar para cobertura con varios robots.

  2. Red de seguridad en vivo. La base conoce las dos posiciones, asi que mide
     la separacion en cada vuelta y retiene al bote de menor prioridad si se
     acercan demasiado. Cubre lo que la sectorizacion no puede: la frontera
     entre sectores, la deriva por viento y un sector mal definido.

La prioridad es estricta y por orden de identificador: bote1 nunca cede. Eso
es lo que evita el abrazo mortal, en el que los dos se retienen mutuamente y
ninguno se mueve nunca mas.
"""
import csv
import datetime
import json
import math
import os
import threading
import time

import numpy as np
# sklearn se importa dentro de _ajustar_modelo, no aca: con el GP apagado (que
# es lo normal en ruta fija) la base corre sin tenerlo instalado, y en una
# notebook prestada eso es la diferencia entre levantar el tablero o no.

# Con datos poco ruidosos el optimizador del nucleo avisa que llego al borde
# del rango permitido. Es inofensivo y llena la consola; run_gwo.py del
# proyecto ya lo silencia del mismo modo. Va junto al resto de sklearn, dentro
# de _ajustar_modelo, para no arrastrar la dependencia al importar.

AQUI = os.path.dirname(os.path.abspath(__file__))
# La carpeta de datos cuelga al lado del programa, no mas arriba: asi cae en el
# mismo lugar sin importar a que profundidad se copien los archivos.
RUTA_REGISTRO = os.path.join(AQUI, "data", "misiones")

PARAMETROS = ("temp", "ph", "ec", "do")
ETIQUETA = {"temp": "Temperatura", "ph": "pH",
            "ec": "Conductividad", "do": "Oxigeno disuelto"}
UNIDAD = {"temp": "C", "ph": "", "ec": "uS/cm", "do": "mg/L"}
DECIMALES = {"temp": 2, "ph": 3, "ec": 1, "do": 2}

COLUMNAS = ["timestamp", "bote", "sector", "x_sp", "y_sp", "x", "y",
            "lat", "lon", "temp", "ph", "ec", "do", "n", "estable", "errores"]

# Un grado de latitud son ~111320 m. Para un area de cientos de metros alcanza
# de sobra; no vale la pena una proyeccion completa.
M_POR_GRADO = 111320.0

# Red de seguridad. Dos umbrales distintos a proposito: si se retiene y se
# libera a la misma distancia, el bote queda entrando y saliendo de la
# retencion muchas veces por segundo.
#
# El valor sale de sumar lo que puede equivocarse el sistema: el bote mide unos
# 1.2 m, el GPS tiene unos 3 m de error en cada uno, y el radio de llegada es
# de 3 m. 15 m deja margen de sobra sin frenar al bote a cada rato.
DIST_RETENER = 15.0
DIST_LIBERAR = 20.0

# Cuanto puede diferir la consigna que el bote dice haber medido de la que la
# base le habia pedido, para aceptar la muestra. El bote devuelve el valor
# exacto que recibio, asi que medio metro es de sobra.
#
# Hace falta por la retencion: al bote retenido se le manda su propia posicion
# para que se quede quieto, y el bote, que no sabe nada de la retencion, cree
# que llego y mide ahi. Esa muestra no es de ningun punto de la ruta y hay que
# descartarla, o quedaria registrada y haria avanzar el recorrido de mas.
TOL_CONSIGNA = 0.5


# ---------------------------------------------------------------- geometria

def _area_poligono(vertices):
    """Area por la formula del cordon de zapato. Sin signo."""
    if len(vertices) < 3:
        return 0.0
    s = 0.0
    for i in range(len(vertices)):
        x1, y1 = vertices[i]
        x2, y2 = vertices[(i + 1) % len(vertices)]
        s += x1 * y2 - x2 * y1
    return abs(s) / 2.0


def _recortar(vertices, eje, limite, lado):
    """
    Recorta el poligono contra un semiplano (Sutherland-Hodgman).

    eje 0 corta en x, eje 1 corta en y. lado -1 conserva lo que queda por
    debajo del limite, +1 lo que queda por encima.
    """
    if not vertices:
        return []
    salida = []
    n = len(vertices)
    for i in range(n):
        a = vertices[i]
        b = vertices[(i + 1) % n]
        da = (a[eje] - limite) * lado
        db = (b[eje] - limite) * lado
        if da >= 0:
            salida.append(a)
        if (da >= 0) != (db >= 0):
            t = da / (da - db)
            salida.append((a[0] + t * (b[0] - a[0]),
                           a[1] + t * (b[1] - a[1])))
    return salida


def _cortes_por_area(vertices, eje, lo_eje, hi_eje, n):
    """Valores del eje que reparten el area del poligono en n partes iguales."""
    total = _area_poligono(vertices)
    cortes = []
    for k in range(1, n):
        objetivo = total * k / n
        lo, hi = lo_eje, hi_eje
        for _ in range(60):
            med = (lo + hi) / 2
            if _area_poligono(_recortar(vertices, eje, med, -1)) < objetivo:
                lo = med
            else:
                hi = med
        cortes.append((lo + hi) / 2)
    return cortes


def _cortes_por_puntos(puntos, eje, n):
    """
    Valores del eje que reparten los puntos del recorrido en n partes iguales.

    Es mejor criterio que el area: lo que dura la mision no lo decide cuantos
    metros cuadrados le tocan a cada bote sino cuantos puntos tiene que medir,
    porque en cada uno se queda parado hasta que las lecturas se asientan.

    El peine deja los puntos en columnas, asi que solo se puede cortar entre
    columnas. Si no hay columnas suficientes para n sectores, devuelve menos
    cortes de los pedidos y el que llama cae al reparto por area.
    """
    cuenta = {}
    for p in puntos:
        cuenta[p[eje]] = cuenta.get(p[eje], 0) + 1
    vals = sorted(cuenta)
    if len(vals) < n:
        return []
    total = sum(cuenta.values())
    cortes, acum, k = [], 0, 1
    for i in range(len(vals) - 1):
        acum += cuenta[vals[i]]
        # Quedan tantas columnas como cortes faltan: hay que cortar aca o no
        # alcanzan.
        forzado = (len(vals) - 1 - i) <= (n - 1 - len(cortes))
        if k < n and (acum >= round(total * k / n) or forzado):
            cortes.append((vals[i] + vals[i + 1]) / 2)
            k += 1
    return cortes if len(cortes) == n - 1 else []


def sectorizar(area, n, puntos=None):
    """
    Parte el area en n sectores, uno por bote.

    Corta en franjas perpendiculares al lado mas largo, por dos razones: las
    franjas salen anchas en vez de tiras finas, y la frontera entre sectores
    vecinos queda lo mas corta posible, que es justo donde los botes podrian
    encontrarse.

    Si se le pasa el recorrido, reparte los puntos en partes iguales; si no,
    reparte el area. En los dos casos los cortes no quedan a distancias
    iguales: con un area irregular, franjas de igual ancho dan trabajo muy
    desparejo. Es la propiedad de reparto equivalente de DARP.
    """
    n = max(1, int(n))
    if n == 1:
        return [area]

    x0, x1, y0, y1 = area.caja()
    eje = 0 if (x1 - x0) >= (y1 - y0) else 1
    lo_eje, hi_eje = (x0, x1) if eje == 0 else (y0, y1)
    if _area_poligono(area.vertices) <= 0:
        return [area]

    cortes = _cortes_por_puntos(puntos, eje, n) if puntos else []
    if not cortes:
        cortes = _cortes_por_area(area.vertices, eje, lo_eje, hi_eje, n)

    bordes = [lo_eje] + cortes + [hi_eje]
    sectores = []
    for i in range(n):
        v = _recortar(area.vertices, eje, bordes[i], +1)
        v = _recortar(v, eje, bordes[i + 1], -1)
        if len(v) < 3:
            continue
        sectores.append(Area([(round(a, 3), round(b, 3)) for a, b in v],
                             celda=area.celda, origen=area.origen,
                             nombre=f"{area.nombre} / sector {i + 1}"))
    return sectores or [area]


# ---------------------------------------------------------------- area

def _girar(p, rumbo):
    """
    Pasa un punto (u, v) del marco del rectangulo al marco norte/este.

    u va hacia el rumbo dado (grados, horario desde el norte) y v hacia
    rumbo + 90. Con rumbo 0 es la identidad: u = norte, v = este.
    """
    t = math.radians(rumbo)
    u, v = p
    return (u * math.cos(t) - v * math.sin(t),
            u * math.sin(t) + v * math.cos(t))


class Area:
    """
    Area de estudio: un poligono en metros relativos al punto de largada.

    Se define por sus vertices. Un rectangulo es un poligono de cuatro puntos,
    asi que no hacen falta dos formas distintas.
    """

    def __init__(self, vertices, celda=10.0, origen=None, nombre="area",
                 rumbo=0.0, lados=None):
        self.vertices = [(float(a), float(b)) for a, b in vertices]
        self.celda = float(celda)
        self.origen = origen            # (lat, lon) del punto de largada
        self.nombre = nombre
        # Rectangulo girado: `rumbo` es el angulo, en grados en sentido horario
        # desde el norte geografico, hacia el que apunta el primer lado
        # (lados[0]); el segundo lado apunta a rumbo + 90 (hacia el este si el
        # rumbo es 0). La esquina del origen no se mueve: el area gira sobre
        # ella. Los vertices quedan ya girados, en el marco norte/este.
        self.rumbo = float(rumbo)
        self.lados = tuple(lados) if lados else None
        self.es_linea = False
        self._grilla = None

    @classmethod
    def desde_archivo(cls, ruta):
        with open(ruta) as fh:
            d = json.load(fh)
        if "linea" in d:
            # Misiones en linea recta: {"largo": m, "rumbo": grados}. El area
            # es una franja delgada (solo para dibujar y ubicar el bote) y la
            # ruta son puntos sobre el eje de la franja, desde el origen.
            ln = d["linea"]
            a = cls.rectangulo(d.get("origen"), float(ln["largo"]),
                               float(ln.get("ancho", 2.0)),
                               d.get("celda", 2.0), d.get("nombre", "linea"),
                               rumbo=ln.get("rumbo", 0.0))
            a.es_linea = True
            return a
        if "lado" in d:
            lado = d["lado"]
            lx, ly = (lado, lado) if isinstance(lado, (int, float)) else lado
            return cls.rectangulo(d.get("origen"), lx, ly,
                                  d.get("celda", 10.0),
                                  d.get("nombre", "area"),
                                  rumbo=d.get("rumbo", 0.0))
        return cls(d["vertices"], d.get("celda", 10.0),
                   d.get("origen"), d.get("nombre", "area"))

    @classmethod
    def rectangulo(cls, origen, lado_x, lado_y=None, celda=10.0,
                   nombre="area", rumbo=0.0):
        """
        Rectangulo de lado_x por lado_y metros con una esquina en el origen.

        x crece al norte y y al este, igual que el NED de los botes. Con esto
        el area se define por su tamanio fisico y no escribiendo vertices a
        mano, que es como hace falta para que la reticula de tantos nodos por
        lado.
        """
        lado_y = lado_x if lado_y is None else lado_y
        v = [(0.0, 0.0), (lado_x, 0.0), (lado_x, lado_y), (0.0, lado_y)]
        if rumbo:
            v = [_girar(p, rumbo) for p in v]
        return cls(v, celda, origen, nombre, rumbo=rumbo,
                   lados=(lado_x, lado_y))

    def contiene(self, x, y):
        """Punto en poligono por el metodo del rayo."""
        dentro = False
        n = len(self.vertices)
        for i in range(n):
            x1, y1 = self.vertices[i]
            x2, y2 = self.vertices[(i + 1) % n]
            if (y1 > y) != (y2 > y):
                corte = x1 + (y - y1) * (x2 - x1) / (y2 - y1)
                if x < corte:
                    dentro = not dentro
        return dentro

    def caja(self):
        xs = [v[0] for v in self.vertices]
        ys = [v[1] for v in self.vertices]
        return min(xs), max(xs), min(ys), max(ys)

    def superficie(self):
        return _area_poligono(self.vertices)

    def grilla(self):
        """Centros de celda que caen dentro del poligono."""
        if self._grilla is not None:
            return self._grilla
        x0, x1, y0, y1 = self.caja()
        pts = []
        x = x0 + self.celda / 2
        while x < x1:
            y = y0 + self.celda / 2
            while y < y1:
                if self.contiene(x, y):
                    pts.append((x, y))
                y += self.celda
            x += self.celda
        self._grilla = np.array(pts) if pts else np.zeros((0, 2))
        return self._grilla

    def a_latlon(self, x, y):
        """x es norte, y es este, en metros desde el punto de largada."""
        if not self.origen:
            return None, None
        lat0, lon0 = self.origen
        lat = lat0 + x / M_POR_GRADO
        lon = lon0 + y / (M_POR_GRADO * math.cos(math.radians(lat0)))
        return lat, lon

    def centro(self):
        x0, x1, y0, y1 = self.caja()
        return ((x0 + x1) / 2, (y0 + y1) / 2)

    def metros_desde_origen(self, lat, lon):
        """
        Desplazamiento en metros de un punto geografico respecto del origen.

        Es lo que permite llevar el NED de cada bote, que esta referido a su
        propio HOME, al marco unico del area.
        """
        if not self.origen:
            return None
        lat0, lon0 = self.origen
        return ((lat - lat0) * M_POR_GRADO,
                (lon - lon0) * M_POR_GRADO * math.cos(math.radians(lat0)))


def repartir(ruta, sectores):
    """
    Reparte los puntos de un recorrido entre los sectores.

    Se hace un solo peine sobre el area entera y despues se reparte, en vez de
    un peine independiente por sector. Importa por dos cosas: la cantidad total
    de puntos no cambia con la cantidad de botes, asi que una campania de un
    bote y otra de dos son comparables; y a cada sector le toca una cantidad
    proporcional a su area, no a como le cayo la grilla.

    El orden del peine se conserva dentro de cada sector, que es lo que hace
    que el recorrido siga siendo un barrido y no un salto de un lado a otro.
    """
    if len(sectores) == 1:
        return [list(ruta)]
    rutas = [[] for _ in sectores]
    for p in ruta:
        i = next((k for k, s in enumerate(sectores) if s.contiene(*p)), None)
        if i is None:
            # Punto justo sobre un corte: se lo da al sector mas cercano, para
            # no perderlo del relevamiento.
            i = min(range(len(sectores)),
                    key=lambda k: _dist(p, sectores[k].centro()))
        rutas[i].append(p)
    return rutas


def ruta_reticula(area, paso=None, nodos=None):
    """
    Recorrido en peine sobre la reticula exacta del area.

    A diferencia de ruta_peine, los nodos caen en posiciones exactas contadas
    desde la esquina del area, con los bordes incluidos.

    Dos formas de pedirla, y conviene entender la diferencia:

      nodos=11  ->  11 nodos por lado, separados lado/10. La reticula cubre
                    siempre el area entera, sea cual sea el lado.
      paso=30   ->  nodos cada 30 m desde la esquina. Si el paso no divide al
                    lado, el ultimo nodo queda corto y se pierde una franja del
                    borde: con lado 300 y paso 40, los nodos llegan hasta 280 y
                    quedan 20 m sin relevar.

    Por eso es mejor pedirla por cantidad de nodos, que es como se piensa una
    campania: "once por once".

    Esta reticula es el conjunto de puntos de medicion, y es tambien el
    conjunto de candidatos que ve el planificador. La grilla de prediccion del
    GP es aparte y mas fina: se predice fino a partir de muestras gruesas.
    """
    if getattr(area, "es_linea", False):
        largo = area.lados[0]
        if nodos:
            n = max(1, int(nodos) - 1)
            p = largo / n
        else:
            p = paso
            n = int(largo / p + 1e-9)
        pts = [_girar((i * p, 0.0), area.rumbo) for i in range(n + 1)]
        return [(round(x, 2), round(y, 2)) for x, y in pts]
    if getattr(area, "rumbo", 0.0) and getattr(area, "lados", None):
        return _reticula_girada(area, paso, nodos)
    x0, x1, y0, y1 = area.caja()
    if nodos:
        nx = ny = max(1, int(nodos) - 1)
        paso_x, paso_y = (x1 - x0) / nx, (y1 - y0) / ny
    else:
        paso_x = paso_y = paso
        nx = int((x1 - x0) / paso + 1e-9)
        ny = int((y1 - y0) / paso + 1e-9)
    puntos = []
    for i in range(nx + 1):
        x = x0 + i * paso_x
        columna = []
        for j in range(ny + 1):
            y = y0 + j * paso_y
            # El borde del poligono cae justo sobre el nodo, asi que el test de
            # punto en poligono es ambiguo ahi. Se afloja hacia adentro una
            # milesima para que los nodos del borde cuenten.
            if area.contiene(x, y) or area.contiene(
                    x - _signo(x - (x0 + x1) / 2) * 1e-3,
                    y - _signo(y - (y0 + y1) / 2) * 1e-3):
                columna.append((round(x, 2), round(y, 2)))
        if i % 2:
            columna.reverse()
        puntos.extend(columna)
    return puntos


def _reticula_girada(area, paso=None, nodos=None):
    """
    Mismo peine que ruta_reticula, pero sobre el rectangulo girado: la reticula
    se arma en el marco del rectangulo (u, v) y recien despues se gira al
    marco norte/este. Asi las filas quedan paralelas a los lados del area y no
    a los ejes del mapa.
    """
    lu, lv = area.lados
    if nodos:
        nu = nv = max(1, int(nodos) - 1)
        paso_u, paso_v = lu / nu, lv / nv
    else:
        paso_u = paso_v = paso
        nu = int(lu / paso + 1e-9)
        nv = int(lv / paso + 1e-9)
    puntos = []
    for i in range(nu + 1):
        columna = [_girar((i * paso_u, j * paso_v), area.rumbo)
                   for j in range(nv + 1)]
        columna = [(round(x, 2), round(y, 2)) for x, y in columna]
        if i % 2:
            columna.reverse()
        puntos.extend(columna)
    return puntos


def _signo(v):
    return 1.0 if v > 0 else (-1.0 if v < 0 else 0.0)


def ruta_peine(area, paso=None):
    """
    Recorrido en peine sobre el area: el barrido clasico de relevamiento.

    Va y vuelve en franjas, de modo que cada punto queda cerca del anterior y
    no se pierde tiempo cruzando el area de lado a lado.
    """
    paso = paso or area.celda * 3
    x0, x1, y0, y1 = area.caja()
    puntos, fila, x = [], 0, x0 + paso / 2
    while x < x1:
        columna = []
        y = y0 + paso / 2
        while y < y1:
            if area.contiene(x, y):
                columna.append((round(x, 2), round(y, 2)))
            y += paso
        if fila % 2:
            columna.reverse()
        puntos.extend(columna)
        fila += 1
        x += paso
    return puntos


# ---------------------------------------------------------------- botes

class Bote:
    """Lo que la base sabe de un bote."""

    def __init__(self, ident):
        self.id = ident
        self.fase = "esperando orden"
        self.destino = None
        self.pos = None               # (x, y) en el marco del area
        self.pos_cruda = None         # (x, y) tal como las manda el bote
        self.yaw = None
        self.origen = None            # (lat, lon) de su HOME
        # Desplazamiento del HOME del bote respecto del origen del area. Hasta
        # que llega su HOME no se sabe, y sin eso su NED no es comparable con
        # el del otro bote: toda la separacion saldria corrida.
        self.offset = None
        self.traza = []               # ultimas posiciones, para el mapa
        self.muestras = 0
        self.descartadas = 0
        self.motivo_descarte = None   # por que se descarto la ultima
        self.ultimo_contacto = None
        self.tele = {}                # bateria, GPS, velocidad, modo
        self.tele_t = None            # cuando llego la ultima linea TELE

        # Sector propio y su recorrido. Cada bote avanza por su propia lista,
        # asi que dos botes nunca pueden recibir el mismo punto.
        self.sector = None            # indice, o None si todavia no tiene
        self.ruta = []
        self.indice = 0

        # Red de seguridad
        self.retenido = False
        self.retenido_por = None
        self.retenido_desde = None
        self.pos_retenido = None       # se fija al empezar la retencion

    # ---------- marcos de coordenadas ----------

    def a_area(self, p):
        """Del NED propio del bote al marco del area."""
        if p is None or self.offset is None:
            return None
        return (round(p[0] + self.offset[0], 2),
                round(p[1] + self.offset[1], 2))

    def a_bote(self, p):
        """Del marco del area al NED propio del bote, para mandarle consigna."""
        if p is None or self.offset is None:
            return None
        return (p[0] - self.offset[0], p[1] - self.offset[1])

    def resumen(self):
        return {"id": self.id, "fase": self.fase, "destino": self.destino,
                "pos": self.pos, "yaw": self.yaw, "muestras": self.muestras,
                "traza": self.traza[-400:],
                "sector": self.sector, "descartadas": self.descartadas,
                "motivo_descarte": self.motivo_descarte,
                "puntos": len(self.ruta), "indice": self.indice,
                "retenido": self.retenido, "retenido_por": self.retenido_por,
                "ultimo_contacto": self.ultimo_contacto,
                "tele": self.tele,
                "tele_edad": (None if self.tele_t is None
                              else round(time.time() - self.tele_t, 1))}


# ---------------------------------------------------------------- mision

class Mision:
    """Estado completo de la mision. Es el unico que decide."""

    def __init__(self, area, ruta=None, n_botes=1, paso=None, nodos=None,
                 dist_retener=DIST_RETENER, dist_liberar=DIST_LIBERAR,
                 offset_supuesto=None, con_gp=False):
        self.area = area
        self.paso = paso
        self.nodos = nodos
        self.dist_retener = float(dist_retener)
        self.dist_liberar = float(dist_liberar)
        # Para la prueba en tierra: sin fijo de GPS, PX4 no publica
        # HOME_POSITION, el bote nunca manda HOME y sin offset NINGUNA muestra
        # se puede ubicar en el area, asi que se descartan todas. Con un offset
        # supuesto de (0,0) el NED del bote ES el marco del area y la cadena
        # corre entera. No sirve para campania: ahi el offset real importa.
        self.offset_supuesto = offset_supuesto
        # En ruta fija el GP no decide nada: el recorrido ya esta escrito. Y en
        # vivo engania, porque hasta media mision las muestras son una traza y
        # no una reticula, que es el caso donde el ajuste de la escala por
        # verosimilitud marginal da R2 negativo. Se deja para el analisis
        # posterior, con la campania completa. Con --gp se enciende igual.
        self.con_gp = bool(con_gp)
        self._aviso_origen = False

        # Un sector por bote, cada uno con su propio recorrido en peine. Con un
        # solo bote el sector es el area entera, asi que es el mismo codigo.
        if ruta is not None:
            base = list(ruta)
        else:
            base = ruta_reticula(area, paso, nodos)
        self.sectores = sectorizar(area, n_botes, puntos=base)
        self.rutas = repartir(base, self.sectores)
        self.libres = list(range(len(self.sectores)))

        self.botes = {}
        self.muestras = []
        self.arrancada = datetime.datetime.now()
        self._mutex = threading.Lock()
        self._gp = {}
        self._campo = {}
        self.ruta_csv = self._abrir_registro()

    # ---------- registro ----------

    def _abrir_registro(self):
        carpeta = os.path.abspath(RUTA_REGISTRO)
        os.makedirs(carpeta, exist_ok=True)
        ruta = os.path.join(
            carpeta, self.arrancada.strftime("mision_%Y%m%d_%H%M%S.csv"))
        with open(ruta, "w", newline="") as fh:
            csv.DictWriter(fh, fieldnames=COLUMNAS).writeheader()
        return ruta

    def _registrar(self, fila):
        try:
            with open(self.ruta_csv, "a", newline="") as fh:
                csv.DictWriter(fh, fieldnames=COLUMNAS).writerow(fila)
        except OSError:
            pass

    # ---------- entradas desde los botes ----------

    def bote(self, ident):
        if ident not in self.botes:
            b = Bote(ident)
            if self.offset_supuesto is not None:
                b.offset = tuple(self.offset_supuesto)
            self.botes[ident] = b
        return self.botes[ident]

    def al_recibir_home(self, ident, lat, lon):
        b = self.bote(ident)
        b.origen = (lat, lon)
        # El primer bote que anuncia su origen fija el del area, si no venia
        # puesto en la configuracion.
        if self.area.origen is None:
            self.area.origen = (lat, lon)
            for s in self.sectores:
                s.origen = (lat, lon)
        else:
            # Si el origen declarado en area.json esta lejos del HOME real, todo
            # lo georreferenciado queda corrido: la imagen de fondo cae en otro
            # lado y las lat/lon de las muestras son de un lugar donde nadie
            # estuvo. Pasa solo con un origen de relleno, y en silencio.
            d = self.area.metros_desde_origen(lat, lon)
            if d and math.hypot(*d) > 1000.0 and not self._aviso_origen:
                self._aviso_origen = True
                print(f"AVISO: el HOME de {ident} ({lat:.6f}, {lon:.6f}) esta a "
                      f"{math.hypot(*d) / 1000:.1f} km del origen declarado en el "
                      f"area {self.area.origen}. Si ese origen es de relleno, "
                      f"usa --origen-home.")
        b.offset = self.area.metros_desde_origen(lat, lon)
        # Si ya habia llegado una posicion antes del HOME, recien ahora se la
        # puede ubicar en el marco del area.
        if b.pos is None and b.pos_cruda is not None:
            b.pos = b.a_area(b.pos_cruda)

    def al_recibir_pos(self, ident, x, y, yaw):
        b = self.bote(ident)
        b.pos_cruda = (round(x, 2), round(y, 2))
        b.yaw = round(yaw, 1)
        b.ultimo_contacto = _ahora()
        # Sin su HOME no se puede llevar al marco del area, y una posicion en
        # el marco equivocado es peor que no tenerla: haria que la red de
        # seguridad mida separaciones que no existen.
        if b.offset is None:
            b.pos = None
            b.fase = "sin referencia (falta HOME)"
            return
        b.pos = b.a_area(b.pos_cruda)
        if not b.traza or _lejos(b.traza[-1], b.pos, 1.0):
            b.traza.append(b.pos)
        if b.fase in ("esperando orden", "sin referencia (falta HOME)") \
                and b.destino is not None:
            b.fase = "navegando"

    def al_recibir_tele(self, ident, d):
        b = self.bote(ident)
        b.tele = d
        b.tele_t = time.time()
        b.ultimo_contacto = _ahora()

    def al_recibir_sens(self, ident, campos):
        """
        Registra la muestra, actualiza el modelo y devuelve el punto siguiente.

        campos trae la consigna donde se midio, los cuatro parametros, cuantas
        lecturas se promediaron, si se asento, y la posicion geografica.
        """
        with self._mutex:
            b = self.bote(ident)
            b.ultimo_contacto = _ahora()

            # El bote informa la consigna en su propio NED. Se la lleva al
            # marco del area para compararla y para registrarla.
            en_area = b.a_area((campos["x_sp"], campos["y_sp"]))
            if en_area is None:
                b.descartadas += 1
                # Esta es la falla silenciosa cara: el bote mide bien, manda
                # bien, y la base tira todo porque no sabe donde esta su marco.
                b.motivo_descarte = ("falta HOME: sin el origen del bote la "
                                     "muestra no se puede ubicar en el area")
                return b.destino
            x_sp, y_sp = en_area

            # La muestra tiene que venir del punto que la base pidio. Si no
            # coincide, es de una retencion o es un reenvio viejo: se descarta
            # sin registrar y se le repite el destino que le toca.
            if (b.destino is not None
                    and _dist((x_sp, y_sp), b.destino) > TOL_CONSIGNA):
                b.descartadas += 1
                b.motivo_descarte = (
                    f"midio en ({x_sp:.1f}, {y_sp:.1f}) pero el destino pedido "
                    f"es ({b.destino[0]:.1f}, {b.destino[1]:.1f})")
                return b.destino

            b.muestras += 1
            b.motivo_descarte = None
            lat, lon = campos.get("lat"), campos.get("lon")
            if lat is None and self.area.origen:
                lat, lon = self.area.a_latlon(x_sp, y_sp)

            muestra = {
                "t": _ahora(), "bote": ident, "sector": b.sector,
                "x": x_sp, "y": y_sp, "lat": lat, "lon": lon,
                "n": campos.get("n"), "estable": campos.get("estable"),
                "errores": campos.get("errores", ""),
            }
            for p in PARAMETROS:
                muestra[p] = campos.get(p)
            self.muestras.append(muestra)

            self._registrar({
                "timestamp": muestra["t"], "bote": ident,
                "sector": "" if b.sector is None else b.sector + 1,
                "x_sp": x_sp, "y_sp": y_sp,
                "x": b.pos[0] if b.pos else "", "y": b.pos[1] if b.pos else "",
                "lat": "" if lat is None else round(lat, 7),
                "lon": "" if lon is None else round(lon, 7),
                "temp": muestra["temp"], "ph": muestra["ph"],
                "ec": muestra["ec"], "do": muestra["do"],
                "n": muestra["n"], "estable": muestra["estable"],
                "errores": muestra["errores"],
            })

            self._ajustar_modelo()
            b.destino = self.siguiente_punto(b)
            b.fase = "navegando" if b.destino else "sector terminado"
            return b.destino

    # ---------- decision ----------

    def siguiente_punto(self, bote):
        """
        Modo ruta fija: el siguiente punto del recorrido de su propio sector.

        Ya no hace falta comparar contra el destino del otro bote: los sectores
        no se solapan, asi que dos botes no pueden apuntar al mismo lugar ni
        cruzarse de camino.

        El planificador autonomo se engancha aca: misma firma, otra regla.
        """
        if bote.sector is None:
            return None
        if bote.indice < len(bote.ruta):
            p = bote.ruta[bote.indice]
            bote.indice += 1
            return p
        return None

    def _asignar_sector(self, bote):
        """
        Le da al bote el sector libre cuyo centro le queda mas cerca.

        Asi cada bote arranca trabajando donde ya esta, en vez de cruzar el
        area entera para llegar a su sector.
        """
        if not self.libres:
            return None
        if bote.pos is None:
            i = self.libres.pop(0)
        else:
            i = min(self.libres,
                    key=lambda k: _dist(bote.pos, self.sectores[k].centro()))
            self.libres.remove(i)
        bote.sector = i
        bote.ruta = list(self.rutas[i])
        bote.indice = 0
        return i

    def arrancar_bote(self, ident):
        """Le asigna sector y primer destino, cuando el bote aparece."""
        with self._mutex:
            b = self.bote(ident)
            if b.sector is None:
                if self._asignar_sector(b) is None:
                    b.fase = "sin sector libre"
                    return None
            if b.destino is None:
                b.destino = self.siguiente_punto(b)
                b.fase = "navegando" if b.destino else "sector terminado"
            return b.destino

    # ---------- red de seguridad ----------

    def revisar_seguridad(self):
        """
        Mira la separacion entre botes y retiene al de menor prioridad.

        Prioridad estricta por orden de identificador: bote1 nunca cede, asi
        que siempre hay al menos uno moviendose y la situacion se desarma sola.
        Si los dos cedieran, quedarian frenados para siempre.

        Un bote que ya esta midiendo no se retiene nunca. Esta quieto sobre su
        punto, no va a chocar a nadie, y cambiarle la consigna le haria tirar
        la ventana de medicion y empezar de nuevo.
        """
        with self._mutex:
            ids = sorted(self.botes)
            for i, ident in enumerate(ids):
                b = self.botes[ident]
                if b.pos is None or b.fase != "navegando":
                    b.retenido, b.retenido_por = False, None
                    continue
                # Histeresis: cuesta mas liberar que retener.
                umbral = self.dist_liberar if b.retenido else self.dist_retener
                culpable, mas_cerca = None, None
                for otro in ids[:i]:          # solo los de mayor prioridad
                    o = self.botes[otro]
                    if o.pos is None:
                        continue
                    d = _dist(b.pos, o.pos)
                    if d < umbral and (mas_cerca is None or d < mas_cerca):
                        culpable, mas_cerca = otro, d
                if culpable and not b.retenido:
                    # Se fija el punto donde se lo frena. Si en cambio se le
                    # mandara su posicion al dia, la consigna cambiaria en cada
                    # vuelta por la deriva y el bote estaria reiniciandose solo.
                    b.retenido_desde = _ahora()
                    b.pos_retenido = b.pos
                b.retenido = culpable is not None
                b.retenido_por = culpable
                if not b.retenido:
                    b.retenido_desde = None
                    b.pos_retenido = None

    def consigna(self, ident):
        """
        Que punto mandarle al bote en esta vuelta.

        Si esta retenido se le manda el punto donde se lo freno: se queda
        quieto pero el flujo de consignas no se corta, que es lo que PX4
        necesita para no salirse de Offboard.
        """
        b = self.botes.get(ident)
        if b is None or b.destino is None:
            return None
        punto = b.pos_retenido if (b.retenido and b.pos_retenido) else b.destino
        # El bote navega en su propio NED, asi que la consigna sale traducida a
        # su marco. La base piensa siempre en el marco del area.
        return b.a_bote(punto)

    def separaciones(self):
        """Distancia entre cada par de botes, para la interfaz."""
        ids = sorted(i for i in self.botes if self.botes[i].pos)
        return [[a, c, round(_dist(self.botes[a].pos, self.botes[c].pos), 1)]
                for n, a in enumerate(ids) for c in ids[n + 1:]]

    # ---------- modelo ----------

    def _ajustar_modelo(self):
        """
        Un proceso gaussiano por parametro sobre los puntos ya medidos.

        El modelo es uno solo para toda el area, con las muestras de todos los
        botes juntas: los sectores reparten el trabajo, no el campo.

        El WhiteKernel absorbe el ruido de medicion: sin el, el GP intenta
        pasar exactamente por cada muestra y el campo sale lleno de picos
        falsos alrededor de cada punto.
        """
        if not self.con_gp or len(self.muestras) < 3:
            self._campo = {}
            return
        try:
            from warnings import simplefilter
            from sklearn.exceptions import ConvergenceWarning
            from sklearn.gaussian_process import GaussianProcessRegressor
            from sklearn.gaussian_process.kernels import RBF, WhiteKernel
            simplefilter("ignore", category=ConvergenceWarning)
        except ImportError:
            if not getattr(self, "_aviso_sklearn", False):
                self._aviso_sklearn = True
                print("Sin scikit-learn: el GP queda apagado. "
                      "pip install scikit-learn")
            self.con_gp = False
            return
        X = np.array([[m["x"], m["y"]] for m in self.muestras])
        grilla = self.area.grilla()
        if len(grilla) == 0:
            return

        for p in PARAMETROS:
            y = np.array([m[p] if m[p] is not None else np.nan
                          for m in self.muestras])
            ok = ~np.isnan(y)
            if ok.sum() < 3:
                continue
            escala = max(self.area.celda * 2, 20.0)
            kernel = (RBF(length_scale=escala, length_scale_bounds=(5.0, 500.0))
                      + WhiteKernel(noise_level=1e-3,
                                    noise_level_bounds=(1e-10, 1e2)))
            gp = GaussianProcessRegressor(kernel=kernel, normalize_y=True)
            try:
                gp.fit(X[ok], y[ok])
                mu, sigma = gp.predict(grilla, return_std=True)
            except Exception:
                continue
            self._gp[p] = gp
            self._campo[p] = {"mu": mu.tolist(), "sigma": sigma.tolist()}

    # ---------- salida para la interfaz ----------

    def estado(self):
        with self._mutex:
            grilla = self.area.grilla()
            dueno = {}
            for b in self.botes.values():
                if b.sector is not None:
                    dueno[b.sector] = b.id
            hechos = sum(b.indice for b in self.botes.values())
            total = sum(len(r) for r in self.rutas)
            return {
                "area": {
                    "vertices": self.area.vertices,
                    "celda": self.area.celda,
                    "origen": self.area.origen,
                    "nombre": self.area.nombre,
                    "caja": self.area.caja(),
                },
                "sectores": [
                    {"id": i, "vertices": s.vertices,
                     "bote": dueno.get(i), "puntos": len(self.rutas[i]),
                     "superficie": round(s.superficie())}
                    for i, s in enumerate(self.sectores)
                ],
                "grilla": grilla.tolist() if self.con_gp else [],
                "campo": self._campo,
                "con_gp": self.con_gp,
                "rutas": self.rutas,
                "puntos_hechos": hechos,
                "puntos_total": total,
                "botes": [b.resumen() for b in self.botes.values()],
                "muestras": self.muestras,
                "seguridad": {
                    "retener": self.dist_retener,
                    "liberar": self.dist_liberar,
                    "separaciones": self.separaciones(),
                    "retenidos": [b.id for b in self.botes.values()
                                  if b.retenido],
                },
                "parametros": [
                    {"id": p, "etiqueta": ETIQUETA[p], "unidad": UNIDAD[p],
                     "decimales": DECIMALES[p]} for p in PARAMETROS
                ],
                "registro": os.path.basename(self.ruta_csv),
                "arrancada": self.arrancada.isoformat(timespec="seconds"),
            }


# ---------------------------------------------------------------- lectura

def parsear(linea):
    """
    Interpreta una linea recibida de un bote.

    Devuelve (tipo, datos) o (None, None) si no es de las nuestras. Lo que no
    se reconoce se ignora en silencio, igual que hacia base_code.py.
    """
    linea = linea.strip()

    if linea.startswith("ACTUAL_POS:"):
        try:
            x, y, yaw = [float(v) for v in linea[11:].split(",")]
            return "pos", {"x": x, "y": y, "yaw": yaw}
        except (ValueError, IndexError):
            return None, None

    if linea.startswith("HOME:"):
        try:
            lat, lon = [float(v) for v in linea[5:].split(",")]
            return "home", {"lat": lat, "lon": lon}
        except (ValueError, IndexError):
            return None, None

    if linea.startswith("TELE:"):
        c = (linea[5:].split(",") + [""] * 9)[:9]
        try:
            return "tele", {
                "bat_v": _f(c[0]), "bat_a": _f(c[1]), "bat_pct": _f(c[2]),
                "fix": None if _f(c[3]) is None else int(_f(c[3])),
                "sats": None if _f(c[4]) is None else int(_f(c[4])),
                "hdop": _f(c[5]), "vel": _f(c[6]),
                "armado": None if c[7] == "" else bool(int(c[7])),
                "modo": None if _f(c[8]) is None else int(_f(c[8])),
            }
        except (ValueError, IndexError):
            return None, None

    if linea.startswith("SENS:"):
        campos = linea[5:].split(",")
        if len(campos) < 11:
            return None, None
        try:
            d = {
                "x_sp": float(campos[0]), "y_sp": float(campos[1]),
                "t": _f(campos[2]),
                "temp": _f(campos[3]), "ph": _f(campos[4]),
                "ec": _f(campos[5]), "do": _f(campos[6]),
                "n": int(campos[7]), "estable": int(campos[8]),
                "lat": _f(campos[9]), "lon": _f(campos[10]),
                "errores": campos[11] if len(campos) > 11 else "",
            }
            return "sens", d
        except (ValueError, IndexError):
            return None, None

    return None, None


def _f(s):
    try:
        v = float(s)
        return None if math.isnan(v) else v
    except (TypeError, ValueError):
        return None


def _dist(a, b):
    return math.hypot(a[0] - b[0], a[1] - b[1])


def _lejos(a, b, d):
    return _dist(a, b) >= d


def _ahora():
    return datetime.datetime.now().isoformat(timespec="seconds")
