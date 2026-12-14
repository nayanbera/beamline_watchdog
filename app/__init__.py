import os
import logging
from flask import Flask
from flask_sqlalchemy import SQLAlchemy
from flask_login import LoginManager
from flask_wtf.csrf import CSRFProtect
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(name)s: %(message)s'
)

db = SQLAlchemy()
login_manager = LoginManager()
login_manager.login_view = 'admin.login'
login_manager.login_message = 'Please log in to access the admin panel.'
login_manager.login_message_category = 'warning'
csrf = CSRFProtect()
limiter = Limiter(key_func=get_remote_address, default_limits=[])


def create_app():
    app = Flask(__name__)

    from config import Config
    app.config.from_object(Config)

    os.makedirs(os.path.dirname(
        app.config['SQLALCHEMY_DATABASE_URI'].replace('sqlite:///', '')
    ), exist_ok=True)

    db.init_app(app)
    login_manager.init_app(app)
    csrf.init_app(app)
    limiter.init_app(app)

    from config import Config
    Config.warn_if_insecure()

    with app.app_context():
        from . import models  # noqa: F401
        from . import auth    # noqa: F401  registers user_loader
        db.create_all()
        _run_migrations()
        _initialize_defaults()

    from .routes.dashboard import dashboard_bp
    from .routes.admin import admin_bp
    from .routes.public import public_bp
    app.register_blueprint(dashboard_bp)
    app.register_blueprint(admin_bp, url_prefix='/admin')
    app.register_blueprint(public_bp)

    apply_epics_env(app)

    from .watchdog import start_watchdog
    start_watchdog(app)

    _register_template_globals(app)

    return app


def format_bytes(n):
    """Human-readable size, e.g. '12.3 MB' (binary units)."""
    if n is None:
        return '—'
    n = float(n)
    for unit in ('B', 'KB', 'MB', 'GB', 'TB'):
        if abs(n) < 1024 or unit == 'TB':
            return f'{n:.0f} {unit}' if unit == 'B' else f'{n:.1f} {unit}'
        n /= 1024


def format_memory(used, total=None):
    """'123.4 MB (45%)' from used/total bytes; '—' if unknown."""
    if used is None:
        return '—'
    text = format_bytes(used)
    if total:
        text += f' ({used / total * 100:.0f}%)'
    return text


def format_duration(since):
    """Human-readable time elapsed since a naive-UTC datetime, e.g. '3d 4h', '2h 15m', '45s'."""
    from datetime import datetime
    if since is None:
        return '—'
    secs = max(int((datetime.utcnow() - since).total_seconds()), 0)
    days, rem = divmod(secs, 86400)
    hours, rem = divmod(rem, 3600)
    mins, secs = divmod(rem, 60)
    if days:
        return f'{days}d {hours}h'
    if hours:
        return f'{hours}h {mins}m'
    if mins:
        return f'{mins}m {secs}s'
    return f'{secs}s'


def _register_template_globals(app):
    _STATUS_BADGE = {
        'OK':           'bg-success',
        'ALARM':        'bg-danger',
        'DISCONNECTED': 'bg-warning text-dark',
        'ERROR':        'bg-warning text-dark',
        'UNKNOWN':      'bg-secondary',
        # soft/hard IOC states
        'RUNNING':      'bg-success',
        'STOPPED':      'bg-danger',
        'HUNG':         'bg-danger',
        'UNREACHABLE':  'bg-warning text-dark',
        # server health
        'WARN':         'bg-warning text-dark',
        'CRIT':         'bg-danger',
    }

    @app.template_global()
    def status_badge(status):
        return _STATUS_BADGE.get(status, 'bg-secondary')

    @app.template_filter('duration')
    def duration_filter(dt):
        return format_duration(dt)

    @app.template_filter('memory')
    def memory_filter(used, total=None):
        return format_memory(used, total)

    @app.template_filter('fromjson')
    def fromjson_filter(s):
        import json as _json
        try:
            return _json.loads(s) if s else {}
        except Exception:
            return {}

    @app.context_processor
    def inject_globals():
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
        from .models import SystemConfig

        cfg = {r.key: r.value for r in SystemConfig.query.all()}
        site_name = cfg.get('site_name') or 'EPICS PV Watchdog'
        tz_name = cfg.get('timezone') or 'UTC'

        try:
            tz = ZoneInfo(tz_name)
        except (ZoneInfoNotFoundError, KeyError):
            tz = ZoneInfo('UTC')
            tz_name = 'UTC'

        def localdt(dt, fmt='%Y-%m-%d %H:%M:%S'):
            if dt is None:
                return '—'
            return dt.replace(tzinfo=ZoneInfo('UTC')).astimezone(tz).strftime(fmt)

        return {'site_name': site_name, 'tz_name': tz_name, 'localdt': localdt}


def _run_migrations():
    """Add new columns to existing tables so upgrades don't require dropping the database."""
    from sqlalchemy import text
    with db.engine.connect() as conn:
        result = conn.execute(text("PRAGMA table_info(process_monitors)"))
        existing = {row[1] for row in result}
        for col in ('start_command', 'stop_command', 'working_dir'):
            if col not in existing:
                conn.execute(text(f'ALTER TABLE process_monitors ADD COLUMN {col} TEXT'))
        for col, typedef in [
            ('status_since',    'DATETIME'),
            ('auto_enable',     'INTEGER DEFAULT 0'),
            ('auto_enabled_at', 'DATETIME'),
        ]:
            if col not in existing:
                conn.execute(text(f'ALTER TABLE process_monitors ADD COLUMN {col} {typedef}'))

        result = conn.execute(text("PRAGMA table_info(pv_monitors)"))
        existing = {row[1] for row in result}
        for col, typedef in [
            ('notify_on_disconnect',    'INTEGER DEFAULT 0'),
            ('last_notified_disconnect','DATETIME'),
            ('category_id',             'INTEGER REFERENCES categories(id)'),
            ('auto_enable',             'INTEGER DEFAULT 0'),
            ('auto_enabled_at',         'DATETIME'),
            ('condition_clear_value',   'FLOAT'),
            ('alarm_delay',             'INTEGER DEFAULT 0'),
            ('clear_delay',             'INTEGER DEFAULT 0'),
            ('pending_since',           'DATETIME'),
            ('roc_enabled',             'INTEGER DEFAULT 0'),
            ('roc_window',              'INTEGER'),
            ('roc_threshold',           'FLOAT'),
            ('roc_direction',           "TEXT DEFAULT 'either'"),
            ('roc_unit',                "TEXT DEFAULT 'abs'"),
            ('roc_alarm',               'INTEGER DEFAULT 0'),
            ('roc_detail',              'TEXT'),
            ('roc_text',                'TEXT'),
            ('confirm_delay',           'INTEGER'),
            ('disc_since',              'DATETIME'),
        ]:
            if col not in existing:
                conn.execute(text(f'ALTER TABLE pv_monitors ADD COLUMN {col} {typedef}'))

        result = conn.execute(text("PRAGMA table_info(process_monitors)"))
        existing = {row[1] for row in result}
        if 'category_id' not in existing:
            conn.execute(text('ALTER TABLE process_monitors ADD COLUMN category_id INTEGER REFERENCES categories(id)'))

        result = conn.execute(text("PRAGMA table_info(soft_iocs)"))
        existing = {row[1] for row in result}
        if existing:   # table already created by an earlier version
            for col, typedef in [
                ('ioc_type',       "TEXT DEFAULT 'soft'"),
                ('stats_prefix',   'TEXT'),
                ('hb_timeout',     'INTEGER DEFAULT 30'),
                ('hb_value',       'FLOAT'),
                ('hb_changed_at',  'DATETIME'),
                ('hb_bad_since',   'DATETIME'),
                ('ioc_uptime',     'TEXT'),
                ('ioc_started',    'TEXT'),
                ('ioc_cpu',        'FLOAT'),
                ('last_restart',   'DATETIME'),
                ('procserv_port',  'INTEGER'),
                ('autostart',      'INTEGER DEFAULT 0'),
                ('ssh_legacy',     'INTEGER DEFAULT 0'),
                ('user_stopped',   'INTEGER DEFAULT 0'),
                ('ioc_mem_used',   'FLOAT'),
                ('ioc_mem_total',  'FLOAT'),
            ]:
                if col not in existing:
                    conn.execute(text(f'ALTER TABLE soft_iocs ADD COLUMN {col} {typedef}'))

        for table, cols in (('process_monitors', (('confirm_delay', 'INTEGER'), ('pending_since', 'DATETIME'))),
                            ('soft_iocs', (('confirm_delay', 'INTEGER'), ('pending_since', 'DATETIME'),
                                           ('pending_status', 'TEXT')))):
            existing = {row[1] for row in conn.execute(text(f"PRAGMA table_info({table})"))}
            for col, typedef in cols:
                if existing and col not in existing:
                    conn.execute(text(f'ALTER TABLE {table} ADD COLUMN {col} {typedef}'))

        for table in ('pv_monitors', 'compound_rules', 'process_monitors', 'soft_iocs'):
            existing = {row[1] for row in conn.execute(text(f"PRAGMA table_info({table})"))}
            if existing and 'extra_email_list_ids' not in existing:
                conn.execute(text(f'ALTER TABLE {table} ADD COLUMN extra_email_list_ids TEXT'))

        for table in ('action_logs', 'pv_change_history'):
            existing = {row[1] for row in conn.execute(text(f"PRAGMA table_info({table})"))}
            if existing and 'reason' not in existing:
                conn.execute(text(f'ALTER TABLE {table} ADD COLUMN reason TEXT'))

        result = conn.execute(text("PRAGMA table_info(categories)"))
        existing = {row[1] for row in result}
        if 'color' not in existing:
            conn.execute(text('ALTER TABLE categories ADD COLUMN color TEXT'))
        conn.commit()


def _initialize_defaults():
    from .models import Admin, SystemConfig

    if Admin.query.count() == 0:
        admin = Admin(username='admin')
        admin.set_password('admin')
        db.session.add(admin)
        db.session.commit()
        logging.getLogger(__name__).warning(
            '\n' + '='*60 +
            '\nDEFAULT ADMIN CREATED  username=admin  password=admin' +
            '\nChange this password immediately via Admin > Settings!' +
            '\n' + '='*60
        )

    defaults = [
        ('mail_server',            'localhost',          'SMTP server hostname'),
        ('mail_port',              '25',                 'SMTP server port'),
        ('mail_username',          '',                   'SMTP username (blank if not required)'),
        ('mail_password',          '',                   'SMTP password'),
        ('mail_use_tls',           'false',              'Use STARTTLS for SMTP (true/false)'),
        ('mail_use_ssl',           'false',              'Use SSL/SMTPS for SMTP (true/false)'),
        ('mail_sender',            'watchdog@localhost', 'From address for notification emails'),
        ('check_interval',         '10',                 'How often to check PVs (seconds)'),
        ('default_notify_interval','3600',               'Min seconds between repeated notifications'),
        ('glitch_delay',           '10',                 'Seconds a disconnect/stop must last before it counts (filters momentary glitches)'),
        ('site_name',              'EPICS PV Watchdog',  'Site name shown in page header'),
        ('site_url',               '',                   'Base URL of this watchdog (shown in notification emails)'),
        ('timezone',               'UTC',                'Display timezone for all timestamps (IANA name, e.g. America/Chicago)'),
        ('archiver_url',           '',                   'Archiver Appliance base URL (e.g. http://archiver.local:17668)'),
        ('epics_ca_addr_list',     '',                   'EPICS_CA_ADDR_LIST — space-separated CA broadcast/unicast addresses'),
        ('epics_ca_auto_addr_list','YES',                'EPICS_CA_AUTO_ADDR_LIST — YES or NO'),
    ]
    for key, value, desc in defaults:
        if not SystemConfig.query.filter_by(key=key).first():
            db.session.add(SystemConfig(key=key, value=value, description=desc))
    db.session.commit()


def apply_epics_env(app):
    """Read EPICS CA settings from DB and push to os.environ before first caget."""
    with app.app_context():
        from .models import SystemConfig
        addr = SystemConfig.query.filter_by(key='epics_ca_addr_list').first()
        auto = SystemConfig.query.filter_by(key='epics_ca_auto_addr_list').first()
        if addr and addr.value.strip():
            os.environ['EPICS_CA_ADDR_LIST'] = addr.value.strip()
        if auto and auto.value.strip():
            os.environ['EPICS_CA_AUTO_ADDR_LIST'] = auto.value.strip()
