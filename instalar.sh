#!/usr/bin/env bash
#
# instalar.sh - Deja el nodo listo en una Raspberry nueva (la del bote).
#
# No asume usuario ni ruta: toma los de donde esta parado. Los .service del
# repositorio tienen /home/prueba escrito a mano, que es la Pi de banco; aca se
# generan de nuevo con la ruta y el usuario reales.
#
# Uso:
#   cd ~/water_quality_node && ./instalar.sh
#   ./instalar.sh --sin-servicios     # solo dependencias y permisos
#
# Despues:
#   python3 comprobar.py
#
set -euo pipefail

RAIZ="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
USUARIO="${SUDO_USER:-$USER}"
GRUPO="$(id -gn "$USUARIO")"
SERVICIOS=1
[ "${1:-}" = "--sin-servicios" ] && SERVICIOS=0

echo "=============================================="
echo " Nodo de calidad de agua"
echo " raiz    : $RAIZ"
echo " usuario : $USUARIO ($GRUPO)"
echo "=============================================="
echo

# ---------------------------------------------------------------- paquetes
# numpy y scikit-learn NO van aca: solo los usa mision.py, que corre en la
# notebook. Instalar sklearn en una Pi es media hora de compilacion al pedo.
echo "--> Dependencias de Python"
PAQ="pyserial pymavlink flask waitress"
if pip3 install --help 2>/dev/null | grep -q break-system-packages; then
  pip3 install --break-system-packages -q $PAQ
else
  pip3 install -q $PAQ
fi
echo "    $PAQ"

# ---------------------------------------------------------------- i2c
echo
echo "--> Bus I2C"
if [ -e /dev/i2c-1 ]; then
  echo "    /dev/i2c-1 presente"
else
  echo "    /dev/i2c-1 NO esta."
  if command -v raspi-config >/dev/null 2>&1; then
    echo "    habilitando con raspi-config..."
    sudo raspi-config nonint do_i2c 0
    echo "    HAY QUE REINICIAR para que aparezca el bus."
  else
    echo "    Sin raspi-config: habilitalo a mano (dtparam=i2c_arm=on)."
  fi
fi

if ! id -nG "$USUARIO" | tr ' ' '\n' | grep -qx i2c; then
  echo "    agregando $USUARIO al grupo i2c"
  sudo usermod -aG i2c "$USUARIO"
  echo "    HAY QUE CERRAR Y ABRIR SESION para que tome el grupo."
else
  echo "    $USUARIO ya esta en el grupo i2c"
fi

# El puerto serie del autopiloto: en Raspberry OS, el login por consola serie
# se lo roba. Si /dev/serial0 esta tomado, MAVLink no conecta y el sintoma es
# "no heartbeat", que parece un problema de cableado.
if systemctl is-enabled --quiet serial-getty@ttyAMA0.service 2>/dev/null; then
  echo
  echo "    AVISO: serial-getty@ttyAMA0 esta habilitado y ocupa el puerto del"
  echo "    autopiloto. Para liberarlo:"
  echo "        sudo systemctl disable --now serial-getty@ttyAMA0.service"
fi

# ---------------------------------------------------------------- carpetas
echo
echo "--> Carpetas de datos"
for d in data/sesiones data/calibraciones data/lecturas run; do
  mkdir -p "$RAIZ/$d"
done
echo "    $RAIZ/data/{sesiones,calibraciones,lecturas}"
LIBRE=$(df -h "$RAIZ" | awk 'NR==2 {print $4}')
echo "    libre en disco: $LIBRE  (una campania de 2 h 30 pesa ~3 MB)"

# ---------------------------------------------------------------- servicios
if [ "$SERVICIOS" = "1" ]; then
  echo
  echo "--> Servicios systemd"
  for n in calibracion-nodo descarga-nodo; do
    case "$n" in
      calibracion-nodo) ORIGEN="$RAIZ/src/calib/$n.service" ;;
      descarga-nodo)    ORIGEN="$RAIZ/src/campo/$n.service" ;;
    esac
    [ -f "$ORIGEN" ] || { echo "    falta $ORIGEN, se saltea"; continue; }
    # Se reescriben las rutas y el usuario del archivo de banco.
    sudo sed -e "s#/home/prueba/water_quality_node#$RAIZ#g" \
             -e "s#^User=.*#User=$USUARIO#" \
             -e "s#^Group=.*#Group=$GRUPO#" \
             -e "s#^ReadOnlyPaths=.*#ReadOnlyPaths=$RAIZ#" \
             "$ORIGEN" | sudo tee "/etc/systemd/system/$n.service" >/dev/null
    echo "    $n.service instalado"
  done
  sudo systemctl daemon-reload
  sudo systemctl enable --now descarga-nodo
  echo "    descarga-nodo arrancado (puerto 8081)"
  echo
  echo "    La calibracion NO se arranca sola: toma el bus I2C y bloquea la"
  echo "    medicion de campo. Cuando la necesites:"
  echo "        sudo systemctl start calibracion-nodo     # puerto 8080"
  echo "        sudo systemctl stop  calibracion-nodo     # antes de navegar"
fi

# ---------------------------------------------------------------- cierre
IP=$(hostname -I 2>/dev/null | awk '{print $1}')
echo
echo "=============================================="
echo " Listo. Ahora:"
echo "     cd $RAIZ && python3 comprobar.py"
echo
echo " Descarga de registros:  http://${IP:-<ip>}:8081/"
echo " Plataforma de calib.:   http://${IP:-<ip>}:8080/   (si la arrancas)"
echo "=============================================="
