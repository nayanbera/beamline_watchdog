import json
import logging
import shlex
import subprocess
from datetime import datetime
from flask import (Blueprint, render_template, redirect, url_for,
                   flash, request, abort, Response, jsonify)
from flask_login import login_user, logout_user, login_required, current_user
from werkzeug.security import check_password_hash

from .. import db, limiter
from ..models import (Admin, EmailList, PVMonitor, CompoundRule,
                      ProcessMonitor, NotificationLog, SystemConfig, ActionLog, Category,
                      Recipient, CARRIERS, get_category_colors, PVChangeHistory, SoftIOC,
                      HealthCheck)
from .. import ioc_utils

logger = logging.getLogger(__name__)

admin_bp = Blueprint('admin', __name__)


def _parse_confirm_delay(form, errors):
    """Optional glitch-filter seconds from a form; blank = None (use the global default)."""
    raw = form.get('confirm_delay', '').strip()
    if not raw:
        return None
    try:
        value = int(raw)
        if value < 0:
            raise ValueError
        return value
    except ValueError:
        errors['confirm_delay'] = 'Must be a whole number of seconds (0 or more), or blank.'
        return None


def _pv_snapshot(pv):
    """Return a dict of all user-configurable PVMonitor fields."""
    return {
        'pv_name':             pv.pv_name,
        'alias':               pv.alias,
        'description':         pv.description,
        'condition_op':        pv.condition_op,
        'condition_value':     pv.condition_value,
        'condition_value2':    pv.condition_value2,
        'condition_clear_value': pv.condition_clear_value,
        'alarm_delay':         pv.alarm_delay,
        'clear_delay':         pv.clear_delay,
        'category_id':         pv.category_id,
        'email_list_id':       pv.email_list_id,
        'email_list_ids':      pv.email_list_ids,
        'confirm_delay':       pv.confirm_delay,
        'roc_enabled':         pv.roc_enabled,
        'roc_window':          pv.roc_window,
        'roc_threshold':       pv.roc_threshold,
        'roc_direction':       pv.roc_direction,
        'roc_unit':            pv.roc_unit,
        'enabled':             pv.enabled,
        'auto_enable':         pv.auto_enable,
        'notify_flag':         pv.notify_flag,
        'notify_on_disconnect': pv.notify_on_disconnect,
        'notify_interval':     pv.notify_interval,
    }


def _record_pv_history(pv, old_snap, new_snap, change_type, reason=None):
    entry = PVChangeHistory(
        pv_id=pv.id,
        pv_name=pv.pv_name,
        changed_by=current_user.username,
        change_type=change_type,
        old_values=json.dumps(old_snap),
        new_values=json.dumps(new_snap),
        reason=reason,
    )
    db.session.add(entry)

def _require_reason(form, errors):
    """The reason for an add/edit is mandatory (the form field always starts empty)."""
    reason = form.get('reason', '').strip()
    if not reason:
        errors['reason'] = 'Please state the reason for this change.'
    return reason


def _log_change(kind, name, is_edit, reason):
    """Record an add/edit with its reason in the action log and the application log."""
    action = 'EDIT' if is_edit else 'ADD'
    db.session.add(ActionLog(
        admin_username=current_user.username, action=action,
        process_name=f'[{kind}] {name}', command='', success=True, reason=reason))
    logger.info('%s %s "%s" by %s. Reason: %s', action, kind, name, current_user.username, reason)


CONDITION_OPS = [
    ('>', 'value > threshold  (alarm when above)'),
    ('<', 'value < threshold  (alarm when below)'),
    ('>=', 'value ≥ threshold'),
    ('<=', 'value ≤ threshold'),
    ('==', 'value = threshold  (exact match)'),
    ('!=', 'value ≠ threshold'),
    ('in_range', 'in range [v1, v2]'),
    ('out_range', 'outside range [v1, v2]'),
]


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------

@admin_bp.route('/login', methods=['GET', 'POST'])
@limiter.limit("20 per minute")
def login():
    if current_user.is_authenticated:
        return redirect(url_for('admin.index'))
    error = None
    if request.method == 'POST':
        username = request.form.get('username', '').strip()
        password = request.form.get('password', '')
        admin = Admin.query.filter_by(username=username).first()
        if admin and admin.check_password(password):
            login_user(admin)
            next_page = request.args.get('next')
            return redirect(next_page or url_for('admin.index'))
        error = 'Invalid username or password.'
    return render_template('login.html', error=error)


@admin_bp.route('/logout')
@login_required
def logout():
    logout_user()
    flash('You have been logged out.', 'info')
    return redirect(url_for('dashboard.index'))


# ---------------------------------------------------------------------------
# Admin home
# ---------------------------------------------------------------------------

@admin_bp.route('/')
@login_required
def index():
    pv_count = PVMonitor.query.count()
    rule_count = CompoundRule.query.count()
    list_count = EmailList.query.count()
    alarm_pvs = PVMonitor.query.filter_by(status='ALARM').count()
    recent_logs = (NotificationLog.query
                   .order_by(NotificationLog.timestamp.desc())
                   .limit(10).all())
    return render_template('admin/index.html',
                           pv_count=pv_count, rule_count=rule_count,
                           list_count=list_count, alarm_pvs=alarm_pvs,
                           recent_logs=recent_logs)


# ---------------------------------------------------------------------------
# PV monitors
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Categories
# ---------------------------------------------------------------------------

@admin_bp.route('/categories')
@login_required
def categories():
    items = Category.query.order_by(Category.name).all()
    return render_template('admin/categories.html', categories=items)


@admin_bp.route('/categories/add', methods=['GET', 'POST'])
@admin_bp.route('/categories/<int:cat_id>/edit', methods=['GET', 'POST'])
@login_required
def category_form(cat_id=None):
    cat = Category.query.get_or_404(cat_id) if cat_id else Category()
    errors = {}
    if request.method == 'POST':
        cat.name = request.form.get('name', '').strip()
        cat.description = request.form.get('description', '').strip() or None
        color = request.form.get('color', '').strip()
        cat.color = color if color and color.startswith('#') and len(color) == 7 else None
        if not cat.name:
            errors['name'] = 'Category name is required.'
        existing = Category.query.filter_by(name=cat.name).first()
        if existing and existing.id != cat_id:
            errors['name'] = 'A category with this name already exists.'
        if not errors:
            if not cat_id:
                db.session.add(cat)
            db.session.commit()
            flash(f'Category "{cat.name}" {"updated" if cat_id else "created"}.', 'success')
            return redirect(url_for('admin.categories'))
    return render_template('admin/category_form.html', cat=cat, cat_id=cat_id, errors=errors)


@admin_bp.route('/categories/<int:cat_id>/delete', methods=['POST'])
@login_required
def category_delete(cat_id):
    cat = Category.query.get_or_404(cat_id)
    # Unlink PVs and processes before deleting
    for pv in cat.pv_monitors:
        pv.category_id = None
    for pm in cat.process_monitors:
        pm.category_id = None
    for ioc in cat.soft_iocs:
        ioc.category_id = None
    db.session.delete(cat)
    db.session.commit()
    flash(f'Category "{cat.name}" deleted. Monitors moved to Uncategorized.', 'warning')
    return redirect(url_for('admin.categories'))


# ---------------------------------------------------------------------------
# PV monitors
# ---------------------------------------------------------------------------

@admin_bp.route('/pvs')
@login_required
def pvs():
    cat_filter = request.args.get('category', '')
    categories = Category.query.order_by(Category.name).all()
    email_lists = EmailList.query.order_by(EmailList.name).all()
    q = PVMonitor.query.order_by(PVMonitor.pv_name)
    if cat_filter == '__none__':
        q = q.filter(PVMonitor.category_id == None)
    elif cat_filter:
        q = q.join(Category).filter(Category.name == cat_filter)
    items = q.all()
    return render_template('admin/pvs.html', pvs=items,
                           categories=categories, cat_filter=cat_filter,
                           email_lists=email_lists,
                           category_colors=get_category_colors())


@admin_bp.route('/pvs/add', methods=['GET', 'POST'])
@admin_bp.route('/pvs/<int:pv_id>/edit', methods=['GET', 'POST'])
@login_required
def pv_form(pv_id=None):
    pv = PVMonitor.query.get_or_404(pv_id) if pv_id else PVMonitor()
    email_lists = EmailList.query.order_by(EmailList.name).all()
    categories = Category.query.order_by(Category.name).all()
    errors = {}

    if request.method == 'POST':
        old_snap = _pv_snapshot(pv) if pv_id else None   # capture before any modification
        reason = _require_reason(request.form, errors)
        pv.pv_name = request.form.get('pv_name', '').strip()
        pv.alias = request.form.get('alias', '').strip() or None
        pv.description = request.form.get('description', '').strip() or None
        pv.condition_op = request.form.get('condition_op', '>')
        pv.enabled = 'enabled' in request.form
        pv.auto_enable = 'auto_enable' in request.form
        pv.notify_flag = 'notify_flag' in request.form
        pv.notify_on_disconnect = 'notify_on_disconnect' in request.form
        cat_id = request.form.get('category_id', '')
        pv.category_id = int(cat_id) if cat_id else None

        try:
            pv.condition_value = float(request.form.get('condition_value', ''))
        except ValueError:
            errors['condition_value'] = 'Must be a number.'

        v2 = request.form.get('condition_value2', '').strip()
        if v2:
            try:
                pv.condition_value2 = float(v2)
            except ValueError:
                errors['condition_value2'] = 'Must be a number.'
        else:
            pv.condition_value2 = None

        cv = request.form.get('condition_clear_value', '').strip()
        pv.condition_clear_value = None
        if cv and pv.condition_op in ('>', '>=', '<', '<='):
            try:
                pv.condition_clear_value = float(cv)
                if 'condition_value' not in errors:
                    if pv.condition_op in ('>', '>=') and pv.condition_clear_value > pv.condition_value:
                        errors['condition_clear_value'] = 'Must be ≤ the alarm threshold.'
                    elif pv.condition_op in ('<', '<=') and pv.condition_clear_value < pv.condition_value:
                        errors['condition_clear_value'] = 'Must be ≥ the alarm threshold.'
            except ValueError:
                errors['condition_clear_value'] = 'Must be a number.'

        for field in ('alarm_delay', 'clear_delay'):
            raw_d = request.form.get(field, '').strip()
            try:
                d = int(raw_d) if raw_d else 0
                if d < 0:
                    raise ValueError
                setattr(pv, field, d)
            except ValueError:
                errors[field] = 'Must be a non-negative integer.'
        pv.pending_since = None

        ni = request.form.get('notify_interval', '3600').strip()
        try:
            pv.notify_interval = int(ni)
        except ValueError:
            pv.notify_interval = 3600

        pv.email_list_ids = request.form.getlist('email_list_id')
        pv.confirm_delay = _parse_confirm_delay(request.form, errors)

        # Rate-of-change alarm
        f = request.form
        pv.roc_enabled = 'roc_enabled' in f
        pv.roc_direction = f.get('roc_direction') if f.get('roc_direction') in ('rise', 'drop', 'either') else 'either'
        pv.roc_unit = 'pct' if f.get('roc_unit') == 'pct' else 'abs'
        pv.roc_window, pv.roc_threshold = None, None
        try:
            if f.get('roc_window', '').strip():
                pv.roc_window = int(round(float(f['roc_window']) * 60))
            if f.get('roc_threshold', '').strip():
                pv.roc_threshold = float(f['roc_threshold'])
        except ValueError:
            errors['roc_window'] = 'Window and threshold must be numbers.'
        if pv.roc_enabled and 'roc_window' not in errors:
            if not pv.roc_window or pv.roc_window < 10:
                errors['roc_window'] = 'Window must be at least 10 seconds (0.17 minutes).'
            if pv.roc_threshold is None or pv.roc_threshold <= 0:
                errors['roc_threshold'] = 'Threshold must be a number greater than 0.'

        if not pv.pv_name:
            errors['pv_name'] = 'PV name is required.'

        # Uniqueness check (excluding self on edit)
        existing = PVMonitor.query.filter_by(pv_name=pv.pv_name).first()
        if existing and existing.id != pv_id:
            errors['pv_name'] = 'A PV with this name already exists.'

        if not errors:
            if not pv_id:
                db.session.add(pv)
                db.session.flush()   # get pv.id before recording history
            if old_snap is not None:
                _record_pv_history(pv, old_snap, _pv_snapshot(pv), 'edit', reason)
            _log_change('PV', pv.pv_name, bool(pv_id), reason)
            db.session.commit()
            flash(f'PV "{pv.pv_name}" {"updated" if pv_id else "added"} successfully.', 'success')
            return redirect(url_for('admin.pvs'))

    return render_template('admin/pv_form.html', pv=pv, pv_id=pv_id,
                           email_lists=email_lists, categories=categories,
                           condition_ops=CONDITION_OPS, errors=errors)


@admin_bp.route('/pvs/<int:pv_id>/delete', methods=['POST'])
@login_required
def pv_delete(pv_id):
    pv = PVMonitor.query.get_or_404(pv_id)
    name = pv.pv_name
    db.session.delete(pv)
    db.session.commit()
    flash(f'PV "{name}" deleted.', 'warning')
    return redirect(url_for('admin.pvs'))


@admin_bp.route('/pvs/<int:pv_id>/toggle', methods=['POST'])
@login_required
def pv_toggle(pv_id):
    pv = PVMonitor.query.get_or_404(pv_id)
    pv.enabled = not pv.enabled
    db.session.commit()
    state = 'enabled' if pv.enabled else 'disabled'
    flash(f'PV "{pv.display_name}" {state}.', 'info')
    return redirect(url_for('admin.pvs'))


# ---------------------------------------------------------------------------
# Email lists
# ---------------------------------------------------------------------------

@admin_bp.route('/email-lists')
@login_required
def email_lists():
    items = EmailList.query.order_by(EmailList.name).all()
    return render_template('admin/email_lists.html', lists=items)


@admin_bp.route('/email-lists/add', methods=['GET', 'POST'])
@admin_bp.route('/email-lists/<int:list_id>/edit', methods=['GET', 'POST'])
@login_required
def email_list_form(list_id=None):
    elist = EmailList.query.get_or_404(list_id) if list_id else EmailList()
    errors = {}

    if request.method == 'POST':
        elist.name = request.form.get('name', '').strip()
        elist.description = request.form.get('description', '').strip() or None

        raw = request.form.get('emails', '')
        parsed = []
        for line in raw.replace(',', '\n').splitlines():
            addr = line.strip()
            if addr:
                parsed.append(addr)
        elist.emails = parsed

        if not elist.name:
            errors['name'] = 'List name is required.'

        existing = EmailList.query.filter_by(name=elist.name).first()
        if existing and existing.id != list_id:
            errors['name'] = 'A list with this name already exists.'

        if not errors:
            if not list_id:
                db.session.add(elist)
            db.session.commit()
            flash(f'Email list "{elist.name}" {"updated" if list_id else "created"}.', 'success')
            return redirect(url_for('admin.email_lists'))

    emails_text = '\n'.join(elist.emails) if elist.emails else ''
    return render_template('admin/email_list_form.html', elist=elist,
                           list_id=list_id, emails_text=emails_text, errors=errors)


@admin_bp.route('/email-lists/<int:list_id>/delete', methods=['POST'])
@login_required
def email_list_delete(list_id):
    elist = EmailList.query.get_or_404(list_id)
    name = elist.name
    used = []
    for label, model in (('PV', PVMonitor), ('process', ProcessMonitor), ('rule', CompoundRule), ('IOC', SoftIOC)):
        n = sum(1 for i in model.query.all() if list_id in i.email_list_ids)
        if n:
            used.append(f'{n} {label}{"s" if n != 1 else ""}')
    if used:
        flash(f'Email list "{name}" is still used by {", ".join(used)}. Remove it from them first '
              f'(Bulk edit → email list → Remove, or edit each item).', 'danger')
        return redirect(url_for('admin.email_lists'))
    db.session.delete(elist)
    db.session.commit()
    flash(f'Email list "{name}" deleted.', 'warning')
    return redirect(url_for('admin.email_lists'))


# ---------------------------------------------------------------------------
# Compound rules
# ---------------------------------------------------------------------------

@admin_bp.route('/rules')
@login_required
def rules():
    items = CompoundRule.query.order_by(CompoundRule.name).all()
    all_pvs = PVMonitor.query.order_by(PVMonitor.pv_name).all()
    pv_map = {p.id: p.display_name for p in all_pvs}
    email_lists = EmailList.query.order_by(EmailList.name).all()
    return render_template('admin/rules.html', rules=items, pv_map=pv_map,
                           email_lists=email_lists)


@admin_bp.route('/rules/add', methods=['GET', 'POST'])
@admin_bp.route('/rules/<int:rule_id>/edit', methods=['GET', 'POST'])
@login_required
def rule_form(rule_id=None):
    rule = CompoundRule.query.get_or_404(rule_id) if rule_id else CompoundRule()
    all_pvs = PVMonitor.query.order_by(PVMonitor.pv_name).all()
    email_lists = EmailList.query.order_by(EmailList.name).all()
    errors = {}

    if request.method == 'POST':
        rule.name = request.form.get('name', '').strip()
        rule.description = request.form.get('description', '').strip() or None
        rule.logic_op = request.form.get('logic_op', 'AND')
        rule.enabled = 'enabled' in request.form
        rule.notify_flag = 'notify_flag' in request.form

        ni = request.form.get('notify_interval', '3600').strip()
        try:
            rule.notify_interval = int(ni)
        except ValueError:
            rule.notify_interval = 3600

        rule.email_list_ids = request.form.getlist('email_list_id')

        conditions_json = request.form.get('conditions_json', '[]')
        try:
            conditions = json.loads(conditions_json)
            if not isinstance(conditions, list):
                raise ValueError
        except (ValueError, json.JSONDecodeError):
            conditions = []
            errors['conditions'] = 'Invalid conditions data.'

        if not rule.name:
            errors['name'] = 'Rule name is required.'
        if not conditions:
            errors['conditions'] = errors.get('conditions', 'At least one condition is required.')

        existing = CompoundRule.query.filter_by(name=rule.name).first()
        if existing and existing.id != rule_id:
            errors['name'] = 'A rule with this name already exists.'

        if not errors:
            rule.set_expression({'logic': rule.logic_op, 'conditions': conditions})
            if not rule_id:
                db.session.add(rule)
            db.session.commit()
            flash(f'Rule "{rule.name}" {"updated" if rule_id else "created"}.', 'success')
            return redirect(url_for('admin.rules'))

    existing_conditions = rule.get_expression().get('conditions', []) if rule_id else []
    return render_template('admin/rule_form.html', rule=rule, rule_id=rule_id,
                           all_pvs=all_pvs, email_lists=email_lists,
                           existing_conditions=existing_conditions, errors=errors)


@admin_bp.route('/rules/<int:rule_id>/delete', methods=['POST'])
@login_required
def rule_delete(rule_id):
    rule = CompoundRule.query.get_or_404(rule_id)
    name = rule.name
    db.session.delete(rule)
    db.session.commit()
    flash(f'Rule "{name}" deleted.', 'warning')
    return redirect(url_for('admin.rules'))


@admin_bp.route('/rules/<int:rule_id>/toggle', methods=['POST'])
@login_required
def rule_toggle(rule_id):
    rule = CompoundRule.query.get_or_404(rule_id)
    rule.enabled = not rule.enabled
    db.session.commit()
    flash(f'Rule "{rule.name}" {"enabled" if rule.enabled else "disabled"}.', 'info')
    return redirect(url_for('admin.rules'))


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

@admin_bp.route('/settings', methods=['GET', 'POST'])
@login_required
def settings():
    config_rows = SystemConfig.query.all()
    cfg = {r.key: r for r in config_rows}
    errors = {}
    success = False

    if request.method == 'POST':
        action = request.form.get('action', 'settings')

        if action == 'change_password':
            current_pw = request.form.get('current_password', '')
            new_pw = request.form.get('new_password', '')
            confirm_pw = request.form.get('confirm_password', '')

            if not current_user.check_password(current_pw):
                errors['current_password'] = 'Current password is incorrect.'
            elif len(new_pw) < 6:
                errors['new_password'] = 'Password must be at least 6 characters.'
            elif new_pw != confirm_pw:
                errors['confirm_password'] = 'Passwords do not match.'
            else:
                current_user.set_password(new_pw)
                db.session.commit()
                flash('Password changed successfully.', 'success')
                return redirect(url_for('admin.settings'))

        else:
            keys = ['mail_server', 'mail_port', 'mail_username', 'mail_password',
                    'mail_use_tls', 'mail_use_ssl', 'mail_sender',
                    'check_interval', 'default_notify_interval', 'glitch_delay', 'site_name', 'site_url',
                    'timezone', 'archiver_url',
                    'epics_ca_addr_list', 'epics_ca_auto_addr_list']
            for key in keys:
                if key in ('mail_use_tls', 'mail_use_ssl'):
                    val = 'true' if request.form.get(key) else 'false'
                else:
                    val = request.form.get(key, '').strip()
                if key == 'glitch_delay' and not val.isdigit():
                    val = '10'
                row = SystemConfig.query.filter_by(key=key).first()
                if row:
                    row.value = val
                else:
                    db.session.add(SystemConfig(key=key, value=val))
            db.session.commit()

            # Apply EPICS env vars immediately so next watchdog tick uses them
            import os
            addr = request.form.get('epics_ca_addr_list', '').strip()
            auto = request.form.get('epics_ca_auto_addr_list', '').strip()
            if addr:
                os.environ['EPICS_CA_ADDR_LIST'] = addr
            if auto:
                os.environ['EPICS_CA_AUTO_ADDR_LIST'] = auto

            # Reschedule watchdog if interval changed
            new_interval = int(request.form.get('check_interval', 10) or 10)
            try:
                from ..watchdog import restart_watchdog
                from flask import current_app
                restart_watchdog(current_app._get_current_object(), new_interval)
            except Exception:
                logger.warning('Could not reschedule watchdog job; settings were still saved.')

            flash('Settings saved. EPICS CA settings take effect on the next watchdog tick.', 'success')
            return redirect(url_for('admin.settings'))

    config_rows = SystemConfig.query.all()
    cfg = {r.key: r.value for r in config_rows}
    return render_template('admin/settings.html', cfg=cfg, errors=errors)


# ---------------------------------------------------------------------------
# Notification log
# ---------------------------------------------------------------------------

def _filtered_logs(source_filter, status_filter, q=''):
    query = NotificationLog.query.order_by(NotificationLog.timestamp.desc())
    if source_filter:
        query = query.filter_by(source_type=source_filter)
    if status_filter:
        query = query.filter_by(event_status=status_filter)
    if q:
        # case-insensitive substring match; escape LIKE wildcards in the user's text
        like = '%' + q.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%'
        query = query.filter(db.or_(*[
            col.ilike(like, escape='\\') for col in (
                NotificationLog.source_name, NotificationLog.source_type,
                NotificationLog.event_status, NotificationLog.message,
                NotificationLog._recipients, NotificationLog.error_message)
        ]))
    return query


@admin_bp.route('/logs/download')
@login_required
def logs_download():
    """Download every notification log entry matching the current filters as a .txt file."""
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
    source_filter = request.args.get('source', '')
    status_filter = request.args.get('status', '')
    q = request.args.get('q', '').strip()

    row = SystemConfig.query.filter_by(key='timezone').first()
    tz_name = (row.value if row and row.value else 'UTC')
    try:
        tz = ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, KeyError):
        tz, tz_name = ZoneInfo('UTC'), 'UTC'

    def local(dt):
        return dt.replace(tzinfo=ZoneInfo('UTC')).astimezone(tz).strftime('%Y-%m-%d %H:%M:%S')

    lines = [f'Notification log (times in {tz_name}, most recent first)',
             f'Filters: source={source_filter or "all"}, event={status_filter or "all"}, '
             f'search={q or "none"}',
             '']
    for log in _filtered_logs(source_filter, status_filter, q).all():
        sent = 'sent' if log.success else f'FAILED ({log.error_message or "unknown error"})'
        recipients = ', '.join(log.recipients) or '-'
        lines.append(f'{local(log.timestamp) if log.timestamp else "-"} | {log.source_type} | '
                     f'{log.source_name} | {log.event_status} | {sent} | {recipients}')

    stamp = datetime.utcnow().strftime('%Y%m%d_%H%M%S')
    return Response('\n'.join(lines) + '\n', mimetype='text/plain',
                    headers={'Content-Disposition':
                             f'attachment; filename=watchdog_notifications_{stamp}.txt'})


@admin_bp.route('/logs')
@login_required
def logs():
    page = request.args.get('page', 1, type=int)
    source_filter = request.args.get('source', '')
    status_filter = request.args.get('status', '')
    q = request.args.get('q', '').strip()

    query = _filtered_logs(source_filter, status_filter, q)

    pagination = query.paginate(page=page, per_page=50, error_out=False)
    return render_template('admin/logs.html', logs=pagination.items,
                           pagination=pagination,
                           source_filter=source_filter,
                           status_filter=status_filter, q=q)


# ---------------------------------------------------------------------------
# Admin user management
# ---------------------------------------------------------------------------

@admin_bp.route('/users')
@login_required
def users():
    all_users = Admin.query.order_by(Admin.username).all()
    return render_template('admin/users.html', users=all_users)


@admin_bp.route('/users/add', methods=['GET', 'POST'])
@admin_bp.route('/users/<int:user_id>/edit', methods=['GET', 'POST'])
@login_required
def user_form(user_id=None):
    user = Admin.query.get_or_404(user_id) if user_id else Admin()
    errors = {}

    if request.method == 'POST':
        username = request.form.get('username', '').strip()
        new_pw = request.form.get('password', '')
        confirm_pw = request.form.get('confirm_password', '')

        if not username:
            errors['username'] = 'Username is required.'

        existing = Admin.query.filter_by(username=username).first()
        if existing and existing.id != user_id:
            errors['username'] = 'That username is already taken.'

        if not user_id:
            # New user — password required
            if not new_pw:
                errors['password'] = 'Password is required.'
            elif len(new_pw) < 6:
                errors['password'] = 'Password must be at least 6 characters.'
            elif new_pw != confirm_pw:
                errors['confirm_password'] = 'Passwords do not match.'
        else:
            # Editing — password optional (blank = keep current)
            if new_pw:
                if len(new_pw) < 6:
                    errors['password'] = 'Password must be at least 6 characters.'
                elif new_pw != confirm_pw:
                    errors['confirm_password'] = 'Passwords do not match.'

        if not errors:
            user.username = username
            if new_pw:
                user.set_password(new_pw)
            if not user_id:
                db.session.add(user)
            db.session.commit()
            flash(f'User "{user.username}" {"updated" if user_id else "created"}.', 'success')
            return redirect(url_for('admin.users'))

    return render_template('admin/user_form.html', user=user, user_id=user_id, errors=errors)


@admin_bp.route('/users/<int:user_id>/delete', methods=['POST'])
@login_required
def user_delete(user_id):
    if user_id == current_user.id:
        flash('You cannot delete your own account.', 'danger')
        return redirect(url_for('admin.users'))
    if Admin.query.count() <= 1:
        flash('Cannot delete the last admin account.', 'danger')
        return redirect(url_for('admin.users'))
    user = Admin.query.get_or_404(user_id)
    name = user.username
    db.session.delete(user)
    db.session.commit()
    flash(f'User "{name}" deleted.', 'warning')
    return redirect(url_for('admin.users'))


# ---------------------------------------------------------------------------
# Process monitors
# ---------------------------------------------------------------------------

MATCH_TYPES = [
    ('name',    'Process name (partial, case-insensitive)'),
    ('cmdline', 'Command-line substring (full command including arguments)'),
    ('command', 'Shell command (exit code 0 = running, non-zero = stopped)'),
    ('ping',    'Ping host (network device reachability; reply = running)'),
]


@admin_bp.route('/processes')
@login_required
def processes():
    cat_filter = request.args.get('category', '')
    categories = Category.query.order_by(Category.name).all()
    email_lists = EmailList.query.order_by(EmailList.name).all()
    q = ProcessMonitor.query.order_by(ProcessMonitor.name)
    if cat_filter == '__none__':
        q = q.filter(ProcessMonitor.category_id == None)
    elif cat_filter:
        q = q.join(Category).filter(Category.name == cat_filter)
    items = q.all()
    recent_actions = (ActionLog.query
                      .order_by(ActionLog.timestamp.desc())
                      .limit(10).all())
    return render_template('admin/processes.html',
                           processes=items, recent_actions=recent_actions,
                           categories=categories, cat_filter=cat_filter,
                           email_lists=email_lists,
                           category_colors=get_category_colors())


@admin_bp.route('/bulk', methods=['POST'])
@login_required
def bulk_update():
    """Bulk-edit email list, category, or enabled state for multiple PVs/processes/rules."""
    item_type = request.form.get('type', '')
    ids = [int(i) for i in request.form.get('ids', '').split(',') if i.strip().isdigit()]

    if not ids:
        flash('No items selected.', 'warning')
        return redirect(request.referrer or url_for('admin.index'))

    reason = request.form.get('reason', '').strip()
    if not reason:
        flash('Bulk change not applied: please state the reason for this change.', 'danger')
        return redirect(request.referrer or url_for('admin.index'))

    def _parse(key):
        """Return (value_or_None, changed). '' = no change, '__none__' = set NULL."""
        v = request.form.get(key, '').strip()
        if v == '':
            return None, False
        if v == '__none__':
            return None, True
        return v, True

    cat_val,   change_cat     = _parse('category_id')
    email_val, change_email   = _parse('email_list_id')
    enabled_val, change_enabled = _parse('enabled')

    cond_op = request.form.get('condition_op', '').strip()
    cond_val_raw  = request.form.get('condition_value', '').strip()
    cond_val2_raw = request.form.get('condition_value2', '').strip()
    change_condition = bool(cond_op and item_type == 'pv')
    if change_condition:
        try:
            cond_value = float(cond_val_raw)
        except (ValueError, TypeError):
            flash('Alarm condition requires a numeric threshold value.', 'danger')
            return redirect(url_for('admin.pvs'))
        cond_value2 = None
        if cond_op in ('in_range', 'out_range'):
            try:
                cond_value2 = float(cond_val2_raw)
            except (ValueError, TypeError):
                flash('Range condition requires a second threshold value (v2).', 'danger')
                return redirect(url_for('admin.pvs'))

    MODEL_MAP = {'pv': PVMonitor, 'process': ProcessMonitor, 'rule': CompoundRule,
                 'ioc': SoftIOC}
    REDIRECT_MAP = {'pv': 'admin.pvs', 'process': 'admin.processes', 'rule': 'admin.rules',
                    'ioc': 'admin.iocs'}

    model = MODEL_MAP.get(item_type)
    if not model:
        flash('Unknown item type.', 'danger')
        return redirect(url_for('admin.index'))

    items = model.query.filter(model.id.in_(ids)).all()
    for item in items:
        old_snap = _pv_snapshot(item) if item_type == 'pv' else None
        if change_cat and hasattr(item, 'category_id'):
            item.category_id = int(cat_val) if cat_val else None
        if change_email and hasattr(item, 'email_list_ids'):
            if not email_val:
                item.email_list_ids = []
            elif request.form.get('email_mode') == 'add':
                item.email_list_ids = item.email_list_ids + [int(email_val)]
            else:
                item.email_list_ids = [int(email_val)]
        if change_enabled:
            if enabled_val == 'auto':
                if hasattr(item, 'auto_enable'):
                    item.auto_enable = True
            else:
                item.enabled = (enabled_val == '1')
                if item.enabled and hasattr(item, 'status_since'):
                    item.status_since = None
        if change_condition and hasattr(item, 'condition_op'):
            item.condition_op     = cond_op
            item.condition_value  = cond_value
            item.condition_value2 = cond_value2
        if old_snap is not None:
            _record_pv_history(item, old_snap, _pv_snapshot(item), 'bulk', reason)
    changes = [label for label, on in (('category', change_cat), ('email list', change_email),
                                       ('enabled state', change_enabled),
                                       ('alarm condition', change_condition)) if on]
    names = [getattr(i, 'pv_name', None) or i.name for i in items]
    kind = {'pv': 'PV', 'process': 'Process', 'rule': 'Rule', 'ioc': 'IOC'}[item_type]
    db.session.add(ActionLog(
        admin_username=current_user.username, action='BULK',
        process_name=f'[{kind}] {len(items)} item(s)',
        command='bulk change: ' + (', '.join(changes) or 'nothing'),
        success=True, output=', '.join(names), reason=reason))
    logger.info('BULK %s edit of %d item(s) by %s (%s): %s. Reason: %s', kind, len(items),
                current_user.username, ', '.join(changes), ', '.join(names), reason)
    db.session.commit()
    flash(f'Updated {len(items)} item(s).', 'success')
    return redirect(url_for(REDIRECT_MAP[item_type]))


@admin_bp.route('/processes/add', methods=['GET', 'POST'])
@admin_bp.route('/processes/<int:proc_id>/edit', methods=['GET', 'POST'])
@login_required
def process_form(proc_id=None):
    pm = ProcessMonitor.query.get_or_404(proc_id) if proc_id else ProcessMonitor()
    email_lists = EmailList.query.order_by(EmailList.name).all()
    categories = Category.query.order_by(Category.name).all()
    errors = {}

    if request.method == 'POST':
        reason = _require_reason(request.form, errors)
        pm.name = request.form.get('name', '').strip()
        pm.description = request.form.get('description', '').strip() or None
        pm.match_type = request.form.get('match_type', 'name')
        pm.match_value = request.form.get('match_value', '').strip()
        pm.start_command = request.form.get('start_command', '').strip() or None
        pm.stop_command = request.form.get('stop_command', '').strip() or None
        pm.working_dir = request.form.get('working_dir', '').strip() or None
        pm.notify_flag = 'notify_flag' in request.form
        was_enabled = pm.enabled
        pm.enabled = 'enabled' in request.form
        pm.auto_enable = 'auto_enable' in request.form
        if pm.enabled and was_enabled is False:
            pm.status_since = None
        cat_id = request.form.get('category_id', '')
        pm.category_id = int(cat_id) if cat_id else None

        ni = request.form.get('notify_interval', '3600').strip()
        try:
            pm.notify_interval = int(ni)
        except ValueError:
            pm.notify_interval = 3600

        pm.email_list_ids = request.form.getlist('email_list_id')
        pm.confirm_delay = _parse_confirm_delay(request.form, errors)

        if not pm.name:
            errors['name'] = 'Display name is required.'
        if not pm.match_value:
            errors['match_value'] = 'Match value is required.'

        if not errors:
            if not proc_id:
                db.session.add(pm)
            _log_change('Process', pm.name, bool(proc_id), reason)
            db.session.commit()
            flash(f'Process monitor "{pm.name}" {"updated" if proc_id else "added"}.', 'success')
            return redirect(url_for('admin.processes'))

    return render_template('admin/process_form.html', pm=pm, proc_id=proc_id,
                           email_lists=email_lists, categories=categories,
                           match_types=MATCH_TYPES, errors=errors)


@admin_bp.route('/processes/<int:proc_id>/delete', methods=['POST'])
@login_required
def process_delete(proc_id):
    pm = ProcessMonitor.query.get_or_404(proc_id)
    name = pm.name
    db.session.delete(pm)
    db.session.commit()
    flash(f'Process monitor "{name}" deleted.', 'warning')
    return redirect(url_for('admin.processes'))


@admin_bp.route('/processes/<int:proc_id>/toggle', methods=['POST'])
@login_required
def process_toggle(proc_id):
    pm = ProcessMonitor.query.get_or_404(proc_id)
    pm.enabled = not pm.enabled
    if pm.enabled:
        pm.status_since = None  # restart the up/down timer on the next check
    db.session.commit()
    flash(f'Process monitor "{pm.name}" {"enabled" if pm.enabled else "disabled"}.', 'info')
    return redirect(url_for('admin.processes'))


# ---------------------------------------------------------------------------
# Process control helpers
# ---------------------------------------------------------------------------

def _proc_start(pm):
    if not pm.start_command:
        return False, "No start command configured."
    try:
        cmd = shlex.split(pm.start_command)
        kwargs = dict(stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                      start_new_session=True)
        if pm.working_dir:
            kwargs['cwd'] = pm.working_dir
        proc = subprocess.Popen(cmd, **kwargs)
        return True, f"Started (PID {proc.pid})"
    except FileNotFoundError as exc:
        return False, f"Command not found: {exc}"
    except Exception as exc:
        return False, str(exc)


def _proc_stop(pm):
    if pm.stop_command:
        try:
            cmd = shlex.split(pm.stop_command)
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
            out = (result.stdout + result.stderr).strip()
            return result.returncode == 0, out or (
                "Stop command succeeded." if result.returncode == 0
                else f"Exit {result.returncode}.")
        except subprocess.TimeoutExpired:
            return False, "Stop command timed out after 15 s."
        except Exception as exc:
            return False, str(exc)
    elif pm.pid:
        try:
            import psutil
            p = psutil.Process(pm.pid)
            p.terminate()
            try:
                p.wait(timeout=5)
                return True, f"PID {pm.pid} terminated (SIGTERM)."
            except psutil.TimeoutExpired:
                p.kill()
                return True, f"PID {pm.pid} killed (SIGKILL after SIGTERM timeout)."
        except psutil.NoSuchProcess:
            return False, f"No process with PID {pm.pid}."
        except Exception as exc:
            return False, str(exc)
    else:
        return False, "No stop command and no known PID."


def _proc_kill(pm):
    if not pm.pid:
        return False, "No known PID."
    try:
        import psutil
        psutil.Process(pm.pid).kill()
        return True, f"PID {pm.pid} killed (SIGKILL)."
    except psutil.NoSuchProcess:
        return False, f"No process with PID {pm.pid}."
    except Exception as exc:
        return False, str(exc)


def _log_action(pm, action, command, success, output):
    db.session.add(ActionLog(
        admin_username=current_user.username,
        action=action,
        process_id=pm.id,
        process_name=pm.name,
        command=command or '',
        success=success,
        output=output,
    ))
    db.session.commit()


# ---------------------------------------------------------------------------
# Process start / stop / kill routes
# ---------------------------------------------------------------------------

@admin_bp.route('/processes/<int:proc_id>/start', methods=['POST'])
@login_required
def process_start(proc_id):
    pm = ProcessMonitor.query.get_or_404(proc_id)
    success, output = _proc_start(pm)
    _log_action(pm, 'START', pm.start_command, success, output)
    flash(f'Start {"succeeded" if success else "failed"}: {output}',
          'success' if success else 'danger')
    next_url = request.form.get('next') or url_for('admin.processes')
    return redirect(next_url)


@admin_bp.route('/processes/<int:proc_id>/stop', methods=['POST'])
@login_required
def process_stop(proc_id):
    pm = ProcessMonitor.query.get_or_404(proc_id)
    success, output = _proc_stop(pm)
    _log_action(pm, 'STOP', pm.stop_command or f'kill {pm.pid}', success, output)
    flash(f'Stop {"succeeded" if success else "failed"}: {output}',
          'success' if success else 'danger')
    next_url = request.form.get('next') or url_for('admin.processes')
    return redirect(next_url)


@admin_bp.route('/processes/<int:proc_id>/kill', methods=['POST'])
@login_required
def process_kill(proc_id):
    pm = ProcessMonitor.query.get_or_404(proc_id)
    success, output = _proc_kill(pm)
    _log_action(pm, 'KILL', f'kill -9 {pm.pid}', success, output)
    flash(f'Kill {"succeeded" if success else "failed"}: {output}',
          'success' if success else 'danger')
    next_url = request.form.get('next') or url_for('admin.processes')
    return redirect(next_url)


# ---------------------------------------------------------------------------
# Soft-IOCs (local or remote over SSH)
# ---------------------------------------------------------------------------

@admin_bp.route('/iocs')
@login_required
def iocs():
    cat_filter = request.args.get('category', '')
    categories = Category.query.order_by(Category.name).all()
    email_lists = EmailList.query.order_by(EmailList.name).all()
    q = SoftIOC.query.order_by(SoftIOC.host, SoftIOC.name)
    if cat_filter == '__none__':
        q = q.filter(SoftIOC.category_id == None)
    elif cat_filter:
        q = q.join(Category).filter(Category.name == cat_filter)
    recent_actions = (ActionLog.query.filter(ActionLog.process_name.like('[IOC] %'))
                      .order_by(ActionLog.timestamp.desc()).limit(10).all())
    items = q.all()
    ssh_hosts = {}
    for i in SoftIOC.query.filter(SoftIOC.ioc_type != 'hard').all():
        if i.host and i.host not in ioc_utils.LOCAL_HOSTS:
            e = ssh_hosts.setdefault((i.host, i.ssh_user or '', i.ssh_port or '',
                                                       ioc_utils.legacy_level(i.ssh_legacy)), [])
            e.append(i.name)
    ssh_hosts = [dict(host=k[0], user=k[1], port=k[2], legacy=k[3], iocs=sorted(v))
                 for k, v in sorted(ssh_hosts.items(), key=lambda kv: tuple(map(str, kv[0])))]
    return render_template('admin/iocs.html', iocs=items, ssh_hosts=ssh_hosts,
                           hard_iocs=[i for i in items if i.is_hard],
                           soft_iocs=[i for i in items if not i.is_hard],
                           recent_actions=recent_actions,
                           categories=categories, cat_filter=cat_filter,
                           email_lists=email_lists,
                           category_colors=get_category_colors())


def _parse_ioclist(text):
    """
    Parse a start_ioc-style IOC table (the whole script or just the table).
    Lines: NAME PORT ONBOOT COMMAND...; '#' lines are headings.
    Returns [(heading, name, port, command)].
    """
    import re
    m = re.search(r'IOCLIST\s*=\s*"""(.*?)"""', text, re.S)
    if m:
        text = m.group(1)
    entries, heading = [], None
    for line in text.splitlines():
        line = line.strip()
        if line.startswith('#'):
            heading = line.lstrip('# ').strip() or None
            continue
        parts = line.split(None, 3)
        if len(parts) == 4 and parts[1].isdigit() and parts[2] in ('0', '1'):
            entries.append((heading, parts[0], int(parts[1]), parts[3].strip()))
    return entries


@admin_bp.route('/iocs/import', methods=['GET', 'POST'])
@login_required
def ioc_import():
    categories = Category.query.order_by(Category.name).all()
    email_lists = EmailList.query.order_by(EmailList.name).all()
    form = request.form
    rerender = lambda: render_template('admin/ioc_import.html', categories=categories,
                                       email_lists=email_lists, form=form)
    if request.method != 'POST':
        return rerender()

    host = form.get('host', '').strip() or 'localhost'
    user = form.get('ssh_user', '').strip() or None
    script = form.get('start_script', '').strip()
    port = form.get('ssh_port', '').strip()
    entries = _parse_ioclist(form.get('ioclist', ''))
    skip_telnet = 'skip_telnet' in form
    if skip_telnet:
        entries = [e for e in entries
                   if not e[3].split()[0].rsplit('/', 1)[-1] == 'telnet']

    err = None
    if host.lower() not in ioc_utils.LOCAL_HOSTS and not ioc_utils.valid_host_fields(host, user):
        err = 'Invalid host or SSH user.'
    elif not script:
        err = 'The full path of the start_ioc script is required.'
    elif port and not (port.isdigit() and 1 <= int(port) <= 65535):
        err = 'Invalid SSH port.'
    elif not entries:
        err = 'No importable IOC lines found (expected: NAME PORT ONBOOT COMMAND).'
    if err:
        flash(err, 'danger')
        return rerender()

    default_cat = int(form['category_id']) if form.get('category_id') else None
    elist = int(form['email_list_id']) if form.get('email_list_id') else None
    cats = {c.name: c.id for c in categories}
    added, skipped = [], []
    for heading, name, pport, cmd in entries:
        dup = SoftIOC.query.filter(SoftIOC.host == host,
                                   (SoftIOC.name == name) | (SoftIOC.procserv_port == pport)).first()
        if dup:
            skipped.append(name)
            continue
        cat_id = default_cat
        if 'headings_as_categories' in form and heading:
            if heading not in cats:
                c = Category(name=heading)
                db.session.add(c)
                db.session.flush()
                cats[heading] = c.id
            cat_id = cats[heading]
        db.session.add(SoftIOC(
            name=name, description=cmd[:500], ioc_type='soft', host=host,
            ssh_user=user, ssh_port=int(port) if port else None,
            ssh_legacy=ioc_utils.legacy_level(form.get('ssh_legacy')),
            procserv_port=pport, match_value=f'procServ port {pport}',
            start_command=f'{script} -s {shlex.quote(name)}',
            stats_prefix=name if 'prefix_from_name' in form else None,
            category_id=cat_id, email_list_id=elist, notify_flag=bool(elist),
            enabled='enabled' in form))
        added.append(name)
    db.session.commit()
    msg = f'Imported {len(added)} IOC(s).'
    if skipped:
        msg += f' Skipped {len(skipped)} already present (same name or procServ port): ' + ', '.join(skipped) + '.'
    flash(msg, 'success')
    return redirect(url_for('admin.iocs'))


@admin_bp.route('/iocs/ssh-test', methods=['POST'])
@login_required
@limiter.limit("20 per minute")
def ioc_ssh_test():
    ok, msg, legacy = ioc_utils.ssh_test(request.form.get('host'), request.form.get('ssh_user'),
                                         request.form.get('ssh_port'), request.form.get('ssh_legacy'))
    _persist_legacy(legacy)
    return jsonify(ok=ok, message=msg, legacy=legacy, diag=_diag(ok, msg, legacy))


def _diag(ok, msg, legacy):
    """Troubleshooting details for a crypto-library failure (shown under the result)."""
    if ok or not any(t in (msg or '') for t in ('crypto library', 'verification login failed')):
        return ''
    f = request.form
    return ioc_utils.ssh_diagnose(f.get('host'), f.get('ssh_user'), f.get('ssh_port'), legacy)


def _persist_legacy(legacy):
    """From the IOC page's host table (persist=1): remember that this host needs legacy SSH."""
    f = request.form
    if not (legacy and f.get('persist') and f.get('host')):
        return
    q = SoftIOC.query.filter(SoftIOC.host == f['host'].strip())
    for i in q.all():
        if (i.ssh_user or '') == (f.get('ssh_user') or '').strip() and \
                str(i.ssh_port or '') == (f.get('ssh_port') or '').strip():
            i.ssh_legacy = max(ioc_utils.legacy_level(i.ssh_legacy), legacy)
    db.session.commit()


@admin_bp.route('/iocs/ssh-pubkey', methods=['POST'])
@login_required
@limiter.limit("20 per minute")
def ioc_ssh_pubkey():
    key, err = ioc_utils.ensure_public_key(rsa=bool(ioc_utils.legacy_level(request.form.get('ssh_legacy'))))
    if err:
        return jsonify(ok=False, message=err)
    return jsonify(ok=True, pubkey=key, message='Public key of the watchdog account.')


@admin_bp.route('/iocs/ssh-setup', methods=['POST'])
@login_required
@limiter.limit("10 per minute")
def ioc_ssh_setup():
    """One-time password login that installs the watchdog's public key on the host."""
    ok, msg, legacy = ioc_utils.install_ssh_key(request.form.get('host'), request.form.get('ssh_user'),
                                                request.form.get('ssh_port'), request.form.get('password'),
                                                request.form.get('ssh_legacy'))
    _persist_legacy(legacy)
    logger.info('SSH key setup for %s@%s by %s: %s', request.form.get('ssh_user') or '(default)',
                request.form.get('host'), current_user.username, 'ok' if ok else 'failed')
    return jsonify(ok=ok, message=msg, legacy=legacy, diag=_diag(ok, msg, legacy))


@admin_bp.route('/iocs/add', methods=['GET', 'POST'])
@admin_bp.route('/iocs/<int:ioc_id>/edit', methods=['GET', 'POST'])
@login_required
def ioc_form(ioc_id=None):
    ioc = SoftIOC.query.get_or_404(ioc_id) if ioc_id else SoftIOC()
    email_lists = EmailList.query.order_by(EmailList.name).all()
    categories = Category.query.order_by(Category.name).all()
    errors = {}

    if request.method == 'POST':
        f = request.form
        reason = _require_reason(f, errors)
        ioc.name = f.get('name', '').strip()
        ioc.description = f.get('description', '').strip() or None
        ioc.ioc_type = 'hard' if f.get('ioc_type') == 'hard' else 'soft'
        old_prefix = ioc.stats_prefix
        ioc.stats_prefix = f.get('stats_prefix', '').strip().rstrip(':') or None
        if ioc.stats_prefix != old_prefix:   # different PVs: forget the old heartbeat state
            ioc.hb_value = ioc.hb_changed_at = ioc.hb_bad_since = None
            ioc.ioc_uptime = ioc.ioc_started = ioc.ioc_cpu = None
            ioc.ioc_mem_used = ioc.ioc_mem_total = None
        ioc.notify_flag = 'notify_flag' in f
        was_enabled = ioc.enabled
        ioc.enabled = 'enabled' in f
        ioc.auto_enable = 'auto_enable' in f
        ioc.autostart = 'autostart' in f and not ioc.is_hard
        if ioc.enabled and was_enabled is False:
            ioc.status_since = None
        ioc.category_id = int(f['category_id']) if f.get('category_id') else None
        ioc.email_list_ids = f.getlist('email_list_id')
        ioc.confirm_delay = _parse_confirm_delay(f, errors)

        try:
            ioc.notify_interval = int(f.get('notify_interval', '3600').strip())
        except ValueError:
            ioc.notify_interval = 3600
        try:
            ioc.hb_timeout = int(f.get('hb_timeout', '30').strip() or 30)
            if ioc.hb_timeout < 5:
                raise ValueError
        except ValueError:
            errors['hb_timeout'] = 'Must be an integer ≥ 5 seconds.'

        if ioc.stats_prefix and not ioc_utils._SAFE_TOKEN.match(ioc.stats_prefix):
            errors['stats_prefix'] = 'Invalid prefix (letters, digits, . - _ : [ ] only).'
        if not ioc.name:
            errors['name'] = 'Name is required.'

        if ioc.is_hard:
            # Monitor-only: no host, SSH or commands
            ioc.host = ''
            ioc.ssh_user = ioc.ssh_port = ioc.working_dir = None
            ioc.ssh_legacy = 0
            ioc.start_command = ioc.stop_command = ioc.status_command = None
            ioc.procserv_port = None
            ioc.match_value = ''
            if not ioc.stats_prefix:
                errors['stats_prefix'] = 'A devIocStats prefix is required for hard IOCs.'
        else:
            ioc.host = f.get('host', '').strip() or 'localhost'
            ioc.ssh_user = f.get('ssh_user', '').strip() or None
            ioc.ssh_legacy = ioc_utils.legacy_level(f.get('ssh_legacy'))
            ioc.working_dir = f.get('working_dir', '').strip() or None
            ioc.start_command = f.get('start_command', '').strip() or None
            ioc.stop_command = f.get('stop_command', '').strip() or None
            ioc.match_value = f.get('match_value', '').strip()
            ioc.status_command = f.get('status_command', '').strip() or None
            ioc.procserv_port = None
            pp = f.get('procserv_port', '').strip()
            if pp:
                try:
                    ioc.procserv_port = int(pp)
                    if not 1 <= ioc.procserv_port <= 65535:
                        raise ValueError
                except ValueError:
                    errors['procserv_port'] = 'Must be a port number (1-65535).'
            if not ioc.match_value and ioc.procserv_port:
                ioc.match_value = f'procServ port {ioc.procserv_port}'
            port = f.get('ssh_port', '').strip()
            ioc.ssh_port = None
            if port:
                try:
                    ioc.ssh_port = int(port)
                    if not 1 <= ioc.ssh_port <= 65535:
                        raise ValueError
                except ValueError:
                    errors['ssh_port'] = 'Must be a port number (1-65535).'
            if not ioc.match_value:
                errors['match_value'] = 'Process match (or procServ port) is required.'
            if ioc.host.lower() not in ioc_utils.LOCAL_HOSTS and \
                    not ioc_utils.valid_host_fields(ioc.host, ioc.ssh_user):
                errors['host'] = 'Invalid host or SSH user (letters, digits, . - _ : only).'

        if not errors:
            if not ioc_id:
                db.session.add(ioc)
            _log_change('IOC', ioc.name, bool(ioc_id), reason)
            db.session.commit()
            flash(f'Soft-IOC "{ioc.name}" {"updated" if ioc_id else "added"}.', 'success')
            return redirect(url_for('admin.iocs'))

    return render_template('admin/ioc_form.html', ioc=ioc, ioc_id=ioc_id,
                           email_lists=email_lists, categories=categories, errors=errors)


@admin_bp.route('/iocs/<int:ioc_id>/delete', methods=['POST'])
@login_required
def ioc_delete(ioc_id):
    ioc = SoftIOC.query.get_or_404(ioc_id)
    name = ioc.name
    db.session.delete(ioc)
    db.session.commit()
    flash(f'Soft-IOC "{name}" deleted.', 'warning')
    return redirect(url_for('admin.iocs'))


@admin_bp.route('/iocs/<int:ioc_id>/toggle', methods=['POST'])
@login_required
def ioc_toggle(ioc_id):
    ioc = SoftIOC.query.get_or_404(ioc_id)
    ioc.enabled = not ioc.enabled
    if ioc.enabled:
        ioc.status_since = None
    db.session.commit()
    flash(f'Soft-IOC "{ioc.name}" monitor {"enabled" if ioc.enabled else "disabled"}.', 'info')
    return redirect(url_for('admin.iocs'))


def _stop_label(ioc):
    if ioc.stop_command:
        return ioc.stop_command
    if ioc.procserv_port:
        return f'kill procServ (port {ioc.procserv_port})'
    return f'pkill -f {ioc.match_value}'


def _log_ioc_action(ioc, action, command, success, output):
    db.session.add(ActionLog(
        admin_username=current_user.username, action=action,
        process_id=ioc.id, process_name=f'[IOC] {ioc.name} @ {ioc.host}',
        command=command or '', success=success, output=output))
    db.session.commit()


@admin_bp.route('/iocs/<int:ioc_id>/<action>', methods=['POST'])
@login_required
def ioc_control(ioc_id, action):
    if action not in ('start', 'stop', 'restart'):
        abort(404)
    ioc = SoftIOC.query.get_or_404(ioc_id)
    if ioc.is_hard:
        flash('Hard IOCs are monitor-only — they cannot be started or stopped here.', 'warning')
        return redirect(url_for('admin.iocs'))
    ioc.user_stopped = action == 'stop'   # an intentional stop is never auto-started
    if action == 'start':
        ok, out = ioc_utils.start_ioc(ioc)
        _log_ioc_action(ioc, 'START', ioc.start_command, ok, out)
    elif action == 'stop':
        ok, out = ioc_utils.stop_ioc(ioc)
        _log_ioc_action(ioc, 'STOP', _stop_label(ioc), ok, out)
    else:
        import time
        ok, out = ioc_utils.stop_ioc(ioc)
        _log_ioc_action(ioc, 'STOP', _stop_label(ioc), ok, out)
        time.sleep(2)
        ok2, out2 = ioc_utils.start_ioc(ioc)
        _log_ioc_action(ioc, 'START', ioc.start_command, ok2, out2)
        ok, out = ok2, f'stop: {out} | start: {out2}'
    flash(f'{action.capitalize()} {"succeeded" if ok else "failed"}: {out}',
          'success' if ok else 'danger')
    nxt = request.form.get('next', '')
    if not nxt.startswith('/') or nxt.startswith('//'):
        nxt = url_for('admin.iocs')
    return redirect(nxt)


# ---------------------------------------------------------------------------
# Action log
# ---------------------------------------------------------------------------

@admin_bp.route('/processes/action-log')
@login_required
def action_logs():
    page = request.args.get('page', 1, type=int)
    pagination = (ActionLog.query
                  .order_by(ActionLog.timestamp.desc())
                  .paginate(page=page, per_page=50, error_out=False))
    return render_template('admin/action_logs.html',
                           logs=pagination.items, pagination=pagination)


# ---------------------------------------------------------------------------
# Recipients (self-registration via invitation)
# ---------------------------------------------------------------------------

@admin_bp.route('/recipients')
@login_required
def recipients():
    email_lists  = EmailList.query.order_by(EmailList.name).all()
    all_recips   = (Recipient.query
                   .order_by(Recipient.email_list_id, Recipient.email).all())
    return render_template('admin/recipients.html',
                           recipients=all_recips, email_lists=email_lists,
                           carriers=CARRIERS)


@admin_bp.route('/recipients/invite', methods=['POST'])
@login_required
def recipients_invite():
    import re, secrets
    from datetime import timedelta

    list_id   = request.form.get('email_list_id', type=int)
    emails_raw = request.form.get('emails', '')

    if not list_id:
        flash('Please select an email list.', 'warning')
        return redirect(url_for('admin.recipients'))

    EmailList.query.get_or_404(list_id)

    addresses = list({e.strip().lower()
                      for e in re.split(r'[,\n\r\s]+', emails_raw) if '@' in e})
    if not addresses:
        flash('No valid email addresses entered.', 'warning')
        return redirect(url_for('admin.recipients'))

    cfg       = {r.key: r.value for r in SystemConfig.query.all()}
    site_url  = (cfg.get('site_url') or '').rstrip('/')
    site_name = cfg.get('site_name') or 'EPICS PV Watchdog'

    sent = skipped = 0
    for addr in addresses:
        existing = Recipient.query.filter_by(email=addr, email_list_id=list_id).first()
        if existing and existing.confirmed:
            skipped += 1
            continue
        token  = secrets.token_urlsafe(32)
        expiry = datetime.utcnow() + timedelta(days=7)
        if existing:
            existing.token        = token
            existing.token_expiry = expiry
        else:
            db.session.add(Recipient(email=addr, email_list_id=list_id,
                                     token=token, token_expiry=expiry))
        reg_url = f'{site_url}/register/{token}' if site_url else f'/register/{token}'
        subject = f'Invitation: Register for {site_name} notifications'
        body    = (
            f'You have been invited to receive alarm notifications from {site_name}.\n\n'
            f'Please register your contact details (name, phone, and carrier) '
            f'by visiting the link below:\n\n'
            f'  {reg_url}\n\n'
            f'This link expires in 7 days. Phone and carrier are optional but '
            f'enable SMS text alerts in addition to email.\n\n'
            f'If you did not expect this invitation, you can safely ignore this email.'
        )
        from ..email_utils import send_notification_email  # noqa: local import avoids circular
        send_notification_email([addr], subject, body, cfg)
        sent += 1

    db.session.commit()
    flash(f'Invitations sent: {sent}. Already registered (skipped): {skipped}.', 'success')
    return redirect(url_for('admin.recipients'))


@admin_bp.route('/recipients/<int:rec_id>/resend', methods=['POST'])
@login_required
def recipient_resend(rec_id):
    import secrets
    from datetime import timedelta
    r = Recipient.query.get_or_404(rec_id)
    if r.confirmed:
        flash(f'{r.email} has already registered.', 'info')
        return redirect(url_for('admin.recipients'))
    r.token        = secrets.token_urlsafe(32)
    r.token_expiry = datetime.utcnow() + timedelta(days=7)
    db.session.commit()
    cfg       = {row.key: row.value for row in SystemConfig.query.all()}
    site_url  = (cfg.get('site_url') or '').rstrip('/')
    site_name = cfg.get('site_name') or 'EPICS PV Watchdog'
    reg_url   = f'{site_url}/register/{r.token}' if site_url else f'/register/{r.token}'
    subject   = f'Invitation: Register for {site_name} notifications'
    body      = (
        f'You have been invited to receive alarm notifications from {site_name}.\n\n'
        f'Please register your contact details by visiting:\n\n'
        f'  {reg_url}\n\n'
        f'This link expires in 7 days.'
    )
    from ..email_utils import send_notification_email
    send_notification_email([r.email], subject, body, cfg)
    flash(f'Invitation resent to {r.email}.', 'success')
    return redirect(url_for('admin.recipients'))


@admin_bp.route('/recipients/<int:rec_id>/delete', methods=['POST'])
@login_required
def recipient_delete(rec_id):
    r = Recipient.query.get_or_404(rec_id)
    db.session.delete(r)
    db.session.commit()
    flash('Recipient removed.', 'success')
    return redirect(url_for('admin.recipients'))


# ---------------------------------------------------------------------------
# PV Change History
# ---------------------------------------------------------------------------

@admin_bp.route('/pv-history')
@login_required
def pv_history():
    page = request.args.get('page', 1, type=int)
    pv_filter = request.args.get('pv', '').strip()
    q = PVChangeHistory.query.order_by(PVChangeHistory.changed_at.desc())
    if pv_filter:
        q = q.filter(PVChangeHistory.pv_name.ilike(f'%{pv_filter}%'))
    pagination = q.paginate(page=page, per_page=50, error_out=False)
    return render_template('admin/pv_history.html',
                           entries=pagination.items,
                           pagination=pagination,
                           pv_filter=pv_filter)


@admin_bp.route('/pv-history/<int:hist_id>/restore', methods=['POST'])
@login_required
def pv_history_restore(hist_id):
    entry = PVChangeHistory.query.get_or_404(hist_id)
    pv = PVMonitor.query.get(entry.pv_id)
    if pv is None:
        flash('Cannot restore: the PV no longer exists.', 'danger')
        return redirect(url_for('admin.pv_history'))
    old = json.loads(entry.old_values)
    pre_snap = _pv_snapshot(pv)
    pv.alias               = old.get('alias')
    pv.description         = old.get('description')
    pv.condition_op        = old['condition_op']
    pv.condition_value     = old['condition_value']
    pv.condition_value2    = old.get('condition_value2')
    pv.condition_clear_value = old.get('condition_clear_value')
    pv.alarm_delay         = old.get('alarm_delay', 0)
    pv.clear_delay         = old.get('clear_delay', 0)
    pv.pending_since       = None
    pv.category_id         = old.get('category_id')
    pv.email_list_ids      = old.get('email_list_ids', [old.get('email_list_id')])
    pv.confirm_delay       = old.get('confirm_delay')
    pv.roc_enabled         = old.get('roc_enabled', False)
    pv.roc_window          = old.get('roc_window')
    pv.roc_threshold       = old.get('roc_threshold')
    pv.roc_direction       = old.get('roc_direction', 'either')
    pv.roc_unit            = old.get('roc_unit', 'abs')
    pv.enabled             = old['enabled']
    pv.auto_enable         = old['auto_enable']
    pv.notify_flag         = old['notify_flag']
    pv.notify_on_disconnect = old['notify_on_disconnect']
    pv.notify_interval     = old['notify_interval']
    _record_pv_history(pv, pre_snap, _pv_snapshot(pv), 'restore')
    db.session.commit()
    cfg = {c.key: c.value for c in SystemConfig.query.all()}
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
    tz_name = cfg.get('timezone') or 'UTC'
    try:
        tz = ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, KeyError):
        tz = ZoneInfo('UTC')
        tz_name = 'UTC'
    ts = entry.changed_at.replace(tzinfo=ZoneInfo('UTC')).astimezone(tz).strftime('%Y-%m-%d %H:%M:%S')
    flash(f'Restored "{pv.pv_name}" to its state from {ts} ({tz_name}).', 'success')
    return redirect(url_for('admin.pv_history'))


# ---------------------------------------------------------------------------
# Server health (the computer the watchdog runs on)
# ---------------------------------------------------------------------------

def _set_config(key, value):
    row = SystemConfig.query.filter_by(key=key).first()
    if row:
        row.value = value
    else:
        db.session.add(SystemConfig(key=key, value=value))


@admin_bp.route('/health')
@login_required
def health():
    import socket
    cfg = {r.key: r.value for r in SystemConfig.query.all()}
    return render_template('admin/health.html', hostname=socket.gethostname(),
                           checks=HealthCheck.query.order_by(HealthCheck.key).all(),
                           email_lists=EmailList.query.order_by(EmailList.name).all(),
                           email_list_id=cfg.get('health_email_list_id', ''),
                           ignore_units=cfg.get('health_ignore_units', ''))


@admin_bp.route('/health/save', methods=['POST'])
@login_required
def health_save():
    f = request.form
    errors = []

    def num(name):
        v = f.get(name, '').strip()
        if not v:
            return None
        try:
            return float(v)
        except ValueError:
            errors.append(name)
            return None

    for hc in HealthCheck.query.all():
        warn, crit = num(f'warn_{hc.id}'), num(f'crit_{hc.id}')
        if warn is not None and crit is not None and crit < warn:
            errors.append(hc.label)
            continue
        hc.warn, hc.crit = warn, crit
        hc.enabled = f'enabled_{hc.id}' in f
    elist = f.get('email_list_id', '')
    _set_config('health_email_list_id', elist if elist.isdigit() else '')
    _set_config('health_ignore_units', ' '.join(f.get('ignore_units', '').replace(',', ' ').split()))
    if errors:
        db.session.rollback()
        flash('Not saved — thresholds must be numbers, with Critical >= Warning: ' + ', '.join(errors), 'danger')
    else:
        db.session.commit()
        flash('Health settings saved.', 'success')
    return redirect(url_for('admin.health'))


@admin_bp.route('/health/check', methods=['POST'])
@login_required
def health_check_now():
    from flask import current_app
    from .. import watchdog
    watchdog.check_health(current_app._get_current_object())
    flash('Health checked.', 'success')
    return redirect(url_for('admin.health'))
