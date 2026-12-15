"""
Algoritma C4.5 (klasifikasi) untuk QC Hold produk Not Good (NG) — PT SS HEP.

Modul ini menggantikan DecisionTreeClassifier (scikit-learn) pada versi sebelumnya
(CART: pemisahan biner dengan ambang angka). Langkah perhitungan mengikuti jurnal
rujukan Santoso & Sekardiana (Algoritma C4.5 untuk kelayakan pemberian kredit):

1. Entropy(S)  = -Σ p_i · log2(p_i)                         (entropy total & per kategori)
2. Gain(S, A)  = Entropy(S) - Σ (|Sj| / |S|) · Entropy(Sj)   (gain setiap atribut)
3. Atribut dengan nilai Gain TERBESAR menjadi simpul (node 1 = akar, lalu node cabang).
4. Atribut kategorikal dipecah ke banyak cabang (satu cabang per kategori).
5. Perhitungan diulang pada setiap cabang sampai semua kasus masuk ke satu kelas,
   atribut habis, Gain tidak positif, atau batas Max Depth / Min Samples Split tercapai.
   Daun diberi kelas mayoritas; bila Layak dan Tidak Layak sama banyak, kelas
   mengikuti mayoritas simpul induk.
6. Setiap jalur akar-daun menjadi aturan "JIKA ... MAKA ...".

Atribut : Kategori Produk, Jenis Masalah (kategori defect), Severity Level
Kelas   : YES (Layak)       = tindakan DISPOSISI / REWORK / REPAIR
          NO  (Tidak Layak) = tindakan DISPOSAL / SCRAP
Model hanya mengklasifikasikan. Keputusan tindakan koreksi tetap diambil Kepala QC.

Modul ini murni Python (tanpa pustaka luar) agar mudah dibaca dan dicek.
"""
import math
from collections import Counter

ALGORITMA = 'C4.5'
VERSI_BUNDLE = 2

ATRIBUT = ['severity', 'jenis_masalah', 'kategori_produk']
NAMA_ATRIBUT = {
    'severity': 'Severity Level',
    'jenis_masalah': 'Jenis Masalah',
    'kategori_produk': 'Kategori Produk',
}
SEVERITY_LABEL = {1: 'LOW', 2: 'MEDIUM', 3: 'HIGH'}
URUTAN_SEVERITY = {'LOW': 1, 'MEDIUM': 2, 'HIGH': 3}
KELAS_POSITIF = 'NO'          # kelas Tidak Layak dipakai sebagai kelas positif saat evaluasi
NAMA_KELAS = {'YES': 'YES (Layak)', 'NO': 'NO (Tidak Layak)'}
EPS = 1e-12


# ─── Persiapan data ─────────────────────────────────────────────────────────────
def status_dari_tindakan(code, label=''):
    """DISPOSAL/SCRAP -> 'NO', tindakan lain (DISPOSISI, REWORK, REPAIR, ...) -> 'YES'."""
    teks = ((code or '') + ' ' + (label or '')).upper()
    return 'NO' if ('DISPOSAL' in teks or 'SCRAP' in teks) else 'YES'


def severity_label(nilai):
    try:
        nilai = int(nilai)
    except (TypeError, ValueError):
        nilai = 1
    return SEVERITY_LABEL[min(3, max(1, nilai))]


def atribut_dari_objek(obj):
    """Ambil 3 atribut C4.5 dari objek QcHold atau DatasetRecord."""
    return {
        'kategori_produk': (obj.product_category.name.strip().upper()
                            if getattr(obj, 'product_category', None) else 'LAIN-LAIN'),
        'jenis_masalah': (obj.defect_category.name.strip().upper()
                          if getattr(obj, 'defect_category', None) else 'LAIN-LAIN'),
        'severity': severity_label(getattr(obj, 'defect_severity', None)),
    }


def data_dari_record(rec):
    """DatasetRecord -> dict atribut + label. None bila record belum punya tindakan."""
    aksi = getattr(rec, 'decision_action', None)
    if not getattr(rec, 'decision_action_id', None) or aksi is None:
        return None
    d = atribut_dari_objek(rec)
    d['label'] = status_dari_tindakan(aksi.code, aksi.label)
    return d


def urutkan_nilai(atribut, nilai):
    """Urutan cabang: severity LOW→MEDIUM→HIGH, atribut lain menurut abjad."""
    if atribut == 'severity':
        return sorted(nilai, key=lambda v: (URUTAN_SEVERITY.get(v, 9), v))
    return sorted(nilai)


# ─── Rumus dasar ────────────────────────────────────────────────────────────────
def entropy(labels):
    n = len(labels)
    if n == 0:
        return 0.0
    hasil = 0.0
    for jumlah in Counter(labels).values():
        p = jumlah / n
        hasil -= p * math.log2(p)
    return hasil


def hitung_atribut(data, atribut):
    """Rincian Entropy, Gain, SplitInfo, dan GainRatio satu atribut."""
    n = len(data)
    entropy_s = entropy([d['label'] for d in data])
    kelompok = {}
    for d in data:
        kelompok.setdefault(d[atribut], []).append(d['label'])

    rincian, sisa, split_info = [], 0.0, 0.0
    for nilai in urutkan_nilai(atribut, kelompok):
        labels = kelompok[nilai]
        proporsi = len(labels) / n
        e = entropy(labels)
        sisa += proporsi * e
        split_info -= proporsi * math.log2(proporsi)
        rincian.append({'nilai': nilai, 'jumlah': len(labels),
                        'yes': labels.count('YES'), 'no': labels.count('NO'),
                        'entropy': e, 'bobot_entropy': proporsi * e})
    gain = entropy_s - sisa
    return {'atribut': atribut, 'gain': gain, 'split_info': split_info,
            'gain_ratio': gain / split_info if split_info > 0 else 0.0, 'rincian': rincian}


def label_mayoritas(labels, mayoritas_induk=None):
    yes, no = labels.count('YES'), labels.count('NO')
    if yes == no:
        return mayoritas_induk or 'YES'
    return 'YES' if yes > no else 'NO'


# ─── Pembentukan pohon ──────────────────────────────────────────────────────────
def bangun_pohon(data, atribut_tersisa, mayoritas_induk=None, jalur=(),
                 catatan=None, max_depth=None, min_samples_split=2):
    labels = [d['label'] for d in data]
    mayoritas = label_mayoritas(labels, mayoritas_induk)
    info = {'jumlah': len(data), 'yes': labels.count('YES'), 'no': labels.count('NO'),
            'entropy': entropy(labels), 'label': mayoritas}

    kedalaman = len(jalur)
    if (len(set(labels)) <= 1 or not atribut_tersisa
            or (max_depth is not None and kedalaman >= max_depth)
            or len(data) < max(2, min_samples_split)):
        return dict(info, jenis='daun')

    hasil = [hitung_atribut(data, a) for a in atribut_tersisa]
    rata_gain = sum(h['gain'] for h in hasil) / len(hasil)
    terbaik = max(hasil, key=lambda h: h['gain'])      # Gain terbesar menjadi simpul
    if terbaik['gain'] <= EPS:
        return dict(info, jenis='daun')

    if catatan is not None:
        catatan.append({'jalur': [list(x) for x in jalur], 'info': info, 'atribut': hasil,
                        'rata_gain': rata_gain, 'terpilih': terbaik['atribut']})

    attr = terbaik['atribut']
    sisa_atribut = [a for a in atribut_tersisa if a != attr]
    cabang = {}
    for nilai in urutkan_nilai(attr, {d[attr] for d in data}):
        subset = [d for d in data if d[attr] == nilai]
        cabang[nilai] = bangun_pohon(subset, sisa_atribut, mayoritas, jalur + ((attr, nilai),),
                                     catatan, max_depth, min_samples_split)
    return dict(info, jenis='simpul', atribut=attr, cabang=cabang, gain_ratio=terbaik['gain_ratio'],
                gain=terbaik['gain'])


def latih(data, max_depth=None, min_samples_split=2):
    """Latih model. Mengembalikan bundle (dict) yang disimpan dengan joblib."""
    catatan = []
    pohon = bangun_pohon(data, list(ATRIBUT), catatan=catatan,
                         max_depth=max_depth, min_samples_split=min_samples_split or 2)
    return {
        'algoritma': ALGORITMA, 'versi': VERSI_BUNDLE, 'atribut': list(ATRIBUT),
        'pohon': pohon, 'aturan': ekstrak_aturan(pohon), 'catatan': catatan,
        'parameter': {'max_depth': max_depth, 'min_samples_split': min_samples_split or 2},
        'jumlah_latih': len(data),
    }


def bundle_valid(bundle):
    return isinstance(bundle, dict) and bundle.get('algoritma') == ALGORITMA and 'pohon' in bundle


# ─── Aturan IF–THEN ─────────────────────────────────────────────────────────────
def ekstrak_aturan(pohon):
    aturan = []

    def telusuri(simpul, kondisi):
        if simpul['jenis'] == 'daun':
            aturan.append({'kode': 'R%d' % (len(aturan) + 1), 'kondisi': kondisi,
                           'label': simpul['label'], 'jumlah': simpul['jumlah'],
                           'yes': simpul['yes'], 'no': simpul['no']})
            return
        for nilai, anak in simpul['cabang'].items():
            telusuri(anak, kondisi + [[simpul['atribut'], nilai]])

    telusuri(pohon, [])
    return aturan


def teks_aturan(r):
    syarat = ' DAN '.join('%s = %s' % (NAMA_ATRIBUT[a], v) for a, v in r['kondisi'])
    if not syarat:
        return 'Status = %s' % r['label']
    return 'JIKA %s MAKA Status = %s' % (syarat, r['label'])


# ─── Prediksi (klasifikasi) ─────────────────────────────────────────────────────
def prediksi(bundle, data):
    """
    Klasifikasikan satu data (dict 3 atribut). Hasil:
      label, keyakinan (0-1), kode_aturan, jalur (list teks), perlu_tinjau (bool),
      kondisi (atribut yang dilalui), jumlah/yes/no (kasus pada daun), tidak_dikenal, alasan (1 kalimat)
    """
    pohon, aturan = bundle['pohon'], bundle.get('aturan') or []
    jalur, kondisi, simpul = [], [], pohon
    while simpul['jenis'] == 'simpul':
        attr, nilai = simpul['atribut'], data.get(simpul['atribut'])
        if nilai not in simpul['cabang']:
            jalur.append('%s = %s belum dikenal model -> kelas mayoritas simpul (%s)'
                         % (NAMA_ATRIBUT[attr], nilai, simpul['label']))
            hasil = {'label': simpul['label'], 'jalur': jalur, 'kode_aturan': None,
                     'keyakinan': max(simpul['yes'], simpul['no']) / simpul['jumlah'],
                     'perlu_tinjau': True, 'kondisi': kondisi, 'tidak_dikenal': [attr, nilai],
                     'jumlah': simpul['jumlah'], 'yes': simpul['yes'], 'no': simpul['no']}
            hasil['alasan'] = alasan(hasil)
            return hasil
        jalur.append('%s = %s' % (NAMA_ATRIBUT[attr], nilai))
        kondisi.append([attr, nilai])
        simpul = simpul['cabang'][nilai]
    kode = next((r['kode'] for r in aturan if r['kondisi'] == kondisi), None)
    keyakinan = max(simpul['yes'], simpul['no']) / simpul['jumlah'] if simpul['jumlah'] else 0.0
    seri = simpul['yes'] == simpul['no']
    hasil = {'label': simpul['label'], 'jalur': jalur, 'kode_aturan': kode, 'keyakinan': keyakinan,
             'perlu_tinjau': seri or keyakinan < BATAS_TINJAU, 'kondisi': kondisi, 'tidak_dikenal': None,
             'jumlah': simpul['jumlah'], 'yes': simpul['yes'], 'no': simpul['no']}
    hasil['alasan'] = alasan(hasil)
    return hasil


# Kasus dengan keyakinan di bawah batas ini (atau daun seri / kombinasi baru) ditandai "Tinjau dulu"
BATAS_TINJAU = 0.80
SEBUTAN = {'severity': 'severity', 'jenis_masalah': 'masalah', 'kategori_produk': 'produk'}


def alasan(h):
    """Satu kalimat sederhana yang menjelaskan hasil klasifikasi dari kasus serupa di data latih."""
    syarat = ', '.join('%s %s' % (SEBUTAN[a], v) for a, v in h['kondisi'])
    if h['tidak_dikenal']:
        a, v = h['tidak_dikenal']
        dasar = ' untuk ' + syarat if syarat else ' di data latih'
        return ('%s %s belum pernah tercatat%s. Hasil mengikuti kelompok itu: %d dari %d kasus %s.'
                % (SEBUTAN[a].capitalize(), v, dasar, max(h['yes'], h['no']), h['jumlah'],
                   'layak ditangani' if h['label'] == 'YES' else 'berakhir DISPOSAL'))
    awal = syarat[0].upper() + syarat[1:] if syarat else 'Semua kasus'
    if h['yes'] == h['no']:
        return ('%s: kasus serupa seimbang (%d layak, %d DISPOSAL), hasil mengikuti kelompok di atasnya.'
                % (awal, h['yes'], h['no']))
    benar = h['yes'] if h['label'] == 'YES' else h['no']
    return ('%s: %d dari %d kasus serupa %s.'
            % (awal, benar, h['jumlah'], 'layak ditangani (DISPOSISI/REWORK)' if h['label'] == 'YES'
               else 'berakhir DISPOSAL'))


# ─── Evaluasi ───────────────────────────────────────────────────────────────────
def metrik(aktual, hasil):
    """Confusion matrix dan metrik biner dengan kelas positif = NO (Tidak Layak)."""
    tp = sum(a == 'NO' and p == 'NO' for a, p in zip(aktual, hasil))
    tn = sum(a == 'YES' and p == 'YES' for a, p in zip(aktual, hasil))
    fp = sum(a == 'YES' and p == 'NO' for a, p in zip(aktual, hasil))
    fn = sum(a == 'NO' and p == 'YES' for a, p in zip(aktual, hasil))
    bagi = lambda x, y: x / y if y else 0.0
    n = len(aktual)
    presisi, recall = bagi(tp, tp + fp), bagi(tp, tp + fn)
    f1 = bagi(2 * presisi * recall, presisi + recall)
    presisi_yes, recall_yes = bagi(tn, tn + fn), bagi(tn, tn + fp)
    f1_yes = bagi(2 * presisi_yes * recall_yes, presisi_yes + recall_yes)
    penyebut = math.sqrt((tp + fp) * (tp + fn) * (tn + fp) * (tn + fn))
    return {
        'jumlah': n, 'tp': tp, 'tn': tn, 'fp': fp, 'fn': fn,
        'accuracy': bagi(tp + tn, n), 'precision': presisi, 'recall': recall, 'f1': f1,
        'precision_yes': presisi_yes, 'recall_yes': recall_yes, 'f1_yes': f1_yes,
        'precision_macro': (presisi + presisi_yes) / 2, 'recall_macro': (recall + recall_yes) / 2,
        'f1_macro': (f1 + f1_yes) / 2,
        'mcc': bagi(tp * tn - fp * fn, penyebut),
    }


def info_pohon(pohon):
    """Jumlah simpul, daun, dan kedalaman pohon."""
    if pohon['jenis'] == 'daun':
        return {'simpul': 1, 'daun': 1, 'kedalaman': 0}
    simpul, daun, dalam = 1, 0, 0
    for anak in pohon['cabang'].values():
        i = info_pohon(anak)
        simpul += i['simpul']; daun += i['daun']; dalam = max(dalam, i['kedalaman'])
    return {'simpul': simpul, 'daun': daun, 'kedalaman': dalam + 1}


def kepentingan_atribut(pohon):
    """Kontribusi tiap atribut = Σ (n_simpul/N) · Gain pada simpul yang memakai atribut itu (%)."""
    total_n = pohon['jumlah'] or 1
    skor = {a: 0.0 for a in ATRIBUT}

    def telusuri(s):
        if s['jenis'] == 'simpul':
            skor[s['atribut']] += s['jumlah'] / total_n * s.get('gain', 0.0)
            for anak in s['cabang'].values():
                telusuri(anak)

    telusuri(pohon)
    total = sum(skor.values()) or 1.0
    return {a: v / total for a, v in skor.items()}


# ─── Teks dan visualisasi ───────────────────────────────────────────────────────
def teks_model(bundle, maks=60000):
    """Teks aturan + ringkasan perhitungan, disimpan ke kolom decision_rule.rule_text."""
    pohon, aturan, catatan = bundle['pohon'], bundle['aturan'], bundle.get('catatan') or []
    baris = ['MODEL KLASIFIKASI C4.5 (Entropy dan Gain)',
             'Data latih: %d | YES: %d | NO: %d | Entropy(S) = %.6f'
             % (pohon['jumlah'], pohon['yes'], pohon['no'], pohon['entropy']),
             'Kelas: YES = Layak (DISPOSISI/REWORK), NO = Tidak Layak (DISPOSAL)', '']
    rinci_semua = pohon['jumlah'] <= 500     # rincian per nilai untuk semua simpul bila data latih kecil
    if catatan:
        for nomor, c in enumerate(catatan if rinci_semua else catatan[:1], 1):
            jalur = ' DAN '.join('%s = %s' % (NAMA_ATRIBUT[a], v) for a, v in c['jalur']) or 'AKAR (semua data)'
            inf = c['info']
            baris.append('NODE %d: %s' % (nomor, jalur))
            baris.append('  Total kasus %d | Layak (YES) %d | Tidak Layak (NO) %d | Entropy = %.6f'
                         % (inf['jumlah'], inf['yes'], inf['no'], inf['entropy']))
            for h in c['atribut']:
                baris.append('  %-16s Gain = %.6f%s'
                             % (NAMA_ATRIBUT[h['atribut']], h['gain'],
                                '  <- Gain terbesar' if h['atribut'] == c['terpilih'] else ''))
                for r in h['rincian']:
                    baris.append('      %-22s n=%-4d YES=%-4d NO=%-4d Entropy=%.6f'
                                 % (r['nilai'], r['jumlah'], r['yes'], r['no'], r['entropy']))
            baris.append('')
        if not rinci_semua and len(catatan) > 1:
            baris.append('SIMPUL CABANG')
            for c in catatan[1:]:
                jalur = ' DAN '.join('%s = %s' % (NAMA_ATRIBUT[a], v) for a, v in c['jalur'])
                pilih = next(h for h in c['atribut'] if h['atribut'] == c['terpilih'])
                baris.append('  [%s] -> %s (Gain = %.6f)' % (jalur, NAMA_ATRIBUT[c['terpilih']],
                                                           pilih['gain']))
            baris.append('')
    baris.append('ATURAN KLASIFIKASI (%d aturan)' % len(aturan))
    for r in aturan:
        baris.append('%s: %s  [data %d | YES %d / NO %d]'
                     % (r['kode'], teks_aturan(r), r['jumlah'], r['yes'], r['no']))
    teks = '\n'.join(baris)
    return teks if len(teks) <= maks else teks[:maks - 40] + '\n... (dipotong, lihat Decision Tree)'


def pohon_echarts(simpul, nama_cabang=None):
    """Struktur pohon untuk ECharts (halaman Decision Tree)."""
    awal = (nama_cabang + '\\n') if nama_cabang else ''
    if simpul['jenis'] == 'daun':
        return {'name': '%sKelas: %s\\nYES %d / NO %d' % (awal, NAMA_KELAS[simpul['label']],
                                                          simpul['yes'], simpul['no']),
                'value': simpul['jumlah']}
    return {
        'name': '%s%s\\nGain %.4f | %d data' % (awal, NAMA_ATRIBUT[simpul['atribut']],
                                              simpul.get('gain', 0.0), simpul['jumlah']),
        'children': [pohon_echarts(anak, '= %s' % nilai) for nilai, anak in simpul['cabang'].items()],
    }
