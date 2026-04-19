import os, json, re, io, subprocess, tempfile
from datetime import datetime, timedelta, timezone
from collections import defaultdict
from pathlib import Path

from flask import (Flask, render_template, request, jsonify,
                   redirect, url_for, session, flash, abort)
from flask_sqlalchemy import SQLAlchemy
from werkzeug.security import generate_password_hash, check_password_hash
from dotenv import load_dotenv
from apscheduler.schedulers.background import BackgroundScheduler
import atexit

load_dotenv()

# Load templates from the dedicated templates directory.
app = Flask(__name__, template_folder='templates')

REQUIRED_TEMPLATES = (
    'base.html',
    'login.html',
    'register.html',
    'home.html',
    'groups.html',
    'group_detail.html',
    'friends.html',
    'friend_detail.html',
    'profile.html',
)


def validate_required_templates():
    template_dir = os.path.join(app.root_path, app.template_folder or 'templates')
    missing = [name for name in REQUIRED_TEMPLATES
               if not os.path.isfile(os.path.join(template_dir, name))]
    if missing:
        missing_list = '\n'.join(f' - {name}' for name in missing)
        raise RuntimeError(
            'Missing required Flask templates.\n'
            f'Template folder: {template_dir}\n'
            f'Missing files:\n{missing_list}'
        )


validate_required_templates()

app.config['SECRET_KEY']                  = os.environ['SECRET_KEY']
app.config['SQLALCHEMY_DATABASE_URI']     = os.getenv('DATABASE_URL', 'sqlite:///cashfrog_v3.db')
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
app.config['PERMANENT_SESSION_LIFETIME']  = timedelta(days=30)

db = SQLAlchemy(app)

CURRENCY_OPTIONS = [
    ('PKR', 'PKR - Pakistani Rupee'),
    ('USD', 'USD - US Dollar'),
    ('AED', 'AED - UAE Dirham'),
    ('GBP', 'GBP - British Pound'),
    ('EUR', 'EUR - Euro'),
    ('SAR', 'SAR - Saudi Riyal'),
    ('QAR', 'QAR - Qatari Riyal'),
    ('OMR', 'OMR - Omani Rial'),
    ('BHD', 'BHD - Bahraini Dinar'),
    ('KWD', 'KWD - Kuwaiti Dinar'),
    ('INR', 'INR - Indian Rupee'),
    ('BDT', 'BDT - Bangladeshi Taka'),
    ('LKR', 'LKR - Sri Lankan Rupee'),
    ('MYR', 'MYR - Malaysian Ringgit'),
    ('SGD', 'SGD - Singapore Dollar'),
    ('CAD', 'CAD - Canadian Dollar'),
    ('AUD', 'AUD - Australian Dollar'),
    ('NZD', 'NZD - New Zealand Dollar'),
    ('JPY', 'JPY - Japanese Yen'),
    ('CNY', 'CNY - Chinese Yuan'),
]

PHONE_COUNTRY_CODES = [
    ('+92', 'Pakistan (+92)'),
    ('+1', 'United States / Canada (+1)'),
    ('+44', 'United Kingdom (+44)'),
    ('+971', 'United Arab Emirates (+971)'),
    ('+966', 'Saudi Arabia (+966)'),
    ('+974', 'Qatar (+974)'),
    ('+965', 'Kuwait (+965)'),
    ('+968', 'Oman (+968)'),
    ('+973', 'Bahrain (+973)'),
    ('+91', 'India (+91)'),
    ('+880', 'Bangladesh (+880)'),
    ('+94', 'Sri Lanka (+94)'),
    ('+60', 'Malaysia (+60)'),
    ('+65', 'Singapore (+65)'),
    ('+61', 'Australia (+61)'),
]


@app.context_processor
def inject_reference_data():
    return {
        'currency_options': CURRENCY_OPTIONS,
        'phone_country_codes': PHONE_COUNTRY_CODES,
    }


def split_phone_value(raw_value):
    value = (raw_value or '').strip()
    if not value:
        return '+92', ''
    if value.startswith('+'):
        for code, _ in sorted(PHONE_COUNTRY_CODES, key=lambda item: len(item[0]), reverse=True):
            if value.startswith(code):
                return code, value[len(code):]
        return '+92', value.lstrip('+')
    digits = ''.join(ch for ch in value if ch.isdigit())
    return '+92', digits


def normalize_phone(country_code, local_number):
    code = (country_code or '+92').strip()
    if not code.startswith('+'):
        code = f'+{code.lstrip("+")}'
    digits = ''.join(ch for ch in (local_number or '') if ch.isdigit())
    if not digits:
        return ''
    return f'{code}{digits}'


def group_has_unsettled_debts(group_id):
    net, _ = group_balances(group_id)
    return any(abs(value) > 0.01 for value in net.values())


def user_in_group(user_id, group_id):
    return GroupMember.query.filter_by(user_id=user_id, group_id=group_id).first() is not None


def allowed_receipt_filename(filename):
    extension = Path(filename or '').suffix.lower().lstrip('.')
    return extension in {'png', 'jpg', 'jpeg', 'webp'}


def extract_receipt_text(file_storage):
    if not file_storage or not file_storage.filename:
        return {'text': '', 'title': '', 'amount': None, 'category': 'other', 'note': ''}

    if not allowed_receipt_filename(file_storage.filename):
        return {'text': '', 'title': '', 'amount': None, 'category': 'other', 'note': 'Unsupported receipt file type.'}

    raw_bytes = file_storage.read()
    file_storage.stream.seek(0)

    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix=Path(file_storage.filename).suffix) as temp_file:
            temp_file.write(raw_bytes)
            temp_path = temp_file.name
        try:
            result = subprocess.run(
                [r"C:\Program Files\Tesseract-OCR\tesseract.exe", temp_path, 'stdout', '--oem', '3', '--psm', '6'],
                capture_output=True,
                text=True,
                check=False,
                timeout=30,
            )
            ocr_text = (result.stdout or '').strip()
        finally:
            try:
                os.unlink(temp_path)
            except OSError:
                pass
    except Exception:
        ocr_text = ''

    lines = [line.strip() for line in ocr_text.splitlines() if line.strip()]
    title = lines[0][:120] if lines else ''
    lower_text = ocr_text.lower()

    category = 'other'
    category_keywords = {
        'rent': ['rent', 'lease'],
        'food': ['restaurant', 'cafe', 'pizza', 'burger', 'dine', 'food', 'meal', 'grocer', 'supermarket'],
        'util': ['electric', 'internet', 'wifi', 'bill', 'utility', 'gas', 'water', 'power'],
        'travel': ['uber', 'careem', 'taxi', 'ride', 'travel', 'flight', 'bus', 'train'],
    }
    for key, keywords in category_keywords.items():
        if any(word in lower_text for word in keywords):
            category = key
            break

    amounts = []
    for match in re.findall(r'(?:rs\.?|pk\s?r|pkr)?\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)', ocr_text, flags=re.I):
        try:
            amounts.append(float(match.replace(',', '')))
        except ValueError:
            continue
    amount = max(amounts) if amounts else None

    return {
        'text': ocr_text.strip(),
        'title': title,
        'amount': round(amount, 2) if amount is not None else None,
        'category': category,
        'note': 'OCR extracted from receipt image.' if ocr_text.strip() else '',
    }


# â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€ MODELS â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

class User(db.Model):
    id             = db.Column(db.Integer, primary_key=True)
    username       = db.Column(db.String(40),  unique=True, nullable=False)
    full_name      = db.Column(db.String(100), nullable=False)
    email          = db.Column(db.String(120), unique=True, nullable=False)
    phone          = db.Column(db.String(20),  nullable=False)
    password_hash  = db.Column(db.String(256), nullable=False)
    # payment handles â€” stored for display only in v2, NOT used to move money
    jazzcash       = db.Column(db.String(20),  nullable=False)   # required
    easypaisa      = db.Column(db.String(20),  default='')
    bank_name      = db.Column(db.String(60),  default='')
    iban           = db.Column(db.String(34),  default='')
    raast_id       = db.Column(db.String(20),  default='')
    default_currency = db.Column(db.String(5), default='PKR')
    avatar_color   = db.Column(db.String(7),   default='#00C48C')
    created_at     = db.Column(db.DateTime,    default=lambda: datetime.now(timezone.utc))

    def set_password(self, pw):
        self.password_hash = generate_password_hash(pw)

    def check_password(self, pw):
        return check_password_hash(self.password_hash, pw)

    @property
    def initials(self):
        parts = self.full_name.strip().split()
        return (parts[0][0] + (parts[-1][0] if len(parts) > 1 else '')).upper()


class Group(db.Model):
    id               = db.Column(db.Integer, primary_key=True)
    name             = db.Column(db.String(100), nullable=False)
    description      = db.Column(db.String(255), default='')
    default_currency = db.Column(db.String(5),   default='PKR')
    created_by       = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    created_at       = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    members          = db.relationship('GroupMember', backref='group', lazy=True, cascade='all,delete')
    expenses         = db.relationship('Expense',     backref='group', lazy=True, cascade='all,delete')


class GroupMember(db.Model):
    id        = db.Column(db.Integer, primary_key=True)
    group_id  = db.Column(db.Integer, db.ForeignKey('group.id'), nullable=False)
    user_id   = db.Column(db.Integer, db.ForeignKey('user.id'),  nullable=False)
    is_admin  = db.Column(db.Boolean, default=False)
    joined_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    user      = db.relationship('User', foreign_keys=[user_id])
    __table_args__ = (db.UniqueConstraint('group_id', 'user_id'),)


class Expense(db.Model):
    id          = db.Column(db.Integer, primary_key=True)
    group_id    = db.Column(db.Integer, db.ForeignKey('group.id'), nullable=False)
    title       = db.Column(db.String(120), nullable=False)
    amount      = db.Column(db.Float,       nullable=False)
    currency    = db.Column(db.String(5),   default='PKR')
    paid_by_id  = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    category    = db.Column(db.String(30),  default='other')
    note        = db.Column(db.String(255), default='')
    split_type  = db.Column(db.String(20),  default='equal')  # equal|percentage|exact
    created_at  = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    paid_by     = db.relationship('User', foreign_keys=[paid_by_id])
    splits      = db.relationship('ExpenseSplit', backref='expense', lazy=True, cascade='all,delete')


class ExpenseSplit(db.Model):
    id          = db.Column(db.Integer, primary_key=True)
    expense_id  = db.Column(db.Integer, db.ForeignKey('expense.id'), nullable=False)
    user_id     = db.Column(db.Integer, db.ForeignKey('user.id'),    nullable=False)
    amount_owed = db.Column(db.Float,   nullable=False)
    user        = db.relationship('User', foreign_keys=[user_id])


class Friendship(db.Model):
    id         = db.Column(db.Integer, primary_key=True)
    user_id    = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    friend_id  = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    status     = db.Column(db.String(20), default='accepted')  # accepted|pending
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    friend     = db.relationship('User', foreign_keys=[friend_id])
    __table_args__ = (db.UniqueConstraint('user_id', 'friend_id'),)


class FriendRequest(db.Model):
    id          = db.Column(db.Integer, primary_key=True)
    sender_id   = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    receiver_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    created_at  = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    sender      = db.relationship('User', foreign_keys=[sender_id])
    receiver    = db.relationship('User', foreign_keys=[receiver_id])
    __table_args__ = (db.UniqueConstraint('sender_id', 'receiver_id'),)


class Notification(db.Model):
    id          = db.Column(db.Integer, primary_key=True)
    user_id     = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    message     = db.Column(db.String(300), nullable=False)
    notif_type  = db.Column(db.String(20),  default='info')   # info|warning|urgent
    is_read     = db.Column(db.Boolean,     default=False)
    days_unpaid = db.Column(db.Integer,     default=0)
    expense_id  = db.Column(db.Integer,     nullable=True)
    group_id    = db.Column(db.Integer,     nullable=True)
    created_at  = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))


class Activity(db.Model):
    id          = db.Column(db.Integer, primary_key=True)
    user_id     = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    description = db.Column(db.String(300), nullable=False)
    group_id    = db.Column(db.Integer, nullable=True)
    created_at  = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))

# â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€ AUTH HELPERS â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

def login_required(f):
    from functools import wraps
    @wraps(f)
    def decorated(*args, **kwargs):
        if 'user_id' not in session:
            return redirect(url_for('login'))
        return f(*args, **kwargs)
    return decorated

def current_user():
    if 'user_id' in session:
        return db.session.get(User, session['user_id'])
    return None

# â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€ BALANCE ENGINE â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

def group_balances(group_id):
    """
    Returns (net_map, transactions).
    net_map[user_id] = float  â€” positive means owed money, negative means owes money.
    transactions = list of {from_id, from_name, to_id, to_name, amount}
    Minimum-transactions algorithm: at most N-1 transfers for N people.
    """
    members   = GroupMember.query.filter_by(group_id=group_id).all()
    member_ids = {m.user_id for m in members}
    expenses  = Expense.query.filter_by(group_id=group_id).all()

    net = defaultdict(float)
    for exp in expenses:
        for sp in exp.splits:
            if sp.user_id in member_ids:
                net[sp.user_id] -= sp.amount_owed
        net[exp.paid_by_id] += exp.amount

    # Simplify: greedy creditor-debtor matching
    creditors = sorted([(v, k) for k, v in net.items() if v >  0.01], reverse=True)
    debtors   = sorted([(-v,k) for k, v in net.items() if v < -0.01], reverse=True)
    creditors = list(creditors)
    debtors   = list(debtors)

    user_map = {m.user_id: m.user for m in members}
    transactions = []
    ci = di = 0
    while ci < len(creditors) and di < len(debtors):
        ca, cid = creditors[ci]
        da, did = debtors[di]
        amt = round(min(ca, da), 2)
        transactions.append({
            'from_id':   did,
            'from_name': user_map[did].full_name if did in user_map else '?',
            'to_id':     cid,
            'to_name':   user_map[cid].full_name if cid in user_map else '?',
            'amount':    amt,
        })
        creditors[ci] = (round(ca - amt, 2), cid)
        debtors[di]   = (round(da - amt, 2), did)
        if creditors[ci][0] < 0.01: ci += 1
        if debtors[di][0]   < 0.01: di += 1

    return dict(net), transactions


def user_global_balances(user_id):
    """
    Aggregate across all groups: returns {other_user_id: net_amount}.
    Positive = other user owes me. Negative = I owe other user.
    """
    memberships = GroupMember.query.filter_by(user_id=user_id).all()
    aggregate = defaultdict(float)
    for gm in memberships:
        net, txns = group_balances(gm.group_id)
        for t in txns:
            if t['from_id'] == user_id:
                aggregate[t['to_id']] -= t['amount']
            elif t['to_id'] == user_id:
                aggregate[t['from_id']] += t['amount']
    return dict(aggregate)

# â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€ NOTIFICATION HELPERS â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

def push_notif(user_id, message, notif_type='info', expense_id=None, group_id=None, days=0):
    n = Notification(user_id=user_id, message=message, notif_type=notif_type,
                     expense_id=expense_id, group_id=group_id, days_unpaid=days)
    db.session.add(n)

def log_activity(user_id, description, group_id=None):
    a = Activity(user_id=user_id, description=description, group_id=group_id)
    db.session.add(a)

# â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€ BACKGROUND SCHEDULER â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
# Runs server-side in UTC. Checks for unpaid debts and fires reminders.

def run_reminder_job():
    with app.app_context():
        now = datetime.now(timezone.utc)
        expenses = Expense.query.all()
        for exp in expenses:
            age_days = (now - exp.created_at.replace(tzinfo=timezone.utc)).days
            if age_days not in (3, 10):
                continue
            for sp in exp.splits:
                if sp.user_id == exp.paid_by_id:
                    continue  # payer doesn't owe themselves
                if age_days == 3:
                    msg = (f"Reminder: You owe {exp.currency} {sp.amount_owed:,.0f} to "
                           f"{exp.paid_by.full_name} for '{exp.title}' (3 days overdue).")
                    push_notif(sp.user_id, msg, 'warning', exp.id, exp.group_id, days=3)
                elif age_days == 10:
                    msg = (f"URGENT: {exp.currency} {sp.amount_owed:,.0f} owed to "
                           f"{exp.paid_by.full_name} for '{exp.title}' is 10 days overdue.")
                    push_notif(sp.user_id, msg, 'urgent', exp.id, exp.group_id, days=10)
        db.session.commit()

scheduler = BackgroundScheduler(timezone='UTC')
scheduler.add_job(run_reminder_job, 'interval', hours=24, id='daily_reminders')
scheduler.start()
atexit.register(lambda: scheduler.shutdown())

# â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€ AUTH ROUTES â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

@app.route('/')
def root():
    if 'user_id' in session:
        return redirect(url_for('home'))
    return redirect(url_for('login'))

@app.route('/login', methods=['GET','POST'])
def login():
    if 'user_id' in session:
        return redirect(url_for('home'))
    if request.method == 'POST':
        identifier = request.form.get('identifier','').strip()
        password   = request.form.get('password','')
        u = User.query.filter(
            (User.email == identifier) | (User.username == identifier)
        ).first()
        if u and u.check_password(password):
            session.permanent = True
            session['user_id'] = u.id
            return redirect(url_for('home'))
        flash('Incorrect username/email or password.', 'error')
    return render_template('login.html')

@app.route('/register', methods=['GET','POST'])
def register():
    if 'user_id' in session:
        return redirect(url_for('home'))
    if request.method == 'POST':
        f = request.form
        errors = []
        if User.query.filter_by(username=f['username'].strip()).first():
            errors.append('Username already taken.')
        if User.query.filter_by(email=f['email'].strip().lower()).first():
            errors.append('Email already registered.')
        if f['password'] != f['confirm_password']:
            errors.append('Passwords do not match.')
        if len(f['password']) < 8:
            errors.append('Password must be at least 8 characters.')
        if errors:
            for e in errors:
                flash(e, 'error')
            phone_country, phone_number = split_phone_value(f.get('phone', ''))
            jazzcash_country, jazzcash_number = split_phone_value(f.get('jazzcash', f.get('phone', '')))
            return render_template('register.html', form=f,
                                   phone_country=phone_country, phone_number=phone_number,
                                   jazzcash_country=jazzcash_country, jazzcash_number=jazzcash_number)

        phone = normalize_phone(f.get('phone_country', '+92'), f.get('phone_number', '')) or f.get('phone', '').strip()
        jazzcash = normalize_phone(f.get('jazzcash_country', f.get('phone_country', '+92')),
                                   f.get('jazzcash_number', ''))
        if not phone:
            flash('Phone number is required.', 'error')
            return render_template('register.html', form=f)
        if not jazzcash:
            jazzcash = phone

        import random
        colors = ['#00C48C','#3B7DFF','#FF6B6B','#FFB020','#9B59B6','#E74C3C']
        u = User(
            username=f['username'].strip(),
            full_name=f['full_name'].strip(),
            email=f['email'].strip().lower(),
            phone=phone,
            jazzcash=jazzcash,
            easypaisa=f.get('easypaisa','').strip(),
            bank_name=f.get('bank_name','').strip(),
            iban=f.get('iban','').strip(),
            raast_id=f.get('raast_id','').strip(),
            default_currency=f.get('default_currency','PKR'),
            avatar_color=random.choice(colors),
        )
        u.set_password(f['password'])
        db.session.add(u)
        db.session.commit()
        session.permanent = True
        session['user_id'] = u.id
        flash('Account created! Welcome to CashFrog.', 'success')
        return redirect(url_for('home'))
    return render_template('register.html', form={}, phone_country='+92', phone_number='',
                           jazzcash_country='+92', jazzcash_number='')

@app.route('/logout')
def logout():
    session.clear()
    return redirect(url_for('login'))

# â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€ HOME â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

@app.route('/home')
@login_required
def home():
    u = current_user()
    balances = user_global_balances(u.id)
    owed_to_me   = {uid: amt for uid, amt in balances.items() if amt >  0.01}
    i_owe        = {uid: amt for uid, amt in balances.items() if amt < -0.01}
    total_owed   = sum(owed_to_me.values())
    total_i_owe  = sum(abs(v) for v in i_owe.values())

    user_map = {}
    for uid in list(owed_to_me) + list(i_owe):
        user_map[uid] = db.session.get(User, uid)

    activities = Activity.query.filter_by(user_id=u.id)\
                                .order_by(Activity.created_at.desc()).limit(30).all()

    notifs = Notification.query.filter_by(user_id=u.id, is_read=False)\
                                .order_by(Notification.created_at.desc()).all()
    urgent = [n for n in notifs if n.notif_type == 'urgent']

    return render_template('home.html', user=u,
                           owed_to_me=owed_to_me, i_owe=i_owe,
                           total_owed=total_owed, total_i_owe=total_i_owe,
                           user_map=user_map, activities=activities,
                           notifs=notifs, urgent=urgent)

# â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€ GROUPS â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

@app.route('/groups')
@login_required
def groups():
    u = current_user()
    memberships = GroupMember.query.filter_by(user_id=u.id).all()
    my_groups = []
    for gm in memberships:
        g = gm.group
        _, txns = group_balances(g.id)
        my_debt   = sum(t['amount'] for t in txns if t['from_id'] == u.id)
        my_credit = sum(t['amount'] for t in txns if t['to_id']   == u.id)
        my_groups.append({'group': g, 'debt': my_debt, 'credit': my_credit})
    my_groups.sort(key=lambda x: x['group'].created_at, reverse=True)
    return render_template('groups.html', user=u, my_groups=my_groups)

@app.route('/groups/new', methods=['POST'])
@login_required
def create_group():
    u = current_user()
    name = request.form.get('name','').strip()
    if not name:
        flash('Group name is required.', 'error')
        return redirect(url_for('groups'))
    g = Group(name=name,
              description=request.form.get('description','').strip(),
              default_currency=request.form.get('currency', u.default_currency),
              created_by=u.id)
    db.session.add(g)
    db.session.flush()
    gm = GroupMember(group_id=g.id, user_id=u.id, is_admin=True)
    db.session.add(gm)
    log_activity(u.id, f'You created group "{g.name}"', group_id=g.id)
    db.session.commit()
    return redirect(url_for('group_detail', gid=g.id))

@app.route('/groups/<int:gid>')
@login_required
def group_detail(gid):
    u   = current_user()
    g   = Group.query.get_or_404(gid)
    gm  = GroupMember.query.filter_by(group_id=gid, user_id=u.id).first()
    if not gm:
        abort(403)
    net, txns = group_balances(gid)
    expenses  = Expense.query.filter_by(group_id=gid)\
                              .order_by(Expense.created_at.desc()).all()
    members   = GroupMember.query.filter_by(group_id=gid).all()
    total_exp = sum(e.amount for e in expenses)

    # per-member totals
    paid_map  = defaultdict(float)
    owed_map  = defaultdict(float)
    for e in expenses:
        paid_map[e.paid_by_id] += e.amount
        for sp in e.splits:
            owed_map[sp.user_id] += sp.amount_owed

    member_stats = []
    for m in members:
        member_stats.append({
            'user':   m.user,
            'paid':   round(paid_map[m.user_id], 2),
            'owes':   round(owed_map[m.user_id], 2),
            'net':    round(net.get(m.user_id, 0), 2),
        })

    return render_template('group_detail.html', user=u, group=g,
                           members=members, member_stats=member_stats,
                           expenses=expenses, transactions=txns,
                           total_exp=total_exp, is_admin=gm.is_admin)

@app.route('/groups/<int:gid>/delete', methods=['POST'])
@login_required
def delete_group(gid):
    u  = current_user()
    g  = Group.query.get_or_404(gid)
    gm = GroupMember.query.filter_by(group_id=gid, user_id=u.id, is_admin=True).first()
    if not gm:
        flash('Only the group admin can delete this group.', 'error')
        return redirect(url_for('groups'))
    if group_has_unsettled_debts(gid):
        flash('Settle all balances before deleting this group.', 'error')
        return redirect(url_for('group_detail', gid=gid))
    db.session.delete(g)
    db.session.commit()
    flash(f'Group "{g.name}" deleted.', 'success')
    return redirect(url_for('groups'))

@app.route('/groups/<int:gid>/add_member', methods=['POST'])
@login_required
def add_member_to_group(gid):
    u = current_user()
    g = Group.query.get_or_404(gid)
    if not GroupMember.query.filter_by(group_id=gid, user_id=u.id).first():
        abort(403)
    identifier = request.form.get('identifier','').strip()
    add_friend  = request.form.get('add_friend') == '1'
    target = User.query.filter(
        (User.username == identifier) |
        (User.email    == identifier) |
        (User.phone    == identifier)
    ).first()
    if not target:
        flash(f'No user found with username/email/phone "{identifier}".', 'error')
        return redirect(url_for('group_detail', gid=gid))
    if GroupMember.query.filter_by(group_id=gid, user_id=target.id).first():
        flash(f'{target.full_name} is already in this group.', 'error')
        return redirect(url_for('group_detail', gid=gid))
    gm = GroupMember(group_id=gid, user_id=target.id)
    db.session.add(gm)
    log_activity(u.id,      f'You added {target.full_name} to "{g.name}"', group_id=gid)
    log_activity(target.id, f'You were added to group "{g.name}"',          group_id=gid)
    push_notif(target.id, f'{u.full_name} added you to group "{g.name}"',
               'info', group_id=gid)
    if add_friend:
        if not Friendship.query.filter_by(user_id=u.id, friend_id=target.id, status='accepted').first():
            incoming = FriendRequest.query.filter_by(sender_id=target.id, receiver_id=u.id).first()
            if incoming:
                db.session.delete(incoming)
                db.session.add(Friendship(user_id=u.id, friend_id=target.id, status='accepted'))
                db.session.add(Friendship(user_id=target.id, friend_id=u.id, status='accepted'))
                push_notif(target.id, f'{u.full_name} accepted your friend request. You are now friends.', 'info')
            elif not FriendRequest.query.filter_by(sender_id=u.id, receiver_id=target.id).first():
                db.session.add(FriendRequest(sender_id=u.id, receiver_id=target.id))
                push_notif(target.id, f'{u.full_name} sent you a friend request.', 'info')
    db.session.commit()
    flash(f'{target.full_name} added to group.', 'success')
    return redirect(url_for('group_detail', gid=gid))

@app.route('/groups/<int:gid>/remove_member/<int:uid>', methods=['POST'])
@login_required
def remove_member(gid, uid):
    me = current_user()
    gm_admin = GroupMember.query.filter_by(group_id=gid, user_id=me.id, is_admin=True).first()
    if not gm_admin and me.id != uid:
        abort(403)
    gm = GroupMember.query.filter_by(group_id=gid, user_id=uid).first_or_404()
    if group_has_unsettled_debts(gid):
        flash('Settle all balances before removing members.', 'error')
        return redirect(url_for('group_detail', gid=gid))
    db.session.delete(gm)
    db.session.commit()
    return redirect(url_for('group_detail', gid=gid))

# â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€ EXPENSES â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

@app.route('/groups/<int:gid>/expenses/add', methods=['POST'])
@login_required
def add_expense(gid):
    u = current_user()
    g = Group.query.get_or_404(gid)
    if not GroupMember.query.filter_by(group_id=gid, user_id=u.id).first():
        abort(403)

    title_raw  = request.form.get('title','').strip()
    amount_raw = request.form.get('amount','').strip()
    amount     = float(amount_raw) if amount_raw else 0
    paid_by_raw = request.form.get('paid_by_id','').strip()
    paid_by_id = int(paid_by_raw) if paid_by_raw else 0
    split_type = request.form.get('split_type', 'equal')
    category   = request.form.get('category', 'other')
    note       = request.form.get('note','').strip()
    currency   = request.form.get('currency', g.default_currency or u.default_currency)
    split_ids  = [int(x) for x in request.form.getlist('split_ids')]
    member_ids = {m.user_id for m in GroupMember.query.filter_by(group_id=gid).all()}
    receipt    = request.files.get('receipt_image')

    receipt_data = extract_receipt_text(receipt)
    if receipt_data['title'] and not title_raw:
        title_raw = receipt_data['title']
    if receipt_data['amount'] is not None and amount <= 0:
        amount = float(receipt_data['amount'])
    if receipt_data['category'] and category == 'other':
        category = receipt_data['category']
    if receipt_data['text'] and not note:
        note = receipt_data['note'] or receipt_data['text'][:255]

    title = title_raw
    if not set(split_ids).issubset(member_ids):
        flash('Split members must belong to this group.', 'error')
        return redirect(url_for('group_detail', gid=gid))

    if paid_by_id not in member_ids:
        flash('Paid by must be a member of this group.', 'error')
        return redirect(url_for('group_detail', gid=gid))

    if not title or amount <= 0 or not split_ids:
        flash('Please fill in all required fields.', 'error')
        return redirect(url_for('group_detail', gid=gid))

    exp = Expense(group_id=gid, title=title, amount=amount,
                  currency=currency, paid_by_id=paid_by_id,
                  category=category, note=note, split_type=split_type)
    db.session.add(exp)
    db.session.flush()

    # â”€â”€ splitting logic â”€â”€
    if split_type == 'equal':
        share = round(amount / len(split_ids), 2)
        remainder = round(amount - share * len(split_ids), 2)
        for i, uid in enumerate(split_ids):
            owed = share + (remainder if i == 0 else 0)
            db.session.add(ExpenseSplit(expense_id=exp.id, user_id=uid, amount_owed=owed))

    elif split_type == 'percentage':
        percents = {int(k.split('_')[1]): float(v)
                    for k, v in request.form.items() if k.startswith('pct_')}
        selected = [uid for uid in split_ids if uid in percents]
        total_pct = round(sum(percents.get(uid, 0) for uid in selected), 2)
        if len(selected) != len(split_ids) or abs(total_pct - 100.0) > 0.01:
            flash('Percent shares must total 100%.', 'error')
            return redirect(url_for('group_detail', gid=gid))
        for uid in split_ids:
            pct = percents.get(uid, 0)
            db.session.add(ExpenseSplit(expense_id=exp.id, user_id=uid,
                                        amount_owed=round(amount * pct / 100, 2)))

    elif split_type == 'exact':
        amounts = {int(k.split('_')[1]): float(v)
                   for k, v in request.form.items() if k.startswith('exact_')}
        selected_total = round(sum(amounts.get(uid, 0) for uid in split_ids), 2)
        if any(uid not in amounts for uid in split_ids) or abs(selected_total - amount) > 0.01:
            flash('Exact amounts must total the expense amount.', 'error')
            return redirect(url_for('group_detail', gid=gid))
        for uid in split_ids:
            db.session.add(ExpenseSplit(expense_id=exp.id, user_id=uid,
                                        amount_owed=amounts.get(uid, 0)))

    # Notify everyone in the split except the payer
    payer = db.session.get(User, paid_by_id)
    for uid in split_ids:
        if uid == paid_by_id:
            continue
        share_amt = next((s.amount_owed for s in exp.splits if s.user_id == uid), 0)
        msg = (f'{payer.full_name} is owed Rs {amount:,.0f} for "{title}" '
               f'in "{g.name}". Your share is Rs {share_amt:,.0f}.')
        push_notif(uid, msg, 'info', expense_id=exp.id, group_id=gid)

    log_activity(u.id, f'Added expense "{title}" (Rs {amount:,.0f}) in "{g.name}"', group_id=gid)
    db.session.commit()
    flash('Expense added.', 'success')
    return redirect(url_for('group_detail', gid=gid))


@app.route('/api/receipts/extract', methods=['POST'])
@login_required
def extract_receipt_api():
    receipt = request.files.get('receipt_image')
    data = extract_receipt_text(receipt)
    return jsonify(data)

@app.route('/expenses/<int:eid>/delete', methods=['POST'])
@login_required
def delete_expense(eid):
    u   = current_user()
    exp = Expense.query.get_or_404(eid)
    gm  = GroupMember.query.filter_by(group_id=exp.group_id, user_id=u.id).first()
    if not gm or (exp.paid_by_id != u.id and not gm.is_admin):
        abort(403)
    gid = exp.group_id
    db.session.delete(exp)
    db.session.commit()
    return redirect(url_for('group_detail', gid=gid))

# â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€ FRIENDS â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

@app.route('/friends')
@login_required
def friends():
    u = current_user()
    friendships = Friendship.query.filter_by(user_id=u.id, status='accepted').all()
    global_bal  = user_global_balances(u.id)
    friend_data = []
    for f in friendships:
        friend_data.append({
            'user':    f.friend,
            'balance': global_bal.get(f.friend_id, 0),
        })
    friend_data.sort(key=lambda x: abs(x['balance']), reverse=True)
    incoming_requests = FriendRequest.query.filter_by(receiver_id=u.id).order_by(FriendRequest.created_at.desc()).all()
    outgoing_requests = FriendRequest.query.filter_by(sender_id=u.id).order_by(FriendRequest.created_at.desc()).all()
    return render_template('friends.html', user=u, friend_data=friend_data,
                           incoming_requests=incoming_requests,
                           outgoing_requests=outgoing_requests)

@app.route('/friends/add', methods=['POST'])
@login_required
def add_friend():
    u = current_user()
    identifier = request.form.get('identifier','').strip()
    target = User.query.filter(
        (User.username == identifier) |
        (User.email    == identifier) |
        (User.phone    == identifier)
    ).first()
    if not target:
        flash(f'No user found for "{identifier}".', 'error')
        return redirect(url_for('friends'))
    if target.id == u.id:
        flash("You can't add yourself.", 'error')
        return redirect(url_for('friends'))
    if Friendship.query.filter_by(user_id=u.id, friend_id=target.id, status='accepted').first():
        flash(f'{target.full_name} is already your friend.', 'error')
        return redirect(url_for('friends'))

    incoming = FriendRequest.query.filter_by(sender_id=target.id, receiver_id=u.id).first()
    if incoming:
        db.session.delete(incoming)
        if not Friendship.query.filter_by(user_id=u.id, friend_id=target.id).first():
            db.session.add(Friendship(user_id=u.id, friend_id=target.id, status='accepted'))
            db.session.add(Friendship(user_id=target.id, friend_id=u.id, status='accepted'))
        log_activity(u.id, f'You accepted {target.full_name} as a friend')
        log_activity(target.id, f'{u.full_name} accepted your friend request')
        push_notif(target.id, f'{u.full_name} accepted your friend request. You are now friends.', 'info')
        db.session.commit()
        flash(f'You are now friends with {target.full_name}.', 'success')
        return redirect(url_for('friends'))

    if FriendRequest.query.filter_by(sender_id=u.id, receiver_id=target.id).first():
        flash(f'Friend request already sent to {target.full_name}.', 'warning')
        return redirect(url_for('friends'))

    db.session.add(FriendRequest(sender_id=u.id, receiver_id=target.id))
    log_activity(u.id, f'You sent a friend request to {target.full_name}')
    push_notif(target.id, f'{u.full_name} sent you a friend request.', 'info')
    db.session.commit()
    flash(f'Friend request sent to {target.full_name}.', 'success')
    return redirect(url_for('friends'))


@app.route('/friends/requests/<int:request_id>/accept', methods=['POST'])
@login_required
def accept_friend_request(request_id):
    u = current_user()
    req = FriendRequest.query.get_or_404(request_id)
    if req.receiver_id != u.id:
        abort(403)
    if not Friendship.query.filter_by(user_id=u.id, friend_id=req.sender_id).first():
        db.session.add(Friendship(user_id=u.id, friend_id=req.sender_id, status='accepted'))
        db.session.add(Friendship(user_id=req.sender_id, friend_id=u.id, status='accepted'))
    sender = req.sender
    db.session.delete(req)
    log_activity(u.id, f'You accepted {sender.full_name} as a friend')
    log_activity(sender.id, f'{u.full_name} accepted your friend request')
    push_notif(sender.id, f'{u.full_name} accepted your friend request. You are now friends.', 'info')
    db.session.commit()
    flash(f'You are now friends with {sender.full_name}.', 'success')
    return redirect(url_for('friends'))


@app.route('/friends/requests/<int:request_id>/decline', methods=['POST'])
@login_required
def decline_friend_request(request_id):
    u = current_user()
    req = FriendRequest.query.get_or_404(request_id)
    if req.receiver_id != u.id:
        abort(403)
    sender = req.sender
    db.session.delete(req)
    log_activity(u.id, f'You declined a friend request from {sender.full_name}')
    push_notif(sender.id, f'{u.full_name} declined your friend request.', 'warning')
    db.session.commit()
    flash(f'Friend request from {sender.full_name} declined.', 'success')
    return redirect(url_for('friends'))

@app.route('/friends/<int:fid>')
@login_required
def friend_detail(fid):
    u = current_user()
    friend = User.query.get_or_404(fid)
    if not Friendship.query.filter_by(user_id=u.id, friend_id=fid).first():
        abort(403)
    # Shared groups
    my_groups = {gm.group_id for gm in GroupMember.query.filter_by(user_id=u.id).all()}
    fr_groups = {gm.group_id for gm in GroupMember.query.filter_by(user_id=fid).all()}
    shared_group_ids = my_groups & fr_groups
    # Transactions between the two
    shared_activity = []
    balance = 0.0
    for gid in shared_group_ids:
        _, txns = group_balances(gid)
        g = Group.query.get(gid)
        for t in txns:
            if   t['from_id'] == u.id   and t['to_id']   == fid:
                balance   -= t['amount']
                shared_activity.append({'group': g.name, 'desc': f"You owe {friend.full_name}", 'amount': -t['amount']})
            elif t['from_id'] == fid    and t['to_id']   == u.id:
                balance   += t['amount']
                shared_activity.append({'group': g.name, 'desc': f"{friend.full_name} owes you", 'amount': t['amount']})
    # Activity feed between them
    activities = Activity.query.filter(
        Activity.user_id.in_([u.id, fid]),
        Activity.group_id.in_(shared_group_ids)
    ).order_by(Activity.created_at.desc()).limit(20).all()
    return render_template('friend_detail.html', user=u, friend=friend,
                           balance=balance, shared_activity=shared_activity,
                           activities=activities)


@app.route('/api/friends/<int:fid>/activity')
@login_required
def friend_activity_api(fid):
    u = current_user()
    friend = User.query.get_or_404(fid)
    if not Friendship.query.filter_by(user_id=u.id, friend_id=fid).first():
        abort(403)

    my_groups = {gm.group_id for gm in GroupMember.query.filter_by(user_id=u.id).all()}
    fr_groups = {gm.group_id for gm in GroupMember.query.filter_by(user_id=fid).all()}
    shared_group_ids = list(my_groups & fr_groups)

    shared_activity = []
    balance = 0.0
    for gid in shared_group_ids:
        _, txns = group_balances(gid)
        g = Group.query.get(gid)
        for t in txns:
            if t['from_id'] == u.id and t['to_id'] == fid:
                balance -= t['amount']
                shared_activity.append({'group': g.name, 'desc': f'You owe {friend.full_name}', 'amount': -t['amount']})
            elif t['from_id'] == fid and t['to_id'] == u.id:
                balance += t['amount']
                shared_activity.append({'group': g.name, 'desc': f'{friend.full_name} owes you', 'amount': t['amount']})

    shared_activity.sort(key=lambda item: item['amount'])
    activities = Activity.query.filter(
        Activity.user_id.in_([u.id, fid]),
        Activity.group_id.in_(shared_group_ids) if shared_group_ids else False,
    ).order_by(Activity.created_at.desc()).limit(20).all() if shared_group_ids else []

    notifications = Notification.query.filter(
        Notification.user_id == u.id,
        Notification.group_id.in_(shared_group_ids) if shared_group_ids else Notification.group_id.isnot(None)
    ).order_by(Notification.created_at.desc()).limit(20).all() if shared_group_ids else []

    return jsonify({
        'balance': round(balance, 2),
        'shared_activity': [{
            'group': item['group'],
            'desc': item['desc'],
            'amount': round(item['amount'], 2)
        } for item in shared_activity],
        'activities': [{
            'description': a.description,
            'created_at': a.created_at.strftime('%d %b %Y, %H:%M')
        } for a in activities],
        'notifications': [{
            'message': n.message,
            'type': n.notif_type,
            'created_at': n.created_at.strftime('%d %b, %H:%M')
        } for n in notifications],
    })

# â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€ PROFILE â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

@app.route('/profile')
@login_required
def profile():
    user = current_user()
    phone_country, phone_number = split_phone_value(user.phone)
    jazzcash_country, jazzcash_number = split_phone_value(user.jazzcash)
    return render_template('profile.html', user=user,
                           phone_country=phone_country, phone_number=phone_number,
                           jazzcash_country=jazzcash_country, jazzcash_number=jazzcash_number)

@app.route('/profile/update', methods=['POST'])
@login_required
def update_profile():
    u = current_user()
    f = request.form
    u.full_name        = f.get('full_name', u.full_name).strip()
    phone_value = normalize_phone(f.get('phone_country', '+92'), f.get('phone_number', '')) or f.get('phone', u.phone).strip()
    jazzcash_value = normalize_phone(f.get('jazzcash_country', f.get('phone_country', '+92')),
                                     f.get('jazzcash_number', '')) or f.get('jazzcash', u.jazzcash).strip()
    if phone_value:
        u.phone = phone_value
    if jazzcash_value:
        u.jazzcash = jazzcash_value
    u.easypaisa        = f.get('easypaisa', u.easypaisa).strip()
    u.bank_name        = f.get('bank_name', u.bank_name).strip()
    u.iban             = f.get('iban', u.iban).strip()
    u.raast_id         = f.get('raast_id', u.raast_id).strip()
    u.default_currency = f.get('default_currency', u.default_currency)
    if f.get('new_password'):
        if not u.check_password(f.get('current_password','')):
            flash('Current password is incorrect.', 'error')
            return redirect(url_for('profile'))
        if f['new_password'] != f.get('confirm_password',''):
            flash('New passwords do not match.', 'error')
            return redirect(url_for('profile'))
        u.set_password(f['new_password'])
    db.session.commit()
    flash('Profile updated.', 'success')
    return redirect(url_for('profile'))

# â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€ API: USERNAME CHECK â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

@app.route('/api/check_username')
def check_username():
    un = request.args.get('username','').strip()
    taken = User.query.filter_by(username=un).first() is not None
    return jsonify({'taken': taken})

# â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€ API: NOTIFICATIONS â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

@app.route('/api/notifications')
@login_required
def get_notifications():
    u = current_user()
    notifs = Notification.query.filter_by(user_id=u.id, is_read=False)\
                                .order_by(Notification.created_at.desc()).limit(20).all()
    return jsonify([{
        'id': n.id, 'message': n.message,
        'type': n.notif_type, 'days': n.days_unpaid,
        'created_at': n.created_at.strftime('%d %b, %H:%M')
    } for n in notifs])

@app.route('/api/notifications/read_all', methods=['POST'])
@login_required
def mark_all_read():
    u = current_user()
    Notification.query.filter_by(user_id=u.id, is_read=False)\
                      .update({'is_read': True})
    db.session.commit()
    return jsonify({'ok': True})

# â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€ BOOTSTRAP â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

if __name__ == '__main__':
    with app.app_context():
        db.create_all()
    app.run(debug=True, host='0.0.0.0', port=5000)

