import tempfile
from datetime import date, datetime, timedelta
from pathlib import Path

from flask import Blueprint, jsonify, request
from werkzeug.utils import secure_filename
from sqlalchemy import cast, extract, func, String
from sqlalchemy.orm import aliased

from bootstrap import empresa_default_id as _empresa_default_id
from common import *
from common import _numero_ep_efectivo
from contabilidad import (
    calcular_balance_cuenta,
    calcular_flujo_financiero,
    calcular_kpis,
    calcular_series_dashboard,
    calcular_transaccion,
    generar_eventos_calendario_contable,
    recalcular_proyecto,
    _movimiento_afecta_contabilidad,
    PERIODOS_DASHBOARD,
)
from extensions import db
from models import Cuenta, EmpresaBancoConexion, BancoMovimiento, Movimiento, Proyecto, ValorUF
from sii_integration import SIIIntegrationError
from banco_integration import BancoIntegrationError, mensaje_error_red_fintoc

bp = Blueprint('finanzas', __name__)

# Lecturas mínimas para formularios de proyectos / gastos (trabajadores).
_FINANZAS_TRABAJADOR_PATHS = frozenset({
    '/api/servicios',
    '/api/status-pago',
    '/api/status-gasto',
    '/api/uf/hoy',
    '/api/cuentas/categorias',
})


@bp.before_request
def _finanzas_requiere_admin():
    if request.method == 'OPTIONS':
        return None
    path = request.path
    if path in _FINANZAS_TRABAJADOR_PATHS:
        return None
    if path == '/api/cuentas' and request.method == 'GET':
        return None
    if path.startswith('/api/cuentas/') and request.method == 'GET':
        return None
    if not _es_admin():
        return jsonify({'error': 'Acceso restringido a administradores'}), 403
    return None


def _semestre_actual_por_defecto():
    """Semestre calendario vigente: ene–jun o jul–dic del año actual."""
    hoy = date.today()
    if hoy.month <= 6:
        return date(hoy.year, 1, 1), date(hoy.year, 6, 30)
    return date(hoy.year, 7, 1), date(hoy.year, 12, 31)


def _normalizar_porcentajes_utilidades(pct_base, pct_desempeno):
    pct_base = float(pct_base if pct_base is not None else 60)
    pct_desempeno = float(pct_desempeno if pct_desempeno is not None else 40)
    total = pct_base + pct_desempeno
    if total <= 0:
        return 60.0, 40.0
    if abs(total - 100.0) > 0.01:
        pct_base = round(pct_base / total * 100.0, 2)
        pct_desempeno = round(100.0 - pct_base, 2)
    return pct_base, pct_desempeno

@bp.route('/api/status-pago', methods=['GET'])
def get_status_pago():
    return jsonify(STATUS_PAGO)


@bp.route('/api/status-gasto', methods=['GET'])
def get_status_gasto():
    return jsonify([{'value': s, 'label': 'Gasto real' if not s else s} for s in STATUS_GASTO])


@bp.route('/api/servicios', methods=['GET'])
def get_servicios():
    return jsonify(SERVICIOS)


@bp.route('/api/dashboard', methods=['GET'])
def get_dashboard():
    eid, err = _requiere_empresa()
    if err:
        return err
    cuentas = Cuenta.query.filter_by(empresa_id=eid).all()
    proyectos = Proyecto.query.filter_by(empresa_id=eid).all()
    movimientos = Movimiento.query.filter_by(empresa_id=eid).all()
    for p in proyectos:
        recalcular_proyecto(p, movimientos)
    db.session.commit()
    return jsonify(calcular_kpis(cuentas, proyectos, movimientos))


@bp.route('/api/dashboard/series', methods=['GET'])
def get_dashboard_series():
    try:
        eid, err = _requiere_empresa()
        if err:
            return err
        periodo = request.args.get('periodo', 'mensual').lower()
        if periodo not in PERIODOS_DASHBOARD:
            return jsonify({'error': f'Periodo no válido. Use: {", ".join(sorted(PERIODOS_DASHBOARD))}'}), 400
        anio_param = request.args.get('anio')
        anio = int(anio_param) if anio_param else date.today().year
        acumulado = _param_bool(request.args.get('acumulado'))
        proyeccion = _param_bool(request.args.get('proyeccion'))
        movimientos = Movimiento.query.filter_by(empresa_id=eid).all()
        return jsonify(calcular_series_dashboard(
            movimientos,
            periodo=periodo,
            anio=anio,
            acumulado=acumulado,
            proyeccion=proyeccion,
        ))
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    except Exception as e:
        return jsonify({'error': f'Error al calcular series: {e}'}), 500


@bp.route('/api/dashboard/estados-pago', methods=['GET'])
def get_dashboard_estados_pago():
    """Foto actual del pipeline de EP (Programado, Enviado, Facturado, etc.).

    No filtra por año: un EP Enviado puede tener el cobro (fecha_movimiento)
    en otro año y sigue pendiente. El selector de año del gráfico no aplica.
    Incluye EP sin proyecto, igual que los KPI de la misma foto.

    Query params:
      - status: uno o varios status_pago separados por coma
        (si se omite: todos excepto 'Por enviar')
    """
    try:
        eid, err = _requiere_empresa()
        if err:
            return err
        query = Movimiento.query.filter_by(
            empresa_id=eid, clase='estado_pago', estado='Activo',
        )
        status_param = (request.args.get('status') or '').strip()
        if status_param:
            statuses = [s.strip() for s in status_param.split(',') if s.strip()]
            invalid = [s for s in statuses if s not in STATUS_PAGO]
            if invalid:
                return jsonify({
                    'error': f'Status no válido: {", ".join(invalid)}. Use: {", ".join(STATUS_PAGO)}',
                }), 400
            query = query.filter(Movimiento.status_pago.in_(statuses))
        else:
            # "Por enviar" (incluye vacío/null) no entra en el seguimiento del dashboard.
            query = query.filter(
                Movimiento.status_pago.isnot(None),
                Movimiento.status_pago != '',
                Movimiento.status_pago != 'Por enviar',
            )
        movs = query.order_by(Movimiento.fecha_movimiento.desc(), Movimiento.id.desc()).all()
        cambiado = False
        for m in movs:
            # Sin auto_fetch: no bloquear el dashboard en APIs externas de UF.
            if _sincronizar_pesos_estado_pago(m, auto_fetch=False):
                cambiado = True
        from estados_pago_service import renumerar_eps_proyecto
        for pid in {m.proyecto_id for m in movs if m.proyecto_id}:
            if renumerar_eps_proyecto(pid, eid):
                cambiado = True
        if cambiado:
            db.session.commit()
        filas = [_movimiento_a_dict(m) for m in movs]
        filas.sort(key=lambda f: ((f.get('proyecto') or '').lower(), -(f.get('numero_ep') or 0)))
        return jsonify(filas)
    except Exception as e:
        return jsonify({'error': str(e)}), 500


STATUS_FACTURA_EMITIDA = ('Facturado', 'Pagado', 'Cedida')


def _factura_emitida_a_dict(m: Movimiento, hoy: date) -> dict:
    proyecto = m.proyecto_rel
    cliente = proyecto.cliente_rel if proyecto else None
    status = m.status_pago or ''
    dias_pago = m.condicion_pago_dias or 30
    vencimiento = m.fecha_facturacion + timedelta(days=dias_pago) if m.fecha_facturacion else None
    cobrada = status in ('Pagado', 'Cedida')
    dias_vencida = (hoy - vencimiento).days if vencimiento and not cobrada and hoy > vencimiento else 0
    monto = float(m.monto_pesos or 0)
    monto_cobrado = (
        float(m.monto_ingreso_cesion) if status == 'Cedida' and m.monto_ingreso_cesion is not None
        else monto if cobrada else 0.0
    )
    return {
        'id': m.id,
        'numero_factura': m.numero_factura,
        'numero_ep': _numero_ep_efectivo(m),
        'proyecto_id': m.proyecto_id,
        'proyecto': proyecto.nombre if proyecto else None,
        'cliente': cliente.razon_social if cliente else None,
        'cliente_rut': cliente.rut if cliente else None,
        'descripcion': m.descripcion,
        'fecha_estado_pago': m.fecha_estado_pago.strftime('%Y-%m-%d') if m.fecha_estado_pago else None,
        'fecha_facturacion': m.fecha_facturacion.strftime('%Y-%m-%d') if m.fecha_facturacion else None,
        'condicion_pago_dias': dias_pago,
        'fecha_vencimiento': vencimiento.strftime('%Y-%m-%d') if vencimiento else None,
        'fecha_pago': m.fecha_movimiento.strftime('%Y-%m-%d') if cobrada and m.fecha_movimiento else None,
        'dias_vencida': dias_vencida,
        'status_pago': status,
        'monto': monto,
        'monto_uf': m.monto_uf,
        'valor_uf': m.valor_uf,
        'monto_cobrado': monto_cobrado,
        'saldo': 0.0 if cobrada else monto,
    }


@bp.route('/api/finanzas/facturas', methods=['GET'])
def get_facturas_emitidas():
    """Detalle de facturas emitidas (EP Facturado/Pagado/Cedida o con N° de factura).

    Query params:
      - anio: año de fecha_facturacion (o fecha del EP si no tiene); vacío = todos
    """
    try:
        eid, err = _requiere_empresa()
        if err:
            return err
        movs = Movimiento.query.filter(
            Movimiento.empresa_id == eid,
            Movimiento.clase == 'estado_pago',
            Movimiento.estado == 'Activo',
            db.or_(
                Movimiento.status_pago.in_(STATUS_FACTURA_EMITIDA),
                db.and_(Movimiento.numero_factura.isnot(None), Movimiento.numero_factura != ''),
            ),
        ).all()

        def fecha_ref(m):
            return m.fecha_facturacion or m.fecha_estado_pago or m.fecha_movimiento

        anios = sorted({fecha_ref(m).year for m in movs if fecha_ref(m)}, reverse=True)
        anio = request.args.get('anio', type=int)
        if anio:
            movs = [m for m in movs if fecha_ref(m) and fecha_ref(m).year == anio]

        hoy = date.today()
        facturas = [_factura_emitida_a_dict(m, hoy) for m in movs]
        facturas.sort(key=lambda f: (f['fecha_facturacion'] or '', f['numero_factura'] or ''), reverse=True)
        return jsonify({
            'anio': anio,
            'anios': anios,
            'facturas': facturas,
        })
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@bp.route('/api/flujo', methods=['GET'])
def get_flujo():
    eid, err = _requiere_empresa()
    if err:
        return err
    cuentas = Cuenta.query.filter_by(empresa_id=eid).order_by(Cuenta.categoria, Cuenta.nombre).all()
    movimientos = Movimiento.query.filter_by(empresa_id=eid).all()
    return jsonify(calcular_flujo_financiero(cuentas, movimientos))


@bp.route('/api/finanzas/calendario', methods=['GET'])
def get_finanzas_calendario():
    """Calendario contable mensual (SII, Previred, plazos típicos Chile)."""
    try:
        _, err = _requiere_empresa()
        if err:
            return err
        hoy = date.today()
        mes = int(request.args.get('mes', hoy.month))
        anio = int(request.args.get('anio', hoy.year))
        if mes < 1 or mes > 12:
            return jsonify({'error': 'Mes inválido (1-12)'}), 400
        return jsonify(generar_eventos_calendario_contable(anio, mes))
    except ValueError:
        return jsonify({'error': 'Parámetros mes/anio inválidos'}), 400
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@bp.route('/api/finanzas/simular-utilidades', methods=['POST'])
def simular_utilidades():
    """Simula reparto de utilidades por sueldo base y score de desempeño."""
    try:
        eid, err = _requiere_empresa()
        if err:
            return err
        data = request.json or {}
        pozo_raw = data.get('pozo_repartir', data.get('pozo_total', 0))
        try:
            pozo_total = float(pozo_raw or 0)
        except (TypeError, ValueError):
            return jsonify({'error': 'pozo_repartir debe ser numérico'}), 400
        if pozo_total < 0:
            return jsonify({'error': 'pozo_repartir no puede ser negativo'}), 400

        pct_base, pct_desempeno = _normalizar_porcentajes_utilidades(
            data.get('pct_base', data.get('porcentaje_base')),
            data.get('pct_desempeno', data.get('porcentaje_desempeno')),
        )

        if data.get('semestre_inicio') and data.get('semestre_fin'):
            semestre_inicio = _parse_fecha(data['semestre_inicio'])
            semestre_fin = _parse_fecha(data['semestre_fin'])
            if not semestre_inicio or not semestre_fin:
                return jsonify({'error': 'semestre_inicio y semestre_fin deben ser YYYY-MM-DD'}), 400
            if semestre_fin < semestre_inicio:
                return jsonify({'error': 'semestre_fin debe ser posterior o igual a semestre_inicio'}), 400
        else:
            semestre_inicio, semestre_fin = _semestre_actual_por_defecto()

        from services.reparticion_utilidades_service import simular_reparticion_utilidades
        resultado = simular_reparticion_utilidades(
            pozo_total,
            semestre_inicio,
            semestre_fin,
            eid,
            porcentaje_base=pct_base,
            porcentaje_desempeno=pct_desempeno,
        )
        return jsonify(resultado)
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@bp.route('/api/finanzas/resumen', methods=['GET'])
def get_finanzas_resumen():
    """KPIs financieros calculados desde movimientos en BD."""
    try:
        eid, err = _requiere_empresa()
        if err:
            return err
        cuentas = Cuenta.query.filter_by(empresa_id=eid).all()
        proyectos = Proyecto.query.filter_by(empresa_id=eid).all()
        movimientos = Movimiento.query.filter_by(empresa_id=eid).all()
        for p in proyectos:
            recalcular_proyecto(p, movimientos)
        db.session.commit()
        kpis = calcular_kpis(cuentas, proyectos, movimientos)
        conexiones = EmpresaBancoConexion.query.filter_by(empresa_id=eid, activa=True).order_by(
            EmpresaBancoConexion.id,
        ).all()
        saldos_banco = []
        saldo_total = 0.0
        for conn in conexiones:
            saldo = conn.saldo_disponible
            if saldo is None:
                saldo = conn.saldo_contable
            if saldo is None and conn.cuenta_contable_id:
                cuenta_banco = next((c for c in cuentas if c.id == conn.cuenta_contable_id), None)
                if cuenta_banco:
                    saldo = calcular_balance_cuenta(
                        cuenta_banco.id, movimientos, cuenta_banco.saldo_inicial or 0.0,
                    )
            saldo = float(saldo or 0.0)
            saldos_banco.append({
                'cuenta_id': conn.cuenta_contable_id,
                'banco_id': conn.id,
                'nombre': conn.nombre,
                'saldo': saldo,
                'saldo_disponible': conn.saldo_disponible,
                'saldo_contable': conn.saldo_contable,
                'saldo_limite': conn.saldo_limite,
                'fuente': 'fintoc' if conn.saldo_actualizado_at else 'contable',
            })
            saldo_total += saldo
        if not saldos_banco:
            cuentas_banco = _obtener_cuentas_banco_empresa(eid)
            for cuenta_banco in cuentas_banco:
                saldo = calcular_balance_cuenta(
                    cuenta_banco.id, movimientos, cuenta_banco.saldo_inicial or 0.0,
                )
                saldos_banco.append({
                    'cuenta_id': cuenta_banco.id,
                    'nombre': cuenta_banco.nombre,
                    'saldo': saldo,
                    'fuente': 'contable',
                })
                saldo_total += saldo
        return jsonify({
            **kpis,
            'saldo_banco_santander': saldo_total,
            'saldo_bancos_total': saldo_total,
            'cuenta_banco': conexiones[0].nombre if conexiones else (
                saldos_banco[0]['nombre'] if saldos_banco else ''
            ),
            'saldos_bancos': saldos_banco,
        })
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@bp.route('/api/banco/sincronizar', methods=['POST'])
def sincronizar_banco():
    """Importa movimientos desde la primera conexión bancaria activa (compatibilidad)."""
    try:
        eid, err = _requiere_empresa()
        if err:
            return err
        conn = EmpresaBancoConexion.query.filter_by(empresa_id=eid, activa=True).order_by(
            EmpresaBancoConexion.id,
        ).first()
        if not conn:
            conn_data = _env_fintoc_creds()
            if eid == _empresa_default_id() and any(conn_data.values()):
                cuenta = _obtener_cuenta_banco_santander(eid)
                conn = EmpresaBancoConexion(
                    empresa_id=eid,
                    nombre='Santander Cta Cte',
                    fintoc_api_key=conn_data.get('fintoc_api_key'),
                    fintoc_link_token=conn_data.get('fintoc_link_token'),
                    fintoc_account_id=conn_data.get('fintoc_account_id'),
                    cuenta_contable_id=cuenta.id,
                    activa=True,
                )
                db.session.add(conn)
                db.session.flush()
            else:
                return jsonify({'error': 'No hay conexiones bancarias activas. Agregue una en Bancos.'}), 400
        resultado = _sincronizar_conexion_banco(conn, eid)
        db.session.commit()
        return jsonify(resultado)
    except BancoIntegrationError as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 502
    except Exception as e:
        db.session.rollback()
        red = mensaje_error_red_fintoc(e)
        if red:
            return jsonify({'error': red}), 502
        return jsonify({'error': 'Error al sincronizar banco. Intente de nuevo.'}), 500


@bp.route('/api/bancos/sincronizar-todos', methods=['POST'])
def sincronizar_todos_bancos():
    """Sincroniza todas las conexiones bancarias activas de la empresa."""
    try:
        eid, err = _requiere_empresa()
        if err:
            return err
        conexiones = EmpresaBancoConexion.query.filter_by(empresa_id=eid, activa=True).order_by(
            EmpresaBancoConexion.id,
        ).all()
        if not conexiones:
            return jsonify({'error': 'No hay conexiones bancarias activas'}), 400
        resultados = []
        total_insertados = 0
        for conn in conexiones:
            try:
                r = _sincronizar_conexion_banco(conn, eid)
                total_insertados += r.get('insertados', 0)
                resultados.append(r)
            except BancoIntegrationError as e:
                resultados.append({
                    'banco_id': conn.id,
                    'banco_nombre': conn.nombre,
                    'error': str(e),
                    'insertados': 0,
                })
        db.session.commit()
        return jsonify({
            'mensaje': f'Sincronización completada ({len(conexiones)} cuenta(s))',
            'insertados_total': total_insertados,
            'resultados': resultados,
        })
    except Exception as e:
        db.session.rollback()
        red = mensaje_error_red_fintoc(e)
        if red:
            return jsonify({'error': red}), 502
        return jsonify({'error': str(e)}), 500


@bp.route('/api/bancos/<int:banco_id>/sincronizar', methods=['POST'])
def sincronizar_banco_id(banco_id):
    """Sincroniza una conexión bancaria específica."""
    try:
        eid, err = _requiere_empresa()
        if err:
            return err
        conn = EmpresaBancoConexion.query.filter_by(id=banco_id, empresa_id=eid).first_or_404()
        resultado = _sincronizar_conexion_banco(conn, eid)
        db.session.commit()
        return jsonify(resultado)
    except BancoIntegrationError as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 502
    except Exception as e:
        db.session.rollback()
        red = mensaje_error_red_fintoc(e)
        if red:
            return jsonify({'error': red}), 502
        return jsonify({'error': str(e)}), 500


@bp.route('/api/banco/movimientos', methods=['GET'])
def listar_movimientos_banco():
    """Últimos movimientos del extracto Fintoc (banco_movimientos)."""
    try:
        eid, err = _requiere_empresa()
        if err:
            return err
        limite = request.args.get('limite', 50, type=int)
        banco_id = request.args.get('banco_id', type=int)
        query = BancoMovimiento.query.filter_by(empresa_id=eid)
        if banco_id:
            conn = EmpresaBancoConexion.query.filter_by(id=banco_id, empresa_id=eid).first_or_404()
            query = query.filter_by(conexion_id=conn.id)
        query = query.order_by(BancoMovimiento.fecha.desc(), BancoMovimiento.id.desc())
        if limite > 0:
            query = query.limit(limite)
        return jsonify([_banco_movimiento_a_dict(m) for m in query.all()])
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@bp.route('/api/banco/movimientos', methods=['DELETE'])
def limpiar_movimientos_banco():
    """Elimina el extracto bancario (banco_movimientos). Conciliación queda vacía hasta reimportar/sincronizar."""
    try:
        eid, err = _requiere_empresa()
        if err:
            return err
        banco_id = request.args.get('banco_id', type=int)
        if request.is_json and request.json and banco_id is None:
            banco_id = request.json.get('banco_id')
            if banco_id is not None:
                banco_id = int(banco_id)
        query = BancoMovimiento.query.filter_by(empresa_id=eid)
        if banco_id:
            conn = EmpresaBancoConexion.query.filter_by(id=banco_id, empresa_id=eid).first_or_404()
            query = query.filter_by(conexion_id=conn.id)
        eliminados = query.delete(synchronize_session=False)
        db.session.commit()
        return jsonify({
            'mensaje': f'Se eliminaron {eliminados} movimiento(s) del extracto',
            'eliminados': eliminados,
        })
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 500


@bp.route('/api/cuentas', methods=['GET', 'POST'])
def manejar_cuentas():
    try:
        eid, err = _requiere_empresa()
        if err:
            return err
        if request.method == 'POST':
            data = request.json or {}
            campos, error = _validar_datos_cuenta(data, eid)
            if error:
                return jsonify({'error': error}), 400
            nueva = Cuenta(empresa_id=eid, **campos)
            db.session.add(nueva)
            db.session.commit()
            return jsonify({
                'mensaje': 'Cuenta creada',
                'cuenta': _cuenta_a_dict(nueva, nueva.saldo_inicial or 0.0),
            }), 201

        tipo = request.args.get('tipo')
        con_saldos = _param_bool(request.args.get('con_saldos'))
        query = Cuenta.query.filter_by(empresa_id=eid).order_by(Cuenta.categoria, Cuenta.nombre)
        if tipo == 'gasto':
            query = query.filter_by(categoria='gasto')
        elif tipo == 'remuneracion':
            query = query.filter(
                Cuenta.categoria == 'gasto',
                Cuenta.nombre.like('Remuneracion trabajador%'),
            )
        cuentas = query.all()
        if con_saldos:
            movimientos = Movimiento.query.filter_by(empresa_id=eid).all()
            flujo = {f['id']: f['saldo'] for f in calcular_flujo_financiero(cuentas, movimientos)}
            return jsonify([_cuenta_a_dict(c, flujo.get(c.id, 0.0)) for c in cuentas])
        return jsonify([_cuenta_a_dict(c) for c in cuentas])
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 500


@bp.route('/api/cuentas/categorias', methods=['GET'])
def get_categorias_cuenta():
    return jsonify(CATEGORIAS_CUENTA)


def _resumen_mensual_por_cuenta(cuentas, movimientos) -> list[dict]:
    """Suma del año imputada a cada cuenta destino, igual que remuneraciones pagadas.

    En patrimonio_socio el resumen es neto: entra el retiro (destino) y sale el
    aporte hacia banco u otra cuenta (origen), para que transferencias como
    Socio → Santander aparezcan en la fila del socio.
    """
    por_id = {
        c.id: {
            'id': c.id,
            'nombre': c.nombre,
            'categoria': c.categoria,
            'moneda': c.moneda or 'CLP',
            'meses': [0.0] * 12,
            'total': 0.0,
            'actividad': False,
        }
        for c in cuentas
    }

    def _imputar(cuenta_id, mes, monto):
        fila = por_id.get(cuenta_id)
        if fila is None:
            return
        if 1 <= mes <= 12:
            fila['meses'][mes - 1] += monto
        fila['total'] += monto
        fila['actividad'] = True

    for m in movimientos:
        if not _movimiento_afecta_contabilidad(m) or not m.fecha_movimiento:
            continue
        monto = float(m.monto_pesos or 0)
        mes = m.fecha_movimiento.month
        _imputar(m.cta_destino_id, mes, monto)
        origen = por_id.get(m.cta_origen_id)
        if origen is not None and origen['categoria'] == 'patrimonio_socio':
            _imputar(m.cta_origen_id, mes, -monto)
    filas = []
    for fila in por_id.values():
        if not fila['actividad']:
            continue
        fila.pop('actividad', None)
        filas.append(fila)
    filas.sort(key=lambda r: (r['nombre'] or '').lower())
    return filas


@bp.route('/api/cuentas/resumen-mensual', methods=['GET'])
def get_resumen_mensual_cuentas():
    """Total mensual imputado a cada cuenta destino. Socios en neto."""
    try:
        eid, err = _requiere_empresa()
        if err:
            return err
        anio = request.args.get('anio', type=int) or date.today().year
        if anio < 2000:
            return jsonify({'error': 'anio inválido'}), 400

        cuentas = Cuenta.query.filter_by(empresa_id=eid).order_by(Cuenta.nombre).all()
        inicio = date(anio, 1, 1)
        fin = date(anio + 1, 1, 1)
        movimientos = Movimiento.query.filter(
            Movimiento.empresa_id == eid,
            Movimiento.fecha_movimiento >= inicio,
            Movimiento.fecha_movimiento < fin,
        ).all()
        resumen = _resumen_mensual_por_cuenta(cuentas, movimientos)
        totales_por_moneda: dict[str, dict] = {}
        for fila in resumen:
            acc = totales_por_moneda.setdefault(fila['moneda'], {
                'moneda': fila['moneda'],
                'meses': [0.0] * 12,
                'monto': 0.0,
            })
            for i, monto in enumerate(fila['meses']):
                acc['meses'][i] += monto
            acc['monto'] += fila['total']
        orden_moneda = {'CLP': 0, 'USD': 1}
        totales = sorted(
            totales_por_moneda.values(),
            key=lambda t: (orden_moneda.get(t['moneda'], 9), t['moneda']),
        )
        anios_rows = db.session.query(
            extract('year', Movimiento.fecha_movimiento)
        ).filter(
            Movimiento.empresa_id == eid,
            Movimiento.estado == 'Activo',
            Movimiento.fecha_movimiento.isnot(None),
        ).distinct().all()
        anios = sorted({int(y) for (y,) in anios_rows if y}, reverse=True)
        if anio not in anios:
            anios.append(anio)
            anios.sort(reverse=True)
        return jsonify({
            'anio': anio,
            'anios': anios,
            'cuentas': resumen,
            'totales': totales,
        })
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 500


@bp.route('/api/cuentas/<int:cuenta_id>', methods=['GET', 'PUT', 'DELETE'])
def manejar_cuenta(cuenta_id):
    eid, err = _requiere_empresa()
    if err:
        return err
    cuenta = Cuenta.query.filter_by(empresa_id=eid, id=cuenta_id).first_or_404()
    try:
        if request.method == 'GET':
            movimientos = Movimiento.query.filter_by(empresa_id=eid).all()
            saldo = calcular_balance_cuenta(cuenta.id, movimientos, cuenta.saldo_inicial or 0.0)
            return jsonify(_cuenta_a_dict(cuenta, saldo))

        if request.method == 'DELETE':
            motivo = _cuenta_en_uso(cuenta_id, eid)
            if motivo:
                return jsonify({'error': f'No se puede eliminar: la cuenta {motivo}'}), 400
            db.session.delete(cuenta)
            db.session.commit()
            return jsonify({'mensaje': 'Cuenta eliminada'})

        data = request.json or {}
        campos, error = _validar_datos_cuenta(data, eid, cuenta_id=cuenta_id)
        if error:
            return jsonify({'error': error}), 400
        for clave, valor in campos.items():
            setattr(cuenta, clave, valor)
        db.session.commit()
        movimientos = Movimiento.query.filter_by(empresa_id=eid).all()
        saldo = calcular_balance_cuenta(cuenta.id, movimientos, cuenta.saldo_inicial or 0.0)
        return jsonify({'mensaje': 'Cuenta actualizada', 'cuenta': _cuenta_a_dict(cuenta, saldo)})
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 500


@bp.route('/api/movimientos/<int:mov_id>', methods=['GET', 'PUT', 'DELETE'])
def manejar_movimiento(mov_id):
    eid, err = _requiere_empresa()
    if err:
        return err
    mov = Movimiento.query.filter_by(empresa_id=eid, id=mov_id).first_or_404()

    if request.method == 'GET':
        return jsonify(_movimiento_a_dict(mov))

    if request.method == 'DELETE':
        proyecto_id = mov.proyecto_id
        era_ep = mov.clase == 'estado_pago'
        _desvincular_gasto_cesion_si_aplica(mov)
        # Liberar extracto bancario vinculado (evita fallo de FK)
        vinculados = BancoMovimiento.query.filter_by(
            empresa_id=eid, movimiento_id=mov.id,
        ).all()
        for bm in vinculados:
            bm.movimiento_id = None
            if bm.estado_conciliacion == 'conciliado':
                bm.estado_conciliacion = 'pendiente'
        db.session.delete(mov)
        if era_ep and proyecto_id:
            from estados_pago_service import renumerar_eps_proyecto
            renumerar_eps_proyecto(proyecto_id, eid)
        db.session.commit()
        proyectos = _recalcular_proyectos(eid, proyecto_id)
        return jsonify({
            'mensaje': 'Movimiento eliminado',
            'proyectos': [_proyecto_montos_dict(p) for p in proyectos],
        })

    data = request.json
    proyecto_prev = mov.proyecto_id
    _aplicar_datos_movimiento(mov, data)
    db.session.commit()
    proyectos = _recalcular_proyectos(eid, proyecto_prev, mov.proyecto_id)
    return jsonify({
        'mensaje': 'Movimiento actualizado',
        'movimiento': _movimiento_a_dict(mov),
        'proyectos': [_proyecto_montos_dict(p) for p in proyectos],
    })


@bp.route('/api/movimientos/<int:mov_id>/duplicar', methods=['POST'])
def duplicar_movimiento(mov_id):
    eid, err = _requiere_empresa()
    if err:
        return err
    original = Movimiento.query.filter_by(empresa_id=eid, id=mov_id).first_or_404()
    copia = Movimiento(
        empresa_id=eid,
        fecha_movimiento=original.fecha_movimiento,
        fecha_estado_pago=original.fecha_estado_pago,
        fecha_facturacion=original.fecha_facturacion,
        monto_pesos=original.monto_pesos,
        monto_uf=original.monto_uf,
        valor_uf=original.valor_uf,
        centro_costo=original.centro_costo,
        estado='Activo',
        clase=original.clase,
        cta_origen_id=original.cta_origen_id,
        cta_destino_id=original.cta_destino_id,
        transaccion=original.transaccion,
        descripcion=(original.descripcion or '') + ' (copia)',
        numero_factura=original.numero_factura,
        status_pago=original.status_pago,
        condicion_pago_dias=original.condicion_pago_dias or 30,
        proyecto_id=original.proyecto_id,
        numero_ep=original.numero_ep,
        atencion_de=original.atencion_de,
        notas_ep=original.notas_ep,
        intro_ep=original.intro_ep,
        incluir_iva=original.incluir_iva,
        template_html=original.template_html,
        monto_ingreso_cesion=original.monto_ingreso_cesion,
    )
    db.session.add(copia)
    db.session.flush()
    if copia.status_pago == 'Cedida':
        _sincronizar_gasto_cesion(copia, {
            'monto_ingreso_cesion': copia.monto_ingreso_cesion,
        }, None)
    if copia.clase == 'estado_pago' and copia.proyecto_id:
        from estados_pago_service import renumerar_eps_proyecto
        renumerar_eps_proyecto(copia.proyecto_id, eid)
    db.session.commit()
    proyectos = _recalcular_proyectos(eid, copia.proyecto_id)
    return jsonify({
        'mensaje': 'Movimiento duplicado',
        'id': copia.id,
        'proyectos': [_proyecto_montos_dict(p) for p in proyectos],
    }), 201


@bp.route('/api/movimientos', methods=['GET', 'POST'])
def manejar_movimientos():
    eid, err = _requiere_empresa()
    if err:
        return err
    if request.method == 'POST':
        data = request.json
        clase = data.get('clase', 'general')
        if clase == 'estado_pago':
            mov = _crear_estado_pago(int(data['proyecto_id']), data, eid)
        elif clase == 'gasto':
            mov = _crear_gasto(int(data['proyecto_id']), data, eid)
        else:
            origen = Cuenta.query.filter_by(empresa_id=eid, id=int(data['origen_id'])).first_or_404()
            destino = Cuenta.query.filter_by(empresa_id=eid, id=int(data['destino_id'])).first_or_404()
            tipo = calcular_transaccion(origen.categoria, destino.categoria)
            centro = data.get('centro_costo', 'Administración')
            proyecto_id = data.get('proyecto_id')
            if proyecto_id:
                proyecto_id = int(proyecto_id)
                proyecto = Proyecto.query.filter_by(empresa_id=eid, id=proyecto_id).first_or_404()
                centro = proyecto.nombre
            clase_mov = (
                'estado_pago'
                if tipo == 'Ingreso' and _nombre_cuenta_es_clientes(origen.nombre)
                else 'general'
            )
            mov = Movimiento(
                empresa_id=eid,
                fecha_movimiento=_parse_fecha(data['fecha']),
                fecha_estado_pago=_parse_fecha(data.get('fecha_estado_pago')),
                fecha_facturacion=_parse_fecha(data.get('fecha_facturacion')),
                monto_pesos=float(data['monto']),
                centro_costo=centro,
                clase=clase_mov,
                cta_origen_id=origen.id,
                cta_destino_id=destino.id,
                transaccion=tipo,
                descripcion=data.get('descripcion'),
                numero_factura=data.get('numero_factura'),
                proyecto_id=proyecto_id,
                status_pago=(
                    data.get('status_pago')
                    or ('Por enviar' if clase_mov == 'estado_pago' else None)
                ),
            )
            db.session.add(mov)
        db.session.commit()
        proyectos = _recalcular_proyectos(eid, mov.proyecto_id)
        return jsonify({
            'mensaje': 'Movimiento registrado',
            'id': mov.id,
            'proyectos': [_proyecto_montos_dict(p) for p in proyectos],
        }), 201

    query = Movimiento.query.filter_by(empresa_id=eid)
    query = _filtrar_movimientos_query(query, request.args)
    query = _ordenar_movimientos(query, request.args.get('sort'), request.args.get('order'))
    page, per_page = _parse_pagination_args()
    page_items, total, page = _paginate_query(query, page, per_page)
    conciliados = _ids_movimientos_conciliados(eid)
    return _paginated_json(
        [_movimiento_a_dict(m, conciliados) for m in page_items],
        total,
        page,
        per_page,
    )


@bp.route('/api/importar', methods=['POST'])
def importar_datos():
    """Importa CLIENTES, PROYECTOS y MOVIMIENTOS desde el Excel maestro."""
    from importar_excel import importar_desde_excel, DEFAULT_XLSX
    eid, err = _requiere_empresa()
    if err:
        return err
    reset = request.args.get('reset', '1') == '1'
    path = request.json.get('archivo') if request.is_json and request.json else str(DEFAULT_XLSX)
    try:
        stats = importar_desde_excel(path, reset=reset, empresa_id=eid)
        return jsonify(stats)
    except FileNotFoundError as e:
        return jsonify({'error': str(e)}), 404
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@bp.route('/api/sii/documentos', methods=['GET'])
def sii_listar_documentos():
    """Lista DTEs emitidos en un mes (parámetros: mes, anio)."""
    eid, err = _requiere_empresa()
    if err:
        return err
    mes = request.args.get('mes', type=int)
    anio = request.args.get('anio', type=int)
    if not mes or not anio:
        return jsonify({'error': 'Parámetros mes (1-12) y anio son requeridos'}), 400
    try:
        client = _sii_client_for_empresa(eid)
        documentos = client.obtener_dtes_emitidos(mes, anio)
        return jsonify(documentos)
    except SIIIntegrationError as e:
        return jsonify({'error': str(e)}), _http_status_sii_error(str(e))


@bp.route('/api/sii/emitir', methods=['POST'])
def sii_emitir_documento():
    """Emite un DTE y registra el movimiento contable asociado."""
    eid, err = _requiere_empresa()
    if err:
        return err
    data = request.json or {}
    campos = ('rut_receptor', 'razon_social', 'detalle', 'monto')
    faltantes = [c for c in campos if not data.get(c)]
    if faltantes:
        return jsonify({'error': f'Campos requeridos: {", ".join(faltantes)}'}), 400

    try:
        client = _sii_client_for_empresa(eid)
        dte = client.emitir_factura(
            rut_receptor=data['rut_receptor'],
            razon_social=data['razon_social'],
            detalle=data['detalle'],
            monto=float(data['monto']),
            tipo_documento=int(data.get('tipo_documento', 33)),
            pagado=bool(data.get('pagado', False)),
        )
        mov = _registrar_movimiento_desde_dte(data, dte, eid)
        db.session.commit()
        _recalcular_proyectos(eid, getattr(mov, 'proyecto_id', None))
        return jsonify({
            'mensaje': 'DTE emitido y movimiento registrado',
            'dte': dte,
            'movimiento_id': mov.id,
            'tipo_contable': 'Ingreso' if data.get('pagado') else 'Por cobrar',
        }), 201
    except SIIIntegrationError as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), _http_status_sii_error(str(e))
    except (ValueError, TypeError) as e:
        db.session.rollback()
        return jsonify({'error': f'Datos inválidos: {e}'}), 400
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 500


@bp.route('/api/uf', methods=['GET', 'POST'])
def manejar_uf():
    try:
        if request.method == 'POST':
            data = request.json or {}
            if not data.get('fecha') or data.get('valor') is None:
                return jsonify({'error': 'Campos requeridos: fecha, valor'}), 400
            fecha = _parse_fecha(data['fecha'])
            if not fecha:
                return jsonify({'error': 'fecha inválida (use YYYY-MM-DD)'}), 400
            valor = float(data['valor'])
            if valor <= 0:
                return jsonify({'error': 'valor debe ser mayor a 0'}), 400
            reg = _guardar_uf(fecha, valor)
            return jsonify({'mensaje': 'UF guardada', 'uf': _valor_uf_a_dict(reg)}), 201

        fecha_param = request.args.get('fecha')
        if fecha_param:
            fecha = _parse_fecha(fecha_param)
            if not fecha:
                return jsonify({'error': 'fecha inválida (use YYYY-MM-DD)'}), 400
            valor, fecha_usada, _ = _obtener_uf_para_fecha(fecha, auto_fetch=True)
            if valor is None:
                return jsonify({'error': f'Sin valor UF para {fecha_param}'}), 404
            return jsonify({
                'fecha': fecha_usada.strftime('%Y-%m-%d'),
                'valor': valor,
                'solicitada': fecha_param,
            })

        registros = ValorUF.query.order_by(ValorUF.fecha.desc()).all()
        return jsonify([_valor_uf_a_dict(v) for v in registros])
    except (ValueError, TypeError) as e:
        db.session.rollback()
        return jsonify({'error': f'Datos inválidos: {e}'}), 400
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 500


@bp.route('/api/uf/hoy', methods=['GET'])
def uf_hoy():
    try:
        return jsonify(_uf_hoy())
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@bp.route('/api/uf/<int:uf_id>', methods=['PUT', 'DELETE'])
def manejar_uf_id(uf_id):
    reg = ValorUF.query.get_or_404(uf_id)
    try:
        if request.method == 'DELETE':
            db.session.delete(reg)
            db.session.commit()
            return jsonify({'mensaje': 'UF eliminada'})

        data = request.json or {}
        if data.get('fecha'):
            reg.fecha = _parse_fecha(data['fecha'])
        if data.get('valor') is not None:
            reg.valor = float(data['valor'])
        db.session.commit()
        return jsonify({'mensaje': 'UF actualizada', 'uf': _valor_uf_a_dict(reg)})
    except (ValueError, TypeError) as e:
        db.session.rollback()
        return jsonify({'error': f'Datos inválidos: {e}'}), 400
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 500


@bp.route('/api/conciliacion-bancaria', methods=['GET'])
def obtener_conciliacion_bancaria():
    """Estado de conciliación: extracto bancario vs movimientos contables."""
    try:
        eid, err = _requiere_empresa()
        if err:
            return err
        conexion_id = request.args.get('conexion_id', type=int)
        if not conexion_id:
            return jsonify({'error': 'conexion_id es obligatorio'}), 400
        from services.conciliacion_bancaria_service import obtener_estado_conciliacion
        estado = obtener_estado_conciliacion(
            conexion_id,
            eid,
            fecha_desde=_parse_fecha(request.args.get('fecha_desde') or ''),
            fecha_hasta=_parse_fecha(request.args.get('fecha_hasta') or ''),
            tolerancia_dias=request.args.get('tolerancia_dias', 5, type=int),
        )
        return jsonify(estado)
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@bp.route('/api/conciliacion-bancaria/importar', methods=['POST'])
def importar_conciliacion_cartola():
    """Importa cartola bancaria desde Excel (.xlsx)."""
    tmp_path = None
    uploaded = False
    try:
        eid, err = _requiere_empresa()
        if err:
            return err
        conexion_id = request.form.get('conexion_id', type=int) or (
            (request.json or {}).get('conexion_id') if request.is_json else None
        )
        if not conexion_id:
            return jsonify({'error': 'conexion_id es obligatorio'}), 400

        archivo = request.files.get('archivo') or request.files.get('file')
        if archivo and archivo.filename:
            nombre = secure_filename(archivo.filename)
            if not nombre.lower().endswith(('.xlsx', '.xls')):
                return jsonify({'error': 'El archivo debe ser Excel (.xlsx o .xls)'}), 400
            suffix = Path(nombre).suffix or '.xlsx'
            with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
                archivo.save(tmp.name)
                tmp_path = tmp.name
                uploaded = True
        elif request.is_json and request.json:
            path = (request.json.get('archivo') or '').strip()
            if not path or not Path(path).is_file():
                return jsonify({'error': 'Debe enviar un archivo Excel o la ruta archivo en JSON'}), 400
            tmp_path = path
        else:
            return jsonify({'error': 'Debe adjuntar el archivo Excel de la cartola'}), 400

        from services.conciliacion_bancaria_service import importar_cartola_desde_excel
        stats = importar_cartola_desde_excel(tmp_path, conexion_id, eid)
        db.session.commit()
        return jsonify(stats)
    except ValueError as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 400
    except FileNotFoundError as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 404
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 500
    finally:
        if uploaded and tmp_path:
            try:
                Path(tmp_path).unlink(missing_ok=True)
            except OSError:
                pass


@bp.route('/api/conciliacion-bancaria/ejecutar', methods=['POST'])
def ejecutar_conciliacion_bancaria():
    """Emparejamiento automático por monto y fecha."""
    try:
        eid, err = _requiere_empresa()
        if err:
            return err
        data = request.json or {}
        conexion_id = data.get('conexion_id')
        if not conexion_id:
            return jsonify({'error': 'conexion_id es obligatorio'}), 400
        from services.conciliacion_bancaria_service import ejecutar_conciliacion_automatica
        stats = ejecutar_conciliacion_automatica(
            int(conexion_id),
            eid,
            tolerancia_dias=int(data.get('tolerancia_dias', 3)),
            solo_exactos=bool(data.get('solo_exactos', True)),
        )
        db.session.commit()
        return jsonify(stats)
    except ValueError as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 400
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 500


@bp.route('/api/conciliacion-bancaria/vincular', methods=['POST'])
def vincular_conciliacion_bancaria():
    try:
        eid, err = _requiere_empresa()
        if err:
            return err
        data = request.json or {}
        banco_id = data.get('banco_id')
        movimiento_id = data.get('movimiento_id')
        if not banco_id or not movimiento_id:
            return jsonify({'error': 'banco_id y movimiento_id son obligatorios'}), 400
        from services.conciliacion_bancaria_service import vincular_movimiento
        result = vincular_movimiento(int(banco_id), int(movimiento_id), eid)
        db.session.commit()
        return jsonify(result)
    except ValueError as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 400
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 500


@bp.route('/api/conciliacion-bancaria/desvincular', methods=['POST'])
def desvincular_conciliacion_bancaria():
    try:
        eid, err = _requiere_empresa()
        if err:
            return err
        data = request.json or {}
        banco_id = data.get('banco_id')
        if not banco_id:
            return jsonify({'error': 'banco_id es obligatorio'}), 400
        from services.conciliacion_bancaria_service import desvincular_movimiento
        result = desvincular_movimiento(int(banco_id), eid)
        db.session.commit()
        return jsonify(result)
    except ValueError as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 400
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 500


@bp.route('/api/conciliacion-bancaria/ignorar', methods=['POST'])
def ignorar_conciliacion_bancaria():
    try:
        eid, err = _requiere_empresa()
        if err:
            return err
        data = request.json or {}
        banco_id = data.get('banco_id')
        if not banco_id:
            return jsonify({'error': 'banco_id es obligatorio'}), 400
        from services.conciliacion_bancaria_service import ignorar_movimiento_banco
        result = ignorar_movimiento_banco(int(banco_id), eid, ignorar=bool(data.get('ignorar', True)))
        db.session.commit()
        return jsonify(result)
    except ValueError as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 400
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 500


@bp.route('/api/conciliacion-bancaria/crear-movimiento', methods=['POST'])
def crear_movimiento_conciliacion_bancaria():
    """Crea movimiento contable desde línea bancaria pendiente y la concilia."""
    try:
        eid, err = _requiere_empresa()
        if err:
            return err
        data = request.json or {}
        banco_id = data.get('banco_id')
        if not banco_id:
            return jsonify({'error': 'banco_id es obligatorio'}), 400
        from services.conciliacion_bancaria_service import crear_movimiento_desde_linea_banco
        result = crear_movimiento_desde_linea_banco(
            int(banco_id),
            eid,
            contraparte_cuenta_id=int(data['contraparte_cuenta_id']) if data.get('contraparte_cuenta_id') else None,
            descripcion=(data.get('descripcion') or '').strip() or None,
            centro_costo=(data.get('centro_costo') or 'Administración').strip(),
            proyecto_id=int(data['proyecto_id']) if data.get('proyecto_id') else None,
        )
        db.session.commit()
        return jsonify(result), 201
    except ValueError as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 400
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 500

