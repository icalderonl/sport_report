"""Sesiones no hechas emparejadas con corridas hechas en un dia de descanso."""
from __future__ import annotations

from sport_report.engine import adherencia
from sport_report.plan.grammar import parse_plan
from sport_report.telegram import formato
from tests.test_engine import _adh, sesion
from tests.test_grammar import PLAN_SPEC

# PLAN_SPEC: L rest, M easy 8km, W fuerza, J series 8.6km, V prog 10km,
# S rest, D long 16km.


def test_sesion_atrasada_al_descanso_cuenta_como_cumplida():
    # D (long 16km) no se hizo; el sabado (descanso) se corrieron 16km.
    r = _adh([sesion(1, distancia_km=8.0), sesion(5, distancia_km=16.0)])
    dom, sab = r.dias[6], r.dias[5]
    assert dom.estado == adherencia.CUMPLIDA
    assert (dom.real, dom.pct, dom.movida_a) == (16.0, 100.0, "S")
    assert dom.actividades == ("1005",)
    assert "hecha el sabado" in dom.nota
    assert sab.estado == adherencia.DESCANSO_ROTO
    assert sab.movida_desde == "D"
    assert r.no_planificadas == ()
    assert r.movidas == (("D", "S"),)
    # Evaluables M J V D; cumplidas M y D.
    assert (r.sesiones_evaluables, r.sesiones_cumplidas) == (4, 2)


def test_sesion_adelantada_al_descanso():
    # M (easy 8km) no se hizo; el lunes (descanso) se corrieron 8.3km.
    r = _adh([sesion(0, distancia_km=8.3)])
    assert r.dias[1].movida_a == "L" and r.dias[1].estado == adherencia.CUMPLIDA
    assert r.dias[0].movida_desde == "M"
    assert r.movidas == (("M", "L"),)


def test_si_no_coincide_no_se_empareja():
    # 5km en el descanso no son los 16km de la larga.
    r = _adh([sesion(5, distancia_km=5.0)])
    assert r.dias[6].estado == adherencia.SIN_SESION
    assert r.dias[5].movida_desde is None
    assert r.no_planificadas == ("S",)
    assert r.movidas == ()


def test_solo_se_empareja_lo_que_calza():
    # Lunes 8km (calza con M) y sabado 16km (calza con D): dos pares distintos.
    r = _adh([sesion(0, distancia_km=8.0), sesion(5, distancia_km=16.0)])
    assert r.movidas == (("M", "L"), ("D", "S"))
    # Un solo descanso con 15km: M (8km) esta mas cerca pero queda fuera de la
    # banda; la unica que calza es D (16km).
    r = _adh([sesion(0, distancia_km=15.0)])
    assert r.movidas == (("D", "L"),)
    assert r.dias[1].estado == adherencia.SIN_SESION


def test_cada_dia_se_usa_una_vez():
    plan = parse_plan(PLAN_SPEC.replace("V: prog 10km estructura=3km@6:00+3km@5:30+4km@5:00", "V: easy 8km"))
    r = _adh([sesion(5, distancia_km=8.0)], plan=plan)
    # M y V piden 8km; el sabado solo cubre una: la del dia mas cercano (V).
    assert r.movidas == (("V", "S"),)
    assert r.dias[1].estado == adherencia.SIN_SESION


def test_otros_deportes_no_se_emparejan():
    r = _adh([sesion(5, tipo="Ride", distancia_km=16.0)])
    assert r.movidas == ()


def test_semana_en_curso_no_empareja_con_dias_pendientes():
    from datetime import timedelta

    from tests.test_engine import LUNES, SEMANA

    plan = parse_plan(PLAN_SPEC)
    # Hoy es lunes: corrio 8km en su descanso, pero el martes aun no llega.
    r = adherencia.calcular(plan, SEMANA, [sesion(0, distancia_km=8.0)], hasta=LUNES)
    assert r.movidas == ()
    assert r.dias[1].estado == adherencia.PENDIENTE
    r = adherencia.calcular(plan, SEMANA, [sesion(0, distancia_km=8.0)], hasta=LUNES + timedelta(days=2))
    assert r.movidas == (("M", "L"),)


def test_json_y_formato():
    r = _adh([sesion(1, distancia_km=8.0), sesion(5, distancia_km=16.0)])
    j = r.to_json()
    assert j["movidas"] == [{"planificada": "D", "hecha": "S"}]
    dom, sab = j["dias"][6], j["dias"][5]
    assert formato._linea_dia(dom) == "[OK] dom  long 16km -> 16km (100%) el sab"
    assert formato._linea_dia(sab) == "[<>] sab  sesion del dom hecha aca"
