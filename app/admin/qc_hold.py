from datetime import datetime
from flask import Blueprint, jsonify, request, render_template
from flask_login import login_required, current_user
from sqlalchemy import desc
from app.models import db, QcHold, DefectCategory, DecisionAction, ProductCategory, User, AuditLog
from app.import_qc import import_qc_hold_excel, FileImportError
from app.auth import require_role
 
bp = Blueprint('admin_qc', __name__, url_prefix='/admin')
 
def log_audit(action, target_table, target_id, details=None):
    log = AuditLog(
        user_id=current_user.id, action=action,
        target_table=target_table, target_id=str(target_id), details=details
    )
    db.session.add(log)
    db.session.commit()
 
@bp.route('/qc-hold')
@login_required
@require_role('admin', 'kepala_qc')
def qc_hold_page():
    categories = DefectCategory.query.all()
    actions = DecisionAction.query.all()
    product_categories = ProductCategory.query.all()
    return render_template('admin/qc_hold.html',
                           categories=categories,
                           actions=actions,
                           product_categories=product_categories)
 
@bp.route('/api/qc-hold', methods=['GET'])
@login_required
@require_role('admin', 'kepala_qc')
def get_qc_holds():
    """Admin & Kepala QC: melihat semua QC Hold (bukan data import)."""
    q = QcHold.query.filter(~QcHold.qc_code.like('QC-IMP-%'))
    records = q.order_by(desc(QcHold.created_at)).all()
    return jsonify([r.to_dict() for r in records])
 
@bp.route('/api/qc-hold', methods=['POST'])
@login_required
@require_role('admin', 'kepala_qc')
def create_qc_hold():
    data = request.json
 
    status = 'OPEN'
    decision_status = None
    if data.get('decision_action_id'):
        da = DecisionAction.query.get(data.get('decision_action_id'))
        if da:
            is_disp = ('DISPOSAL' in da.code.upper() or 'SCRAP' in da.code.upper())
            decision_status = 'NO' if is_disp else 'YES'
            if 'DOWNGRADE' in da.code.upper() or is_disp:
                status = 'CLOSE'
 
    # Generate qc_code safely against deletions
    today_str = datetime.now().strftime('%Y%m%d')
    qcs = QcHold.query.filter(QcHold.qc_code.like(f'QC-{today_str}-%')).all()
    max_seq = 0
    for q in qcs:
        try:
            seq = int(q.qc_code.split('-')[-1])
            if seq > max_seq:
                max_seq = seq
        except ValueError:
            pass
    new_seq = max_seq + 1
    qc_code = f"QC-{today_str}-{new_seq:04d}"
 
    insp_date = data.get('inspection_date')
    if insp_date and isinstance(insp_date, str):
        insp_date = insp_date.replace('T', ' ')
        if len(insp_date) == 16:
            insp_date += ':00'
 
    qty_tot = int(data.get('qty_total') or 0)
    qty_ng_val = int(data.get('qty_ng') or 0)
    if qty_ng_val > qty_tot:
        return jsonify({'error': 'QTY Defect (NG) tidak boleh lebih besar dari QTY Planning (Total).'}), 400
 
    qc = QcHold(
        qc_code=qc_code,
        part_no=data.get('part_no'),
        product_category_id=data.get('product_category_id'),
        inspection_date=insp_date,
        defect_category_id=data.get('defect_category_id'),
        defect_severity=data.get('defect_severity'),
        defect_description=data.get('defect_description'),
        qty_total=qty_tot,
        qty_ng=qty_ng_val,
        qty_ok=(qty_tot - qty_ng_val),
        decision_action_id=data.get('decision_action_id'),
        decision_status=decision_status,
        status=status,
        notes=data.get('notes'),
        operator_id=current_user.id,
        created_by=current_user.id,
        updated_by=current_user.id,
        action_taken_by=current_user.id,
        action_taken_at=datetime.utcnow()
    )
    db.session.add(qc)
    db.session.commit()
    log_audit('CREATE', 'qc_hold', qc.id, {'qc_code': qc.qc_code})
    return jsonify(qc.to_dict()), 201
 
@bp.route('/api/qc-hold/<int:id>', methods=['PUT'])
@login_required
@require_role('admin', 'kepala_qc')
def update_qc_hold(id):
    """Hanya admin dan kepala_qc yang bisa mengedit QC Hold."""
    qc = QcHold.query.get_or_404(id)
    if qc.status == 'CLOSE':
        return jsonify({'error': 'Data sudah CLOSE dan tidak bisa diubah.'}), 400
    data = request.json
 
    qc.product_category_id = data.get('product_category_id', qc.product_category_id)
    qc.part_no = data.get('part_no', qc.part_no)
    new_insp_date = data.get('inspection_date')
    if new_insp_date and isinstance(new_insp_date, str):
        new_insp_date = new_insp_date.replace('T', ' ')
        if len(new_insp_date) == 16:
            new_insp_date += ':00'
        qc.inspection_date = new_insp_date
 
    qc.defect_category_id = data.get('defect_category_id', qc.defect_category_id)
    qc.defect_severity = data.get('defect_severity', qc.defect_severity)
    qc.defect_description = data.get('defect_description', qc.defect_description)
 
    qty_tot = data.get('qty_total') if data.get('qty_total') is not None else qc.qty_total
    qty_ng_val = data.get('qty_ng') if data.get('qty_ng') is not None else qc.qty_ng
    qc.qty_total = int(qty_tot or 0)
    qc.qty_ng = int(qty_ng_val or 0)
    if qc.qty_ng > qc.qty_total:
        return jsonify({'error': 'QTY Defect (NG) tidak boleh lebih besar dari QTY Planning (Total).'}), 400
    qc.qty_ok = qc.qty_total - qc.qty_ng
    qc.decision_action_id = data.get('decision_action_id', qc.decision_action_id)
    if qc.decision_action_id:
        da = DecisionAction.query.get(qc.decision_action_id)
        if da:
            is_disp = ('DISPOSAL' in da.code.upper() or 'SCRAP' in da.code.upper())
            qc.decision_status = 'NO' if is_disp else 'YES'
    qc.notes = data.get('notes', qc.notes)
 
    hasil = data.get('hasil_perbaikan')
    if hasil == 'OK':
        qc.status = 'CLOSE'
        qc.decision_status = 'YES'
        qc.action_taken_by = current_user.id
        qc.action_taken_at = datetime.utcnow()
        qc.notes = "lanjut proses produksi" + (f"\n{qc.notes}" if qc.notes else "")
    elif hasil == 'NG':
        qc.status = 'CLOSE'
        qc.decision_status = 'NO'
        qc.action_taken_by = current_user.id
        qc.action_taken_at = datetime.utcnow()
        disp = DecisionAction.query.filter(DecisionAction.code.like('%DISPOSAL%')).first()
        if disp:
            qc.decision_action_id = disp.id
        qc.notes = "Tidak lanjut produksi" + (f"\n{qc.notes}" if qc.notes else "")
 
    qc.updated_by = current_user.id
    if 'decision_action_id' in data and data['decision_action_id']:
        qc.action_taken_by = current_user.id
        qc.action_taken_at = datetime.utcnow()
 
    db.session.commit()
    log_audit('UPDATE', 'qc_hold', qc.id)
    return jsonify(qc.to_dict())
 
@bp.route('/api/qc-hold/<int:id>', methods=['DELETE'])
@login_required
@require_role('admin', 'kepala_qc')
def delete_qc_hold(id):
    """Admin bisa menghapus semua QC Hold; Kepala QC hanya yang masih OPEN."""
    qc = QcHold.query.get_or_404(id)
    if current_user.role.name == 'kepala_qc' and qc.status != 'OPEN':
        return jsonify({'error': 'Data berstatus CLOSE tidak dapat dihapus oleh Kepala QC.'}), 403
    db.session.delete(qc)
    db.session.commit()
    log_audit('DELETE', 'qc_hold', id)
    return jsonify({'success': True})
 
@bp.route('/api/qc-hold/import', methods=['POST'])
@login_required
@require_role('admin', 'kepala_qc')
def import_qc_hold_admin():
    if 'file' not in request.files:
        return jsonify({'error': 'Tidak ada file yang diunggah'}), 400
    
    file = request.files['file']
    if file.filename == '':
        return jsonify({'error': 'File tidak valid'}), 400
        
    try:
        imported_count = import_qc_hold_excel(file, current_user.id)
    except FileImportError as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 400
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': f'Gagal memproses file: {str(e)}'}), 500

    log_audit('IMPORT', 'qc_hold', 0, {'imported_count': imported_count})
    return jsonify({'success': True, 'imported_count': imported_count}), 201
 
