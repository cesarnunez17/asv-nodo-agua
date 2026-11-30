#!/usr/bin/env python3
"""
base_mision.py - Programa de la PC base para la campania de medicion.

Convive con base_code.py sin tocarlo: usa el mismo protocolo y los mismos
puertos, pero agrega el registro de mediciones, el modelo del campo y la
interfaz con el mapa.

Habla con los botes por radio, o con botes simulados si se le pide, usando
exactamente el mismo codigo: lo unico que cambia es el enlace.

Uso:
  python3 base_mision.py --simular 2 --acelerar 10     # sin hardware
  python3 base_mision.py --puertos COM3,COM4           # con los botes
  python3 base_mision.py --simular 1 --area mi_area.json
"""
import argparse
import json
import logging
import math
import os
import sys
import threading
import time

from flask import Flask, jsonify, render_template, request, send_file

import mapas
from mision import Area, Mision, parsear

AQUI = os.path.dirname(os.path.abspath(__file__))
AREA_POR_DEFECTO = os.path.join(AQUI, "area.json")

# PX4 abandona el modo Offboard si el flujo de consignas baja de 2 Hz, asi que
# la consigna actual se reenvia siempre, tambien mientras el bote mide.
PERIODO_CONSIGNA = 0.4

log = logging.getLogger("mision")
app = Flask(__name__)
estado = {"mision": None, "enlaces": []}


# ---------------------------------------------------------------- enlaces

class EnlaceSerie:
    """
    Enlace por radio con un bote.

    Lee sin bloquear y junta por lineas. base_code.py usa readline() con
    timeout, y con dos botes una linea a medio llegar frena el procesamiento
    del otro; aca eso no puede pasar.
    """

    def __init__(self, puerto, baud=57600, ident=None):
        import serial
        self.id = ident or puerto
        self.ser = serial.Serial(puerto, baud, timeout=0)
        self._resto = ""

    def lineas(self):
        try:
            n = self.ser.in_waiting
            if n:
                self._resto += self.ser.read(n).decode("utf-8", errors="ignore")
        except OSError as e:
            log.warning("%s: error leyendo: %s", self.id, e)
            return []
        partes = self._resto.split("\n")
        self._resto = partes.pop()
        return [p.strip() for p in partes if p.strip()]

    def enviar(self, texto):
        try:
            self.ser.write(texto.encode("utf-8"))
        except OSError as e:
            log.warning("%s: error escribiendo: %s", self.id, e)

    def cerrar(self):
        try:
            self.ser.close()
        except OSError:
            pass


# ---------------------------------------------------------------- lazo

def lazo(mision, enlaces, parar):
    """
    Unico lazo de la base. Es el que decide, y es secuencial a proposito.

    Si los dos botes llegan en el mismo instante, se atienden uno despues del
    otro en la misma vuelta, sin necesidad de candados.

    En cada vuelta se revisa tambien la separacion entre botes. La consigna que
    sale no es el destino sino lo que diga mision.consigna(): para un bote
    retenido es el punto donde se lo freno.
    """
    ultimo_envio = {e.id: 0.0 for e in enlaces}
    retenido_antes = {e.id: False for e in enlaces}

    for e in enlaces:
        destino = mision.arrancar_bote(e.id)
        b = mision.botes.get(e.id)
        if destino:
            log.info("%s -> sector %s, %d puntos, primer destino %s",
                     e.id, (b.sector + 1) if b and b.sector is not None else "?",
                     len(b.ruta) if b else 0, destino)
        else:
            log.warning("%s sin destino: %s", e.id, b.fase if b else "?")

    while not parar.is_set():
        ahora = time.time()

        for e in enlaces:
            for linea in e.lineas():
                tipo, d = parsear(linea)
                if tipo == "pos":
                    mision.al_recibir_pos(e.id, d["x"], d["y"], d["yaw"])
                elif tipo == "home":
                    mision.al_recibir_home(e.id, d["lat"], d["lon"])
                elif tipo == "tele":
                    mision.al_recibir_tele(e.id, d)
                elif tipo == "sens":
                    antes = mision.botes[e.id].muestras if e.id in mision.botes else 0
                    destino = mision.al_recibir_sens(e.id, d)
                    if mision.botes[e.id].muestras == antes:
                        # A nivel debug esto no se ve, y una campania entera
                        # puede descartarse sin que nadie se entere. Las
                        # primeras van como aviso, y despues una de cada diez
                        # para no tapar el registro.
                        b = mision.botes[e.id]
                        if b.descartadas <= 3 or b.descartadas % 10 == 0:
                            log.warning("%s MUESTRA DESCARTADA (%d): %s",
                                        e.id, b.descartadas,
                                        b.motivo_descarte or "motivo desconocido")
                    else:
                        log.info("%s midio en (%.1f, %.1f) %s -> siguiente %s",
                                 e.id, d["x_sp"], d["y_sp"],
                                 "asentada" if d["estable"] else "SIN asentar",
                                 destino if destino else "sector terminado")

        # Red de seguridad: se evalua una vez por vuelta, con las posiciones de
        # todos los botes ya actualizadas.
        mision.revisar_seguridad()

        for e in enlaces:
            b = mision.botes.get(e.id)
            if b and b.retenido != retenido_antes[e.id]:
                if b.retenido:
                    log.warning("%s RETENIDO por %s (separacion < %.0f m)",
                                e.id, b.retenido_por, mision.dist_retener)
                else:
                    log.info("%s liberado, sigue hacia %s", e.id, b.destino)
                retenido_antes[e.id] = b.retenido

            # Reenvio periodico de la consigna, tambien mientras el bote mide o
            # esta retenido: dejar de enviar lo sacaria de Offboard.
            punto = mision.consigna(e.id)
            if punto and (ahora - ultimo_envio[e.id]) >= PERIODO_CONSIGNA:
                e.enviar(f"{punto[0]:.2f},{punto[1]:.2f}\n")
                ultimo_envio[e.id] = ahora

        time.sleep(0.02)


# ---------------------------------------------------------------- web

@app.route("/")
def inicio():
    return render_template("mision.html")


@app.route("/api/estado")
def api_estado():
    m = estado["mision"]
    if m is None:
        return jsonify({"listo": False})
    d = m.estado()
    d["listo"] = True
    return jsonify(d)


# ---------------------------------------------------------------- mapas
#
# El tablero pregunta por el mapa del lugar DONDE ESTA EL BOTE, no por un
# archivo fijo. Mientras no llegue el HOME no hay lugar que consultar, y eso
# es correcto: antes del fijo de GPS no se sabe donde se esta.


def _cajas_del_lugar(m):
    """Cajas de detalle y de ubicacion para el origen actual del area."""
    lat, lon = m.area.origen
    return (mapas.caja_de_area(lat, lon, m.area.vertices),
            mapas.caja_metros(lat, lon, mapas.CONTEXTO_KM * 1000, margen=0))


def _nombre_del_lugar(m):
    lat, lon = m.area.origen
    return f"{m.area.nombre} {lat:.4f},{lon:.4f}"


@app.route("/api/registro")
def api_registro():
    """El CSV de la mision en curso, para bajarlo desde el tablero.

    El tablero dejo de mostrar la tabla de muestras como protagonista: se
    mira el estado en vivo y el registro se baja cuando hace falta. El
    archivo se sigue escribiendo igual, esto solo lo sirve.
    """
    m = estado["mision"]
    if m is None or not os.path.exists(m.ruta_csv):
        return jsonify({"ok": False, "motivo": "todavia no hay registro"}), 409
    return send_file(m.ruta_csv, mimetype="text/csv", as_attachment=True)


@app.route("/api/mapa")
def api_mapa():
    m = estado["mision"]
    if m is None:
        return jsonify({"listo": False})
    d = {"listo": True, "tarea": mapas.tarea(), "origen": m.area.origen}
    if not m.area.origen:
        d["cobertura"] = "sin_home"
        return jsonify(d)

    lat, lon = m.area.origen
    sitio, cobertura = mapas.buscar(lat, lon)
    d["cobertura"] = cobertura
    # Un sitio bajado solo por su detalle (porque la vista amplia ya cubria el
    # lugar) no trae contexto propio: se le presta el de otro sitio que cubra
    # el punto, para que el minimapa no quede vacio.
    if sitio and not sitio.get("contexto"):
        for otro in mapas.cargar():
            c = otro.get("contexto")
            if c and mapas._dentro(c, lat, lon):
                sitio = dict(sitio)
                sitio["contexto"] = c
                break
    d["sitio"] = sitio
    d["capas"] = mapas.capas_en(lat, lon)
    if cobertura in ("ninguna", "contexto"):
        det, ctx = _cajas_del_lugar(m)
        n, mb = mapas.presupuesto(det, None if cobertura == "contexto" else ctx)
        d["falta"] = {"teselas": n, "mb": mb, "nombre": _nombre_del_lugar(m)}
        # Solo se pregunta por la red cuando hace falta, y la respuesta queda
        # cacheada: el tablero consulta este endpoint cada pocos segundos.
        d["internet"] = mapas.hay_internet(forzar=request.args.get("red") == "1")
    return jsonify(d)


@app.route("/api/mapa/descargar", methods=["POST"])
def api_mapa_descargar():
    m = estado["mision"]
    if m is None or not m.area.origen:
        return jsonify({"ok": False, "motivo": "todavia no llego el HOME"}), 409
    cuerpo = request.get_json(silent=True) or {}
    nombre = cuerpo.get("nombre") or _nombre_del_lugar(m)
    det, ctx = _cajas_del_lugar(m)
    _, cobertura = mapas.buscar(*m.area.origen)
    if cobertura == "contexto":
        ctx = None                       # la vista amplia ya la tenemos
    if not mapas.descargar_fondo(nombre, det, ctx):
        return jsonify({"ok": False, "motivo": "ya hay una descarga en curso"}), 409
    log.info("bajando mapa de %s", nombre)
    return jsonify({"ok": True})


@app.route("/api/mapa/omitir", methods=["POST"])
def api_mapa_omitir():
    m = estado["mision"]
    if m is None or not m.area.origen:
        return jsonify({"ok": False}), 409
    mapas.omitir(_nombre_del_lugar(m), *m.area.origen)
    return jsonify({"ok": True})


# ---------------------------------------------------------------- arranque

def area_por_defecto(lado=300.0):
    """
    Cuadrado de lado x lado metros con una esquina en el punto de largada.

    Con paso 30 da una reticula de 11 x 11 = 121 nodos: 11 nodos por lado son
    10 intervalos de 30 m, que es justo el lado.
    """
    return {
        "nombre": "Area de prueba",
        "celda": 10.0,
        "lado": [lado, lado],
        "origen": [-25.3100000, -57.2900000],
    }


def cargar_area(ruta, lado=300.0):
    if not os.path.exists(ruta):
        with open(ruta, "w") as fh:
            json.dump(area_por_defecto(lado), fh, indent=2)
        log.info("Area por defecto escrita en %s", ruta)
    return Area.desde_archivo(ruta)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--simular", type=int, default=0,
                    help="cantidad de botes virtuales (0 = usar los reales)")
    ap.add_argument("--acelerar", type=float, default=1.0,
                    help="multiplicador de tiempo para la simulacion")
    ap.add_argument("--puertos", default="",
                    help="puertos serie de los botes, separados por coma")
    ap.add_argument("--area", default=AREA_POR_DEFECTO)
    ap.add_argument("--nodos", type=int, default=11,
                    help="nodos por lado de la reticula (11 = 11x11 = 121)")
    ap.add_argument("--paso", type=float, default=None,
                    help="separacion de la reticula en metros, en lugar de "
                         "--nodos; si no divide al lado, pierde el borde")
    ap.add_argument("--lado", type=float, default=300.0,
                    help="lado del area cuadrada por defecto, en metros")
    ap.add_argument("--botes", type=int, default=0,
                    help="en cuantos sectores se parte el area "
                         "(por defecto, la cantidad de botes conectados)")
    ap.add_argument("--retener", type=float, default=None,
                    help="separacion en metros a la que se retiene un bote")
    ap.add_argument("--origen-home", action="store_true",
                    help="anclar el area en el HOME real del bote en vez del "
                         "origen escrito en el JSON. Es lo correcto salvo que "
                         "el origen del JSON sea un punto medido de verdad.")
    ap.add_argument("--gp", action="store_true",
                    help="ajustar el proceso gaussiano en vivo. Apagado por "
                         "defecto: en ruta fija no decide nada y a media "
                         "mision las muestras son una traza, donde el ajuste "
                         "de la escala da R2 negativo. El analisis va despues.")
    ap.add_argument("--sin-home", action="store_true",
                    help="prueba en tierra: supone que el NED del bote es el "
                         "marco del area. Sin fijo de GPS no llega HOME y "
                         "TODAS las muestras se descartan; esto lo evita. No "
                         "usar en campania.")
    ap.add_argument("--sim-home", default=None,
                    help="solo con --simular: lat,lon donde 'arma' el bote "
                         "virtual (su HOME), p. ej. --sim-home=-25.314828,"
                         "-57.296440. Sin esto el bote virtual arranca sobre "
                         "el origen del area. Con esto arranca en el punto "
                         "de lanzamiento real y hace el transito hasta el "
                         "primer nodo, igual que en campania. Va pegado con "
                         "'=' porque la latitud es negativa.")
    ap.add_argument("--puerto-web", type=int, default=8000)
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO, stream=sys.stdout,
                        format="%(asctime)s %(levelname)s %(message)s")

    area = cargar_area(args.area, args.lado)
    # Ruta explicita: lista de puntos [x norte, y este] en metros, en el orden
    # en que se recorren. Puede repetir puntos (por ejemplo, volver al origen).
    # Se escribe en el JSON del area con la clave "ruta"; sin la clave, la ruta
    # sale de la reticula como siempre.
    ruta_fija = None
    try:
        with open(args.area, encoding="utf-8") as fh:
            _d = json.load(fh)
        if "ruta" in _d:
            ruta_fija = [(float(p[0]), float(p[1])) for p in _d["ruta"]]
            log.info("Ruta explicita de %d puntos: %s", len(ruta_fija), ruta_fija)
        # "ancla": "home" -> el (0, 0) del area es el HOME real del bote (el
        # punto donde se lo suelta); no hace falta escribir coordenadas.
        if _d.get("ancla") == "home":
            args.origen_home = True
    except (OSError, ValueError, IndexError, TypeError):
        ruta_fija = None
    if args.origen_home:
        # Vaciarlo es lo que habilita que el primer HOME lo fije.
        area.origen = None
        log.info("--origen-home: el area se ancla donde arme el primer bote.")

    # Cuantos botes trabajan a la vez define en cuantos sectores se parte el
    # area. Se resuelve antes de abrir los enlaces porque la mision necesita
    # saberlo para repartir.
    puertos = [p.strip() for p in args.puertos.split(",") if p.strip()]
    n_enlaces = args.simular if args.simular > 0 else len(puertos)
    if n_enlaces == 0:
        log.error("Sin botes. Use --puertos COM3,COM4 o --simular 2")
        return 1
    n_botes = args.botes or n_enlaces

    extra = {}
    if args.retener:
        extra = {"dist_retener": args.retener,
                 "dist_liberar": args.retener * 1.35}
    nodos = None if args.paso else args.nodos
    if args.sin_home:
        extra["offset_supuesto"] = (0.0, 0.0)
    mision = Mision(area, ruta=ruta_fija, n_botes=n_botes, paso=args.paso,
                    nodos=nodos, con_gp=args.gp, **extra)
    estado["mision"] = mision
    if args.sin_home:
        log.warning("--sin-home: el NED de cada bote se toma como marco del "
                    "area. Vale para la prueba en tierra, NO para campania.")

    x0, x1, y0, y1 = area.caja()
    total = sum(len(r) for r in mision.rutas)
    if getattr(area, "es_linea", False):
        d = args.paso or area.lados[0] / max(1, args.nodos - 1)
    else:
        d = args.paso or (x1 - x0) / max(1, args.nodos - 1)
    log.info("Area '%s': %.0f x %.0f m, reticula de %.1f m -> %d nodos, "
             "%d bote(s)", area.nombre, x1 - x0, y1 - y0, d, total, n_botes)
    for i, s in enumerate(mision.sectores):
        log.info("  sector %d: %.0f m2, %d puntos",
                 i + 1, s.superficie(), len(mision.rutas[i]))
    # Cuanto dura la campania: lo que decide si entra en una bateria.
    seg = total / max(1, n_botes) * (d / 1.2 + 48.0)
    log.info("Duracion estimada: %.0f min por bote (transito a 1.2 m/s + 48 s "
             "de estabilizacion media)", seg / 60.0)
    log.info("Seguridad: retiene a %.0f m, libera a %.0f m",
             mision.dist_retener, mision.dist_liberar)

    enlaces = []
    if args.simular > 0:
        from simulador import BoteVirtual, CampoSintetico, EnlaceSimulado
        campo = CampoSintetico(area)
        log.info("Simulando %d bote(s) a %gx. Focos en %s", args.simular,
                 args.acelerar,
                 [(round(f["x"]), round(f["y"])) for f in campo.focos])
        # Largan juntos desde la rampa, como en la realidad: es justo el
        # momento en que pueden estorbarse, antes de separarse a su sector.
        #
        # Y cada uno arma en un punto distinto de la rampa, asi que su HOME no
        # coincide con el origen del area ni con el del otro. Es el caso que
        # obliga a traducir marcos, y se reproduce a proposito: con offset cero
        # el error de marco no se veria nunca en simulacion.
        lat0, lon0 = tuple(area.origen or (-25.31, -57.29))
        # --sim-home: el bote 1 arma en un punto real (el lanzamiento) y su
        # HOME queda desplazado del origen del area esa distancia, como en
        # campania. Sin la opcion, el offset es cero y se comporta como antes.
        hlat, hlon, off = lat0, lon0, (0.0, 0.0)
        if args.sim_home:
            hlat, hlon = [float(v) for v in args.sim_home.split(",")]
            off = area.metros_desde_origen(hlat, hlon) or (0.0, 0.0)
            log.info("--sim-home: el bote arma en %.6f,%.6f, a %.1f m N y "
                     "%.1f m E del origen del area", hlat, hlon, *off)
        for i in range(args.simular):
            dx, dy = 5.0 * i, 12.0 * i
            origen_b = (hlat + dx / 111320.0,
                        hlon + dy / (111320.0 * math.cos(math.radians(lat0))))
            dx, dy = dx + off[0], dy + off[1]
            if i:
                log.info("bote%d arma a %.0f m N, %.0f m E del origen del area",
                         i + 1, dx, dy)
            b = BoteVirtual(f"bote{i + 1}", campo, None,
                            inicio=(0.0, 0.0), origen=origen_b,
                            desvio=(dx, dy),
                            acelerar=args.acelerar, semilla=i)
            enlaces.append(EnlaceSimulado(b))
            b.arrancar()
    else:
        for i, p in enumerate(puertos):
            enlaces.append(EnlaceSerie(p, ident=f"bote{i + 1}"))
            log.info("bote%d en %s", i + 1, p)

    estado["enlaces"] = enlaces
    parar = threading.Event()
    hilo = threading.Thread(target=lazo, args=(mision, enlaces, parar), daemon=True)
    hilo.start()

    log.info("Interfaz en http://localhost:%d/", args.puerto_web)
    log.info("Registro: %s", mision.ruta_csv)
    try:
        try:
            from waitress import serve
            serve(app, host="0.0.0.0", port=args.puerto_web, threads=8,
                  ident="mision")
        except ImportError:
            app.run(host="0.0.0.0", port=args.puerto_web, threaded=True)
    except KeyboardInterrupt:
        pass
    finally:
        parar.set()
        for e in enlaces:
            e.cerrar()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
