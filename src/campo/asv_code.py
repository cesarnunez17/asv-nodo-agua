import argparse
import serial
import time
import math
import os
import sys
import threading
from pymavlink import mavutil

# [NODO] Servicio de medicion de calidad de agua. Vive en un archivo aparte:
# toda la logica de sensores esta ahi, aca solo se lo llama.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from nodo_campo import ServicioCampo
from registrador import Registrador

# Puerto serial del módulo inalámbrico (Telemetría hacia GCS/Base)
SERIAL_PORT = '/dev/ttyUSB0'   # Ajusta según tu hardware
BAUD_RATE = 57600

# Puerto MAVLink: Conexión con Pixhawk/ArduPilot
UAV_PORT = '/dev/serial0'
UAV_BAUDRATE = 921600

COORD_TIMEOUT = 5.0              # Tiempo máximo sin recibir coordenadas deseadas
SEND_INTERVAL = 0.25             # Frecuencia mínima de envío a la Pixhawk (1/2 Hz)
UAV_RECVMATCH_TIMEOUT = 2        #TIME TO WAIT TO ASSUME A RECVMATCH CALL HAS FAILED
UAV_HEARTBEAT_TIMEOUT = 5        #TIME TO WAIT TO ASSUME A HEARTBEAT CALL HAS FAILED

# [NODO] ------------------------------------------------------------------
# Modo de banco: prueba en tierra, con el bote quieto.
#
# La maquina de estados pasa de 'navegando' a 'midiendo' cuando la distancia a
# la consigna baja de RADIO_LLEGADA. Con el bote inmovil eso no pasa nunca: no
# sale SENS, la base no manda el punto siguiente y la cadena se planta en el
# primer waypoint sin que nada falle visiblemente.
#
# Con --banco la llegada se da por cumplida apenas entra la consigna, asi que
# corre el ciclo completo (consigna -> llegada -> ventana -> promedio -> SENS
# -> punto siguiente) con sensores reales en una jarra. Lo unico que no se
# ejercita es la propulsion.
#
# --sin-consignas corta ademas el envio de setpoints al autopiloto. Con los
# disyuntores abajo ya no hay riesgo, pero es la ultima barrera: si alguien
# levanta un disyuntor con el vehiculo armado, el programa ni siquiera esta
# pidiendo posicion.
_ap = argparse.ArgumentParser(description="Nodo de a bordo del ASV")
_ap.add_argument("--banco", action="store_true",
                 help="prueba en tierra: la llegada al waypoint se da por "
                      "cumplida sin movimiento")
_ap.add_argument("--sin-consignas", action="store_true",
                 help="no enviar setpoints al autopiloto (solo leer telemetria)")
_ap.add_argument("--radio", type=float, default=None,
                 help="radio de llegada en metros (por defecto 3, o infinito "
                      "con --banco)")
_ap.add_argument("--ventana", type=float, default=None,
                 help="techo de la ventana de medicion en segundos")
_ap.add_argument("--manual", action="store_true",
                 help="manejo por RC: no manda consignas y mide cada --periodo s")
_ap.add_argument("--periodo", type=float, default=5.0,
                 help="con --manual, cada cuantos segundos se registra una muestra")
_ap.add_argument("--puerto-radio", default=SERIAL_PORT)
_ap.add_argument("--baud-radio", type=int, default=BAUD_RATE)
_ap.add_argument("--puerto-mavlink", default=UAV_PORT)
_ap.add_argument("--baud-mavlink", type=int, default=UAV_BAUDRATE)
_ap.add_argument("--etiqueta", default=None,
                 help="sufijo para el nombre de la carpeta de sesion")
ARGS = _ap.parse_args()

SERIAL_PORT = ARGS.puerto_radio
BAUD_RATE = ARGS.baud_radio
UAV_PORT = ARGS.puerto_mavlink
UAV_BAUDRATE = ARGS.baud_mavlink
# 1e9 m: cualquier posicion esta "dentro" del radio, asi que la llegada es
# inmediata. Es mas honesto que saltear el chequeo, porque no cambia el camino
# que recorre el codigo: es el mismo if, con otro numero.
RADIO_BANCO = 1e9

def _linea_manual(nodo, x_rel, y_rel, lat, lon):
    """Fila de muestra en formato SENS para el registro (no se transmite)."""
    p, errores = nodo._promedios()
    fallan = ";".join(n for n in ("rtd", "ph", "ec", "do") if errores.get(n))
    quieto = nodo._todo_quieto()
    def f(v, d):
        return "" if v is None else f"{v:.{d}f}"
    return ("SENS:" f"{x_rel:.2f},{y_rel:.2f},{time.time() % 100000:.1f},"
            f"{f(p['rtd'], 2)},{f(p['ph'], 3)},{f(p['ec'], 1)},{f(p['do'], 2)},"
            f"5,{1 if quieto else 0},{f(lat, 7)},{f(lon, 7)},{fallan}\n")


# [NODO] Grabadora de vuelo. Se abre antes de los puertos para que los errores
# de apertura tambien queden registrados. Si no puede escribir, queda inactivo
# y el bote navega igual.
reg = Registrador(etiqueta=ARGS.etiqueta or ("banco" if ARGS.banco else None))
reg.abrir()
print(f"Registro de la sesion en {reg.dir}" if reg.activo
      else "SIN registro local: revisa permisos y espacio en disco")
if ARGS.banco:
    print("MODO BANCO: la llegada al waypoint no depende de la posicion. "
          "Los datos NO son una campania.")
if ARGS.sin_consignas:
    print("SIN CONSIGNAS: no se le pide posicion al autopiloto.")

# Conexión al puerto serial de radio
ser = serial.Serial(SERIAL_PORT, BAUD_RATE, timeout=UAV_RECVMATCH_TIMEOUT)
print(f"Conectado al puerto serial {SERIAL_PORT} a {BAUD_RATE} baud.")

# [NODO] El hilo de sensores tambien escribe por la radio. Sin este candado,
# una linea SENS puede meterse en el medio de un ACTUAL_POS y las dos llegan
# rotas a la base.
ser_lock = threading.Lock()

def emitir(linea):
    with ser_lock:
        ser.write(linea.encode("utf-8"))
    # [NODO] Se registra lo que sale, no lo que se quiso mandar: queda despues
    # del write. ACTUAL_POS se omite por volumen (su contenido esta en nav.csv).
    if not linea.startswith("TELE:"):
        reg.radio("tx", linea)


# [NODO] Bateria, calidad de GPS, velocidad y modo.
#
# No se agregan recv_match al hilo MAVLink. Ese busy loop sin sleep es
# deliberado: hay un comentario en el codigo original sobre el time.sleep que
# "generaba todo un problema de lecturas de los paquetes", y cada recv_match
# nuevo cambia como se drena el buffer. pymavlink ya guarda el ultimo mensaje de
# cada tipo en asv.messages como efecto de las lecturas que el hilo ya hace, asi
# que aca solo se lee ese cache: cuesta cero y no toca el enlace.
#
# Si el autopiloto no publica alguno de estos streams, el campo sale vacio. Eso
# se verifica en la prueba en seco en tierra, no se asume.
def telemetria_vehiculo():
    d = {}
    m = getattr(asv, "messages", None) or {}

    st = m.get("SYS_STATUS")
    if st is not None:
        # Los centinelas de MAVLink: UINT16_MAX en el voltaje, -1 en corriente y
        # porcentaje. Sin filtrarlos, 65535 mV entra al CSV como 65,5 V.
        if st.voltage_battery not in (0, 65535):
            d["bat_v"] = round(st.voltage_battery / 1000.0, 3)
        if st.current_battery != -1:
            d["bat_a"] = round(st.current_battery / 100.0, 2)
        if st.battery_remaining != -1:
            d["bat_pct"] = st.battery_remaining

    gps = m.get("GPS_RAW_INT")
    if gps is not None:
        d["fix"] = gps.fix_type
        d["sats"] = gps.satellites_visible
        if gps.eph not in (0, 65535):
            d["hdop"] = round(gps.eph / 100.0, 2)

    hud = m.get("VFR_HUD")
    if hud is not None:
        d["vel"] = round(hud.groundspeed, 2)

    hb = m.get("HEARTBEAT")
    if hb is not None:
        d["modo"] = hb.custom_mode
        d["armado"] = bool(hb.base_mode
                           & mavutil.mavlink.MAV_MODE_FLAG_SAFETY_ARMED)
    return d


# [NODO] Linea TELE para el tablero de la base. La Pi ya registraba todo esto en
# nav.csv, pero no salia por la radio: el tablero no podia mostrar bateria, GPS
# ni velocidad. Una linea corta cada PERIODO_TELE segundos, con los campos
# vacios cuando el autopiloto no publica ese dato:
#   TELE:bat_v,bat_a,bat_pct,fix,sats,hdop,vel,armado,modo
PERIODO_TELE = 2.0
_CAMPOS_TELE = ("bat_v", "bat_a", "bat_pct", "fix", "sats", "hdop", "vel")

def linea_tele(d):
    partes = [("" if d.get(k) is None else str(d[k])) for k in _CAMPOS_TELE]
    partes.append("" if d.get("armado") is None else str(int(d["armado"])))
    partes.append("" if d.get("modo") is None else str(d["modo"]))
    return "TELE:" + ",".join(partes) + "\n"

# Conexión MAVLink a la controladora de vuelo (Pixhawk)
asv = mavutil.mavlink_connection(UAV_PORT, baud=UAV_BAUDRATE)
asv.wait_heartbeat(timeout=UAV_HEARTBEAT_TIMEOUT)
print("Conectado al dron vía MAVLink. Corazón detectado.")

last_coord_time = 0
x_ned_sp, y_ned_sp = None, None
last_send_time = 0
timeout_printed = False  # Bandera para evitar repetir logs innecesarios

# Variables globales para almacenar la telemetría del ASV
x_actual = 0.0
y_actual = 0.0
yaw_deg = 0.0
x0 = 0.0
y0 = 0.0

# [NODO] Posicion geografica, solo para ubicar y registrar. La navegacion sigue
# siendo en coordenadas relativas, que son mas consistentes dentro de una misma
# mision que el GPS absoluto.
lat_actual = None
lon_actual = None
home_fijado = False
home_anunciado = False
home_lat = None
home_lon = None
_t_pedido_home = 0.0

# Banderas para indicar recepción de nuevos datos
new_telemetry_available = False

def read_mavlink_telemetry():
    """Hilo secundario para procesar de forma continua los mensajes MAVLink de la Pixhawk."""
    global x_actual, y_actual, yaw_deg, x0, y0, new_telemetry_available,asv
    global lat_actual, lon_actual, home_fijado, home_lat, home_lon
    global _t_pedido_home
    while True:
        try:
            # 1. Leer origen de coordenadas (HOME_POSITION)
            att      = asv.recv_match(type='ATTITUDE', blocking=False)
            localpos = asv.recv_match(type='LOCAL_POSITION_NED', blocking=False)
            # Si PX4 no manda HOME_POSITION solo, se lo pide cada 2 s hasta que llegue.
            if not home_fijado and time.time() - _t_pedido_home > 2.0:
                _t_pedido_home = time.time()
                asv.mav.command_long_send(asv.target_system, asv.target_component,
                                          512, 0, 242, 0, 0, 0, 0, 0, 0)
                asv.mav.command_long_send(asv.target_system, asv.target_component,
                                          410, 0, 0, 0, 0, 0, 0, 0, 0)
            homepos  = asv.recv_match(type='HOME_POSITION', blocking=False)
            # [NODO] Posicion geografica para estampar cada muestra.
            globalpos = asv.recv_match(type='GLOBAL_POSITION_INT', blocking=False)
            if globalpos:
                lat_actual = globalpos.lat / 1e7
                lon_actual = globalpos.lon / 1e7
            # [NODO] El origen se fija UNA sola vez. PX4 puede volver a definir
            # home al armar, y si eso pasa a mitad de mision se desplaza todo el
            # marco relativo: la navegacion y la ubicacion de las muestras
            # quedan corridas sin que nadie se entere.
            if homepos and not home_fijado:
                x0 = homepos.x
                y0 = homepos.y
                home_lat = homepos.latitude / 1e7
                home_lon = homepos.longitude / 1e7
                home_fijado = True
                print(f"Homepos fijado. X0={x0:.2f},Y0={y0:.2f}")
            # 2. Leer posición local (LOCAL_POSITION_NED)
            if localpos:
                x_actual = localpos.x
                y_actual = localpos.y
                new_telemetry_available = True
            # 3. Leer orientación/actitud (ATTITUDE) para extraer el Yaw
            if att:
                yaw_deg = att.yaw * (180.0 / math.pi)
                new_telemetry_available = True
             #time.sleep(0.01)  # Por Dios, esta linea generaba todo un problema de lecturas de los paquetes
        except Exception as e:
            print(f"Error en hilo MAVLink: {e}")

# Iniciar el hilo secundario de MAVLink como Daemon (se cierra al terminar el programa)
mavlink_thread = threading.Thread(target=read_mavlink_telemetry, daemon=True)
mavlink_thread.start()

# [NODO] Arranque del servicio de medicion. Si el bus I2C no esta o lo tiene
# tomado la plataforma de calibracion, el bote navega igual: la mision no
# depende de los sensores.
nodo = None
_kw = {}
if ARGS.radio is not None:
    _kw["radio"] = ARGS.radio
elif ARGS.banco:
    _kw["radio"] = RADIO_BANCO
if ARGS.ventana is not None:
    _kw["ventana_max"] = ARGS.ventana
try:
    nodo = ServicioCampo(emitir, **_kw)
    nodo.arrancar()
    print("Nodo de calidad de agua en marcha.")
    reg.evento("nodo de sensores en marcha")
except Exception as e:
    print(f"Sin nodo de calidad de agua: {e}")
    reg.evento(f"sin nodo de sensores: {e}")

# [NODO] Metadatos de la sesion. El estado de calibracion se lee de los propios
# circuitos, no de un archivo: es la unica fuente que no se puede desincronizar
# del hardware. Se espera un ciclo para que el hilo ya tenga la metadata.
# 'modo' es lo primero que va a mirar cualquiera que abra esta sesion dentro de
# un mes. Una corrida de banco no se puede confundir despues con una campania:
# las posiciones son falsas aunque las mediciones sean reales.
reg.metadatos(modo=("manual" if ARGS.manual else "banco" if ARGS.banco else "campania"),
              sin_consignas=bool(ARGS.sin_consignas),
              radio_llegada_m=(nodo.radio if nodo is not None else None),
              ventana_max_s=(nodo.ventana_max if nodo is not None else None),
              puerto_radio=SERIAL_PORT, baud_radio=BAUD_RATE,
              puerto_mavlink=UAV_PORT, baud_mavlink=UAV_BAUDRATE,
              coord_timeout=COORD_TIMEOUT, send_interval=SEND_INTERVAL)
if ARGS.manual:
    reg.evento(f"MODO MANUAL: sin consignas, muestra cada {ARGS.periodo:.0f} s")
    print(f"MODO MANUAL: sin consignas, una muestra cada {ARGS.periodo:.0f} s")
if ARGS.banco:
    reg.evento("MODO BANCO: llegada al waypoint forzada, el bote no se mueve")
if nodo is not None:
    try:
        time.sleep(1.5)
        reg.estado_circuitos(nodo.nodo.instantanea())
    except Exception as e:
        reg.evento(f"no se pudo leer el estado de los circuitos: {e}")

ultimo_resumen = 0
ultima_manual = 0.0
manual_n = 0
ultima_tele = 0.0
ultima_muestra_vista = None

try:
    while True:
        # 1. Lectura de coordenadas deseadas recibidas por la radio desde la estación base
        while ser.in_waiting > 0:
            try:
                raw_data = ser.readline().decode('utf-8', errors='ignore').strip()
                # [NODO] Se registra todo lo que entro, incluso lo que no parsea:
                # una linea rota es evidencia del estado del enlace.
                reg.radio("rx", raw_data)
                if ',' in raw_data:
                    x_str, y_str = raw_data.split(',')
                    x_ned_sp, y_ned_sp = float(x_str), float(y_str)
                    last_coord_time = time.time()
                    timeout_printed = False
                    print(f"Coordenada relativa recibida de GCS: X_rel={x_ned_sp:.2f}, Y_rel={y_ned_sp:.2f}")
            except (ValueError, IndexError) as e:
                print(f"Error procesando datos serie: ({e})")

        x_rel = x_actual - x0
        y_rel = y_actual - y0

        # 2. Transmitir estado actual relativo (Posición [X-X0, Y-Y0] + Yaw) hacia la base
        if new_telemetry_available:
            actual_message = f"ACTUAL_POS:{x_rel:.2f},{y_rel:.2f},{yaw_deg:.2f}\n"
            emitir(actual_message)
            new_telemetry_available = False

        # [NODO] Estado del vehiculo para el tablero (bateria, GPS, velocidad).
        if time.time() - ultima_tele >= PERIODO_TELE:
            ultima_tele = time.time()
            try:
                emitir(linea_tele(telemetria_vehiculo()))
            except Exception as e:
                print(f"Error enviando TELE: {e}")

        # [NODO] Una sola vez, el origen geografico, para que la base pueda
        # pasar de coordenadas relativas a latitud y longitud en el mapa.
        if home_fijado and not home_anunciado:
            emitir(f"HOME:{home_lat:.7f},{home_lon:.7f}\n")
            home_anunciado = True
            # [NODO] El origen del marco va a los metadatos. Sin el, las x,y de
            # los CSV no se pueden georreferenciar despues.
            reg.metadatos(home_lat=home_lat, home_lon=home_lon,
                          x0=round(x0, 3), y0=round(y0, 3))
            reg.evento(f"home fijado en {home_lat:.7f},{home_lon:.7f} "
                       f"(x0={x0:.2f}, y0={y0:.2f})")

        # [NODO] Maquina de estados de la medicion. Es una llamada barata: no
        # toca el bus, solo mira la ventana que el hilo de sensores ya lleno.
        if nodo is not None:
            try:
                consigna = None if x_ned_sp is None else (x_ned_sp, y_ned_sp)
                nodo.actualizar(x_rel, y_rel, consigna, lat_actual, lon_actual)

                # [NODO] Registro crudo: TODAS las lecturas de los cuatro
                # circuitos, no solo las que caen en un waypoint. instantanea()
                # no toca el bus y el registrador filtra por ciclo, asi que esto
                # se puede llamar en cada vuelta sin costo.
                inst = nodo.nodo.instantanea()
                reg.crudo(inst)

                # La muestra ya armada, cuando es nueva. Queda en la Pi aunque
                # el radio no la haya entregado.
                if nodo.linea and nodo.linea is not ultima_muestra_vista:
                    reg.muestra(nodo.linea)
                    ultima_muestra_vista = nodo.linea

                if time.time() - ultimo_resumen >= 30:
                    print("Nodo:", nodo.resumen(), "|", reg.resumen())
                    ultimo_resumen = time.time()
            except Exception as e:
                print(f"Error en el nodo de calidad de agua: {e}")
                reg.evento(f"error en el nodo: {e}")

        # [MANUAL] Muestra periodica, sin esperar ninguna llegada.
        if ARGS.manual and nodo is not None and (time.time() - ultima_manual) >= ARGS.periodo:
            ultima_manual = time.time()
            try:
                reg.muestra(_linea_manual(nodo, x_rel, y_rel, lat_actual, lon_actual))
                manual_n += 1
            except Exception as e:
                print(f"Error en muestra manual: {e}")
                reg.evento(f"error en muestra manual: {e}")

        # [NODO] Navegacion y estado del vehiculo. Se llama siempre; el
        # registrador se autolimita a PERIODO_NAV.
        reg.nav(x=round(x_actual, 3), y=round(y_actual, 3),
                yaw=round(yaw_deg, 2),
                x_rel=round(x_rel, 3), y_rel=round(y_rel, 3),
                lat=lat_actual, lon=lon_actual,
                x_sp=x_ned_sp, y_sp=y_ned_sp,
                estado=(nodo.estado if nodo is not None else None),
                **telemetria_vehiculo())

        # 3. Transmitir setpoints corregidos con X0 e Y0 a la Pixhawk
        if (x_ned_sp is not None and y_ned_sp is not None
                and not (ARGS.sin_consignas or ARGS.manual)):
            if (time.time() - last_coord_time) <= COORD_TIMEOUT:
                if (time.time() - last_send_time) >= SEND_INTERVAL:
                    # Sumar origen de coordenadas X0 e Y0
                    x_target = x_ned_sp + x0
                    y_target = y_ned_sp + y0

                    # Máscara para posición X,Y (0x0DFB = ignora Z, VX, VY, VZ, AX, AY, AZ, YAW, YAW_RATE)
                    type_mask = 0b110111111100  # Hex: Ignore EVERYTHING but the Force Set, X and Y control

                    asv.mav.set_position_target_local_ned_send(
                        0,                                    # time_boot_ms
                        asv.target_system,                    # target_system
                        asv.target_component,                 # target_component
                        mavutil.mavlink.MAV_FRAME_LOCAL_NED,  # frame
                        type_mask,                            # type_mask
                        x_target, y_target, 0.0,              # X_target, Y_target corregidos
                        0, 0, 0,                              # VX, VY, VZ
                        0, 0, 0,                              # AX, AY, AZ
                        0, 0                                  # YAW, YAW_RATE
                    )
                    last_send_time = time.time()
            else:
                if not timeout_printed:
                    print("Tiempo de espera agotado: Se detuvo el envío de consignas al autopiloto.")
                    reg.evento(f"timeout de consigna: {COORD_TIMEOUT:.0f} s sin "
                               "recibir de la base; se dejo de enviar al autopiloto")
                    timeout_printed = True

        time.sleep(0.01)  # Descanso breve para prevenir sobrecarga de CPU

except KeyboardInterrupt:
    print("\nPrograma interrumpido por el usuario.")
    reg.evento("interrumpido por el usuario")
except Exception as e:
    print(f"\nError de ejecución: {e}")
    # [NODO] La traza entera al registro: si el bote se cayo en el agua, esto es
    # lo unico que queda para saber por que.
    import traceback
    reg.evento(f"error de ejecucion: {e}\n{traceback.format_exc()}")
finally:
    if nodo is not None:
        nodo.parar()
    if ser and ser.is_open:
        ser.close()
    print("Puerto serial cerrado correctamente.")
    # [NODO] Al final, no antes: cerrar el registro hace fsync y escribe el
    # resumen de la sesion en sesion.json.
    reg.cerrar()
    print(f"Registro cerrado. Sesion en {reg.dir}")
