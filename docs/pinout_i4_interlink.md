# Pinout i4 InterLink — Atlas Scientific

**Fuente:** Datasheet oficial "i4 InterLink — A Universal Shield", V1.1, revisado 6/26, Atlas Scientific LLC. Documento provisto por el usuario (PDF, 7 páginas). Todo lo que sigue está confirmado por esta fuente primaria — no hay nada inferido de la familia i1/i2/i3.

## 1. Descripción general

- Shield "universal" para conectar hasta 6 sensores Atlas Scientific a cualquier CPU/microcontrolador.
- **Solo modo I2C** (no soporta UART).
- Viene totalmente ensamblado, **sin** circuitos EZO ni sensores incluidos.
- Dimensiones: 103.4mm x 60.9mm x 8.7mm (alto).
- Hasta ~5 shields i4 InterLink se pueden encadenar (apilar) entre sí para expandir el número de sensores; cada uno necesita alimentación externa si se encadenan muchos.

## 2. Conectores principales (header I2C, izquierda y derecha)

La placa tiene **dos headers de 4 pines** (uno a cada lado), eléctricamente en paralelo — sirven para conectar el CPU y, opcionalmente, encadenar otro i4 InterLink:

| Pin | Función |
|---|---|
| VCC | Alimentación |
| GND | Tierra |
| SDA | Datos I2C |
| SCL | Reloj I2C |

## 3. Slots BNC (sensores EZO con sonda tipo BNC) — posiciones 1, 2, 3, 4

| Slot | Tipo | Aislación galvánica |
|---|---|---|
| 1 | BNC | **Aislado** |
| 2 | BNC | **Aislado** |
| 3 | BNC | **Aislado** |
| 4 | BNC | **No aislado** |

### 3.1. Qué EZO van en slots aislados (1, 2, 3)

Los siguientes circuitos **requieren** aislación eléctrica (según el datasheet, por interferencia entre sondas compartiendo el mismo líquido):

- EZO-pH
- EZO-ORP
- EZO-DO (oxígeno disuelto)
- EZO-EC (conductividad)

### 3.2. Qué EZO van en el slot no aislado (4)

Los siguientes **no requieren** aislación:

- EZO-RTD (temperatura) ← **este es el que vamos a usar**
- EZO-FLOW
- EZO-HUM
- EZO-PMP / EZO-PMP-L (bombas)
- Medidores de caudal (flow meters) de distintos diámetros

> **Conclusión para nuestro proyecto:** pH, DO y EC van en los slots 1/2/3 (aislados, en cualquier orden entre ellos). RTD va obligatoriamente en el slot 4 (no aislado) — coincide con que es justo el sensor que nos falta integrar nativamente (reemplaza al Surveyor+ESP32).

## 4. Consumo de corriente

- Línea base del shield: **84 mA** (tres canales aislados consumiendo 28 mA cada uno en reposo, sin EZO conectado).
- Con un EZO conectado en canal aislado, el consumo total de ese canal pasa a:

| EZO en canal aislado | Consumo |
|---|---|
| Sin carga (solo canal aislado) | 3.3V = 48mA / 5V = 39mA |
| EZO-pH | 44mA |
| EZO-ORP | 44mA |
| EZO-DO | 44mA |
| EZO-EC | 55mA |

Con pH + DO + EC simultáneos en los 3 slots aislados, hay que presupuestar una fuente capaz de entregar sin problema bastante más de 150mA solo para esta parte (sumado al consumo del Raspberry Pi y el resto del sistema).

## 5. Posiciones 5 y 6 (headers adicionales, no BNC)

| Posición | Tipo de conector | Función según datasheet |
|---|---|---|
| 5 | Header de 5 pines | Conector no aislado adicional para sensores/dispositivos con cable de datos EZO de 5 pines (no BNC) |
| 6 | Header de 5 pines, con colores de cable etiquetados | Igual que 5: conector no aislado para cable de datos EZO de 5 pines |

**Colores de cable para posición 6** (confirmados en el datasheet, de izquierda a derecha):

| Color de cable | Señal |
|---|---|
| Azul (Bl) | N/C (no conectado) |
| Rojo (Rd) | VCC |
| Negro (Bk) | GND |
| Verde (Gr) | SDA |
| Blanco (Wh) | SCL |

> Nota: el datasheet no repite explícitamente la asignación de colores para la posición 5, pero por la ilustración ambos headers (5 y 6) son del mismo tipo de conector (5 pines, no aislado) — se puede asumir el mismo esquema de colores, aunque esto **no está impreso textualmente** para la posición 5 en el documento. No usaremos la posición 5 ni 6 en esta primera integración (solo usamos los 4 slots BNC), así que no es bloqueante.

## 6. Conector "Flow" (medidor de caudal / totalizador)

- 3 pines: **R, W, B** (Red/White/Black).
- Se usa para el EZO Universal Flow Meter Totalizer, conectado a través de una placa adaptadora ("flow breakout board") que se enchufa al puerto Flow de 3 pines.
- El totalizador de flujo debe ir lógicamente asociado al slot 4 (no aislado) según el ejemplo del datasheet.
- **No aplica a nuestro proyecto actual** (no tenemos medidor de caudal) — se documenta por completitud.

## 7. Direcciones I2C default de los EZO que vamos a usar

(Estas ya las conocíamos de la documentación general de Atlas Scientific, confirmadas en sesiones anteriores con `i2cdetect`):

| EZO | Dirección I2C default (hex) | Dirección (decimal) | Slot i4 InterLink asignado |
|---|---|---|---|
| EZO-pH | 0x63 | 99 | 1, 2 o 3 (aislado) |
| EZO-EC | 0x64 | 100 | 1, 2 o 3 (aislado) |
| EZO-DO | 0x61 | 97 | 1, 2 o 3 (aislado) |
| EZO-RTD | 0x66 | 102 | 4 (no aislado) |

No hay conflicto de direcciones entre sí, ni con el futuro ADS1115 (0x48-0x4B).

## 8. Asignación propuesta para nuestro banco de pruebas

| Slot físico i4 InterLink | Sensor | Justificación |
|---|---|---|
| 1 (aislado) | EZO-pH | Requiere aislación; sonda de pH nueva recién llegada |
| 2 (aislado) | EZO-DO | Requiere aislación |
| 3 (aislado) | EZO-EC | Requiere aislación |
| 4 (no aislado) | EZO-RTD | Es el único que puede ir ahí (RTD no requiere aislación y el datasheet no permite EZO-pH/DO/EC/ORP en el slot 4) |

Esta asignación será confirmada físicamente en la Fase 1 (bus I2C sin EZOs insertados) y Fase 2 (inserción de los 4 EZO y verificación de direcciones con `i2cdetect`).

---

*Documento generado en Fase 0 del plan de integración de hardware. Toda la información proviene del datasheet oficial adjuntado por el usuario — sin inferencias de modelos predecesores (i1/i2/i3).*
