/* Piezas compartidas entre el tablero y la pantalla de calibracion. */
var NODO = (function () {
  "use strict";

  var COLOR = { ph: "var(--c-ph)", do: "var(--c-do)", ec: "var(--c-ec)", rtd: "var(--c-rtd)" };

  /* Cal,? significa cosas distintas en cada circuito. */
  var CAL = {
    ph:  { 0: "sin calibrar", 1: "1 punto", 2: "2 puntos", 3: "3 puntos" },
    ec:  { 0: "sin calibrar", 1: "seco + 1 punto", 2: "seco + 2 puntos" },
    do:  { 0: "sin calibrar", 1: "aire", 2: "aire + cero" },
    rtd: { 0: "sin calibrar", 1: "1 punto" }
  };

  var MOTIVO = { "": "estable", "oscila": "oscila", "deriva": "deriva" };

  /* Escalas reales de cada parametro. Las marcas son los patrones de
     calibracion, para ver de una donde cae la lectura respecto de ellos. */
  var ESCALA = {
    rtd: { min: 0, max: 40, log: false, ticks: [[0, "0"], [25, "25 ref"], [40, "40"]] },
    ph:  { min: 0, max: 14, log: false, ticks: [[4, "4"], [7, "7"], [10, "10"]] },
    do:  { min: 0, max: 15, log: false, ticks: [] },
    ec:  { min: 10, max: 100000, log: true, ticks: [[12880, "12880"], [80000, "80000"]] }
  };

  /* Oxigeno de saturacion en agua dulce a 1 atm (polinomio de Standard
     Methods, valido entre 0 y 40 C). Se usa solo como referencia. */
  function oxigenoSaturacion(t) {
    if (t === null || t === undefined || t < 0 || t > 40) return null;
    return 14.652 - 0.41022 * t + 0.007991 * t * t - 0.000077774 * t * t * t;
  }

  function nCal(texto) {
    if (!texto) return null;
    var m = String(texto).match(/(\d+)\s*$/);
    return m ? parseInt(m[1], 10) : null;
  }

  function fmt(v, d) {
    return (v === null || v === undefined || v === "") ? "--" : Number(v).toFixed(d);
  }

  function pos(esc, v) {
    if (v === null || v === undefined) return null;
    var a = esc.min, b = esc.max, x = v;
    if (esc.log) {
      if (x <= 0) return 0;
      a = Math.log10(a); b = Math.log10(b); x = Math.log10(x);
    }
    return Math.max(0, Math.min(100, ((x - a) / (b - a)) * 100));
  }

  function rail(s, temperatura) {
    var esc = ESCALA[s.nombre];
    if (!esc) return "";
    var ticks = esc.ticks.slice();

    if (s.nombre === "do") {
      var sat = oxigenoSaturacion(temperatura);
      if (sat !== null) ticks.push([sat, "sat " + sat.toFixed(1)]);
    }

    var html = '<div class="rail"><div class="rail-linea"></div>';
    var p = pos(esc, s.valor);
    if (p !== null) html += '<div class="rail-tramo" style="left:0;width:' + p + '%"></div>';
    ticks.forEach(function (t) {
      var tp = pos(esc, t[0]);
      if (tp === null) return;
      html += '<div class="tick" style="left:' + tp + '%"><i></i><span>' + t[1] + "</span></div>";
    });
    if (p !== null) html += '<div class="marcador" style="left:' + p + '%"></div>';
    return html + "</div>";
  }

  /* La banda es la ventana de tolerancia centrada en la media: si la traza
     entra entera, la lectura esta quieta y se puede calibrar. Atlas insiste en
     que lo esencial es mirar las lecturas antes de apretar. */
  function traza(s) {
    var v = s.historial || [];
    if (v.length < 2) {
      return '<div class="traza"><div class="traza-vacia">esperando lecturas</div></div>';
    }
    var est = s.estabilidad, tol = est.tolerancia;
    var w = 300, h = 62, pad = 5;

    var media = v.reduce(function (a, b) { return a + b; }, 0) / v.length;
    var bTop = media + tol / 2, bBot = media - tol / 2;
    var lo = Math.min(Math.min.apply(null, v), bBot);
    var hi = Math.max(Math.max.apply(null, v), bTop);
    var span = (hi - lo) || 1;
    lo -= span * 0.12; hi += span * 0.12; span = hi - lo;

    var y = function (val) { return pad + (1 - (val - lo) / span) * (h - 2 * pad); };
    var pts = v.map(function (val, i) {
      return (pad + (i / (v.length - 1)) * (w - 2 * pad)).toFixed(1) + "," + y(val).toFixed(1);
    }).join(" ");

    /* Quieta = neutro: el verde, el rojo y el amarillo ya son de los
       parametros y no deben competir con ellos. Solo "oscila" lleva color. */
    var color = est.estable ? "var(--tenue)" : "var(--warn)";
    var fondo = est.estable ? "var(--hueco)" : "var(--warn-bg)";

    return '<div class="traza"><svg viewBox="0 0 ' + w + " " + h + '" ' +
      'preserveAspectRatio="none" role="img" aria-label="lecturas recientes y banda de tolerancia">' +
      '<rect x="0" y="' + y(bTop).toFixed(1) + '" width="' + w + '" height="' +
        Math.max(1, (y(bBot) - y(bTop))).toFixed(1) + '" fill="' + fondo + '"/>' +
      '<line x1="0" y1="' + y(bTop).toFixed(1) + '" x2="' + w + '" y2="' + y(bTop).toFixed(1) +
        '" stroke="' + color + '" stroke-width="1" stroke-dasharray="4 4" opacity=".6"/>' +
      '<line x1="0" y1="' + y(bBot).toFixed(1) + '" x2="' + w + '" y2="' + y(bBot).toFixed(1) +
        '" stroke="' + color + '" stroke-width="1" stroke-dasharray="4 4" opacity=".6"/>' +
      '<polyline points="' + pts + '" fill="none" stroke="var(--color)" stroke-width="2" ' +
      'stroke-linejoin="round" stroke-linecap="round" vector-effect="non-scaling-stroke"/></svg></div>';
  }

  function pieTraza(s) {
    var est = s.estabilidad;
    if (s.error) return '<div class="pie-traza"><span class="chip bad">sin lectura</span></div>';
    var clase, txt;
    if (est.motivo === "pocas muestras") {
      clase = "neutro"; txt = "midiendo " + est.muestras + "/10";
    } else {
      clase = est.estable ? "neutro" : "warn";
      txt = MOTIVO[est.motivo] || est.motivo;
    }
    var detalle = "";
    if (est.dispersion !== null && est.dispersion !== undefined) {
      var d = s.decimales + 1;
      detalle = '<span class="disp">' + fmt(est.dispersion, d) + " de " +
                fmt(est.tolerancia, d) + " permitido</span>";
    }
    return '<div class="pie-traza"><span class="chip ' + clase + '">' + txt + "</span>" +
           detalle + "</div>";
  }

  function textoCal(nombre, cal) {
    var n = nCal(cal);
    return (CAL[nombre] && CAL[nombre][n] !== undefined) ? CAL[nombre][n] : (cal || "--");
  }

  function postear(url, cuerpo) {
    return fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(cuerpo || {})
    }).then(function (r) { return r.json(); });
  }

  /* Tira de logos de la cabecera. Se prueba cada extension en orden: alcanza
     con copiar el archivo a static/logos/, sea PNG, JPG, SVG o WEBP. El que
     no existe se reemplaza por una ranura con su nombre. */
  var LOGOS = [
    { archivo: "fiuna", nombre: "FIUNA" },
    { archivo: "conacyt", nombre: "CONACYT" },
    { archivo: "prociencia", nombre: "PROCIENCIA" },
    { archivo: "laboratorio", nombre: "LCCySD" }
  ];
  var EXT_LOGO = ["png", "jpg", "jpeg", "svg", "webp"];

  function marcas(idContenedor) {
    var cont = document.getElementById(idContenedor);
    if (!cont) return;
    cont.innerHTML = LOGOS.map(function (l) {
      return '<span class="logo"><img src="/static/logos/' + l.archivo + "." + EXT_LOGO[0] +
             '" alt="' + l.nombre + '" data-base="' + l.archivo + '" data-n="0" data-marca="' +
             l.nombre + '"></span>';
    }).join("");
    Array.prototype.forEach.call(cont.querySelectorAll("img"), function (img) {
      img.addEventListener("error", function () {
        var n = parseInt(img.dataset.n, 10) + 1;
        if (n < EXT_LOGO.length) {
          img.dataset.n = n;
          img.src = "/static/logos/" + img.dataset.base + "." + EXT_LOGO[n];
          return;
        }
        var h = document.createElement("span");
        h.className = "hueca";
        h.textContent = img.dataset.marca;
        if (img.parentNode) img.parentNode.replaceChild(h, img);
      });
    });
  }

  return {
    marcas: marcas,
    COLOR: COLOR, CAL: CAL, ESCALA: ESCALA,
    oxigenoSaturacion: oxigenoSaturacion, nCal: nCal, fmt: fmt,
    rail: rail, traza: traza, pieTraza: pieTraza, textoCal: textoCal,
    postear: postear
  };
})();
