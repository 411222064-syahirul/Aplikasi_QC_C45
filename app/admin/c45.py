"""
Halaman Klasifikasi C4.5 (Admin & Kepala QC).

Model C4.5 mengklasifikasikan QC Hold berstatus OPEN ke kelas:
  YES = Layak (tindakan DISPOSISI / REWORK, lanjut proses produksi)
  NO  = Tidak Layak (tindakan DISPOSAL)
Hasil klasifikasi ditampilkan sebagai preview (kelas, keyakinan daun, aturan, jalur pohon).
Kepala QC/Admin yang memutuskan: hanya bila tombol "Konfirmasi" ditekan, status QC Hold
diperbarui sama seperti pengisian "Hasil Perbaikan" OK/NG pada menu QC Hold.
"""
from datetime import datetime
from flask import Blueprint, jsonify, request, render_template
from flask_login import login_required, current_user
import os
import joblib

from app.models import db, MLModel, DecisionRecord, QcHold, DecisionAction
from app.auth import require_role
from app import c45_algoritma as c45
from .qc_hold import log_audit

bp = Blueprint('admin_c45', __name__, url_prefix='/admin')


@bp.route('/klasifikasi-c45')
@bp.route('/proses-keputusan')
@bp.route('/c45')
@login_required
@require_role('admin', 'kepala_qc')
def c45_page():
    return render_template('admin/c45.html')


# ─── Helper: kelas YES / NO dari DecisionAction ───────────────────
def get_decision_status(action: DecisionAction) -> str:
    """'NO' untuk DISPOSAL/SCRAP, 'YES' untuk REWORK/DISPOSISI/REPAIR."""
    if not action:
        return 'NO'
    return c45.status_dari_tindakan(action.code, action.label)


# ─── Helper: model aktif ──────────────────────────────────────────
def _load_active_model():
    """Returns (bundle, active_model, error_response_tuple)"""
    active_model = MLModel.query.filter_by(is_active=True).first()
    if not active_model:
        return None, None, (jsonify({'error': 'Belum ada model C4.5 yang aktif. Silakan aktifkan model terlebih dahulu.'}), 400)
    if not active_model.model_file_path or not os.path.exists(active_model.model_file_path):
        return None, None, (jsonify({'error': 'File fisik model tidak ditemukan di server.'}), 404)
    bundle = joblib.load(active_model.model_file_path)
    if not c45.bundle_valid(bundle):
        return None, None, (jsonify({'error': f'Model aktif "{active_model.name}" dibuat dengan versi lama (scikit-learn). '
                                              'Latih ulang model di menu Model C4.5 lalu aktifkan.'}), 400)
    return bundle, active_model, None


def _process_single(bundle, qc: QcHold):
    """Klasifikasi C4.5 untuk satu QC Hold. Returns dict hasil prediksi."""
    return c45.prediksi(bundle, c45.atribut_dari_objek(qc))


# ─── API: QC Hold OPEN ────────────────────────────────────────────
@bp.route('/api/c45/open-qcs', methods=['GET'])
@login_required
@require_role('admin', 'kepala_qc')
def get_open_qcs():
    records = (
        QcHold.query
        .filter(QcHold.status == 'OPEN', ~QcHold.qc_code.like('QC-IMP-%'))
        .order_by(QcHold.created_at.desc())
        .all()
    )
    return jsonify([r.to_dict() for r in records])


# ─── API: Klasifikasi (preview, belum disimpan) ───────────────────
@bp.route('/api/c45/batch', methods=['POST'])
@login_required
@require_role('admin', 'kepala_qc')
def batch_process():
    data = request.json or {}
    qc_ids = data.get('qc_hold_ids', [])
    if not qc_ids:
        return jsonify({'error': 'Pilih minimal 1 QC Hold untuk diklasifikasikan'}), 400

    bundle, active_model, err = _load_active_model()
    if err:
        return err

    results = []
    for qc_id in qc_ids:
        qc = QcHold.query.get(qc_id)
        if not qc or qc.status != 'OPEN':
            continue
        p = _process_single(bundle, qc)
        kelas = p['label']
        results.append({
            'qc_hold_id':       qc.id,
            'qc_code':          qc.qc_code,
            'part_no':          qc.part_no or '-',
            'product_category': qc.product_category.name if qc.product_category else '-',
            'defect_category':  qc.defect_category.name if qc.defect_category else '-',
            'defect_severity':  qc.defect_severity,
            'action_id':        None,
            'action_label':     'YES · Layak' if kelas == 'YES' else 'NO · Tidak Layak',
            'action_code':      kelas,
            'decision_status':  kelas,               # hasil klasifikasi: 'YES' / 'NO'
            'probability':      round(p['keyakinan'] * 100),
            'rule_code':        p['kode_aturan'] or '-',
            'rule_path':        ' -> '.join(p['jalur']),
            'perlu_tinjau':     p['perlu_tinjau'],
            'alasan':           p['alasan'],
            'saran':            'Lanjut produksi' if kelas == 'YES' else 'DISPOSAL',
            'is_disposal':      kelas == 'NO',
        })

    return jsonify({'results': results, 'model_name': active_model.name})


# ─── API: Konfirmasi Kepala QC ────────────────────────────────────
@bp.route('/api/c45/confirm', methods=['POST'])
@login_required
@require_role('admin', 'kepala_qc')
def confirm_decisions():
    """
    Kepala QC/Admin mengonfirmasi hasil klasifikasi. Klasifikasi dihitung ulang di server
    (tidak memercayai nilai dari browser), lalu QC Hold diperbarui seperti "Hasil Perbaikan":
      YES -> CLOSE, lanjut proses produksi
      NO  -> CLOSE, tindakan DISPOSAL
    """
    data = request.json or {}
    items = data.get('items', [])
    if not items:
        return jsonify({'error': 'Tidak ada hasil klasifikasi untuk dikonfirmasi'}), 400

    bundle, active_model, err = _load_active_model()
    if err:
        return err

    disposal = DecisionAction.query.filter(DecisionAction.code.like('%DISPOSAL%')).first()
    confirmed_count = 0
    for item in items:
        qc = QcHold.query.get(item.get('qc_hold_id'))
        if not qc or qc.status != 'OPEN':
            continue

        p = _process_single(bundle, qc)
        kelas = p['label']

        qc.decision_status = kelas
        qc.status = 'CLOSE'
        if kelas == 'NO':
            if disposal:
                qc.decision_action_id = disposal.id
            qc.notes = 'Tidak lanjut produksi (klasifikasi C4.5: NO / Tidak Layak, dikonfirmasi Kepala QC)'
        else:
            qc.notes = 'Lanjut proses produksi (klasifikasi C4.5: YES / Layak, dikonfirmasi Kepala QC)'
        qc.action_taken_by = current_user.id
        qc.action_taken_at = datetime.utcnow()
        qc.updated_by = current_user.id

        rec = DecisionRecord(
            model_id=active_model.id,
            qc_hold_id=qc.id,
            action_id=qc.decision_action_id,
            probability=round(p['keyakinan'], 4),
            processed_by=current_user.id,
            processed_at=datetime.utcnow(),
            details={'kelas': kelas, 'aturan': p['kode_aturan'], 'jalur': p['jalur'],
                     'perlu_tinjau': p['perlu_tinjau']},
        )
        db.session.add(rec)
        db.session.flush()
        qc.c45_record_id = rec.id
        confirmed_count += 1

    db.session.commit()
    log_audit('CONFIRM_CLASSIFICATION', 'qc_hold', 0, {'confirmed_count': confirmed_count})
    return jsonify({'success': True, 'confirmed': confirmed_count})
