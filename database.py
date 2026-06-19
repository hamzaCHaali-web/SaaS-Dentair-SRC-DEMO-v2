import os
import sqlite3
import hashlib
from flask import g

DATABASE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'queue.db')


def hash_password(password):
    return hashlib.sha256(password.encode()).hexdigest()


def get_db():
    if 'db' not in g:
        g.db = sqlite3.connect(DATABASE)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA journal_mode=WAL")
        g.db.execute("PRAGMA foreign_keys=ON")
        init_db()
    return g.db


def close_db(exception):
    db = g.pop('db', None)
    if db is not None:
        db.close()


def init_db():
    db = sqlite3.connect(DATABASE)
    db.execute("PRAGMA foreign_keys=ON")
    db.executescript('''
        CREATE TABLE IF NOT EXISTS shops (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL DEFAULT 'Main Barbershop',
            is_open INTEGER NOT NULL DEFAULT 1,
            is_paused INTEGER NOT NULL DEFAULT 0,
            pause_reason TEXT,
            avg_haircut_minutes INTEGER NOT NULL DEFAULT 20,
            next_number INTEGER NOT NULL DEFAULT 1,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS queue (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            shop_id INTEGER NOT NULL,
            customer_name TEXT NOT NULL,
            queue_number INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'waiting',
            position INTEGER NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (shop_id) REFERENCES shops(id)
        );
        CREATE TABLE IF NOT EXISTS admins (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT NOT NULL UNIQUE,
            password TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS appointments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            shop_id INTEGER NOT NULL,
            customer_name TEXT NOT NULL,
            phone TEXT NOT NULL,
            appointment_date TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'scheduled',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (shop_id) REFERENCES shops(id)
        );
        CREATE TABLE IF NOT EXISTS clinic_schedule (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            day_of_week INTEGER NOT NULL,
            enabled INTEGER NOT NULL DEFAULT 1,
            start_time TEXT,
            end_time TEXT
        );
        CREATE TABLE IF NOT EXISTS clinic_closures (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            date TEXT NOT NULL,
            reason TEXT
        );
        CREATE TABLE IF NOT EXISTS clinic_settings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            max_appointments_per_day INTEGER DEFAULT 20,
            unlimited_appointments INTEGER DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS doctors (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name_ar TEXT NOT NULL,
            name_fr TEXT NOT NULL,
            role_ar TEXT NOT NULL,
            role_fr TEXT NOT NULL,
            image TEXT NOT NULL DEFAULT '',
            exp_ar TEXT NOT NULL,
            exp_fr TEXT NOT NULL,
            desc_ar TEXT NOT NULL,
            desc_fr TEXT NOT NULL,
            sort_order INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS gallery_images (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            image_url TEXT NOT NULL,
            sort_order INTEGER NOT NULL DEFAULT 0
        );
    ''')
    for col in ['next_number', 'instagram', 'facebook', 'youtube', 'whatsapp', 'phone', 'location', 'working_hours', 'hero_title', 'hero_desc', 'max_appointments_per_day', 'working_days', 'holidays', 'map_iframe', 'email', 'hero_image', 'about_image', 'cta_image']:
        try:
            db.execute(f"ALTER TABLE shops ADD COLUMN {col} TEXT")
        except sqlite3.OperationalError:
            pass
    for col in ['appointment_id']:
        try:
            db.execute(f"ALTER TABLE queue ADD COLUMN {col} INTEGER")
        except sqlite3.OperationalError:
            pass
    for col in ['appointment_date']:
        try:
            db.execute(f"ALTER TABLE queue ADD COLUMN {col} TEXT")
        except sqlite3.OperationalError:
            pass
    cur = db.execute("SELECT COUNT(*) FROM shops")
    if cur.fetchone()[0] == 0:
        db.execute(
            "INSERT INTO shops (name, instagram, facebook, youtube, whatsapp, phone, location, working_hours, hero_title, hero_desc, max_appointments_per_day, working_days, holidays) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ('Main Barbershop', '', '', '', '', '', '', 'Mon-Fri 9:00-20:00 | Sat 10:00-18:00', 'The Art of\nthe Cut', 'Where precision meets style.', 30, '[1,2,3,4,5,6]', '[]')
        )
    cur = db.execute("SELECT COUNT(*) FROM admins")
    if cur.fetchone()[0] == 0:
        db.execute("INSERT INTO admins (username, password) VALUES (?, ?)",
                   ('admin', hash_password('admin123')))
    cur = db.execute("SELECT COUNT(*) FROM clinic_schedule")
    if cur.fetchone()[0] == 0:
        default_days = [
            (1, 1, '09:00', '18:00'),
            (2, 1, '09:00', '18:00'),
            (3, 1, '09:00', '18:00'),
            (4, 1, '09:00', '18:00'),
            (5, 1, '09:00', '18:00'),
            (6, 1, '09:00', '13:00'),
            (0, 0, None, None),
        ]
        for d in default_days:
            db.execute("INSERT INTO clinic_schedule (day_of_week, enabled, start_time, end_time) VALUES (?, ?, ?, ?)", d)
    cur = db.execute("SELECT COUNT(*) FROM clinic_settings")
    if cur.fetchone()[0] == 0:
        db.execute("INSERT INTO clinic_settings (max_appointments_per_day, unlimited_appointments) VALUES (20, 0)")
    db.commit()
    db.close()
