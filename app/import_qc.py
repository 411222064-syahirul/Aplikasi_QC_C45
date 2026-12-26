"""Import QC Hold dari Excel. Dipakai bersama oleh Admin, Kepala QC, dan QC Line."""
import random
import re
from datetime import datetime

import pandas as pd

from app.models import db, QcHold, DefectCategory, ProductCategory

KOLOM_PART = ['part_no', 'part_number', 'adr_no_part_no']
KOLOM_TOTAL = ['qty_total', 'qty_planning', 'qty_planing', 'total', 'qty']
KOLOM_NG = ['qty_ng', 'qty_defect', 'ng']
KOLOM_TANGGAL = ['inspection_date', 'tanggal', 'tgl', 'tanggal_inspeksi', 'tgl_qc_hold']


class FileImportError(ValueError):
    """Isi file tidak bisa diimpor. Pesannya aman ditampilkan ke user."""


def _nama_kolom(c):
    return re.sub(r'[^a-z0-9]+', '_', str(c).strip().lower()).strip('_')


def _kosong(v):
    return v is None or pd.isna(v) or (isinstance(v, str) and not v.strip())


def _baca_tabel(file):
    """Cari sheet dan baris header data QC Hold. Hasil: [(nomor baris Excel, {kolom: nilai})]."""
    try:
        semua_sheet = pd.read_excel(file.stream, header=None, sheet_name=None, engine='openpyxl')
    except ImportError:
        raise  # openpyxl belum terpasang, bukan salah file
    except Exception:
        raise FileImportError('File tidak bisa dibaca sebagai Excel. Buka file di Excel, simpan sebagai .xlsx, lalu coba lagi.')
    for df in semua_sheet.values():
        baris = df.values.tolist()
        for i, isi in enumerate(baris):
            kolom = [None if _kosong(v) else _nama_kolom(v) for v in isi]
            if not (set(kolom) & set(KOLOM_PART) and set(kolom) & set(KOLOM_TOTAL)):
                continue
            hasil = []
            for n, nilai in enumerate(baris[i + 1:], start=i + 2):
                row = {}
                for k, v in zip(kolom, nilai):
                    # Bila nama kolom dobel, pakai kolom pertama yang terisi
                    if k and k not in row and not _kosong(v):
                        row[k] = v
                hasil.append((n, row))
            return hasil
    raise FileImportError('Tabel QC Hold tidak ditemukan. File harus punya baris judul dengan kolom PART NO. dan QTY PLANNING.')


def _ambil(row, kolom, default=None):
    return next((row[k] for k in kolom if k in row), default)


def _angka(v, nama, baris):
    try:
        return int(float(v))
    except (TypeError, ValueError, OverflowError):
        raise FileImportError(f'Baris {baris}: {nama} "{v}" bukan angka.')


def _tanggal(v, baris):
    if isinstance(v, datetime):
        return v
    try:
        if isinstance(v, (int, float)):  # nomor tanggal bawaan Excel
            return pd.to_datetime(v, unit='D', origin='1899-12-30').to_pydatetime()
        teks = str(v).strip()
        iso = re.match(r'\d{4}-', teks)
        return pd.to_datetime(teks, dayfirst=not iso).to_pydatetime()
    except Exception:
        raise FileImportError(f'Baris {baris}: tanggal "{v}" tidak dikenali. Contoh yang benar: 2025-06-12.')


def _id_kategori(v, peta, nama, baris):
    """Kategori boleh berupa nama atau ID. Nama yang belum terdaftar dikosongkan."""
    if v is None:
        return None
    if isinstance(v, str):
        return peta.get(v.strip().lower())
    id_ = _angka(v, nama, baris)
    if id_ not in peta.values():
        raise FileImportError(f'Baris {baris}: ID {nama} {id_} tidak terdaftar.')
    return id_


def _severity(v, baris):
    peta = {'LOW': 1, 'MEDIUM': 2, 'HIGH': 3}
    if v is None or isinstance(v, str):
        return peta.get(str(v).strip().upper()) or random.choice([1, 2, 3])
    return _angka(v, 'SEVERITY LEVEL', baris)


def import_qc_hold_excel(file, user_id):
    """Simpan semua baris sebagai QC Hold OPEN. Satu baris salah = tidak ada yang disimpan."""
    data = _baca_tabel(file)

    awalan = f"QC-{datetime.now().strftime('%Y%m%d')}-"
    urut = 0
    for (kode,) in db.session.query(QcHold.qc_code).filter(QcHold.qc_code.like(f'{awalan}%')):
        akhir = kode.split('-')[-1]
        if akhir.isdigit():
            urut = max(urut, int(akhir))

    produk = {c.name.strip().lower(): c.id for c in ProductCategory.query.all()}
    defect = {c.name.strip().lower(): c.id for c in DefectCategory.query.all()}

    records = []
    for baris, row in data:
        part_no = _ambil(row, KOLOM_PART)
        deskripsi = _ambil(row, ['defect_description', 'keterangan_masalah', 'masalah', 'deskripsi', 'detail'])
        qty_total = _angka(_ambil(row, KOLOM_TOTAL, 0), 'QTY PLANNING', baris)
        if part_no is None and deskripsi is None and qty_total == 0:
            continue  # baris kosong
        qty_ng = _angka(_ambil(row, KOLOM_NG, 0), 'QTY DEFECT', baris)
        if part_no is not None and len(str(part_no)) > 100:
            raise FileImportError(f'Baris {baris}: PART NO. lebih dari 100 karakter.')

        tanggal = _ambil(row, KOLOM_TANGGAL)
        catatan = [str(_ambil(row, ['notes', 'catatan', 'keterangan'], ''))]
        inspector = _ambil(row, ['initial_inspector', 'inspector'])
        tindakan = _ambil(row, ['tindakan_koreksi_keputusan', 'tindakan', 'keputusan'])
        if inspector:
            catatan.append(f'Inspector: {inspector}')
        if tindakan:
            catatan.append(f'Tindakan/Keputusan: {tindakan}')

        urut += 1
        records.append(QcHold(
            qc_code=f'{awalan}{urut:04d}',
            part_no=str(part_no) if part_no is not None else None,
            product_category_id=_id_kategori(
                _ambil(row, ['product_category_id', 'product_category', 'kategori_produk', 'kategori']),
                produk, 'KATEGORI PRODUK', baris),
            inspection_date=_tanggal(tanggal, baris) if tanggal is not None else datetime.now(),
            defect_category_id=_id_kategori(
                _ambil(row, ['defect_category_id', 'defect_category', 'jenis_masalah', 'masalah']),
                defect, 'JENIS MASALAH', baris),
            defect_severity=_severity(_ambil(row, ['defect_severity', 'severity_level', 'severity']), baris),
            defect_description=str(deskripsi) if deskripsi is not None else '',
            qty_total=qty_total,
            qty_ng=qty_ng,
            qty_ok=qty_total - qty_ng,
            status='OPEN',
            notes='\n'.join(catatan).strip(),
            operator_id=user_id, created_by=user_id, updated_by=user_id,
        ))

    if not records:
        raise FileImportError('Tidak ada baris data di bawah judul kolom.')
    db.session.add_all(records)
    db.session.commit()
    return len(records)
