import calendar
import io
import json
import os
import platform
import secrets
import sqlite3
import shutil
import socket
import tempfile
import threading
import time
import zipfile
from collections import deque
from datetime import datetime, timedelta
from functools import wraps

import pandas as pd
import psutil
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
app.config['DISKUSI_UPLOAD_FOLDER'] = os.path.join('static', 'uploads', 'diskusi')
app.config['MAX_CONTENT_LENGTH'] = 16 * 1024 * 1024

os.makedirs(app.config['UPLOAD_FOLDER'], exist_ok=True)
os.makedirs(app.config['HASIL_KERJA_FOLDER'], exist_ok=True)
os.makedirs(app.config['DISKUSI_UPLOAD_FOLDER'], exist_ok=True)

db = SQLAlchemy(app)
ticket_pic = db.Table(
    'ticket_pic',
    db.Column('tiket_id', db.Integer, db.ForeignKey('tiket_pekerjaan.id', ondelete='CASCADE'), primary_key=True),
    db.Column('user_id', db.Integer, db.ForeignKey('user.id', ondelete='CASCADE'), primary_key=True),
)
login_manager = LoginManager(app)
login_manager.login_view = 'login'


@login_manager.unauthorized_handler
def handle_unauthorized():
    if request.path.startswith('/api/'):
        return jsonify({'error': 'Sesi login berakhir. Silakan masuk kembali.'}), 401
    return redirect(url_for('login'))


@app.errorhandler(413)
def handle_request_too_large(error):
    if request.path == '/api/diskusi':
        return jsonify({'error': 'Ukuran file maksimal 15 MB.'}), 413
    return error


OFFICE_LAT = float(os.environ.get('OFFICE_LAT', '-6.9175'))
OFFICE_LNG = float(os.environ.get('OFFICE_LNG', '107.6191'))
GUDANG_LOW_STOCK_THRESHOLD = int(os.environ.get('GUDANG_LOW_STOCK_THRESHOLD', '5'))
SERVICE_OVERDUE_DAYS = int(os.environ.get('SERVICE_OVERDUE_DAYS', '7'))
MONITOR_EMPLOYEE_ACCESS_KEY = 'monitor_employee_access'
WO_TEMPLATE_KEY = 'wo_number_template'
WO_COUNTER_KEY = 'wo_number_counter'
WO_TEMPLATE_DEFAULT = 'WO/{nomor:04d}/{bulan}/{tahun}'
_kunci_wo = threading.Lock()
ALLOWED_BUKTI_EXT = {'png', 'jpg', 'jpeg', 'webp', 'gif', 'pdf'}
ALLOWED_DISKUSI_EXT = {
    'png', 'jpg', 'jpeg', 'webp', 'gif', 'pdf', 'txt', 'csv',
    'doc', 'docx', 'xls', 'xlsx', 'ppt', 'pptx',
}
MAX_DISKUSI_FILE_BYTES = 15 * 1024 * 1024
ALLOWED_AGENDA_LOKASI = {'Di Kantor', 'Di Luar'}


class User(UserMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(50), unique=True, nullable=False)
    password = db.Column(db.String(200), nullable=False)
    nama_lengkap = db.Column(db.String(100), nullable=False)
    role = db.Column(db.String(20), nullable=False)
    last_seen_tiket = db.Column(db.DateTime, default=datetime.now, nullable=True)
    last_seen_request = db.Column(db.DateTime, default=datetime.now, nullable=True)
    last_seen_upload = db.Column(db.DateTime, nullable=True)
    tiket_ditugaskan = db.relationship('TiketPekerjaan', secondary=ticket_pic, back_populates='assigned_users')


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


class PerangkatLogin(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='CASCADE'), nullable=False)
    perangkat = db.Column(db.String(100), nullable=False)
    user_agent = db.Column(db.String(300), nullable=True)
    ip_address = db.Column(db.String(50), nullable=True)
    waktu = db.Column(db.DateTime, default=datetime.now, nullable=False)
    last_seen = db.Column(db.DateTime, default=datetime.now, nullable=True)
    # token acak: id SQLite bisa dipakai ulang, jadi tidak aman untuk menandai sesi
    token = db.Column(db.String(32), default=lambda: secrets.token_hex(16), nullable=True)
    user = db.relationship('User')


def nama_perangkat(ua):
    ua = (ua or '').lower()
    sistem = next((n for k, n in [('android', 'HP/Tablet Android'), ('iphone', 'iPhone'), ('ipad', 'iPad'),
                                  ('windows', 'Komputer Windows'), ('mac os', 'Komputer Mac'),
                                  ('linux', 'Komputer Linux')] if k in ua), None)
    browser = next((n for k, n in [('edg', 'Edge'), ('opr', 'Opera'), ('samsungbrowser', 'Samsung Internet'),
                                   ('firefox', 'Firefox'), ('fxios', 'Firefox'), ('crios', 'Chrome'),
                                   ('chrome', 'Chrome'), ('safari', 'Safari')] if k in ua), None)
    return f"{sistem or 'Perangkat lain'} - {browser or 'Aplikasi'}"


def catat_perangkat(user):
    ua = request.headers.get('User-Agent', '')[:300]
    hapus_perangkat()
    PerangkatLogin.query.filter(PerangkatLogin.last_seen < datetime.now() - timedelta(days=30)).delete()
    data = PerangkatLogin(user_id=user.id, perangkat=nama_perangkat(ua),
                          user_agent=ua, ip_address=request.remote_addr)
    db.session.add(data)
    db.session.commit()
    session['perangkat_token'] = data.token


def hapus_perangkat():
    lama = session.pop('perangkat_token', None)
    if lama:
        PerangkatLogin.query.filter_by(token=lama).delete()
        db.session.commit()


@app.before_request
def tandai_online():
    if request.endpoint in ('static', 'logout') or not current_user.is_authenticated:
        return
    token = session.get('perangkat_token')
    if not token:
        # sesi dari sebelum fitur ini dipasang
        catat_perangkat(current_user)
        return
    data = PerangkatLogin.query.filter_by(token=token, user_id=current_user.id).first()
    if not data:
        # sesi sudah dikeluarkan dari perangkat lain
        session.pop('perangkat_token', None)
        logout_user()
        return handle_unauthorized()
    if not data.last_seen or datetime.now() - data.last_seen > timedelta(seconds=30):
        data.last_seen = datetime.now()
        data.ip_address = request.remote_addr
        db.session.commit()


class RiwayatLogin(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='CASCADE'), nullable=False)
    perangkat = db.Column(db.String(100), nullable=False)
    ip_address = db.Column(db.String(50), nullable=True)
    lain = db.Column(db.Boolean, default=False, nullable=False)
    dibaca = db.Column(db.Boolean, default=False, nullable=False)  # oleh admin
    dibaca_user = db.Column(db.Boolean, default=False, nullable=False)  # oleh pemilik akun
    waktu = db.Column(db.DateTime, default=datetime.now, nullable=False)
    user = db.relationship('User')


def catat_riwayat_login(user):
    perangkat = nama_perangkat(request.headers.get('User-Agent'))
    lama = RiwayatLogin.query.filter_by(user_id=user.id)
    # "lain" = user sudah pernah login, tetapi belum dengan kombinasi perangkat + IP ini
    lain = bool(lama.first()) and not lama.filter_by(perangkat=perangkat, ip_address=request.remote_addr).first()
    db.session.add(RiwayatLogin(user_id=user.id, perangkat=perangkat,
                                ip_address=request.remote_addr, lain=lain))
    db.session.commit()


def peringatan_login_saya():
    # login akun sendiri dari perangkat/IP lain, selain yang sedang dipakai sekarang
    perangkat = nama_perangkat(request.headers.get('User-Agent'))
    return RiwayatLogin.query.filter(
        RiwayatLogin.user_id == current_user.id,
        RiwayatLogin.lain.is_(True),
        RiwayatLogin.dibaca_user.is_(False),
        or_(RiwayatLogin.perangkat != perangkat,
            RiwayatLogin.ip_address.is_distinct_from(request.remote_addr)),
    ).order_by(RiwayatLogin.id.desc())


class BarangKeluar(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    keperluan = db.Column(db.String(255), nullable=False)
    jam_keluar = db.Column(db.DateTime, default=datetime.now, nullable=False)
    jam_kembali = db.Column(db.DateTime, nullable=True)
    user = db.relationship('User')
    items = db.relationship('BarangKeluarItem', cascade='all, delete-orphan')


class BarangKeluarItem(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    barang_keluar_id = db.Column(db.Integer, db.ForeignKey('barang_keluar.id'), nullable=False)
    inventory_id = db.Column(db.Integer, db.ForeignKey('inventory.id'), nullable=False)
    jumlah = db.Column(db.Integer, nullable=False)
    jumlah_kembali = db.Column(db.Integer, default=0, nullable=False)
    barang = db.relationship('Inventory')

    @property
    def sisa(self):
        return self.jumlah - (self.jumlah_kembali or 0)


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
    no_wo = db.Column(db.String(80), nullable=True)
    customer = db.Column(db.String(150), nullable=True)
    tanggal_pembuatan = db.Column(db.String(20), nullable=True)
    kawasan = db.Column(db.String(150), nullable=True)
    produk_mesin = db.Column(db.String(150), nullable=True)
    jenis_industri = db.Column(db.String(150), nullable=True)
    subjek_json = db.Column(db.Text, nullable=True)
    subjek_lainnya = db.Column(db.String(200), nullable=True)
    tanggal_pengajuan = db.Column(db.String(20), nullable=True)
    tanggal_pelaksanaan = db.Column(db.String(20), nullable=True)
    nama_diajukan = db.Column(db.String(120), nullable=True)
    jabatan_diajukan = db.Column(db.String(120), nullable=True)
    ttd_diajukan = db.Column(db.Text, nullable=True)
    cap_diajukan = db.Column(db.Boolean, default=False, nullable=False)
    nama_disetujui = db.Column(db.String(120), nullable=True)
    jabatan_disetujui = db.Column(db.String(120), nullable=True)
    ttd_disetujui = db.Column(db.Text, nullable=True)
    cap_disetujui = db.Column(db.Boolean, default=False, nullable=False)
    nama_diterima = db.Column(db.String(120), nullable=True)
    jabatan_diterima = db.Column(db.String(120), nullable=True)
    ttd_diterima = db.Column(db.Text, nullable=True)
    cap_diterima = db.Column(db.Boolean, default=False, nullable=False)
    nama_dikerjakan = db.Column(db.String(120), nullable=True)
    jabatan_dikerjakan = db.Column(db.String(120), nullable=True)
    ttd_dikerjakan = db.Column(db.Text, nullable=True)
    cap_dikerjakan = db.Column(db.Boolean, default=False, nullable=False)
    opasitas_cap = db.Column(db.Integer, default=28, nullable=False)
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
    assigned_users = db.relationship('User', secondary=ticket_pic, back_populates='tiket_ditugaskan', lazy='selectin')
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


class DiskusiMessage(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='CASCADE'), nullable=False)
    nama_pengirim = db.Column(db.String(100), nullable=False)
    isi = db.Column(db.Text, nullable=False)
    dibuat_pada = db.Column(db.DateTime, default=datetime.now, nullable=False)
    user = db.relationship('User', backref='diskusi_messages')
    attachment = db.relationship(
        'DiskusiAttachment',
        backref='message',
        uselist=False,
        cascade='all, delete-orphan',
    )


class DiskusiAttachment(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    message_id = db.Column(
        db.Integer,
        db.ForeignKey('diskusi_message.id', ondelete='CASCADE'),
        nullable=False,
        unique=True,
    )
    nama_asli = db.Column(db.String(255), nullable=False)
    nama_simpan = db.Column(db.String(255), nullable=False, unique=True)
    ukuran_bytes = db.Column(db.Integer, nullable=False)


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
                'pic': 'Semua Karyawan' if t.pic_semua else ', '.join(u.nama_lengkap for u in t.assigned_users) or '-',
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
    kolom_baru = {
        'diubah_pada': 'DATETIME', 'diubah_oleh': 'VARCHAR(100)',
        'no_wo': 'VARCHAR(80)', 'customer': 'VARCHAR(150)', 'tanggal_pembuatan': 'VARCHAR(20)',
        'kawasan': 'VARCHAR(150)', 'produk_mesin': 'VARCHAR(150)', 'jenis_industri': 'VARCHAR(150)',
        'subjek_json': 'TEXT', 'subjek_lainnya': 'VARCHAR(200)',
        'tanggal_pengajuan': 'VARCHAR(20)', 'tanggal_pelaksanaan': 'VARCHAR(20)',
        'nama_diajukan': 'VARCHAR(120)', 'jabatan_diajukan': 'VARCHAR(120)', 'ttd_diajukan': 'TEXT', 'cap_diajukan': 'BOOLEAN NOT NULL DEFAULT 0',
        'nama_disetujui': 'VARCHAR(120)', 'jabatan_disetujui': 'VARCHAR(120)', 'ttd_disetujui': 'TEXT', 'cap_disetujui': 'BOOLEAN NOT NULL DEFAULT 0',
        'nama_diterima': 'VARCHAR(120)', 'jabatan_diterima': 'VARCHAR(120)', 'ttd_diterima': 'TEXT', 'cap_diterima': 'BOOLEAN NOT NULL DEFAULT 0',
        'nama_dikerjakan': 'VARCHAR(120)', 'jabatan_dikerjakan': 'VARCHAR(120)', 'ttd_dikerjakan': 'TEXT', 'cap_dikerjakan': 'BOOLEAN NOT NULL DEFAULT 0',
        'opasitas_cap': 'INTEGER NOT NULL DEFAULT 28',
    }
    for nama, tipe in kolom_baru.items():
        if nama not in cols:
            db.session.execute(text(f'ALTER TABLE berita_acara ADD COLUMN {nama} {tipe}'))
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


def ensure_tiket_pic_rows():
    # Jaga agar tiket lama dengan PIC tunggal tetap terbaca sebagai tiket multi-PIC.
    db.session.execute(text(
        'INSERT OR IGNORE INTO ticket_pic (tiket_id, user_id) '
        'SELECT id, assigned_to_id FROM tiket_pekerjaan '
        'WHERE assigned_to_id IS NOT NULL AND COALESCE(pic_semua, 0) = 0'
    ))
    db.session.commit()


def ensure_inventory_columns():
    cols = [row[1] for row in db.session.execute(text('PRAGMA table_info(inventory)')).fetchall()]
    if cols and 'lokasi' not in cols:
        db.session.execute(text('ALTER TABLE inventory ADD COLUMN lokasi VARCHAR(150)'))
        db.session.commit()


def ensure_barang_keluar_columns():
    cols = [row[1] for row in db.session.execute(text('PRAGMA table_info(barang_keluar_item)')).fetchall()]
    if cols and 'jumlah_kembali' not in cols:
        db.session.execute(text('ALTER TABLE barang_keluar_item ADD COLUMN jumlah_kembali INTEGER NOT NULL DEFAULT 0'))
        db.session.execute(text('UPDATE barang_keluar_item SET jumlah_kembali = jumlah WHERE barang_keluar_id IN '
                                '(SELECT id FROM barang_keluar WHERE jam_kembali IS NOT NULL)'))
        db.session.commit()


def ensure_perangkat_columns():
    cols = [row[1] for row in db.session.execute(text('PRAGMA table_info(perangkat_login)')).fetchall()]
    if cols and 'last_seen' not in cols:
        db.session.execute(text('ALTER TABLE perangkat_login ADD COLUMN last_seen DATETIME'))
        db.session.commit()
    if cols and 'token' not in cols:
        db.session.execute(text('ALTER TABLE perangkat_login ADD COLUMN token VARCHAR(32)'))
        db.session.commit()


def ensure_riwayat_columns():
    cols = [row[1] for row in db.session.execute(text('PRAGMA table_info(riwayat_login)')).fetchall()]
    if cols and 'dibaca_user' not in cols:
        db.session.execute(text('ALTER TABLE riwayat_login ADD COLUMN dibaca_user BOOLEAN NOT NULL DEFAULT 0'))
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

    if 'last_seen_upload' not in cols:
        db.session.execute(text('ALTER TABLE user ADD COLUMN last_seen_upload DATETIME'))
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
        # hanya upload hari ini yang belum dibuka admin
        batas_upload = max(start_today, current_user.last_seen_upload or start_today)
        upload_baru = HasilKerja.query.filter(HasilKerja.waktu_upload > batas_upload).count()
        gudang_baru = TransaksiGudang.query.filter(TransaksiGudang.tanggal >= start_today).count()

        keluar = BarangKeluar.query.filter(BarangKeluar.jam_kembali.is_(None)).order_by(BarangKeluar.id.desc()).all()
        if keluar:
            terbaru = keluar[0]
            notif_items.append({'label': f'Barang Belum Kembali (terbaru: {terbaru.user.nama_lengkap}, {terbaru.jam_keluar:%H:%M})',
                                'count': len(keluar), 'icon': 'fa-right-from-bracket', 'color': 'warning', 'url': url_for('barang_keluar')})
        belum_dibaca = (RiwayatLogin.query.join(User, User.id == RiwayatLogin.user_id)
                        .filter(RiwayatLogin.dibaca.is_(False), RiwayatLogin.user_id != current_user.id))
        for lain, judul, ikon, warna in [(True, 'Login Perangkat/IP Lain', 'fa-triangle-exclamation', 'danger'),
                                         (False, 'User Login', 'fa-right-to-bracket', 'info')]:
            q = belum_dibaca.filter(RiwayatLogin.lain.is_(lain))
            terbaru = q.order_by(RiwayatLogin.id.desc()).first()
            if terbaru:
                notif_items.append({'label': f'{judul}: {terbaru.user.nama_lengkap} ({terbaru.waktu:%H:%M}, {terbaru.ip_address})',
                                    'count': q.count(), 'icon': ikon, 'color': warna, 'url': url_for('perangkat_login')})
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
                (TiketPekerjaan.assigned_to_id == current_user.id)
                | TiketPekerjaan.assigned_users.any(User.id == current_user.id)
                | (TiketPekerjaan.pic_semua.is_(True)),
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

    saya = peringatan_login_saya()
    terbaru = saya.first()
    if terbaru:
        notif_items.insert(0, {'label': f'Akun Anda login di perangkat baru: {terbaru.perangkat} ({terbaru.waktu:%H:%M}, {terbaru.ip_address})',
                               'count': saya.count(), 'icon': 'fa-shield-halved', 'color': 'danger', 'url': url_for('perangkat_login')})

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


@app.route('/diskusi')
@login_required
def ruang_diskusi():
    messages = DiskusiMessage.query.order_by(
        DiskusiMessage.id.asc()
    ).limit(500).all()
    return render_template('diskusi.html', messages=messages)


def data_pesan_diskusi(message):
    return {
        'id': message.id,
        'nama_pengirim': message.nama_pengirim,
        'isi': message.isi,
        'waktu': message.dibuat_pada.strftime('%d-%m-%Y %H:%M'),
        'milik_saya': message.user_id == current_user.id,
        'lampiran': ({
            'nama': message.attachment.nama_asli,
            'url': url_for('unduh_lampiran_diskusi', attachment_id=message.attachment.id),
        } if message.attachment else None),
    }


@app.route('/api/diskusi', methods=['GET', 'POST'])
@login_required
def api_ruang_diskusi():
    if request.method == 'POST':
        if request.is_json:
            data = request.get_json(silent=True) or {}
            isi = str(data.get('isi') or '').strip()
            lampiran = None
        else:
            isi = (request.form.get('isi') or '').strip()
            lampiran = request.files.get('lampiran')
            if lampiran and not lampiran.filename:
                lampiran = None

        if not isi and not lampiran:
            return jsonify({'error': 'Pesan tidak boleh kosong.'}), 400
        if len(isi) > 2000:
            return jsonify({'error': 'Pesan maksimal 2.000 karakter.'}), 400

        attachment_data = None
        if lampiran:
            nama_asli = secure_filename(lampiran.filename)
            ekstensi = nama_asli.rsplit('.', 1)[-1].lower() if '.' in nama_asli else ''
            if not nama_asli or ekstensi not in ALLOWED_DISKUSI_EXT:
                return jsonify({'error': 'Jenis file tidak didukung.'}), 400

            lampiran.stream.seek(0, os.SEEK_END)
            ukuran = lampiran.stream.tell()
            lampiran.stream.seek(0)
            if ukuran > MAX_DISKUSI_FILE_BYTES:
                return jsonify({'error': 'Ukuran file maksimal 15 MB.'}), 400

            nama_dasar, ext = os.path.splitext(nama_asli)
            nama_asli = f'{nama_dasar[:200]}{ext}'
            nama_simpan = f'{secrets.token_hex(16)}.{ekstensi}'
            attachment_data = {
                'nama_asli': nama_asli,
                'nama_simpan': nama_simpan,
                'ukuran_bytes': ukuran,
                'path': os.path.join(app.config['DISKUSI_UPLOAD_FOLDER'], nama_simpan),
                'file': lampiran,
            }

        pesan = DiskusiMessage(
            user_id=current_user.id,
            nama_pengirim=current_user.nama_lengkap,
            isi=isi,
        )
        db.session.add(pesan)
        if attachment_data:
            pesan.attachment = DiskusiAttachment(
                nama_asli=attachment_data['nama_asli'],
                nama_simpan=attachment_data['nama_simpan'],
                ukuran_bytes=attachment_data['ukuran_bytes'],
            )
        try:
            if attachment_data:
                attachment_data['file'].save(attachment_data['path'])
            db.session.commit()
        except Exception:
            db.session.rollback()
            if attachment_data and os.path.exists(attachment_data['path']):
                os.remove(attachment_data['path'])
            raise
        catat_log('Diskusi', 'Kirim Pesan', isi[:500])
        return jsonify({'message': data_pesan_diskusi(pesan)}), 201

    after_id_raw = (request.args.get('after_id') or '0').strip()
    try:
        after_id = max(0, int(after_id_raw))
    except ValueError:
        after_id = 0

    messages = DiskusiMessage.query.filter(
        DiskusiMessage.id > after_id
    ).order_by(DiskusiMessage.id.asc()).limit(100).all()
    response = jsonify({
        'messages': [data_pesan_diskusi(message) for message in messages]
    })
    response.headers['Cache-Control'] = 'no-store'
    return response


@app.route('/diskusi/lampiran/<int:attachment_id>')
@login_required
def unduh_lampiran_diskusi(attachment_id):
    attachment = db.get_or_404(DiskusiAttachment, attachment_id)
    filepath = os.path.join(app.config['DISKUSI_UPLOAD_FOLDER'], attachment.nama_simpan)
    if not os.path.isfile(filepath):
        abort(404)
    return send_file(
        filepath,
        as_attachment=True,
        download_name=attachment.nama_asli,
        mimetype='application/octet-stream',
    )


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
            catat_perangkat(user)
            catat_riwayat_login(user)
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
    catat_perangkat(user)
    catat_riwayat_login(user)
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
                | TiketPekerjaan.assigned_users.any(User.id == current_user.id)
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
                assigned_to_id=('ALL' if record.pic_semua else str(record.assigned_to_id or '')),
                assigned_to_ids=(['ALL'] if record.pic_semua else [str(u.id) for u in record.assigned_users]),
                form_status=record.status or 'Open',
                assigned_to=('Semua Karyawan' if record.pic_semua else ', '.join(u.nama_lengkap for u in record.assigned_users) or '-'),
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
                f'{record.no_wo or record.nomor_ba} · {record.judul}',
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
    hapus_perangkat()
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

    q_keluar = BarangKeluar.query.filter(BarangKeluar.jam_kembali.is_(None))
    if current_user.role != 'superadmin':
        q_keluar = q_keluar.filter(BarangKeluar.user_id == current_user.id)

    return render_template(
        'dashboard.html',
        barang_keluar_aktif=q_keluar.order_by(BarangKeluar.id.desc()).all(),
        total_inv=total_inv,
        total_gudang=total_gudang,
        total_service_aktif=total_service_aktif,
        total_agenda=total_agenda,
        total_absen_hari_ini=total_absen_hari_ini,
        admin_alerts=admin_alerts,
        total_request_pending=total_request_pending,
        dashboard_stats=dashboard_stats,
    )


def buat_kode_barang():
    nomor = [0]
    for (kode,) in db.session.query(Inventory.kode_barang).filter(Inventory.kode_barang.like('INV-%')):
        angka = kode[4:]
        if angka.isdecimal():
            nomor.append(int(angka))
    return f'INV-{max(nomor) + 1:04d}'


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

            kode = item.kode_barang
            nama = (request.form.get('nama_barang') or '').strip()
            kategori = (request.form.get('kategori') or '').strip()
            kondisi = (request.form.get('kondisi') or '').strip()
            try:
                jumlah = int(request.form.get('jumlah') or '')
            except ValueError:
                flash('Jumlah barang harus berupa angka nol atau lebih.', 'danger')
                return redirect(url_for('inventory'))

            if not nama or not kategori or not kondisi or jumlah < 0:
                flash('Lengkapi seluruh data barang dan pastikan jumlah tidak negatif.', 'danger')
                return redirect(url_for('inventory'))

            item.nama_barang = nama
            item.kategori = kategori
            item.jumlah = jumlah
            item.kondisi = kondisi
            item.lokasi = (request.form.get('lokasi') or '').strip() or None
            gambar_baru = save_image(request.files.get('gambar'))
            if gambar_baru:
                item.gambar = gambar_baru

            db.session.commit()

            catat_log('Inventory', 'Edit Barang', f'Memperbarui barang {nama} (kode: {kode}, jumlah: {jumlah}, kondisi: {kondisi})')
            flash('Barang inventory berhasil diperbarui!', 'success')
            return redirect(url_for('inventory'))

        if aksi != 'tambah':
            flash('Aksi inventory tidak dikenali.', 'danger')
            return redirect(url_for('inventory'))

        kode = buat_kode_barang()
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


@app.route('/inventory/cetak-barcode')
@login_required
@admin_required
def cetak_barcode():
    ids = [int(x) for x in request.args.get('ids', '').split(',') if x.isdigit()]
    query = Inventory.query
    if ids:
        query = query.filter(Inventory.id.in_(ids))
    else:
        tgl_dari, tgl_sampai = get_date_range_args()
        query = apply_date_filter_dt(query, Inventory.tanggal_input, tgl_dari, tgl_sampai)
    items = [
        {'kode': i.kode_barang, 'nama': i.nama_barang, 'jumlah': i.jumlah}
        for i in query.order_by(Inventory.id.desc()).all()
    ]
    return render_template('cetak_barcode.html', items=items)


def hitung_barang_di_luar():
    rows = (db.session.query(BarangKeluarItem.inventory_id, db.func.sum(BarangKeluarItem.jumlah - BarangKeluarItem.jumlah_kembali))
            .join(BarangKeluar, BarangKeluar.id == BarangKeluarItem.barang_keluar_id)
            .filter(BarangKeluar.jam_kembali.is_(None))
            .group_by(BarangKeluarItem.inventory_id).all())
    return dict(rows)


@app.route('/inventory/keluar', methods=['GET', 'POST'])
@login_required
def barang_keluar():
    di_luar = hitung_barang_di_luar()
    if request.method == 'POST':
        keperluan = (request.form.get('keperluan') or '').strip()
        diminta = {}
        for item_id, jumlah in zip(request.form.getlist('item_id'), request.form.getlist('jumlah')):
            if not item_id.isdecimal() or not jumlah.isdecimal() or int(jumlah) < 1:
                diminta = {}
                break
            diminta[int(item_id)] = diminta.get(int(item_id), 0) + int(jumlah)

        if not keperluan or not diminta:
            flash('Isi keperluan, pilih barang, dan isi jumlah minimal 1.', 'danger')
            return redirect(url_for('barang_keluar'))

        for item_id, jumlah in diminta.items():
            barang = db.session.get(Inventory, item_id)
            tersedia = barang.jumlah - di_luar.get(item_id, 0) if barang else 0
            if jumlah > tersedia:
                nama = barang.nama_barang if barang else 'Barang'
                flash(f'{nama}: jumlah tersedia hanya {max(tersedia, 0)}.', 'danger')
                return redirect(url_for('barang_keluar'))

        data = BarangKeluar(user_id=current_user.id, keperluan=keperluan)
        data.items = [BarangKeluarItem(inventory_id=k, jumlah=v) for k, v in diminta.items()]
        db.session.add(data)
        db.session.commit()
        catat_log('Inventory', 'Barang Keluar', f'Membawa keluar {sum(diminta.values())} barang: {keperluan}')
        flash('Barang keluar berhasil dicatat.', 'success')
        return redirect(url_for('barang_keluar'))

    query = BarangKeluar.query
    if current_user.role != 'superadmin':
        query = query.filter_by(user_id=current_user.id)
    pilihan = [
        (b, b.jumlah - di_luar.get(b.id, 0))
        for b in Inventory.query.order_by(Inventory.nama_barang).all()
        if b.jumlah - di_luar.get(b.id, 0) > 0
    ]
    riwayat = query.order_by(BarangKeluar.id.desc()).all()
    dipinjam = {}
    for r in riwayat:
        for d in r.items:
            if not r.jam_kembali and d.sisa > 0:
                baris = dipinjam.setdefault(d.inventory_id, {
                    'id': d.inventory_id, 'kode': d.barang.kode_barang, 'nama': d.barang.nama_barang, 'maks': 0})
                baris['maks'] += d.sisa
    tersedia = [{'id': b.id, 'kode': b.kode_barang, 'nama': b.nama_barang, 'maks': n} for b, n in pilihan]
    return render_template('barang_keluar.html', tersedia=tersedia,
                           dipinjam=list(dipinjam.values()), riwayat=riwayat)


@app.route('/inventory/keluar/scan-kembali', methods=['POST'])
@login_required
def scan_kembali():
    total = 0
    for item_id, jumlah in zip(request.form.getlist('item_id'), request.form.getlist('jumlah')):
        if not item_id.isdecimal() or not jumlah.isdecimal():
            continue
        query = (BarangKeluarItem.query.join(BarangKeluar, BarangKeluar.id == BarangKeluarItem.barang_keluar_id)
                 .filter(BarangKeluar.jam_kembali.is_(None), BarangKeluarItem.inventory_id == int(item_id)))
        if current_user.role != 'superadmin':
            query = query.filter(BarangKeluar.user_id == current_user.id)
        sisa = int(jumlah)
        for d in query.order_by(BarangKeluar.id).all():
            ambil = min(sisa, d.sisa)
            d.jumlah_kembali = (d.jumlah_kembali or 0) + ambil
            sisa -= ambil
            total += ambil
            induk = db.session.get(BarangKeluar, d.barang_keluar_id)
            if all(x.sisa == 0 for x in induk.items):
                induk.jam_kembali = datetime.now()
    db.session.commit()
    if total:
        catat_log('Inventory', 'Barang Kembali', f'Mengembalikan {total} barang lewat scan')
        flash(f'{total} barang berhasil dikembalikan.', 'success')
    else:
        flash('Tidak ada barang yang dikembalikan.', 'warning')
    return redirect(url_for('barang_keluar'))


@app.route('/inventory/keluar/kembali/<int:id>', methods=['POST'])
@login_required
def barang_kembali(id):
    data = db.session.get(BarangKeluar, id) or abort(404)
    if current_user.role != 'superadmin' and data.user_id != current_user.id:
        abort(403)
    if not data.jam_kembali:
        data.jam_kembali = datetime.now()
        for d in data.items:
            d.jumlah_kembali = d.jumlah
        db.session.commit()
        catat_log('Inventory', 'Barang Kembali', f'Barang keluar #{data.id} sudah kembali')
        flash('Barang ditandai sudah kembali.', 'success')
    return redirect(url_for('barang_keluar'))


@app.route('/perangkat')
@login_required
def perangkat_login():
    # online = masih ada aktivitas dalam 5 menit terakhir
    query = (PerangkatLogin.query.join(User, User.id == PerangkatLogin.user_id)
             .filter(PerangkatLogin.last_seen >= datetime.now() - timedelta(minutes=5)))
    if current_user.role != 'superadmin':
        query = query.filter(PerangkatLogin.user_id == current_user.id)
    peringatan = peringatan_login_saya().all()
    for r in peringatan:
        r.dibaca_user = True
    db.session.commit()
    if current_user.role == 'superadmin':
        riwayat = RiwayatLogin.query.order_by(RiwayatLogin.id.desc()).limit(30).all()
        # ambil nilainya dulu supaya tanda "baru" masih tampil pada kunjungan ini
        baru = {r.id for r in riwayat if not r.dibaca}
        RiwayatLogin.query.filter_by(dibaca=False).update({'dibaca': True})
        db.session.commit()
    else:
        riwayat = RiwayatLogin.query.filter_by(user_id=current_user.id).order_by(RiwayatLogin.id.desc()).limit(30).all()
        baru = {r.id for r in peringatan}
    return render_template('perangkat.html', daftar=query.order_by(PerangkatLogin.last_seen.desc()).all(),
                           riwayat=riwayat, baru=baru)


@app.route('/perangkat/keluarkan/<int:id>', methods=['POST'])
@login_required
def keluarkan_perangkat(id):
    data = db.session.get(PerangkatLogin, id) or abort(404)
    if current_user.role != 'superadmin' and data.user_id != current_user.id:
        abort(403)
    if data.token == session.get('perangkat_token'):
        flash('Untuk perangkat ini, gunakan tombol Logout.', 'warning')
        return redirect(url_for('perangkat_login'))
    semua = request.form.get('semua') == '1'
    query = PerangkatLogin.query.filter(PerangkatLogin.token.is_distinct_from(session.get('perangkat_token')))
    query = query.filter_by(user_id=data.user_id) if semua else query.filter_by(id=id)
    nama, perangkat = data.user.nama_lengkap, data.perangkat
    query.delete()
    db.session.commit()
    catat_log('Auth', 'Logout Paksa', f'Mengeluarkan {"semua perangkat" if semua else perangkat} milik {nama}')
    flash('Perangkat berhasil dikeluarkan.', 'success')
    return redirect(url_for('perangkat_login'))


@app.route('/absensi/kalender')
@login_required
def kalender_absen():
    user = current_user
    if current_user.role == 'superadmin':
        user = db.session.get(User, request.args.get('user_id', current_user.id, type=int)) or current_user
    try:
        awal = datetime.strptime(request.args.get('bulan', ''), '%Y-%m')
    except ValueError:
        awal = datetime.now().replace(day=1)
    bulan = awal.strftime('%Y-%m')
    hari_ini = datetime.now().strftime('%Y-%m-%d')
    records = {r.tanggal: r for r in Absensi.query.filter(
        Absensi.user_id == user.id, Absensi.tanggal.like(f'{bulan}-%'))}
    mulai = db.session.query(db.func.min(Absensi.tanggal)).filter(Absensi.user_id == user.id).scalar()

    minggu = []
    for pekan in calendar.monthcalendar(awal.year, awal.month):
        baris = []
        for hari in pekan:
            if not hari:
                baris.append(None)
                continue
            tgl = f'{bulan}-{hari:02d}'
            r = records.get(tgl)
            status, info = '', ''
            if r and 'Izin' in (r.status or ''):
                status, info = 'izin', r.status
            elif r and r.jam_masuk:
                status = 'lengkap' if r.jam_pulang else 'kurang'
                info = f'{r.jam_masuk[:5]} - {r.jam_pulang[:5] if r.jam_pulang else "?"}'
            elif datetime(awal.year, awal.month, hari).weekday() == 6:
                status, info = 'libur', 'Libur'
            elif mulai and mulai <= tgl < hari_ini:
                status, info = 'alpa', 'Tidak masuk'
            baris.append({'hari': hari, 'status': status, 'info': info, 'hari_ini': tgl == hari_ini})
        minggu.append(baris)

    semua = [d for b in minggu for d in b if d]
    ringkasan = {k: sum(d['status'] == k for d in semua) for k in ('lengkap', 'kurang', 'izin', 'alpa')}
    nomor = awal.year * 12 + awal.month - 1
    sebelum, sesudah = [f'{n // 12:04d}-{n % 12 + 1:02d}' for n in (nomor - 1, nomor + 1)]
    daftar_user = User.query.order_by(User.nama_lengkap).all() if current_user.role == 'superadmin' else []
    return render_template('kalender_absen.html', minggu=minggu, ringkasan=ringkasan, user=user,
                           daftar_user=daftar_user, bulan=bulan, sebelum=sebelum, sesudah=sesudah)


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


def nilai_tanda_tangan_ba(nama_field):
    nilai = (request.form.get(nama_field) or '').strip()
    if not nilai:
        return None
    if len(nilai) > 1_500_000 or not nilai.startswith('data:image/png;base64,'):
        raise ValueError('Format tanda tangan digital tidak valid.')
    return nilai


def template_nomor_wo():
    setting = AppSetting.query.filter_by(key=WO_TEMPLATE_KEY).first()
    return (setting.value.strip() if setting and setting.value.strip() else WO_TEMPLATE_DEFAULT)


def nomor_wo_dari_template(template, urutan, saat=None):
    saat = saat or datetime.now()
    return template.format(
        nomor=urutan,
        bulan=f'{saat.month:02d}',
        tahun=str(saat.year),
    ).strip()


def urutan_wo_berikutnya():
    setting = AppSetting.query.filter_by(key=WO_COUNTER_KEY).first()
    try:
        tersimpan = int(setting.value) if setting else 0
    except (TypeError, ValueError):
        tersimpan = 0
    return max(tersimpan, BeritaAcara.query.count()) + 1


def buat_nomor_wo():
    with _kunci_wo:
        urutan = urutan_wo_berikutnya()
        template = template_nomor_wo()
        nomor = nomor_wo_dari_template(template, urutan)
        while BeritaAcara.query.filter_by(no_wo=nomor).first():
            urutan += 1
            nomor = nomor_wo_dari_template(template, urutan)
        setting = AppSetting.query.filter_by(key=WO_COUNTER_KEY).first()
        if setting is None:
            setting = AppSetting(key=WO_COUNTER_KEY, value=str(urutan))
            db.session.add(setting)
        else:
            setting.value = str(urutan)
        # Simpan counter di dalam lock agar dua request bersamaan tidak memakai nomor sama.
        db.session.commit()
        return nomor


def migrasikan_nomor_wo_lama():
    lama = BeritaAcara.query.filter(
        or_(BeritaAcara.no_wo.is_(None), BeritaAcara.no_wo == '')
    ).order_by(BeritaAcara.id.asc()).all()
    if not lama:
        return
    setting = AppSetting.query.filter_by(key=WO_COUNTER_KEY).first()
    try:
        urutan = max(int(setting.value) if setting else 0, BeritaAcara.query.count())
    except (TypeError, ValueError):
        urutan = BeritaAcara.query.count()
    template = template_nomor_wo()
    for ba in lama:
        urutan += 1
        nomor = nomor_wo_dari_template(template, urutan)
        while BeritaAcara.query.filter_by(no_wo=nomor).first():
            urutan += 1
            nomor = nomor_wo_dari_template(template, urutan)
        ba.no_wo = nomor
        ba.nomor_ba = nomor
    if setting is None:
        db.session.add(AppSetting(key=WO_COUNTER_KEY, value=str(urutan)))
    else:
        setting.value = str(urutan)
    db.session.commit()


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

        if not (judul and kota and lokasi_lapangan and pihak_pertama_nama and pihak_kedua_nama and uraian_pekerjaan):
            flash('Field wajib (judul, kota, lokasi, pihak pertama/kedua, dan uraian) harus diisi!', 'danger')
            return redirect(url_for('berita_acara'))
        try:
            tanda_tangan = {field: nilai_tanda_tangan_ba(field) for field in
                            ('ttd_diajukan', 'ttd_disetujui', 'ttd_diterima', 'ttd_dikerjakan')}
        except ValueError as exc:
            flash(str(exc), 'danger')
            return redirect(url_for('berita_acara'))
        try:
            opasitas_cap = max(5, min(75, int(request.form.get('opasitas_cap') or 28)))
        except ValueError:
            opasitas_cap = 28

        no_wo = buat_nomor_wo()
        nomor_ba = no_wo

        ba = BeritaAcara(
            user_id=current_user.id,
            nomor_ba=nomor_ba,
            no_wo=no_wo,
            customer=(request.form.get('customer') or '').strip() or None,
            tanggal_pembuatan=(request.form.get('tanggal_pembuatan') or '').strip() or None,
            kawasan=(request.form.get('kawasan') or '').strip() or None,
            produk_mesin=(request.form.get('produk_mesin') or '').strip() or None,
            jenis_industri=(request.form.get('jenis_industri') or '').strip() or None,
            subjek_json=json.dumps(request.form.getlist('subjek[]'), ensure_ascii=False),
            subjek_lainnya=(request.form.get('subjek_lainnya') or '').strip() or None,
            tanggal_pengajuan=(request.form.get('tanggal_pengajuan') or '').strip() or None,
            tanggal_pelaksanaan=(request.form.get('tanggal_pelaksanaan') or '').strip() or None,
            nama_diajukan=(request.form.get('nama_diajukan') or '').strip() or None,
            jabatan_diajukan=(request.form.get('jabatan_diajukan') or '').strip() or None,
            ttd_diajukan=tanda_tangan['ttd_diajukan'],
            cap_diajukan=request.form.get('cap_diajukan') == '1',
            nama_disetujui=(request.form.get('nama_disetujui') or '').strip() or None,
            jabatan_disetujui=(request.form.get('jabatan_disetujui') or '').strip() or None,
            ttd_disetujui=tanda_tangan['ttd_disetujui'],
            cap_disetujui=request.form.get('cap_disetujui') == '1',
            nama_diterima=(request.form.get('nama_diterima') or '').strip() or None,
            jabatan_diterima=(request.form.get('jabatan_diterima') or '').strip() or None,
            ttd_diterima=tanda_tangan['ttd_diterima'],
            cap_diterima=request.form.get('cap_diterima') == '1',
            nama_dikerjakan=(request.form.get('nama_dikerjakan') or '').strip() or None,
            jabatan_dikerjakan=(request.form.get('jabatan_dikerjakan') or '').strip() or None,
            ttd_dikerjakan=tanda_tangan['ttd_dikerjakan'],
            cap_dikerjakan=request.form.get('cap_dikerjakan') == '1',
            opasitas_cap=opasitas_cap,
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
        catat_log('Berita Acara', 'Buat Berita Acara', f'Membuat Work Order {ba.no_wo} - {ba.judul}')
        flash(f'Work Order {ba.no_wo} berhasil disimpan!', 'success')
        return redirect(url_for('berita_acara'))

    tgl_dari, tgl_sampai = get_date_range_args()
    q_ba = BeritaAcara.query if current_user.role == 'superadmin' else BeritaAcara.query.filter_by(user_id=current_user.id)
    records = apply_date_filter_str(q_ba, BeritaAcara.tanggal, tgl_dari, tgl_sampai).order_by(BeritaAcara.id.desc()).all()
    payload_map = {
        ba.id: {
            'nomor_ba': ba.nomor_ba,
            'no_wo': ba.no_wo or '',
            'customer': ba.customer or '',
            'tanggal_pembuatan': ba.tanggal_pembuatan or '',
            'kawasan': ba.kawasan or '',
            'produk_mesin': ba.produk_mesin or '',
            'jenis_industri': ba.jenis_industri or '',
            'subjek': json.loads(ba.subjek_json or '[]'),
            'subjek_lainnya': ba.subjek_lainnya or '',
            'tanggal_pengajuan': ba.tanggal_pengajuan or '',
            'tanggal_pelaksanaan': ba.tanggal_pelaksanaan or '',
            'nama_diajukan': ba.nama_diajukan or '',
            'jabatan_diajukan': ba.jabatan_diajukan or '',
            'ttd_diajukan': ba.ttd_diajukan or '',
            'cap_diajukan': ba.cap_diajukan,
            'nama_disetujui': ba.nama_disetujui or '',
            'jabatan_disetujui': ba.jabatan_disetujui or '',
            'ttd_disetujui': ba.ttd_disetujui or '',
            'cap_disetujui': ba.cap_disetujui,
            'nama_diterima': ba.nama_diterima or '',
            'jabatan_diterima': ba.jabatan_diterima or '',
            'ttd_diterima': ba.ttd_diterima or '',
            'cap_diterima': ba.cap_diterima,
            'nama_dikerjakan': ba.nama_dikerjakan or '',
            'jabatan_dikerjakan': ba.jabatan_dikerjakan or '',
            'ttd_dikerjakan': ba.ttd_dikerjakan or '',
            'cap_dikerjakan': ba.cap_dikerjakan,
            'opasitas_cap': ba.opasitas_cap or 28,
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
    wo_template = template_nomor_wo()
    wo_next = urutan_wo_berikutnya()
    wo_preview = nomor_wo_dari_template(wo_template, wo_next)
    return render_template(
        'berita_acara.html',
        records=records,
        payload_map=payload_map,
        today=datetime.now().strftime('%Y-%m-%d'),
        tgl_dari=tgl_dari,
        tgl_sampai=tgl_sampai,
        wo_template=wo_template,
        wo_preview=wo_preview,
        wo_next=wo_next,
    )


@app.route('/berita-acara/pengaturan-work-order', methods=['POST'])
@login_required
def simpan_template_work_order():
    if current_user.role != 'superadmin':
        flash('Hanya admin yang dapat mengubah format nomor Work Order.', 'danger')
        return redirect(url_for('berita_acara'))
    template = (request.form.get('wo_template') or '').strip()
    if not template or '{nomor' not in template:
        flash('Format wajib memuat token nomor, misalnya WO/{nomor:04d}/{bulan}/{tahun}.', 'danger')
        return redirect(url_for('berita_acara'))
    try:
        contoh = nomor_wo_dari_template(template, urutan_wo_berikutnya())
        if len(contoh) > 80:
            raise ValueError
    except (KeyError, ValueError, IndexError):
        flash('Format Work Order tidak valid. Token yang tersedia: {nomor}, {bulan}, dan {tahun}.', 'danger')
        return redirect(url_for('berita_acara'))
    setting = AppSetting.query.filter_by(key=WO_TEMPLATE_KEY).first()
    if setting is None:
        db.session.add(AppSetting(key=WO_TEMPLATE_KEY, value=template))
    else:
        setting.value = template
    db.session.commit()
    catat_log('Berita Acara', 'Ubah Format Work Order', f'Format nomor Work Order diubah menjadi {template}')
    flash(f'Format nomor Work Order disimpan. Contoh nomor berikutnya: {contoh}', 'success')
    return redirect(url_for('berita_acara'))


@app.route('/berita-acara/edit/<int:id>', methods=['POST'])
@login_required
def edit_berita_acara(id):
    ba = BeritaAcara.query.get_or_404(id)
    if current_user.role != 'superadmin' and ba.user_id != current_user.id:
        flash('Akses ditolak!', 'danger')
        return redirect(url_for('berita_acara'))
    try:
        tanda_tangan = {field: nilai_tanda_tangan_ba(field) for field in
                        ('ttd_diajukan', 'ttd_disetujui', 'ttd_diterima', 'ttd_dikerjakan')}
        opasitas_cap = max(5, min(75, int(request.form.get('opasitas_cap') or 28)))
    except ValueError as exc:
        flash(str(exc) or 'Nilai transparansi cap tidak valid.', 'danger')
        return redirect(url_for('berita_acara'))

    ba.nomor_ba = (request.form.get('nomor_ba') or ba.nomor_ba).strip()
    ba.customer = (request.form.get('customer') or '').strip() or None
    ba.tanggal_pembuatan = (request.form.get('tanggal_pembuatan') or '').strip() or None
    ba.kawasan = (request.form.get('kawasan') or '').strip() or None
    ba.produk_mesin = (request.form.get('produk_mesin') or '').strip() or None
    ba.jenis_industri = (request.form.get('jenis_industri') or '').strip() or None
    ba.subjek_json = json.dumps(request.form.getlist('subjek[]'), ensure_ascii=False)
    ba.subjek_lainnya = (request.form.get('subjek_lainnya') or '').strip() or None
    ba.tanggal_pengajuan = (request.form.get('tanggal_pengajuan') or '').strip() or None
    ba.tanggal_pelaksanaan = (request.form.get('tanggal_pelaksanaan') or '').strip() or None
    for field in ('nama_diajukan', 'jabatan_diajukan', 'nama_disetujui', 'jabatan_disetujui',
                  'nama_diterima', 'jabatan_diterima', 'nama_dikerjakan', 'jabatan_dikerjakan'):
        setattr(ba, field, (request.form.get(field) or '').strip() or None)
    for field in ('ttd_diajukan', 'ttd_disetujui', 'ttd_diterima', 'ttd_dikerjakan'):
        setattr(ba, field, tanda_tangan[field])
    for field in ('cap_diajukan', 'cap_disetujui', 'cap_diterima', 'cap_dikerjakan'):
        setattr(ba, field, request.form.get(field) == '1')
    ba.opasitas_cap = opasitas_cap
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
    catat_log('Berita Acara', 'Edit Berita Acara', f'Memperbarui Work Order {ba.no_wo or ba.nomor_ba} - {ba.judul}')
    flash(f'Work Order {ba.no_wo or ba.nomor_ba} berhasil diperbarui!', 'success')
    return redirect(url_for('berita_acara'))


@app.route('/berita-acara/cetak/<int:id>')
@login_required
def cetak_berita_acara(id):
    ba = BeritaAcara.query.get_or_404(id)
    if current_user.role != 'superadmin' and ba.user_id != current_user.id:
        flash('Akses ditolak!', 'danger')
        return redirect(url_for('berita_acara'))
    catat_log('Berita Acara', 'Cetak A4', f'Membuka cetak A4 {ba.no_wo or ba.nomor_ba} - {ba.judul}')
    try:
        subjects = json.loads(ba.subjek_json or '[]')
    except (TypeError, ValueError):
        subjects = []
    return render_template(
        'cetak_berita_acara.html', data=ba, subjects=subjects,
        stamp_url=url_for('static', filename='img/stampel_png.png'),
    )


@app.route('/berita-acara/hapus/<int:id>')
@login_required
def hapus_berita_acara(id):
    ba = BeritaAcara.query.get_or_404(id)
    if current_user.role != 'superadmin' and ba.user_id != current_user.id:
        flash('Akses ditolak!', 'danger')
        return redirect(url_for('berita_acara'))
    nomor = ba.no_wo or ba.nomor_ba
    db.session.delete(ba)
    db.session.commit()
    catat_log('Berita Acara', 'Hapus Berita Acara', f'Menghapus {nomor}')
    flash(f'Berita Acara {nomor} berhasil dihapus!', 'success')
    return redirect(url_for('berita_acara'))


def atur_pic_tiket(tiket, nilai_pic):
    nilai_pic = nilai_pic or []
    pic_semua = 'ALL' in nilai_pic
    ids = []
    if not pic_semua:
        for nilai in nilai_pic:
            if str(nilai).isdigit():
                id_user = int(nilai)
                if id_user not in ids:
                    ids.append(id_user)
    pengguna = User.query.filter(User.id.in_(ids)).order_by(User.nama_lengkap.asc()).all() if ids else []
    tiket.pic_semua = pic_semua
    tiket.assigned_users = [] if pic_semua else pengguna
    tiket.assigned_to_id = pengguna[0].id if pengguna and not pic_semua else None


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
        assigned_raw = request.form.getlist('assigned_to_ids')
        if not assigned_raw and request.form.get('assigned_to_id') is not None:
            assigned_raw = [(request.form.get('assigned_to_id') or '').strip()]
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
            pic_semua=False,
            tampil_di_monitor=request.form.get('tampil_di_monitor') == '1',
            created_by_id=current_user.id,
            dibuat_pada=datetime.now(),
            diubah_pada=datetime.now(),
        )
        atur_pic_tiket(tkt, assigned_raw)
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
        | TiketPekerjaan.assigned_users.any(User.id == current_user.id)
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
            'assigned_to_ids': ['ALL'] if t.pic_semua else [str(u.id) for u in t.assigned_users],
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
    if current_user.role != 'superadmin' and not tkt.pic_semua and tkt.assigned_to_id != current_user.id and not any(u.id == current_user.id for u in tkt.assigned_users) and tkt.created_by_id != current_user.id:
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
    assigned_raw = request.form.getlist('assigned_to_ids')
    if not assigned_raw and request.form.get('assigned_to_id') is not None:
        assigned_raw = [(request.form.get('assigned_to_id') or '').strip()]
    atur_pic_tiket(tkt, assigned_raw)
    tkt.diubah_pada = datetime.now()

    db.session.commit()
    catat_log('Tiket Pekerjaan', 'Update Tiket', f'Memperbarui {tkt.kode_tiket} -> {tkt.status} ({tkt.progress}%)')
    flash(f'Tiket {tkt.kode_tiket} berhasil diperbarui!', 'success')
    return redirect(url_for('tiket_pekerjaan'))


@app.route('/tiket/selesai/<int:id>', methods=['POST'])
@login_required
def selesai_tiket_pekerjaan(id):
    tkt = TiketPekerjaan.query.get_or_404(id)
    if current_user.role != 'superadmin' and not tkt.pic_semua and tkt.assigned_to_id != current_user.id and not any(u.id == current_user.id for u in tkt.assigned_users) and tkt.created_by_id != current_user.id:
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


def _monitor_admin_only():
    if current_user.role != 'superadmin':
        abort(403)


_SERVER_MONITOR_LOCK = threading.Lock()
_SERVER_MONITOR_STATE = {'cpu': None, 'network': None, 'disk': None, 'sample_time': None}
_SERVER_MONITOR_HISTORY = deque(maxlen=120)
_SERVER_PROCESS_LOCK = threading.Lock()
_SERVER_PROCESS_CACHE = {'sample_time': 0, 'processes': [], 'count': 0}


def _refresh_server_process_cache(total_memory):
    global _SERVER_PROCESS_CACHE
    sampled_at = time.monotonic()
    try:
        processes = []
        for proc in psutil.process_iter(['pid', 'name', 'status']):
            try:
                info = proc.info
                memory_bytes = proc.memory_info().rss
                processes.append({'pid': info.get('pid'), 'name': info.get('name') or '(tanpa nama)',
                                  'status': info.get('status') or '-', 'cpu_percent': proc.cpu_percent(interval=None),
                                  'memory_percent': memory_bytes * 100 / total_memory if total_memory else 0,
                                  'memory_bytes': memory_bytes})
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess, OSError):
                continue
        _SERVER_PROCESS_CACHE = {'sample_time': sampled_at, 'processes': processes, 'count': len(psutil.pids())}
    finally:
        _SERVER_PROCESS_LOCK.release()


def _server_monitor_snapshot():
    now = time.monotonic()
    cpu = psutil.cpu_percent(interval=None)
    cpu_cores = psutil.cpu_percent(interval=None, percpu=True)
    frequency = psutil.cpu_freq()
    virtual = psutil.virtual_memory()
    swap = psutil.swap_memory()
    memory = {'total_bytes': virtual.total, 'used_bytes': virtual.used,
              'available_bytes': virtual.available, 'percent': virtual.percent,
              'cached_bytes': getattr(virtual, 'cached', 0), 'buffers_bytes': getattr(virtual, 'buffers', 0)}
    swap_data = {'total_bytes': swap.total, 'used_bytes': swap.used,
                 'free_bytes': swap.free, 'percent': swap.percent}

    root_path = os.path.abspath(os.sep)
    root_usage = psutil.disk_usage(root_path)
    disk_data = {'path': root_path, 'total_bytes': root_usage.total, 'used_bytes': root_usage.used,
                 'free_bytes': root_usage.free, 'percent': root_usage.percent}
    partitions = []
    seen_mounts = set()
    try:
        for part in psutil.disk_partitions(all=False):
            mount = part.mountpoint
            if mount in seen_mounts: continue
            seen_mounts.add(mount)
            try:
                usage = psutil.disk_usage(mount)
                partitions.append({'device': part.device, 'mountpoint': mount, 'filesystem': part.fstype,
                                   'total_bytes': usage.total, 'used_bytes': usage.used,
                                   'free_bytes': usage.free, 'percent': usage.percent})
            except (OSError, PermissionError):
                partitions.append({'device': part.device, 'mountpoint': mount, 'filesystem': part.fstype,
                                   'total_bytes': None, 'used_bytes': None, 'free_bytes': None, 'percent': None})
    except (OSError, PermissionError):
        pass
    disk_io = []
    try:
        for name, counters in (psutil.disk_io_counters(perdisk=True) or {}).items():
            disk_io.append({'device': name, 'read_bytes': counters.read_bytes, 'write_bytes': counters.write_bytes,
                            'read_count': counters.read_count, 'write_count': counters.write_count,
                            'read_time_ms': counters.read_time, 'write_time_ms': counters.write_time,
                            'busy_time_ms': getattr(counters, 'busy_time', None)})
    except (OSError, PermissionError):
        pass

    addresses = psutil.net_if_addrs()
    stats = psutil.net_if_stats()
    counters_by_nic = psutil.net_io_counters(pernic=True) or {}
    network_rows = []
    network_raw = {}
    for name, counters in counters_by_nic.items():
        rx = int(counters.bytes_recv)
        tx = int(counters.bytes_sent)
        network_raw[name] = {'rx_bytes': rx, 'tx_bytes': tx}
        nic_stat = stats.get(name)
        ip_addresses = []
        for address in addresses.get(name, []):
            if address.family == socket.AF_INET:
                ip_addresses.append(address.address)
        network_rows.append({
            'name': name, 'rx_bytes': rx, 'tx_bytes': tx,
            'rx_packets': int(getattr(counters, 'packets_recv', 0)),
            'tx_packets': int(getattr(counters, 'packets_sent', 0)),
            'rx_errors': int(getattr(counters, 'errin', 0)), 'tx_errors': int(getattr(counters, 'errout', 0)),
            'rx_drops': int(getattr(counters, 'dropin', 0)), 'tx_drops': int(getattr(counters, 'dropout', 0)),
            'is_up': bool(nic_stat.isup) if nic_stat else None,
            'speed_mbps': int(nic_stat.speed) if nic_stat and nic_stat.speed else None,
            'mtu': int(nic_stat.mtu) if nic_stat else None, 'ip_addresses': ip_addresses,
        })

    with _SERVER_MONITOR_LOCK:
        previous_network = _SERVER_MONITOR_STATE['network'] or {}
        elapsed = now - _SERVER_MONITOR_STATE['sample_time'] if _SERVER_MONITOR_STATE['sample_time'] else 0
        for row in network_rows:
            old = previous_network.get(row['name'], {})
            rx_rate = max(0, row['rx_bytes'] - old.get('rx_bytes', row['rx_bytes'])) / elapsed if elapsed > 0 else 0
            tx_rate = max(0, row['tx_bytes'] - old.get('tx_bytes', row['tx_bytes'])) / elapsed if elapsed > 0 else 0
            row.update({'rx_bytes_sec': rx_rate, 'tx_bytes_sec': tx_rate,
                        'rx_mbps': rx_rate * 8 / 1000000, 'tx_mbps': tx_rate * 8 / 1000000})
        previous_disk = _SERVER_MONITOR_STATE['disk'] or {}
        for row in disk_io:
            old = previous_disk.get(row['device'], {})
            row['read_bytes_sec'] = max(0, row['read_bytes'] - old.get('read_bytes', row['read_bytes'])) / elapsed if elapsed > 0 else 0
            row['write_bytes_sec'] = max(0, row['write_bytes'] - old.get('write_bytes', row['write_bytes'])) / elapsed if elapsed > 0 else 0
        _SERVER_MONITOR_STATE['disk'] = {row['device']: {'read_bytes': row['read_bytes'], 'write_bytes': row['write_bytes']} for row in disk_io}
        _SERVER_MONITOR_STATE['network'] = network_raw
        _SERVER_MONITOR_STATE['sample_time'] = now
        active_network = [n for n in network_rows if n['name'].lower() not in {'lo', 'loopback'}]
        sample = {'time': datetime.now().strftime('%H:%M:%S'), 'cpu': cpu, 'memory': virtual.percent,
                  'rx_mbps': sum(n['rx_mbps'] for n in active_network),
                  'tx_mbps': sum(n['tx_mbps'] for n in active_network)}
        _SERVER_MONITOR_HISTORY.append(sample)
        history = list(_SERVER_MONITOR_HISTORY)

    load_average = None
    try:
        load_average = list(psutil.getloadavg())
    except (AttributeError, OSError):
        pass

    if now - _SERVER_PROCESS_CACHE['sample_time'] >= 15 and _SERVER_PROCESS_LOCK.acquire(blocking=False):
        threading.Thread(target=_refresh_server_process_cache, args=(virtual.total,), daemon=True,
                         name='siap-monitor-process-scan').start()
    process_cache = _SERVER_PROCESS_CACHE
    processes = process_cache['processes']
    process_count = len(psutil.pids())
    processes_sampled_at = (datetime.fromtimestamp(time.time() - (now - process_cache['sample_time'])).strftime('%Y-%m-%d %H:%M:%S')
                            if process_cache['sample_time'] else None)
    top_cpu = sorted(processes, key=lambda item: item['cpu_percent'], reverse=True)[:8]
    top_memory = sorted(processes, key=lambda item: item['memory_bytes'], reverse=True)[:8]

    temperatures = []
    try:
        for name, entries in psutil.sensors_temperatures(fahrenheit=False).items():
            for entry in entries:
                temperatures.append({'sensor': name, 'label': entry.label or name,
                                     'current_c': entry.current, 'high_c': entry.high,
                                     'critical_c': entry.critical})
    except (AttributeError, OSError, NotImplementedError):
        pass
    try:
        host_ip = socket.gethostbyname(socket.gethostname())
    except OSError:
        host_ip = '-'
    return {
        'hostname': socket.gethostname(), 'platform': platform.platform(), 'ip': host_ip,
        'sampled_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'cpu_percent': cpu, 'cpu_cores': cpu_cores,
        'cpu': {'logical_count': psutil.cpu_count(logical=True), 'physical_count': psutil.cpu_count(logical=False),
                'frequency_mhz': frequency.current if frequency else None,
                'min_frequency_mhz': frequency.min if frequency else None,
                'max_frequency_mhz': frequency.max if frequency else None,
                'load_average': load_average},
        'memory': memory, 'swap': swap_data, 'disk': disk_data,
        'partitions': partitions, 'disk_io': disk_io,
        'uptime_seconds': max(0, time.time() - psutil.boot_time()),
        'process_count': process_count, 'processes_sampled_at': processes_sampled_at,
        'top_cpu_processes': top_cpu,
        'top_memory_processes': top_memory, 'temperatures': temperatures,
        'network': sorted(network_rows, key=lambda row: row['name'].lower()), 'history': history,
    }


@app.route('/monitor-komputer')
@login_required
def monitor_komputer():
    _monitor_admin_only()
    return render_template('monitor_komputer.html')


@app.route('/api/monitoring/komputer')
@login_required
def api_monitor_komputer():
    _monitor_admin_only()
    return jsonify(_server_monitor_snapshot())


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
    if is_admin:
        # membuka halaman ini menandai semua upload sudah dilihat
        current_user.last_seen_upload = datetime.now()
        db.session.commit()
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
                'No. Work Order': r.no_wo or r.nomor_ba,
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
            (TiketPekerjaan.assigned_to_id == current_user.id)
            | TiketPekerjaan.assigned_users.any(User.id == current_user.id)
            | (TiketPekerjaan.created_by_id == current_user.id)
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
                'PIC / Assigned': 'Semua Karyawan' if r.pic_semua else (', '.join(u.nama_lengkap for u in r.assigned_users) or '-'),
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
    # Hapus data OTP dan nomor WhatsApp lama yang hanya dipakai fitur reset password.
    db.session.execute(text('DROP TABLE IF EXISTS reset_otp'))
    kolom_user = [row[1] for row in db.session.execute(text('PRAGMA table_info(user)')).fetchall()]
    if 'no_hp' in kolom_user:
        db.session.execute(text('ALTER TABLE user DROP COLUMN no_hp'))
    db.session.commit()
    ensure_service_columns()
    ensure_absensi_gps_columns()
    ensure_agenda_columns()
    ensure_berita_acara_columns()
    migrasikan_nomor_wo_lama()
    ensure_tiket_columns()
    ensure_tiket_pic_rows()
    ensure_inventory_columns()
    ensure_barang_keluar_columns()
    ensure_perangkat_columns()
    ensure_riwayat_columns()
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
