import json
import unicodedata
from datetime import date
from io import BytesIO

from html import escape

from flask import Blueprint, current_app, jsonify, request, send_file, abort
from sqlalchemy import extract

from bootstrap import (
    cuentas_remuneracion as _cuentas_remuneracion,
    uf_hoy as _uf_hoy,
    _obtener_uf_para_fecha,
    _obtener_utm_periodo,
    TIPOS_CONTRATO,
    SISTEMAS_SALUD,
    AFPS,
)
from common import *
from extensions import db
from models import Cuenta, Liquidacion, Movimiento, Trabajador
from pdf_liquidaciones import MESES_ES, generar_pdf_liquidacion, generar_pdf_planilla
from previred_integration import PreviredFileGenerator
from services.notificaciones_gestion import enviar_correo, smtp_disponible

bp = Blueprint('rrhh', __name__)


@bp.before_request
def _rrhh_requiere_admin():
    """Lista de personal (GET) abierta para asignaciones; resto solo admin."""
    if request.method == 'OPTIONS':
        return None
    if request.path == '/api/personal' and request.method == 'GET':
        return None
    if request.method == 'GET' and request.path.rstrip('/').endswith('/foto'):
        return None
    if request.method == 'GET' and request.path.rstrip('/').endswith('/firma'):
        return None
    if not _es_admin():
        return jsonify({'error': 'Acceso restringido a administradores'}), 403
    return None

@bp.route('/api/personal/costos-hh', methods=['PUT'])
def actualizar_costos_hh():
    """Actualiza factor_overhead y/o costo_hh_manual de uno o varios trabajadores."""
    try:
        eid, err = _requiere_empresa()
        if err:
            return err
        data = request.json
        if data is None:
            return jsonify({'error': 'Body JSON requerido'}), 400
        items = data if isinstance(data, list) else [data]
        if not items:
            return jsonify({'error': 'Lista vacía'}), 400

        actualizados = []
        for item in items:
            if not isinstance(item, dict):
                return jsonify({'error': 'Cada ítem debe ser un objeto'}), 400
            tid = item.get('trabajador_id')
            if tid is None:
                return jsonify({'error': 'trabajador_id requerido en cada ítem'}), 400
            trabajador = Trabajador.query.filter_by(empresa_id=eid, id=int(tid)).first()
            if not trabajador:
                return jsonify({'error': f'Trabajador {tid} no encontrado'}), 404
            if 'factor_overhead' in item:
                try:
                    factor = float(item['factor_overhead'])
                except (TypeError, ValueError):
                    return jsonify({'error': 'factor_overhead inválido'}), 400
                if factor <= 0:
                    return jsonify({'error': 'factor_overhead debe ser mayor a 0'}), 400
                trabajador.factor_overhead = factor
            if 'costo_hh_manual' in item:
                raw = item['costo_hh_manual']
                if raw is None or raw == '':
                    trabajador.costo_hh_manual = None
                else:
                    try:
                        manual = float(raw)
                    except (TypeError, ValueError):
                        return jsonify({'error': 'costo_hh_manual inválido'}), 400
                    if manual < 0:
                        return jsonify({'error': 'costo_hh_manual no puede ser negativo'}), 400
                    trabajador.costo_hh_manual = manual
            actualizados.append(_trabajador_a_dict(trabajador))

        db.session.commit()
        return jsonify({
            'mensaje': f'{len(actualizados)} trabajador(es) actualizado(s)',
            'trabajadores': actualizados,
        })
    except (ValueError, TypeError) as e:
        db.session.rollback()
        return jsonify({'error': f'Datos inválidos: {e}'}), 400
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 500


@bp.route('/api/personal', methods=['GET', 'POST'])
def manejar_personal():
    try:
        eid, err = _requiere_empresa()
        if err:
            return err
        if request.method == 'POST':
            data = request.json or {}
            campos, error = _validar_datos_trabajador(data, eid)
            if error:
                return jsonify({'error': error}), 400

            nuevo = Trabajador(empresa_id=eid, **campos)
            if 'rol' in data:
                if not _es_admin():
                    return jsonify({'error': 'Solo administradores pueden asignar roles'}), 403
                nuevo_rol = str(data.get('rol') or '').strip().lower()
                if nuevo_rol not in ('admin', 'trabajador'):
                    return jsonify({'error': "rol inválido; use 'admin' o 'trabajador'"}), 400
                nuevo.rol = nuevo_rol
            pwd_err = _aplicar_password_trabajador(nuevo, data, es_nuevo=True)
            if pwd_err:
                return jsonify({'error': pwd_err}), 400
            db.session.add(nuevo)
            db.session.commit()
            return jsonify({'mensaje': 'Trabajador creado', 'trabajador': _trabajador_a_dict(nuevo)}), 201

        trabajadores = Trabajador.query.filter_by(empresa_id=eid).order_by(
            Trabajador.apellido_paterno, Trabajador.nombres,
        ).all()
        return jsonify({
            'trabajadores': [_trabajador_a_dict(t) for t in trabajadores],
            'cuentas_remuneracion': [
                {'id': c.id, 'nombre': c.nombre}
                for c in _cuentas_remuneracion(eid)
            ],
            'tipos_contrato': TIPOS_CONTRATO,
            'sistemas_salud': SISTEMAS_SALUD,
            'afps': AFPS,
        })
    except (ValueError, TypeError) as e:
        db.session.rollback()
        return jsonify({'error': f'Datos inválidos: {e}'}), 400
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 500


def _es_admin_activo(trabajador: Trabajador) -> bool:
    return _rol_trabajador(trabajador) == 'admin' and _flag_trabajador(trabajador, 'activo', True)


def _error_si_queda_sin_admin(trabajador: Trabajador, quedara_admin_activo: bool, era_admin_activo: bool) -> str | None:
    """Impide dejar la empresa sin un administrador que pueda entrar."""
    if quedara_admin_activo or not era_admin_activo:
        return None
    otros = Trabajador.query.filter(
        Trabajador.empresa_id == trabajador.empresa_id,
        Trabajador.id != trabajador.id,
        Trabajador.rol == 'admin',
    ).all()
    if any(_flag_trabajador(t, 'activo', True) for t in otros):
        return None
    return 'Debe quedar al menos un administrador activo'


@bp.route('/api/personal/<int:trabajador_id>/activo', methods=['PUT'])
def cambiar_activo_trabajador(trabajador_id):
    eid, err = _requiere_empresa()
    if err:
        return err
    trabajador = Trabajador.query.filter_by(empresa_id=eid, id=trabajador_id).first_or_404()
    data = request.json or {}
    if 'activo' not in data:
        return jsonify({'error': 'Indique activo: true o false'}), 400
    nuevo = _parse_bool_flag(data.get('activo'), True)
    era_admin = _es_admin_activo(trabajador)
    bloqueo = _error_si_queda_sin_admin(trabajador, nuevo and _rol_trabajador(trabajador) == 'admin', era_admin)
    if bloqueo:
        return jsonify({'error': bloqueo}), 400
    trabajador.activo = nuevo
    db.session.commit()
    return jsonify({
        'mensaje': 'Trabajador restaurado' if nuevo else 'Trabajador archivado',
        'trabajador': _trabajador_a_dict(trabajador),
    })


@bp.route('/api/personal/<int:trabajador_id>', methods=['GET', 'PUT', 'DELETE'])
def manejar_trabajador(trabajador_id):
    eid, err = _requiere_empresa()
    if err:
        return err
    trabajador = Trabajador.query.filter_by(empresa_id=eid, id=trabajador_id).first_or_404()
    try:
        if request.method == 'GET':
            return jsonify(_trabajador_a_dict(trabajador))

        if request.method == 'DELETE':
            pagadas = Liquidacion.query.filter_by(
                empresa_id=eid, trabajador_id=trabajador_id, estado='Pagado',
            ).count()
            if pagadas:
                return jsonify({
                    'error': 'No se puede eliminar: tiene liquidaciones en estado Pagado',
                }), 400
            Liquidacion.query.filter_by(empresa_id=eid, trabajador_id=trabajador_id).delete()
            _eliminar_foto_trabajador(trabajador)
            db.session.delete(trabajador)
            db.session.commit()
            return jsonify({'mensaje': 'Trabajador eliminado'})

        data = request.json or {}
        era_admin = _es_admin_activo(trabajador)
        if 'rol' in data:
            if not _es_admin():
                return jsonify({'error': 'Solo administradores pueden cambiar roles'}), 403
            nuevo_rol = str(data.get('rol') or '').strip().lower()
            if nuevo_rol not in ('admin', 'trabajador'):
                return jsonify({'error': "rol inválido; use 'admin' o 'trabajador'"}), 400
            trabajador.rol = nuevo_rol
        campos, error = _validar_datos_trabajador(data, eid, trabajador_id=trabajador_id)
        if error:
            return jsonify({'error': error}), 400
        activo_final = bool(campos.get('activo', _flag_trabajador(trabajador, 'activo', True)))
        bloqueo = _error_si_queda_sin_admin(
            trabajador,
            activo_final and _rol_trabajador(trabajador) == 'admin',
            era_admin,
        )
        if bloqueo:
            db.session.rollback()
            return jsonify({'error': bloqueo}), 400
        _aplicar_datos_trabajador(trabajador, campos)
        pwd_err = _aplicar_password_trabajador(trabajador, data, es_nuevo=False)
        if pwd_err:
            return jsonify({'error': pwd_err}), 400
        db.session.commit()
        return jsonify({'mensaje': 'Trabajador actualizado', 'trabajador': _trabajador_a_dict(trabajador)})
    except (ValueError, TypeError) as e:
        db.session.rollback()
        return jsonify({'error': f'Datos inválidos: {e}'}), 400
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 500


@bp.route('/api/personal/<int:trabajador_id>/foto', methods=['GET', 'POST', 'DELETE'])
def manejar_foto_trabajador(trabajador_id):
    eid, err = _requiere_empresa()
    if err:
        return err
    trabajador = Trabajador.query.filter_by(empresa_id=eid, id=trabajador_id).first_or_404()

    if request.method == 'GET':
        path = _foto_path(trabajador)
        if not path:
            if trabajador.foto_path:
                trabajador.foto_path = None
                db.session.commit()
            abort(404)
        return send_file(path, mimetype='image/jpeg')

    if request.method == 'DELETE':
        if trabajador.foto_path:
            _eliminar_foto_trabajador(trabajador)
            db.session.commit()
        return jsonify({'mensaje': 'Foto eliminada', 'trabajador': _trabajador_a_dict(trabajador)})

    archivo = request.files.get('foto')
    _, error = _guardar_foto_trabajador(trabajador, archivo)
    if error:
        return jsonify({'error': error}), 400
    return jsonify({'mensaje': 'Foto actualizada', 'trabajador': _trabajador_a_dict(trabajador)})


@bp.route('/api/personal/<int:trabajador_id>/firma', methods=['GET', 'POST', 'DELETE'])
def manejar_firma_trabajador(trabajador_id):
    eid, err = _requiere_empresa()
    if err:
        return err
    trabajador = Trabajador.query.filter_by(empresa_id=eid, id=trabajador_id).first_or_404()

    if request.method == 'GET':
        path = _firma_path(trabajador)
        if not path:
            if trabajador.firma_path:
                trabajador.firma_path = None
                db.session.commit()
            abort(404)
        return send_file(path, mimetype=_firma_mimetype(trabajador))

    if request.method == 'DELETE':
        if trabajador.firma_path:
            _eliminar_firma_trabajador(trabajador)
            db.session.commit()
        return jsonify({'mensaje': 'Firma eliminada', 'trabajador': _trabajador_a_dict(trabajador)})

    archivo = request.files.get('firma')
    _, error = _guardar_firma_trabajador(trabajador, archivo)
    if error:
        return jsonify({'error': error}), 400
    return jsonify({'mensaje': 'Firma actualizada', 'trabajador': _trabajador_a_dict(trabajador)})


@bp.route('/api/personal/importar-excel', methods=['POST'])
def importar_personal_excel():
    """Importa trabajadores desde hoja RRHH (fila 11+) u otra hoja de personal del Excel maestro."""
    from importar_excel import importar_trabajadores_desde_excel, DEFAULT_XLSX
    eid, err = _requiere_empresa()
    if err:
        return err
    path = request.json.get('archivo') if request.is_json and request.json else str(DEFAULT_XLSX)
    actualizar = request.args.get('actualizar', '0') == '1'
    data = request.json if request.is_json and request.json else {}
    mes = data.get('mes')
    anio = data.get('anio')
    try:
        stats = importar_trabajadores_desde_excel(
            path,
            actualizar=actualizar,
            mes=int(mes) if mes is not None else None,
            anio=int(anio) if anio is not None else None,
            empresa_id=eid,
        )
        return jsonify(stats)
    except FileNotFoundError as e:
        return jsonify({'error': str(e)}), 404
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 500


@bp.route('/api/personal/liquidaciones/generar', methods=['POST'])
def generar_liquidaciones():
    try:
        eid, err = _requiere_empresa()
        if err:
            return err
        data = request.json or {}
        mes = int(data.get('mes', 0))
        anio = int(data.get('anio', 0))
        if not (1 <= mes <= 12) or anio < 2000:
            return jsonify({'error': 'mes (1-12) y anio válidos son requeridos'}), 400

        trabajadores = [
            t for t in Trabajador.query.filter_by(empresa_id=eid).all()
            if _flag_trabajador(t, 'activo', True)
        ]
        if not trabajadores:
            return jsonify({'error': 'No hay trabajadores activos'}), 400

        fecha_uf = _fecha_uf_planilla(mes, anio)
        uf_clp, fecha_uf_usada, _ = _obtener_uf_para_fecha(fecha_uf, auto_fetch=True)
        if uf_clp is None or fecha_uf_usada != fecha_uf:
            return jsonify({
                'error': (
                    f'No hay valor UF del {fecha_uf.strftime("%d/%m/%Y")} '
                    '(último día del mes liquidado). '
                    'Regístrelo con POST /api/uf o verifique conexión a mindicador.cl / sii.cl.'
                ),
            }), 400
        utm_clp, utm_fuente = _obtener_utm_periodo(mes, anio, auto_fetch=True)
        if not utm_clp:
            return jsonify({
                'error': (
                    f'No hay UTM para {mes:02d}/{anio}. '
                    'Verifique conexión a sii.cl / mindicador.cl.'
                ),
            }), 400

        generadas = []
        for t in trabajadores:
            dias = _dias_trabajados_mes(t, mes, anio)
            if dias <= 0:
                continue

            montos = _calcular_montos_liquidacion(
                t, dias, uf_clp, mes=mes, anio=anio, uf_fecha=fecha_uf,
            )
            detalle_json = json.dumps(montos['detalle'], ensure_ascii=False)
            campos_extra = {
                'detalle_calculo': detalle_json,
            }
            existente = Liquidacion.query.filter_by(
                empresa_id=eid, trabajador_id=t.id, mes=mes, anio=anio,
            ).first()

            if existente:
                if existente.estado == 'Pagado':
                    generadas.append(_liquidacion_a_dict(existente))
                    continue
                existente.dias_trabajados = montos['dias_trabajados']
                existente.sueldo_base_proporcional = montos['sueldo_base_proporcional']
                existente.total_imponible = montos['total_imponible']
                existente.total_haberes = montos['total_haberes']
                existente.total_descuentos = montos['total_descuentos']
                existente.alcance_liquido = montos['alcance_liquido']
                existente.uf_valor = montos['uf_valor']
                existente.sueldo_base_uf = montos['sueldo_base_uf']
                for k, v in campos_extra.items():
                    setattr(existente, k, v)
                liq = existente
            else:
                liq = Liquidacion(
                    empresa_id=eid,
                    trabajador_id=t.id,
                    mes=mes,
                    anio=anio,
                    estado='Borrador',
                    **{k: v for k, v in montos.items() if k != 'detalle'},
                    **campos_extra,
                )
                db.session.add(liq)
                db.session.flush()

            generadas.append(_liquidacion_a_dict(liq))

        db.session.commit()
        return jsonify({
            'mensaje': f'Planilla generada para {mes:02d}/{anio}',
            'mes': mes,
            'anio': anio,
            'liquidaciones': generadas,
            'totales': {
                'haberes': sum(d['total_haberes'] for d in generadas),
                'descuentos': sum(d['total_descuentos'] for d in generadas),
                'liquido': sum(d['alcance_liquido'] for d in generadas),
                'aportes_empleador': sum(d.get('total_aportes_empleador') or 0 for d in generadas),
                'impuesto_unico': sum(d.get('impuesto_unico') or 0 for d in generadas),
                'previred': sum(d.get('total_previred') or 0 for d in generadas),
                'costo_rrhh': sum(d.get('costo_rrhh') or 0 for d in generadas),
            },
            'uf_clp': uf_clp,
            'uf_fecha': fecha_uf_usada.strftime('%Y-%m-%d'),
            'uf_fecha_referencia': fecha_uf.strftime('%Y-%m-%d'),
            'utm_clp': utm_clp,
            'utm_fuente': utm_fuente,
        }), 201
    except (ValueError, TypeError) as e:
        db.session.rollback()
        return jsonify({'error': f'Datos inválidos: {e}'}), 400
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 500


def _norm_nombre_cuenta(nombre: str) -> str:
    s = unicodedata.normalize('NFKD', nombre or '')
    return ''.join(c for c in s if not unicodedata.combining(c)).lower()


def _es_cuenta_remuneracion(nombre: str) -> bool:
    """Gasto de remuneraciones. Excluye el pasivo 'por pagar'."""
    n = _norm_nombre_cuenta(nombre)
    if 'por pagar' in n:
        return False
    return 'remuneracion' in n


def _ids_cuentas_remuneracion(empresa_id: int) -> list[int]:
    cuentas = Cuenta.query.filter_by(empresa_id=empresa_id).all()
    return [c.id for c in cuentas if _es_cuenta_remuneracion(c.nombre)]


def _resumen_mensual_por_trabajador(pagos: list[dict]) -> list[dict]:
    """Agrupa pagos del año por trabajador (o por cuenta si no hay persona)."""
    grupos: dict[tuple, dict] = {}
    for p in pagos:
        if p.get('trabajador_id'):
            clave = ('t', p['trabajador_id'])
        else:
            clave = ('c', p.get('cuenta_destino') or p.get('nombre') or '')
        grupo = grupos.get(clave)
        if grupo is None:
            grupo = {
                'nombre': p.get('nombre') or p.get('cuenta_destino') or 'Sin asignar',
                'rut': p.get('rut') or '',
                'cuenta_destino': p.get('cuenta_destino') or '',
                'meses': [0.0] * 12,
                'total': 0.0,
                'pagos': 0,
            }
            grupos[clave] = grupo
        monto = float(p.get('monto') or 0)
        fecha = p.get('fecha') or ''
        mes = 0
        if len(fecha) >= 7:
            try:
                mes = int(fecha[5:7])
            except ValueError:
                mes = 0
        if 1 <= mes <= 12:
            grupo['meses'][mes - 1] += monto
        grupo['total'] += monto
        grupo['pagos'] += 1
    filas = list(grupos.values())
    filas.sort(key=lambda r: (r['nombre'] or '').lower())
    return filas


def _pago_remuneracion_a_dict(mov: Movimiento, por_cuenta: dict) -> dict:
    trabajadores = por_cuenta.get(mov.cta_destino_id) or []
    return {
        'id': mov.id,
        'fecha': mov.fecha_movimiento.strftime('%Y-%m-%d') if mov.fecha_movimiento else None,
        'monto': float(mov.monto_pesos or 0),
        'descripcion': mov.descripcion or '',
        'cuenta_destino': mov.cta_destino.nombre if mov.cta_destino else '',
        'cuenta_origen': mov.cta_origen.nombre if mov.cta_origen else '',
        'nombre': ', '.join(_nombre_completo_trabajador(t) for t in trabajadores),
        'rut': ', '.join(t.rut for t in trabajadores if t.rut),
        'trabajador_id': trabajadores[0].id if len(trabajadores) == 1 else None,
    }


@bp.route('/api/personal/remuneraciones-pagadas', methods=['GET'])
def obtener_remuneraciones_pagadas():
    """Pagos de remuneraciones: movimientos cuya cuenta destino es de remuneraciones."""
    try:
        eid, err = _requiere_empresa()
        if err:
            return err
        anio = request.args.get('anio', type=int)
        mes = request.args.get('mes', type=int)
        if anio is not None and anio < 2000:
            return jsonify({'error': 'anio inválido'}), 400
        if mes is not None and not (1 <= mes <= 12):
            return jsonify({'error': 'mes debe estar entre 1 y 12'}), 400

        ids = _ids_cuentas_remuneracion(eid)
        if not ids:
            return jsonify({
                'consulta': 'pagadas',
                'anio': anio,
                'mes': mes,
                'pagos': [],
                'resumen': [],
                'totales': {'monto': 0, 'meses': [0.0] * 12},
            })

        consulta = Movimiento.query.filter(
            Movimiento.empresa_id == eid,
            Movimiento.estado == 'Activo',
            Movimiento.cta_destino_id.in_(ids),
        )
        if anio is not None:
            inicio = date(anio, mes or 1, 1)
            if mes is not None:
                fin = date(anio + 1, 1, 1) if mes == 12 else date(anio, mes + 1, 1)
            else:
                fin = date(anio + 1, 1, 1)
            consulta = consulta.filter(
                Movimiento.fecha_movimiento >= inicio,
                Movimiento.fecha_movimiento < fin,
            )
        elif mes is not None:
            consulta = consulta.filter(extract('month', Movimiento.fecha_movimiento) == mes)

        movimientos = consulta.order_by(
            Movimiento.fecha_movimiento.desc(),
            Movimiento.id.desc(),
        ).all()
        por_cuenta: dict[int, list] = {}
        for t in Trabajador.query.filter_by(empresa_id=eid).all():
            por_cuenta.setdefault(t.cuenta_gasto_id, []).append(t)
        for grupo in por_cuenta.values():
            grupo.sort(key=lambda t: (
                t.apellido_paterno or '',
                t.nombres or '',
            ))
        payload = [_pago_remuneracion_a_dict(m, por_cuenta) for m in movimientos]
        resumen = _resumen_mensual_por_trabajador(payload)
        totales_meses = [0.0] * 12
        for fila in resumen:
            for i, monto in enumerate(fila['meses']):
                totales_meses[i] += monto
        return jsonify({
            'consulta': 'pagadas',
            'anio': anio,
            'mes': mes,
            'pagos': payload,
            'resumen': resumen,
            'totales': {
                'monto': sum(d['monto'] for d in payload),
                'meses': totales_meses,
            },
        })
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 500


@bp.route('/api/personal/liquidaciones/<int:mes>/<int:anio>', methods=['GET'])
def obtener_liquidaciones(mes, anio):
    try:
        eid, err = _requiere_empresa()
        if err:
            return err
        if not (1 <= mes <= 12):
            return jsonify({'error': 'mes debe estar entre 1 y 12'}), 400

        liquidaciones = Liquidacion.query.filter_by(empresa_id=eid, mes=mes, anio=anio).all()
        liquidaciones.sort(key=lambda l: (
            l.trabajador_rel.apellido_paterno if l.trabajador_rel else '',
            l.trabajador_rel.nombres if l.trabajador_rel else '',
        ))
        payload = [_liquidacion_a_dict(l) for l in liquidaciones]
        uf_info = _uf_hoy()
        return jsonify({
            'mes': mes,
            'anio': anio,
            'liquidaciones': payload,
            'totales': {
                'haberes': sum(d['total_haberes'] for d in payload),
                'descuentos': sum(d['total_descuentos'] for d in payload),
                'liquido': sum(d['alcance_liquido'] for d in payload),
                'aportes_empleador': sum(d.get('total_aportes_empleador') or 0 for d in payload),
                'impuesto_unico': sum(d.get('impuesto_unico') or 0 for d in payload),
                'previred': sum(d.get('total_previred') or 0 for d in payload),
                'costo_rrhh': sum(d.get('costo_rrhh') or 0 for d in payload),
            },
            'uf_clp': uf_info['valor'],
            'uf_fecha': uf_info['fecha'],
        })
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@bp.route('/api/personal/liquidaciones/id/<int:liq_id>/pdf', methods=['GET'])
def pdf_liquidacion_individual(liq_id):
    try:
        eid = _empresa_id_request(required=False) or request.args.get('empresa_id', type=int)
        if not eid:
            return jsonify({'error': 'X-Empresa-Id requerido'}), 400
        liq = Liquidacion.query.filter_by(empresa_id=eid, id=liq_id).first_or_404()
        payload = _liquidacion_pdf_payload(liq, empresa_id=eid)
        pdf_bytes = generar_pdf_liquidacion(payload)
        nombre = f"liquidacion_{liq.trabajador_rel.rut if liq.trabajador_rel else liq_id}_{liq.mes:02d}_{liq.anio}.pdf"
        return send_file(
            BytesIO(pdf_bytes),
            mimetype='application/pdf',
            as_attachment=True,
            download_name=nombre.replace('/', '-'),
        )
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@bp.route('/api/personal/liquidaciones/<int:mes>/<int:anio>/pdf', methods=['GET'])
def pdf_liquidaciones_planilla(mes, anio):
    try:
        eid = _empresa_id_request(required=False) or request.args.get('empresa_id', type=int)
        if not eid:
            return jsonify({'error': 'X-Empresa-Id requerido'}), 400
        if not (1 <= mes <= 12):
            return jsonify({'error': 'mes debe estar entre 1 y 12'}), 400

        liquidaciones = Liquidacion.query.filter_by(empresa_id=eid, mes=mes, anio=anio).all()
        liquidaciones.sort(key=lambda l: (
            l.trabajador_rel.apellido_paterno if l.trabajador_rel else '',
            l.trabajador_rel.nombres if l.trabajador_rel else '',
        ))
        if not liquidaciones:
            return jsonify({'error': 'No hay liquidaciones para este período'}), 404

        empresa_id = eid
        payloads = [_liquidacion_pdf_payload(l, empresa_id=empresa_id) for l in liquidaciones]
        pdf_bytes = generar_pdf_planilla(payloads, mes, anio)
        return send_file(
            BytesIO(pdf_bytes),
            mimetype='application/pdf',
            as_attachment=True,
            download_name=f'planilla_sueldos_{mes:02d}_{anio}.pdf',
        )
    except Exception as e:
        return jsonify({'error': str(e)}), 500


def _pesos_correo(valor) -> str:
    return f'${int(round(float(valor or 0))):,}'.replace(',', '.')


def _mensaje_liquidacion(saludo: str, periodo: str, liquido: str, empresa: str) -> tuple[str, str, str]:
    asunto = f'Liquidación de sueldo {periodo}'
    texto = (
        f'Hola {saludo},\n\n'
        f'Adjuntamos tu liquidación de sueldo de {periodo}.\n'
        f'Líquido a pago: {liquido}.\n\n'
        f'{empresa}\n'
    )
    html = f'''<!DOCTYPE html>
<html><body style="margin:0;background:#f4f7f6;font-family:Segoe UI,Arial,sans-serif;color:#1c2b27;">
  <div style="max-width:560px;margin:24px auto;background:#fff;border:1px solid #d7e3df;border-radius:8px;overflow:hidden;">
    <div style="background:#0d6e6e;color:#fff;padding:14px 18px;font-size:15px;">Liquidación de sueldo</div>
    <div style="padding:18px;">
      <p style="margin:0 0 12px;">Hola {escape(saludo)},</p>
      <p style="margin:0 0 8px;">Adjuntamos tu liquidación de sueldo de <strong>{escape(periodo)}</strong>.</p>
      <p style="margin:0 0 8px;">Líquido a pago: <strong>{escape(liquido)}</strong>.</p>
      <p style="margin:16px 0 0;color:#6c757d;font-size:13px;">{escape(empresa)}</p>
    </div>
  </div>
</body></html>'''
    return asunto, texto, html


def _nombre_pdf_liquidacion(liq: Liquidacion) -> str:
    t = liq.trabajador_rel
    rut = (t.rut if t and t.rut else str(liq.id)).replace('.', '').replace(' ', '')
    return f'liquidacion_{rut}_{liq.mes:02d}_{liq.anio}.pdf'


@bp.route('/api/personal/liquidaciones/<int:mes>/<int:anio>/correo', methods=['POST'])
def enviar_liquidaciones_correo(mes, anio):
    """Envía a cada trabajador el PDF de su liquidación del período."""
    try:
        eid, err = _requiere_empresa()
        if err:
            return err
        if not (1 <= mes <= 12):
            return jsonify({'error': 'mes debe estar entre 1 y 12'}), 400
        if not smtp_disponible():
            return jsonify({'error': 'El correo no está configurado en el servidor.'}), 400

        liquidaciones = Liquidacion.query.filter_by(empresa_id=eid, mes=mes, anio=anio).all()
        if not liquidaciones:
            return jsonify({'error': 'No hay liquidaciones para este período. Genere la planilla primero.'}), 404

        empresa = _empresa_pdf_payload(_resolver_empresa_pdf(eid))
        razon = empresa.get('razon_social') or 'bgreen'
        periodo = f'{MESES_ES[mes]} {anio}'
        enviados = []
        sin_correo = []
        fallos = []

        for liq in liquidaciones:
            t = liq.trabajador_rel
            nombre = _nombre_completo_trabajador(t) if t else f'Liquidación {liq.id}'
            correo = (t.email or '').strip() if t else ''
            if '@' not in correo:
                sin_correo.append(nombre)
                continue
            try:
                payload = _liquidacion_pdf_payload(liq, empresa_id=eid)
                pdf_bytes = generar_pdf_liquidacion(payload)
                saludo = ((t.nombres or nombre).split() or ['Hola'])[0]
                asunto, texto, html = _mensaje_liquidacion(
                    saludo, periodo, _pesos_correo(liq.alcance_liquido), razon,
                )
                ok = enviar_correo(
                    correo, asunto, texto, html,
                    adjuntos=[(_nombre_pdf_liquidacion(liq), pdf_bytes)],
                    nombre_remitente=razon,
                )
            except Exception:
                current_app.logger.exception('No se pudo preparar la liquidación %s', liq.id)
                ok = False
            if ok:
                enviados.append(nombre)
            else:
                fallos.append(nombre)

        partes = [f'Enviadas: {len(enviados)}']
        if sin_correo:
            partes.append('Sin correo: ' + ', '.join(sin_correo))
        if fallos:
            partes.append('No se pudo enviar: ' + ', '.join(fallos))
        return jsonify({
            'mensaje': '. '.join(partes) + '.',
            'enviados': len(enviados),
            'sin_correo': sin_correo,
            'fallos': fallos,
        })
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@bp.route('/api/personal/planilla/<int:mes>/<int:anio>/movimientos', methods=['POST'])
def ingresar_planilla_movimientos(mes, anio):
    try:
        eid, err = _requiere_empresa()
        if err:
            return err
        if not (1 <= mes <= 12):
            return jsonify({'error': 'mes debe estar entre 1 y 12'}), 400

        resultado = _ingresar_liquidaciones_a_movimientos(eid, mes, anio)
        if (
            resultado['insertados'] == 0
            and resultado['omitidos'] == 0
            and not resultado['errores']
            and resultado['mensaje'] == 'No hay liquidaciones para el período'
        ):
            return jsonify({'error': resultado['mensaje']}), 404
        return jsonify(resultado)
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 500


@bp.route('/api/previred/descargar/<int:mes>/<int:anio>', methods=['GET'])
def descargar_previred(mes, anio):
    try:
        eid = _empresa_id_request(required=False) or request.args.get('empresa_id', type=int)
        if not eid:
            return jsonify({'error': 'X-Empresa-Id requerido'}), 400
        if not (1 <= mes <= 12):
            return jsonify({'error': 'mes debe estar entre 1 y 12'}), 400

        liquidaciones = Liquidacion.query.filter_by(empresa_id=eid, mes=mes, anio=anio).all()
        generador = PreviredFileGenerator()
        contenido = generador.generar_txt(mes, anio, liquidaciones)
        nombre = generador.nombre_archivo(mes, anio)
        return send_file(
            BytesIO(contenido.encode('utf-8')),
            mimetype='text/plain; charset=utf-8',
            as_attachment=True,
            download_name=nombre,
        )
    except ValueError as e:
        return jsonify({'error': str(e)}), 404
    except Exception as e:
        return jsonify({'error': str(e)}), 500


if __name__ == '__main__':
    with app.app_context():
        _migrar_schema()
    app.run(debug=True, port=5000)

