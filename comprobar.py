#!/usr/bin/env python3
"""
comprobar.py - Revision previa, para correr en la Pi antes de salir al patio.

Mira lo que suele fallar en una Raspberry nueva y da el diagnostico completo de
una sola pasada, en vez de aparecer de a uno cuando ya estas afuera con el
balde.

    python3 comprobar.py
    python3 comprobar.py --sin-i2c      # saltea los circuitos

Cada linea sale como OK, AVISO o FALLA. Una FALLA frena la prueba de campo;
un AVISO se puede convivir.
"""
import argparse
import os
import shutil
import subprocess
import sys

AQUI = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(AQUI, "src", "sensors"))

OK, AVISO, FALLA = "OK", "AVISO", "FALLA"
COLOR = {OK: "\033[32m", AVISO: "\033[33m", FALLA: "\033[31m"}
FIN = "\033[0m"

resultados = []


def di(estado, titulo, detalle=""):
    resultados.append((estado, titulo))
    c = COLOR[estado] if sys.stdout.isatty() else ""
    f = FIN if sys.stdout.isatty() else ""
    print(f"  {c}{estado:5s}{f}  {titulo}" + (f"\n            {detalle}" if detalle else ""))


def titulo(t):
    print(f"\n--- {t} " + "-" * max(0, 56 - len(t)))


# ---------------------------------------------------------------- python

def ver_python():
    titulo("Python y dependencias")
    v = sys.version_info
    di(OK if v >= (3, 7) else FALLA, f"Python {v.major}.{v.minor}.{v.micro}")
    # numpy y sklearn se omiten a proposito: solo los usa mision.py, que corre
    # en la notebook. En la Pi no hacen falta.
    for mod, para in (("serial", "radio"), ("pymavlink", "autopiloto"),
                      ("flask", "descarga"), ("waitress", "descarga")):
        try:
            __import__(mod)
            di(OK, f"{mod} ({para})")
        except ImportError:
            di(FALLA, f"falta {mod} ({para})",
               f"pip3 install --break-system-packages {'pyserial' if mod == 'serial' else mod}")


# ---------------------------------------------------------------- i2c

def ver_i2c(saltear):
    titulo("Bus I2C y circuitos EZO")
    if saltear:
        di(AVISO, "salteado por --sin-i2c")
        return

    if not os.path.exists("/dev/i2c-1"):
        di(FALLA, "/dev/i2c-1 no existe",
           "sudo raspi-config nonint do_i2c 0  y reiniciar")
        return
    di(OK, "/dev/i2c-1 presente")

    if not os.access("/dev/i2c-1", os.R_OK | os.W_OK):
        di(FALLA, "sin permiso sobre /dev/i2c-1",
           "sudo usermod -aG i2c $USER  y volver a entrar")
        return

    # Si la plataforma de calibracion esta corriendo, tiene el bus tomado y
    # todos los circuitos van a dar timeout. Es la confusion mas facil de todas.
    try:
        act = subprocess.run(["systemctl", "is-active", "calibracion-nodo"],
                             capture_output=True, text=True, timeout=5)
        if act.stdout.strip() == "active":
            di(AVISO, "calibracion-nodo esta corriendo y toma el bus",
               "sudo systemctl stop calibracion-nodo  antes de medir en campo")
    except (OSError, subprocess.SubprocessError):
        pass

    try:
        from ezo_i2c import DIRECCIONES, EZO, EZOError
    except ImportError as e:
        di(FALLA, f"no se pudo importar ezo_i2c: {e}")
        return

    for nombre in ("RTD", "PH", "EC", "DO"):
        dir_ = DIRECCIONES[nombre]
        c = None
        try:
            c = EZO(nombre)
            info = c.query("i")
            estado = c.query("Status")
            cal = c.query("Cal,?")
            valor = c.leer()
            vcc = estado.split(",")[-1] if "," in estado else "?"
            di(OK, f"{nombre} en 0x{dir_:02X}",
               f"{info} | {cal} | vcc {vcc} V | lee {valor}")
        except (EZOError, OSError) as e:
            di(FALLA, f"{nombre} en 0x{dir_:02X} no responde", str(e))
        except ValueError as e:
            di(AVISO, f"{nombre} responde pero la lectura no es un numero", str(e))
        finally:
            if c is not None:
                try:
                    c.cerrar()
                except OSError:
                    pass


# ---------------------------------------------------------------- puertos

def ver_puertos():
    titulo("Puertos serie")
    for ruta, para in (("/dev/ttyUSB0", "radio hacia la base"),
                       ("/dev/serial0", "autopiloto (MAVLink)")):
        if not os.path.exists(ruta):
            di(FALLA, f"{ruta} no existe ({para})",
               "revisa el cable, o pasale otro puerto por linea de comandos")
            continue
        if not os.access(ruta, os.R_OK | os.W_OK):
            di(FALLA, f"sin permiso sobre {ruta}",
               "sudo usermod -aG dialout $USER  y volver a entrar")
            continue
        di(OK, f"{ruta} ({para})")

    # El login por consola serie se queda con el puerto del autopiloto y el
    # sintoma es "no heartbeat", que parece un problema de cableado.
    try:
        r = subprocess.run(["systemctl", "is-enabled", "serial-getty@ttyAMA0.service"],
                           capture_output=True, text=True, timeout=5)
        if r.stdout.strip() == "enabled":
            di(AVISO, "serial-getty@ttyAMA0 ocupa el puerto del autopiloto",
               "sudo systemctl disable --now serial-getty@ttyAMA0.service")
    except (OSError, subprocess.SubprocessError):
        pass


# ---------------------------------------------------------------- disco

def ver_disco():
    titulo("Registro en disco")
    d = os.path.join(AQUI, "data", "sesiones")
    try:
        os.makedirs(d, exist_ok=True)
        prueba = os.path.join(d, ".escritura")
        with open(prueba, "w") as fh:
            fh.write("x")
            fh.flush()
            os.fsync(fh.fileno())
        os.remove(prueba)
        di(OK, f"se puede escribir en {d}")
    except OSError as e:
        di(FALLA, f"no se puede escribir en {d}", str(e))
        return

    try:
        libre = shutil.disk_usage(d).free
        mb = libre / 1e6
        # Una campania de 2 h 30 pesa ~3 MB; 200 MB es holgura de sobra.
        di(OK if mb > 200 else AVISO, f"libre en disco: {mb:.0f} MB",
           "una campania de 2 h 30 pesa ~3 MB")
    except OSError:
        pass

    sesiones = [x for x in sorted(os.listdir(d)) if x.startswith("sesion_")]
    di(OK, f"sesiones ya registradas: {len(sesiones)}",
       ("ultima: " + sesiones[-1]) if sesiones else "ninguna todavia")


# ---------------------------------------------------------------- energia

def ver_energia():
    titulo("Alimentacion")
    # El subvoltaje estaba anotado como pendiente desde el 12/11. En campo se
    # manifiesta como circuitos que dejan de responder sin explicacion.
    try:
        r = subprocess.run(["vcgencmd", "get_throttled"],
                           capture_output=True, text=True, timeout=5)
        txt = r.stdout.strip()
        if "=" in txt:
            val = int(txt.split("=")[1], 16)
            if val == 0:
                di(OK, "sin subvoltaje ni limitacion desde el arranque")
            else:
                partes = []
                if val & 0x1:
                    partes.append("subvoltaje AHORA")
                if val & 0x10000:
                    partes.append("hubo subvoltaje desde el arranque")
                if val & 0x4:
                    partes.append("limitacion por corriente")
                di(AVISO if not (val & 0x1) else FALLA,
                   f"get_throttled = {txt.split('=')[1]}",
                   "; ".join(partes) or "ver documentacion de vcgencmd")
    except (OSError, ValueError, subprocess.SubprocessError):
        di(AVISO, "vcgencmd no disponible", "no se pudo revisar el subvoltaje")


# ---------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--sin-i2c", action="store_true")
    args = ap.parse_args()

    print("=" * 62)
    print(" Revision previa del nodo de calidad de agua")
    print(f" {AQUI}")
    print("=" * 62)

    ver_python()
    ver_i2c(args.sin_i2c)
    ver_puertos()
    ver_disco()
    ver_energia()

    fallas = sum(1 for e, _ in resultados if e == FALLA)
    avisos = sum(1 for e, _ in resultados if e == AVISO)
    print("\n" + "=" * 62)
    if fallas:
        print(f" {fallas} FALLA(S) y {avisos} aviso(s). Resolver antes de salir:")
        for e, t in resultados:
            if e == FALLA:
                print(f"   - {t}")
    elif avisos:
        print(f" Sin fallas, {avisos} aviso(s). Se puede probar.")
    else:
        print(" Todo en orden.")
    print("=" * 62)
    return 1 if fallas else 0


if __name__ == "__main__":
    sys.exit(main())
