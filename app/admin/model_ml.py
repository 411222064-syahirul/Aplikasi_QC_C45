import os
import joblib
from datetime import datetime
from flask import Blueprint, jsonify, request, render_template, current_app
from flask_login import login_required, current_user

from app import c45_algoritma as c45

from app.models import db, MLModel, Dataset, DatasetRecord, QcHold, ModelMetrics, DecisionRule, DecisionAction, DefectCategory, ProductCategory
from app.auth import require_role
from .qc_hold import log_audit

bp = Blueprint('admin_model_ml', __name__, url_prefix='/admin')

# Pastikan folder ml_models ada
MODELS_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), 'ml_models')
os.makedirs(MODELS_DIR, exist_ok=True)


@bp.route('/model-c45')
@login_required
@require_role('admin')
def model_c45_page():
    datasets = Dataset.query.filter_by(type='TRAIN').all()
    return render_template('admin/model_c45.html', datasets=datasets)


@bp.route('/decision-tree')
@login_required
@require_role('admin')
def decision_tree_page():
    return render_template('admin/decision_tree.html')


@bp.route('/api/models', methods=['GET'])
@login_required
@require_role('admin', 'kepala_qc')
def get_models():
    models = MLModel.query.order_by(MLModel.created_at.desc()).all()
    res = []
    for m in models:
        d = m.to_dict()
        metrics = ModelMetrics.query.filter_by(model_id=m.id).all()
        train_mx = {}
        test_mx = {}
        cv_mx = {}
        for mx in metrics:
            val = float(mx.metric_value) if mx.metric_value is not None else 0.0
            if mx.dataset_type == 'TEST':
                test_mx[mx.metric_name] = val
            elif mx.dataset_type == 'CV':
                cv_mx[mx.metric_name] = val
            else:
                train_mx[mx.metric_name] = val
        d['metrics'] = train_mx
        d['test_metrics'] = test_mx
        d['cv_metrics'] = cv_mx
        # Attach dataset name
        if m.dataset_id:
            ds = Dataset.query.get(m.dataset_id)
            d['dataset_name'] = ds.name if ds else '—'
            d['dataset_record_count'] = ds.record_count if ds else 0
        else:
            d['dataset_name'] = '—'
            d['dataset_record_count'] = 0
        # Attach decision rules text
        rule = DecisionRule.query.filter_by(model_id=m.id).first()
        d['rules_text'] = rule.rule_text if rule else None
        res.append(d)
    return jsonify(res)


@bp.route('/api/models/train', methods=['POST'])
@login_required
@require_role('admin')
def train_model():
    data = request.json
    dataset_ids = data.get('dataset_ids', [])
    model_name = data.get('name')

    if not dataset_ids or not model_name:
        return jsonify({'error': 'Dataset dan Nama Model wajib diisi'}), 400

    if not isinstance(dataset_ids, list):
        dataset_ids = [dataset_ids]

    datasets = Dataset.query.filter(Dataset.id.in_(dataset_ids)).all()
    if not datasets:
        return jsonify({'error': 'Dataset tidak ditemukan'}), 404

    # Jika memilih lebih dari 1 dataset, buat Dataset gabungan secara otomatis
    if len(datasets) > 1:
        merged_ds = Dataset(
            name=f"Merged: {', '.join([ds.name for ds in datasets])[:150]}",
            type='TRAIN',
            description=f"Gabungan dari: {', '.join([ds.name for ds in datasets])}"
        )
        db.session.add(merged_ds)
        db.session.flush()

        # Gabungkan record dataset (dedupe berdasarkan identitas sampel)
        seen_keys = set()
        for src in DatasetRecord.query.filter(DatasetRecord.dataset_id.in_(dataset_ids)).all():
            if src.sample_key in seen_keys:
                continue
            seen_keys.add(src.sample_key)
            db.session.add(src.clone_to(merged_ds.id, source='MERGE'))

        merged_ds.record_count = len(seen_keys)
        db.session.flush()

        primary_dataset_id = merged_ds.id
    else:
        primary_dataset_id = datasets[0].id

    # Ambil record dataset (tabel dataset_record — terpisah dari qc_hold)
    records = DatasetRecord.query.filter_by(dataset_id=primary_dataset_id).all()

    if len(records) < 10:
        return jsonify({'error': 'Jumlah record pada dataset terlalu sedikit (minimal 10)'}), 400

    # Susun data latih: 3 atribut kategorikal + kelas YES/NO 
    data_latih = [d for d in (c45.data_dari_record(r) for r in records) if d]
    if len(data_latih) < 10:
        return jsonify({'error': 'Dataset tidak memiliki cukup data berlabel tindakan koreksi (minimal 10).'}), 400

    # Parameter opsional dari form (Max Depth & Min Samples Split)
    max_depth = data.get('max_depth')
    max_depth = int(max_depth) if max_depth is not None and str(max_depth).strip() != '' else None
    min_samples_split = data.get('min_samples_split')
    min_samples_split = (int(min_samples_split)
                         if min_samples_split is not None and str(min_samples_split).strip() != '' else 2)

    # Latih C4.5 (Entropy & Gain terbesar, pemecahan banyak cabang)
    bundle = c45.latih(data_latih, max_depth=max_depth, min_samples_split=min_samples_split)

    # Metrik pada data latih (kelas positif = NO / Tidak Layak)
    aktual = [d['label'] for d in data_latih]
    hasil = [c45.prediksi(bundle, d)['label'] for d in data_latih]
    m = c45.metrik(aktual, hasil)
    acc, prec, rec, f1 = m['accuracy'], m['precision'], m['recall'], m['f1']

    # Simpan model (file .joblib berisi pohon C4.5 dalam bentuk dict)
    model_filename = f"model_c45_{datetime.now().strftime('%Y%m%d%H%M%S%f')}.joblib"  # mikrodetik: nama file tidak bentrok
    model_path = os.path.join(MODELS_DIR, model_filename)
    joblib.dump(bundle, model_path)

    info = c45.info_pohon(bundle['pohon'])
    new_model = MLModel(
        name=model_name,
        algorithm='C4.5',
        version='2.0',
        trained_at=datetime.utcnow(),
        dataset_id=primary_dataset_id,
        model_file_path=model_path,
        parameters={'kriteria': 'gain', 'max_depth': max_depth,
                    'min_samples_split': min_samples_split,
                    'jumlah_aturan': len(bundle['aturan']), 'kedalaman': info['kedalaman']},
        is_active=False
    )
    db.session.add(new_model)
    db.session.flush()

    for m_name, m_val in [('Accuracy', acc), ('Precision', prec), ('Recall', rec), ('F1-Score', f1)]:
        db.session.add(ModelMetrics(model_id=new_model.id, metric_name=m_name, metric_value=m_val, dataset_type='TRAIN'))

    # Aturan IF-THEN + ringkasan perhitungan Gain Ratio
    db.session.add(DecisionRule(
        model_id=new_model.id,
        rule_text=c45.teks_model(bundle),
        support=len(data_latih),
        confidence=acc
    ))

    db.session.commit()
    log_audit('TRAIN_MODEL', 'models', new_model.id, {'name': model_name, 'accuracy': float(acc),
                                                       'jumlah_aturan': len(bundle['aturan'])})

    return jsonify({
        'success': True,
        'model': new_model.to_dict(),
        'metrics': {
            'Accuracy': float(acc), 'Precision': float(prec), 'Recall': float(rec), 'F1-Score': float(f1)
        }
    }), 201


@bp.route('/api/models/<int:id>/activate', methods=['POST'])
@login_required
@require_role('admin')
def activate_model(id):
    # Nonaktifkan semua model dulu
    MLModel.query.update({MLModel.is_active: False})

    model = MLModel.query.get_or_404(id)
    model.is_active = True
    db.session.commit()
    log_audit('ACTIVATE_MODEL', 'models', id)
    return jsonify({'success': True, 'message': f'Model {model.name} diaktifkan'})


@bp.route('/api/models/<int:id>', methods=['DELETE'])
@login_required
@require_role('admin')
def delete_model(id):
    model = MLModel.query.get_or_404(id)
    if model.is_active:
        return jsonify({'error': 'Model aktif tidak dapat dihapus. Aktifkan model lain terlebih dahulu.'}), 400

    # Hapus file fisik .joblib
    try:
        if model.model_file_path and os.path.exists(model.model_file_path):
            os.remove(model.model_file_path)
    except Exception as e:
        current_app.logger.warning(f'Gagal hapus file model: {e}')

    model_name = model.name
    db.session.delete(model)
    db.session.commit()
    log_audit('DELETE_MODEL', 'models', id, {'name': model_name})
    return jsonify({'success': True, 'message': f'Model "{model_name}" berhasil dihapus'})


def muat_bundle(model_record):
    """Baca file model. Mengembalikan (bundle, pesan_error)."""
    if not model_record.model_file_path or not os.path.exists(model_record.model_file_path):
        return None, f'File fisik model "{model_record.name}" tidak ditemukan di server.'
    bundle = joblib.load(model_record.model_file_path)
    if not c45.bundle_valid(bundle):
        return None, (f'Model "{model_record.name}" dibuat dengan versi lama (scikit-learn). '
                      'Silakan latih ulang model di menu Model C4.5.')
    return bundle, None


@bp.route('/api/models/<int:id>/tree', methods=['GET'])
@login_required
@require_role('admin')
def get_model_tree(id):
    model_record = MLModel.query.get_or_404(id)
    bundle, err = muat_bundle(model_record)
    if err:
        return jsonify({'error': err}), 404

    rule_record = DecisionRule.query.filter_by(model_id=id).first()
    return jsonify({
        'tree': c45.pohon_echarts(bundle['pohon']),
        'rules': rule_record.rule_text if rule_record else c45.teks_model(bundle),
    })


@bp.route('/api/models/<int:id>/cross-validation', methods=['POST'])
@login_required
@require_role('admin')
def cross_validate_model(id):
    """
    Skenario C: stratified k-fold cross validation (default k = 10, random_state = 42)
    pada Dataset Training model ini, dengan parameter C4.5 yang sama.
    Setiap fold: latih C4.5 pada (k-1) bagian, uji pada 1 bagian; hasil akhir = rata-rata fold.
    """
    from sklearn.model_selection import StratifiedKFold

    model_record = MLModel.query.get_or_404(id)
    k = int((request.json or {}).get('k') or 10)
    if not model_record.dataset_id:
        return jsonify({'error': 'Model ini tidak memiliki Dataset Training.'}), 400

    records = DatasetRecord.query.filter_by(dataset_id=model_record.dataset_id).order_by(DatasetRecord.id).all()
    data_all = [d for d in (c45.data_dari_record(r) for r in records) if d]
    labels = [d['label'] for d in data_all]
    jml_yes, jml_no = labels.count('YES'), labels.count('NO')
    if min(jml_yes, jml_no) < k:
        ds = Dataset.query.get(model_record.dataset_id)
        return jsonify({'error': (
            f'Model "{model_record.name}" dilatih dari dataset "{ds.name if ds else "-"}" berisi {len(labels)} data '
            f'(YES {jml_yes}, NO {jml_no}). {k}-fold cross validation membutuhkan minimal {k} data pada setiap kelas. '
            f'Skenario C dijalankan pada model yang dilatih dari rekap lengkap 2.740 data (YES 2.498, NO 242), '
            f'bukan pada model 50 sampel.')}), 400

    param = model_record.parameters or {}
    max_depth = param.get('max_depth')
    min_samples_split = param.get('min_samples_split') or 2

    folds = []
    pembagi = StratifiedKFold(n_splits=k, shuffle=True, random_state=42)
    for nomor, (i_latih, i_uji) in enumerate(pembagi.split(list(range(len(data_all))), labels), 1):
        bundle = c45.latih([data_all[i] for i in i_latih], max_depth=max_depth, min_samples_split=min_samples_split)
        uji = [data_all[i] for i in i_uji]
        m = c45.metrik([d['label'] for d in uji], [c45.prediksi(bundle, d)['label'] for d in uji])
        folds.append({'fold': nomor, 'jumlah_latih': len(i_latih), 'jumlah_uji': len(i_uji),
                      'jumlah_aturan': len(bundle['aturan']), 'tp': m['tp'], 'tn': m['tn'], 'fp': m['fp'], 'fn': m['fn'],
                      'accuracy': m['accuracy'], 'precision': m['precision'], 'recall': m['recall'],
                      'f1': m['f1'], 'f1_macro': m['f1_macro'], 'mcc': m['mcc']})

    kunci = ['accuracy', 'precision', 'recall', 'f1', 'f1_macro', 'mcc']
    rata = {kk: sum(f[kk] for f in folds) / len(folds) for kk in kunci}
    rata['sd_accuracy'] = (sum((f['accuracy'] - rata['accuracy']) ** 2 for f in folds) / (len(folds) - 1)) ** 0.5

    ModelMetrics.query.filter_by(model_id=model_record.id, dataset_type='CV').delete()
    for nama, kk in [('Accuracy', 'accuracy'), ('Precision', 'precision'), ('Recall', 'recall'),
                     ('F1-Score', 'f1'), ('F1-Macro', 'f1_macro'), ('MCC', 'mcc'), ('SD Accuracy', 'sd_accuracy')]:
        db.session.add(ModelMetrics(model_id=model_record.id, metric_name=nama, metric_value=rata[kk], dataset_type='CV'))
    db.session.commit()
    log_audit('CROSS_VALIDATION', 'models', model_record.id, {'k': k, 'accuracy': round(rata['accuracy'], 4)})

    return jsonify({'model': model_record.name, 'k': k, 'jumlah_data': len(data_all), 'folds': folds, 'rata_rata': rata})


@bp.route('/api/models/evaluate', methods=['POST'])
@login_required
@require_role('admin')
def evaluate_model():
    """
    Evaluasi model klasifikasi C4.5 terhadap Dataset Testing (kelas positif = NO / Tidak Layak):
    1. Kualitas model: Accuracy, Precision, Recall, F1-Score, Confusion Matrix, metrik per kelas
    2. Generalisasi: data unseen vs data yang juga ada di Dataset Training
    3. Deteksi overfitting: perbandingan metrik Training vs Testing
    """
    data = request.json or {}
    dataset_id = data.get('dataset_id')
    model_id = data.get('model_id')

    if not dataset_id:
        return jsonify({'error': 'Pilih Dataset Testing terlebih dahulu.'}), 400
    test_ds = Dataset.query.get(dataset_id)
    if not test_ds:
        return jsonify({'error': 'Dataset Testing tidak ditemukan.'}), 404

    if model_id:
        target_model = MLModel.query.get(model_id)
    else:
        target_model = (MLModel.query.filter_by(is_active=True).first()
                        or MLModel.query.order_by(MLModel.created_at.desc()).first())
    if not target_model:
        return jsonify({'error': 'Belum ada model C4.5 yang tersedia. Silakan latih model terlebih dahulu.'}), 400

    bundle, err = muat_bundle(target_model)
    if err:
        return jsonify({'error': err}), 404

    train_keys, train_ds_name = set(), '—'
    if target_model.dataset_id:
        train_ds = Dataset.query.get(target_model.dataset_id)
        if train_ds:
            train_ds_name = train_ds.name
        train_keys = {r.sample_key for r in DatasetRecord.query.filter_by(dataset_id=target_model.dataset_id).all()}

    records = DatasetRecord.query.filter_by(dataset_id=dataset_id).all()
    if len(records) == 0:
        return jsonify({'error': f'Dataset "{test_ds.name}" masih kosong. Tambahkan record atau unggah data terlebih dahulu.'}), 400

    # ── Klasifikasi setiap record uji ───────────────────────────────────────────
    detail, aktual, hasil, yakin, in_train = [], [], [], [], []
    for r in records:
        d = c45.data_dari_record(r)
        if not d:
            continue
        p = c45.prediksi(bundle, d)
        aktual.append(d['label']); hasil.append(p['label']); yakin.append(p['keyakinan'])
        in_train.append(r.sample_key in train_keys)
        sev_num = min(3, max(1, r.defect_severity if r.defect_severity is not None else 1))
        aksi = r.decision_action
        detail.append({
            'record_id': r.id,
            'qc_hold_id': r.qc_hold_id,
            'source': r.source,
            'qc_code': r.record_code,
            'product_category': r.product_category.name if r.product_category else '-',
            'defect_category': r.defect_category.name if r.defect_category else '-',
            'defect_severity': sev_num,
            'defect_severity_label': c45.SEVERITY_LABEL[sev_num],
            'actual_action': f"{d['label']} ({aksi.code})" if aksi else d['label'],
            'actual_code': d['label'],
            'predicted_action': c45.NAMA_KELAS[p['label']],
            'predicted_code': p['label'],
            'rule_code': p['kode_aturan'],
            'rule_path': ' -> '.join(p['jalur']),
            'confidence': round(p['keyakinan'] * 100, 1),
            'is_correct': d['label'] == p['label'],
            'in_train': in_train[-1],
        })

    if not detail:
        return jsonify({'error': 'Dataset tidak memiliki record dengan tindakan koreksi (Decision Action) yang valid.'}), 400

    m = c45.metrik(aktual, hasil)
    acc, prec, rec, f1 = m['accuracy'], m['precision'], m['recall'], m['f1']
    total_tested = m['jumlah']
    correct_count = m['tp'] + m['tn']
    wrong_count = total_tested - correct_count

    # Metrik training (untuk deteksi overfitting)
    train_metrics_db = {
        mx.metric_name: float(mx.metric_value)
        for mx in ModelMetrics.query.filter_by(model_id=target_model.id, dataset_type='TRAIN').all()
        if mx.metric_value is not None
    }
    train_acc = train_metrics_db.get('Accuracy', acc)
    train_prec = train_metrics_db.get('Precision', prec)
    train_rec = train_metrics_db.get('Recall', rec)
    train_f1 = train_metrics_db.get('F1-Score', f1)
    rule_rec = DecisionRule.query.filter_by(model_id=target_model.id).first()
    train_support = rule_rec.support if (rule_rec and rule_rec.support) else bundle.get('jumlah_latih', len(train_keys))

    # Generalisasi (unseen vs overlap) 
    overlap_count = sum(in_train)
    unseen_count = total_tested - overlap_count
    unseen_ratio = round(unseen_count / total_tested * 100, 1) if total_tested else 0.0
    if unseen_count:
        m_unseen = c45.metrik([a for a, t in zip(aktual, in_train) if not t],
                              [h for h, t in zip(hasil, in_train) if not t])
        unseen_acc, unseen_f1 = m_unseen['accuracy'], m_unseen['f1']
    else:
        unseen_acc, unseen_f1 = acc, f1
    avg_confidence = sum(yakin) / len(yakin)

    # ── Deteksi overfitting ─────────────────────────────────────────────────────
    acc_gap, f1_gap = train_acc - acc, train_f1 - f1
    prec_gap, rec_gap = train_prec - prec, train_rec - rec
    penalty = max(0.0, acc_gap) * 0.6 + max(0.0, f1_gap) * 0.4
    gen_score = round(max(0.0, min(1.0, ((acc + f1) / 2.0) - penalty)) * 100, 1)
    if acc_gap > 0.15:
        ov_label, ov_badge = 'Indikasi Overfitting', 'danger'
        ov_summary = (f'Akurasi training {train_acc * 100:.1f}% jauh di atas akurasi testing {acc * 100:.1f}%. '
                      'Aturan C4.5 terlalu menyesuaikan data latih.')
        ov_recs = ['Batasi Max Depth atau naikkan Min Samples Split, lalu latih ulang.',
                   'Tambah jumlah data latih agar setiap cabang memiliki cukup data.']
    elif acc_gap > 0.08:
        ov_label, ov_badge = 'Perlu Diperhatikan', 'warning'
        ov_summary = (f'Selisih akurasi training dan testing {acc_gap * 100:.1f} poin. '
                      'Model cukup baik, tetapi masih ada gejala overfitting ringan.')
        ov_recs = ['Bandingkan dengan model yang memakai Max Depth lebih kecil.']
    else:
        ov_label, ov_badge = 'Generalisasi Baik', 'success'
        ov_summary = (f'Akurasi testing {acc * 100:.1f}% dengan selisih {acc_gap * 100:.1f} poin dari training. '
                      'Aturan C4.5 berlaku baik pada data uji.')
        ov_recs = []
    if rec < 0.9:
        ov_recs.append(f'Recall kelas NO (Tidak Layak) {rec * 100:.1f}%: kasus DISPOSAL yang lolos '
                       'diklasifikasikan YES perlu ditinjau Kepala QC.')

    # Confusion matrix 2x2 & metrik per kelas 
    urutan = ['YES', 'NO']
    cm = [[sum(1 for a, h in zip(aktual, hasil) if a == ka and h == kh) for kh in urutan] for ka in urutan]
    class_report = []
    for kelas in urutan:
        tp_c = sum(1 for a, h in zip(aktual, hasil) if a == kelas and h == kelas)
        support_c = aktual.count(kelas)
        pred_c = hasil.count(kelas)
        prec_c = tp_c / pred_c if pred_c else 0.0
        rec_c = tp_c / support_c if support_c else 0.0
        f1_c = 2 * prec_c * rec_c / (prec_c + rec_c) if (prec_c + rec_c) else 0.0
        class_report.append({
            'class_id': kelas, 'label': c45.NAMA_KELAS[kelas], 'code': kelas,
            'precision': round(prec_c, 4), 'recall': round(rec_c, 4), 'f1_score': round(f1_c, 4),
            'support': support_c, 'predicted_count': pred_c, 'correct_count': tp_c,
        })

    # Kompleksitas pohon & kontribusi atribut 
    info = c45.info_pohon(bundle['pohon'])
    kontribusi = c45.kepentingan_atribut(bundle['pohon'])
    importances = sorted([
        {'feature': a, 'label': c45.NAMA_ATRIBUT[a], 'importance': round(v * 100, 2)}
        for a, v in kontribusi.items()
    ], key=lambda x: x['importance'], reverse=True)
    tree_info = {
        'max_depth_actual': info['kedalaman'],
        'n_leaves': info['daun'],
        'n_nodes': info['simpul'],
        'n_rules': len(bundle['aturan']),
        'feature_importances': importances,
    }

    # Simpan metrik pengujian terbaru (dataset_type='TEST')
    ModelMetrics.query.filter_by(model_id=target_model.id, dataset_type='TEST').delete()
    for m_name, m_val in [('Accuracy', acc), ('Precision', prec), ('Recall', rec), ('F1-Score', f1)]:
        db.session.add(ModelMetrics(model_id=target_model.id, metric_name=m_name,
                                    metric_value=m_val, dataset_type='TEST'))
    db.session.commit()

    log_audit('EVALUATE_MODEL', 'models', target_model.id, {
        'dataset_id': dataset_id, 'dataset_name': test_ds.name,
        'test_accuracy': round(acc, 4), 'train_accuracy': round(train_acc, 4),
    })

    return jsonify({
        'accuracy': acc, 'precision': prec, 'recall': rec, 'f1_score': f1,
        'total_tested': total_tested, 'correct_count': correct_count, 'wrong_count': wrong_count,
        'mcc': round(m['mcc'], 4),
        'model': {
            'id': target_model.id, 'name': target_model.name, 'algorithm': target_model.algorithm,
            'version': target_model.version, 'is_active': target_model.is_active,
            'trained_at': str(target_model.trained_at) if target_model.trained_at else None,
            'train_dataset_name': train_ds_name, 'train_support': train_support,
        },
        'dataset': {
            'id': test_ds.id, 'name': test_ds.name, 'description': test_ds.description,
            'record_count': test_ds.record_count,
        },
        'train_metrics': {
            'accuracy': round(train_acc, 4), 'precision': round(train_prec, 4),
            'recall': round(train_rec, 4), 'f1_score': round(train_f1, 4), 'support': train_support,
        },
        'test_metrics': {
            'accuracy': round(acc, 4), 'precision': round(prec, 4), 'recall': round(rec, 4),
            'f1_score': round(f1, 4),
            'precision_macro': round(m['precision_macro'], 4), 'recall_macro': round(m['recall_macro'], 4),
            'f1_macro': round(m['f1_macro'], 4), 'mcc': round(m['mcc'], 4), 'support': total_tested,
            'tp': m['tp'], 'tn': m['tn'], 'fp': m['fp'], 'fn': m['fn'],
        },
        'generalization': {
            'generalization_score': gen_score, 'unseen_count': unseen_count, 'overlap_count': overlap_count,
            'unseen_ratio': unseen_ratio, 'unseen_accuracy': round(unseen_acc, 4),
            'unseen_f1': round(unseen_f1, 4), 'avg_confidence': round(avg_confidence * 100, 1),
        },
        'overfitting': {
            'acc_gap': round(acc_gap, 4), 'f1_gap': round(f1_gap, 4),
            'prec_gap': round(prec_gap, 4), 'rec_gap': round(rec_gap, 4),
            'label': ov_label, 'badge': ov_badge, 'summary': ov_summary, 'recommendations': ov_recs,
        },
        'confusion_matrix': {'labels': [c45.NAMA_KELAS[k] for k in urutan], 'matrix': cm},
        'class_report': class_report,
        'tree_info': tree_info,
        'prediction_details': detail,
    })
