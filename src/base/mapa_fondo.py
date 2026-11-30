#!/usr/bin/env python3
"""
mapa_fondo.py - Baja una imagen satelital del area y la deja lista para usar
sin internet.

Se corre UNA VEZ, en casa, con conexion. En el lago no hay, asi que el
dashboard nunca pide nada a la red: lee el PNG y el JSON que deja este script.

    python3 mapa_fondo.py                       # usa area.json
    python3 mapa_fondo.py --area patio.json
    python3 mapa_fondo.py --zoom 19 --margen 80
    python3 mapa_fondo.py --fuente osm          # mapa en vez de satelital

Deja en static/:
    fondo.png   la imagen armada con las teselas
    fondo.json  las esquinas en lat/lon, el zoom y la atribucion

Sobre el zoom: cada nivel duplica la resolucion. En un area de 300 m,
z=18 da ~0,6 m/pixel y z=19 ~0,3 m/pixel. Mas alla de 19 muchas zonas no
tienen imagen y devuelven teselas en blanco o la del nivel anterior reescalada.

ATRIBUCION: las dos fuentes exigen credito y el dashboard lo muestra sobre la
imagen. No lo saques.
"""
import argparse
import json
import math
import os
import sys
import urllib.request

AQUI = os.path.dirname(os.path.abspath(__file__))
ESTATICO = os.path.join(AQUI, "static")
TESELA = 256

FUENTES = {
    "esri": {
        "url": ("https://server.arcgisonline.com/ArcGIS/rest/services/"
                "World_Imagery/MapServer/tile/{z}/{y}/{x}"),
        "atribucion": "Imagenes: Esri, Maxar, Earthstar Geographics",
        "ext": "jpeg",
    },
    "osm": {
        "url": "https://tile.openstreetmap.org/{z}/{x}/{y}.png",
        "atribucion": "(c) OpenStreetMap contributors",
        "ext": "png",
    },
}

AGENTE = "water_quality_node/1.0 (FIUNA PINV01-819; investigacion academica)"


# ---------------------------------------------------------------- mercator

def a_tesela(lat, lon, z):
    """Lat/lon -> coordenadas de tesela (fraccionarias) en Web Mercator."""
    n = 2.0 ** z
    xt = (lon + 180.0) / 360.0 * n
    r = math.radians(lat)
    yt = (1.0 - math.asinh(math.tan(r)) / math.pi) / 2.0 * n
    return xt, yt


def a_latlon(xt, yt, z):
    """La inversa, para saber donde caen las esquinas de la imagen armada."""
    n = 2.0 ** z
    lon = xt / n * 360.0 - 180.0
    lat = math.degrees(math.atan(math.sinh(math.pi * (1.0 - 2.0 * yt / n))))
    return lat, lon


# ---------------------------------------------------------------- area

def caja_del_area(ruta, margen):
    """Devuelve (lat_min, lat_max, lon_min, lon_max) con margen en metros."""
    with open(ruta, encoding="utf-8") as fh:
        a = json.load(fh)
    origen = a.get("origen")
    if not origen:
        sys.exit(f"{ruta} no tiene 'origen': sin lat/lon no hay nada que bajar.")
    lat0, lon0 = origen

    if a.get("vertices"):
        xs = [v[0] for v in a["vertices"]]
        ys = [v[1] for v in a["vertices"]]
    else:
        lado = a.get("lado") or [300.0, 300.0]
        xs, ys = [0.0, lado[0]], [0.0, lado[1]]

    # x es norte, y es este: la misma convencion que mision.py
    m_grado = 111320.0
    cos0 = math.cos(math.radians(lat0))
    lats = [lat0 + (x + s) / m_grado for x in (min(xs), max(xs)) for s in (-margen, margen)]
    lons = [lon0 + (y + s) / (m_grado * cos0) for y in (min(ys), max(ys)) for s in (-margen, margen)]
    return min(lats), max(lats), min(lons), max(lons), a.get("nombre", "area")


# ---------------------------------------------------------------- bajada

def caja_del_gps(ruta, margen):
    """
    Caja a partir de lat/lon ya registradas, en vez del origen declarado.

    Sirve para cualquier CSV con columnas lat y lon: el de la mision en la
    base, o nav.csv y muestras.csv de la sesion del bote. Es lo mas honesto que
    hay, porque sale de donde el bote estuvo y no de un punto escrito a mano
    que puede ser de relleno.
    """
    import csv as _csv
    lats, lons = [], []
    with open(ruta, newline="", encoding="utf-8") as fh:
        for fila in _csv.DictReader(fh):
            try:
                la, lo = float(fila.get("lat", "")), float(fila.get("lon", ""))
            except (TypeError, ValueError):
                continue
            if la == 0.0 and lo == 0.0:
                continue                      # centinela de GPS sin fijo
            lats.append(la)
            lons.append(lo)
    if len(lats) < 2:
        sys.exit(f"{ruta} no tiene al menos dos filas con lat/lon validas.")

    m_grado = 111320.0
    cos0 = math.cos(math.radians(sum(lats) / len(lats)))
    dlat = margen / m_grado
    dlon = margen / (m_grado * cos0)
    ancho = (max(lats) - min(lats)) * m_grado
    largo = (max(lons) - min(lons)) * m_grado * cos0
    print(f"  {len(lats)} posiciones GPS; recorrido de {ancho:.0f} x {largo:.0f} m")
    return (min(lats) - dlat, max(lats) + dlat,
            min(lons) - dlon, max(lons) + dlon, os.path.basename(ruta))


def armar(fuente, z, lat_min, lat_max, lon_min, lon_max, etiqueta):
    """
    Baja las teselas que cubren la caja y las pega en una sola imagen.

    Devuelve (imagen, metadatos) donde los metadatos llevan las esquinas REALES
    de la imagen armada, que son las de las teselas enteras y no las de la caja
    pedida. Guardar las de la caja desplaza todo y el mapa miente.
    """
    import hashlib
    import io
    from PIL import Image

    # El eje y de las teselas crece hacia el sur, al reves que la latitud.
    x0, y0 = (int(math.floor(v)) for v in a_tesela(lat_max, lon_min, z))
    x1, y1 = (int(math.floor(v)) for v in a_tesela(lat_min, lon_max, z))
    nx, ny = x1 - x0 + 1, y1 - y0 + 1
    total = nx * ny
    print(f"  [{etiqueta}] zoom {z}: {nx} x {ny} = {total} teselas "
          f"({nx * TESELA} x {ny * TESELA} px)")
    if total > 400:
        sys.exit("Son demasiadas teselas. Baja el zoom o achica la caja.")

    lienzo = Image.new("RGB", (nx * TESELA, ny * TESELA), (32, 36, 42))
    fallaron = 0
    # Esri no devuelve error cuando no tiene imagen: manda una tesela gris que
    # dice "Map data not yet available". Se baja bien, pesa bien, y uno se
    # entera recien al mirar el tablero. Si muchas son identicas, es eso.
    huellas = {}
    for j in range(ny):
        for i in range(nx):
            datos = bajar(fuente, z, x0 + i, y0 + j)
            if datos is None:
                fallaron += 1
                continue
            try:
                h = hashlib.md5(datos).hexdigest()
                huellas[h] = huellas.get(h, 0) + 1
                lienzo.paste(Image.open(io.BytesIO(datos)).convert("RGB"),
                             (i * TESELA, j * TESELA))
            except Exception as e:                   # noqa: BLE001
                print(f"    tesela {x0+i},{y0+j} ilegible: {e}")
                fallaron += 1
        print(f"    fila {j + 1}/{ny}")

    if fallaron == total:
        sys.exit(f"[{etiqueta}] no se bajo ninguna tesela. Revisa la conexion.")
    if fallaron:
        print(f"    AVISO: {fallaron} de {total} teselas sin bajar")

    lat_sup, lon_izq = a_latlon(x0, y0, z)
    lat_inf, lon_der = a_latlon(x1 + 1, y1 + 1, z)
    meta = {
        "zoom": z, "norte": lat_sup, "sur": lat_inf,
        "oeste": lon_izq, "este": lon_der,
        "ancho_px": nx * TESELA, "alto_px": ny * TESELA,
        "teselas_faltantes": fallaron,
        "repetidas": max(huellas.values()) if huellas else 0,
        "distintas": total - fallaron,
    }
    return lienzo, meta


def zoom_para(km, objetivo_px=1100):
    """
    Zoom que hace que 'km' entren en ~objetivo_px pixeles.

    Se calcula en vez de fijarlo porque el cuerpo de agua manda: Ypacarai pide
    un zoom y una pileta otro, y un numero fijo sirve para uno solo.
    """
    for z in range(16, 7, -1):
        m_por_px = 156543.03 / (2 ** z)        # en el ecuador, alcanza para elegir
        if km * 1000 / m_por_px <= objetivo_px:
            return z
    return 8


def bajar(fuente, z, x, y, intentos=3):
    cfg = FUENTES[fuente]
    url = cfg["url"].format(z=z, x=x, y=y)
    for i in range(intentos):
        try:
            pedido = urllib.request.Request(url, headers={"User-Agent": AGENTE})
            with urllib.request.urlopen(pedido, timeout=20) as r:
                return r.read()
        except Exception as e:                       # noqa: BLE001
            if i == intentos - 1:
                print(f"    tesela {z}/{x}/{y}: {e}")
                return None
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--area", default=os.path.join(AQUI, "area.json"))
    ap.add_argument("--gps", default=None,
                    help="CSV con columnas lat y lon del que sacar la caja: el "
                         "de la mision, o nav.csv / muestras.csv de la sesion. "
                         "Tiene prioridad sobre --area.")
    ap.add_argument("--zoom", type=int, default=18)
    ap.add_argument("--margen", type=float, default=60.0,
                    help="metros de aire alrededor del area")
    ap.add_argument("--fuente", choices=sorted(FUENTES), default="esri")
    ap.add_argument("--centro", default=None,
                    help="lat,lon donde centrar la vista de ubicacion. Por "
                         "defecto se centra en el area de trabajo, que si esta "
                         "sobre la costa deja el cuerpo de agua corrido hacia "
                         "un lado. Poniendo el medio del lago queda centrado.")
    ap.add_argument("--contexto-km", type=float, default=10.0,
                    help="lado en km de la vista de ubicacion, la que muestra "
                         "el cuerpo de agua entero con el area marcada. 0 la "
                         "desactiva.")
    ap.add_argument("--salida", default=ESTATICO)

    # argparse toma "-25.30,-57.31" por una opcion, porque empieza con guion, y
    # en esta latitud TODAS las coordenadas son negativas. Se pegan antes de
    # parsear para que anden tanto "--centro -25.3,-57.3" como "--centro=...".
    argv = []
    saltar = False
    for i, a in enumerate(sys.argv[1:]):
        if saltar:
            saltar = False
            continue
        if a == "--centro" and i + 1 < len(sys.argv[1:]):
            argv.append("--centro=" + sys.argv[1:][i + 1])
            saltar = True
        else:
            argv.append(a)
    args = ap.parse_args(argv)

    if args.zoom > 19:
        print("AVISO: por encima de z=19 muchas zonas no tienen imagen propia.")

    if args.gps:
        print(f"Caja a partir del GPS registrado en {args.gps}")
        lat_min, lat_max, lon_min, lon_max, nombre = caja_del_gps(args.gps, args.margen)
        fuente_caja = args.gps
    else:
        lat_min, lat_max, lon_min, lon_max, nombre = caja_del_area(args.area, args.margen)
        fuente_caja = args.area

    try:
        from PIL import Image                         # noqa: F401
    except ImportError:
        sys.exit("Falta Pillow:  pip3 install pillow")

    print(f"Area '{nombre}' de {fuente_caja}")
    print(f"  lat {lat_min:.6f} a {lat_max:.6f} | lon {lon_min:.6f} a {lon_max:.6f}")

    os.makedirs(args.salida, exist_ok=True)
    meta = {"fuente": args.fuente,
            "atribucion": FUENTES[args.fuente]["atribucion"],
            "area": os.path.basename(fuente_caja)}

    # 1. El detalle: el area de trabajo, al zoom pedido.
    img, m = armar(args.fuente, args.zoom, lat_min, lat_max, lon_min, lon_max,
                   "detalle")
    img.save(os.path.join(args.salida, "fondo.png"), "PNG", optimize=True)
    meta.update(m)

    # 2. La ubicacion: la misma zona desde mucho mas alto, para ver el cuerpo
    #    de agua entero y donde cae el area adentro. Es lo que contesta "donde
    #    estamos", que el detalle no puede contestar por definicion: a 300 m de
    #    lado, el cuadro esta lleno de agua y no hay nada que lo ubique.
    if args.contexto_km > 0:
        clat = (lat_min + lat_max) / 2
        clon = (lon_min + lon_max) / 2
        if args.centro:
            try:
                clat, clon = (float(v) for v in args.centro.replace(" ", "").split(","))
            except ValueError:
                sys.exit("--centro va como lat,lon   (ej: --centro -25.30,-57.33)")
            print(f"  ubicacion centrada en {clat:.5f}, {clon:.5f} "
                  "(el area sigue marcada donde esta)")
        mg, cos0 = 111320.0, math.cos(math.radians(clat))
        d = args.contexto_km * 1000 / 2
        zc = zoom_para(args.contexto_km)
        img_c, mc = armar(args.fuente, zc,
                          clat - d / mg, clat + d / mg,
                          clon - d / (mg * cos0), clon + d / (mg * cos0),
                          "ubicacion")
        img_c.save(os.path.join(args.salida, "contexto.png"), "PNG", optimize=True)
        meta["contexto"] = mc
        # El recuadro que se dibuja encima: el area de trabajo, no la caja de
        # la imagen de detalle, que lleva el margen y las teselas enteras.
        meta["contexto"]["recuadro"] = {
            "norte": lat_max, "sur": lat_min, "oeste": lon_min, "este": lon_max}

        # Con --centro es facil correr la vista tanto que el area quede afuera.
        # La marca se dibujaria fuera del cuadro y el panel mostraria un lago
        # lindo sin ninguna indicacion de donde se esta trabajando.
        centrado = ((lat_min + lat_max) / 2, (lon_min + lon_max) / 2)
        if not (mc["sur"] < centrado[0] < mc["norte"]
                and mc["oeste"] < centrado[1] < mc["este"]):
            print()
            print("  AVISO: el area de trabajo queda FUERA de la vista de")
            print("  ubicacion, asi que la marca roja no se va a ver.")
            print(f"    area      en {centrado[0]:.5f}, {centrado[1]:.5f}")
            print(f"    ubicacion de {mc['sur']:.5f} a {mc['norte']:.5f} lat")
            print(f"                 {mc['oeste']:.5f} a {mc['este']:.5f} lon")
            print("  Acerca el centro al area, o sube --contexto-km.")

    # Aviso de placeholder, con los numeros del detalle.
    if m["repetidas"] >= max(2, 0.6 * m["distintas"]):
        print()
        print("  " + "=" * 64)
        print(f"  {m['repetidas']} de {m['distintas']} teselas son IDENTICAS.")
        print("  Casi seguro que la fuente no tiene imagen ahi y devolvio su")
        print("  placeholder ('Map data not yet available').")
        print()
        print(f"  La caja pedida fue:  lat {lat_min:.5f} a {lat_max:.5f}")
        print(f"                       lon {lon_min:.5f} a {lon_max:.5f}")
        print()
        print("  Revisa, en este orden:")
        print("   1. Que lat y lon no esten invertidas. Google Maps da 'lat, lon'")
        print("      y en Paraguay la latitud ronda -25 y la longitud -57.")
        print("   2. Bajar el zoom:  --zoom 16   (Esri no llega a 18 en todos lados)")
        print("   3. Cambiar de fuente:  --fuente osm   (cubre todo, es mapa y no foto)")
        print("  " + "=" * 64)

    with open(os.path.join(args.salida, "fondo.json"), "w", encoding="utf-8") as fh:
        json.dump(meta, fh, indent=2, ensure_ascii=False)

    print(f"\nListo, en {args.salida}:")
    for f in ("fondo.png", "contexto.png", "fondo.json"):
        p = os.path.join(args.salida, f)
        if os.path.exists(p):
            print(f"  {f:14s} {os.path.getsize(p) / 1e6:.1f} MB")
    print(f"\n  {FUENTES[args.fuente]['atribucion']}")
    print("  El dashboard muestra esa atribucion sobre la imagen. No la saques.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
