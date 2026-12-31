import io
import json
import os
import sqlite3
import tempfile
import zipfile
from datetime import datetime
from functools import wraps

import pandas as pd
from flask import Flask, flash, jsonify, redirect, render_template, request, send_file, url_for, abort, session
from flask_login import LoginManager, UserMixin, current_user, login_required, login_user, logout_user
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import or_, text
from sqlalchemy.exc import IntegrityError
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename

app = Flask(__name__)
app.config['SECRET_KEY'] = os.environ.get('SECRET_KEY', 'kunci-rahasia-kantor-2026')
app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///database.db'
app.config['UPLOAD_FOLDER'] = os.path.join('static', 'uploads')
app.config['HASIL_KERJA_FOLDER'] = os.path.join('static', 'uploads', 'hasil_kerja')
app.config['MAX_CONTENT_LENGTH'] = 16 * 1024 * 1024

os.makedirs(app.config['UPLOAD_FOLDER'], exist_ok=True)
os.makedirs(app.config['HASIL_KERJA_FOLDER'], exist_ok=True)

db = SQLAlchemy(app)
login_manager = LoginManager(app)
login_manager.login_view = 'login'


@login_manager.unauthorized_handler
def handle_unauthorized():
    if request.path.startswith('/api/'):
        return jsonify({'error': 'Sesi login berakhir. Silakan masuk kembali.'}), 401
    return redirect(url_for('login'))

OFFICE_LAT = float(os.environ.get('OFFICE_LAT', '-6.9175'))
OFFICE_LNG = float(os.environ.get('OFFICE_LNG', '107.6191'))
GUDANG_LOW_STOCK_THRESHOLD = int(os.environ.get('GUDANG_LOW_STOCK_THRESHOLD', '5'))
SERVICE_OVERDUE_DAYS = int(os.environ.get('SERVICE_OVERDUE_DAYS', '7'))
MONITOR_EMPLOYEE_ACCESS_KEY = 'monitor_employee_access'
ALLOWED_BUKTI_EXT = {'png', 'jpg', 'jpeg', 'webp', 'gif', 'pdf'}
ALLOWED_AGENDA_LOKASI = {'Di Kantor', 'Di Luar'}


class User(UserMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(50), unique=True, nullable=False)
    password = db.Column(db.String(200), nullable=False)
    nama_lengkap = db.Column(db.String(100), nullable=False)
    role = db.Column(db.String(20), nullable=False)
    last_seen_tiket = db.Column(db.DateTime, default=datetime.now, nullable=True)
    last_seen_request = db.Column(db.DateTime, default=datetime.now, nullable=True)


class AppSetting(db.Model):
    key = db.Column(db.String(100), primary_key=True)
    value = db.Column(db.String(200), nullable=False)


class Inventory(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    kode_barang = db.Column(db.String(50), unique=True, nullable=False)
    nama_barang = db.Column(db.String(100), nullable=False)
    kategori = db.Column(db.String(50), nullable=False)
    jumlah = db.Column(db.Integer, nullable=False)
    kondisi = db.Column(db.String(50), nullable=False)
    lokasi = db.Column(db.String(150), nullable=True)
    gambar = db.Column(db.String(200), nullable=True)
    tanggal_input = db.Column(db.DateTime, default=datetime.now)


class TransaksiGudang(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    jenis = db.Column(db.String(20), nullable=False)
    nama_barang = db.Column(db.String(100), nullable=False)
    jumlah = db.Column(db.Integer, nullable=False)
    keterangan = db.Column(db.Text, nullable=True)
    gambar = db.Column(db.String(200), nullable=True)
    tanggal = db.Column(db.DateTime, default=datetime.now)
    user = db.relationship('User', backref='transaksi_gudang')


class Agenda(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    tanggal = db.Column(db.String(20), nullable=False)
    kegiatan = db.Column(db.String(200), nullable=False)
    deskripsi = db.Column(db.Text, nullable=True)
    lokasi = db.Column(db.String(30), default='Di Kantor')
    status = db.Column(db.String(30), default='Proses')
    user = db.relationship('User', backref='agendas')


class Absensi(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    tanggal = db.Column(db.String(20), nullable=False)
    jam_masuk = db.Column(db.String(20), nullable=True)
    jam_pulang = db.Column(db.String(20), nullable=True)
    status = db.Column(db.String(30), default='Hadir')
    keterangan_izin = db.Column(db.Text, nullable=True)
    bukti_izin = db.Column(db.String(200), nullable=True)
    lat_masuk = db.Column(db.Float, nullable=True)
    lng_masuk = db.Column(db.Float, nullable=True)
    akurasi_masuk = db.Column(db.Float, nullable=True)
    alamat_masuk = db.Column(db.String(255), nullable=True)
    lat_pulang = db.Column(db.Float, nullable=True)
    lng_pulang = db.Column(db.Float, nullable=True)
    akurasi_pulang = db.Column(db.Float, nullable=True)
    alamat_pulang = db.Column(db.String(255), nullable=True)
    user = db.relationship('User', backref='absensis')


class ServiceBarang(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    nama_barang = db.Column(db.String(100), nullable=False)
    keluhan = db.Column(db.Text, nullable=False)
    nama_pengirim_atau_vendor = db.Column(db.String(100), nullable=False)
    status = db.Column(db.String(30), default='Masuk')
    catatan_selesai = db.Column(db.Text, nullable=True)
    foto_masuk = db.Column(db.String(200), nullable=True)
    foto_keluar = db.Column(db.String(200), nullable=True)
    tanggal_masuk = db.Column(db.DateTime, default=datetime.now)
    tanggal_keluar = db.Column(db.DateTime, nullable=True)
    user = db.relationship('User', backref='services')


class TandaTerimaItem(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    tanda_terima_id = db.Column(db.Integer, db.ForeignKey('tanda_terima.id'), nullable=False)
    nama_barang = db.Column(db.String(150), nullable=False)
    jumlah_barang = db.Column(db.Integer, nullable=False)
    keterangan_barang = db.Column(db.Text, nullable=True)


class TandaTerima(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    judul_tanda_terima = db.Column(db.String(150), nullable=False)
    nama_barang = db.Column(db.String(150), nullable=False)
    jumlah_barang = db.Column(db.Integer, nullable=False)
    keterangan_barang = db.Column(db.Text, nullable=True)
    tanggal_barang = db.Column(db.String(20), nullable=False)
    kota = db.Column(db.String(100), nullable=False)
    dibuat_pada = db.Column(db.DateTime, default=datetime.now)
    user = db.relationship('User', backref='tanda_terimas')
    items = db.relationship(
        'TandaTerimaItem',
        backref='tanda_terima',
        cascade='all, delete-orphan',
        order_by='TandaTerimaItem.id.asc()',
    )


class RequestBarangItem(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    request_id = db.Column(db.Integer, db.ForeignKey('request_barang.id'), nullable=False)
    nama_barang = db.Column(db.String(150), nullable=False)
    jumlah = db.Column(db.Integer, nullable=False)
    keterangan = db.Column(db.Text, nullable=True)


class RequestBarang(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    status = db.Column(db.String(30), default='Menunggu ACC')
    catatan_admin = db.Column(db.Text, nullable=True)
    reviewed_by = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    tanggal_request = db.Column(db.DateTime, default=datetime.now)
    tanggal_keputusan = db.Column(db.DateTime, nullable=True)
    user = db.relationship('User', foreign_keys=[user_id], backref='request_barangs')
    reviewer = db.relationship('User', foreign_keys=[reviewed_by])
    items = db.relationship(
        'RequestBarangItem',
        backref='request_barang',
        cascade='all, delete-orphan',
        order_by='RequestBarangItem.id.asc()',
    )


class BeritaAcaraItem(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    berita_acara_id = db.Column(db.Integer, db.ForeignKey('berita_acara.id'), nullable=False)
    nama_item = db.Column(db.String(150), nullable=False)
    spesifikasi = db.Column(db.String(150), nullable=True)
    jumlah = db.Column(db.Integer, default=1)
    satuan = db.Column(db.String(30), default='Unit')
    kondisi = db.Column(db.String(50), default='Baik')
    keterangan = db.Column(db.Text, nullable=True)


class BeritaAcara(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    nomor_ba = db.Column(db.String(80), nullable=False)
    judul = db.Column(db.String(200), nullable=False)
    jenis_ba = db.Column(db.String(60), default='Pekerjaan / Instalasi')
    tanggal = db.Column(db.String(20), nullable=False)
    waktu_mulai = db.Column(db.String(20), nullable=True)
    waktu_selesai = db.Column(db.String(20), nullable=True)
    kota = db.Column(db.String(100), nullable=False)
    lokasi_lapangan = db.Column(db.String(255), nullable=False)
    pihak_pertama_nama = db.Column(db.String(120), nullable=False)
    pihak_pertama_jabatan = db.Column(db.String(120), nullable=True)
    pihak_pertama_instansi = db.Column(db.String(150), nullable=True)
    pihak_kedua_nama = db.Column(db.String(120), nullable=False)
    pihak_kedua_jabatan = db.Column(db.String(120), nullable=True)
    pihak_kedua_instansi = db.Column(db.String(150), nullable=True)
    uraian_pekerjaan = db.Column(db.Text, nullable=False)
    hasil_temuan = db.Column(db.Text, nullable=True)
    kesimpulan = db.Column(db.Text, nullable=True)
    catatan_tambahan = db.Column(db.Text, nullable=True)
    status = db.Column(db.String(30), default='Final')
    dibuat_pada = db.Column(db.DateTime, default=datetime.now)
    diubah_pada = db.Column(db.DateTime, nullable=True)
    diubah_oleh = db.Column(db.String(100), nullable=True)
    user = db.relationship('User', backref='berita_acaras')
    items = db.relationship(
        'BeritaAcaraItem',
        backref='berita_acara',
        cascade='all, delete-orphan',
        order_by='BeritaAcaraItem.id.asc()',
    )


class TiketPekerjaan(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    kode_tiket = db.Column(db.String(30), unique=True, nullable=False)
    judul = db.Column(db.String(200), nullable=False)
    deskripsi = db.Column(db.Text, nullable=True)
    kategori = db.Column(db.String(60), default='Operasional')
    prioritas = db.Column(db.String(20), default='Sedang')
    status = db.Column(db.String(30), default='Open')
    progress = db.Column(db.Integer, default=0)
    lokasi = db.Column(db.String(150), nullable=True)
    deadline = db.Column(db.String(20), nullable=True)
    catatan_progress = db.Column(db.Text, nullable=True)
    pic_semua = db.Column(db.Boolean, default=False)
    tampil_di_monitor = db.Column(db.Boolean, default=False, nullable=False)
    assigned_to_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='SET NULL'), nullable=True)
    created_by_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='SET NULL'), nullable=True)
    dibuat_pada = db.Column(db.DateTime, default=datetime.now)
    diubah_pada = db.Column(db.DateTime, default=datetime.now, onupdate=datetime.now)
    assigned_to = db.relationship('User', foreign_keys=[assigned_to_id])
    created_by = db.relationship('User', foreign_keys=[created_by_id])

    @property
    def durasi_teks(self):
        mulai = self.dibuat_pada or datetime.now()
        akhir = self.diubah_pada if self.status == 'Selesai' and self.diubah_pada else datetime.now()
        total_detik = max(0, int((akhir - mulai).total_seconds()))
        hari = total_detik // 86400
        sisa = total_detik % 86400
        jam = sisa // 3600
        menit = (sisa % 3600) // 60
        bagian = []
        if hari > 0:
            bagian.append(f'{hari} hari')
        if jam > 0:
            bagian.append(f'{jam} jam')
        if menit > 0 or not bagian:
            bagian.append(f'{menit} menit')
        return ' '.join(bagian)


class HasilKerja(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='CASCADE'), nullable=False)
    nama_perusahaan = db.Column(db.String(150), nullable=False)
    judul = db.Column(db.String(200), nullable=False)
    keterangan = db.Column(db.Text, nullable=True)
    nama_file_asli = db.Column(db.String(255), nullable=False)
    nama_file_simpan = db.Column(db.String(255), nullable=False)
    ukuran_bytes = db.Column(db.Integer, default=0)
    waktu_upload = db.Column(db.DateTime, default=datetime.now, index=True)
    user = db.relationship('User', backref='hasil_kerjas')

    @property
    def ukuran_teks(self):
        b = self.ukuran_bytes or 0
        if b < 1024:
            return f'{b} B'
        if b < 1024 * 1024:
            return f'{b / 1024:.1f} KB'
        return f'{b / (1024 * 1024):.2f} MB'


class ActivityLog(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='SET NULL'), nullable=True)
    username = db.Column(db.String(50), nullable=False)
    nama_lengkap = db.Column(db.String(100), nullable=False)
    modul = db.Column(db.String(50), nullable=False)
    aksi = db.Column(db.String(100), nullable=False)
    deskripsi = db.Column(db.Text, nullable=True)
    ip_address = db.Column(db.String(50), nullable=True)
    waktu = db.Column(db.DateTime, default=datetime.now, index=True)
    user = db.relationship('User', backref='activity_logs')


def catat_log(modul, aksi, deskripsi='', user=None):
    try:
        u = user if user is not None else (current_user if current_user.is_authenticated else None)
        if not u:
            return
        log = ActivityLog(
            user_id=u.id,
            username=u.username,
            nama_lengkap=u.nama_lengkap,
            modul=modul,
            aksi=aksi,
            deskripsi=(deskripsi or '').strip()[:1000],
            ip_address=request.remote_addr if request else '-',
            waktu=datetime.now(),
        )
        db.session.add(log)
        db.session.commit()
    except Exception:
        db.session.rollback()


@login_manager.user_loader
def load_user(user_id):
    return db.session.get(User, int(user_id))


def save_image(file):
    if file and file.filename != '':
        filename = datetime.now().strftime('%Y%m%d%H%M%S_') + secure_filename(file.filename)
        filepath = os.path.join(app.config['UPLOAD_FOLDER'], filename)
        file.save(filepath)
        return filename
    return None


def save_bukti_izin(file):
    if not file or not file.filename:
        return None
    clean_name = secure_filename(file.filename)
    ext = clean_name.rsplit('.', 1)[-1].lower() if '.' in clean_name else ''
    if ext not in ALLOWED_BUKTI_EXT:
        return None
    filename = datetime.now().strftime('%Y%m%d%H%M%S_') + clean_name
    filepath = os.path.join(app.config['UPLOAD_FOLDER'], filename)
    file.save(filepath)
    return filename


def admin_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if current_user.role != 'superadmin':
            flash('Akses ditolak! Hanya Superadmin yang diizinkan.', 'danger')
            return redirect(url_for('dashboard'))
        return f(*args, **kwargs)
    return decorated_function


def _resolve_sqlite_db_path(base_dir):
    candidates = [
        os.path.join(base_dir, 'instance', 'database.db'),
        os.path.join(base_dir, 'database.db'),
    ]
    for path in candidates:
        if os.path.isfile(path):
            return path
    return None


def _snapshot_sqlite(src_db_path, dst_db_path):
    src = sqlite3.connect(src_db_path)
    dst = sqlite3.connect(dst_db_path)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()


def monitor_employee_access_enabled():
    setting = AppSetting.query.filter_by(key=MONITOR_EMPLOYEE_ACCESS_KEY).first()
    return setting is not None and setting.value == '1'


def normalisasi_lokasi_agenda(raw):
    val = (raw or '').strip()
    if val in ALLOWED_AGENDA_LOKASI:
        return val
    if 'luar' in val.lower():
        return 'Di Luar'
    return 'Di Kantor'


def parse_date_input(raw_value, fallback=None):
    val = (raw_value or '').strip()
    if not val:
        return fallback
    for fmt in ('%Y-%m-%d', '%Y-%m-%dT%H:%M', '%Y-%m-%d %H:%M:%S'):
        try:
            dt = datetime.strptime(val, fmt)
            if fmt == '%Y-%m-%d' and fallback is not None:
                return dt.replace(hour=fallback.hour, minute=fallback.minute, second=fallback.second)
            return dt
        except ValueError:
            continue
    return fallback


def get_date_range_args():
    tgl_dari = (request.args.get('tgl_dari') or '').strip()
    tgl_sampai = (request.args.get('tgl_sampai') or '').strip()
    return tgl_dari, tgl_sampai


def apply_date_filter_dt(query, column, tgl_dari='', tgl_sampai=''):
    if tgl_dari:
        try:
            start_dt = datetime.strptime(tgl_dari, '%Y-%m-%d')
            query = query.filter(column >= start_dt)
        except ValueError:
            pass
    if tgl_sampai:
        try:
            end_dt = datetime.strptime(tgl_sampai, '%Y-%m-%d').replace(hour=23, minute=59, second=59)
            query = query.filter(column <= end_dt)
        except ValueError:
            pass
    return query


def apply_date_filter_str(query, column, tgl_dari='', tgl_sampai=''):
    if tgl_dari:
        query = query.filter(column >= tgl_dari)
    if tgl_sampai:
        query = query.filter(column <= tgl_sampai)
    return query


def parse_float_coord(raw):
    val = (raw or '').strip()
    if not val:
        return None
    try:
        return float(val)
    except ValueError:
        return None


def normalisasi_status_absensi(status):
    return (status or 'Hadir').strip().replace(' (Luar Radius)', '')


def hitung_durasi_service(srv):
    masuk = srv.tanggal_masuk or datetime.now()
    selesai = srv.status == 'Selesai / Keluar'
    akhir = (srv.tanggal_keluar or datetime.now()) if selesai else datetime.now()
    delta = akhir - masuk
    if delta.total_seconds() < 0:
        delta = masuk - masuk
    hari = delta.days
    jam = delta.seconds // 3600
    if selesai:
        return {
            'hari': hari,
            'jam': jam,
            'teks': f'{hari} hari {jam} jam (berhenti)',
            'status_durasi': 'Berhenti',
        }
    return {
        'hari': hari,
        'jam': jam,
        'teks': f'{hari} hari {jam} jam (berjalan)',
        'status_durasi': 'Berjalan',
    }


def hitung_stok_gudang():
    stok = {}
    semua_trx = TransaksiGudang.query.order_by(TransaksiGudang.id.asc()).all()
    for t in semua_trx:
        nama = t.nama_barang.strip()
        if nama not in stok:
            stok[nama] = {'nama_barang': nama, 'masuk': 0, 'keluar': 0, 'stok': 0}
        if t.jenis == 'Masuk':
            stok[nama]['masuk'] += t.jumlah
        elif t.jenis == 'Keluar':
            stok[nama]['keluar'] += t.jumlah
        stok[nama]['stok'] = stok[nama]['masuk'] - stok[nama]['keluar']
    return stok


def hitung_report_absensi(records, periode_hari=None):
    per_user = {}
    for r in records:
        uid = r.user_id
        if uid not in per_user:
            per_user[uid] = {
                'user_id': uid,
                'username': r.user.username if r.user else '-',
                'nama_lengkap': r.user.nama_lengkap if r.user else '-',
                'role': r.user.role if r.user else '-',
                'total_record': 0,
                'hadir': 0,
                'izin_sakit': 0,
                'izin_cuti': 0,
                'lengkap_pulang': 0,
                'belum_pulang': 0,
                'gps_masuk_ok': 0,
                'gps_pulang_ok': 0,
                'tanpa_gps': 0,
                'tanggal_hadir_unik': set(),
            }
        entry = per_user[uid]
        status_val = normalisasi_status_absensi(r.status)
        status_low = status_val.lower()

        entry['total_record'] += 1

        if 'sakit' in status_low:
            entry['izin_sakit'] += 1
        elif 'cuti' in status_low:
            entry['izin_cuti'] += 1
        elif 'hadir' in status_low or r.jam_masuk:
            entry['hadir'] += 1
            entry['tanggal_hadir_unik'].add(r.tanggal)

        if 'izin' not in status_low and 'cuti' not in status_low and 'sakit' not in status_low:
            if r.jam_pulang:
                entry['lengkap_pulang'] += 1
            else:
                entry['belum_pulang'] += 1

        if r.lat_masuk is not None and r.lng_masuk is not None:
            entry['gps_masuk_ok'] += 1
        if r.lat_pulang is not None and r.lng_pulang is not None:
            entry['gps_pulang_ok'] += 1

        if 'izin' not in status_low and 'cuti' not in status_low and 'sakit' not in status_low:
            if (r.lat_masuk is None or r.lng_masuk is None) and (r.lat_pulang is None or r.lng_pulang is None):
                entry['tanpa_gps'] += 1

    reports = []
    for entry in per_user.values():
        hari_hadir = len(entry['tanggal_hadir_unik'])
        pembagi = periode_hari if (periode_hari and periode_hari > 0) else max(entry['total_record'], 1)
        persen = round(min((hari_hadir / pembagi) * 100, 100.0), 1)
        reports.append({
            'user_id': entry['user_id'],
            'username': entry['username'],
            'nama_lengkap': entry['nama_lengkap'],
            'role': entry['role'],
            'total_record': entry['total_record'],
            'hari_hadir': hari_hadir,
            'izin_sakit': entry['izin_sakit'],
            'izin_cuti': entry['izin_cuti'],
            'lengkap_pulang': entry['lengkap_pulang'],
            'belum_pulang': entry['belum_pulang'],
            'gps_masuk_ok': entry['gps_masuk_ok'],
            'gps_pulang_ok': entry['gps_pulang_ok'],
            'tanpa_gps': entry['tanpa_gps'],
            'pembagi_hari': pembagi,
            'persentase': persen,
        })

    reports.sort(key=lambda x: x['nama_lengkap'].lower())
    return reports


def hitung_durasi_kerja(jam_masuk, jam_pulang):
    if not jam_masuk and not jam_pulang:
        return '-'
    if not jam_masuk or not jam_pulang:
        return 'Belum pulang'

    waktu_masuk = waktu_pulang = None
    for format_waktu in ('%H:%M:%S', '%H:%M'):
        try:
            waktu_masuk = datetime.strptime(jam_masuk, format_waktu)
            waktu_pulang = datetime.strptime(jam_pulang, format_waktu)
            break
        except ValueError:
            continue

    if waktu_masuk is None or waktu_pulang is None or waktu_pulang < waktu_masuk:
        return 'Jam tidak valid'

    total_menit = int((waktu_pulang - waktu_masuk).total_seconds() // 60)
    jam, menit = divmod(total_menit, 60)
    return f'{jam} jam {menit:02d} menit'


def filter_absensi_query(base_query, bulan='', user_id=''):
    if bulan:
        base_query = base_query.filter(Absensi.tanggal.like(f'{bulan}%'))
    if user_id and current_user.role == 'superadmin':
        try:
            base_query = base_query.filter(Absensi.user_id == int(user_id))
        except ValueError:
            pass
    return base_query


def ambil_items_tanda_terima(data):
    if data.items:
        return [
            {
                'nama_barang': it.nama_barang,
                'jumlah_barang': it.jumlah_barang,
                'keterangan_barang': it.keterangan_barang or '-',
            }
            for it in data.items
        ]
    return [
        {
            'nama_barang': data.nama_barang,
            'jumlah_barang': data.jumlah_barang,
            'keterangan_barang': data.keterangan_barang or '-',
        }
    ]


def ambil_items_request_barang(req):
    return [
        {
            'nama_barang': it.nama_barang,
            'jumlah': it.jumlah,
            'keterangan': it.keterangan or '-',
        }
        for it in req.items
    ]


def hitung_tiket_deadline_alerts(days=3, monitor_only=False):
    today_date = datetime.now().date()
    alerts = []
    query = TiketPekerjaan.query.filter(
        TiketPekerjaan.status != 'Selesai',
        TiketPekerjaan.deadline.isnot(None),
        TiketPekerjaan.deadline != '',
    )
    if monitor_only:
        query = query.filter(TiketPekerjaan.tampil_di_monitor.is_(True))
    rows = query.all()
    for t in rows:
        try:
            dl_date = datetime.strptime(t.deadline.strip(), '%Y-%m-%d').date()
        except ValueError:
            continue
        sisa_hari = (dl_date - today_date).days
        if sisa_hari <= days:
            alerts.append({
                'id': t.id,
                'kode_tiket': t.kode_tiket,
                'judul': t.judul,
                'deadline': t.deadline,
                'sisa_hari': sisa_hari,
                'overdue': sisa_hari < 0,
                'prioritas': t.prioritas,
                'status': t.status,
                'pic': t.assigned_to.nama_lengkap if t.assigned_to else '-',
            })
    alerts.sort(key=lambda x: x['sisa_hari'])
    return alerts


def hitung_admin_alerts():
    stok_map = hitung_stok_gudang()
    stok_menipis = sorted(
        [v for v in stok_map.values() if v['stok'] <= GUDANG_LOW_STOCK_THRESHOLD],
        key=lambda x: (x['stok'], x['nama_barang'].lower()),
    )

    now = datetime.now()
    service_aktif = ServiceBarang.query.filter_by(status='Masuk').order_by(ServiceBarang.tanggal_masuk.asc()).all()
    service_lama = []
    for s in service_aktif:
        masuk = s.tanggal_masuk or now
        hari = max((now - masuk).days, 0)
        if hari >= SERVICE_OVERDUE_DAYS:
            service_lama.append({
                'id': s.id,
                'nama_barang': s.nama_barang,
                'vendor': s.nama_pengirim_atau_vendor,
                'hari': hari,
                'tanggal_masuk': masuk.strftime('%Y-%m-%d'),
            })

    request_menunggu = RequestBarang.query.filter_by(status='Menunggu ACC').order_by(RequestBarang.id.desc()).all()
    request_baru = []
    for r in request_menunggu:
        daftar = ambil_items_request_barang(r)
        request_baru.append({
            'id': r.id,
            'kode': f'REQ-{r.id:04d}',
            'pemohon': r.user.nama_lengkap if r.user else '-',
            'total_item': len(daftar),
            'total_qty': sum(x['jumlah'] for x in daftar),
            'tanggal': r.tanggal_request.strftime('%Y-%m-%d %H:%M') if r.tanggal_request else '-',
        })

    tiket_deadline = hitung_tiket_deadline_alerts(days=3)
    total_alert = len(stok_menipis) + len(service_lama) + len(request_baru) + len(tiket_deadline)
    return {
        'total_alert': total_alert,
        'stok_menipis': stok_menipis,
        'service_lama': service_lama,
        'request_baru': request_baru,
        'tiket_deadline': tiket_deadline,
        'batas_stok': GUDANG_LOW_STOCK_THRESHOLD,
        'batas_hari_service': SERVICE_OVERDUE_DAYS,
    }


def ensure_service_columns():
    cols = [row[1] for row in db.session.execute(text('PRAGMA table_info(service_barang)')).fetchall()]
    if not cols:
        return
    changed = False
    if 'catatan_selesai' not in cols:
        db.session.execute(text('ALTER TABLE service_barang ADD COLUMN catatan_selesai TEXT'))
        changed = True
    if 'foto_masuk' not in cols:
        db.session.execute(text('ALTER TABLE service_barang ADD COLUMN foto_masuk VARCHAR(200)'))
        changed = True
    if 'foto_keluar' not in cols:
        db.session.execute(text('ALTER TABLE service_barang ADD COLUMN foto_keluar VARCHAR(200)'))
        changed = True
    if changed:
        db.session.commit()


def ensure_absensi_gps_columns():
    cols = [row[1] for row in db.session.execute(text('PRAGMA table_info(absensi)')).fetchall()]
    if not cols:
        return
    migrations = {
        'keterangan_izin': 'TEXT',
        'bukti_izin': 'VARCHAR(200)',
        'lat_masuk': 'REAL',
        'lng_masuk': 'REAL',
        'akurasi_masuk': 'REAL',
        'alamat_masuk': 'VARCHAR(255)',
        'lat_pulang': 'REAL',
        'lng_pulang': 'REAL',
        'akurasi_pulang': 'REAL',
        'alamat_pulang': 'VARCHAR(255)',
    }
    changed = False
    for col, col_type in migrations.items():
        if col not in cols:
            db.session.execute(text(f'ALTER TABLE absensi ADD COLUMN {col} {col_type}'))
            changed = True
    if changed:
        db.session.commit()


def ensure_agenda_columns():
    cols = [row[1] for row in db.session.execute(text('PRAGMA table_info(agenda)')).fetchall()]
    if cols and 'lokasi' not in cols:
        db.session.execute(text("ALTER TABLE agenda ADD COLUMN lokasi VARCHAR(30) DEFAULT 'Di Kantor'"))
        db.session.commit()


def ensure_berita_acara_columns():
    cols = [row[1] for row in db.session.execute(text('PRAGMA table_info(berita_acara)')).fetchall()]
    if not cols:
        return
    changed = False
    if 'diubah_pada' not in cols:
        db.session.execute(text('ALTER TABLE berita_acara ADD COLUMN diubah_pada DATETIME'))
        changed = True
    if 'diubah_oleh' not in cols:
        db.session.execute(text('ALTER TABLE berita_acara ADD COLUMN diubah_oleh VARCHAR(100)'))
        changed = True
    if changed:
        db.session.commit()


def ensure_tiket_columns():
    cols = [row[1] for row in db.session.execute(text('PRAGMA table_info(tiket_pekerjaan)')).fetchall()]
    changed = False
    if cols and 'pic_semua' not in cols:
        db.session.execute(text('ALTER TABLE tiket_pekerjaan ADD COLUMN pic_semua BOOLEAN DEFAULT 0'))
        changed = True
    if cols and 'tampil_di_monitor' not in cols:
        db.session.execute(text('ALTER TABLE tiket_pekerjaan ADD COLUMN tampil_di_monitor BOOLEAN NOT NULL DEFAULT 0'))
        changed = True
    if changed:
        db.session.commit()


def ensure_inventory_columns():
    cols = [row[1] for row in db.session.execute(text('PRAGMA table_info(inventory)')).fetchall()]
    if cols and 'lokasi' not in cols:
        db.session.execute(text('ALTER TABLE inventory ADD COLUMN lokasi VARCHAR(150)'))
        db.session.commit()


def ensure_user_notif_columns():
    cols = [row[1] for row in db.session.execute(text('PRAGMA table_info(user)')).fetchall()]
    if not cols:
        return
    changed = False
    if 'last_seen_tiket' not in cols:
        db.session.execute(text('ALTER TABLE user ADD COLUMN last_seen_tiket DATETIME'))
        changed = True
    if 'last_seen_request' not in cols:
        db.session.execute(text('ALTER TABLE user ADD COLUMN last_seen_request DATETIME'))
        changed = True

    now = datetime.now()
    tickets_initialized = User.query.filter(User.last_seen_tiket.is_(None)).update(
        {User.last_seen_tiket: now},
        synchronize_session=False,
    )
    requests_initialized = User.query.filter(User.last_seen_request.is_(None)).update(
        {User.last_seen_request: now},
        synchronize_session=False,
    )
    if changed or tickets_initialized or requests_initialized:
        db.session.commit()


@app.context_processor
def inject_notifications():
    if not current_user.is_authenticated:
        return {'notif_items': [], 'notif_total': 0, 'total_request_pending': 0}

    notif_items = []
    today_dt = datetime.now()
    today_str = today_dt.strftime('%Y-%m-%d')
    start_today = today_dt.replace(hour=0, minute=0, second=0, microsecond=0)

    if current_user.role == 'superadmin':
        req_pending = RequestBarang.query.filter_by(status='Menunggu ACC').count()
        srv_baru = ServiceBarang.query.filter_by(status='Masuk').count()
        upload_baru = HasilKerja.query.filter(HasilKerja.waktu_upload >= start_today).count()
        gudang_baru = TransaksiGudang.query.filter(TransaksiGudang.tanggal >= start_today).count()

        if req_pending > 0:
            notif_items.append({'label': 'Request Barang Baru', 'count': req_pending, 'icon': 'fa-clipboard-check', 'color': 'warning', 'url': url_for('request_barang')})
        if srv_baru > 0:
            notif_items.append({'label': 'Barang Service Aktif', 'count': srv_baru, 'icon': 'fa-screwdriver-wrench', 'color': 'danger', 'url': url_for('service')})
        if upload_baru > 0:
            notif_items.append({'label': 'Upload File Hari Ini', 'count': upload_baru, 'icon': 'fa-cloud-arrow-up', 'color': 'info', 'url': url_for('hasil_kerja')})
        if gudang_baru > 0:
            notif_items.append({'label': 'Barang Masuk/Keluar Hari Ini', 'count': gudang_baru, 'icon': 'fa-truck-ramp-box', 'color': 'primary', 'url': url_for('gudang')})
        total_req_pending = req_pending
    else:
        tiket_aktif = 0
        if current_user.last_seen_tiket:
            tiket_aktif = TiketPekerjaan.query.filter(
                (TiketPekerjaan.assigned_to_id == current_user.id) | (TiketPekerjaan.pic_semua.is_(True)),
                TiketPekerjaan.diubah_pada > current_user.last_seen_tiket,
            ).count()

        req_acc = 0
        if current_user.last_seen_request:
            req_acc = RequestBarang.query.filter(
                RequestBarang.user_id == current_user.id,
                RequestBarang.status == 'Disetujui (ACC)',
                RequestBarang.tanggal_keputusan > current_user.last_seen_request,
            ).count()

        if tiket_aktif > 0:
            notif_items.append({'label': 'Tiket Baru / Update', 'count': tiket_aktif, 'icon': 'fa-ticket', 'color': 'primary', 'url': url_for('tiket_pekerjaan')})
        if req_acc > 0:
            notif_items.append({'label': 'Request Barang Di-ACC', 'count': req_acc, 'icon': 'fa-circle-check', 'color': 'success', 'url': url_for('request_barang')})
        total_req_pending = RequestBarang.query.filter_by(user_id=current_user.id, status='Menunggu ACC').count()

    return {
        'notif_items': notif_items,
        'notif_total': sum(x['count'] for x in notif_items),
        'total_request_pending': total_req_pending,
    }


@app.context_processor
def inject_monitor_access():
    return {
        'monitor_karyawan_access': (
            current_user.is_authenticated and monitor_employee_access_enabled()
        ),
    }


@app.route('/api/notifikasi')
@login_required
def api_notifikasi():
    notifications = inject_notifications()
    response = jsonify({
        'notif_items': notifications['notif_items'],
        'notif_total': notifications['notif_total'],
    })
    response.headers['Cache-Control'] = 'no-store'
    return response


@app.route('/', methods=['GET', 'POST'])
@app.route('/login', methods=['GET', 'POST'])
def login():
    if current_user.is_authenticated:
        return redirect(url_for('dashboard'))
    if request.method == 'POST':
        username = (request.form.get('username') or '').strip()
        password = request.form.get('password') or ''
        user = User.query.filter_by(username=username).first()
        if user and check_password_hash(user.password, password):
            login_user(user)
            catat_log('Auth', 'Login', f'{user.nama_lengkap} berhasil login ke sistem', user=user)
            return redirect(url_for('dashboard'))
        flash('Username atau password salah!', 'danger')
    return render_template('login.html')


@app.route('/api/login', methods=['POST'])
def api_login():
    credentials = request.get_json(silent=True)
    if not isinstance(credentials, dict):
        credentials = request.form
    username = str(credentials.get('username') or '').strip()
    password = str(credentials.get('password') or '')
    if not username or not password:
        return jsonify({'error': 'Username dan password wajib diisi.'}), 400

    user = User.query.filter_by(username=username).first()
    if not user or not check_password_hash(user.password, password):
        return jsonify({'error': 'Username atau password salah.'}), 401

    login_user(user)
    catat_log('Auth', 'Login', f'{user.nama_lengkap} berhasil login ke aplikasi', user=user)
    return jsonify({
        'authenticated': True,
        'user': {
            'id': user.id,
            'username': user.username,
            'nama_lengkap': user.nama_lengkap,
            'role': user.role,
        },
    })


def mobile_item(record_id, title, subtitle='', status='', **details):
    normalized_details = {
        key: value.isoformat(sep=' ', timespec='seconds')
        if isinstance(value, datetime)
        else value
        for key, value in details.items()
    }
    return {
        'id': record_id,
        'title': str(title or ''),
        'subtitle': str(subtitle or ''),
        'status': str(status or ''),
        'details': normalized_details,
    }


@app.route('/api/mobile/dashboard')
@login_required
def api_mobile_dashboard():
    is_admin = current_user.role == 'superadmin'
    today = datetime.now().strftime('%Y-%m-%d')
    return jsonify({
        'user': {
            'name': current_user.nama_lengkap,
            'role': current_user.role,
        },
        'stats': {
            'inventory': Inventory.query.count(),
            'warehouse': (
                TransaksiGudang.query.count()
                if is_admin
                else TransaksiGudang.query.filter_by(user_id=current_user.id).count()
            ),
            'active_service': (
                ServiceBarang.query.filter_by(status='Masuk').count()
                if is_admin
                else ServiceBarang.query.filter_by(
                    user_id=current_user.id,
                    status='Masuk',
                ).count()
            ),
            'agenda': (
                Agenda.query.count()
                if is_admin
                else Agenda.query.filter_by(user_id=current_user.id).count()
            ),
            'attendance_today': (
                Absensi.query.filter_by(tanggal=today).count()
                if is_admin
                else Absensi.query.filter_by(
                    user_id=current_user.id,
                    tanggal=today,
                ).count()
            ),
            'pending_requests': (
                RequestBarang.query.filter_by(status='Menunggu ACC').count()
                if is_admin
                else RequestBarang.query.filter_by(
                    user_id=current_user.id,
                    status='Menunggu ACC',
                ).count()
            ),
            'users': User.query.count() if is_admin else None,
        },
    })


@app.route('/api/mobile/<string:module>')
@login_required
def api_mobile_module(module):
    is_admin = current_user.role == 'superadmin'
    rows = []

    if module == 'absensi':
        query = Absensi.query if is_admin else Absensi.query.filter_by(user_id=current_user.id)
        for record in query.order_by(Absensi.id.desc()).limit(500):
            rows.append(mobile_item(
                record.id,
                f'{record.user.nama_lengkap} · {record.tanggal}',
                f'Masuk {record.jam_masuk or "-"} · Pulang {record.jam_pulang or "-"}',
                normalisasi_status_absensi(record.status),
                tanggal=record.tanggal,
                keterangan=record.keterangan_izin or '',
                alamat_masuk=record.alamat_masuk or '',
            ))
    elif module == 'agenda':
        query = Agenda.query if is_admin else Agenda.query.filter_by(user_id=current_user.id)
        for record in query.order_by(Agenda.id.desc()).limit(500):
            rows.append(mobile_item(
                record.id,
                record.kegiatan,
                f'{record.tanggal} · {record.lokasi or "Di Kantor"}',
                record.status,
                deskripsi=record.deskripsi or '',
                tanggal=record.tanggal,
                lokasi=record.lokasi or '',
            ))
    elif module in ('tiket', 'monitor-tiket'):
        if module == 'monitor-tiket' or is_admin:
            query = TiketPekerjaan.query
        else:
            query = TiketPekerjaan.query.filter(
                (TiketPekerjaan.assigned_to_id == current_user.id)
                | (TiketPekerjaan.created_by_id == current_user.id)
                | (TiketPekerjaan.pic_semua.is_(True))
            )
        for record in query.order_by(TiketPekerjaan.id.desc()).limit(500):
            rows.append(mobile_item(
                record.id,
                f'{record.kode_tiket} · {record.judul}',
                f'{record.kategori or "Operasional"} · {record.prioritas or "Sedang"} · {record.progress or 0}%',
                record.status,
                kode_tiket=record.kode_tiket,
                judul=record.judul,
                deskripsi=record.deskripsi or '',
                kategori=record.kategori or 'Operasional',
                prioritas=record.prioritas or 'Sedang',
                progress=record.progress or 0,
                lokasi=record.lokasi or '',
                deadline=record.deadline or '',
                catatan_progress=record.catatan_progress or '',
                assigned_to_id=(
                    'ALL'
                    if record.pic_semua
                    else str(record.assigned_to_id or '')
                ),
                form_status=record.status or 'Open',
                assigned_to=(
                    'Semua'
                    if record.pic_semua
                    else record.assigned_to.nama_lengkap
                    if record.assigned_to
                    else '-'
                ),
                durasi=record.durasi_teks,
            ))
    elif module == 'gudang':
        query = TransaksiGudang.query if is_admin else TransaksiGudang.query.filter_by(user_id=current_user.id)
        for record in query.order_by(TransaksiGudang.id.desc()).limit(500):
            rows.append(mobile_item(
                record.id,
                record.nama_barang,
                f'{record.jenis} · {record.jumlah} · {record.tanggal:%Y-%m-%d}',
                record.jenis,
                jumlah=record.jumlah,
                keterangan=record.keterangan or '',
            ))
    elif module == 'inventory':
        for record in Inventory.query.order_by(Inventory.id.desc()).limit(500):
            rows.append(mobile_item(
                record.id,
                record.nama_barang,
                f'{record.kode_barang} · {record.kategori}',
                record.kondisi,
                jumlah=record.jumlah,
                kategori=record.kategori,
                kode_barang=record.kode_barang,
            ))
    elif module == 'request-barang':
        query = RequestBarang.query if is_admin else RequestBarang.query.filter_by(user_id=current_user.id)
        for record in query.order_by(RequestBarang.id.desc()).limit(500):
            rows.append(mobile_item(
                record.id,
                f'Request #{record.id:04d}',
                ', '.join(f'{item.nama_barang} ({item.jumlah})' for item in record.items),
                record.status,
                catatan_admin=record.catatan_admin or '',
                items=[
                    {
                        'nama_barang': item.nama_barang,
                        'jumlah': item.jumlah,
                        'keterangan': item.keterangan or '',
                    }
                    for item in record.items
                ],
            ))
    elif module == 'service':
        query = ServiceBarang.query if is_admin else ServiceBarang.query.filter_by(user_id=current_user.id)
        for record in query.order_by(ServiceBarang.id.desc()).limit(500):
            rows.append(mobile_item(
                record.id,
                record.nama_barang,
                f'{record.nama_pengirim_atau_vendor} · {record.tanggal_masuk:%Y-%m-%d}',
                record.status,
                keluhan=record.keluhan,
                catatan=record.catatan_selesai or '',
                durasi=hitung_durasi_service(record),
                form_status=record.status,
                tanggal_masuk=(
                    record.tanggal_masuk.strftime('%Y-%m-%d')
                    if record.tanggal_masuk
                    else ''
                ),
                tanggal_keluar=(
                    record.tanggal_keluar.strftime('%Y-%m-%d')
                    if record.tanggal_keluar
                    else ''
                ),
            ))
    elif module == 'berita-acara':
        query = BeritaAcara.query if is_admin else BeritaAcara.query.filter_by(user_id=current_user.id)
        for record in query.order_by(BeritaAcara.id.desc()).limit(500):
            rows.append(mobile_item(
                record.id,
                f'{record.nomor_ba} · {record.judul}',
                f'{record.tanggal} · {record.kota}',
                record.status,
                lokasi=record.lokasi_lapangan,
                pihak_pertama=record.pihak_pertama_nama,
                pihak_kedua=record.pihak_kedua_nama,
                uraian=record.uraian_pekerjaan,
            ))
    elif module == 'tanda-terima':
        query = TandaTerima.query if is_admin else TandaTerima.query.filter_by(user_id=current_user.id)
        for record in query.order_by(TandaTerima.id.desc()).limit(500):
            rows.append(mobile_item(
                record.id,
                record.judul_tanda_terima,
                f'{record.tanggal_barang} · {record.kota} · {record.jumlah_barang} barang',
                '',
                items=[
                    {
                        'nama_barang': item.nama_barang,
                        'jumlah_barang': item.jumlah_barang,
                        'keterangan_barang': item.keterangan_barang or '',
                    }
                    for item in record.items
                ],
            ))
    elif module == 'hasil-kerja':
        query = HasilKerja.query if is_admin else HasilKerja.query.filter_by(user_id=current_user.id)
        for record in query.order_by(HasilKerja.waktu_upload.desc()).limit(500):
            rows.append(mobile_item(
                record.id,
                record.judul,
                f'{record.nama_perusahaan} · {record.nama_file_asli}',
                '',
                keterangan=record.keterangan or '',
                ukuran=record.ukuran_teks,
                nama_file_asli=record.nama_file_asli,
                download_url=url_for('download_hasil_kerja', id=record.id),
            ))
    elif module == 'log-aktivitas':
        if not is_admin:
            return jsonify({'error': 'Akses ditolak.'}), 403
        for record in ActivityLog.query.order_by(
            ActivityLog.waktu.desc(),
            ActivityLog.id.desc(),
        ).limit(500):
            rows.append(mobile_item(
                record.id,
                f'{record.modul} · {record.aksi}',
                f'{record.nama_lengkap} · {record.waktu:%Y-%m-%d %H:%M}',
                '',
                username=record.username,
                deskripsi=record.deskripsi or '',
                ip_address=record.ip_address or '',
            ))
    elif module == 'users':
        if not is_admin:
            return jsonify({'error': 'Akses ditolak.'}), 403
        for record in User.query.order_by(User.id.desc()).limit(500):
            rows.append(mobile_item(
                record.id,
                record.nama_lengkap,
                f'@{record.username}',
                record.role,
                username=record.username,
                nama_lengkap=record.nama_lengkap,
                role=record.role,
            ))
    elif module != 'ganti-password':
        return jsonify({'error': 'Modul tidak ditemukan.'}), 404

    return jsonify({'items': rows})


@app.route('/logout')
@login_required
def logout():
    catat_log('Auth', 'Logout', f'{current_user.nama_lengkap} keluar dari sistem')
    logout_user()
    return redirect(url_for('login'))


@app.route('/dashboard')
@login_required
def dashboard():
    from datetime import timedelta

    today_dt = datetime.now()
    today = today_dt.strftime('%Y-%m-%d')
    dashboard_stats = None

    if current_user.role == 'superadmin':
        total_inv = Inventory.query.count()
        total_gudang = TransaksiGudang.query.count()
        total_service_aktif = ServiceBarang.query.filter_by(status='Masuk').count()
        total_agenda = Agenda.query.count()
        total_absen_hari_ini = Absensi.query.filter_by(tanggal=today).count()
        total_karyawan = User.query.count()
        total_tanda_terima = TandaTerima.query.count()
        admin_alerts = hitung_admin_alerts()
        total_request_pending = len(admin_alerts['request_baru'])

        chart_absen_labels = []
        chart_absen_hadir = []
        chart_absen_izin = []
        for offset in range(6, -1, -1):
            d_str = (today_dt - timedelta(days=offset)).strftime('%Y-%m-%d')
            chart_absen_labels.append((today_dt - timedelta(days=offset)).strftime('%d/%m'))
            day_rows = Absensi.query.filter_by(tanggal=d_str).all()
            hadir_cnt = sum(1 for r in day_rows if (r.status or '').startswith('Hadir'))
            izin_cnt = sum(1 for r in day_rows if not (r.status or '').startswith('Hadir'))
            chart_absen_hadir.append(hadir_cnt)
            chart_absen_izin.append(izin_cnt)

        gudang_masuk = db.session.query(db.func.coalesce(db.func.sum(TransaksiGudang.jumlah), 0)).filter_by(jenis='Masuk').scalar() or 0
        gudang_keluar = db.session.query(db.func.coalesce(db.func.sum(TransaksiGudang.jumlah), 0)).filter_by(jenis='Keluar').scalar() or 0

        log_modul_rows = (
            db.session.query(ActivityLog.modul, db.func.count(ActivityLog.id))
            .group_by(ActivityLog.modul)
            .order_by(db.func.count(ActivityLog.id).desc())
            .all()
        )
        chart_log_labels = [r[0] for r in log_modul_rows]
        chart_log_values = [r[1] for r in log_modul_rows]

        recent_logs = ActivityLog.query.order_by(ActivityLog.waktu.desc(), ActivityLog.id.desc()).limit(8).all()
        recent_agendas = Agenda.query.order_by(Agenda.id.desc()).limit(6).all()
        absensi_hari_ini_list = Absensi.query.filter_by(tanggal=today).order_by(Absensi.id.desc()).limit(8).all()

        dashboard_stats = {
            'total_karyawan': total_karyawan,
            'total_tanda_terima': total_tanda_terima,
            'chart_absen_labels': chart_absen_labels,
            'chart_absen_hadir': chart_absen_hadir,
            'chart_absen_izin': chart_absen_izin,
            'gudang_masuk': int(gudang_masuk),
            'gudang_keluar': int(gudang_keluar),
            'chart_log_labels': chart_log_labels,
            'chart_log_values': chart_log_values,
            'recent_logs': recent_logs,
            'recent_agendas': recent_agendas,
            'absensi_hari_ini_list': absensi_hari_ini_list,
        }
    else:
        total_inv = 0
        total_gudang = TransaksiGudang.query.filter_by(user_id=current_user.id).count()
        total_service_aktif = ServiceBarang.query.filter_by(user_id=current_user.id, status='Masuk').count()
        total_agenda = Agenda.query.filter_by(user_id=current_user.id).count()
        total_absen_hari_ini = Absensi.query.filter_by(user_id=current_user.id, tanggal=today).count()
        admin_alerts = None
        total_request_pending = RequestBarang.query.filter_by(user_id=current_user.id, status='Menunggu ACC').count()

    return render_template(
        'dashboard.html',
        total_inv=total_inv,
        total_gudang=total_gudang,
        total_service_aktif=total_service_aktif,
        total_agenda=total_agenda,
        total_absen_hari_ini=total_absen_hari_ini,
        admin_alerts=admin_alerts,
        total_request_pending=total_request_pending,
        dashboard_stats=dashboard_stats,
    )


@app.route('/inventory', methods=['GET', 'POST'])
@login_required
def inventory():
    if request.method == 'POST' and current_user.role != 'superadmin':
        flash('Akses ditolak! Hanya admin yang dapat mengelola inventory.', 'danger')
        return redirect(url_for('inventory'))

    if request.method == 'POST':
        aksi = (request.form.get('aksi') or 'tambah').strip()
        if aksi == 'edit':
            item_id = request.form.get('item_id', type=int)
            item = db.session.get(Inventory, item_id) if item_id else None
            if not item:
                flash('Barang inventory tidak ditemukan.', 'danger')
                return redirect(url_for('inventory'))

            kode = (request.form.get('kode_barang') or '').strip()
            nama = (request.form.get('nama_barang') or '').strip()
            kategori = (request.form.get('kategori') or '').strip()
            kondisi = (request.form.get('kondisi') or '').strip()
            try:
                jumlah = int(request.form.get('jumlah') or '')
            except ValueError:
                flash('Jumlah barang harus berupa angka nol atau lebih.', 'danger')
                return redirect(url_for('inventory'))

            if not kode or not nama or not kategori or not kondisi or jumlah < 0:
                flash('Lengkapi seluruh data barang dan pastikan jumlah tidak negatif.', 'danger')
                return redirect(url_for('inventory'))

            kode_dipakai = Inventory.query.filter(
                Inventory.kode_barang == kode,
                Inventory.id != item.id,
            ).first()
            if kode_dipakai:
                flash(f'Kode barang "{kode}" sudah digunakan.', 'danger')
                return redirect(url_for('inventory'))

            item.kode_barang = kode
            item.nama_barang = nama
            item.kategori = kategori
            item.jumlah = jumlah
            item.kondisi = kondisi
            item.lokasi = (request.form.get('lokasi') or '').strip() or None
            gambar_baru = save_image(request.files.get('gambar'))
            if gambar_baru:
                item.gambar = gambar_baru

            try:
                db.session.commit()
            except IntegrityError:
                db.session.rollback()
                flash(f'Kode barang "{kode}" sudah digunakan.', 'danger')
                return redirect(url_for('inventory'))

            catat_log('Inventory', 'Edit Barang', f'Memperbarui barang {nama} (kode: {kode}, jumlah: {jumlah}, kondisi: {kondisi})')
            flash('Barang inventory berhasil diperbarui!', 'success')
            return redirect(url_for('inventory'))

        if aksi != 'tambah':
            flash('Aksi inventory tidak dikenali.', 'danger')
            return redirect(url_for('inventory'))

        kode = (request.form.get('kode_barang') or '').strip()
        nama = (request.form.get('nama_barang') or '').strip()
        kategori = (request.form.get('kategori') or '').strip()
        jumlah = int(request.form.get('jumlah') or 0)
        kondisi = request.form.get('kondisi') or 'Baik'
        lokasi = (request.form.get('lokasi') or '').strip() or None
        gambar = save_image(request.files.get('gambar'))

        item = Inventory(
            kode_barang=kode,
            nama_barang=nama,
            kategori=kategori,
            jumlah=jumlah,
            kondisi=kondisi,
            lokasi=lokasi,
            gambar=gambar,
        )
        db.session.add(item)
        db.session.commit()
        catat_log('Inventory', 'Tambah Barang', f'Menambahkan barang {nama} (kode: {kode}, jumlah: {jumlah}, kondisi: {kondisi})')
        flash('Barang inventory berhasil ditambahkan!', 'success')
        return redirect(url_for('inventory'))

    tgl_dari, tgl_sampai = get_date_range_args()
    items = apply_date_filter_dt(Inventory.query, Inventory.tanggal_input, tgl_dari, tgl_sampai).order_by(Inventory.id.desc()).all()
    return render_template('inventory.html', items=items, tgl_dari=tgl_dari, tgl_sampai=tgl_sampai)


@app.route('/gudang', methods=['GET', 'POST'])
@login_required
def gudang():
    stok_map = hitung_stok_gudang()

    if request.method == 'POST':
        jenis = request.form.get('jenis')
        jumlah = int(request.form.get('jumlah') or 0)
        keterangan = request.form.get('keterangan')
        gambar = save_image(request.files.get('gambar'))

        if jumlah <= 0:
            flash('Jumlah barang harus lebih dari 0!', 'danger')
            return redirect(url_for('gudang'))

        if jenis == 'Keluar':
            nama = (request.form.get('nama_barang_dropdown') or '').strip()
            tersedia = stok_map.get(nama, {}).get('stok', 0)
            if not nama or tersedia <= 0:
                flash('Barang tidak tersedia di stok gudang untuk pengeluaran!', 'danger')
                return redirect(url_for('gudang'))
            if jumlah > tersedia:
                flash(f'Stok "{nama}" tidak cukup! Tersedia: {tersedia}, diminta: {jumlah}.', 'danger')
                return redirect(url_for('gudang'))
        else:
            pilihan_lama = (request.form.get('nama_barang_dropdown') or '').strip()
            nama_baru = (request.form.get('nama_barang_baru') or '').strip()
            nama = nama_baru if nama_baru else pilihan_lama
            if not nama:
                flash('Nama barang masuk wajib diisi atau dipilih!', 'danger')
                return redirect(url_for('gudang'))

        trx = TransaksiGudang(
            user_id=current_user.id,
            jenis=jenis,
            nama_barang=nama,
            jumlah=jumlah,
            keterangan=keterangan,
            gambar=gambar,
        )
        db.session.add(trx)
        db.session.commit()
        catat_log('Gudang', f'Barang {jenis}', f'Mencatat transaksi {jenis} "{nama}" sejumlah {jumlah}' + (f' ({keterangan})' if keterangan else ''))
        flash(f'Transaksi {jenis} "{nama}" ({jumlah}) berhasil dicatat!', 'success')
        return redirect(url_for('gudang'))

    tgl_dari, tgl_sampai = get_date_range_args()
    if current_user.role == 'superadmin':
        q_gudang = TransaksiGudang.query
    else:
        q_gudang = TransaksiGudang.query.filter_by(user_id=current_user.id)
    items = apply_date_filter_dt(q_gudang, TransaksiGudang.tanggal, tgl_dari, tgl_sampai).order_by(TransaksiGudang.id.desc()).all()

    stok_list = sorted(stok_map.values(), key=lambda x: x['nama_barang'].lower())
    stok_tersedia_list = [s for s in stok_list if s['stok'] > 0]
    jumlah_item_tersedia = len(stok_tersedia_list)

    return render_template(
        'gudang.html',
        items=items,
        stok_list=stok_list,
        stok_tersedia_list=stok_tersedia_list,
        jumlah_item_tersedia=jumlah_item_tersedia,
    )


@app.route('/agenda', methods=['GET', 'POST'])
@login_required
def agenda():
    if request.method == 'POST':
        tanggal = (request.form.get('tanggal') or datetime.now().strftime('%Y-%m-%d')).strip()
        raw_items_json = (request.form.get('items_json') or '').strip()
        parsed_items = []

        if raw_items_json:
            try:
                arr = json.loads(raw_items_json)
                for row in arr:
                    keg = (row.get('kegiatan') or '').strip()
                    desk = (row.get('deskripsi') or '').strip()
                    lok = normalisasi_lokasi_agenda(row.get('lokasi'))
                    st = (row.get('status') or 'Proses').strip() or 'Proses'
                    if keg:
                        parsed_items.append((keg, desk or None, lok, st))
            except (ValueError, TypeError):
                parsed_items = []

        if not parsed_items:
            kegiatans = request.form.getlist('kegiatan[]') or [request.form.get('kegiatan') or '']
            deskripsis = request.form.getlist('deskripsi[]') or [request.form.get('deskripsi') or '']
            lokasis = request.form.getlist('lokasi[]') or [request.form.get('lokasi') or 'Di Kantor']
            statuses = request.form.getlist('status[]') or [request.form.get('status') or 'Proses']
            for keg, desk, lok, st in zip(kegiatans, deskripsis, lokasis, statuses):
                keg_s = (keg or '').strip()
                if keg_s:
                    parsed_items.append((
                        keg_s,
                        (desk or '').strip() or None,
                        normalisasi_lokasi_agenda(lok),
                        (st or 'Proses').strip() or 'Proses',
                    ))

        if not parsed_items:
            flash('Minimal 1 kegiatan wajib diisi!', 'danger')
            return redirect(url_for('agenda'))

        try:
            for keg_s, desk_s, lok_s, st_s in parsed_items:
                db.session.add(Agenda(
                    user_id=current_user.id,
                    tanggal=tanggal,
                    kegiatan=keg_s,
                    deskripsi=desk_s,
                    lokasi=lok_s,
                    status=st_s,
                ))
            db.session.commit()
            catat_log('Agenda', 'Tambah Agenda', f'Menambahkan {len(parsed_items)} agenda harian untuk tanggal {tanggal}')
            flash(f'{len(parsed_items)} agenda harian berhasil disimpan!', 'success')
        except Exception as e:
            db.session.rollback()
            flash(f'Gagal menyimpan agenda: {e}', 'danger')
        return redirect(url_for('agenda'))

    tgl_dari, tgl_sampai = get_date_range_args()
    if current_user.role == 'superadmin':
        q_agenda = Agenda.query
    else:
        q_agenda = Agenda.query.filter_by(user_id=current_user.id)
    items = apply_date_filter_str(q_agenda, Agenda.tanggal, tgl_dari, tgl_sampai).order_by(
        Agenda.tanggal.desc(),
        Agenda.id.desc(),
    ).all()

    grouped_map = {}
    grouped_agendas = []
    for item in items:
        key = (item.tanggal, item.user_id)
        if key not in grouped_map:
            group = {
                'tanggal': item.tanggal,
                'user_id': item.user_id,
                'nama_lengkap': item.user.nama_lengkap if item.user else '-',
                'kegiatan_list': [],
            }
            grouped_map[key] = group
            grouped_agendas.append(group)
        grouped_map[key]['kegiatan_list'].append(item)

    return render_template(
        'agenda.html',
        items=items,
        grouped_agendas=grouped_agendas,
        today=datetime.now().strftime('%Y-%m-%d'),
        tgl_dari=tgl_dari,
        tgl_sampai=tgl_sampai,
    )


@app.route('/agenda/edit/<int:id>', methods=['POST'])
@login_required
def edit_agenda(id):
    ag = db.session.get(Agenda, id)
    if not ag:
        flash('Agenda tidak ditemukan!', 'danger')
        return redirect(url_for('agenda'))
    if current_user.role != 'superadmin' and ag.user_id != current_user.id:
        flash('Akses ditolak!', 'danger')
        return redirect(url_for('agenda'))

    tanggal = (request.form.get('tanggal') or ag.tanggal).strip()
    kegiatan = (request.form.get('kegiatan') or '').strip()
    deskripsi = (request.form.get('deskripsi') or '').strip() or None
    lokasi = normalisasi_lokasi_agenda(request.form.get('lokasi'))
    status = (request.form.get('status') or ag.status).strip()

    if not kegiatan:
        flash('Nama kegiatan wajib diisi!', 'danger')
        return redirect(url_for('agenda'))

    ag.tanggal = tanggal
    ag.kegiatan = kegiatan
    ag.deskripsi = deskripsi
    ag.lokasi = lokasi
    ag.status = status
    db.session.commit()
    catat_log('Agenda', 'Edit Agenda', f'Memperbarui agenda "{ag.kegiatan}" ({ag.tanggal}, status: {ag.status})')
    flash('Agenda harian berhasil diperbarui!', 'success')
    return redirect(url_for('agenda'))


@app.route('/absensi', methods=['GET', 'POST'])
@login_required
def absensi():
    today = datetime.now().strftime('%Y-%m-%d')
    now_time = datetime.now().strftime('%H:%M:%S')
    absen_hari_ini = Absensi.query.filter_by(user_id=current_user.id, tanggal=today).first()

    if request.method == 'POST':
        tipe = (request.form.get('tipe') or '').strip()

        if tipe in ('izin_sakit', 'izin_cuti'):
            tanggal_izin = (request.form.get('tanggal_izin') or today).strip()
            keterangan = (request.form.get('keterangan_izin') or '').strip()
            bukti_file = request.files.get('bukti_izin')
            bukti = save_bukti_izin(bukti_file)
            status_izin = 'Izin Sakit' if tipe == 'izin_sakit' else 'Izin Cuti'

            if not keterangan:
                flash('Keterangan / alasan izin wajib diisi!', 'warning')
                return redirect(url_for('absensi'))

            if bukti_file and bukti_file.filename and not bukti:
                flash('Format bukti izin tidak didukung. Gunakan PNG, JPG, JPEG, WEBP, GIF, atau PDF.', 'warning')
                return redirect(url_for('absensi'))

            rec = Absensi.query.filter_by(user_id=current_user.id, tanggal=tanggal_izin).first()
            if rec:
                rec.status = status_izin
                rec.keterangan_izin = keterangan
                if bukti:
                    rec.bukti_izin = bukti
                rec.jam_masuk = None
                rec.jam_pulang = None
            else:
                rec = Absensi(
                    user_id=current_user.id,
                    tanggal=tanggal_izin,
                    status=status_izin,
                    keterangan_izin=keterangan,
                    bukti_izin=bukti,
                )
                db.session.add(rec)
            db.session.commit()
            catat_log('Absensi', status_izin, f'Mencatat {status_izin} untuk tanggal {tanggal_izin}' + (f' ({keterangan})' if keterangan else ''))
            flash(f'{status_izin} untuk tanggal {tanggal_izin} berhasil dicatat.', 'success')
            return redirect(url_for('absensi'))

        lat = parse_float_coord(request.form.get('lat'))
        lng = parse_float_coord(request.form.get('lng'))
        akurasi = parse_float_coord(request.form.get('akurasi'))
        alamat = (request.form.get('alamat') or '').strip() or None

        if lat is None or lng is None:
            status_lokasi = 'Hadir (Tanpa GPS)'
            info_gps = 'Tanpa GPS'
        else:
            status_lokasi = 'Hadir'
            info_gps = 'GPS terdeteksi'

        if tipe == 'masuk' and not absen_hari_ini:
            new_absen = Absensi(
                user_id=current_user.id,
                tanggal=today,
                jam_masuk=now_time,
                status=status_lokasi,
                lat_masuk=lat,
                lng_masuk=lng,
                akurasi_masuk=akurasi,
                alamat_masuk=alamat,
            )
            db.session.add(new_absen)
            db.session.commit()
            catat_log('Absensi', 'Absen Masuk', f'Absen masuk pukul {now_time} ({status_lokasi}, {info_gps})')
            flash(f'Absen Masuk berhasil ({now_time}) · {info_gps}.', 'success')
        elif tipe == 'pulang' and absen_hari_ini and not absen_hari_ini.jam_pulang:
            absen_hari_ini.jam_pulang = now_time
            absen_hari_ini.lat_pulang = lat
            absen_hari_ini.lng_pulang = lng
            absen_hari_ini.akurasi_pulang = akurasi
            absen_hari_ini.alamat_pulang = alamat
            if lat is None or lng is None:
                if normalisasi_status_absensi(absen_hari_ini.status) == 'Hadir':
                    absen_hari_ini.status = 'Hadir (Tanpa GPS)'
            elif normalisasi_status_absensi(absen_hari_ini.status) != (absen_hari_ini.status or ''):
                absen_hari_ini.status = normalisasi_status_absensi(absen_hari_ini.status)
            db.session.commit()
            catat_log('Absensi', 'Absen Pulang', f'Absen pulang pukul {now_time} ({info_gps})')
            flash(f'Absen Pulang berhasil ({now_time}) · {info_gps}.', 'success')
        return redirect(url_for('absensi'))

    bulan = (request.args.get('bulan') or '').strip()
    filter_user_id = (request.args.get('user_id') or '').strip()
    filter_status = (request.args.get('status') or '').strip()
    target_hari_raw = (request.args.get('target_hari') or '').strip()
    try:
        target_hari = int(target_hari_raw) if target_hari_raw else None
    except ValueError:
        target_hari = None

    base_q = Absensi.query if current_user.role == 'superadmin' else Absensi.query.filter_by(user_id=current_user.id)
    filtered_q = filter_absensi_query(base_q, bulan=bulan, user_id=filter_user_id)
    if filter_status:
        filtered_q = filtered_q.filter(Absensi.status.like(f'%{filter_status}%'))
    items = filtered_q.order_by(Absensi.id.desc()).all()

    riwayat_per_user_map = {}
    durasi_kerja_map = {}
    for item in items:
        user = item.user
        if item.user_id not in riwayat_per_user_map:
            riwayat_per_user_map[item.user_id] = {
                'user_id': item.user_id,
                'nama_lengkap': user.nama_lengkap if user else '-',
                'username': user.username if user else '-',
                'records': [],
            }
        riwayat_per_user_map[item.user_id]['records'].append(item)
        durasi_kerja_map[item.id] = hitung_durasi_kerja(item.jam_masuk, item.jam_pulang)

    riwayat_per_user = sorted(
        riwayat_per_user_map.values(),
        key=lambda group: group['nama_lengkap'].lower(),
    )
    report_karyawan = hitung_report_absensi(items, periode_hari=target_hari)
    persen_map = {row['user_id']: row['persentase'] for row in report_karyawan}

    daftar_user = User.query.order_by(User.nama_lengkap.asc()).all() if current_user.role == 'superadmin' else []

    gps_points = []
    if current_user.role == 'superadmin':
        for r in items:
            if r.lat_masuk is not None and r.lng_masuk is not None:
                gps_points.append({
                    'nama': r.user.nama_lengkap,
                    'tanggal': r.tanggal,
                    'tipe': 'Masuk',
                    'jam': r.jam_masuk or '-',
                    'lat': r.lat_masuk,
                    'lng': r.lng_masuk,
                    'alamat': r.alamat_masuk or '-',
                })
            if r.lat_pulang is not None and r.lng_pulang is not None:
                gps_points.append({
                    'nama': r.user.nama_lengkap,
                    'tanggal': r.tanggal,
                    'tipe': 'Pulang',
                    'jam': r.jam_pulang or '-',
                    'lat': r.lat_pulang,
                    'lng': r.lng_pulang,
                    'alamat': r.alamat_pulang or '-',
                })

    return render_template(
        'absensi.html',
        items=items,
        riwayat_per_user=riwayat_per_user,
        durasi_kerja_map=durasi_kerja_map,
        absen_hari_ini=absen_hari_ini,
        today=today,
        report_karyawan=report_karyawan,
        persen_map=persen_map,
        daftar_user=daftar_user,
        bulan=bulan,
        filter_user_id=filter_user_id,
        filter_status=filter_status,
        target_hari=target_hari_raw,
        office_lat=OFFICE_LAT,
        office_lng=OFFICE_LNG,
        gps_points=gps_points,
        normalisasi_status_absensi=normalisasi_status_absensi,
    )


@app.route('/absensi/bukti/<int:id>')
@login_required
def lihat_bukti_izin(id):
    rec = Absensi.query.get_or_404(id)
    if current_user.role != 'superadmin' and rec.user_id != current_user.id:
        flash('Akses ditolak!', 'danger')
        return redirect(url_for('absensi'))
    if not rec.bukti_izin:
        flash('Bukti izin tidak tersedia.', 'warning')
        return redirect(url_for('absensi'))

    rel_name = os.path.basename(rec.bukti_izin.replace('\\', '/'))
    full_path = os.path.join(app.config['UPLOAD_FOLDER'], rel_name)
    if not os.path.isfile(full_path):
        flash('File bukti izin tidak ditemukan di folder uploads.', 'danger')
        return redirect(url_for('absensi'))

    return send_file(os.path.abspath(full_path), as_attachment=False)


@app.route('/service', methods=['GET', 'POST'])
@login_required
def service():
    if request.method == 'POST':
        nama = (request.form.get('nama_barang') or '').strip()
        keluhan = (request.form.get('keluhan') or '').strip()
        vendor = (request.form.get('vendor') or '').strip()
        tgl_masuk = parse_date_input(request.form.get('tanggal_masuk'), fallback=datetime.now())
        tgl_keluar_raw = (request.form.get('tanggal_keluar') or '').strip()
        catatan = (request.form.get('catatan_selesai') or '').strip() or None
        foto_masuk = save_image(request.files.get('foto_masuk'))
        foto_keluar = save_image(request.files.get('foto_keluar'))

        status = 'Masuk'
        tgl_keluar = None
        if tgl_keluar_raw:
            tgl_keluar = parse_date_input(tgl_keluar_raw, fallback=datetime.now())
            status = 'Selesai / Keluar'

        srv = ServiceBarang(
            user_id=current_user.id,
            nama_barang=nama,
            keluhan=keluhan,
            nama_pengirim_atau_vendor=vendor,
            status=status,
            catatan_selesai=catatan,
            foto_masuk=foto_masuk,
            foto_keluar=foto_keluar,
            tanggal_masuk=tgl_masuk,
            tanggal_keluar=tgl_keluar,
        )
        db.session.add(srv)
        db.session.commit()
        catat_log('Service', 'Tambah Service', f'Mencatat barang service "{nama}" (vendor/pengirim: {vendor}, status: {status})')
        flash('Barang service berhasil dicatat!', 'success')
        return redirect(url_for('service'))

    tgl_dari, tgl_sampai = get_date_range_args()
    if current_user.role == 'superadmin':
        q_srv = ServiceBarang.query
    else:
        q_srv = ServiceBarang.query.filter_by(user_id=current_user.id)
    items = apply_date_filter_dt(q_srv, ServiceBarang.tanggal_masuk, tgl_dari, tgl_sampai).order_by(ServiceBarang.id.desc()).all()

    service_rows = [{'item': s, 'durasi': hitung_durasi_service(s)} for s in items]
    return render_template(
        'service.html',
        items=items,
        service_rows=service_rows,
        today=datetime.now().strftime('%Y-%m-%d'),
        tgl_dari=tgl_dari,
        tgl_sampai=tgl_sampai,
    )


@app.route('/service/selesai/<int:id>', methods=['POST'])
@login_required
def service_selesai(id):
    srv = ServiceBarang.query.get_or_404(id)
    if current_user.role != 'superadmin' and srv.user_id != current_user.id:
        flash('Akses ditolak!', 'danger')
        return redirect(url_for('service'))

    catatan = (request.form.get('catatan_selesai') or '').strip()
    tgl_keluar = parse_date_input(request.form.get('tanggal_keluar'), fallback=datetime.now())
    if srv.tanggal_masuk and tgl_keluar < srv.tanggal_masuk:
        tgl_keluar = srv.tanggal_masuk

    srv.status = 'Selesai / Keluar'
    srv.catatan_selesai = catatan or srv.catatan_selesai or 'Selesai'
    srv.tanggal_keluar = tgl_keluar
    foto_keluar_baru = save_image(request.files.get('foto_keluar'))
    if foto_keluar_baru:
        srv.foto_keluar = foto_keluar_baru
    try:
        db.session.commit()
        catat_log('Service', 'Selesai Service', f'Menyelesaikan service "{srv.nama_barang}" (catatan: {srv.catatan_selesai})')
        flash('Barang service ditandai selesai/keluar; durasi di kantor dihentikan.', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'Gagal menyelesaikan service: {e}', 'danger')
    return redirect(url_for('service'))


@app.route('/service/edit-tanggal/<int:id>', methods=['POST'])
@login_required
def service_edit_tanggal(id):
    srv = ServiceBarang.query.get_or_404(id)
    if current_user.role != 'superadmin' and srv.user_id != current_user.id:
        flash('Akses ditolak!', 'danger')
        return redirect(url_for('service'))

    nama = (request.form.get('nama_barang') or '').strip()
    keluhan = (request.form.get('keluhan') or '').strip()
    vendor = (request.form.get('vendor') or '').strip()
    if nama:
        srv.nama_barang = nama
    if keluhan:
        srv.keluhan = keluhan
    if vendor:
        srv.nama_pengirim_atau_vendor = vendor

    tgl_masuk = parse_date_input(request.form.get('tanggal_masuk'), fallback=srv.tanggal_masuk or datetime.now())
    tgl_keluar_raw = (request.form.get('tanggal_keluar') or '').strip()
    catatan = (request.form.get('catatan_selesai') or '').strip()
    status_input = request.form.get('status')

    srv.tanggal_masuk = tgl_masuk
    srv.catatan_selesai = catatan or None

    if tgl_keluar_raw:
        tgl_keluar = parse_date_input(tgl_keluar_raw, fallback=datetime.now())
        if tgl_keluar < tgl_masuk:
            tgl_keluar = tgl_masuk
        srv.tanggal_keluar = tgl_keluar
        srv.status = 'Selesai / Keluar'
    else:
        srv.tanggal_keluar = None
        srv.status = 'Selesai / Keluar' if status_input == 'Selesai / Keluar' else 'Masuk'

    foto_masuk_baru = save_image(request.files.get('foto_masuk'))
    if foto_masuk_baru:
        srv.foto_masuk = foto_masuk_baru
    foto_keluar_baru = save_image(request.files.get('foto_keluar'))
    if foto_keluar_baru:
        srv.foto_keluar = foto_keluar_baru

    try:
        db.session.commit()
        catat_log('Service', 'Edit Service', f'Memperbarui data & foto service "{srv.nama_barang}" (status: {srv.status})')
        flash('Data, tanggal, note & foto service berhasil diperbarui!', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'Gagal memperbarui service: {e}', 'danger')
    return redirect(url_for('service'))


@app.route('/tanda-terima', methods=['GET', 'POST'])
@login_required
def tanda_terima():
    if request.method == 'POST':
        judul = (request.form.get('judul_tanda_terima') or '').strip()
        tanggal_barang = (request.form.get('tanggal_barang') or datetime.now().strftime('%Y-%m-%d')).strip()
        kota = (request.form.get('kota') or '').strip()

        raw_items_json = (request.form.get('items_json') or '').strip()
        parsed_items = []
        if raw_items_json:
            try:
                arr = json.loads(raw_items_json)
                for row in arr:
                    nama = (row.get('nama_barang') or '').strip()
                    jml = int(row.get('jumlah_barang') or 0)
                    ket = (row.get('keterangan_barang') or '').strip()
                    if nama and jml > 0:
                        parsed_items.append((nama, jml, ket))
            except (ValueError, TypeError):
                parsed_items = []

        if not parsed_items:
            names = request.form.getlist('nama_barang[]') or [request.form.get('nama_barang') or '']
            qtys = request.form.getlist('jumlah_barang[]') or [request.form.get('jumlah_barang') or '0']
            notes = request.form.getlist('keterangan_barang[]') or [request.form.get('keterangan_barang') or '']
            for nama, jml, ket in zip(names, qtys, notes):
                nama_s = (nama or '').strip()
                jml_i = int(jml or 0)
                if nama_s and jml_i > 0:
                    parsed_items.append((nama_s, jml_i, (ket or '').strip()))

        if not parsed_items:
            flash('Minimal 1 barang dengan jumlah lebih dari 0 wajib diisi!', 'danger')
            return redirect(url_for('tanda_terima'))

        first_nama, first_jml, first_ket = parsed_items[0]
        total_jml = sum(x[1] for x in parsed_items)

        data = TandaTerima(
            user_id=current_user.id,
            judul_tanda_terima=judul,
            nama_barang=first_nama,
            jumlah_barang=total_jml,
            keterangan_barang=first_ket,
            tanggal_barang=tanggal_barang,
            kota=kota,
        )
        for nama_s, jml_i, ket_s in parsed_items:
            data.items.append(
                TandaTerimaItem(
                    nama_barang=nama_s,
                    jumlah_barang=jml_i,
                    keterangan_barang=ket_s,
                )
            )
        db.session.add(data)
        db.session.commit()
        catat_log('Tanda Terima', 'Buat Tanda Terima', f'Membuat tanda terima "{data.judul_tanda_terima}" ({len(data.items)} item)')
        flash('Tanda terima barang berhasil disimpan!', 'success')
        return redirect(url_for('tanda_terima'))

    tgl_dari, tgl_sampai = get_date_range_args()
    if current_user.role == 'superadmin':
        q_tt = TandaTerima.query
    else:
        q_tt = TandaTerima.query.filter_by(user_id=current_user.id)
    raw_records = apply_date_filter_str(q_tt, TandaTerima.tanggal_barang, tgl_dari, tgl_sampai).order_by(TandaTerima.id.desc()).all()

    records = []
    for r in raw_records:
        daftar = ambil_items_tanda_terima(r)
        records.append({
            'data': r,
            'daftar_barang': daftar,
            'total_jumlah': sum(x['jumlah_barang'] for x in daftar),
        })

    return render_template('tanda_terima.html', records=records, today=datetime.now().strftime('%Y-%m-%d'), tgl_dari=tgl_dari, tgl_sampai=tgl_sampai)


@app.route('/tanda-terima/cetak/<int:id>')
@login_required
def cetak_tanda_terima(id):
    data = TandaTerima.query.get_or_404(id)
    if current_user.role != 'superadmin' and data.user_id != current_user.id:
        flash('Akses ditolak!', 'danger')
        return redirect(url_for('tanda_terima'))
    daftar_barang = ambil_items_tanda_terima(data)
    return render_template('cetak_tanda_terima.html', data=data, daftar_barang=daftar_barang)


@app.route('/tanda-terima/hapus/<int:id>')
@login_required
def hapus_tanda_terima(id):
    data = TandaTerima.query.get_or_404(id)
    if current_user.role != 'superadmin' and data.user_id != current_user.id:
        flash('Akses ditolak!', 'danger')
        return redirect(url_for('tanda_terima'))
    db.session.delete(data)
    db.session.commit()
    catat_log('Tanda Terima', 'Hapus Tanda Terima', f'Menghapus tanda terima "{data.judul_tanda_terima}"')
    flash('Tanda terima barang berhasil dihapus!', 'success')
    return redirect(url_for('tanda_terima'))


@app.route('/request-barang', methods=['GET', 'POST'])
@login_required
def request_barang():
    if request.method == 'POST':
        raw_items_json = (request.form.get('items_json') or '').strip()
        parsed_items = []

        if raw_items_json:
            try:
                arr = json.loads(raw_items_json)
                for row in arr:
                    nama = (row.get('nama_barang') or '').strip()
                    jml = int(row.get('jumlah') or 0)
                    ket = (row.get('keterangan') or '').strip()
                    if nama and jml > 0:
                        parsed_items.append((nama, jml, ket))
            except (ValueError, TypeError):
                parsed_items = []

        if not parsed_items:
            names = request.form.getlist('nama_barang[]')
            qtys = request.form.getlist('jumlah[]')
            notes = request.form.getlist('keterangan[]')
            for nama, jml, ket in zip(names, qtys, notes):
                nama_s = (nama or '').strip()
                jml_i = int(jml or 0)
                if nama_s and jml_i > 0:
                    parsed_items.append((nama_s, jml_i, (ket or '').strip()))

        if not parsed_items:
            flash('Minimal 1 barang dengan jumlah lebih dari 0 wajib diisi!', 'danger')
            return redirect(url_for('request_barang'))

        req = RequestBarang(
            user_id=current_user.id,
            status='Menunggu ACC',
        )
        for nama_s, jml_i, ket_s in parsed_items:
            req.items.append(
                RequestBarangItem(
                    nama_barang=nama_s,
                    jumlah=jml_i,
                    keterangan=ket_s or None,
                )
            )
        db.session.add(req)
        db.session.commit()
        catat_log('Request Barang', 'Buat Request', f'Mengajukan request #REQ-{req.id:04d} ({len(req.items)} item)')
        flash('Request barang berhasil dikirim dan menunggu persetujuan admin.', 'success')
        return redirect(url_for('request_barang'))

    tgl_dari, tgl_sampai = get_date_range_args()
    if current_user.role == 'superadmin':
        q_req = RequestBarang.query
    else:
        q_req = RequestBarang.query.filter_by(user_id=current_user.id)
        try:
            current_user.last_seen_request = datetime.now()
            db.session.commit()
        except Exception:
            db.session.rollback()
    raw_reqs = apply_date_filter_dt(q_req, RequestBarang.tanggal_request, tgl_dari, tgl_sampai).order_by(RequestBarang.id.desc()).all()

    records = []
    for r in raw_reqs:
        daftar = ambil_items_request_barang(r)
        records.append({
            'req': r,
            'daftar_barang': daftar,
            'total_jumlah': sum(x['jumlah'] for x in daftar),
        })

    return render_template('request_barang.html', records=records, tgl_dari=tgl_dari, tgl_sampai=tgl_sampai)


@app.route('/request-barang/aksi/<int:id>', methods=['POST'])
@login_required
@admin_required
def aksi_request_barang(id):
    req = RequestBarang.query.get_or_404(id)
    keputusan = (request.form.get('keputusan') or '').strip()
    catatan = (request.form.get('catatan_admin') or '').strip() or None

    if keputusan == 'acc':
        req.status = 'Disetujui (ACC)'
        msg = f'Request #REQ-{req.id:04d} berhasil di-ACC.'
    elif keputusan == 'tolak':
        req.status = 'Ditolak'
        msg = f'Request #REQ-{req.id:04d} ditolak.'
    else:
        flash('Aksi tidak valid.', 'danger')
        return redirect(url_for('request_barang'))

    req.catatan_admin = catatan
    req.reviewed_by = current_user.id
    req.tanggal_keputusan = datetime.now()
    db.session.commit()
    catat_log('Request Barang', req.status, f'Memproses request #REQ-{req.id:04d} -> {req.status}' + (f' (catatan: {catatan})' if catatan else ''))
    flash(msg, 'success')
    return redirect(url_for('request_barang'))


@app.route('/request-barang/hapus/<int:id>', methods=['POST'])
@login_required
def hapus_request_barang(id):
    req = RequestBarang.query.get_or_404(id)
    if current_user.role != 'superadmin' and (req.user_id != current_user.id or req.status != 'Menunggu ACC'):
        flash('Akses ditolak atau request sudah diproses admin.', 'danger')
        return redirect(url_for('request_barang'))

    db.session.delete(req)
    db.session.commit()
    catat_log('Request Barang', 'Hapus Request', f'Menghapus request #REQ-{req.id:04d}')
    flash('Request barang berhasil dihapus.', 'success')
    return redirect(url_for('request_barang'))


@app.route('/profil/password', methods=['GET', 'POST'])
@login_required
def ganti_password():
    if request.method == 'POST':
        password_lama = request.form.get('password_lama') or ''
        password_baru = request.form.get('password_baru') or ''
        konfirmasi = request.form.get('konfirmasi_password') or ''

        if not check_password_hash(current_user.password, password_lama):
            flash('Password lama salah!', 'danger')
            return redirect(url_for('ganti_password'))

        if len(password_baru) < 4:
            flash('Password baru minimal 4 karakter!', 'danger')
            return redirect(url_for('ganti_password'))

        if password_baru != konfirmasi:
            flash('Konfirmasi password baru tidak cocok!', 'danger')
            return redirect(url_for('ganti_password'))

        current_user.password = generate_password_hash(password_baru)
        try:
            db.session.commit()
            catat_log('Profil', 'Ganti Password', f'{current_user.nama_lengkap} mengganti password akun')
            flash('Password berhasil diperbarui!', 'success')
        except Exception as e:
            db.session.rollback()
            flash(f'Gagal memperbarui password: {e}', 'danger')
        return redirect(url_for('ganti_password'))

    return render_template('ganti_password.html')


@app.route('/users', methods=['GET', 'POST'])
@login_required
@admin_required
def users():
    if request.method == 'POST':
        username = (request.form.get('username') or '').strip()
        nama_lengkap = (request.form.get('nama_lengkap') or '').strip()
        password = request.form.get('password') or ''
        role = request.form.get('role') or 'karyawan'

        if User.query.filter_by(username=username).first():
            flash('Username sudah terdaftar, gunakan username lain!', 'danger')
        else:
            new_user = User(
                username=username,
                password=generate_password_hash(password),
                nama_lengkap=nama_lengkap,
                role=role,
            )
            db.session.add(new_user)
            db.session.commit()
            catat_log('User', 'Tambah User', f'Menambahkan user {nama_lengkap} (@{username}) sebagai {role}')
            flash(f'User {nama_lengkap} berhasil ditambahkan!', 'success')
        return redirect(url_for('users'))

    all_users = User.query.order_by(User.id.desc()).all()
    return render_template('users.html', items=all_users)


@app.route('/users/edit/<int:id>', methods=['POST'])
@login_required
@admin_required
def edit_user(id):
    user = User.query.get_or_404(id)
    new_username = (request.form.get('username') or '').strip()
    new_nama = (request.form.get('nama_lengkap') or '').strip()
    new_role = request.form.get('role') or user.role

    if not new_username or not new_nama:
        flash('Username dan nama lengkap wajib diisi!', 'danger')
        return redirect(url_for('users'))

    existing = User.query.filter(User.username == new_username, User.id != user.id).first()
    if existing:
        flash('Username sudah dipakai user lain!', 'danger')
        return redirect(url_for('users'))

    user.username = new_username
    user.nama_lengkap = new_nama
    user.role = new_role

    new_password = request.form.get('password')
    if new_password and new_password.strip() != '':
        user.password = generate_password_hash(new_password.strip())

    try:
        db.session.commit()
        catat_log('User', 'Edit User', f'Memperbarui data user {user.nama_lengkap} (@{user.username}, role: {user.role})')
        flash(f'Data user {user.username} berhasil diperbarui!', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'Gagal memperbarui user: {e}', 'danger')

    return redirect(url_for('users'))


@app.route('/users/delete/<int:id>', methods=['GET', 'POST'])
@login_required
@admin_required
def delete_user(id):
    if id == current_user.id:
        flash('Anda tidak bisa menghapus akun Anda sendiri yang sedang aktif!', 'danger')
        return redirect(url_for('users'))

    user = User.query.get_or_404(id)
    try:
        TransaksiGudang.query.filter_by(user_id=user.id).delete(synchronize_session=False)
        Agenda.query.filter_by(user_id=user.id).delete(synchronize_session=False)
        Absensi.query.filter_by(user_id=user.id).delete(synchronize_session=False)
        ServiceBarang.query.filter_by(user_id=user.id).delete(synchronize_session=False)

        req_ids = [r.id for r in RequestBarang.query.filter(
            (RequestBarang.user_id == user.id) | (RequestBarang.reviewed_by == user.id)
        ).all()]
        if req_ids:
            RequestBarangItem.query.filter(RequestBarangItem.request_id.in_(req_ids)).delete(synchronize_session=False)
            RequestBarang.query.filter(RequestBarang.id.in_(req_ids)).delete(synchronize_session=False)

        tanda_terima_ids = [t.id for t in TandaTerima.query.filter_by(user_id=user.id).all()]
        if tanda_terima_ids:
            TandaTerimaItem.query.filter(TandaTerimaItem.tanda_terima_id.in_(tanda_terima_ids)).delete(synchronize_session=False)
            TandaTerima.query.filter(TandaTerima.id.in_(tanda_terima_ids)).delete(synchronize_session=False)

        ActivityLog.query.filter_by(user_id=user.id).update({'user_id': None}, synchronize_session=False)
        db.session.delete(user)
        db.session.commit()
        catat_log('User', 'Hapus User', f'Menghapus user {user.nama_lengkap} (@{user.username})')
        flash(f'User {user.username} berhasil dihapus!', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'Gagal menghapus user {user.username}: {e}', 'danger')

    return redirect(url_for('users'))


@app.route('/berita-acara', methods=['GET', 'POST'])
@login_required
def berita_acara():
    if request.method == 'POST':
        judul = (request.form.get('judul') or '').strip()
        jenis_ba = (request.form.get('jenis_ba') or 'Pekerjaan / Instalasi').strip()
        tanggal = (request.form.get('tanggal') or datetime.now().strftime('%Y-%m-%d')).strip()
        waktu_mulai = (request.form.get('waktu_mulai') or '').strip() or None
        waktu_selesai = (request.form.get('waktu_selesai') or '').strip() or None
        kota = (request.form.get('kota') or '').strip()
        lokasi_lapangan = (request.form.get('lokasi_lapangan') or '').strip()
        pihak_pertama_nama = (request.form.get('pihak_pertama_nama') or '').strip()
        pihak_pertama_jabatan = (request.form.get('pihak_pertama_jabatan') or '').strip() or None
        pihak_pertama_instansi = (request.form.get('pihak_pertama_instansi') or '').strip() or None
        pihak_kedua_nama = (request.form.get('pihak_kedua_nama') or '').strip()
        pihak_kedua_jabatan = (request.form.get('pihak_kedua_jabatan') or '').strip() or None
        pihak_kedua_instansi = (request.form.get('pihak_kedua_instansi') or '').strip() or None
        uraian_pekerjaan = (request.form.get('uraian_pekerjaan') or '').strip()
        hasil_temuan = (request.form.get('hasil_temuan') or '').strip() or None
        kesimpulan = (request.form.get('kesimpulan') or '').strip() or None
        catatan_tambahan = (request.form.get('catatan_tambahan') or '').strip() or None
        status = (request.form.get('status') or 'Final').strip()
        nomor_ba = (request.form.get('nomor_ba') or '').strip()

        if not (judul and kota and lokasi_lapangan and pihak_pertama_nama and pihak_kedua_nama and uraian_pekerjaan):
            flash('Field wajib (judul, kota, lokasi, pihak pertama/kedua, dan uraian) harus diisi!', 'danger')
            return redirect(url_for('berita_acara'))

        if not nomor_ba:
            next_num = (BeritaAcara.query.count() or 0) + 1
            now_dt = datetime.now()
            nomor_ba = f'BA/{next_num:04d}/{now_dt.month:02d}/{now_dt.year}'

        ba = BeritaAcara(
            user_id=current_user.id,
            nomor_ba=nomor_ba,
            judul=judul,
            jenis_ba=jenis_ba,
            tanggal=tanggal,
            waktu_mulai=waktu_mulai,
            waktu_selesai=waktu_selesai,
            kota=kota,
            lokasi_lapangan=lokasi_lapangan,
            pihak_pertama_nama=pihak_pertama_nama,
            pihak_pertama_jabatan=pihak_pertama_jabatan,
            pihak_pertama_instansi=pihak_pertama_instansi,
            pihak_kedua_nama=pihak_kedua_nama,
            pihak_kedua_jabatan=pihak_kedua_jabatan,
            pihak_kedua_instansi=pihak_kedua_instansi,
            uraian_pekerjaan=uraian_pekerjaan,
            hasil_temuan=hasil_temuan,
            kesimpulan=kesimpulan,
            catatan_tambahan=catatan_tambahan,
            status=status,
        )

        names = request.form.getlist('nama_item[]')
        specs = request.form.getlist('spesifikasi[]')
        qtys = request.form.getlist('jumlah[]')
        units = request.form.getlist('satuan[]')
        conds = request.form.getlist('kondisi[]')
        notes = request.form.getlist('keterangan_item[]')
        for idx in range(len(names)):
            nama_i = (names[idx] or '').strip()
            if not nama_i:
                continue
            try:
                jml_i = int(qtys[idx]) if idx < len(qtys) and qtys[idx] else 1
            except ValueError:
                jml_i = 1
            ba.items.append(
                BeritaAcaraItem(
                    nama_item=nama_i,
                    spesifikasi=(specs[idx] or '').strip() if idx < len(specs) else None,
                    jumlah=max(jml_i, 1),
                    satuan=(units[idx] or 'Unit').strip() if idx < len(units) else 'Unit',
                    kondisi=(conds[idx] or 'Baik').strip() if idx < len(conds) else 'Baik',
                    keterangan=(notes[idx] or '').strip() if idx < len(notes) else None,
                )
            )

        db.session.add(ba)
        db.session.commit()
        catat_log('Berita Acara', 'Buat Berita Acara', f'Membuat {ba.nomor_ba} - {ba.judul}')
        flash(f'Berita Acara {ba.nomor_ba} berhasil disimpan!', 'success')
        return redirect(url_for('berita_acara'))

    tgl_dari, tgl_sampai = get_date_range_args()
    q_ba = BeritaAcara.query if current_user.role == 'superadmin' else BeritaAcara.query.filter_by(user_id=current_user.id)
    records = apply_date_filter_str(q_ba, BeritaAcara.tanggal, tgl_dari, tgl_sampai).order_by(BeritaAcara.id.desc()).all()
    payload_map = {
        ba.id: {
            'nomor_ba': ba.nomor_ba,
            'jenis_ba': ba.jenis_ba,
            'status': ba.status,
            'judul': ba.judul,
            'tanggal': ba.tanggal,
            'waktu_mulai': ba.waktu_mulai or '',
            'waktu_selesai': ba.waktu_selesai or '',
            'kota': ba.kota,
            'lokasi_lapangan': ba.lokasi_lapangan,
            'pihak_pertama_nama': ba.pihak_pertama_nama,
            'pihak_pertama_jabatan': ba.pihak_pertama_jabatan or '',
            'pihak_pertama_instansi': ba.pihak_pertama_instansi or '',
            'pihak_kedua_nama': ba.pihak_kedua_nama,
            'pihak_kedua_jabatan': ba.pihak_kedua_jabatan or '',
            'pihak_kedua_instansi': ba.pihak_kedua_instansi or '',
            'uraian_pekerjaan': ba.uraian_pekerjaan,
            'hasil_temuan': ba.hasil_temuan or '',
            'kesimpulan': ba.kesimpulan or '',
            'catatan_tambahan': ba.catatan_tambahan or '',
            'items': [
                {
                    'nama_item': it.nama_item,
                    'spesifikasi': it.spesifikasi or '',
                    'jumlah': it.jumlah,
                    'satuan': it.satuan or 'Unit',
                    'kondisi': it.kondisi or 'Baik',
                    'keterangan': it.keterangan or '',
                }
                for it in ba.items
            ],
        }
        for ba in records
    }
    return render_template(
        'berita_acara.html',
        records=records,
        payload_map=payload_map,
        today=datetime.now().strftime('%Y-%m-%d'),
        tgl_dari=tgl_dari,
        tgl_sampai=tgl_sampai,
    )


@app.route('/berita-acara/edit/<int:id>', methods=['POST'])
@login_required
def edit_berita_acara(id):
    ba = BeritaAcara.query.get_or_404(id)
    if current_user.role != 'superadmin' and ba.user_id != current_user.id:
        flash('Akses ditolak!', 'danger')
        return redirect(url_for('berita_acara'))

    ba.nomor_ba = (request.form.get('nomor_ba') or ba.nomor_ba).strip()
    ba.judul = (request.form.get('judul') or ba.judul).strip()
    ba.jenis_ba = (request.form.get('jenis_ba') or ba.jenis_ba).strip()
    ba.tanggal = (request.form.get('tanggal') or ba.tanggal).strip()
    ba.waktu_mulai = (request.form.get('waktu_mulai') or '').strip() or None
    ba.waktu_selesai = (request.form.get('waktu_selesai') or '').strip() or None
    ba.kota = (request.form.get('kota') or ba.kota).strip()
    ba.lokasi_lapangan = (request.form.get('lokasi_lapangan') or ba.lokasi_lapangan).strip()
    ba.pihak_pertama_nama = (request.form.get('pihak_pertama_nama') or ba.pihak_pertama_nama).strip()
    ba.pihak_pertama_jabatan = (request.form.get('pihak_pertama_jabatan') or '').strip() or None
    ba.pihak_pertama_instansi = (request.form.get('pihak_pertama_instansi') or '').strip() or None
    ba.pihak_kedua_nama = (request.form.get('pihak_kedua_nama') or ba.pihak_kedua_nama).strip()
    ba.pihak_kedua_jabatan = (request.form.get('pihak_kedua_jabatan') or '').strip() or None
    ba.pihak_kedua_instansi = (request.form.get('pihak_kedua_instansi') or '').strip() or None
    ba.uraian_pekerjaan = (request.form.get('uraian_pekerjaan') or ba.uraian_pekerjaan).strip()
    ba.hasil_temuan = (request.form.get('hasil_temuan') or '').strip() or None
    ba.kesimpulan = (request.form.get('kesimpulan') or '').strip() or None
    ba.catatan_tambahan = (request.form.get('catatan_tambahan') or '').strip() or None
    ba.status = (request.form.get('status') or ba.status).strip()
    ba.diubah_pada = datetime.now()
    ba.diubah_oleh = current_user.nama_lengkap

    ba.items.clear()
    names = request.form.getlist('nama_item[]')
    specs = request.form.getlist('spesifikasi[]')
    qtys = request.form.getlist('jumlah[]')
    units = request.form.getlist('satuan[]')
    conds = request.form.getlist('kondisi[]')
    notes = request.form.getlist('keterangan_item[]')
    for idx in range(len(names)):
        nama_i = (names[idx] or '').strip()
        if not nama_i:
            continue
        try:
            jml_i = int(qtys[idx]) if idx < len(qtys) and qtys[idx] else 1
        except ValueError:
            jml_i = 1
        ba.items.append(
            BeritaAcaraItem(
                nama_item=nama_i,
                spesifikasi=(specs[idx] or '').strip() if idx < len(specs) else None,
                jumlah=max(jml_i, 1),
                satuan=(units[idx] or 'Unit').strip() if idx < len(units) else 'Unit',
                kondisi=(conds[idx] or 'Baik').strip() if idx < len(conds) else 'Baik',
                keterangan=(notes[idx] or '').strip() if idx < len(notes) else None,
            )
        )

    db.session.commit()
    catat_log('Berita Acara', 'Edit Berita Acara', f'Memperbarui {ba.nomor_ba} - {ba.judul}')
    flash(f'Berita Acara {ba.nomor_ba} berhasil diperbarui!', 'success')
    return redirect(url_for('berita_acara'))


@app.route('/berita-acara/cetak/<int:id>')
@login_required
def cetak_berita_acara(id):
    ba = BeritaAcara.query.get_or_404(id)
    if current_user.role != 'superadmin' and ba.user_id != current_user.id:
        flash('Akses ditolak!', 'danger')
        return redirect(url_for('berita_acara'))
    catat_log('Berita Acara', 'Cetak A4', f'Membuka cetak A4 {ba.nomor_ba} - {ba.judul}')
    return render_template('cetak_berita_acara.html', data=ba)


@app.route('/berita-acara/hapus/<int:id>')
@login_required
def hapus_berita_acara(id):
    ba = BeritaAcara.query.get_or_404(id)
    if current_user.role != 'superadmin' and ba.user_id != current_user.id:
        flash('Akses ditolak!', 'danger')
        return redirect(url_for('berita_acara'))
    nomor = ba.nomor_ba
    db.session.delete(ba)
    db.session.commit()
    catat_log('Berita Acara', 'Hapus Berita Acara', f'Menghapus {nomor}')
    flash(f'Berita Acara {nomor} berhasil dihapus!', 'success')
    return redirect(url_for('berita_acara'))


@app.route('/tiket', methods=['GET', 'POST'])
@login_required
def tiket_pekerjaan():
    if request.method == 'POST':
        if current_user.role != 'superadmin':
            flash('Akses ditolak! Hanya admin yang dapat menambahkan tiket baru.', 'danger')
            return redirect(url_for('tiket_pekerjaan'))
        judul = (request.form.get('judul') or '').strip()
        if not judul:
            flash('Judul tiket wajib diisi!', 'danger')
            return redirect(url_for('tiket_pekerjaan'))

        next_id = (db.session.query(db.func.max(TiketPekerjaan.id)).scalar() or 0) + 1
        kode_tiket = f'TKT-{next_id:04d}'
        assigned_raw = (request.form.get('assigned_to_id') or '').strip()
        pic_semua = (assigned_raw == 'ALL')
        assigned_to_id = int(assigned_raw) if (not pic_semua and assigned_raw.isdigit()) else None
        try:
            progress = max(0, min(100, int(request.form.get('progress') or 0)))
        except ValueError:
            progress = 0

        status = (request.form.get('status') or 'Open').strip()
        if status == 'Selesai':
            progress = 100

        tkt = TiketPekerjaan(
            kode_tiket=kode_tiket,
            judul=judul,
            deskripsi=(request.form.get('deskripsi') or '').strip() or None,
            kategori=(request.form.get('kategori') or 'Operasional').strip(),
            prioritas=(request.form.get('prioritas') or 'Sedang').strip(),
            status=status,
            progress=progress,
            lokasi=(request.form.get('lokasi') or '').strip() or None,
            deadline=(request.form.get('deadline') or '').strip() or None,
            catatan_progress=(request.form.get('catatan_progress') or '').strip() or None,
            pic_semua=pic_semua,
            tampil_di_monitor=request.form.get('tampil_di_monitor') == '1',
            assigned_to_id=assigned_to_id,
            created_by_id=current_user.id,
            dibuat_pada=datetime.now(),
            diubah_pada=datetime.now(),
        )
        db.session.add(tkt)
        db.session.commit()
        catat_log('Tiket Pekerjaan', 'Buat Tiket', f'Membuat tiket {tkt.kode_tiket} - {tkt.judul} ({tkt.prioritas})')
        flash(f'Tiket {tkt.kode_tiket} berhasil ditambahkan!', 'success')
        return redirect(url_for('tiket_pekerjaan'))

    tgl_dari, tgl_sampai = get_date_range_args()
    filter_status = (request.args.get('status') or '').strip()
    if current_user.role != 'superadmin':
        try:
            current_user.last_seen_tiket = datetime.now()
            db.session.commit()
        except Exception:
            db.session.rollback()
    q_tkt = TiketPekerjaan.query if current_user.role == 'superadmin' else TiketPekerjaan.query.filter(
        (TiketPekerjaan.assigned_to_id == current_user.id)
        | (TiketPekerjaan.created_by_id == current_user.id)
        | (TiketPekerjaan.pic_semua.is_(True))
    )
    q_tkt = apply_date_filter_dt(q_tkt, TiketPekerjaan.dibuat_pada, tgl_dari, tgl_sampai)
    if filter_status:
        q_tkt = q_tkt.filter(TiketPekerjaan.status == filter_status)
    records = q_tkt.order_by(TiketPekerjaan.id.desc()).all()

    daftar_user = User.query.order_by(User.nama_lengkap.asc()).all()
    payload_map = {
        t.id: {
            'kode_tiket': t.kode_tiket,
            'judul': t.judul,
            'deskripsi': t.deskripsi or '',
            'kategori': t.kategori or 'Operasional',
            'prioritas': t.prioritas or 'Sedang',
            'status': t.status or 'Open',
            'progress': t.progress or 0,
            'lokasi': t.lokasi or '',
            'deadline': t.deadline or '',
            'catatan_progress': t.catatan_progress or '',
            'assigned_to_id': 'ALL' if t.pic_semua else (str(t.assigned_to_id) if t.assigned_to_id else ''),
            'tampil_di_monitor': t.tampil_di_monitor,
        }
        for t in records
    }
    stats = {
        'total': len(records),
        'open': sum(1 for r in records if r.status == 'Open'),
        'in_progress': sum(1 for r in records if r.status == 'In Progress'),
        'pending': sum(1 for r in records if r.status in ('Pending', 'Review')),
        'selesai': sum(1 for r in records if r.status == 'Selesai'),
    }
    return render_template(
        'tiket.html',
        records=records,
        daftar_user=daftar_user,
        payload_map=payload_map,
        stats=stats,
        tiket_alerts=hitung_tiket_deadline_alerts(days=3),
        tgl_dari=tgl_dari,
        tgl_sampai=tgl_sampai,
        filter_status=filter_status,
    )


@app.route('/tiket/edit/<int:id>', methods=['POST'])
@login_required
def edit_tiket_pekerjaan(id):
    tkt = TiketPekerjaan.query.get_or_404(id)
    if current_user.role != 'superadmin' and not tkt.pic_semua and tkt.assigned_to_id != current_user.id and tkt.created_by_id != current_user.id:
        flash('Akses ditolak!', 'danger')
        return redirect(url_for('tiket_pekerjaan'))

    tkt.judul = (request.form.get('judul') or tkt.judul).strip()
    tkt.deskripsi = (request.form.get('deskripsi') or '').strip() or None
    tkt.kategori = (request.form.get('kategori') or tkt.kategori).strip()
    tkt.prioritas = (request.form.get('prioritas') or tkt.prioritas).strip()
    tkt.status = (request.form.get('status') or tkt.status).strip()
    try:
        tkt.progress = max(0, min(100, int(request.form.get('progress') or 0)))
    except ValueError:
        pass
    if tkt.status == 'Selesai':
        tkt.progress = 100
    tkt.lokasi = (request.form.get('lokasi') or '').strip() or None
    tkt.deadline = (request.form.get('deadline') or '').strip() or None
    tkt.catatan_progress = (request.form.get('catatan_progress') or '').strip() or None
    if current_user.role == 'superadmin':
        tkt.tampil_di_monitor = request.form.get('tampil_di_monitor') == '1'
    assigned_raw = (request.form.get('assigned_to_id') or '').strip()
    tkt.pic_semua = (assigned_raw == 'ALL')
    tkt.assigned_to_id = int(assigned_raw) if (not tkt.pic_semua and assigned_raw.isdigit()) else None
    tkt.diubah_pada = datetime.now()

    db.session.commit()
    catat_log('Tiket Pekerjaan', 'Update Tiket', f'Memperbarui {tkt.kode_tiket} -> {tkt.status} ({tkt.progress}%)')
    flash(f'Tiket {tkt.kode_tiket} berhasil diperbarui!', 'success')
    return redirect(url_for('tiket_pekerjaan'))


@app.route('/tiket/selesai/<int:id>', methods=['POST'])
@login_required
def selesai_tiket_pekerjaan(id):
    tkt = TiketPekerjaan.query.get_or_404(id)
    if current_user.role != 'superadmin' and not tkt.pic_semua and tkt.assigned_to_id != current_user.id and tkt.created_by_id != current_user.id:
        flash('Akses ditolak!', 'danger')
        return redirect(url_for('tiket_pekerjaan'))

    tkt.status = 'Selesai'
    tkt.progress = 100
    tkt.diubah_pada = datetime.now()
    db.session.commit()
    catat_log('Tiket Pekerjaan', 'Selesaikan Tiket', f'Menandai tiket {tkt.kode_tiket} selesai (100%)')
    flash(f'Tiket {tkt.kode_tiket} ditandai Selesai (100%)!', 'success')
    return redirect(url_for('tiket_pekerjaan'))


@app.route('/tiket/hapus/<int:id>')
@login_required
@admin_required
def hapus_tiket_pekerjaan(id):
    tkt = TiketPekerjaan.query.get_or_404(id)
    kode = tkt.kode_tiket
    db.session.delete(tkt)
    db.session.commit()
    catat_log('Tiket Pekerjaan', 'Hapus Tiket', f'Menghapus tiket {kode}')
    flash(f'Tiket {kode} berhasil dihapus!', 'success')
    return redirect(url_for('tiket_pekerjaan'))


@app.route('/tiket/monitor')
@login_required
def monitor_tiket():
    if current_user.role != 'superadmin' and not monitor_employee_access_enabled():
        flash('Akses Monitor Kantor untuk karyawan sedang dinonaktifkan.', 'danger')
        return redirect(url_for('dashboard'))

    records = TiketPekerjaan.query.filter_by(tampil_di_monitor=True).order_by(TiketPekerjaan.id.desc()).all()
    stats = {
        'total': len(records),
        'open': sum(1 for r in records if r.status == 'Open'),
        'in_progress': sum(1 for r in records if r.status == 'In Progress'),
        'pending': sum(1 for r in records if r.status in ('Pending', 'Review')),
        'selesai': sum(1 for r in records if r.status == 'Selesai'),
    }
    return render_template(
        'monitor_tiket.html',
        records=records,
        stats=stats,
        tiket_alerts=hitung_tiket_deadline_alerts(days=3, monitor_only=True),
    )


@app.route('/tiket/monitor/akses-karyawan', methods=['POST'])
@login_required
@admin_required
def atur_akses_monitor_karyawan():
    enabled = request.form.get('akses_karyawan') == '1'
    setting = AppSetting.query.filter_by(key=MONITOR_EMPLOYEE_ACCESS_KEY).first()
    if setting is None:
        setting = AppSetting(key=MONITOR_EMPLOYEE_ACCESS_KEY, value='1' if enabled else '0')
        db.session.add(setting)
    else:
        setting.value = '1' if enabled else '0'
    db.session.commit()
    status_teks = 'diaktifkan' if enabled else 'dinonaktifkan'
    flash(f'Akses Monitor Kantor untuk karyawan berhasil {status_teks}.', 'success')
    return redirect(url_for('tiket_pekerjaan'))


@app.route('/admin/backup-database')
@login_required
@admin_required
def backup_database():
    base_dir = os.path.abspath(os.path.dirname(__file__))
    db_path = _resolve_sqlite_db_path(base_dir)
    uploads_dir = os.path.join(base_dir, 'static', 'uploads')

    if not db_path:
        flash('File database SQLite tidak ditemukan!', 'danger')
        return redirect(url_for('dashboard'))

    timestamp = datetime.now().strftime('%Y-%m-%d_%H-%M-%S')
    memory_file = io.BytesIO()

    with tempfile.NamedTemporaryFile(suffix='.db', delete=False) as tmp_db:
        tmp_db_path = tmp_db.name

    try:
        _snapshot_sqlite(db_path, tmp_db_path)
        db_arcname = os.path.relpath(db_path, base_dir).replace('\\', '/')

        with zipfile.ZipFile(memory_file, 'w', zipfile.ZIP_DEFLATED) as zf:
            zf.write(tmp_db_path, arcname=db_arcname)

            if os.path.isdir(uploads_dir):
                for root, _, files in os.walk(uploads_dir):
                    for filename in files:
                        file_path = os.path.join(root, filename)
                        arcname = os.path.relpath(file_path, base_dir).replace('\\', '/')
                        zf.write(file_path, arcname=arcname)
    finally:
        if os.path.exists(tmp_db_path):
            try:
                os.remove(tmp_db_path)
            except OSError:
                pass

    memory_file.seek(0)
    catat_log('Admin', 'Backup Database', f'Mengunduh backup database & uploads ({db_arcname})')
    download_name = f'backup_office_v3_{timestamp}.zip'

    return send_file(
        memory_file,
        mimetype='application/zip',
        as_attachment=True,
        download_name=download_name,
    )


@app.route('/hasil-kerja', methods=['GET', 'POST'])
@login_required
def hasil_kerja():
    if request.method == 'POST':
        nama_perusahaan = (request.form.get('nama_perusahaan') or '').strip()
        judul = (request.form.get('judul') or '').strip()
        keterangan = (request.form.get('keterangan') or '').strip() or None
        files = [f for f in request.files.getlist('file_hasil') if f and f.filename]

        if not nama_perusahaan or not judul:
            flash('Nama perusahaan dan judul wajib diisi!', 'danger')
            return redirect(url_for('hasil_kerja'))
        if not files:
            flash('Minimal 1 file wajib dipilih!', 'danger')
            return redirect(url_for('hasil_kerja'))

        uploaded_names = []
        for file in files:
            nama_asli = file.filename
            safe_name = secure_filename(nama_asli) or 'file'
            nama_simpan = datetime.now().strftime('%Y%m%d%H%M%S%f_') + safe_name
            filepath = os.path.join(app.config['HASIL_KERJA_FOLDER'], nama_simpan)
            file.save(filepath)
            ukuran = os.path.getsize(filepath) if os.path.exists(filepath) else 0

            hk = HasilKerja(
                user_id=current_user.id,
                nama_perusahaan=nama_perusahaan,
                judul=judul,
                keterangan=keterangan,
                nama_file_asli=nama_asli,
                nama_file_simpan=nama_simpan,
                ukuran_bytes=ukuran,
                waktu_upload=datetime.now(),
            )
            db.session.add(hk)
            uploaded_names.append(nama_asli)

        db.session.commit()
        catat_log('Upload File', 'Upload File', f'Upload {len(uploaded_names)} file untuk {nama_perusahaan} ({judul})')
        flash(f'{len(uploaded_names)} file berhasil diupload!', 'success')
        return redirect(url_for('hasil_kerja'))

    tgl_dari, tgl_sampai = get_date_range_args()
    filter_perusahaan = (request.args.get('perusahaan') or '').strip()
    filter_nama_file = (request.args.get('nama_file') or '').strip()
    filter_user_id = (request.args.get('user_id') or '').strip()

    is_admin = current_user.role == 'superadmin'
    q_hk = HasilKerja.query if is_admin else HasilKerja.query.filter_by(user_id=current_user.id)
    q_hk = apply_date_filter_dt(q_hk, HasilKerja.waktu_upload, tgl_dari, tgl_sampai)
    if filter_perusahaan:
        q_hk = q_hk.filter(HasilKerja.nama_perusahaan.ilike(f'%{filter_perusahaan}%'))
    if filter_nama_file:
        q_hk = q_hk.filter(or_(
            HasilKerja.nama_file_asli.ilike(f'%{filter_nama_file}%'),
            HasilKerja.judul.ilike(f'%{filter_nama_file}%'),
        ))
    if is_admin and filter_user_id.isdigit():
        q_hk = q_hk.filter(HasilKerja.user_id == int(filter_user_id))

    records = q_hk.order_by(HasilKerja.waktu_upload.desc(), HasilKerja.id.desc()).all()

    grouped = []
    if is_admin:
        bucket = {}
        for r in records:
            uid = r.user_id
            if uid not in bucket:
                bucket[uid] = {
                    'user_id': uid,
                    'nama_lengkap': r.user.nama_lengkap if r.user else 'User Dihapus',
                    'username': r.user.username if r.user else '-',
                    'files': [],
                }
            bucket[uid]['files'].append(r)
        grouped = sorted(bucket.values(), key=lambda x: x['nama_lengkap'].lower())

    daftar_user = User.query.order_by(User.nama_lengkap.asc()).all() if is_admin else []
    daftar_perusahaan = [
        row[0]
        for row in db.session.query(HasilKerja.nama_perusahaan).distinct().order_by(HasilKerja.nama_perusahaan.asc()).all()
    ]
    return render_template(
        'hasil_kerja.html',
        records=records,
        grouped=grouped,
        daftar_user=daftar_user,
        daftar_perusahaan=daftar_perusahaan,
        filter_perusahaan=filter_perusahaan,
        filter_nama_file=filter_nama_file,
        filter_user_id=filter_user_id,
        tgl_dari=tgl_dari,
        tgl_sampai=tgl_sampai,
    )


@app.route('/hasil-kerja/download/<int:id>')
@login_required
def download_hasil_kerja(id):
    hk = db.session.get(HasilKerja, id)
    if not hk:
        flash('File tidak ditemukan!', 'danger')
        return redirect(url_for('hasil_kerja'))
    if current_user.role != 'superadmin' and hk.user_id != current_user.id:
        flash('Akses ditolak!', 'danger')
        return redirect(url_for('hasil_kerja'))
    filepath = os.path.join(app.config['HASIL_KERJA_FOLDER'], hk.nama_file_simpan)
    if not os.path.exists(filepath):
        flash('File fisik tidak ditemukan di server!', 'danger')
        return redirect(url_for('hasil_kerja'))
    return send_file(filepath, as_attachment=True, download_name=hk.nama_file_asli)


@app.route('/hasil-kerja/hapus/<int:id>')
@login_required
def hapus_hasil_kerja(id):
    hk = db.session.get(HasilKerja, id)
    if not hk:
        flash('File tidak ditemukan!', 'danger')
        return redirect(url_for('hasil_kerja'))
    if current_user.role != 'superadmin' and hk.user_id != current_user.id:
        flash('Akses ditolak!', 'danger')
        return redirect(url_for('hasil_kerja'))
    filepath = os.path.join(app.config['HASIL_KERJA_FOLDER'], hk.nama_file_simpan)
    if os.path.exists(filepath):
        try:
            os.remove(filepath)
        except OSError:
            pass
    nama_asli = hk.nama_file_asli
    db.session.delete(hk)
    db.session.commit()
    catat_log('Hasil Kerja', 'Hapus File', f'Menghapus file "{nama_asli}" ({hk.nama_perusahaan})')
    flash(f'File "{nama_asli}" berhasil dihapus!', 'success')
    return redirect(url_for('hasil_kerja'))


@app.route('/log-aktivitas')
@login_required
@admin_required
def log_aktivitas():
    filter_user_id = (request.args.get('user_id') or '').strip()
    filter_modul = (request.args.get('modul') or '').strip()
    tgl_dari, tgl_sampai = get_date_range_args()
    q = (request.args.get('q') or '').strip()

    query = ActivityLog.query
    if filter_user_id.isdigit():
        query = query.filter(ActivityLog.user_id == int(filter_user_id))
    if filter_modul:
        query = query.filter(ActivityLog.modul == filter_modul)
    query = apply_date_filter_dt(query, ActivityLog.waktu, tgl_dari, tgl_sampai)
    if q:
        like_q = f'%{q}%'
        query = query.filter(
            (ActivityLog.nama_lengkap.ilike(like_q))
            | (ActivityLog.username.ilike(like_q))
            | (ActivityLog.aksi.ilike(like_q))
            | (ActivityLog.deskripsi.ilike(like_q))
        )

    logs = query.order_by(ActivityLog.waktu.desc(), ActivityLog.id.desc()).limit(500).all()
    daftar_user = User.query.order_by(User.nama_lengkap.asc()).all()
    daftar_modul = [
        row[0]
        for row in db.session.query(ActivityLog.modul).distinct().order_by(ActivityLog.modul.asc()).all()
    ]
    return render_template(
        'log_aktivitas.html',
        logs=logs,
        daftar_user=daftar_user,
        daftar_modul=daftar_modul,
        filter_user_id=filter_user_id,
        filter_modul=filter_modul,
        tgl_dari=tgl_dari,
        tgl_sampai=tgl_sampai,
        q=q,
    )


@app.route('/export/<modul>')
@login_required
def export_excel(modul):
    is_admin = current_user.role == 'superadmin'
    tgl_dari, tgl_sampai = get_date_range_args()
    output = io.BytesIO()

    if modul == 'inventory':
        rows = apply_date_filter_dt(Inventory.query, Inventory.tanggal_input, tgl_dari, tgl_sampai).order_by(Inventory.id.desc()).all()
        data = [
            {
                'Kode': i.kode_barang,
                'Nama Barang': i.nama_barang,
                'Kategori': i.kategori,
                'Jumlah': i.jumlah,
                'Kondisi': i.kondisi,
                'Lokasi Barang': i.lokasi or '-',
                'Tgl Input': i.tanggal_input.strftime('%Y-%m-%d'),
            }
            for i in rows
        ]
        df = pd.DataFrame(data)
        with pd.ExcelWriter(output, engine='openpyxl') as writer:
            df.to_excel(writer, index=False, sheet_name='Inventory')

    elif modul == 'gudang':
        base_q = TransaksiGudang.query if is_admin else TransaksiGudang.query.filter_by(user_id=current_user.id)
        query = apply_date_filter_dt(base_q, TransaksiGudang.tanggal, tgl_dari, tgl_sampai).order_by(TransaksiGudang.id.desc()).all()
        data = [
            {
                'Tanggal': i.tanggal.strftime('%Y-%m-%d %H:%M'),
                'Petugas': i.user.nama_lengkap,
                'Jenis': i.jenis,
                'Nama Barang': i.nama_barang,
                'Jumlah': i.jumlah,
                'Keterangan': i.keterangan,
            }
            for i in query
        ]
        stok_map = hitung_stok_gudang()
        ringkasan_stok = [
            {
                'Nama Barang': v['nama_barang'],
                'Total Masuk': v['masuk'],
                'Total Keluar': v['keluar'],
                'Stok Tersedia': v['stok'],
            }
            for v in sorted(stok_map.values(), key=lambda x: x['nama_barang'].lower())
        ]
        df = pd.DataFrame(data)
        df_stok = pd.DataFrame(ringkasan_stok)
        with pd.ExcelWriter(output, engine='openpyxl') as writer:
            df.to_excel(writer, index=False, sheet_name='Transaksi_Gudang')
            df_stok.to_excel(writer, index=False, sheet_name='Stok_Tersedia')

    elif modul == 'agenda':
        base_q = Agenda.query if is_admin else Agenda.query.filter_by(user_id=current_user.id)
        query = apply_date_filter_str(base_q, Agenda.tanggal, tgl_dari, tgl_sampai).order_by(Agenda.id.desc()).all()
        data = [
            {
                'Tanggal': i.tanggal,
                'Karyawan': i.user.nama_lengkap,
                'Kegiatan': i.kegiatan,
                'Deskripsi': i.deskripsi,
                'Lokasi': i.lokasi or 'Di Kantor',
                'Status': i.status,
            }
            for i in query
        ]
        df = pd.DataFrame(data)
        with pd.ExcelWriter(output, engine='openpyxl') as writer:
            df.to_excel(writer, index=False, sheet_name='Agenda')

    elif modul == 'absensi':
        bulan = (request.args.get('bulan') or '').strip()
        filter_user_id = (request.args.get('user_id') or '').strip()
        filter_status = (request.args.get('status') or '').strip()
        target_hari_raw = (request.args.get('target_hari') or '').strip()
        try:
            target_hari = int(target_hari_raw) if target_hari_raw else None
        except ValueError:
            target_hari = None

        base_q = Absensi.query if is_admin else Absensi.query.filter_by(user_id=current_user.id)
        q = filter_absensi_query(base_q, bulan=bulan, user_id=filter_user_id)
        q = apply_date_filter_str(q, Absensi.tanggal, tgl_dari, tgl_sampai)
        if filter_status:
            q = q.filter(Absensi.status.like(f'%{filter_status}%'))
        records = q.order_by(Absensi.id.desc()).all()
        report_karyawan = hitung_report_absensi(records, periode_hari=target_hari)
        persen_map = {row['user_id']: row['persentase'] for row in report_karyawan}

        data = [
            {
                'Tanggal': i.tanggal,
                'Karyawan': i.user.nama_lengkap,
                'Jam Masuk': i.jam_masuk or '-',
                'Jam Pulang': i.jam_pulang or '-',
                'Status': normalisasi_status_absensi(i.status),
                'Keterangan Izin': i.keterangan_izin or '-',
                'Persentase Kehadiran (%)': persen_map.get(i.user_id, 0.0),
                'Lat Masuk': i.lat_masuk if i.lat_masuk is not None else '-',
                'Lng Masuk': i.lng_masuk if i.lng_masuk is not None else '-',
                'Alamat Masuk': i.alamat_masuk or '-',
                'Lat Pulang': i.lat_pulang if i.lat_pulang is not None else '-',
                'Lng Pulang': i.lng_pulang if i.lng_pulang is not None else '-',
                'Alamat Pulang': i.alamat_pulang or '-',
            }
            for i in records
        ]
        report_data = [
            {
                'Karyawan': r['nama_lengkap'],
                'Username': r['username'],
                'Role': r['role'],
                'Hadir': r['hari_hadir'],
                'Izin Sakit': r['izin_sakit'],
                'Izin Cuti': r['izin_cuti'],
                'Pembagi Hari': r['pembagi_hari'],
                'Lengkap Pulang': r['lengkap_pulang'],
                'Belum Pulang': r['belum_pulang'],
                'Tanpa GPS': r['tanpa_gps'],
                'Persentase Kehadiran (%)': r['persentase'],
            }
            for r in report_karyawan
        ]
        df = pd.DataFrame(data)
        df_report = pd.DataFrame(report_data)
        with pd.ExcelWriter(output, engine='openpyxl') as writer:
            df.to_excel(writer, index=False, sheet_name='Absensi')
            df_report.to_excel(writer, index=False, sheet_name='Report_Karyawan')

    elif modul == 'service':
        base_q = ServiceBarang.query if is_admin else ServiceBarang.query.filter_by(user_id=current_user.id)
        query = apply_date_filter_dt(base_q, ServiceBarang.tanggal_masuk, tgl_dari, tgl_sampai).order_by(ServiceBarang.id.desc()).all()
        data = []
        for i in query:
            dur = hitung_durasi_service(i)
            data.append({
                'Nama Barang': i.nama_barang,
                'Keluhan': i.keluhan,
                'Vendor/Pengirim': i.nama_pengirim_atau_vendor,
                'Status': i.status,
                'Note / Status Selesai': i.catatan_selesai or '-',
                'Tgl Masuk': i.tanggal_masuk.strftime('%Y-%m-%d %H:%M') if i.tanggal_masuk else '-',
                'Tgl Keluar': i.tanggal_keluar.strftime('%Y-%m-%d %H:%M') if i.tanggal_keluar else '-',
                'Durasi di Kantor': dur['teks'],
            })
        df = pd.DataFrame(data)
        with pd.ExcelWriter(output, engine='openpyxl') as writer:
            df.to_excel(writer, index=False, sheet_name='Service')

    elif modul == 'tanda_terima':
        base_q = TandaTerima.query if is_admin else TandaTerima.query.filter_by(user_id=current_user.id)
        rows = apply_date_filter_str(base_q, TandaTerima.tanggal_barang, tgl_dari, tgl_sampai).order_by(TandaTerima.id.desc()).all()
        data = []
        for r in rows:
            daftar = ambil_items_tanda_terima(r)
            ringkas = ', '.join([f"{x['nama_barang']} ({x['jumlah_barang']})" for x in daftar])
            data.append({
                'Tanggal': r.tanggal_barang,
                'Judul': r.judul_tanda_terima,
                'Kota': r.kota,
                'Pembuat': r.user.nama_lengkap,
                'Daftar Barang': ringkas,
                'Total Jumlah': sum(x['jumlah_barang'] for x in daftar),
            })
        df = pd.DataFrame(data)
        with pd.ExcelWriter(output, engine='openpyxl') as writer:
            df.to_excel(writer, index=False, sheet_name='Tanda_Terima')

    elif modul == 'request_barang':
        base_q = RequestBarang.query if is_admin else RequestBarang.query.filter_by(user_id=current_user.id)
        rows = apply_date_filter_dt(base_q, RequestBarang.tanggal_request, tgl_dari, tgl_sampai).order_by(RequestBarang.id.desc()).all()
        data = []
        for r in rows:
            daftar = ambil_items_request_barang(r)
            ringkas = ', '.join([f"{x['nama_barang']} ({x['jumlah']})" for x in daftar])
            data.append({
                'No Request': f'REQ-{r.id:04d}',
                'Tanggal Request': r.tanggal_request.strftime('%Y-%m-%d %H:%M') if r.tanggal_request else '-',
                'Pemohon': r.user.nama_lengkap,
                'Status': r.status,
                'Daftar Barang': ringkas,
                'Total Jumlah': sum(x['jumlah'] for x in daftar),
                'Catatan Admin': r.catatan_admin or '-',
                'Tanggal Keputusan': r.tanggal_keputusan.strftime('%Y-%m-%d %H:%M') if r.tanggal_keputusan else '-',
            })
        df = pd.DataFrame(data)
        with pd.ExcelWriter(output, engine='openpyxl') as writer:
            df.to_excel(writer, index=False, sheet_name='Request_Barang')

    elif modul == 'berita_acara':
        base_q = BeritaAcara.query if is_admin else BeritaAcara.query.filter_by(user_id=current_user.id)
        rows = apply_date_filter_str(base_q, BeritaAcara.tanggal, tgl_dari, tgl_sampai).order_by(BeritaAcara.id.desc()).all()
        data = [
            {
                'Nomor BA': r.nomor_ba,
                'Tanggal': r.tanggal,
                'Jenis': r.jenis_ba,
                'Judul': r.judul,
                'Kota': r.kota,
                'Lokasi Lapangan': r.lokasi_lapangan,
                'Pihak Pertama': r.pihak_pertama_nama,
                'Pihak Kedua': r.pihak_kedua_nama,
                'Status': r.status,
                'Jumlah Item': len(r.items),
                'Pembuat': r.user.nama_lengkap,
            }
            for r in rows
        ]
        df = pd.DataFrame(data)
        with pd.ExcelWriter(output, engine='openpyxl') as writer:
            df.to_excel(writer, index=False, sheet_name='Berita_Acara')

    elif modul == 'tiket':
        base_q = TiketPekerjaan.query if is_admin else TiketPekerjaan.query.filter(
            (TiketPekerjaan.assigned_to_id == current_user.id) | (TiketPekerjaan.created_by_id == current_user.id)
        )
        rows = apply_date_filter_dt(base_q, TiketPekerjaan.dibuat_pada, tgl_dari, tgl_sampai).order_by(TiketPekerjaan.id.desc()).all()
        data = [
            {
                'Kode Tiket': r.kode_tiket,
                'Judul': r.judul,
                'Kategori': r.kategori,
                'Prioritas': r.prioritas,
                'Status': r.status,
                'Progress (%)': r.progress,
                'PIC / Assigned': 'Semua Karyawan' if r.pic_semua else (r.assigned_to.nama_lengkap if r.assigned_to else '-'),
                'Deadline': r.deadline or '-',
                'Lokasi': r.lokasi or '-',
                'Catatan Progress': r.catatan_progress or '-',
                'Dibuat Pada': r.dibuat_pada.strftime('%Y-%m-%d %H:%M') if r.dibuat_pada else '-',
            }
            for r in rows
        ]
        df = pd.DataFrame(data)
        with pd.ExcelWriter(output, engine='openpyxl') as writer:
            df.to_excel(writer, index=False, sheet_name='Tiket_Pekerjaan')

    elif modul == 'hasil_kerja':
        base_q = HasilKerja.query if is_admin else HasilKerja.query.filter_by(user_id=current_user.id)
        base_q = apply_date_filter_dt(base_q, HasilKerja.waktu_upload, tgl_dari, tgl_sampai)
        filter_perusahaan = (request.args.get('perusahaan') or '').strip()
        filter_nama_file = (request.args.get('nama_file') or '').strip()
        filter_user_id = (request.args.get('user_id') or '').strip()
        if filter_perusahaan:
            base_q = base_q.filter(HasilKerja.nama_perusahaan.ilike(f'%{filter_perusahaan}%'))
        if filter_nama_file:
            base_q = base_q.filter(or_(
                HasilKerja.nama_file_asli.ilike(f'%{filter_nama_file}%'),
                HasilKerja.judul.ilike(f'%{filter_nama_file}%'),
            ))
        if is_admin and filter_user_id.isdigit():
            base_q = base_q.filter(HasilKerja.user_id == int(filter_user_id))
        rows = base_q.order_by(HasilKerja.waktu_upload.desc()).all()
        data = [
            {
                'Karyawan': r.user.nama_lengkap if r.user else '-',
                'Nama Perusahaan': r.nama_perusahaan,
                'Judul': r.judul,
                'Nama File': r.nama_file_asli,
                'Ukuran': r.ukuran_teks,
                'Keterangan': r.keterangan or '-',
                'Waktu Upload': r.waktu_upload.strftime('%Y-%m-%d %H:%M:%S') if r.waktu_upload else '-',
            }
            for r in rows
        ]
        df = pd.DataFrame(data)
        with pd.ExcelWriter(output, engine='openpyxl') as writer:
            df.to_excel(writer, index=False, sheet_name='Hasil_Kerja')

    elif modul == 'users' and is_admin:
        data = [{'Username': u.username, 'Nama Lengkap': u.nama_lengkap, 'Role': u.role} for u in User.query.all()]
        df = pd.DataFrame(data)
        with pd.ExcelWriter(output, engine='openpyxl') as writer:
            df.to_excel(writer, index=False, sheet_name='Users')

    elif modul == 'log_aktivitas' and is_admin:
        query = ActivityLog.query
        filter_user_id = (request.args.get('user_id') or '').strip()
        filter_modul = (request.args.get('modul_filter') or '').strip()
        q = (request.args.get('q') or '').strip()
        if filter_user_id.isdigit():
            query = query.filter(ActivityLog.user_id == int(filter_user_id))
        if filter_modul:
            query = query.filter(ActivityLog.modul == filter_modul)
        query = apply_date_filter_dt(query, ActivityLog.waktu, tgl_dari, tgl_sampai)
        if q:
            like_q = f'%{q}%'
            query = query.filter(
                (ActivityLog.nama_lengkap.ilike(like_q))
                | (ActivityLog.username.ilike(like_q))
                | (ActivityLog.aksi.ilike(like_q))
                | (ActivityLog.deskripsi.ilike(like_q))
            )
        rows = query.order_by(ActivityLog.waktu.desc(), ActivityLog.id.desc()).all()
        data = [
            {
                'Waktu': r.waktu.strftime('%Y-%m-%d %H:%M:%S') if r.waktu else '-',
                'Nama Karyawan': r.nama_lengkap,
                'Username': r.username,
                'Modul': r.modul,
                'Aksi': r.aksi,
                'Deskripsi': r.deskripsi or '-',
                'IP Address': r.ip_address or '-',
            }
            for r in rows
        ]
        df = pd.DataFrame(data)
        with pd.ExcelWriter(output, engine='openpyxl') as writer:
            df.to_excel(writer, index=False, sheet_name='Log_Aktivitas')

    else:
        flash('Modul export tidak valid atau akses ditolak.', 'danger')
        return redirect(url_for('dashboard'))

    output.seek(0)
    filename = f"Rekap_{modul}_{current_user.username}_{datetime.now().strftime('%Y%m%d')}.xlsx"
    return send_file(
        output,
        download_name=filename,
        as_attachment=True,
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )


def init_database():
    db.create_all()
    ensure_service_columns()
    ensure_absensi_gps_columns()
    ensure_agenda_columns()
    ensure_berita_acara_columns()
    ensure_tiket_columns()
    ensure_inventory_columns()
    ensure_user_notif_columns()
    if not User.query.filter_by(username='admin').first():
        admin = User(
            username='admin',
            password=generate_password_hash('admin'),
            nama_lengkap='Super Admin',
            role='superadmin',
        )
        karyawan = User(
            username='budi',
            password=generate_password_hash('123'),
            nama_lengkap='Budi Santoso',
            role='karyawan',
        )
        db.session.add_all([admin, karyawan])
        db.session.commit()


with app.app_context():
    init_database()

def _get_all_local_ips():
    import socket
    ips = {'127.0.0.1'}
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(('8.8.8.8', 80))
        ips.add(s.getsockname()[0])
        s.close()
    except Exception:
        pass
    try:
        hostname = socket.gethostname()
        for info in socket.getaddrinfo(hostname, None, socket.AF_INET):
            ip = info[4][0]
            if not ip.startswith('169.254.'):
                ips.add(ip)
    except Exception:
        pass
    return sorted(ips)


def get_ssl_context():
    cert_path = os.environ.get('SSL_CERT', os.path.join(os.path.dirname(os.path.abspath(__file__)), 'cert.pem'))
    key_path = os.environ.get('SSL_KEY', os.path.join(os.path.dirname(os.path.abspath(__file__)), 'key.pem'))
    local_ips = _get_all_local_ips()

    if os.path.exists(cert_path) and os.path.exists(key_path):
        try:
            from cryptography import x509
            with open(cert_path, 'rb') as f:
                existing_cert = x509.load_pem_x509_certificate(f.read())
            san = existing_cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
            existing_ips = {str(ip) for ip in san.get_values_for_type(x509.IPAddress)}
            if all(ip in existing_ips for ip in local_ips):
                return (cert_path, key_path)
        except Exception:
            return (cert_path, key_path)

    try:
        import ipaddress
        from datetime import timedelta, timezone
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.x509.oid import NameOID

        san_list = [x509.DNSName('localhost')]
        for ip in local_ips:
            try:
                san_list.append(x509.IPAddress(ipaddress.IPv4Address(ip)))
            except ValueError:
                pass

        private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        subject = issuer = x509.Name([
            x509.NameAttribute(NameOID.COMMON_NAME, 'PT. SIAP Management'),
        ])
        now = datetime.now(timezone.utc)
        cert = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(issuer)
            .public_key(private_key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(days=1))
            .not_valid_after(now + timedelta(days=365))
            .add_extension(
                x509.SubjectAlternativeName(san_list),
                critical=False,
            )
            .sign(private_key, hashes.SHA256())
        )
        with open(key_path, 'wb') as f:
            f.write(private_key.private_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PrivateFormat.TraditionalOpenSSL,
                encryption_algorithm=serialization.NoEncryption(),
            ))
        with open(cert_path, 'wb') as f:
            f.write(cert.public_bytes(serialization.Encoding.PEM))
        return (cert_path, key_path)
    except Exception:
        return 'adhoc'


if __name__ == '__main__':
    import threading
    from werkzeug.serving import make_server

    http_port = int(os.environ.get('PORT', '5000'))
    https_port = int(os.environ.get('HTTPS_PORT', '5443'))
    debug_mode = os.environ.get('FLASK_DEBUG', '0').lower() in ('1', 'true', 'yes')
    local_ips = _get_all_local_ips()
    ssl_ctx = get_ssl_context()

    print('=' * 56)
    print('PT. SIAP Management berjalan (HTTP & HTTPS aktif bersamaan):')
    print(f'  HTTP  (Lokal) : http://localhost:{http_port}')
    for ip in local_ips:
        if ip != '127.0.0.1':
            print(f'  HTTP  (HP/LAN): http://{ip}:{http_port}')
    print(f'  HTTPS (Lokal) : https://localhost:{https_port}')
    for ip in local_ips:
        if ip != '127.0.0.1':
            print(f'  HTTPS (HP/GPS): https://{ip}:{https_port}')
    print('=' * 56)

    if ssl_ctx and not debug_mode:
        https_server = make_server('0.0.0.0', https_port, app, threaded=True, ssl_context=ssl_ctx)
        t = threading.Thread(target=https_server.serve_forever, daemon=True)
        t.start()

    app.run(debug=debug_mode, host='0.0.0.0', port=http_port, threaded=True)