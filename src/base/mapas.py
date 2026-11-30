#!/usr/bin/env python3
"""
mapas.py - Cache de mapas por sitio, con descarga bajo pedido.

El problema que resuelve: mapa_fondo.py deja UN fondo.png fijo, el del area
que tenia escrita el dia que se corrio. Si despues se sale a otro lado, el
tablero muestra la foto del lugar anterior. Pasa en silencio y el mapa miente.

Aca cada sitio tiene su carpeta con sus dos imagenes, y el tablero elige la
del lugar donde esta el bote de verdad. Si no hay ninguna que cubra ese punto
lo dice, y ofrece bajarla si en ese momento hay internet.

    static/mapas/catalogo.json       lista de sitios con sus cajas
    static/mapas/<id>/fondo.png      el area de trabajo, con detalle
    static/mapas/<id>/contexto.png   la vista amplia para ubicarse

Internet se necesita UNA VEZ por sitio, al bajarlo. Despues nunca mas. En
campo la ventana natural es el arranque, mientras el hotspot esta prendido
para entrar por SSH a la Pi; cuando llega el HOME del bote el tablero ya sabe
si le falta el mapa y lo pide ahi. Sin internet no pasa nada: el mapa
principal sigue con su marco metrico y el panel de ubicacion avisa que no hay
imagen de este lugar.

Uso como programa, para dejar sitios cargados antes de salir:

    python3 mapas.py --listar
    python3 mapas.py --precargar                 # Ypacarai y bahia de Asuncion
    python3 mapas.py --sitio "Carapegua" --centro -25.79,-57.23 --km 8
    python3 mapas.py --sitio "Patio" --area patio.json
    python3 mapas.py --borrar carapegua

ATRIBUCION: la fuente exige credito y el tablero lo muestra sobre la imagen.
No se saca.
"""
import argparse
import json
import math
import os
import shutil
import sys
import threading
import time
import unicodedata
import urllib.request

import mapa_fondo as mf

AQUI = os.path.dirname(os.path.abspath(__file__))
ESTATICO = os.path.join(AQUI, "static")
MAPAS = os.path.join(ESTATICO, "mapas")
CATALOGO = os.path.join(MAPAS, "catalogo.json")

MG = 111320.0
MARGEN_DET = 60.0          # metros de aire alrededor del area de trabajo
CONTEXTO_KM = 10.0
TOPE_TESELAS = 420         # por imagen; a ~25 kB cada una son ~10 MB
KB_TESELA = 25

# Sitios que se dejan cargados de fabrica. Son los dos cuerpos de agua del
# proyecto; el resto se baja en el momento, que para eso esta el pedido.
PRECARGA = [
    {"id": "ypacarai", "nombre": "Lago Ypacarai",
     "centro": (-25.3270, -57.3180), "km": 24.0, "km_det": 2.0},
    {"id": "bahia_asuncion", "nombre": "Bahia de Asuncion",
     "centro": (-25.2680, -57.6380), "km": 16.0, "km_det": 6.0},
]

# Estado de la descarga en curso, que el tablero consulta para ir mostrando
# el avance. Una sola a la vez: son segundos y dos en paralelo solo pelean
# por la misma conexion.
_tarea = {"activa": False, "sitio": None, "hechas": 0, "total": 0,
          "error": None, "fin": 0.0}
_candado = threading.Lock()
_net = {"cuando": 0.0, "hay": False}


# ---------------------------------------------------------------- catalogo

def _clave(texto):
    """Nombre legible -> id de carpeta, sin acentos ni espacios."""
    t = unicodedata.normalize("NFKD", str(texto))
    t = "".join(c for c in t if not unicodedata.combining(c)).lower()
    t = "".join(c if c.isalnum() else "_" for c in t).strip("_")
    return t or "sitio"


def cargar():
    """Lista de sitios. Nunca levanta: un catalogo roto no frena la mision."""
    _migrar_legado()
    try:
        with open(CATALOGO, encoding="utf-8") as fh:
            d = json.load(fh)
        return d.get("sitios", [])
    except (OSError, ValueError):
        return []


def guardar(sitios):
    os.makedirs(MAPAS, exist_ok=True)
    tmp = CATALOGO + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump({"sitios": sitios}, fh, indent=2, ensure_ascii=False)
    os.replace(tmp, CATALOGO)       # el tablero lee mientras esto escribe


def _migrar_legado():
    """
    Adopta el static/fondo.json que dejo mapa_fondo.py, si lo hay.

    Se hace una sola vez y sin borrar nada: los archivos viejos quedan donde
    estan y el catalogo los apunta. Asi el mapa que ya estaba preparado sigue
    sirviendo despues de actualizar, en vez de aparecer como sitio faltante.
    """
    legado = os.path.join(ESTATICO, "fondo.json")
    if os.path.exists(CATALOGO) or not os.path.exists(legado):
        return
    try:
        with open(legado, encoding="utf-8") as fh:
            m = json.load(fh)
        if "norte" not in m:
            return
        s = {
            "id": "legado", "nombre": m.get("area", "mapa preparado"),
            "fuente": m.get("fuente", "esri"),
            "atribucion": m.get("atribucion", ""),
            "fecha": time.strftime("%Y-%m-%d", time.localtime(
                os.path.getmtime(legado))),
            "url": "/static/fondo.png",
            "detalle": {k: m[k] for k in ("zoom", "norte", "sur", "oeste",
                                          "este", "ancho_px", "alto_px")
                        if k in m},
        }
        c = m.get("contexto")
        if c and os.path.exists(os.path.join(ESTATICO, "contexto.png")):
            s["contexto"] = dict(c)
            s["contexto"]["url"] = "/static/contexto.png"
        s["bytes"] = sum(os.path.getsize(os.path.join(ESTATICO, f))
                         for f in ("fondo.png", "contexto.png")
                         if os.path.exists(os.path.join(ESTATICO, f)))
        guardar([s])
    except (OSError, ValueError, KeyError):
        return


# ---------------------------------------------------------------- geometria

def _dentro(caja, lat, lon, encoger=0.0):
    """
    El punto cae en la caja, opcionalmente encogida un porcentaje.

    Encoger sirve para no dar por cubierto un punto que cae justo en el borde:
    ahi la imagen existe pero el area de trabajo se sale a la mitad.
    """
    if not caja or "norte" not in caja:
        return False
    dlat = (caja["norte"] - caja["sur"]) * encoger / 2
    dlon = (caja["este"] - caja["oeste"]) * encoger / 2
    return (caja["sur"] + dlat <= lat <= caja["norte"] - dlat
            and caja["oeste"] + dlon <= lon <= caja["este"] - dlon)


def buscar(lat, lon):
    """
    Que mapa cubre este punto.

    Devuelve (sitio, cobertura) con cobertura en 'completa' (hay detalle),
    'contexto' (solo la vista amplia, el detalle es de otro lado) o 'ninguna'.
    """
    if lat is None or lon is None:
        return None, "ninguna"
    completos, parcial = [], None
    for s in cargar():
        if s.get("omitido"):
            if _dentro(s.get("contexto") or s.get("detalle"), lat, lon):
                return s, "omitido"
            continue
        if _dentro(s.get("detalle"), lat, lon, encoger=0.15):
            completos.append(s)
        elif parcial is None and _dentro(s.get("contexto"), lat, lon):
            parcial = s
    if completos:
        # Puede haber mas de uno cubriendo el punto: gana el de mas detalle.
        # Asi volver a bajar un sitio con mejor zoom reemplaza al anterior sin
        # tener que borrarlo a mano.
        return max(completos, key=lambda s: s["detalle"].get("zoom", 0)), "completa"
    return (parcial, "contexto") if parcial else (None, "ninguna")


def caja_metros(lat, lon, ancho_m, alto_m=None, margen=MARGEN_DET):
    """Caja centrada en el punto, de ancho_m x alto_m metros, mas margen."""
    alto_m = ancho_m if alto_m is None else alto_m
    cos0 = math.cos(math.radians(lat))
    dlat = (alto_m / 2 + margen) / MG
    dlon = (ancho_m / 2 + margen) / (MG * cos0)
    return {"sur": lat - dlat, "norte": lat + dlat,
            "oeste": lon - dlon, "este": lon + dlon}


def caja_de_area(lat, lon, vertices, margen=MARGEN_DET):
    """
    Caja del area de trabajo anclada en (lat, lon).

    x es norte y y es este, la misma convencion que mision.py. El origen del
    area es una ESQUINA, no el centro, asi que los vertices se suman tal cual.
    """
    if not vertices:
        return caja_metros(lat, lon, 300.0, margen=margen)
    xs = [v[0] for v in vertices]
    ys = [v[1] for v in vertices]
    cos0 = math.cos(math.radians(lat))
    return {"sur": lat + (min(xs) - margen) / MG,
            "norte": lat + (max(xs) + margen) / MG,
            "oeste": lon + (min(ys) - margen) / (MG * cos0),
            "este": lon + (max(ys) + margen) / (MG * cos0)}


def _objetivo_px(km):
    """Una vista de varios km necesita mas pixeles para no verse borrosa."""
    return 2600 if km > 3 else 1100


def capas_en(lat, lon):
    """
    Todas las imagenes que cubren el punto, de la mas amplia a la mas fina,
    listas para apilar: al alejar el zoom el detalle queda rodeado por la
    vista amplia en vez de por un vacio.
    """
    capas = []
    for s in cargar():
        if s.get("omitido"):
            continue
        c, d = s.get("contexto"), s.get("detalle")
        if c and c.get("url") and not c.get("sin_imagen") and _dentro(c, lat, lon):
            capas.append((c.get("zoom", 0), c))
        if d and s.get("url") and not d.get("sin_imagen") and _dentro(d, lat, lon):
            capas.append((d.get("zoom", 0) + 0.5, dict(d, url=s["url"])))
    capas.sort(key=lambda t: t[0])
    return [{"url": c["url"], "norte": c["norte"], "sur": c["sur"],
             "oeste": c["oeste"], "este": c["este"], "z": c.get("zoom", 0)}
            for _, c in capas]


def _zoom_para(km, objetivo_px=None, zmax=18, zmin=8):
    """Zoom que mete 'km' en ~objetivo_px pixeles, acotado a [zmin, zmax]."""
    if objetivo_px is None:
        objetivo_px = _objetivo_px(km)
    for z in range(zmax, zmin - 1, -1):
        if km * 1000 / (156543.03 / (2 ** z)) <= objetivo_px:
            return z
    return zmin


def _teselas(caja, z):
    """Cuantas teselas hacen falta para cubrir la caja a ese zoom."""
    x0, y0 = (int(math.floor(v)) for v in mf.a_tesela(caja["norte"],
                                                      caja["oeste"], z))
    x1, y1 = (int(math.floor(v)) for v in mf.a_tesela(caja["sur"],
                                                      caja["este"], z))
    return x0, y0, x1 - x0 + 1, y1 - y0 + 1


def presupuesto(caja_det, caja_ctx):
    """(teselas, MB estimados) de bajar las dos imagenes de un sitio."""
    n = 0
    for caja, zmax in ((caja_det, 18), (caja_ctx, 15)):
        if not caja:
            continue
        km = (caja["este"] - caja["oeste"]) * MG * math.cos(
            math.radians(caja["norte"])) / 1000
        _, _, nx, ny = _teselas(caja, _zoom_para(km, zmax=zmax))
        n += nx * ny
    return n, round(n * KB_TESELA / 1024.0, 1)


# ---------------------------------------------------------------- internet

def hay_internet(forzar=False, segundos=30.0):
    """
    Si la fuente de teselas contesta. El resultado se recuerda un rato.

    Se pregunta a la fuente y no a un servidor cualquiera: lo que importa no
    es tener red sino poder bajar teselas, y el hotspot puede estar prendido
    con los datos agotados.
    """
    ahora = time.time()
    if not forzar and ahora - _net["cuando"] < segundos:
        return _net["hay"]
    url = mf.FUENTES["esri"]["url"].format(z=1, x=1, y=1)
    try:
        pedido = urllib.request.Request(url, headers={"User-Agent": mf.AGENTE})
        with urllib.request.urlopen(pedido, timeout=5) as r:
            _net["hay"] = r.status == 200
    except Exception:                                    # noqa: BLE001
        _net["hay"] = False
    _net["cuando"] = ahora
    return _net["hay"]


# ---------------------------------------------------------------- bajada

def _componer(fuente, z, caja, destino, avisar=None):
    """
    Baja las teselas de la caja y las pega en destino. Devuelve los metadatos
    con las esquinas REALES de la imagen, que son las de las teselas enteras.

    Es lo mismo que hace mapa_fondo.armar, pero sin sys.exit ni prints: esto
    corre dentro del servidor y un sys.exit ahi se lleva puesta la mision.
    """
    import hashlib
    import io
    from PIL import Image

    x0, y0, nx, ny = _teselas(caja, z)
    total = nx * ny
    if total > TOPE_TESELAS:
        raise ValueError(f"{total} teselas es demasiado; baja el zoom o el area")

    lienzo = Image.new("RGB", (nx * mf.TESELA, ny * mf.TESELA), (32, 36, 42))
    fallaron, huellas, hechas = 0, {}, 0
    for j in range(ny):
        for i in range(nx):
            datos = mf.bajar(fuente, z, x0 + i, y0 + j)
            hechas += 1
            if avisar:
                avisar(hechas, total)
            if datos is None:
                fallaron += 1
                continue
            try:
                h = hashlib.md5(datos).hexdigest()
                huellas[h] = huellas.get(h, 0) + 1
                lienzo.paste(Image.open(io.BytesIO(datos)).convert("RGB"),
                             (i * mf.TESELA, j * mf.TESELA))
            except Exception:                            # noqa: BLE001
                fallaron += 1
    if fallaron == total:
        raise ConnectionError("no se bajo ninguna tesela")

    os.makedirs(os.path.dirname(destino), exist_ok=True)
    lienzo.save(destino, "PNG", optimize=True)
    lat_sup, lon_izq = mf.a_latlon(x0, y0, z)
    lat_inf, lon_der = mf.a_latlon(x0 + nx, y0 + ny, z)
    repetidas = max(huellas.values()) if huellas else 0
    return {"zoom": z, "norte": lat_sup, "sur": lat_inf,
            "oeste": lon_izq, "este": lon_der,
            "ancho_px": nx * mf.TESELA, "alto_px": ny * mf.TESELA,
            "teselas_faltantes": fallaron, "repetidas": repetidas,
            "distintas": total - fallaron,
            # Esri no da error donde no tiene imagen: manda su placeholder
            # gris. Si casi todas son identicas, eso fue lo que bajo.
            "sin_imagen": repetidas >= max(2, 0.6 * max(total - fallaron, 1))}


def descargar(nombre, caja_det, caja_ctx, sitio_id=None, fuente="esri",
              avisar=None):
    """
    Baja las dos imagenes de un sitio y lo anota en el catalogo.

    Devuelve el sitio. Si ya existia uno con el mismo id, se reemplaza: bajar
    de nuevo es como se corrige una imagen que salio con nubes.
    """
    sid = sitio_id or _clave(nombre)
    carpeta = os.path.join(MAPAS, sid)
    sitio = {"id": sid, "nombre": nombre, "fuente": fuente,
             "atribucion": mf.FUENTES[fuente]["atribucion"],
             "fecha": time.strftime("%Y-%m-%d %H:%M")}

    # El avance se cuenta sobre las dos imagenes juntas. Contarlo por imagen
    # hace que la barra vuelva a cero a la mitad y parezca que se colgo.
    planes, total = [], 0
    for caja, archivo, zmax in ((caja_det, "fondo.png", 18),
                                (caja_ctx, "contexto.png", 15)):
        if not caja:
            continue
        km = (caja["este"] - caja["oeste"]) * MG * math.cos(
            math.radians(caja["norte"])) / 1000
        z = _zoom_para(km, zmax=zmax)
        _, _, nx, ny = _teselas(caja, z)
        planes.append((caja, archivo, z, nx * ny))
        total += nx * ny

    hechas = [0]

    def paso(h, _t):
        if avisar:
            avisar(hechas[0] + h, total)

    for caja, archivo, z, n in planes:
        meta = _componer(fuente, z, caja, os.path.join(carpeta, archivo), paso)
        # Esri no tiene imagen de alta resolucion en todos lados (en Carapegua
        # z18 devuelve su placeholder). En vez de dejar el mapa grande vacio,
        # se baja el mismo recuadro con un zoom menor hasta que haya imagen.
        zz = z
        while meta.get("sin_imagen") and zz > 15 and archivo == "fondo.png":
            zz -= 1
            print(f"AVISO: sin imagen a z{zz + 1}; reintento a z{zz}", flush=True)
            meta = _componer(fuente, zz, caja,
                             os.path.join(carpeta, archivo), None)
        hechas[0] += n
        if archivo == "fondo.png":
            sitio["detalle"] = meta
            sitio["url"] = f"/static/mapas/{sid}/fondo.png"
        else:
            meta["url"] = f"/static/mapas/{sid}/contexto.png"
            sitio["contexto"] = meta

    sitio["bytes"] = sum(os.path.getsize(os.path.join(carpeta, f))
                         for f in os.listdir(carpeta)
                         if f.endswith(".png"))
    sitios = [s for s in cargar() if s.get("id") != sid]
    sitios.append(sitio)
    guardar(sitios)
    return sitio


def descargar_fondo(nombre, caja_det, caja_ctx, sitio_id=None):
    """Lanza la descarga en un hilo y vuelve enseguida. Una por vez."""
    with _candado:
        if _tarea["activa"]:
            return False
        _tarea.update(activa=True, sitio=nombre, hechas=0, total=0, error=None)

    def avisar(hechas, total):
        _tarea["hechas"], _tarea["total"] = hechas, total

    def correr():
        try:
            descargar(nombre, caja_det, caja_ctx, sitio_id, avisar=avisar)
        except Exception as e:                           # noqa: BLE001
            _tarea["error"] = str(e)
        finally:
            _tarea["activa"] = False
            _tarea["fin"] = time.time()

    threading.Thread(target=correr, daemon=True).start()
    return True


def tarea():
    """Copia del estado de la descarga en curso, para el tablero."""
    return dict(_tarea)


def omitir(nombre, lat, lon, km=4.0):
    """Marca un lugar como 'no preguntar'. No baja nada."""
    sid = _clave(nombre)
    sitios = [s for s in cargar() if s.get("id") != sid]
    sitios.append({"id": sid, "nombre": nombre, "omitido": True,
                   "contexto": caja_metros(lat, lon, km * 1000, margen=0)})
    guardar(sitios)


def borrar(sid):
    sitios = [s for s in cargar() if s.get("id") != sid]
    guardar(sitios)
    shutil.rmtree(os.path.join(MAPAS, sid), ignore_errors=True)


# ---------------------------------------------------------------- programa

def _precargar(solo=None):
    for p in PRECARGA:
        if solo and p["id"] != solo:
            continue
        lat, lon = p["centro"]
        ya = [s for s in cargar() if s.get("id") == p["id"]]
        if ya:
            print(f"  {p['nombre']}: ya esta")
            continue
        det = caja_metros(lat, lon, p["km_det"] * 1000)
        ctx = caja_metros(lat, lon, p["km"] * 1000, margen=0)
        n, mb = presupuesto(det, ctx)
        print(f"  {p['nombre']}: {n} teselas, ~{mb} MB")
        s = descargar(p["nombre"], det, ctx, p["id"],
                      avisar=lambda h, t: print(f"\r    {h}/{t}", end=""))
        print(f"\r    {s['bytes'] / 1e6:.1f} MB en static/mapas/{s['id']}")
        if s["detalle"].get("sin_imagen"):
            print("    AVISO: la fuente no parece tener imagen ahi")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--listar", action="store_true")
    ap.add_argument("--precargar", action="store_true",
                    help="baja Ypacarai y la bahia de Asuncion")
    ap.add_argument("--sitio", default=None, help="nombre del sitio a bajar")
    ap.add_argument("--centro", default=None, help="lat,lon del sitio")
    ap.add_argument("--area", default=None,
                    help="JSON de area del que sacar la caja de detalle")
    ap.add_argument("--km", type=float, default=CONTEXTO_KM,
                    help="lado en km de la vista de ubicacion")
    ap.add_argument("--km-detalle", type=float, default=0.0,
                    help="lado en km del detalle; con --area sale del area")
    ap.add_argument("--borrar", default=None, help="id de sitio a borrar")
    ap.add_argument("--fuente", choices=sorted(mf.FUENTES), default="esri")

    # Las coordenadas de Paraguay son negativas y argparse las toma por
    # opciones. Se pegan con '=' antes de parsear.
    argv, saltar = [], False
    crudo = sys.argv[1:]
    for i, a in enumerate(crudo):
        if saltar:
            saltar = False
            continue
        if a in ("--centro",) and i + 1 < len(crudo):
            argv.append("--centro=" + crudo[i + 1])
            saltar = True
        else:
            argv.append(a)
    args = ap.parse_args(argv)

    if args.borrar:
        borrar(args.borrar)
        print("borrado", args.borrar)
        return 0

    if args.listar or not (args.precargar or args.sitio):
        sitios = cargar()
        if not sitios:
            print("sin sitios. Empeza con:  python3 mapas.py --precargar")
            return 0
        print(f"{len(sitios)} sitios en static/mapas:")
        for s in sitios:
            if s.get("omitido"):
                print(f"  {s['id']:18s} (omitido, no se pregunta ahi)")
                continue
            d = s.get("detalle", {})
            print(f"  {s['id']:18s} {s.get('bytes', 0) / 1e6:5.1f} MB  "
                  f"z{d.get('zoom','?')}  {s.get('fecha','')}  "
                  f"lat {d.get('sur', 0):.4f}..{d.get('norte', 0):.4f}  "
                  f"lon {d.get('oeste', 0):.4f}..{d.get('este', 0):.4f}")
        total = sum(s.get("bytes", 0) for s in sitios)
        print(f"  total {total / 1e6:.1f} MB")
        return 0

    try:
        from PIL import Image                            # noqa: F401
    except ImportError:
        sys.exit("Falta Pillow:  pip3 install pillow")

    if args.precargar:
        print("Precargando los cuerpos de agua del proyecto:")
        _precargar()
        return 0

    if args.area:
        ruta = args.area if os.path.isabs(args.area) else os.path.join(AQUI,
                                                                      args.area)
        with open(ruta, encoding="utf-8") as fh:
            a = json.load(fh)
        if not a.get("origen"):
            sys.exit(f"{ruta} no tiene 'origen'.")
        lat, lon = a["origen"]
        vert = a.get("vertices")
        if not vert:
            lado = a.get("lado") or [300.0, 300.0]
            vert = [[0, 0], [lado[0], 0], [lado[0], lado[1]], [0, lado[1]]]
        det = caja_de_area(lat, lon, vert)
    elif args.centro:
        try:
            lat, lon = (float(v) for v in args.centro.replace(" ", "").split(","))
        except ValueError:
            sys.exit("--centro va como lat,lon   (ej: --centro -25.30,-57.33)")
        det = caja_metros(lat, lon, (args.km_detalle or 0.5) * 1000)
    else:
        sys.exit("--sitio necesita --centro lat,lon  o  --area archivo.json")

    ctx = caja_metros(lat, lon, args.km * 1000, margen=0) if args.km > 0 else None
    n, mb = presupuesto(det, ctx)
    print(f"{args.sitio}: {n} teselas, ~{mb} MB")
    s = descargar(args.sitio, det, ctx, fuente=args.fuente,
                  avisar=lambda h, t: print(f"\r  {h}/{t}", end=""))
    print(f"\r  {s['bytes'] / 1e6:.1f} MB en static/mapas/{s['id']}")
    if s["detalle"].get("sin_imagen"):
        print("  AVISO: la fuente no parece tener imagen ahi. Proba --fuente osm")
    print(f"\n  {s['atribucion']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
