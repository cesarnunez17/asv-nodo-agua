#!/usr/bin/env python3
"""
app.py - Plataforma de calibracion asistida del nodo de calidad de agua.

Servidor que corre en la Raspberry del nodo. Se abre desde el celular o la
notebook por WiFi. Esta entrega trae la pantalla de estado: los cuatro
circuitos, su alimentacion, su calibracion guardada y si la lectura esta quieta.

Sirve con waitress, que es un servidor de verdad y Python puro. Si no esta
instalado, cae al servidor de desarrollo de Flask y lo avisa.

Uso:
  python3 app.py                 # waitress, todas las interfaces, puerto 8080
  python3 app.py --puerto 5000
  python3 app.py --dev           # fuerza el servidor de desarrollo
  python3 app.py --sin-cerrojo   # no toma el cerrojo del bus (para depurar)
"""
import argparse
import atexit
import logging
import sys

from flask import Flask, abort, jsonify, render_template, request

from nodo import ETIQUETA, SECUENCIAS, SENSORES, CerrojoBus, Nodo

log = logging.getLogger("calibracion")

app = Flask(__name__)
nodo = Nodo()
cerrojo = CerrojoBus()


@app.route("/")
def inicio():
    return render_template("index.html")


@app.route("/api/estado")
def estado():
    return jsonify(nodo.instantanea())


@app.route("/api/refrescar", methods=["POST"])
def refrescar():
    nombre = (request.json or {}).get("sensor")
    if nombre is not None and nombre not in SENSORES:
        return jsonify({"ok": False, "detalle": "sensor desconocido"}), 400
    log.info("relectura de metadatos: %s", nombre or "todos")
    return jsonify(nodo.refrescar_meta(nombre))


@app.route("/calibrar/<sensor>")
def pantalla_calibrar(sensor):
    if sensor not in SENSORES:
        abort(404)
    return render_template("calibrar.html", sensor=sensor,
                           etiqueta=ETIQUETA[sensor], pasos=SECUENCIAS[sensor])


@app.route("/api/calibrar", methods=["POST"])
def calibrar():
    d = request.json or {}
    sensor, paso = d.get("sensor"), d.get("paso")
    if sensor not in SENSORES:
        return jsonify({"ok": False, "detalle": "sensor desconocido"}), 400

    valor = d.get("valor")
    if valor is not None:
        try:
            valor = float(valor)
        except (TypeError, ValueError):
            return jsonify({"ok": False, "detalle": "valor nominal invalido"}), 400

    r = nodo.calibrar(sensor, paso, valor=valor, forzado=bool(d.get("forzado")))
    log.info("calibracion %s/%s -> %s%s", sensor, paso,
             "ok" if r.get("ok") else r.get("detalle"),
             " (forzada)" if r.get("forzado") else "")
    return jsonify(r)


@app.route("/api/borrar_calibracion", methods=["POST"])
def borrar_calibracion():
    sensor = (request.json or {}).get("sensor")
    if sensor not in SENSORES:
        return jsonify({"ok": False, "detalle": "sensor desconocido"}), 400
    log.warning("borrando calibracion de %s", sensor)
    return jsonify(nodo.borrar_calibracion(sensor))


@app.route("/api/registro")
def registro():
    sensor = request.args.get("sensor")
    if sensor is not None and sensor not in SENSORES:
        return jsonify({"ok": False, "detalle": "sensor desconocido"}), 400
    return jsonify({"filas": nodo.leer_registro(sensor)})


@app.route("/api/salud")
def salud():
    """Para systemd, curl o un chequeo rapido desde otra maquina."""
    d = nodo.instantanea()
    vivos = sum(1 for s in d["sensores"] if s["meta"].get("responde"))
    sano = d["bus"]["vivo"] and vivos > 0
    return jsonify({"sano": sano, "circuitos": vivos, "bus": d["bus"]}), (200 if sano else 503)


def servir(host, puerto, dev):
    if not dev:
        try:
            from waitress import serve
        except ImportError:
            log.warning("waitress no esta instalado; uso el servidor de "
                        "desarrollo de Flask. Instalalo con: "
                        "sudo apt install python3-waitress")
        else:
            serve(app, host=host, port=puerto, threads=8, ident="nodo-calibracion")
            return
    app.run(host=host, port=puerto, threaded=True, debug=False)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--puerto", type=int, default=8080)
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--dev", action="store_true")
    ap.add_argument("--sin-cerrojo", action="store_true")
    args = ap.parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        stream=sys.stdout,
    )

    if not args.sin_cerrojo and not cerrojo.tomar():
        log.error("El bus I2C ya esta tomado por el proceso %s. "
                  "Pare el monitor de campo antes de calibrar.", cerrojo.duenio)
        return 1
    atexit.register(cerrojo.soltar)

    nodo.abrir()
    nodo.arrancar()

    log.info("Plataforma de calibracion escuchando en el puerto %d", args.puerto)
    try:
        servir(args.host, args.puerto, args.dev)
    except KeyboardInterrupt:
        pass
    finally:
        nodo.parar()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
