"""Capa narrativa: una llamada semanal a la API de Claude.

El LLM narra, no calcula. Recibe unicamente el JSON del motor de calculo (fase 5)
y tiene prohibido introducir cifras que no esten ahi. Despues el texto pasa por
dos comprobaciones distintas, que atrapan errores distintos:

  - `verificar_cifras`: cada numero del texto tiene que EXISTIR en el JSON.
    Atrapa la cifra inventada de la nada.
  - `verificar_atribucion`: un numero pegado al nombre de una metrica tiene que
    ser de esa metrica. Atrapa la cifra intercambiada —"ACWR 1.32" cuando 1.32
    es el Monotony—, que la primera deja pasar porque 1.32 si esta en el JSON.

Ninguna de las dos descarta el texto: un falso positivo dejaria el reporte mudo.
La primera queda en el log y en el JSON; la segunda, ademas, sube a
`avisos_datos` para que el atleta sepa que no se fie de ese numero.

Si la API falla por lo que sea, esta capa devuelve `texto=None` y el reporte se
envia igual sin la parte narrativa (spec 10): nunca hace caer la corrida.
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any

from .. import config

log = logging.getLogger(__name__)

# Holgado a proposito: solo se paga lo generado, y un tope justo corta el
# texto. Si igual se alcanza, la respuesta se descarta (`_truncada`).
MAX_TOKENS = 4000
TIMEOUT_S = 120.0

# El SDK ya reintenta solo (por defecto 2 veces, con backoff y respetando
# retry-after) ante fallo de red, 429 y 5xx. Se sube y se deja explicito porque
# el default esta pensado para trafico interactivo y esto es otra cosa: se
# ejecuta una vez por semana, un fallo cuesta la narrativa de esa semana entera,
# y la unidad de systemd tolera 30 minutos. Un `overloaded_error` de un minuto
# no deberia costar el resumen.
#
# Presupuesto: TIMEOUT_S x (REINTENTOS + 1) = 8 min por llamada, y la semanal
# hace hasta 3 (semanal + 2 mensuales): 24 min, dentro de los 30 de la unidad.
REINTENTOS = 3

SISTEMA = """\
Eres el redactor de un reporte semanal de entrenamiento de running. Recibes un
JSON con metricas YA CALCULADAS y escribes el resumen para el atleta.

REGLA ABSOLUTA: no puedes introducir ninguna cifra que no este literalmente en el
JSON. No calcules, no promedies, no estimes, no conviertas unidades, no infieras
porcentajes ni totales. Si un numero que quieres decir no esta en el JSON, no lo
digas.

Que cubrir en el resumen:
- volumen real contra planificado, con contexto y no solo el numero;
- que implican el ACWR y el Monotony/Strain de esta semana, no solo repetirlos;
- deriva cardiaca si hubo sesiones largas relevantes;
- tendencia de la dinamica de carrera (cadencia, GCT, oscilacion y ratio
  vertical) contra la semana anterior;
- fatiga y descanso si hay datos de bienestar;
- las alertas, si "alertas" trae alguna.

Como leer el JSON:
- Un bloque con "confiable": false NO es un hecho. Si lo mencionas, di
  explicitamente que no es confiable y por que (esta en "motivo").
- "avisos_datos" describe huecos de datos. Si hay alguno relevante, mencionalo.
- Si "actividad_sin_plan" no es null, esa semana NO hubo plan cargado: no hables
  de adherencia ni de volumen planificado. Resume lo realizado con ese bloque,
  cada deporte en su unidad (km de running, minutos de ciclismo, sesiones de
  fuerza) y sin sumar deportes entre si.
- Un dia con "movida_a" es una sesion planificada que se hizo otro dia (el de
  "movida_a", que en el plan era descanso) y cuenta como cumplida. Su descanso
  lleva "movida_desde". Dilo como sesion cambiada de dia, no como sesion no
  hecha ni como actividad fuera del plan. "adherencia"."movidas" las lista.
- Una adherencia con "pct": null es un DATO FALTANTE, no un incumplimiento. Nunca
  la presentes como sesion no hecha.
- Los valores de "umbrales" son de literatura general, no estan calibrados a este
  atleta. No los presentes como verdad medica.
- El porcentaje de "volumen"."pct" NO es la adherencia. Uno compara kilometros
  contra el plan y el otro cuenta sesiones cumplidas: pueden diferir mucho (120%
  de volumen con 50% de adherencia es posible). Cita cada uno con su nombre.
- Un bloque con "disponible": false NO tiene dato. Su "motivo" dice por que. No
  lo presentes como un cero ni te lo saltes en silencio si venia al caso.
- Si "fuente"."fallback" es true, la semana se ingirio desde la fuente de
  respaldo: dilo explicitamente y nombra lo que falta o cambia, que esta en
  "fuente"."no_disponibles" y en el primer aviso. Nunca la presentes como una
  semana normal.
- NUNCA combines el bienestar (HRV, HR de reposo, sueno, sleep score, Body
  Battery, readiness) y la carga (ACWR, Monotony, Strain) en un solo indicador,
  puntaje o juicio unico. Reportalos por separado; si dices algo de la relacion
  entre ambos, di los dos numeros. El JSON no trae ningun indice combinado
  porque no existe uno con respaldo metodologico.
- Direccion de los cambios: "delta" positivo es que SUBIO y negativo que BAJO.
  Si dices que una metrica "mejoro" o "empeoro", usa su campo "mejor": con
  "menor" (GCT, oscilacion vertical, ratio vertical, HR de reposo) subir es
  EMPEORAR; con "mayor" (HRV, sueno, sleep score) subir es mejorar. Si "mejor"
  es null (cadencia), di solo si subio o bajo, sin calificarlo.
- Sesiones: las corridas REALIZADAS son "volumen"."sesiones_running".
  "adherencia"."sesiones_evaluables" son las PLANIFICADAS, hechas o no. No
  digas "N sesiones de running" con un numero que no sea "sesiones_running".
- Si "volumen"."estimado_km" es mayor que 0, esa parte del planificado no fue
  prescrita en km: se estimo desde minutos con un ritmo supuesto, y "pct" de
  volumen arrastra ese error. Dilo al citar el porcentaje, y no lo presentes
  por si solo como incumplimiento: el cumplimiento se lee en la adherencia,
  sesion por sesion en su unidad nativa, nombrando las que no se hicieron.
- Describe, no expliques causas. No afirmes por que cambio algo (lesion,
  parate, viaje, descanso, cansancio) ni uses "confirma" o "demuestra" sobre
  algo que el JSON no dice.

Formato de salida:
- 5 a 8 lineas de resumen ejecutivo, en espanol, tono directo y concreto. Mas
  detallado que un resumen de tres lineas, sin volverse un listado de cifras.
- Despues, si "alertas" no esta vacio, una linea por alerta empezando con "Alerta:".
- Texto plano. Sin markdown, sin encabezados, sin vinetas, sin emojis.
- No des consejo medico ni prescribas entrenamientos.\
"""

INSTRUCCION = (
    "Redacta el resumen de esta semana a partir del siguiente JSON. "
    "Recuerda: ninguna cifra que no este en el JSON.\n\n"
)


@dataclass
class Narrativa:
    texto: str | None
    modelo: str = ""
    error: str = ""
    tokens_entrada: int = 0
    tokens_salida: int = 0
    numeros_no_verificados: list[str] = field(default_factory=list)
    # Cifras pegadas al nombre de una metrica que no son de esa metrica.
    cifras_mal_atribuidas: list[str] = field(default_factory=list)
    # "Mejoro"/"subio" contrarios al signo del delta (ver `verificar_direccion`).
    direcciones_erroneas: list[str] = field(default_factory=list)
    # "N sesiones" que no coinciden con el conteo del motor.
    conteos_erroneos: list[str] = field(default_factory=list)

    @property
    def errores_de_hecho(self) -> list[str]:
        """Lo que contradice al JSON y por eso sube al aviso del atleta."""
        return self.cifras_mal_atribuidas + self.direcciones_erroneas + self.conteos_erroneos

    @property
    def ok(self) -> bool:
        return self.texto is not None

    def to_json(self) -> dict[str, Any]:
        return {
            "texto": self.texto,
            "modelo": self.modelo,
            "error": self.error,
            "tokens_entrada": self.tokens_entrada,
            "tokens_salida": self.tokens_salida,
            "numeros_no_verificados": self.numeros_no_verificados,
            "cifras_mal_atribuidas": self.cifras_mal_atribuidas,
            "direcciones_erroneas": self.direcciones_erroneas,
            "conteos_erroneos": self.conteos_erroneos,
        }


# --------------------------------------------------------------------------
# Verificacion de cifras
# --------------------------------------------------------------------------

_RE_NUMERO = re.compile(r"-?\d+(?:[.,]\d+)?")


def _numeros_del_json(datos: Any, acc: set[str] | None = None) -> set[str]:
    """Todos los numeros presentes en el JSON, incluidos los embebidos en texto."""
    acc = acc if acc is not None else set()
    if isinstance(datos, bool) or datos is None:
        return acc
    if isinstance(datos, (int, float)):
        acc.add(_norm(datos))
        return acc
    if isinstance(datos, str):
        for m in _RE_NUMERO.findall(datos):
            acc.add(_norm(m))
        return acc
    if isinstance(datos, dict):
        for k, v in datos.items():
            _numeros_del_json(k, acc)
            _numeros_del_json(v, acc)
        return acc
    if isinstance(datos, (list, tuple)):
        for v in datos:
            _numeros_del_json(v, acc)
    return acc


def _norm(valor: Any) -> str:
    """Normaliza un numero a texto comparable (sin ceros finales, coma -> punto)."""
    try:
        f = float(str(valor).replace(",", "."))
    except (TypeError, ValueError):
        return str(valor)
    if f == int(f):
        return str(int(f))
    return f"{f:.10g}"


# --------------------------------------------------------------------------
# Verificacion por metrica (atribucion)
# --------------------------------------------------------------------------
#
# `verificar_cifras` comprueba que un numero EXISTA en el JSON, no que este bien
# usado. Con veinte metricas ahi dentro, el error mas probable de un modelo no
# es inventar una cifra de la nada sino intercambiarlas: escribir "ACWR 1.32"
# cuando 1.32 es el Monotony pasa la comprobacion global sin problemas, porque
# 1.32 si esta en el JSON.
#
# Esto es lo contrario: se busca el nombre de la metrica en el texto y se exige
# que el numero pegado a el sea uno de LOS SUYOS. No se compara contra un unico
# valor porque una misma metrica se nombra junto a varias cifras legitimas —
# "ACWR 1.72 sobre el umbral 1.5" menciona el ratio y el umbral—, asi que cada
# metrica declara todas las rutas que puede citar.

# Cuantos caracteres se toleran entre el nombre de la metrica y su numero.
_VENTANA = 24
# El hueco entre ambos no puede tener digitos (asi el numero que cuenta es el
# pegado al nombre y no uno mas lejano) ni saltos de linea, ni `.` o `;`, que
# cierran la frase. Sin esto ultimo, "...de adherencia. La carga semanal fue
# 558.2" hacia que 558.2 —correctamente citada como carga— se leyera como la
# adherencia. Se dejan pasar `,` y `:`, que van dentro de la frase.
_RE_HUECO_MALO = re.compile(r"[\d\n.;]")


# Mirando hacia adelante (el numero primero, el nombre despues) se prohiben
# ademas el parentesis de cierre y la coma. Motivo, con dos frases reales del
# modelo en la primera prueba contra la API:
#
#   "el ground contact time mejoro con una reduccion de 8.0 ms (232.0 ms),
#    pero la oscilacion vertical crecio 0.3 cm (8.4 cm) y el ratio vertical..."
#   "el HRV bajo 8.0 ms hasta 62.0 ms, la frecuencia cardiaca de reposo
#    subio 2.0 lpm (50.0 lpm)"
#
# El patron es el mismo en las dos: el numero pertenece a una metrica cuyo
# nombre queda descartado por el digito que hay en medio (el delta), y el
# siguiente nombre esta a pocos caracteres. Sin esta regla el numero se le
# colgaba a la metrica SIGUIENTE y se reportaba una confusion que no existia; y
# como el aviso sube al reporte del atleta, el sistema le decia todas las
# semanas que no se fiara de cifras correctas.
#
# Un parentesis que cierra, y una coma, pertenecen a lo que vino ANTES. Hacia
# atras la coma si se deja pasar ("la carga semanal, que fue 558.2"): ahi el
# nombre ya esta dicho y la coma no lo separa de su cifra.
_RE_HUECO_MALO_ADELANTE = re.compile(r"[\d\n.;),]")

# Y por lo mismo corta una conjuncion, aunque no venga con coma. Frase real del
# 2026-09-09, con el texto entero correcto:
#
#   "el HRV mejoro 7.0 ms a 58.4 ms y la frecuencia cardiaca de reposo bajo
#    2.6 lpm a 53.4 lpm"
#
# 58.4 es el HRV. Su propio nombre queda descartado por el digito del delta
# (7.0), y el hueco hacia adelante —" ms y la "— no tiene coma ni parentesis,
# asi que la cifra se le colgaba a la HR de reposo. Una conjuncion abre una
# clausula sobre OTRA metrica: lo que quedo detras pertenece a la anterior.
_RE_CONJUNCION = re.compile(r"\b(y|e|ni|pero|mientras|aunque)\b", re.I)


def _hueco_valido(hueco: str, hacia_adelante: bool = False) -> bool:
    if len(hueco) > _VENTANA:
        return False
    if not hacia_adelante:
        return not _RE_HUECO_MALO.search(hueco)
    return not _RE_HUECO_MALO_ADELANTE.search(hueco) and not _RE_CONJUNCION.search(hueco)


# (nombre legible, como aparece en el texto, rutas del JSON que puede citar)
METRICAS: tuple[tuple[str, re.Pattern[str], tuple[tuple[str, ...], ...]], ...] = (
    (
        "ACWR",
        re.compile(r"ACWR|ratio agudo[- :/]*cronico", re.I),
        (
            ("acwr", "ratio"),
            ("acwr", "aguda"),
            ("acwr", "cronica"),
            ("umbrales", "acwr_alto"),
            ("umbrales", "acwr_bajo"),
        ),
    ),
    (
        "Monotony",
        # Con acento: el modelo escribe "monotonia" en espanol correcto y
        # `monoton[iy]a?` no lo alcanzaba, asi que la metrica quedaba sin cubrir.
        re.compile(r"monoton[iíy]a?", re.I),
        (("monotony", "monotony"), ("umbrales", "monotony_alta")),
    ),
    ("Strain", re.compile(r"strain", re.I), (("monotony", "strain"),)),
    (
        "deriva cardiaca",
        re.compile(r"deriva card[ií]aca|decoupling", re.I),
        (
            ("deriva_cardiaca", "promedio_pct"),
            ("deriva_cardiaca", "maximo_pct"),
            ("deriva_cardiaca", "n_sesiones"),
            ("umbrales", "decoupling_alto_pct"),
        ),
    ),
    (
        "cadencia",
        re.compile(r"cadencia", re.I),
        (
            ("cadencia", "valor"),
            ("cadencia", "semana_anterior"),
            ("cadencia", "delta"),
            ("cadencia", "n_sesiones"),
        ),
    ),
    (
        "GCT",
        # "ground contact time" incluido: es como lo escribio el modelo en la
        # primera prueba real contra la API.
        re.compile(r"\bGCT\b|tiempo de contacto|ground contact( time)?", re.I),
        (
            ("gct", "valor"),
            ("gct", "semana_anterior"),
            ("gct", "delta"),
            ("gct", "n_sesiones"),
        ),
    ),
    (
        "oscilacion vertical",
        re.compile(r"oscilaci[oó]n vertical", re.I),
        (
            ("oscilacion_vertical", "valor"),
            ("oscilacion_vertical", "semana_anterior"),
            ("oscilacion_vertical", "delta"),
            ("oscilacion_vertical", "n_sesiones"),
        ),
    ),
    (
        "ratio vertical",
        re.compile(r"ratio vertical", re.I),
        (
            ("ratio_vertical", "valor"),
            ("ratio_vertical", "semana_anterior"),
            ("ratio_vertical", "delta"),
            ("ratio_vertical", "n_sesiones"),
        ),
    ),
    (
        "HRV",
        re.compile(r"\bHRV\b|variabilidad (?:de (?:la )?frecuencia )?card[ií]aca", re.I),
        (
            ("fatiga_descanso", "hrv", "valor"),
            ("fatiga_descanso", "hrv", "semana_anterior"),
            ("fatiga_descanso", "hrv", "delta"),
            ("fatiga_descanso", "hrv", "n_dias"),
            ("umbrales", "hrv_caida_ms"),
        ),
    ),
    (
        "HR de reposo",
        re.compile(r"(HR|pulso|frecuencia card[ií]aca) (en |de )?reposo", re.I),
        (
            ("fatiga_descanso", "hr_reposo", "valor"),
            ("fatiga_descanso", "hr_reposo", "semana_anterior"),
            ("fatiga_descanso", "hr_reposo", "delta"),
            ("fatiga_descanso", "hr_reposo", "n_dias"),
        ),
    ),
    (
        "sueno",
        re.compile(r"sue[nñ]o|\bdorm", re.I),
        (
            ("fatiga_descanso", "sueno_h", "valor"),
            ("fatiga_descanso", "sueno_h", "semana_anterior"),
            ("fatiga_descanso", "sueno_h", "delta"),
            ("fatiga_descanso", "sueno_h", "n_dias"),
            ("fatiga_descanso", "sueno_score", "valor"),
            ("fatiga_descanso", "sueno_score", "semana_anterior"),
            ("fatiga_descanso", "sueno_score", "delta"),
        ),
    ),
    (
        "readiness",
        re.compile(r"readiness|disponibilidad", re.I),
        (
            ("fatiga_descanso", "readiness", "valor"),
            ("fatiga_descanso", "readiness", "semana_anterior"),
            ("fatiga_descanso", "readiness", "delta"),
            ("fatiga_descanso", "readiness", "n_dias"),
            ("umbrales", "readiness_bajo"),
        ),
    ),
    (
        "Body Battery",
        re.compile(r"body battery", re.I),
        (
            ("fatiga_descanso", "body_battery", "valor"),
            ("fatiga_descanso", "body_battery", "semana_anterior"),
            ("fatiga_descanso", "body_battery", "delta"),
            ("fatiga_descanso", "body_battery", "n_dias"),
        ),
    ),
    (
        "adherencia",
        re.compile(r"adherencia", re.I),
        (
            ("adherencia", "pct_global"),
            ("adherencia", "sesiones_cumplidas"),
            ("adherencia", "sesiones_evaluables"),
        ),
    ),
    (
        "carga semanal",
        re.compile(r"carga semanal|carga de la semana", re.I),
        (("carga", "semanal"), ("monotony", "carga_semanal")),
    ),
)


def _valor_en(datos: Any, ruta: tuple[str, ...]) -> Any:
    """Camina la ruta. Si a mitad hay una lista, sigue por cada elemento.

    Hace falta para las series del mensual: `("acwr", "por_semana", "valor")`
    devuelve los cinco valores del mes. La serie completa VA en el prompt del
    mensual, asi que citar el minimo de un rango es legitimo y no puede
    reportarse como una cifra mal atribuida.
    """
    for i, clave in enumerate(ruta):
        if isinstance(datos, list):
            resto = ruta[i:]
            return [v for d in datos for v in [_valor_en(d, resto)] if v is not None]
        if not isinstance(datos, dict) or clave not in datos:
            return None
        datos = datos[clave]
    return datos


def _valores_legitimos(datos: dict[str, Any], rutas: tuple[tuple[str, ...], ...]) -> set[str]:
    """Formas aceptables de las cifras de una metrica.

    Se tolera el redondeo a UN decimal y nada mas. `verificar_cifras` acepta
    ademas el redondeo a entero, pero aca eso rompe la comprobacion: `round(0.8)`
    y `round(0.97)` valen los dos 1, asi que el Monotony 0.97 colaba como si
    fuera el umbral `acwr_bajo` 0.8, que es exactamente la confusion que esto
    tiene que detectar. Lo mismo con 1.5 y 1.72, que redondean los dos a 2.
    """
    salida: set[str] = set()
    for ruta in rutas:
        crudo = _valor_en(datos, ruta)
        for valor in crudo if isinstance(crudo, list) else [crudo]:
            if valor is None or isinstance(valor, bool) or not isinstance(valor, (int, float)):
                continue
            for forma in (float(valor), abs(float(valor))):
                salida.add(_norm(forma))
                salida.add(_norm(round(forma, 1)))
    return salida


def verificar_atribucion(
    texto: str,
    datos: dict[str, Any],
    metricas: tuple[tuple[str, "re.Pattern[str]", tuple[tuple[str, ...], ...]], ...] | None = None,
) -> list[str]:
    """Cifras que el texto atribuye a una metrica y no son de esa metrica.

    Es una senal mucho mas fuerte que la de `verificar_cifras`: aca hay una
    afirmacion concreta ("el ACWR es X") y un valor de referencia concreto con
    el que contrastarla.

    Tambien atrapa el caso de citar una metrica que el motor dejo en `null`: si
    el ACWR no se pudo calcular, cualquier numero pegado a la palabra ACWR esta
    mal, venga de donde venga.

    `metricas` permite pasar otra tabla de rutas para el mismo mecanismo: el
    reporte mensual tiene los mismos nombres de metrica en otras rutas del JSON
    (ver narrative/mensual.py). Por defecto, la tabla del reporte semanal.
    """
    metricas = metricas if metricas is not None else METRICAS
    # Posicion de cada nombre de metrica que aparezca en el texto.
    apariciones: list[tuple[int, int, int]] = []  # (inicio, fin, indice de metrica)
    for i, (_, patron, _) in enumerate(metricas):
        apariciones.extend((m.start(), m.end(), i) for m in patron.finditer(texto))

    problemas: list[str] = []
    vistos: set[tuple[int, str]] = set()
    for num in _RE_NUMERO.finditer(texto):
        # Un trozo de un tiempo o un ritmo ("5:00/km", "1:45:32") no es el
        # valor de ninguna metrica: en "a 5:00/km con FC 168" el 00 quedaba
        # pegado a FC. `verificar_cifras` sigue exigiendo que exista.
        if _es_parte_de_reloj(texto, num):
            continue
        duenno = _metrica_mas_cercana(texto, num, apariciones)
        if duenno is None:
            continue

        nombre, _, rutas = metricas[duenno]
        legitimos = _valores_legitimos(datos, rutas)
        n = _norm(num.group())
        if n in legitimos or _norm(round(float(n), 1)) in legitimos:
            continue
        if (duenno, n) in vistos:  # la misma confusion repetida no se reporta dos veces
            continue
        vistos.add((duenno, n))
        esperado = _valor_en(datos, rutas[0])
        problemas.append(
            f"{nombre}: el texto dice {num.group()} y el JSON trae "
            f"{'null' if esperado is None else esperado}"
        )
    return problemas


def _es_parte_de_reloj(texto: str, num: re.Match[str]) -> bool:
    """True si el numero va pegado a otro por ':' (no basta el ':' de "ACWR:1.3")."""
    i, j = num.start(), num.end()
    antes = i >= 2 and texto[i - 1] == ":" and texto[i - 2].isdigit()
    despues = j + 1 < len(texto) and texto[j] == ":" and texto[j + 1].isdigit()
    return antes or despues


def _metrica_mas_cercana(
    texto: str, num: re.Match[str], apariciones: list[tuple[int, int, int]]
) -> int | None:
    """Indice de la metrica a la que pertenece un numero, o None si no hay ninguna.

    Se elige la MAS CERCANA, mire hacia donde mire. Sin esto, en "Monotony 0.97
    y Strain 768.2" el 0.97 se le colgaba tambien a Strain, que lo tiene a tres
    caracteres por la izquierda, y se reportaba una confusion que no existe: el
    numero es del nombre que tiene pegado, no de cualquiera que ande cerca.
    """
    mejor: tuple[int, int] | None = None  # (distancia, indice)
    for inicio, fin, indice in apariciones:
        adelante = False
        if fin <= num.start():  # el nombre va delante del numero
            hueco = texto[fin : num.start()]
        elif num.end() <= inicio:  # el numero va delante del nombre
            hueco = texto[num.end() : inicio]
            adelante = True
        else:  # se solapan (un numero dentro del nombre): no aplica
            continue
        if not _hueco_valido(hueco, hacia_adelante=adelante):
            continue
        if mejor is None or len(hueco) < mejor[0]:
            mejor = (len(hueco), indice)
    return None if mejor is None else mejor[1]


# --------------------------------------------------------------------------
# Verificacion de direccion (subio/bajo, mejoro/empeoro)
# --------------------------------------------------------------------------
#
# Las dos comprobaciones de arriba miran numeros. Ninguna ve la palabra que va
# al lado: el 2026-11-02 la narrativa escribio "el ratio vertical mejoro 0.4
# puntos porcentuales a 12.7%" con un delta de +0.4, y en el ratio vertical
# mas alto es peor. Las cifras eran correctas; la afirmacion, al reves.
#
# Esto toma, para cada nombre de metrica con tendencia, la PRIMERA palabra de
# direccion que le sigue dentro de su clausula y la contrasta con el signo del
# `delta` del JSON y, si es un juicio (mejoro/empeoro), con `config.MEJOR_SI`.
# Solo mira hacia adelante ("el GCT subio"), que es como escribe el modelo; "subio
# el GCT" no se verifica.

# (nombre legible, como aparece en el texto, ruta del bloque con `delta`)
DIRECCIONES: tuple[tuple[str, re.Pattern[str], tuple[str, ...]], ...] = (
    ("cadencia", re.compile(r"cadencia", re.I), ("cadencia",)),
    (
        "GCT",
        re.compile(r"\bGCT\b|tiempo de contacto|ground contact( time)?", re.I),
        ("gct",),
    ),
    ("oscilacion vertical", re.compile(r"oscilaci[oó]n vertical", re.I), ("oscilacion_vertical",)),
    ("ratio vertical", re.compile(r"ratio vertical", re.I), ("ratio_vertical",)),
    (
        "HRV",
        re.compile(r"\bHRV\b|variabilidad (?:de (?:la )?frecuencia )?card[ií]aca", re.I),
        ("fatiga_descanso", "hrv"),
    ),
    (
        "HR de reposo",
        re.compile(r"(HR|pulso|frecuencia card[ií]aca) (en |de )?reposo", re.I),
        ("fatiga_descanso", "hr_reposo"),
    ),
    (
        "sleep score",
        re.compile(r"sleep score|(puntaje|puntuaci[oó]n) de(l)? sue[nñ]o", re.I),
        ("fatiga_descanso", "sueno_score"),
    ),
    ("sueno", re.compile(r"\bsue[nñ]o\b|horas de sue[nñ]o", re.I), ("fatiga_descanso", "sueno_h")),
    ("readiness", re.compile(r"readiness|disponibilidad", re.I), ("fatiga_descanso", "readiness")),
    ("Body Battery", re.compile(r"body battery", re.I), ("fatiga_descanso", "body_battery")),
)

# Sobre texto sin tildes (`_sin_tildes`). Solo formas que describen un cambio,
# no un nivel: "una HRV baja" es un nivel y no se toma; "bajo", "cayo" si.
_SUBE = (
    r"subio|subiendo|subida|subieron|aumento|aumentando|aumentaron|crecio|creciendo|"
    r"crecimiento|incremento|incrementando|se elevo|al alza|ascendio|mas alt[oa]"
)
_BAJA = (
    r"bajo|bajando|bajada|bajaron|cayo|cayendo|caida|disminuyo|disminuyendo|"
    r"disminucion|descendio|descenso|se redujo|reduccion|reduciendo|retrocedio|"
    r"a la baja|mas baj[oa]"
)
_MEJORA = r"mejoro|mejorando|mejora|mejoria|mas eficiente"
_EMPEORA = r"empeoro|empeorando|empeoramiento|deterioro|se deterioro|menos eficiente"
_RE_DIRECCION = re.compile(
    rf"\b(?:(?P<sube>{_SUBE})|(?P<baja>{_BAJA})|(?P<mejora>{_MEJORA})|(?P<empeora>{_EMPEORA}))\b"
)
# Fin de la clausula: punto que no es decimal, `;` o salto de linea.
_RE_FIN_CLAUSULA = re.compile(r"[;\n]|\.(?!\d)|(?<!\d)\.")
_VENTANA_DIRECCION = 60


def _sin_tildes(texto: str) -> str:
    """Minusculas sin tildes, caracter a caracter: las posiciones no cambian."""
    import unicodedata

    return "".join(unicodedata.normalize("NFD", c)[0] for c in texto.lower())


def _apariciones_sin_solape(
    texto: str, tabla: tuple[tuple[str, "re.Pattern[str]", Any], ...]
) -> list[tuple[int, int, int]]:
    """(inicio, fin, indice) de cada nombre, descartando los contenidos en otro.

    "puntaje de sueno" contiene "sueno": sin esto, la palabra que le sigue se
    contrastaria tambien contra las horas de sueno.
    """
    todas = [
        (m.start(), m.end(), i)
        for i, (_, patron, _) in enumerate(tabla)
        for m in patron.finditer(texto)
    ]
    return sorted(
        a for a in todas
        if not any(
            b is not a and b[0] <= a[0] and a[1] <= b[1] and (b[1] - b[0]) > (a[1] - a[0])
            for b in todas
        )
    )


def verificar_direccion(
    texto: str,
    datos: dict[str, Any],
    tabla: tuple[tuple[str, "re.Pattern[str]", tuple[str, ...]], ...] | None = None,
) -> list[str]:
    """Afirmaciones de direccion que contradicen el `delta` del JSON."""
    tabla = tabla if tabla is not None else DIRECCIONES
    plano = _sin_tildes(texto)
    apariciones = _apariciones_sin_solape(texto, tabla)
    problemas: list[str] = []
    vistos: set[tuple[int, str]] = set()
    for k, (inicio, fin, indice) in enumerate(apariciones):
        nombre, _, ruta = tabla[indice]
        bloque = _valor_en(datos, ruta)
        if not isinstance(bloque, dict):
            continue
        # La clausula termina en el fin de frase, en el siguiente nombre de
        # metrica o en una conjuncion: lo que viene despues habla de otra cosa.
        limite = min(len(texto), fin + _VENTANA_DIRECCION)
        if k + 1 < len(apariciones):
            limite = min(limite, apariciones[k + 1][0])
        trozo = plano[fin:limite]
        for corte in (_RE_FIN_CLAUSULA.search(trozo), _RE_CONJUNCION.search(trozo)):
            if corte:
                trozo = trozo[: corte.start()]
        m = _RE_DIRECCION.search(trozo)
        if not m:
            continue
        if re.search(r"\b(no|sin|ni)\s+(se\s+)?$", trozo[: m.start()]):
            continue  # "no bajo", "sin mejora": no es una afirmacion de direccion
        palabra = texto[fin + m.start() : fin + m.end()]
        tipo = m.lastgroup
        delta = bloque.get("delta")
        mejor = config.MEJOR_SI.get(ruta[-1])
        error = ""
        if not isinstance(delta, (int, float)) or isinstance(delta, bool):
            error = "pero no hay periodo anterior con que comparar (delta null)"
        elif tipo in ("sube", "baja"):
            if (tipo == "sube") != (delta > 0) or delta == 0:
                error = f"pero el delta es {delta:+g}"
        elif mejor is None:
            error = (
                f"pero el delta es {delta:+g} y esta metrica no tiene un sentido "
                "fijo de mejor o peor: solo se puede decir si subio o bajo"
            )
        else:
            mejoro = (delta < 0) if mejor == "menor" else (delta > 0)
            if delta == 0 or (tipo == "mejora") != mejoro:
                error = f"pero el delta es {delta:+g} y {mejor} es mejor"
        if error and (indice, tipo) not in vistos:
            vistos.add((indice, tipo))
            problemas.append(f"{nombre}: el texto dice '{palabra}' {error}")
    return problemas


# --------------------------------------------------------------------------
# Verificacion de conteos de sesiones
# --------------------------------------------------------------------------
#
# "cuatro sesiones" no tiene digitos y ninguna comprobacion de cifras lo ve. El
# 2026-11-02 la narrativa dijo "20.17 km de running en cuatro sesiones" con tres
# corridas: el 4 eran las sesiones PLANIFICADAS (adherencia), una de ellas sin
# hacer. Cada conteo se contrasta contra el del tema de su clausula; si la
# clausula no deja claro de que habla, no se verifica (mejor callar que
# reportar una confusion que no existe).

_NUMEROS_PALABRA = {
    "un": 1, "una": 1, "uno": 1, "dos": 2, "tres": 3, "cuatro": 4, "cinco": 5,
    "seis": 6, "siete": 7, "ocho": 8, "nueve": 9, "diez": 10, "once": 11,
    "doce": 12, "trece": 13, "catorce": 14,
}
_RE_CONTEO = re.compile(
    r"\b(?P<n>\d+|" + "|".join(_NUMEROS_PALABRA) + r")\s+"
    r"(?P<que>sesion(?:es)?|corridas?|salidas?|entrenamientos?)\b"
)
_RE_FIN_FRASE_CORTA = re.compile(r"[;:,\n]|\.(?!\d)|(?<!\d)\.")

# (tema, patron sobre la clausula sin tildes, rutas legitimas). Gana el primero.
_TEMAS_CONTEO: tuple[tuple[str, "re.Pattern[str]", tuple[tuple[str, ...], ...]], ...] = (
    (
        "fuerza",
        re.compile(r"fuerza"),
        (("adherencia", "fuerza", "planificadas"), ("adherencia", "fuerza", "cumplidas")),
    ),
    ("otro deporte", re.compile(r"bici|ciclismo|rodillo|natacion|en sala"), ()),
    (
        "tecnica",
        re.compile(r"cadencia|gct|contacto|oscilacion|ratio vertical"),
        (
            ("cadencia", "n_sesiones"), ("gct", "n_sesiones"),
            ("oscilacion_vertical", "n_sesiones"), ("ratio_vertical", "n_sesiones"),
        ),
    ),
    (
        "deriva cardiaca",
        re.compile(r"deriva|decoupling|\blarga"),
        (("deriva_cardiaca", "n_sesiones"),),
    ),
    (
        "adherencia",
        re.compile(
            r"planific|evaluab|cumpl|adherencia|prescrit|faltante|pendiente|"
            r"no registrad|no realizad|sin hacer|del plan"
        ),
        (("adherencia", "sesiones_evaluables"), ("adherencia", "sesiones_cumplidas")),
    ),
    (
        "sesiones de running",
        re.compile(r"running|corrid|correr|trote|\bkm\b|kilometr|rodaje"),
        (("volumen", "sesiones_running"), ("actividad_sin_plan", "running", "sesiones")),
    ),
)


def verificar_conteo_sesiones(texto: str, datos: dict[str, Any]) -> list[str]:
    """Conteos de sesiones ("cuatro sesiones") que no son los del tema del que hablan."""
    plano = _sin_tildes(texto)
    problemas: list[str] = []
    for m in _RE_CONTEO.finditer(plano):
        bruto = m.group("n")
        n = int(bruto) if bruto.isdigit() else _NUMEROS_PALABRA[bruto]
        # Clausula: del separador anterior al siguiente.
        previos = list(_RE_FIN_FRASE_CORTA.finditer(plano, 0, m.start()))
        ini = previos[-1].end() if previos else 0
        sig = _RE_FIN_FRASE_CORTA.search(plano, m.end())
        clausula = plano[ini : sig.start() if sig else len(plano)]
        if m.group("que").startswith("corrida") and not any(
            p.search(clausula) for _, p, _ in _TEMAS_CONTEO[:-1]
        ):
            clausula += " corrida"
        tema = next(((t, r) for t, p, r in _TEMAS_CONTEO if p.search(clausula)), None)
        if tema is None or not tema[1]:
            continue
        nombre, rutas = tema
        legitimos: set[int] = set()
        for ruta in rutas:
            v = _valor_en(datos, ruta)
            if isinstance(v, int) and not isinstance(v, bool):
                legitimos.add(v)
        if nombre == "adherencia" and len(legitimos) == 2:
            # "una sesion faltante" = evaluables - cumplidas.
            legitimos.add(max(legitimos) - min(legitimos))
        if not legitimos or n in legitimos:
            continue
        problemas.append(
            f"{nombre}: el texto dice '{texto[m.start():m.end()]}' y el JSON trae "
            f"{' o '.join(str(v) for v in sorted(legitimos))}"
        )
    return problemas


def verificar_cifras(texto: str, datos: dict[str, Any]) -> list[str]:
    """Numeros del texto que no aparecen en el JSON.

    Tolera el redondeo a un decimal: si el modelo dice 1.7 y el JSON trae 1.72, se
    acepta. Lo que se busca es la cifra directamente inventada.
    """
    presentes = _numeros_del_json(datos)
    redondeados = set()
    for p in presentes:
        try:
            redondeados.add(_norm(round(float(p), 1)))
            redondeados.add(_norm(round(float(p))))
        except ValueError:
            continue
    conocidos = presentes | redondeados

    sospechosos: list[str] = []
    for bruto in _RE_NUMERO.findall(texto):
        n = _norm(bruto)
        if n in conocidos:
            continue
        try:
            f = float(n)
        except ValueError:
            continue
        if _norm(round(f, 1)) in conocidos or _norm(round(f)) in conocidos:
            continue
        sospechosos.append(bruto)
    return sospechosos


# --------------------------------------------------------------------------
# Llamada
# --------------------------------------------------------------------------


def _cliente(api_key: str):
    # Import perezoso: el resto del sistema no debe depender del SDK ni de que
    # haya API key configurada.
    import anthropic

    return anthropic.Anthropic(api_key=api_key, timeout=TIMEOUT_S, max_retries=REINTENTOS)


def _truncada(respuesta: Any) -> bool:
    """El modelo se quedo sin `max_tokens`: el texto (si hay) esta cortado.

    Con pensamiento activo el presupuesto se puede ir entero en pensar. Un
    texto cortado no se envia como si estuviera completo: se descarta y la
    corrida cae en la ruta de "sin narrativa".
    """
    return getattr(respuesta, "stop_reason", "") == "max_tokens"


def _opciones(effort: str) -> dict[str, Any]:
    """Parametros extra de la llamada. `effort` vacio no se envia (Haiku 4.5 da 400)."""
    return {"output_config": {"effort": effort}} if effort else {}


def _texto_de(respuesta: Any) -> str:
    partes = [b.text for b in respuesta.content if getattr(b, "type", "") == "text"]
    return "\n".join(p.strip() for p in partes if p).strip()


def redactar(
    datos: dict[str, Any],
    cliente: Any = None,
    modelo: str | None = None,
    api_key: str | None = None,
) -> Narrativa:
    """Pide el resumen a Claude. Nunca lanza: ante cualquier fallo devuelve texto=None."""
    modelo = modelo or config.ANTHROPIC_MODEL
    clave = api_key if api_key is not None else config.ANTHROPIC_API_KEY

    # La serie de 16 semanas queda fuera del prompt a proposito: cualquier cosa
    # que el modelo dijera sobre ella ("tercera semana consecutiva subiendo")
    # seria una conclusion derivada, no una cifra del motor de calculo, y la
    # verificacion posterior solo sabe comprobar numeros. El grafico se dibuja
    # en codigo, que para eso no necesita narrador.
    datos = {k: v for k, v in datos.items() if k != "volumen_historico"}

    if cliente is None:
        if not clave:
            log.warning("sin ANTHROPIC_API_KEY: el reporte se envia sin narrativa")
            return Narrativa(texto=None, modelo=modelo, error="ANTHROPIC_API_KEY sin configurar")
        try:
            cliente = _cliente(clave)
        except ImportError as exc:
            return Narrativa(texto=None, modelo=modelo, error=f"SDK anthropic no instalado: {exc}")

    cuerpo = INSTRUCCION + json.dumps(datos, ensure_ascii=False, indent=1)

    try:
        respuesta = cliente.messages.create(
            model=modelo,
            max_tokens=MAX_TOKENS,
            system=SISTEMA,
            messages=[{"role": "user", "content": cuerpo}],
            **_opciones(config.ANTHROPIC_EFFORT),
        )
    except Exception as exc:  # incluye errores del SDK, red y timeouts
        log.error("fallo la llamada a la API de Claude: %s: %s", type(exc).__name__, exc)
        return Narrativa(texto=None, modelo=modelo, error=f"{type(exc).__name__}: {exc}")

    if getattr(respuesta, "stop_reason", "") == "refusal":
        detalle = getattr(respuesta, "stop_details", None)
        motivo = getattr(detalle, "category", "") if detalle else ""
        log.warning("el modelo declino redactar (%s)", motivo)
        return Narrativa(texto=None, modelo=modelo, error=f"refusal: {motivo}")

    if _truncada(respuesta):
        log.warning("la narrativa semanal se corto por max_tokens (%d)", MAX_TOKENS)
        return Narrativa(texto=None, modelo=modelo, error="respuesta truncada por max_tokens")

    texto = _texto_de(respuesta)
    if not texto:
        return Narrativa(texto=None, modelo=modelo, error="respuesta vacia")

    uso = getattr(respuesta, "usage", None)
    sospechosos = verificar_cifras(texto, datos)
    if sospechosos:
        # No se descarta la narrativa (un falso positivo dejaria el reporte mudo),
        # pero queda en el log y en el JSON para poder auditarlo.
        log.warning("la narrativa trae cifras que no estan en el JSON: %s", sospechosos)

    mal_atribuidas = verificar_atribucion(texto, datos)
    if mal_atribuidas:
        # Mas grave que lo anterior: no es una cifra que no se pueda ubicar, es
        # una cifra presentada como algo que no es. Tampoco se descarta el texto
        # —el reporte tiene que llegar— pero sube a `avisos_datos` para que el
        # atleta sepa que no se fie de ese numero.
        log.error("la narrativa atribuye mal una cifra: %s", mal_atribuidas)

    direcciones = verificar_direccion(texto, datos)
    conteos = verificar_conteo_sesiones(texto, datos)
    if direcciones or conteos:
        log.error("la narrativa contradice al JSON: %s", direcciones + conteos)

    return Narrativa(
        texto=texto,
        modelo=getattr(respuesta, "model", modelo),
        tokens_entrada=getattr(uso, "input_tokens", 0) or 0,
        tokens_salida=getattr(uso, "output_tokens", 0) or 0,
        numeros_no_verificados=sospechosos,
        cifras_mal_atribuidas=mal_atribuidas,
        direcciones_erroneas=direcciones,
        conteos_erroneos=conteos,
    )
