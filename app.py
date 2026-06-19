import os
import sqlite3
from datetime import datetime, timedelta
from functools import wraps
from flask import Flask, request, jsonify, g, session, send_from_directory
from database import get_db, close_db, init_db
from routes.admin import admin_bp


def validate_string(value, field_name, min_len=1, max_len=None):
    if not isinstance(value, str):
        return f'{field_name} must be text'
    stripped = value.strip()
    if len(stripped) < min_len:
        return f'{field_name} must be at least {min_len} character{"s" if min_len > 1 else ""}'
    if max_len and len(stripped) > max_len:
        return f'{field_name} must not exceed {max_len} characters'
    return None


def validate_int(value, field_name, min_val=None, max_val=None):
    if not isinstance(value, int) or isinstance(value, bool):
        return f'{field_name} must be a number'
    if min_val is not None and value < min_val:
        return f'{field_name} must be at least {min_val}'
    if max_val is not None and value > max_val:
        return f'{field_name} must not exceed {max_val}'
    return None


def require_admin(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        admin_id = session.get('admin_id')
        if not admin_id:
            return jsonify({'error': 'Authentication required'}), 401
        db = get_db()
        admin = db.execute("SELECT * FROM admins WHERE id = ?", (admin_id,)).fetchone()
        if not admin:
            session.clear()
            return jsonify({'error': 'Admin not found'}), 401
        g.admin = admin
        return f(*args, **kwargs)
    return decorated


BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CLIENT_DIR = os.path.join(BASE_DIR, 'client')

app = Flask(__name__)

# Sessions: signed cookie config
app.secret_key = os.environ.get('FLASK_SECRET_KEY', os.urandom(24).hex())
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE='Lax',
    SESSION_COOKIE_SECURE=True,  # Set to True in production with HTTPS
    SESSION_PERMANENT=True,
    PERMANENT_SESSION_LIFETIME=timedelta(days=7),
)

# CORS: Trusted frontend origins.
# No wildcards — credentials (session cookies) require exact origin matching.
# In production, only the HTTPS frontend URL from env is allowed.
DEV_FRONTENDS = {'http://localhost:5173', 'http://127.0.0.1:5173'}
PROD_FRONTEND = os.environ.get('FRONTEND_URL', '').rstrip('/')
TRUSTED_ORIGINS = DEV_FRONTENDS | ({PROD_FRONTEND} if PROD_FRONTEND else set())

app.teardown_appcontext(close_db)
app.register_blueprint(admin_bp)


# CORS + security headers.
# Manual CORS (no library) — origins are strictly validated so session cookies
# (which require `Access-Control-Allow-Credentials: true`) are never sent to
# untrusted domains. A wildcard `*` is never used because it is incompatible
# with credentialed requests and would allow any site to read the response.
@app.after_request
def add_cors_and_security_headers(response):
    origin = request.headers.get('Origin')
    if origin in TRUSTED_ORIGINS:
        response.headers['Access-Control-Allow-Origin'] = origin
        response.headers['Access-Control-Allow-Credentials'] = 'true'
    response.headers['Access-Control-Allow-Methods'] = 'GET, POST, OPTIONS'
    response.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization'
    response.headers['Access-Control-Max-Age'] = '3600'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['X-Frame-Options'] = 'DENY'
    response.headers['X-XSS-Protection'] = '1; mode=block'
    response.headers['Strict-Transport-Security'] = 'max-age=31536000; includeSubDomains'
    response.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate'
    response.headers['Pragma'] = 'no-cache'
    return response


def recalc_positions(shop_id):
    db = get_db()
    rows = db.execute(
        "SELECT id FROM queue WHERE shop_id = ? AND status IN ('waiting', 'current') ORDER BY position",
        (shop_id,)
    ).fetchall()
    for idx, row in enumerate(rows):
        new_pos = idx + 1
        db.execute("UPDATE queue SET position = ? WHERE id = ?", (new_pos, row['id']))
        if idx == 0:
            db.execute("UPDATE queue SET status = 'current' WHERE id = ? AND status = 'waiting'", (row['id'],))
    db.commit()


def next_queue_number_for_date(db, shop_id, date_str):
    row = db.execute(
        "SELECT COALESCE(MAX(queue_number), 0) + 1 AS next_num FROM queue WHERE shop_id = ? AND appointment_date = ?",
        (shop_id, date_str)
    ).fetchone()
    return row['next_num']


def auto_checkin_today(shop_id):
    today = datetime.utcnow().strftime('%Y-%m-%d')
    db = get_db()
    scheduled = db.execute(
        "SELECT * FROM appointments WHERE shop_id = ? AND appointment_date = ? AND status = 'scheduled' ORDER BY created_at",
        (shop_id, today)
    ).fetchall()
    if not scheduled:
        return
    max_pos = db.execute(
        "SELECT COALESCE(MAX(position), 0) as max_pos FROM queue WHERE shop_id = ? AND status IN ('waiting', 'current')",
        (shop_id,)
    ).fetchone()['max_pos']
    next_num = next_queue_number_for_date(db, shop_id, today) - 1
    for idx, appt in enumerate(scheduled):
        already = db.execute(
            "SELECT id FROM queue WHERE appointment_id = ?", (appt['id'],)
        ).fetchone()
        if already:
            continue
        next_num += 1
        db.execute(
            "INSERT INTO queue (shop_id, customer_name, queue_number, position, status, appointment_id, appointment_date) VALUES (?, ?, ?, ?, 'waiting', ?, ?)",
            (shop_id, appt['customer_name'], next_num, max_pos + idx + 1, appt['id'], today)
        )
        db.execute("UPDATE appointments SET status = 'checked_in' WHERE id = ?", (appt['id'],))
    db.commit()
    recalc_positions(shop_id)


@app.route('/api/join', methods=['POST'])
def join_queue():
    data = request.get_json()
    if not data:
        return jsonify({'error': 'Request body is required'}), 400
    name = data.get('customer_name', '').strip()
    shop_id = data.get('shop_id', 1)

    err = validate_string(name, 'customer_name', max_len=50)
    if err:
        return jsonify({'error': err}), 400

    db = get_db()
    shop = db.execute("SELECT * FROM shops WHERE id = ?", (shop_id,)).fetchone()
    if not shop:
        return jsonify({'error': 'Shop not found'}), 404
    if not shop['is_open']:
        return jsonify({'error': 'Shop is closed'}), 400

    today = datetime.utcnow().strftime('%Y-%m-%d')
    new_number = next_queue_number_for_date(db, shop_id, today)

    row = db.execute(
        "SELECT COALESCE(MAX(position), 0) as max_pos FROM queue WHERE shop_id = ? AND status IN ('waiting', 'current')",
        (shop_id,)
    ).fetchone()
    new_pos = row['max_pos'] + 1

    cur = db.execute(
        "INSERT INTO queue (shop_id, customer_name, queue_number, position, status, appointment_date) VALUES (?, ?, ?, ?, 'waiting', ?)",
        (shop_id, name, new_number, new_pos, today)
    )
    db.commit()
    recalc_positions(shop_id)

    entry = db.execute("SELECT * FROM queue WHERE id = ?", (cur.lastrowid,)).fetchone()

    return jsonify({
        'id': entry['id'],
        'queue_number': entry['queue_number'],
        'position': entry['position'],
        'customer_name': entry['customer_name'],
        'status': entry['status']
    }), 201


@app.route('/api/queue', methods=['GET'])
def get_queue():
    # Public: anyone can view queue status
    shop_id = request.args.get('shop_id', 1, type=int)
    customer_id = request.args.get('customer_id', None, type=int)

    db = get_db()
    shop = db.execute("SELECT * FROM shops WHERE id = ?", (shop_id,)).fetchone()
    if not shop:
        return jsonify({'error': 'Shop not found'}), 404

    active = db.execute(
        "SELECT * FROM queue WHERE shop_id = ? AND status IN ('waiting', 'current') ORDER BY position",
        (shop_id,)
    ).fetchall()

    now = datetime.utcnow()

    queue_list = []
    wait_time = 0
    current_entry = None

    for i, e in enumerate(active):
        entry = {
            'id': e['id'],
            'queue_number': e['queue_number'],
            'customer_name': e['customer_name'],
            'position': e['position'],
            'status': e['status'],
            'estimated_wait_minutes': None,
            'created_at': e['created_at']
        }
        if e['status'] == 'current':
            current_entry = entry
            created = datetime.strptime(e['created_at'], '%Y-%m-%d %H:%M:%S')
            elapsed = (now - created).total_seconds() / 60
            avg = shop['avg_haircut_minutes']
            wait_time = max(0, avg - elapsed if elapsed < avg else 2)
            entry['estimated_wait_minutes'] = round(wait_time, 1)
        queue_list.append(entry)

    for entry in queue_list:
        if entry['status'] == 'waiting':
            est = wait_time + (entry['position'] - 1) * shop['avg_haircut_minutes']
            entry['estimated_wait_minutes'] = round(est, 1)

    customer_data = None
    if customer_id:
        entry = db.execute(
            "SELECT * FROM queue WHERE id = ? AND shop_id = ?",
            (customer_id, shop_id)
        ).fetchone()
        if entry:
            customer_data = {
                'id': entry['id'],
                'queue_number': entry['queue_number'],
                'customer_name': entry['customer_name'],
                'position': entry['position'],
                'status': entry['status'],
                'estimated_wait_minutes': None
            }
            if entry['status'] in ('waiting', 'current'):
                est = 0
                if entry['position'] > 1:
                    est = wait_time + (entry['position'] - 1) * shop['avg_haircut_minutes']
                elif entry['position'] == 1:
                    est = max(0, wait_time)
                customer_data['estimated_wait_minutes'] = round(est, 1)

    today_q = db.execute(
        "SELECT status, COUNT(*) as cnt FROM queue WHERE shop_id = ? AND DATE(created_at) = DATE('now') GROUP BY status",
        (shop_id,)
    ).fetchall()
    today_stats = {r['status']: r['cnt'] for r in today_q}

    return jsonify({
        'shop': {
            'id': shop['id'],
            'name': shop['name'],
            'is_open': bool(shop['is_open']),
            'is_paused': bool(shop['is_paused']),
            'pause_reason': shop['pause_reason'],
            'avg_haircut_minutes': shop['avg_haircut_minutes'],
            'instagram': shop['instagram'],
            'facebook': shop['facebook'],
            'youtube': shop['youtube'],
            'whatsapp': shop['whatsapp'],
            'phone': shop['phone'],
            'location': shop['location'],
            'working_hours': shop['working_hours'],
            'hero_title': shop['hero_title'],
            'hero_desc': shop['hero_desc']
        },
        'queue': queue_list,
        'current_customer': queue_list[0] if queue_list and queue_list[0]['status'] == 'current' else None,
        'waiting_count': len([e for e in active if e['status'] == 'waiting']),
        'stats': {
            'completed_today': today_stats.get('completed', 0),
            'skipped_today': today_stats.get('skipped', 0),
            'total_served_today': today_stats.get('completed', 0) + today_stats.get('skipped', 0),
            'currently_waiting': len([e for e in active if e['status'] == 'waiting']),
            'avg_wait_time': shop['avg_haircut_minutes']
        },
        'customer': customer_data
    })


# Admin: modifies queue state by marking current as completed
@app.route('/api/finish', methods=['POST'])
@require_admin
def finish_customer():
    data = request.get_json()
    shop_id = data.get('shop_id', 1)

    db = get_db()
    current = db.execute(
        "SELECT * FROM queue WHERE shop_id = ? AND status = 'current' LIMIT 1",
        (shop_id,)
    ).fetchone()

    if not current:
        return jsonify({'error': 'No current customer to finish'}), 400

    db.execute("UPDATE queue SET status = 'completed' WHERE id = ?", (current['id'],))
    if current['appointment_id']:
        db.execute("UPDATE appointments SET status = 'completed' WHERE id = ?", (current['appointment_id'],))
    db.commit()
    recalc_positions(shop_id)

    return jsonify({'message': 'Customer finished', 'customer': current['customer_name']})


# Admin: skips current or a specific customer
@app.route('/api/skip', methods=['POST'])
@require_admin
def skip_customer():
    data = request.get_json()
    shop_id = data.get('shop_id', 1)
    entry_id = data.get('entry_id', None)

    db = get_db()

    if entry_id:
        entry = db.execute("SELECT * FROM queue WHERE id = ? AND shop_id = ?", (entry_id, shop_id)).fetchone()
        if not entry:
            return jsonify({'error': 'Entry not found'}), 404
        if entry['status'] not in ('waiting', 'current'):
            return jsonify({'error': 'Cannot skip this entry'}), 400
        db.execute("UPDATE queue SET status = 'skipped' WHERE id = ?", (entry_id,))
    else:
        current = db.execute(
            "SELECT * FROM queue WHERE shop_id = ? AND status = 'current' LIMIT 1",
            (shop_id,)
        ).fetchone()
        if not current:
            return jsonify({'error': 'No customer to skip'}), 400
        db.execute("UPDATE queue SET status = 'skipped' WHERE id = ?", (current['id'],))

    db.commit()
    recalc_positions(shop_id)
    return jsonify({'message': 'Customer skipped'})


@app.route('/api/leave', methods=['POST'])
def leave_queue():
    data = request.get_json()
    if not data:
        return jsonify({'error': 'Request body is required'}), 400
    entry_id = data.get('entry_id')
    shop_id = data.get('shop_id', 1)

    if not entry_id:
        return jsonify({'error': 'Entry ID is required'}), 400
    if not isinstance(entry_id, int) or entry_id < 1:
        return jsonify({'error': 'Invalid entry ID'}), 400

    db = get_db()
    entry = db.execute("SELECT * FROM queue WHERE id = ? AND shop_id = ?", (entry_id, shop_id)).fetchone()
    if not entry:
        return jsonify({'error': 'Entry not found'}), 404
    if entry['status'] == 'left':
        return jsonify({'error': 'Already left'}), 400

    db.execute("UPDATE queue SET status = 'left' WHERE id = ?", (entry_id,))
    db.commit()
    recalc_positions(shop_id)
    return jsonify({'message': 'Successfully left the queue'})


# Admin: pauses queue with a reason
@app.route('/api/pause', methods=['POST'])
@require_admin
def pause_queue():
    data = request.get_json()
    shop_id = data.get('shop_id', 1)
    reason = data.get('reason', 'break')

    valid_reasons = ['lunch', 'break', 'prayer', 'busy']
    if reason not in valid_reasons:
        return jsonify({'error': f'Invalid reason. Valid: {", ".join(valid_reasons)}'}), 400

    db = get_db()
    shop = db.execute("SELECT * FROM shops WHERE id = ?", (shop_id,)).fetchone()
    if not shop:
        return jsonify({'error': 'Shop not found'}), 404

    db.execute("UPDATE shops SET is_paused = 1, pause_reason = ? WHERE id = ?", (reason, shop_id))
    db.commit()

    return jsonify({'message': 'Queue paused', 'reason': reason})


# Admin: resumes queue
@app.route('/api/resume', methods=['POST'])
@require_admin
def resume_queue():
    data = request.get_json()
    shop_id = data.get('shop_id', 1)

    db = get_db()
    shop = db.execute("SELECT * FROM shops WHERE id = ?", (shop_id,)).fetchone()
    if not shop:
        return jsonify({'error': 'Shop not found'}), 404

    db.execute("UPDATE shops SET is_paused = 0, pause_reason = NULL WHERE id = ?", (shop_id,))
    db.commit()

    return jsonify({'message': 'Queue resumed'})


# Admin: toggles shop open/closed status
@app.route('/api/toggle-open', methods=['POST'])
@require_admin
def toggle_open():
    data = request.get_json()
    shop_id = data.get('shop_id', 1)
    db = get_db()
    shop = db.execute("SELECT * FROM shops WHERE id = ?", (shop_id,)).fetchone()
    if not shop:
        return jsonify({'error': 'Shop not found'}), 404
    new_status = 0 if shop['is_open'] else 1
    db.execute("UPDATE shops SET is_open = ? WHERE id = ?", (new_status, shop_id))
    db.commit()
    return jsonify({'is_open': bool(new_status), 'message': 'Shop is now ' + ('open' if new_status else 'closed')})


# Public: shop info displayed on portfolio page
@app.route('/api/shop/info', methods=['GET'])
def get_shop_info():
    shop_id = request.args.get('shop_id', 1, type=int)
    db = get_db()
    shop = db.execute("SELECT * FROM shops WHERE id = ?", (shop_id,)).fetchone()
    if not shop:
        return jsonify({'error': 'Shop not found'}), 404
    return jsonify({
        'id': shop['id'],
        'name': shop['name'],
        'is_open': bool(shop['is_open']),
        'is_paused': bool(shop['is_paused']),
        'pause_reason': shop['pause_reason'],
        'avg_haircut_minutes': shop['avg_haircut_minutes'],
        'instagram': shop['instagram'],
        'facebook': shop['facebook'],
        'youtube': shop['youtube'],
        'whatsapp': shop['whatsapp'],
        'phone': shop['phone'],
        'location': shop['location'],
        'working_hours': shop['working_hours'],
        'hero_title': shop['hero_title'],
        'hero_desc': shop['hero_desc'],
        'max_appointments_per_day': int(shop['max_appointments_per_day']) if shop['max_appointments_per_day'] else 30,
        'working_days': shop['working_days'],
        'holidays': shop['holidays'],
        'map_iframe': shop['map_iframe'],
        'email': shop['email'],
        'hero_image': shop['hero_image'],
        'about_image': shop['about_image'],
        'cta_image': shop['cta_image']
    })


# ── CLINIC SCHEDULE ENDPOINTS ──────────────────────────────

# Public: calendar configuration (reads from new schedule tables)
@app.route('/api/shop/calendar-config', methods=['GET'])
def get_calendar_config():
    db = get_db()
    schedule_rows = db.execute("SELECT * FROM clinic_schedule ORDER BY day_of_week").fetchall()
    closures = db.execute("SELECT date FROM clinic_closures ORDER BY date").fetchall()
    settings = db.execute("SELECT * FROM clinic_settings LIMIT 1").fetchone()
    working_days = [r['day_of_week'] for r in schedule_rows if r['enabled']]
    holidays = [r['date'] for r in closures]
    if settings and settings['unlimited_appointments']:
        max_per_day = 999999
    else:
        max_per_day = settings['max_appointments_per_day'] if settings else 20
    schedule_map = {}
    for r in schedule_rows:
        schedule_map[str(r['day_of_week'])] = {
            'enabled': r['enabled'],
            'start_time': r['start_time'],
            'end_time': r['end_time']
        }
    return jsonify({
        'working_days': working_days,
        'holidays': holidays,
        'max_appointments_per_day': max_per_day,
        'schedule_map': schedule_map
    })


# Admin: get full schedule (all 7 days with times)
@app.route('/api/clinic/schedule', methods=['GET'])
@require_admin
def get_clinic_schedule():
    db = get_db()
    rows = db.execute("SELECT * FROM clinic_schedule ORDER BY day_of_week").fetchall()
    return jsonify([dict(r) for r in rows])


# Admin: update full schedule
@app.route('/api/clinic/schedule', methods=['PUT'])
@require_admin
def update_clinic_schedule():
    data = request.get_json()
    if not data or 'days' not in data:
        return jsonify({'error': 'days array is required'}), 400
    db = get_db()
    db.execute("DELETE FROM clinic_schedule")
    for day in data['days']:
        db.execute(
            "INSERT INTO clinic_schedule (day_of_week, enabled, start_time, end_time) VALUES (?, ?, ?, ?)",
            (day['day_of_week'], day.get('enabled', 1), day.get('start_time'), day.get('end_time'))
        )
    db.commit()
    rows = db.execute("SELECT * FROM clinic_schedule ORDER BY day_of_week").fetchall()
    return jsonify([dict(r) for r in rows])


# Admin: get all closures
@app.route('/api/clinic/closures', methods=['GET'])
@require_admin
def get_clinic_closures():
    db = get_db()
    rows = db.execute("SELECT * FROM clinic_closures ORDER BY date").fetchall()
    return jsonify([dict(r) for r in rows])


# Admin: add a closure
@app.route('/api/clinic/closures', methods=['POST'])
@require_admin
def add_clinic_closure():
    data = request.get_json()
    if not data or not data.get('date'):
        return jsonify({'error': 'date is required'}), 400
    db = get_db()
    existing = db.execute("SELECT id FROM clinic_closures WHERE date = ?", (data['date'],)).fetchone()
    if existing:
        return jsonify({'error': 'Closure already exists for this date'}), 400
    db.execute(
        "INSERT INTO clinic_closures (date, reason) VALUES (?, ?)",
        (data['date'], data.get('reason', ''))
    )
    db.commit()
    row = db.execute("SELECT * FROM clinic_closures ORDER BY id DESC LIMIT 1").fetchone()
    return jsonify(dict(row)), 201


# Admin: delete a closure
@app.route('/api/clinic/closures/<int:closure_id>', methods=['DELETE'])
@require_admin
def delete_clinic_closure(closure_id):
    db = get_db()
    db.execute("DELETE FROM clinic_closures WHERE id = ?", (closure_id,))
    db.commit()
    return jsonify({'message': 'Closure deleted'})


# Admin: add closures in batch
@app.route('/api/clinic/closures/batch', methods=['POST'])
@require_admin
def add_closures_batch():
    data = request.get_json()
    dates = data.get('dates', [])
    reason = data.get('reason')
    if not dates:
        return jsonify({'error': 'No dates provided'}), 400
    db = get_db()
    added = []
    for date in dates:
        existing = db.execute("SELECT id FROM clinic_closures WHERE date = ?", (date,)).fetchone()
        if not existing:
            db.execute("INSERT INTO clinic_closures (date, reason) VALUES (?, ?)", (date, reason))
            cid = db.execute("SELECT last_insert_rowid()").fetchone()[0]
            added.append({'id': cid, 'date': date, 'reason': reason})
    db.commit()
    return jsonify(added), 201


# Admin: get settings
@app.route('/api/clinic/settings', methods=['GET'])
@require_admin
def get_clinic_settings():
    db = get_db()
    row = db.execute("SELECT * FROM clinic_settings LIMIT 1").fetchone()
    return jsonify(dict(row) if row else {'max_appointments_per_day': 20, 'unlimited_appointments': 0})


# Admin: update settings
@app.route('/api/clinic/settings', methods=['PUT'])
@require_admin
def update_clinic_settings():
    data = request.get_json()
    if not data:
        return jsonify({'error': 'Request body is required'}), 400
    db = get_db()
    existing = db.execute("SELECT id FROM clinic_settings LIMIT 1").fetchone()
    if existing:
        db.execute(
            "UPDATE clinic_settings SET max_appointments_per_day = ?, unlimited_appointments = ? WHERE id = ?",
            (data.get('max_appointments_per_day', 20), 1 if data.get('unlimited_appointments') else 0, existing['id'])
        )
    else:
        db.execute(
            "INSERT INTO clinic_settings (max_appointments_per_day, unlimited_appointments) VALUES (?, ?)",
            (data.get('max_appointments_per_day', 20), 1 if data.get('unlimited_appointments') else 0)
        )
    db.commit()
    row = db.execute("SELECT * FROM clinic_settings LIMIT 1").fetchone()
    return jsonify(dict(row))


# Public: get appointment counts for a month (for calendar fullness display)
@app.route('/api/appointments/monthly', methods=['GET'])
def get_monthly_counts():
    shop_id = request.args.get('shop_id', 1, type=int)
    year = request.args.get('year', type=int)
    month = request.args.get('month', type=int)
    if not year or not month:
        return jsonify({'error': 'year and month are required'}), 400
    if month < 1 or month > 12:
        return jsonify({'error': 'month must be 1-12'}), 400
    prefix = f'{year:04d}-{month:02d}'
    db = get_db()
    rows = db.execute(
        "SELECT appointment_date, COUNT(*) as cnt FROM appointments WHERE shop_id = ? AND appointment_date LIKE ? AND status != 'cancelled' GROUP BY appointment_date",
        (shop_id, f'{prefix}%')
    ).fetchall()
    counts = {}
    for r in rows:
        counts[r['appointment_date']] = r['cnt']
    return jsonify(counts)
@app.route('/api/appointments', methods=['POST'])
def create_appointment():
    data = request.get_json()
    if not data:
        return jsonify({'error': 'Request body is required'}), 400
    customer_name = data.get('customer_name', '').strip()
    phone = data.get('phone', '').strip()
    appointment_date = data.get('appointment_date', '').strip()
    shop_id = data.get('shop_id', 1)
    err = validate_string(customer_name, 'customer_name', 1, 100)
    if err:
        return jsonify({'error': err}), 400
    err = validate_string(phone, 'phone', 1, 50)
    if err:
        return jsonify({'error': err}), 400
    err = validate_string(appointment_date, 'appointment_date', 1, 20)
    if err:
        return jsonify({'error': err}), 400
    try:
        dt = datetime.strptime(appointment_date, '%Y-%m-%d')
        if dt.date() < datetime.utcnow().date():
            return jsonify({'error': 'Appointment date cannot be in the past'}), 400
    except ValueError:
        return jsonify({'error': 'Invalid date format. Use YYYY-MM-DD'}), 400
    db = get_db()
    # Validate against clinic schedule and closures
    closure = db.execute("SELECT id FROM clinic_closures WHERE date = ?", (appointment_date,)).fetchone()
    if closure:
        return jsonify({'error': 'Clinic is closed on this date'}), 400
    day_of_week = dt.weekday()
    day_of_week = (day_of_week + 1) % 7
    sched = db.execute(
        "SELECT enabled FROM clinic_schedule WHERE day_of_week = ?", (day_of_week,)
    ).fetchone()
    if not sched or not sched['enabled']:
        return jsonify({'error': 'Clinic is closed on this day of the week'}), 400
    # If booking for today, check if clinic has already closed
    now_local = datetime.now()
    if dt.date() == now_local.date():
        sched_today = db.execute(
            "SELECT end_time FROM clinic_schedule WHERE day_of_week = ?", (day_of_week,)
        ).fetchone()
        if sched_today and sched_today['end_time']:
            end_h, end_m = map(int, sched_today['end_time'].split(':'))
            if now_local.hour > end_h or (now_local.hour == end_h and now_local.minute >= end_m):
                return jsonify({'error': 'The clinic is closed for today. Please select another date.'}), 400
    shop = db.execute("SELECT * FROM shops WHERE id = ?", (shop_id,)).fetchone()
    if not shop:
        return jsonify({'error': 'Shop not found'}), 404
    settings = db.execute("SELECT * FROM clinic_settings LIMIT 1").fetchone()
    if settings and not settings['unlimited_appointments']:
        max_per_day = settings['max_appointments_per_day']
        count = db.execute(
            "SELECT COUNT(*) as cnt FROM appointments WHERE shop_id = ? AND appointment_date = ? AND status != 'cancelled'",
            (shop_id, appointment_date)
        ).fetchone()['cnt']
        if count >= max_per_day:
            return jsonify({'error': 'This day is fully booked. Please select another date.'}), 400
    cur = db.execute(
        "INSERT INTO appointments (shop_id, customer_name, phone, appointment_date, status) VALUES (?, ?, ?, ?, 'scheduled')",
        (shop_id, customer_name, phone, appointment_date)
    )
    db.commit()
    entry = db.execute("SELECT * FROM appointments WHERE id = ?", (cur.lastrowid,)).fetchone()
    return jsonify({
        'id': entry['id'],
        'customer_name': entry['customer_name'],
        'phone': entry['phone'],
        'appointment_date': entry['appointment_date'],
        'status': entry['status'],
        'created_at': entry['created_at']
    }), 201


# Public: get appointments for a specific date
@app.route('/api/appointments/date/<date>', methods=['GET'])
def get_appointments_by_date(date):
    shop_id = request.args.get('shop_id', 1, type=int)
    db = get_db()
    rows = db.execute(
        "SELECT a.*, q.queue_number AS day_position FROM appointments a LEFT JOIN queue q ON q.appointment_id = a.id AND q.id = (SELECT MAX(id) FROM queue WHERE appointment_id = a.id) WHERE a.shop_id = ? AND a.appointment_date = ? ORDER BY a.created_at",
        (shop_id, date)
    ).fetchall()
    # Compute day_position for scheduled appointments not yet in queue
    result = []
    for idx, r in enumerate(rows):
        pos = r['day_position'] if r['day_position'] else idx + 1
        result.append({
            'id': r['id'],
            'customer_name': r['customer_name'],
            'phone': r['phone'],
            'appointment_date': r['appointment_date'],
            'status': r['status'],
            'created_at': r['created_at'],
            'day_position': pos
        })
    return jsonify(result)


# Admin: get appointments by date (defaults to today)
@app.route('/api/appointments/today', methods=['GET'])
@require_admin
def get_today_appointments():
    shop_id = request.args.get('shop_id', 1, type=int)
    date = request.args.get('date') or datetime.utcnow().strftime('%Y-%m-%d')
    db = get_db()
    rows = db.execute(
        "SELECT a.*, q.queue_number AS day_position FROM appointments a LEFT JOIN queue q ON q.appointment_id = a.id AND q.id = (SELECT MAX(id) FROM queue WHERE appointment_id = a.id) WHERE a.shop_id = ? AND a.appointment_date = ? ORDER BY a.created_at",
        (shop_id, date)
    ).fetchall()
    result = []
    for idx, r in enumerate(rows):
        pos = r['day_position'] if r['day_position'] else idx + 1
        result.append({
            'id': r['id'],
            'customer_name': r['customer_name'],
            'phone': r['phone'],
            'appointment_date': r['appointment_date'],
            'status': r['status'],
            'created_at': r['created_at'],
            'day_position': pos
        })
    return jsonify(result)


# Admin: check in a scheduled appointment → moves to queue
@app.route('/api/appointments/cancel', methods=['POST'])
@require_admin
def cancel_appointment():
    data = request.get_json()
    if not data:
        return jsonify({'error': 'Request body is required'}), 400
    appointment_id = data.get('appointment_id')
    shop_id = data.get('shop_id', 1)
    if not appointment_id:
        return jsonify({'error': 'appointment_id is required'}), 400
    db = get_db()
    appointment = db.execute(
        "SELECT * FROM appointments WHERE id = ? AND shop_id = ?",
        (appointment_id, shop_id)
    ).fetchone()
    if not appointment:
        return jsonify({'error': 'Appointment not found'}), 404
    if appointment['status'] == 'completed':
        return jsonify({'error': 'Cannot cancel a completed appointment'}), 400
    if appointment['status'] == 'cancelled':
        return jsonify({'error': 'Appointment is already cancelled'}), 400
    db.execute("UPDATE appointments SET status = 'cancelled' WHERE id = ?", (appointment_id,))
    db.commit()
    return jsonify({'message': 'Appointment cancelled successfully'})


@app.route('/api/appointments/checkin', methods=['POST'])
@require_admin
def checkin_appointment():
    data = request.get_json()
    if not data:
        return jsonify({'error': 'Request body is required'}), 400
    appointment_id = data.get('appointment_id')
    shop_id = data.get('shop_id', 1)
    if not appointment_id:
        return jsonify({'error': 'appointment_id is required'}), 400
    db = get_db()
    appointment = db.execute(
        "SELECT * FROM appointments WHERE id = ? AND shop_id = ?",
        (appointment_id, shop_id)
    ).fetchone()
    if not appointment:
        return jsonify({'error': 'Appointment not found'}), 404
    if appointment['status'] != 'scheduled':
        return jsonify({'error': f'Appointment status is "{appointment["status"]}", cannot check in'}), 400
    db.execute("UPDATE appointments SET status = 'checked_in' WHERE id = ?", (appointment_id,))
    appt_date = appointment['appointment_date']
    new_number = next_queue_number_for_date(db, shop_id, appt_date)
    row = db.execute(
        "SELECT COALESCE(MAX(position), 0) as max_pos FROM queue WHERE shop_id = ? AND status IN ('waiting', 'current')",
        (shop_id,)
    ).fetchone()
    new_pos = row['max_pos'] + 1
    db.execute(
        "INSERT INTO queue (shop_id, customer_name, queue_number, position, status, appointment_id, appointment_date) VALUES (?, ?, ?, ?, 'waiting', ?, ?)",
        (shop_id, appointment['customer_name'], new_number, new_pos, appointment_id, appt_date)
    )
    db.commit()
    recalc_positions(shop_id)
    return jsonify({
        'message': 'Patient checked in and added to queue',
        'queue_number': new_number,
        'customer_name': appointment['customer_name']
    })


# Admin: get appointment counts for dashboard
@app.route('/api/appointments/counts', methods=['GET'])
@require_admin
def get_appointment_counts():
    shop_id = request.args.get('shop_id', 1, type=int)
    today = datetime.utcnow().strftime('%Y-%m-%d')
    db = get_db()
    counts = db.execute(
        "SELECT status, COUNT(*) as cnt FROM appointments WHERE shop_id = ? AND appointment_date = ? GROUP BY status",
        (shop_id, today)
    ).fetchall()
    result = {'scheduled': 0, 'checked_in': 0, 'completed': 0, 'cancelled': 0, 'no_show': 0, 'total': 0}
    for r in counts:
        result[r['status']] = r['cnt']
    result['total'] = sum(result.values())
    return jsonify(result)


# Public: look up appointment by phone number (most recent)
@app.route('/api/appointments/lookup', methods=['GET'])
def lookup_appointment():
    phone = request.args.get('phone', '').strip()
    if not phone:
        return jsonify({'error': 'Phone number is required'}), 400
    shop_id = request.args.get('shop_id', 1, type=int)
    db = get_db()
    rows = db.execute(
        "SELECT * FROM appointments WHERE shop_id = ? AND phone = ? ORDER BY created_at DESC",
        (shop_id, phone)
    ).fetchall()
    if not rows:
        return jsonify({'error': 'No appointment found for this phone number'}), 404
    # Pick the latest relevant appointment as current (first non-completed, else latest)
    active = [r for r in rows if r['status'] in ('scheduled', 'checked_in')]
    current_row = active[0] if active else rows[0]
    history = [r for r in rows if r['id'] != current_row['id'] and r['status'] == 'completed']

    # Compute day_position for current appointment
    current_day_pos = None
    if current_row['status'] == 'checked_in':
        qe = db.execute(
            "SELECT queue_number FROM queue WHERE appointment_id = ? AND shop_id = ? ORDER BY created_at DESC LIMIT 1",
            (current_row['id'], shop_id)
        ).fetchone()
        if qe:
            current_day_pos = qe['queue_number']
    if current_day_pos is None:
        rows_before = db.execute(
            "SELECT COUNT(*) AS cnt FROM appointments WHERE shop_id = ? AND appointment_date = ? AND created_at < ?",
            (shop_id, current_row['appointment_date'], current_row['created_at'])
        ).fetchone()
        current_day_pos = (rows_before['cnt'] if rows_before else 0) + 1

    return jsonify({
        'current': {
            'id': current_row['id'],
            'customer_name': current_row['customer_name'],
            'phone': current_row['phone'],
            'appointment_date': current_row['appointment_date'],
            'status': current_row['status'],
            'created_at': current_row['created_at'],
            'day_position': current_day_pos
        },
        'history': [{
            'id': r['id'],
            'customer_name': r['customer_name'],
            'phone': r['phone'],
            'appointment_date': r['appointment_date'],
            'status': r['status'],
            'created_at': r['created_at']
        } for r in history]
    })


# Public: track appointment by id (includes queue status if checked in)
@app.route('/api/appointments/<int:appointment_id>/track', methods=['GET'])
def track_appointment(appointment_id):
    shop_id = request.args.get('shop_id', 1, type=int)
    db = get_db()
    appointment = db.execute(
        "SELECT * FROM appointments WHERE id = ? AND shop_id = ?",
        (appointment_id, shop_id)
    ).fetchone()
    if not appointment:
        return jsonify({'error': 'Appointment not found'}), 404
    # Find linked queue entry
    queue_entry = db.execute(
        "SELECT * FROM queue WHERE appointment_id = ? AND shop_id = ? ORDER BY created_at DESC LIMIT 1",
        (appointment_id, shop_id)
    ).fetchone()
    # Get current queue info
    now = datetime.utcnow()
    active = db.execute(
        "SELECT * FROM queue WHERE shop_id = ? AND status IN ('waiting', 'current') ORDER BY position",
        (shop_id,)
    ).fetchall()
    queue_list = []
    wait_time = 0
    current_serving = None
    shop = db.execute("SELECT * FROM shops WHERE id = ?", (shop_id,)).fetchone()
    avg = shop['avg_haircut_minutes'] if shop else 20
    for i, e in enumerate(active):
        entry = {
            'id': e['id'],
            'queue_number': e['queue_number'],
            'customer_name': e['customer_name'],
            'position': e['position'],
            'status': e['status'],
            'estimated_wait_minutes': None,
        }
        if e['status'] == 'current':
            current_serving = entry
            created = datetime.strptime(e['created_at'], '%Y-%m-%d %H:%M:%S')
            elapsed = (now - created).total_seconds() / 60
            wait_time = max(0, avg - elapsed if elapsed < avg else 2)
            entry['estimated_wait_minutes'] = round(wait_time, 1)
        queue_list.append(entry)
    for entry in queue_list:
        if entry['status'] == 'waiting':
            est = wait_time + (entry['position'] - 1) * avg
            entry['estimated_wait_minutes'] = round(est, 1)
    # Patient's queue info
    patient_queue = None
    if queue_entry:
        queued = db.execute(
            "SELECT * FROM queue WHERE id = ? AND shop_id = ?",
            (queue_entry['id'], shop_id)
        ).fetchone()
        if queued:
            pos = queued['position']
            est = 0
            if pos > 1:
                est = wait_time + (pos - 1) * avg
            elif pos == 1:
                est = max(0, wait_time)
            patient_queue = {
                'id': queued['id'],
                'queue_number': queued['queue_number'],
                'position': pos,
                'status': queued['status'],
                'estimated_wait_minutes': round(est, 1),
                'patients_ahead': max(0, pos - 1)
            }
    # Compute per-date position for the appointment
    day_position = None
    if queue_entry:
        day_position = queue_entry['queue_number']
    if not day_position:
        rows_before = db.execute(
            "SELECT COUNT(*) AS cnt FROM appointments WHERE shop_id = ? AND appointment_date = ? AND created_at < ?",
            (shop_id, appointment['appointment_date'], appointment['created_at'])
        ).fetchone()
        day_position = (rows_before['cnt'] if rows_before else 0) + 1

    return jsonify({
        'appointment': {
            'id': appointment['id'],
            'customer_name': appointment['customer_name'],
            'phone': appointment['phone'],
            'appointment_date': appointment['appointment_date'],
            'status': appointment['status'],
            'created_at': appointment['created_at'],
            'day_position': day_position
        },
        'queue': queue_list,
        'current_serving': current_serving,
        'patient_queue': patient_queue
    })


# Admin: detailed analytics (sensitive business data)
@app.route('/api/stats', methods=['GET'])
@require_admin
def get_stats():
    shop_id = request.args.get('shop_id', 1, type=int)
    period = request.args.get('period', 'day')

    db = get_db()
    shop = db.execute("SELECT * FROM shops WHERE id = ?", (shop_id,)).fetchone()
    if not shop:
        return jsonify({'error': 'Shop not found'}), 404

    if period == 'day':
        date_filter = "DATE(created_at) = DATE('now')"
    elif period == 'week':
        date_filter = "created_at >= datetime('now', '-7 days')"
    elif period == 'month':
        date_filter = "strftime('%Y-%m', created_at) = strftime('%Y-%m', 'now')"
    elif period == 'year':
        date_filter = "strftime('%Y', created_at) = strftime('%Y', 'now')"
    else:
        return jsonify({'error': 'Invalid period. Use: day, week, month, year'}), 400

    rows = db.execute(
        f"SELECT status, COUNT(*) as cnt FROM queue WHERE shop_id = ? AND {date_filter} GROUP BY status",
        (shop_id,)
    ).fetchall()

    stats = {'completed': 0, 'skipped': 0, 'waiting': 0, 'current': 0, 'total': 0}
    for r in rows:
        stats[r['status']] = r['cnt']
    stats['total'] = stats['completed'] + stats['skipped'] + stats['waiting'] + stats['current']

    period_label = {'day': "DATE(created_at)", 'week': "DATE(created_at)", 'month': "DATE(created_at)", 'year': "strftime('%Y-%m', created_at)"}
    group_key = period_label.get(period, "DATE(created_at)")
    group_label = 'date' if period in ('day', 'week', 'month') else 'month'

    detail = db.execute(
        f"SELECT {group_key} as period, status, COUNT(*) as cnt FROM queue WHERE shop_id = ? AND {date_filter} GROUP BY period, status ORDER BY period",
        (shop_id,)
    ).fetchall()

    detail_map = {}
    for r in detail:
        p = r['period']
        if p not in detail_map:
            detail_map[p] = {group_label: p, 'completed': 0, 'skipped': 0, 'cancelled': 0, 'total': 0}
        if r['status'] in detail_map[p]:
            detail_map[p][r['status']] = r['cnt']
        detail_map[p]['total'] += r['cnt']

    stats['breakdown'] = sorted(detail_map.values(), key=lambda x: x[group_label])

    trend_filter = "created_at >= datetime('now', '-30 days')"
    trend_data = db.execute(
        f"SELECT DATE(created_at) as date, status, COUNT(*) as cnt FROM queue WHERE shop_id = ? AND {trend_filter} GROUP BY date, status ORDER BY date",
        (shop_id,)
    ).fetchall()
    trend_map = {}
    for r in trend_data:
        d = r['date']
        if d not in trend_map:
            trend_map[d] = {'date': d, 'completed': 0, 'skipped': 0, 'cancelled': 0, 'total': 0}
        if r['status'] in trend_map[d]:
            trend_map[d][r['status']] = r['cnt']
        trend_map[d]['total'] += r['cnt']
    stats['trend'] = sorted(trend_map.values(), key=lambda x: x['date'])

    # Cancelled appointments breakdown
    if period == 'day':
        appt_filter = "appointment_date = date('now')"
    elif period == 'week':
        appt_filter = "appointment_date >= date('now', '-7 days')"
    elif period == 'month':
        appt_filter = "strftime('%Y-%m', appointment_date) = strftime('%Y-%m', 'now')"
    elif period == 'year':
        appt_filter = "strftime('%Y', appointment_date) = strftime('%Y', 'now')"

    cancelled_breakdown = db.execute(
        f"SELECT {group_key} as period, COUNT(*) as cnt FROM appointments WHERE shop_id = ? AND status = 'cancelled' AND {appt_filter} GROUP BY period ORDER BY period",
        (shop_id,)
    ).fetchall()
    for r in cancelled_breakdown:
        p = r['period']
        for b in stats['breakdown']:
            if b[group_label] == p:
                b['cancelled'] = r['cnt']
                break

    cancelled_trend = db.execute(
        "SELECT appointment_date as date, COUNT(*) as cnt FROM appointments WHERE shop_id = ? AND status = 'cancelled' AND appointment_date >= date('now', '-30 days') GROUP BY appointment_date ORDER BY appointment_date",
        (shop_id,)
    ).fetchall()
    for r in cancelled_trend:
        d = r['date']
        for t in stats['trend']:
            if t['date'] == d:
                t['cancelled'] = r['cnt']
                break

    cancelled_total = db.execute(
        f"SELECT COUNT(*) as cnt FROM appointments WHERE shop_id = ? AND status = 'cancelled' AND {appt_filter}",
        (shop_id,)
    ).fetchone()
    stats['cancelled_appointments'] = cancelled_total['cnt'] if cancelled_total else 0

    return jsonify(stats)


# Admin: updates shop settings (already protected)
@app.route('/api/shop/update', methods=['POST'])
@require_admin
def update_shop():
    data = request.get_json()
    if not data:
        return jsonify({'error': 'Request body is required'}), 400
    shop_id = data.get('shop_id', 1)

    allowed = ['name', 'instagram', 'facebook', 'youtube', 'whatsapp', 'phone', 'location', 'working_hours', 'hero_title', 'hero_desc', 'avg_haircut_minutes', 'map_iframe', 'email', 'hero_image', 'about_image', 'cta_image']
    db = get_db()
    shop = db.execute("SELECT * FROM shops WHERE id = ?", (shop_id,)).fetchone()
    if not shop:
        return jsonify({'error': 'Shop not found'}), 404

    validations = {
        'name': ('Shop name', 1, 100),
        'instagram': ('Instagram URL', 0, 200),
        'facebook': ('Facebook URL', 0, 200),
        'youtube': ('YouTube URL', 0, 200),
        'whatsapp': ('WhatsApp URL', 0, 200),
        'phone': ('Phone number', 0, 50),
        'location': ('Location', 0, 300),
        'working_hours': ('Working hours', 0, 200),
        'hero_title': ('Hero title', 0, 200),
        'hero_desc': ('Hero description', 0, 500),
        'email': ('Email', 0, 200),
    }

    for key in allowed:
        if key not in data:
            continue
        val = data[key]
        if key == 'avg_haircut_minutes':
            err = validate_int(val, 'Average haircut time', 5, 120)
            if err:
                return jsonify({'error': err}), 400
            db.execute("UPDATE shops SET avg_haircut_minutes = ? WHERE id = ?", (val, shop_id))
        elif key in validations:
            label, min_l, max_l = validations[key]
            err = validate_string(val, label, min_l, max_l)
            if err:
                return jsonify({'error': err}), 400
            db.execute(f"UPDATE shops SET {key} = ? WHERE id = ?", (val.strip(), shop_id))
        else:
            db.execute(f"UPDATE shops SET {key} = ? WHERE id = ?", (val.strip(), shop_id))

    db.commit()
    return jsonify({'message': 'Shop updated successfully'})


# ── PORTFOLIO DOCTORS ─────────────────────────────────


@app.route('/api/doctors', methods=['GET'])
def get_doctors():
    db = get_db()
    rows = db.execute("SELECT * FROM doctors ORDER BY sort_order").fetchall()
    return jsonify([dict(r) for r in rows])


@app.route('/api/doctors', methods=['POST'])
@require_admin
def add_doctor():
    data = request.get_json()
    if not data:
        return jsonify({'error': 'Request body is required'}), 400
    for f in ['name_ar', 'name_fr', 'role_ar', 'role_fr', 'exp_ar', 'exp_fr', 'desc_ar', 'desc_fr']:
        if not data.get(f):
            return jsonify({'error': f'{f} is required'}), 400
    db = get_db()
    cur = db.execute(
        "INSERT INTO doctors (name_ar, name_fr, role_ar, role_fr, image, exp_ar, exp_fr, desc_ar, desc_fr, sort_order) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (data['name_ar'], data['name_fr'], data['role_ar'], data['role_fr'],
         data.get('image', ''), data['exp_ar'], data['exp_fr'],
         data['desc_ar'], data['desc_fr'], data.get('sort_order', 0))
    )
    db.commit()
    return jsonify({'id': cur.lastrowid}), 201


@app.route('/api/doctors/<int:doc_id>', methods=['PUT'])
@require_admin
def update_doctor(doc_id):
    data = request.get_json()
    if not data:
        return jsonify({'error': 'Request body is required'}), 400
    db = get_db()
    existing = db.execute("SELECT id FROM doctors WHERE id = ?", (doc_id,)).fetchone()
    if not existing:
        return jsonify({'error': 'Doctor not found'}), 404
    fields = ['name_ar', 'name_fr', 'role_ar', 'role_fr', 'image', 'exp_ar', 'exp_fr', 'desc_ar', 'desc_fr', 'sort_order']
    sets = ', '.join(f'{f} = ?' for f in fields if f in data)
    vals = [data[f] for f in fields if f in data]
    if sets:
        db.execute(f"UPDATE doctors SET {sets} WHERE id = ?", (*vals, doc_id))
        db.commit()
    return jsonify({'message': 'Doctor updated'})


@app.route('/api/doctors/<int:doc_id>', methods=['DELETE'])
@require_admin
def delete_doctor(doc_id):
    db = get_db()
    db.execute("DELETE FROM doctors WHERE id = ?", (doc_id,))
    db.commit()
    return jsonify({'message': 'Doctor deleted'})


# ── PORTFOLIO GALLERY ─────────────────────────────────


@app.route('/api/gallery', methods=['GET'])
def get_gallery():
    db = get_db()
    rows = db.execute("SELECT * FROM gallery_images ORDER BY sort_order").fetchall()
    return jsonify([dict(r) for r in rows])


@app.route('/api/gallery', methods=['POST'])
@require_admin
def add_gallery_image():
    data = request.get_json()
    if not data or not data.get('image_url'):
        return jsonify({'error': 'image_url is required'}), 400
    db = get_db()
    cur = db.execute("INSERT INTO gallery_images (image_url, sort_order) VALUES (?, ?)",
                     (data['image_url'], data.get('sort_order', 0)))
    db.commit()
    return jsonify({'id': cur.lastrowid}), 201


@app.route('/api/gallery/<int:img_id>', methods=['DELETE'])
@require_admin
def delete_gallery_image(img_id):
    db = get_db()
    db.execute("DELETE FROM gallery_images WHERE id = ?", (img_id,))
    db.commit()
    return jsonify({'message': 'Gallery image deleted'})


# Admin: dashboard data (sensitive operational data)
@app.route('/api/dashboard', methods=['GET'])
@require_admin
def get_dashboard():
    shop_id = request.args.get('shop_id', 1, type=int)

    db = get_db()
    shop = db.execute("SELECT * FROM shops WHERE id = ?", (shop_id,)).fetchone()
    if not shop:
        return jsonify({'error': 'Shop not found'}), 404

    stats = db.execute("""
        SELECT status, COUNT(*) as count FROM queue
        WHERE shop_id = ? AND DATE(created_at) = DATE('now')
        GROUP BY status
    """, (shop_id,)).fetchall()

    stat_map = {'completed': 0, 'skipped': 0, 'left': 0, 'waiting': 0, 'current': 0}
    for s in stats:
        stat_map[s['status']] = s['count']

    current = db.execute(
        "SELECT * FROM queue WHERE shop_id = ? AND status = 'current' LIMIT 1",
        (shop_id,)
    ).fetchone()

    waiting = db.execute(
        "SELECT * FROM queue WHERE shop_id = ? AND status = 'waiting' ORDER BY position LIMIT 5",
        (shop_id,)
    ).fetchall()

    return jsonify({
        'shop': {
            'id': shop['id'],
            'name': shop['name'],
            'is_open': bool(shop['is_open']),
            'is_paused': bool(shop['is_paused']),
            'pause_reason': shop['pause_reason'],
            'avg_haircut_minutes': shop['avg_haircut_minutes'],
            'instagram': shop['instagram'],
            'facebook': shop['facebook'],
            'youtube': shop['youtube'],
            'whatsapp': shop['whatsapp'],
            'phone': shop['phone'],
            'location': shop['location'],
            'working_hours': shop['working_hours'],
            'hero_title': shop['hero_title'],
            'hero_desc': shop['hero_desc']
        },
        'current_customer': {
            'id': current['id'],
            'customer_name': current['customer_name'],
            'queue_number': current['queue_number'],
            'position': current['position']
        } if current else None,
        'next_customers': [{
            'id': e['id'],
            'customer_name': e['customer_name'],
            'queue_number': e['queue_number'],
            'position': e['position']
        } for e in waiting],
        'stats': {
            'completed_today': stat_map['completed'],
            'skipped_today': stat_map['skipped'],
            'left_today': stat_map['left'],
            'waiting_now': stat_map['waiting'],
            'total_served_today': stat_map['completed'] + stat_map['skipped'],
            'avg_service_time': shop['avg_haircut_minutes']
        }
    })


# Ensure DB is initialized on every request
@app.before_request
def ensure_db():
    init_db()
    if request.path.startswith('/api/'):
        auto_checkin_today(1)
    if request.method == 'OPTIONS':
        return jsonify({}), 200


@app.route('/')
def index():
    return send_from_directory(CLIENT_DIR, 'index.html')


@app.route('/assets/<path:filename>')
def serve_client_assets(filename):
    file_path = os.path.join(CLIENT_DIR, 'assets', filename)
    if os.path.exists(file_path) and os.path.isfile(file_path):
        return send_from_directory(os.path.join(CLIENT_DIR, 'assets'), filename)
    return jsonify({"success": False, "message": "Not found"}), 404


@app.route('/<path:subpath>')
def serve_client_static(subpath):
    if subpath.startswith('api/'):
        return jsonify({"success": False, "message": "Not found"}), 404
    if subpath.startswith('icons/') or subpath in ('manifest.json',):
        file_path = os.path.join(CLIENT_DIR, subpath)
        if os.path.exists(file_path) and os.path.isfile(file_path):
            return send_from_directory(CLIENT_DIR, subpath)
    return send_from_directory(CLIENT_DIR, 'index.html')


# if __name__ == '__main__':
#     init_db()

#     app.run(port=5000)
