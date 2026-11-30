"""
Driver minimo para circuitos EZO de Atlas Scientific por I2C (solo libreria estandar).

Protocolo (datasheets EZO, modo I2C):
  - Se escribe el comando como texto ASCII terminado en byte nulo.
  - Se espera el tiempo de procesamiento del comando.
  - Se leen hasta 31 bytes: el primer byte es el codigo de estado y el resto es
    texto ASCII terminado en nulo.
      1   = exito
      2   = error de sintaxis
      254 = todavia procesando (hay que reintentar la lectura)
      255 = sin datos para enviar
"""
import fcntl
import io
import time

I2C_SLAVE = 0x0703  # ioctl para fijar la direccion del esclavo

ESTADO_OK = 1
ESTADO_ERROR = 2
ESTADO_PROCESANDO = 254
ESTADO_SIN_DATOS = 255

# Direcciones I2C por defecto de nuestros circuitos
DIRECCIONES = {"RTD": 0x66, "PH": 0x63, "DO": 0x61, "EC": 0x64}

# Espera inicial (s) antes de leer la respuesta; si el circuito aun procesa,
# responde 254 y se reintenta (ver query()).
ESPERA_LECTURA = {"RTD": 0.6, "PH": 0.9, "DO": 0.6, "EC": 0.6}
ESPERA_COMANDO = 0.3


class EZOError(Exception):
    pass


def parsear_respuesta(crudo):
    """bytes -> (estado, texto). Funcion pura, facil de probar sin hardware."""
    if not crudo:
        raise EZOError("Respuesta vacia")
    estado = crudo[0]
    texto = crudo[1:].split(b"\x00")[0].decode("ascii", errors="replace")
    return estado, texto


class EZO:
    def __init__(self, nombre, direccion=None, bus=1):
        self.nombre = nombre.upper()
        self.direccion = direccion if direccion is not None else DIRECCIONES[self.nombre]
        self._r = io.open(f"/dev/i2c-{bus}", "rb", buffering=0)
        self._w = io.open(f"/dev/i2c-{bus}", "wb", buffering=0)
        fcntl.ioctl(self._r, I2C_SLAVE, self.direccion)
        fcntl.ioctl(self._w, I2C_SLAVE, self.direccion)

    def cerrar(self):
        self._r.close()
        self._w.close()

    def query(self, comando, espera=None, timeout=3.0, largo=31):
        """Envia un comando y devuelve el texto de la respuesta."""
        if espera is None:
            espera = ESPERA_LECTURA[self.nombre] if comando.strip().upper().startswith("R") else ESPERA_COMANDO
        self._w.write((comando + "\x00").encode("ascii"))
        time.sleep(espera)
        t0 = time.time()
        while True:
            estado, texto = parsear_respuesta(self._r.read(largo))
            if estado == ESTADO_PROCESANDO and time.time() - t0 < timeout:
                time.sleep(0.1)
                continue
            break
        if estado == ESTADO_OK:
            return texto
        if estado == ESTADO_ERROR:
            raise EZOError(f"{self.nombre}: error de sintaxis en '{comando}'")
        if estado == ESTADO_PROCESANDO:
            raise EZOError(f"{self.nombre}: timeout esperando respuesta a '{comando}'")
        raise EZOError(f"{self.nombre}: sin datos (estado {estado}) para '{comando}'")

    def info(self):
        return self.query("i")

    def leer(self):
        """Lectura como float (el texto de R puede traer varios valores; devuelve el primero)."""
        return float(self.query("R").split(",")[0])
