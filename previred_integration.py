"""Generación de archivo TXT Previred (formato estándar 105 campos, separador ;)."""
from __future__ import annotations

import json
import os
import re
import unicodedata
from decimal import Decimal, ROUND_HALF_UP


# Códigos AFP según Tabla N°10 Previred
CODIGOS_AFP = {
    'cuprum': '03',
    'habitat': '05',
    'provida': '08',
    'planvital': '29',
    'capital': '33',
    'modelo': '34',
    'uno': '35',
}

# Códigos institución de salud según Tabla N°16 Previred
CODIGOS_SALUD = {
    'banmedica': '01',
    'banmédica': '01',
    'consalud': '02',
    'vidatres': '03',
    'vida tres': '03',
    'colmena': '04',
    'cruz blanca': '05',
    'fonasa': '07',
    'nueva masvida': '10',
    'masvida': '10',
    'isalud': '11',
    'fundacion': '12',
    'fundación': '12',
    'cruz del norte': '25',
    'esencial': '28',
}

NUM_CAMPOS = 105

# La empresa no está adherida a una mutual: con días trabajados Previred exige
# renta imponible y cotización al ISL. 0,90% Ley 16.744 + 0,03% SANNA.
# Si el ISL informa una tasa adicional diferenciada, se suma en TASA_ISL_ADICIONAL.
TASA_ISL_BASICA = Decimal('0.0090')
TASA_ISL_SANNA = Decimal('0.0003')
TASA_ISL_ADICIONAL = Decimal('0')


def _normalizar(texto: str) -> str:
    s = unicodedata.normalize('NFKD', str(texto or ''))
    return ''.join(c for c in s if not unicodedata.combining(c)).lower().strip()


def _split_rut(rut: str) -> tuple[str, str]:
    limpio = re.sub(r'[\s.]', '', str(rut or '')).upper()
    if '-' in limpio:
        cuerpo, dv = limpio.rsplit('-', 1)
    elif len(limpio) > 1:
        cuerpo, dv = limpio[:-1], limpio[-1]
    else:
        cuerpo, dv = limpio, ''
    cuerpo = re.sub(r'\D', '', cuerpo)
    return cuerpo, dv[:1]


def _campo_num(valor: int | float | None) -> str:
    if valor is None:
        return '0'
    try:
        return str(int(round(float(valor))))
    except (TypeError, ValueError):
        return '0'


def _campo_uf(valor: float) -> str:
    """UF del plan Isapre con coma decimal, sin ceros a la derecha (ej. 6,763)."""
    cuantia = Decimal(str(valor)).quantize(Decimal('0.0001'), rounding=ROUND_HALF_UP)
    texto = f'{cuantia:.4f}'.rstrip('0').rstrip('.')
    return texto.replace('.', ',')


def _cesantia_calza(
    base: int, ces_trab: int, tasa_trab: Decimal, ces_emp: int, tasa_emp: Decimal,
) -> bool:
    if base <= 0:
        return False
    if ces_emp > 0 and tasa_emp > 0 and _pesos_tasa(base, tasa_emp) != ces_emp:
        return False
    if ces_trab > 0 and tasa_trab > 0 and _pesos_tasa(base, tasa_trab) != ces_trab:
        return False
    return ces_emp > 0 or ces_trab > 0


def _pesos_tasa(base: int, tasa: Decimal) -> int:
    return int((Decimal(int(base)) * tasa).quantize(Decimal('1'), rounding=ROUND_HALF_UP))


def _tasa_porcentaje(valor) -> Decimal:
    try:
        return (Decimal(str(valor)) / Decimal('100')).quantize(Decimal('0.0001'))
    except Exception:
        return Decimal('0')


def _cotizacion_isl(imponible: int) -> int:
    return _pesos_tasa(imponible, TASA_ISL_BASICA + TASA_ISL_SANNA + TASA_ISL_ADICIONAL)


def _base_cesantia(
    ces_trab: int, tasa_trab: Decimal, ces_emp: int, tasa_emp: Decimal,
) -> int:
    """Renta imponible que reproduce la cotización de cesantía ya calculada."""
    if ces_emp > 0 and tasa_emp > 0:
        monto_ref, tasa_ref = ces_emp, tasa_emp
    elif ces_trab > 0 and tasa_trab > 0:
        monto_ref, tasa_ref = ces_trab, tasa_trab
    else:
        return 0
    aprox = int((Decimal(monto_ref) / tasa_ref).quantize(Decimal('1'), rounding=ROUND_HALF_UP))
    for delta in range(0, 500):
        candidatos = (aprox,) if delta == 0 else (aprox - delta, aprox + delta)
        for cand in candidatos:
            if cand < 0:
                continue
            if tasa_emp > 0 and ces_emp > 0 and _pesos_tasa(cand, tasa_emp) != ces_emp:
                continue
            if tasa_trab > 0 and ces_trab > 0 and ces_trab > _pesos_tasa(cand, tasa_trab):
                continue
            return cand
    return max(aprox, 0)


def _campo_alfa(valor: str | None, max_len: int = 30) -> str:
    texto = str(valor or '').strip()
    for a, b in (
        ('á', 'a'), ('é', 'e'), ('í', 'i'), ('ó', 'o'), ('ú', 'u'),
        ('Á', 'A'), ('É', 'E'), ('Í', 'I'), ('Ó', 'O'), ('Ú', 'U'),
        ('ñ', 'n'), ('Ñ', 'N'), ('ü', 'u'), ('Ü', 'U'),
    ):
        texto = texto.replace(a, b)
    return texto[:max_len]


def _periodo_mmaaaa(mes: int, anio: int) -> str:
    return f'{mes:02d}{anio}'


def _codigo_afp(nombre: str) -> str:
    clave = _normalizar(nombre)
    for patron, codigo in CODIGOS_AFP.items():
        if patron in clave:
            return codigo
    return '00'


def _codigo_salud(trabajador) -> str:
    sistema = _normalizar(getattr(trabajador, 'sistema_salud', '') or '')
    if sistema == 'fonasa':
        return '07'
    nombre = _normalizar(getattr(trabajador, 'nombre_isapre', '') or '')
    for patron, codigo in CODIGOS_SALUD.items():
        if patron in nombre:
            return codigo
    return '00'


def _detalle_liquidacion(liq) -> dict:
    if liq.detalle_calculo:
        try:
            return json.loads(liq.detalle_calculo)
        except Exception:
            pass
    return {}


def _linea_trabajador(liq, mes: int, anio: int) -> str:
    """Construye una línea de 105 campos para un trabajador."""
    t = liq.trabajador_rel
    if not t:
        return ''

    det = _detalle_liquidacion(liq)
    rut_cuerpo, rut_dv = _split_rut(t.rut)
    periodo = _periodo_mmaaaa(mes, anio)
    dias = int(liq.dias_trabajados or det.get('dias_trabajados') or 0)
    imponible = int(round(float(
        det.get('base_imponible')
        or liq.total_imponible
        or det.get('total_imponible')
        or 0
    )))
    cotiz_afp = int(round(float(det.get('descuento_afp') or imponible * 0.11)))
    cotiz_salud_7 = int(round(float(det.get('descuento_salud_cotizacion') or 0)))
    cotiz_adicional = int(round(float(det.get('descuento_adicional_salud') or 0)))
    aportes = det.get('aportes_empleador')
    from common import _calcular_aportes_empleador
    aportes_vigentes = _calcular_aportes_empleador(imponible, mes, anio)
    if not isinstance(aportes, dict) or 'total' not in aportes:
        aportes = aportes_vigentes
    cotiz_adicional_afp = int(round(float(aportes.get('cotizacion_adicional_afp') or 0)))
    # SIS y expectativa de vida se recalculan con la tasa del período. El
    # detalle guardado puede traer el reparto anterior (1,78% / 0,72%).
    cotiz_sis = int(aportes_vigentes['sis'])
    cotiz_ev = int(aportes_vigentes['expectativa_vida'])
    cotiz_crp = int(round(float(aportes.get('rentabilidad_protegida') or 0)))
    ces_trab = int(round(float(det.get('descuento_cesantia') or 0)))
    ces_emp = int(round(float(aportes.get('cesantia') or 0)))
    tasa_ces_trab = _tasa_porcentaje(det.get('cesantia_pct') or 0)
    tasa_ces_emp = _tasa_porcentaje(aportes.get('cesantia_pct') or 0)
    if not tasa_ces_trab and ces_trab:
        tasa_ces_trab = Decimal('0.006')
    if not tasa_ces_emp and ces_emp:
        tasa_ces_emp = Decimal('0.03') if not ces_trab else Decimal('0.024')
    base_ces = int(round(float(det.get('base_cesantia') or 0)))
    if not base_ces and (ces_trab or ces_emp):
        if _cesantia_calza(imponible, ces_trab, tasa_ces_trab, ces_emp, tasa_ces_emp):
            base_ces = imponible
        else:
            base_ces = _base_cesantia(ces_trab, tasa_ces_trab, ces_emp, tasa_ces_emp)
    plan_uf = float(det.get('valor_plan_uf') or t.valor_plan_isapre_uf or 0)
    es_isapre = _normalizar(t.sistema_salud) == 'isapre'
    cod_salud = _codigo_salud(t)
    es_fonasa = cod_salud == '07'

    sexo = _normalizar(getattr(t, 'sexo', '') or '')
    nacionalidad = _normalizar(getattr(t, 'nacionalidad', '') or '')
    campos: list[str] = ['0'] * NUM_CAMPOS
    # Alfanuméricos que el archivo aceptado deja vacíos, y códigos en dos dígitos.
    for i in (15, 16, 45, 50, 51, 52, 53, 57, 66, 75, 85, 98, 103, 104):
        campos[i] = ''
    campos[40] = '1'  # Campo 41: número de contrato APVI, como en la nómina aceptada
    campos[55] = '01/01/1900'  # Campo 56
    campos[56] = '01/01/1900'  # Campo 57
    campos[60] = '1'  # Campo 61: un período
    campos[82] = '00'  # Campo 83: sin CCAF
    campos[95] = '00'  # Campo 96: sin mutual, cotiza en el ISL

    # 1- Datos del trabajador (campos 1-25)
    campos[0] = rut_cuerpo or '0'
    campos[1] = _campo_alfa(rut_dv, 1)
    campos[2] = _campo_alfa(t.apellido_paterno)
    campos[3] = _campo_alfa(t.apellido_materno or '')
    campos[4] = _campo_alfa(t.nombres)
    campos[5] = 'F' if sexo.startswith('f') else 'M'
    campos[6] = '1' if nacionalidad in ('1', 'extranjero', 'extranjera') else '0'
    campos[7] = '1'  # remuneraciones del mes
    campos[8] = periodo
    campos[9] = '0'  # período hasta
    campos[10] = 'AFP'
    campos[11] = '0'  # activo
    campos[12] = _campo_num(dias)
    campos[13] = '00'  # línea principal
    campos[14] = '0'  # sin movimiento de personal
    campos[17] = 'D'  # sin derecho asignación familiar
    campos[24] = 'N'  # sin subsidio trabajador joven

    # 2- Datos AFP (26-39)
    campos[25] = _codigo_afp(t.afp)
    campos[26] = _campo_num(imponible)
    # Campo 28: 10% + comisión AFP + 0,10% adicional de cargo del empleador
    campos[27] = _campo_num(cotiz_afp + cotiz_adicional_afp)
    # Campo 29: SIS (desde ago-2026 lo recauda el Seguro Social Previsional)
    campos[28] = _campo_num(cotiz_sis)

    # 6- IPS / ISL / Fonasa (62-74)
    if es_fonasa:
        campos[69] = _campo_num(cotiz_salud_7 or int(round(imponible * 0.07)))
    if dias > 0 and imponible > 0:
        campos[63] = _campo_num(imponible)  # Campo 64: renta imponible ISL
        campos[70] = _campo_num(_cotizacion_isl(imponible))  # Campo 71

    # 7- Salud / Isapre (75-82)
    campos[74] = cod_salud
    if es_isapre:
        campos[76] = _campo_num(imponible)
        campos[77] = '2' if plan_uf > 0 else '1'  # 2 = UF, 1 = pesos
        if plan_uf > 0:
            campos[78] = _campo_uf(plan_uf)
        else:
            campos[78] = _campo_num(cotiz_salud_7 + cotiz_adicional)
        campos[79] = _campo_num(cotiz_salud_7 or int(round(imponible * 0.07)))
        campos[80] = _campo_num(cotiz_adicional)
    else:
        for i in range(76, 81):
            campos[i] = '0'

    # 8-12 Jornada, cotizaciones del empleador y cesantía
    campos[92] = '1'  # Campo 93: jornada completa
    campos[93] = _campo_num(cotiz_ev)  # Campo 94: Expectativa de vida
    campos[94] = _campo_num(cotiz_crp)  # Campo 95: Rentabilidad Protegida
    if base_ces or ces_trab or ces_emp:
        campos[99] = _campo_num(base_ces)  # Campo 100: renta imponible cesantía
        campos[100] = _campo_num(ces_trab)  # Campo 101: aporte trabajador
        campos[101] = _campo_num(ces_emp)  # Campo 102: aporte empleador

    return ';'.join(campos)


class PreviredFileGenerator:
    """Genera archivo TXT de nómina para carga en Previred (105 campos, separador ;)."""

    def __init__(self, empresa_rut: str | None = None):
        self.empresa_rut = empresa_rut or os.environ.get(
            'SII_RUT_EMISOR',
            os.environ.get('EMPRESA_RUT', '77748415-K'),
        )

    def generar_txt(self, mes: int, anio: int, liquidaciones: list) -> str:
        """Arma el contenido TXT a partir de liquidaciones ya consultadas."""
        if not (1 <= mes <= 12):
            raise ValueError('mes debe estar entre 1 y 12')
        if anio < 2000:
            raise ValueError('anio inválido')

        liquidaciones = sorted(liquidaciones, key=lambda l: (
            l.trabajador_rel.apellido_paterno if l.trabajador_rel else '',
            l.trabajador_rel.nombres if l.trabajador_rel else '',
        ))

        if not liquidaciones:
            raise ValueError(f'No hay liquidaciones para {mes:02d}/{anio}')

        lineas = []
        for liq in liquidaciones:
            if liq.dias_trabajados <= 0:
                continue
            linea = _linea_trabajador(liq, mes, anio)
            if linea:
                lineas.append(linea)

        if not lineas:
            raise ValueError(f'No hay trabajadores con días trabajados en {mes:02d}/{anio}')

        return '\r\n'.join(lineas) + '\r\n'

    def nombre_archivo(self, mes: int, anio: int) -> str:
        """Nombre sugerido: rutempleadorDV_mmaaaa.txt"""
        cuerpo, dv = _split_rut(self.empresa_rut)
        return f'{cuerpo}{dv}_{mes:02d}{anio}.txt'
