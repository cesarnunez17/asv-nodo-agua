# asv-nodo-agua

Nodo de calidad de agua (temperatura, pH, conductividad y oxígeno disuelto) para el vehículo de superficie autónomo ASV1.
Proyecto PINV01-819, LCCySD, FIUNA. El procedimiento completo está en la *Guía y manual de uso del nodo de calidad de agua*.

El sistema tiene tres partes y cada una corre en un equipo distinto:

| Parte | Equipo | Carpeta |
|---|---|---|
| Calibración de las sondas (plataforma web) | Raspberry Pi | `src/calib` |
| Programa del bote (navegación, medición, registro) | Raspberry Pi | `src/campo` |
| Base: misión, tablero y mapas | Notebook (Windows) | `src/base` |

## Estructura

```
asv-nodo-agua/
├── instalar.sh            prepara la Pi (dependencias, I2C, servicios)
├── comprobar.py           revisa sondas, bus y puerto del Pixhawk
├── requirements-pi.txt
├── requirements-base.txt
├── docs/pinout_i4_interlink.md
├── run/                   ezo.lock (dueño del bus I2C)
├── data/                  (Pi)
│   ├── calibraciones/     calibraciones.csv
│   ├── sesiones/          una carpeta sesion_AAAAMMDD_HHMMSS por ejecución
│   └── lecturas/
└── src/
    ├── sensors/ezo_i2c.py
    ├── calib/             plataforma de calibración (puerto 8080)
    ├── campo/             asv_code.py, nodo_campo.py, registrador.py, descarga.py (puerto 8081)
    └── base/              base_mision.py, mision.py, mapas.py, tablero (puerto 8000)
        ├── *.json         archivos de área
        ├── data/misiones/ un CSV por misión
        └── static/mapas/  mapas precargados
```

## Instalación

En la Pi:

```
git clone https://github.com/cesarnunez17/asv-nodo-agua ~/water_quality_node
cd ~/water_quality_node && ./instalar.sh
python3 comprobar.py
```

En la notebook:

```
git clone https://github.com/cesarnunez17/asv-nodo-agua
cd asv-nodo-agua
py -m pip install -r requirements-base.txt
```

Todo se baja e instala con internet, antes de salir. En campo sólo hace falta que la Pi y la notebook estén en la misma red local.

## Uso

Calibración (Pi, en el laboratorio; hay que detenerla antes de medir):

```
sudo systemctl start calibracion-nodo      # http://<ip-de-la-pi>:8080
sudo systemctl stop calibracion-nodo
```

Misión. Primero la base, en la notebook, y después el programa del bote, en la Pi:

```
cd src/base
py mapas.py --precargar                    # con internet, una vez
py base_mision.py --puertos <COM> --area prueba2_home_sur_50.json --paso 25
```

```
cd ~/water_quality_node/src/campo
python3 -u asv_code.py --radio 3 [--ventana 90]
```

El tablero queda en `http://127.0.0.1:8000`. Los parámetros `--paso` y `--nodos` definen la retícula; `--radio` es el radio de llegada en metros y `--ventana` el tope de la ventana de medición en segundos.

## Dónde queda cada dato

| Dato | Equipo | Ruta |
|---|---|---|
| Registro de calibración | Pi | `data/calibraciones/calibraciones.csv` |
| Datos del bote en cada ejecución (`crudo.csv`, `nav.csv`, `muestras.csv`, `radio.csv`, `eventos.log`, `sesion.json`) | Pi | `data/sesiones/sesion_AAAAMMDD_HHMMSS/` |
| Muestras recibidas por la base | Notebook | `src/base/data/misiones/mision_AAAAMMDD_HHMMSS.csv` |
| Mapas del tablero | Notebook | `src/base/static/mapas/<sitio>/` |

Los datos no se versionan (ver `.gitignore`); las carpetas están en el repositorio vacías, con un archivo `.gitkeep`, para que existan al clonar.

## Área de la misión

Archivo JSON con coordenadas en metros (x hacia el norte, y hacia el este, origen en el HOME del bote). Ejemplos en `src/base`: `prueba2_home_sur_50.json` (cuadrado de 50 m al sur-oeste del punto de lanzamiento) y `prueba2_home_sur_oeste_20.json` (área chica de prueba).

## Logos del tablero

Los logos del tablero no están en el repositorio: se copian a `src/base/static/logos/` (ver el `LEEME.txt` de esa carpeta).
