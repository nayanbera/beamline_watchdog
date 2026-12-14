import json
from datetime import datetime
from flask_login import UserMixin
from werkzeug.security import generate_password_hash, check_password_hash
from . import db

# Palette for auto-assigning colors to categories that have no custom color set.
# Chosen to avoid alarm red (#dc3545), warning yellow (#ffc107), and OK green (#198754).
CATEGORY_PALETTE = [
    '#1971c2',  # blue
    '#6741d9',  # purple
    '#c2255c',  # pink
    '#0c8599',  # teal
    '#ae3ec9',  # violet
    '#5c7cfa',  # indigo
    '#1098ad',  # cyan
    '#a61e4d',  # dark rose
    '#364fc7',  # cobalt
    '#5f3dc4',  # dark indigo
    '#087f5b',  # forest teal
    '#9c36b5',  # deep magenta
]


def get_category_colors():
    """Return {category_name: hex_color} for all categories plus 'Uncategorized'."""
    cats = Category.query.order_by(Category.name).all()
    colors = {
        cat.name: (cat.color or CATEGORY_PALETTE[i % len(CATEGORY_PALETTE)])
        for i, cat in enumerate(cats)
    }
    colors['Uncategorized'] = '#6c757d'
    return colors

# SMS gateway domains keyed by carrier slug
CARRIERS = {
    'att':       ('AT&T',               'txt.att.net'),
    'verizon':   ('Verizon',            'vtext.com'),
    'tmobile':   ('T-Mobile',           'tmomail.net'),
    'sprint':    ('Sprint',             'messaging.sprintpcs.com'),
    'boost':     ('Boost Mobile',       'sms.myboostmobile.com'),
    'cricket':   ('Cricket Wireless',   'sms.cricketwireless.net'),
    'metro':     ('Metro by T-Mobile',  'mymetropcs.com'),
    'uscellular':('US Cellular',        'email.uscc.net'),
    'visible':   ('Visible',            'vsblmessaging.com'),
    'consumer':  ('Consumer Cellular',  'mailmymobile.net'),
}


class Admin(UserMixin, db.Model):
    __tablename__ = 'admins'
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(80), unique=True, nullable=False)
    password_hash = db.Column(db.String(256), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    def set_password(self, password):
        self.password_hash = generate_password_hash(password)

    def check_password(self, password):
        return check_password_hash(self.password_hash, password)


class EmailList(db.Model):
    __tablename__ = 'email_lists'
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), unique=True, nullable=False)
    description = db.Column(db.String(500))
    _emails = db.Column('emails', db.Text, default='[]')
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    @property
    def emails(self):
        try:
            return json.loads(self._emails or '[]')
        except (ValueError, TypeError):
            return []

    @emails.setter
    def emails(self, value):
        self._emails = json.dumps(value if value else [])

    def get_emails(self):
        """Return all addresses: static list + confirmed recipients (email + SMS gateway)."""
        addrs = list(self.emails)
        for r in self.recipients:
            if r.confirmed:
                if r.email not in addrs:
                    addrs.append(r.email)
                sms = r.sms_email
                if sms and sms not in addrs:
                    addrs.append(sms)
        return addrs

    @property
    def email_count(self):
        confirmed = sum(1 for r in self.recipients if r.confirmed)
        return len(self.emails) + confirmed


class Recipient(db.Model):
    __tablename__ = 'recipients'
    id            = db.Column(db.Integer, primary_key=True)
    name          = db.Column(db.String(150))
    email         = db.Column(db.String(200), nullable=False)
    phone         = db.Column(db.String(20))
    carrier       = db.Column(db.String(50))
    email_list_id = db.Column(db.Integer, db.ForeignKey('email_lists.id'), nullable=False)
    confirmed     = db.Column(db.Boolean, default=False)
    token         = db.Column(db.String(64), unique=True, nullable=True)
    token_expiry  = db.Column(db.DateTime, nullable=True)
    created_at    = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at    = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    email_list = db.relationship('EmailList', backref='recipients',
                                 foreign_keys=[email_list_id])

    @property
    def sms_email(self):
        if self.phone and self.carrier:
            info = CARRIERS.get(self.carrier)
            if info:
                digits = ''.join(c for c in self.phone if c.isdigit())
                if digits:
                    return f'{digits}@{info[1]}'
        return None

    @property
    def carrier_name(self):
        return CARRIERS.get(self.carrier, (self.carrier,))[0] if self.carrier else None

    @property
    def is_expired(self):
        return bool(self.token_expiry and datetime.utcnow() > self.token_expiry)


class Category(db.Model):
    __tablename__ = 'categories'
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), unique=True, nullable=False)
    description = db.Column(db.String(500))
    color = db.Column(db.String(7))  # hex color e.g. '#1971c2', NULL = use auto-palette
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class MultiEmailList:
    """
    Items that notify one or more email lists. `email_list_id` holds the first list (kept for
    compatibility); further lists are stored comma-separated in `extra_email_list_ids`.
    """

    @property
    def email_list_ids(self):
        ids = [self.email_list_id] if self.email_list_id else []
        for part in (self.extra_email_list_ids or '').split(','):
            if part.strip().isdigit() and int(part) not in ids:
                ids.append(int(part))
        return ids

    @email_list_ids.setter
    def email_list_ids(self, ids):
        ids = list(dict.fromkeys(int(i) for i in ids if str(i).strip().isdigit()))
        self.email_list_id = ids[0] if ids else None
        self.extra_email_list_ids = ','.join(str(i) for i in ids[1:]) or None

    @property
    def email_lists_all(self):
        """The EmailList objects (lists that were deleted are skipped)."""
        return [e for e in (EmailList.query.get(i) for i in self.email_list_ids) if e]

    def all_emails(self):
        """Addresses of every chosen list, without duplicates."""
        out = []
        for el in self.email_lists_all:
            for a in el.get_emails():
                if a not in out:
                    out.append(a)
        return out


class PVMonitor(MultiEmailList, db.Model):
    __tablename__ = 'pv_monitors'
    id = db.Column(db.Integer, primary_key=True)
    pv_name = db.Column(db.String(255), unique=True, nullable=False)
    alias = db.Column(db.String(200))
    description = db.Column(db.String(500))
    # Alarm condition: value <op> condition_value [and condition_value2]
    # condition is TRUE → alarm state
    condition_op = db.Column(db.String(20), nullable=False)
    condition_value = db.Column(db.Float, nullable=False)
    condition_value2 = db.Column(db.Float)           # used for in_range / out_range
    # Optional hysteresis: once in alarm, stay in alarm until the value crosses
    # clear_value (only for >, >=, <, <=). NULL = clear at the alarm threshold.
    condition_clear_value = db.Column(db.Float)
    # Optional time debounce (seconds the state change must persist). 0 = immediate.
    alarm_delay = db.Column(db.Integer, default=0)
    clear_delay = db.Column(db.Integer, default=0)
    pending_since = db.Column(db.DateTime)  # runtime: when a pending transition began
    # Optional rate-of-change alarm: |change over roc_window seconds| beyond roc_threshold
    # (roc_direction rise|drop|either, roc_unit abs|pct). Combined with the level alarm (either triggers).
    roc_enabled = db.Column(db.Boolean, default=False)
    roc_window = db.Column(db.Integer)                # seconds
    roc_threshold = db.Column(db.Float)
    roc_direction = db.Column(db.String(10), default='either')
    roc_unit = db.Column(db.String(5), default='abs')
    roc_alarm = db.Column(db.Boolean, default=False)  # runtime: rate alarm active
    roc_detail = db.Column(db.String(200))            # runtime: why the rate alarm fired
    roc_text = db.Column(db.String(100))              # runtime: current change, for display
    # Glitch filter: a disconnect (and a value alarm without its own Alarm Delay) must last this
    # many seconds before it counts. NULL = use the global default (Settings).
    confirm_delay = db.Column(db.Integer, nullable=True)
    disc_since = db.Column(db.DateTime)               # runtime: when the current disconnect began
    category_id = db.Column(db.Integer, db.ForeignKey('categories.id'), nullable=True)
    category = db.relationship('Category', backref='pv_monitors')
    notify_flag = db.Column(db.Boolean, default=True)
    notify_on_disconnect = db.Column(db.Boolean, default=False)
    email_list_id = db.Column(db.Integer, db.ForeignKey('email_lists.id'), nullable=True)
    extra_email_list_ids = db.Column(db.Text, nullable=True)
    email_list = db.relationship('EmailList', backref='pv_monitors', foreign_keys=[email_list_id])
    enabled = db.Column(db.Boolean, default=True)
    auto_enable = db.Column(db.Boolean, default=False)  # re-enable automatically when condition clears
    auto_enabled_at = db.Column(db.DateTime)            # timestamp of last auto-enable
    notify_interval = db.Column(db.Integer, default=3600)  # secs between repeat alerts
    # Runtime state — updated by watchdog
    current_value = db.Column(db.Float)
    current_value_str = db.Column(db.String(100))
    status = db.Column(db.String(20), default='UNKNOWN')
    last_checked = db.Column(db.DateTime)
    last_alarm = db.Column(db.DateTime)
    last_notified = db.Column(db.DateTime)
    last_notified_disconnect = db.Column(db.DateTime)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    @property
    def display_name(self):
        return self.alias or self.pv_name

    @property
    def condition_str(self):
        labels = {
            '>': '>', '<': '<', '>=': '≥', '<=': '≤',
            '==': '=', '!=': '≠',
            'in_range': 'in range', 'out_range': 'out of range',
        }
        op = labels.get(self.condition_op, self.condition_op)
        if self.condition_op in ('in_range', 'out_range') and self.condition_value2 is not None:
            return f"value {op} [{self.condition_value}, {self.condition_value2}]"
        s = f"value {op} {self.condition_value}"
        if self.condition_clear_value is not None and self.condition_op in ('>', '<', '>=', '<='):
            clr = '≤' if self.condition_op in ('>', '>=') else '≥'
            s += f" (clears when value {clr} {self.condition_clear_value})"
        if self.alarm_delay:
            s += f", after {self.alarm_delay}s"
        if self.clear_delay:
            s += f", clears after {self.clear_delay}s"
        if self.roc_enabled and self.roc_window and self.roc_threshold is not None:
            s += f"; or {self.roc_rule_str}"
        return s

    @property
    def roc_rule_str(self):
        w = self.roc_window / 60
        win = f'{w:g} min' if self.roc_window >= 60 else f'{self.roc_window} s'
        what = {'rise': 'rises', 'drop': 'drops'}.get(self.roc_direction, 'changes')
        unit = '%' if self.roc_unit == 'pct' else ''
        return f"{what} by more than {self.roc_threshold:g}{unit} within {win}"


class CompoundRule(MultiEmailList, db.Model):
    """
    A boolean combination of individual PV alarm states.
    expression (JSON): {"logic": "AND"|"OR",
                        "conditions": [{"pv_id": N, "expected_status": "ALARM"|"OK"}, ...]}
    The rule is in ALARM when the combined boolean expression evaluates to True.
    """
    __tablename__ = 'compound_rules'
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(200), unique=True, nullable=False)
    description = db.Column(db.String(500))
    logic_op = db.Column(db.String(10), default='AND')  # AND | OR
    expression = db.Column(db.Text, default='{}')
    notify_flag = db.Column(db.Boolean, default=True)
    email_list_id = db.Column(db.Integer, db.ForeignKey('email_lists.id'), nullable=True)
    extra_email_list_ids = db.Column(db.Text, nullable=True)
    email_list = db.relationship('EmailList', backref='compound_rules', foreign_keys=[email_list_id])
    enabled = db.Column(db.Boolean, default=True)
    notify_interval = db.Column(db.Integer, default=3600)
    # Runtime state
    status = db.Column(db.String(20), default='UNKNOWN')
    last_checked = db.Column(db.DateTime)
    last_alarm = db.Column(db.DateTime)
    last_notified = db.Column(db.DateTime)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    def get_expression(self):
        try:
            return json.loads(self.expression or '{}')
        except (ValueError, TypeError):
            return {'logic': self.logic_op, 'conditions': []}

    def set_expression(self, data):
        self.expression = json.dumps(data)
        self.logic_op = data.get('logic', 'AND')


class NotificationLog(db.Model):
    __tablename__ = 'notification_logs'
    id = db.Column(db.Integer, primary_key=True)
    timestamp = db.Column(db.DateTime, default=datetime.utcnow, index=True)
    source_type = db.Column(db.String(10))   # 'PV' or 'RULE'
    source_id = db.Column(db.Integer)
    source_name = db.Column(db.String(255))
    event_status = db.Column(db.String(20))  # 'ALARM' or 'RECOVERED'
    message = db.Column(db.Text)
    _recipients = db.Column('recipients', db.Text, default='[]')
    success = db.Column(db.Boolean)
    error_message = db.Column(db.Text)

    @property
    def recipients(self):
        try:
            return json.loads(self._recipients or '[]')
        except (ValueError, TypeError):
            return []

    @recipients.setter
    def recipients(self, value):
        self._recipients = json.dumps(value if value else [])


class ProcessMonitor(MultiEmailList, db.Model):
    """
    Monitor a system process by name or command-line substring.
    Alarm = process is NOT running.
    Optional start_command / stop_command allow admins to control the process from the UI.
    """
    __tablename__ = 'process_monitors'
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(200), nullable=False)          # display name
    description = db.Column(db.String(500))
    # match_type: 'name'    — partial, case-insensitive match on process name
    #             'cmdline' — substring match on full command-line string
    match_type = db.Column(db.String(20), default='name')
    match_value = db.Column(db.String(500), nullable=False)   # string to search for
    category_id = db.Column(db.Integer, db.ForeignKey('categories.id'), nullable=True)
    category = db.relationship('Category', backref='process_monitors')
    notify_flag = db.Column(db.Boolean, default=True)
    email_list_id = db.Column(db.Integer, db.ForeignKey('email_lists.id'), nullable=True)
    extra_email_list_ids = db.Column(db.Text, nullable=True)
    confirm_delay = db.Column(db.Integer, nullable=True)   # glitch filter (s); NULL = global default
    pending_since = db.Column(db.DateTime)                 # runtime: when a pending bad state began
    email_list = db.relationship('EmailList', backref='process_monitors',
                                 foreign_keys=[email_list_id])
    enabled = db.Column(db.Boolean, default=True)
    notify_interval = db.Column(db.Integer, default=3600)
    # Optional control commands (blank = not configurable from UI)
    start_command = db.Column(db.String(1000))  # shell command to start this process
    stop_command = db.Column(db.String(1000))   # shell command for graceful stop; blank = SIGTERM by PID
    working_dir = db.Column(db.String(500))     # working directory for start_command
    # Runtime state — updated by watchdog
    status = db.Column(db.String(20), default='UNKNOWN')  # RUNNING, STOPPED, UNKNOWN
    pid = db.Column(db.Integer)
    last_checked = db.Column(db.DateTime)
    last_stopped = db.Column(db.DateTime)
    status_since = db.Column(db.DateTime)  # when the current status began
    auto_enable = db.Column(db.Boolean, default=False)  # re-enable automatically when running again
    auto_enabled_at = db.Column(db.DateTime)            # timestamp of last auto-enable
    last_notified = db.Column(db.DateTime)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class SoftIOC(MultiEmailList, db.Model):
    """
    An EPICS soft-IOC running on a (possibly remote) host.
    Remote hosts are controlled over SSH (key-based auth); host 'localhost' runs locally.
    Alarm = IOC process is NOT running.
    """
    __tablename__ = 'soft_iocs'
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(200), nullable=False)
    description = db.Column(db.String(500))
    category_id = db.Column(db.Integer, db.ForeignKey('categories.id'), nullable=True)
    category = db.relationship('Category', backref='soft_iocs')
    # Where it runs
    # ioc_type: 'soft' = controlled/checked over SSH (optionally + devIocStats)
    #           'hard' = monitor-only via devIocStats heartbeat (no host/SSH/control)
    ioc_type = db.Column(db.String(10), default='soft')
    host = db.Column(db.String(255), nullable=False, default='localhost')
    ssh_user = db.Column(db.String(100))        # blank = current user / ssh config default
    ssh_port = db.Column(db.Integer)            # blank = 22 / ssh config default
    ssh_legacy = db.Column(db.Integer, default=0)   # old sshd: 1 = allow ssh-rsa, 2 = also SHA-1 kex / CBC ciphers
    working_dir = db.Column(db.String(500))     # cd here before start/stop/status commands
    # Control
    start_command = db.Column(db.String(1000))
    stop_command = db.Column(db.String(1000))   # blank = pkill -f match_value
    # Status: pgrep -f match_value, unless status_command is set (exit 0 = running)
    match_value = db.Column(db.String(500), nullable=False)
    status_command = db.Column(db.String(1000))
    # procServ-managed IOC: status/start/stop are keyed on this procServ port
    procserv_port = db.Column(db.Integer)
    # devIocStats (optional for soft IOCs, required for hard IOCs)
    stats_prefix = db.Column(db.String(100))    # record prefix, e.g. '15IDA' -> 15IDA:HEARTBEAT
    hb_timeout = db.Column(db.Integer, default=30)  # seconds of frozen/missing heartbeat => HUNG
    # Notifications / monitoring
    notify_flag = db.Column(db.Boolean, default=True)
    email_list_id = db.Column(db.Integer, db.ForeignKey('email_lists.id'), nullable=True)
    extra_email_list_ids = db.Column(db.Text, nullable=True)
    confirm_delay = db.Column(db.Integer, nullable=True)   # glitch filter (s); NULL = global default
    pending_since = db.Column(db.DateTime)                 # runtime: when a pending bad state began
    pending_status = db.Column(db.String(20))              # runtime: the bad state being confirmed
    email_list = db.relationship('EmailList', backref='soft_iocs',
                                 foreign_keys=[email_list_id])
    notify_interval = db.Column(db.Integer, default=3600)
    enabled = db.Column(db.Boolean, default=True)
    auto_enable = db.Column(db.Boolean, default=False)
    auto_enabled_at = db.Column(db.DateTime)
    autostart = db.Column(db.Boolean, default=False)    # start when found STOPPED after a watchdog/host restart
    user_stopped = db.Column(db.Boolean, default=False)  # stopped from the UI → never auto-start
    # Runtime state — updated by watchdog
    status = db.Column(db.String(20), default='UNKNOWN')  # RUNNING, STOPPED, UNREACHABLE, UNKNOWN
    status_detail = db.Column(db.String(500))
    last_checked = db.Column(db.DateTime)
    last_stopped = db.Column(db.DateTime)
    status_since = db.Column(db.DateTime)
    last_notified = db.Column(db.DateTime)
    # devIocStats runtime state
    hb_value = db.Column(db.Float)
    hb_changed_at = db.Column(db.DateTime)      # when the heartbeat last changed
    hb_bad_since = db.Column(db.DateTime)       # since when heartbeat is frozen/missing
    ioc_uptime = db.Column(db.String(100))      # UPTIME string from the IOC
    ioc_started = db.Column(db.String(100))     # STARTTOD string (changes on restart)
    ioc_cpu = db.Column(db.Float)               # IOC CPU load, %
    ioc_mem_used = db.Column(db.Float)          # IOC memory used, bytes
    ioc_mem_total = db.Column(db.Float)         # IOC memory total/max, bytes
    last_restart = db.Column(db.DateTime)       # last restart detected via STARTTOD
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    @property
    def is_hard(self):
        return self.ioc_type == 'hard'

    @property
    def target(self):
        if self.is_hard:
            return f'CA: {self.stats_prefix}'
        user = f'{self.ssh_user}@' if self.ssh_user else ''
        port = f':{self.ssh_port}' if self.ssh_port else ''
        return f'{user}{self.host}{port}'


class ActionLog(db.Model):
    """Audit log for admin-initiated process start/stop/kill actions."""
    __tablename__ = 'action_logs'
    id = db.Column(db.Integer, primary_key=True)
    timestamp = db.Column(db.DateTime, default=datetime.utcnow, index=True)
    admin_username = db.Column(db.String(80), nullable=False)
    action = db.Column(db.String(10), nullable=False)   # START, STOP, KILL
    process_id = db.Column(db.Integer)
    process_name = db.Column(db.String(200))
    command = db.Column(db.String(1000))
    success = db.Column(db.Boolean)
    output = db.Column(db.Text)
    reason = db.Column(db.Text)      # why the admin made this change (ADD/EDIT entries)


class SystemConfig(db.Model):
    __tablename__ = 'system_config'
    id = db.Column(db.Integer, primary_key=True)
    key = db.Column(db.String(100), unique=True, nullable=False)
    value = db.Column(db.Text, default='')
    description = db.Column(db.String(500))
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class PVChangeHistory(db.Model):
    """Snapshot of a PVMonitor's config before each change, enabling restore."""
    __tablename__ = 'pv_change_history'
    id          = db.Column(db.Integer, primary_key=True)
    pv_id       = db.Column(db.Integer, db.ForeignKey('pv_monitors.id', ondelete='SET NULL'),
                            nullable=True)
    pv_name     = db.Column(db.String(255), nullable=False)   # denormalised — kept after delete
    changed_by  = db.Column(db.String(80),  nullable=False)
    changed_at  = db.Column(db.DateTime, default=datetime.utcnow, index=True)
    change_type = db.Column(db.String(20),  nullable=False)   # 'edit' | 'bulk'
    old_values  = db.Column(db.Text, nullable=False)          # JSON snapshot before change
    new_values  = db.Column(db.Text, nullable=False)          # JSON snapshot after change
    reason      = db.Column(db.Text)                          # why the change was made

    pv = db.relationship('PVMonitor', backref='change_history')


class HealthCheck(db.Model):
    """One health metric of the watchdog computer (load, memory, a disk, failed units...)."""
    __tablename__ = 'health_checks'
    id = db.Column(db.Integer, primary_key=True)
    key = db.Column(db.String(200), unique=True, nullable=False)
    label = db.Column(db.String(200), nullable=False)
    warn = db.Column(db.Float)          # status WARN when value >= warn (blank = never)
    crit = db.Column(db.Float)          # status CRIT when value >= crit (blank = never)
    enabled = db.Column(db.Boolean, default=True)
    status = db.Column(db.String(20), default='UNKNOWN')   # OK, WARN, CRIT, UNKNOWN
    value = db.Column(db.Float)
    value_str = db.Column(db.String(100))
    detail = db.Column(db.String(500))
    bad_count = db.Column(db.Integer, default=0)            # consecutive bad readings (debounce)
    last_checked = db.Column(db.DateTime)
    status_since = db.Column(db.DateTime)
    last_notified = db.Column(db.DateTime)
