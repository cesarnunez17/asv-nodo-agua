#!/usr/bin/env python3
"""
descarga.py - Servidor para bajar los registros de campania desde la Pi.

Proceso aparte, a proposito. El lazo de asv_code.py tiene que girar cada 10 ms
para sostener el flujo de consignas a 2 Hz que PX4 exige para no abandonar
Offboard; meterle un servidor web adentro es arriesgar la navegacion por una
comodidad. Aca no toca nada: solo lee la carpeta de sesiones.

Tampoco toca el bus I2C, asi que puede convivir con la plataforma de
calibracion y con el servicio de medicion sin conflicto.

Uso:
    python3 descarga.py                  # en el 8081
    python3 descarga.py --puerto 9000
    python3 descarga.py --dir /otra/ruta/sesiones

Desde la notebook, con la Pi en la misma red:
    http://<ip-de-la-pi>:8081/
"""
import argparse
import io
import json
import os
import shutil
import sys
import zipfile
from datetime import datetime

from flask import (Flask, abort, jsonify, render_template_string,
                   send_file, send_from_directory)

AQUI = os.path.dirname(os.path.abspath(__file__))
DIR_SESIONES = os.path.abspath(os.path.join(AQUI, "..", "..", "data", "sesiones"))
# Se reusa la hoja de estilo de la plataforma de calibracion: una sola fuente
# para los colores y el modo oscuro.
DIR_ESTATICO = os.path.abspath(os.path.join(AQUI, "..", "calib", "static"))

FLUJOS = ("crudo", "nav", "muestras", "radio")

app = Flask(__name__, static_folder=DIR_ESTATICO, static_url_path="/static")
app.config["DIR"] = DIR_SESIONES


def _raiz():
    return app.config["DIR"]


def _sesiones():
    """Carpetas de sesion, la mas reciente primero."""
    raiz = _raiz()
    if not os.path.isdir(raiz):
        return []
    salida = []
    for nombre in sorted(os.listdir(raiz), reverse=True):
        ruta = os.path.join(raiz, nombre)
        if not os.path.isdir(ruta):
            continue
        salida.append(_resumen(nombre, ruta))
    return salida


def _resumen(nombre, ruta):
    meta = {}
    try:
        with open(os.path.join(ruta, "sesion.json"), encoding="utf-8") as fh:
            meta = json.load(fh)
    except (OSError, ValueError):
        pass

    archivos, total = [], 0
    for f in sorted(os.listdir(ruta)):
        p = os.path.join(ruta, f)
        if os.path.isfile(p):
            n = os.path.getsize(p)
            total += n
            archivos.append({"nombre": f, "bytes": n})

    filas = meta.get("filas") or {}
    circuitos = meta.get("circuitos") or {}
    # Una sesion sin 'cerrada' se corto sin pasar por el finally: corte de
    # alimentacion, o todavia esta corriendo. Hay que poder distinguirlo.
    return {
        "nombre": nombre,
        "abierta": meta.get("abierta"),
        "cerrada": meta.get("cerrada"),
        "limpia": bool(meta.get("cerrada")),
        "duracion_s": meta.get("duracion_s"),
        "filas": {k: filas.get(k) for k in FLUJOS},
        "muestras": filas.get("muestras"),
        "fallas": meta.get("fallas"),
        "home": ([meta.get("home_lat"), meta.get("home_lon")]
                 if meta.get("home_lat") is not None else None),
        "circuitos": {k: v.get("cal") for k, v in circuitos.items()},
        "archivos": archivos,
        "bytes": total,
    }


def _ruta_segura(nombre):
    """Resuelve una sesion por nombre, sin dejar salir de la carpeta raiz."""
    raiz = _raiz()
    ruta = os.path.abspath(os.path.join(raiz, nombre))
    if os.path.commonpath([ruta, raiz]) != raiz or not os.path.isdir(ruta):
        abort(404)
    return ruta


def _zip(rutas, base):
    """Zip en memoria. Una campania son pocos MB; no hace falta streaming."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for ruta in rutas:
            for raiz, _, archivos in os.walk(ruta):
                for f in archivos:
                    p = os.path.join(raiz, f)
                    z.write(p, os.path.relpath(p, base))
    buf.seek(0)
    return buf


# ---------------------------------------------------------------- rutas

@app.route("/api/sesiones")
def api_sesiones():
    libre = None
    try:
        libre = shutil.disk_usage(_raiz()).free
    except OSError:
        pass
    return jsonify({"sesiones": _sesiones(), "dir": _raiz(), "libre": libre})


@app.route("/sesion/<nombre>.zip")
def zip_sesion(nombre):
    ruta = _ruta_segura(nombre)
    return send_file(_zip([ruta], _raiz()), mimetype="application/zip",
                     as_attachment=True, download_name=f"{nombre}.zip")


@app.route("/sesion/<nombre>/<archivo>")
def archivo_sesion(nombre, archivo):
    ruta = _ruta_segura(nombre)
    # Se fuerza descarga: un CSV de 2 MB abierto en el navegador no sirve de
    # nada y en el celular lo cuelga.
    return send_from_directory(ruta, archivo, as_attachment=True)


@app.route("/todo.zip")
def zip_todo():
    raiz = _raiz()
    rutas = [os.path.join(raiz, s["nombre"]) for s in _sesiones()]
    if not rutas:
        abort(404)
    marca = datetime.now().strftime("%Y%m%d_%H%M")
    return send_file(_zip(rutas, raiz), mimetype="application/zip",
                     as_attachment=True, download_name=f"sesiones_{marca}.zip")


PAGINA = """<!doctype html>
<html lang="es"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Registros de campania</title>
<link rel="stylesheet" href="/static/estilo.css">
<style>
  body { margin: 0; background: var(--bg); color: var(--fg);
         font: 15px/1.5 system-ui, -apple-system, Segoe UI, Roboto, sans-serif; }
  .caja { max-width: 980px; margin: 0 auto;
          padding-block: 28px;
          padding-left: max(16px, env(safe-area-inset-left, 0px));
          padding-right: max(16px, env(safe-area-inset-right, 0px)); }
  h1 { font-size: 22px; margin: 0 0 4px; }
  .sub { color: var(--muted); font-size: 13px; margin-bottom: 20px; }
  .ses { background: var(--panel); border: 1px solid var(--line);
         border-radius: 10px; padding: 16px; margin-bottom: 14px; }
  .fila { display: flex; flex-wrap: wrap; gap: 12px; align-items: baseline;
          justify-content: space-between; }
  .nom { font-family: var(--mono); font-size: 14px; font-weight: 600;
         min-width: 0; overflow-wrap: anywhere; }
  .cifras { display: flex; flex-wrap: wrap; gap: 18px; margin: 12px 0;
            font-size: 13px; color: var(--muted); }
  .cifras b { color: var(--fg); font-variant-numeric: tabular-nums;
              font-weight: 600; }
  .chip { font-size: 11px; padding: 2px 8px; border-radius: 99px;
          letter-spacing: .02em; text-transform: uppercase; }
  .ok { background: var(--ok-bg); color: var(--ok); }
  .bad { background: var(--bad-bg); color: var(--bad); }
  .warn { background: var(--warn-bg); color: var(--warn); }
  a.bot { display: inline-block; text-decoration: none; font-size: 13px;
          padding: 7px 13px; border-radius: 7px; border: 1px solid var(--line);
          color: var(--fg); background: var(--hueco); }
  a.bot:hover { border-color: var(--tenue); }
  a.prim { background: var(--fg); color: var(--bg); border-color: var(--fg); }
  .archivos { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 12px;
              padding-top: 12px; border-top: 1px solid var(--line-soft); }
  .archivos a { font-family: var(--mono); font-size: 12px; }
  .vacio { color: var(--muted); background: var(--panel); padding: 28px;
           border-radius: 10px; border: 1px solid var(--line); text-align: center; }
  .pie { color: var(--tenue); font-size: 12px; margin-top: 22px; }
</style></head>
<body><div class="caja">
  <h1>Registros de campania</h1>
  <div class="sub" id="sub">cargando...</div>
  <div id="lista"></div>
  <div class="pie" id="pie"></div>
</div>
<script>
function tam(n) {
  if (n === null || n === undefined) return "--";
  var u = ["B", "kB", "MB", "GB"], i = 0;
  while (n >= 1024 && i < u.length - 1) { n /= 1024; i++; }
  return (i ? n.toFixed(1) : n) + " " + u[i];
}
function dur(s) {
  if (!s) return "--";
  var h = Math.floor(s / 3600), m = Math.round((s % 3600) / 60);
  return h ? h + " h " + m + " min" : m + " min";
}
function fecha(s) { return s ? s.replace("T", " ").slice(0, 19) : "--"; }
function num(v) { return (v === null || v === undefined) ? "--" : v; }

fetch("/api/sesiones").then(function (r) { return r.json(); }).then(function (d) {
  document.getElementById("sub").textContent =
    d.sesiones.length + " sesion(es) en " + d.dir +
    (d.libre !== null ? "  ·  " + tam(d.libre) + " libres en disco" : "");
  if (!d.sesiones.length) {
    document.getElementById("lista").innerHTML =
      '<div class="vacio">Todavia no hay sesiones registradas.</div>';
    return;
  }
  document.getElementById("lista").innerHTML = d.sesiones.map(function (s) {
    var cal = Object.keys(s.circuitos || {}).map(function (k) {
      return k + " " + (s.circuitos[k] || "?");
    }).join(" · ");
    return '<div class="ses">' +
      '<div class="fila"><span class="nom">' + s.nombre + '</span>' +
      '<span class="chip ' + (s.limpia ? "ok" : "warn") + '">' +
      (s.limpia ? "cerrada" : "cortada") + '</span></div>' +
      '<div class="cifras">' +
        '<span>inicio <b>' + fecha(s.abierta) + '</b></span>' +
        '<span>duracion <b>' + dur(s.duracion_s) + '</b></span>' +
        '<span>muestras <b>' + num(s.muestras) + '</b></span>' +
        '<span>lecturas crudas <b>' + num(s.filas.crudo) + '</b></span>' +
        '<span>navegacion <b>' + num(s.filas.nav) + '</b></span>' +
        '<span>peso <b>' + tam(s.bytes) + '</b></span>' +
        (s.fallas ? '<span class="chip bad">' + s.fallas + ' fallas de escritura</span>' : '') +
      '</div>' +
      (cal ? '<div class="cifras"><span>calibracion <b>' + cal + '</b></span></div>' : '') +
      '<a class="bot prim" href="/sesion/' + s.nombre + '.zip">Bajar la sesion (zip)</a>' +
      '<div class="archivos">' + s.archivos.map(function (a) {
        return '<a class="bot" href="/sesion/' + s.nombre + '/' + a.nombre + '">' +
               a.nombre + ' <span style="color:var(--tenue)">' + tam(a.bytes) + '</span></a>';
      }).join("") + '</div></div>';
  }).join("");
  document.getElementById("pie").innerHTML =
    '<a class="bot" href="/todo.zip">Bajar todas las sesiones</a>';
});
</script></body></html>
"""


@app.route("/")
def inicio():
    return render_template_string(PAGINA)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--puerto", type=int, default=8081,
                    help="8080 lo usa la plataforma de calibracion")
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--dir", default=DIR_SESIONES)
    args = ap.parse_args()

    app.config["DIR"] = os.path.abspath(args.dir)
    print(f"Sesiones en {app.config['DIR']}")
    print(f"Descarga en http://{args.host}:{args.puerto}/")
    try:
        from waitress import serve
        serve(app, host=args.host, port=args.puerto, threads=4, ident="descarga")
    except ImportError:
        app.run(host=args.host, port=args.puerto, threaded=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
