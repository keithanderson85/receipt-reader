import os
import sqlite3
import hashlib
import hmac
import mimetypes
import uuid
from datetime import datetime, timedelta, date
from urllib.parse import urlparse
from flask import Flask, render_template, request, redirect, url_for, flash, send_file, jsonify, session, send_from_directory, g
from dotenv import load_dotenv

# Load environment variables from .env file
load_dotenv()
from flask_wtf import FlaskForm
from flask_wtf.file import FileField, FileRequired, FileAllowed
from flask_login import LoginManager, UserMixin, login_user, login_required, logout_user, current_user
from flask_bcrypt import Bcrypt
from wtforms import StringField, FloatField, DateField, SelectField, TextAreaField, SubmitField, PasswordField, HiddenField, BooleanField
from wtforms.validators import DataRequired, InputRequired, NumberRange, Length, Optional
from werkzeug.utils import secure_filename
import pandas as pd
from receipt_ocr_genai import ReceiptOCRGenAI, DEFAULT_OPENROUTER_MODEL
from receipt_crop import auto_crop_file
from receipt_items import subtotal_note
from store_resolver import StoreIndex, normalize_code
import scan_store
from concurrent.futures import ThreadPoolExecutor, as_completed
import io
import json
import logging
import traceback
import difflib
from collections import defaultdict
import re

app = Flask(__name__)
app.config['SECRET_KEY'] = os.getenv('SECRET_KEY', 'your-secret-key-change-this')
app.config['UPLOAD_FOLDER'] = 'uploads'
app.config['MAX_CONTENT_LENGTH'] = 100 * 1024 * 1024  # 100MB max total request size
# Stay signed in on a phone (the installed app would otherwise ask for a login every launch)
app.config['REMEMBER_COOKIE_DURATION'] = timedelta(days=90)
app.config['REMEMBER_COOKIE_HTTPONLY'] = True
app.config['REMEMBER_COOKIE_SAMESITE'] = 'Lax'
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
app.config['EBAY_DASHBOARD_URL'] = os.getenv('EBAY_DASHBOARD_URL', '')
app.config['EBAY_DASHBOARD_API_KEY'] = os.getenv('EBAY_DASHBOARD_API_KEY', '')

# Production settings
if os.getenv('RAILWAY_ENVIRONMENT'):
    app.config['DEBUG'] = False
else:
    app.config['DEBUG'] = True

# Initialize extensions
login_manager = LoginManager()
login_manager.init_app(app)
login_manager.login_view = 'login'
login_manager.login_message = 'Please log in to access this page.'
bcrypt = Bcrypt(app)

# Create directories if they don't exist
os.makedirs(app.config['UPLOAD_FOLDER'], exist_ok=True)
BULK_REVIEW_FOLDER = os.path.join(app.root_path, 'bulk_reviews')
os.makedirs(BULK_REVIEW_FOLDER, exist_ok=True)
# Pending single-receipt OCR results live on disk: long receipts overflow the 4KB session cookie.
OCR_CACHE_FOLDER = os.path.join(BULK_REVIEW_FOLDER, 'ocr')
os.makedirs(OCR_CACHE_FOLDER, exist_ok=True)
MAX_CAPTURE_PHOTOS = 8

# Error handlers
@app.errorhandler(413)
def request_entity_too_large(error):
    if request.path.startswith('/api/'):
        return jsonify({'success': False, 'error': 'Request payload too large'}), 413
    flash('Files too large! Total upload size must be under 100MB. Try uploading fewer files at once.', 'error')
    return redirect(url_for('bulk_upload_page')), 413


@app.errorhandler(Exception)
def handle_api_unexpected_error(error):
    from werkzeug.exceptions import HTTPException
    if request.path.startswith('/api/'):
        if isinstance(error, HTTPException):
            return jsonify({'success': False, 'error': error.description or error.name}), error.code
        app.logger.error(f"Unhandled API error on {request.path}: {error}", exc_info=True)
        return jsonify({'success': False, 'error': str(error)}), 500
    if isinstance(error, HTTPException):
        return error
    raise error

def _get_app_setting(key, default=''):
    """Read a persisted setting from app_settings (returns default if table/db doesn't exist yet)."""
    if not os.path.exists('receipts.db'):
        return default
    conn = None
    try:
        conn = sqlite3.connect('receipts.db')
        row = conn.execute('SELECT value FROM app_settings WHERE key = ?', (key,)).fetchone()
        return row[0] if row and row[0] is not None else default
    except sqlite3.Error:
        return default
    finally:
        if conn:
            conn.close()


def _set_app_setting(key, value):
    """Persist a setting to app_settings (empty string clears override)."""
    conn = sqlite3.connect('receipts.db')
    try:
        conn.execute('''
            CREATE TABLE IF NOT EXISTS app_settings (
                key TEXT PRIMARY KEY,
                value TEXT,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''')
        cleaned = (value or '').strip()
        if cleaned:
            conn.execute(
                'INSERT INTO app_settings (key, value, updated_at) VALUES (?, ?, CURRENT_TIMESTAMP) '
                'ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = CURRENT_TIMESTAMP',
                (key, cleaned),
            )
        else:
            conn.execute('DELETE FROM app_settings WHERE key = ?', (key,))
        conn.commit()
    finally:
        conn.close()


def _get_ocr_settings():
    """Return effective OpenRouter OCR settings (DB override > environment variable > default)."""
    db_or_key = _get_app_setting('openrouter_api_key', '').strip()
    env_or_key = (os.getenv('OPENROUTER_API_KEY') or '').strip()
    db_or_model = _get_app_setting('openrouter_model', '').strip()
    env_or_model = (os.getenv('OPENROUTER_MODEL') or '').strip()

    return {
        'openrouter_api_key': db_or_key or env_or_key,
        'openrouter_key_source': 'settings' if db_or_key else ('env' if env_or_key else 'none'),
        'openrouter_model': db_or_model or env_or_model or DEFAULT_OPENROUTER_MODEL,
    }


def _configure_ocr_client():
    """Configure the global receipt_ocr client from current OpenRouter settings."""
    cfg = _get_ocr_settings()
    receipt_ocr.configure(
        openrouter_api_key=cfg['openrouter_api_key'],
        openrouter_model=cfg['openrouter_model'],
    )
    return cfg


# Initialize the receipt OCR (OpenRouter)
_initial_ocr_cfg = _get_ocr_settings()
openrouter_api_key = _initial_ocr_cfg['openrouter_api_key']
openrouter_model = _initial_ocr_cfg['openrouter_model']
print(f"DEBUG: OpenRouter API Key loaded: {'YES' if openrouter_api_key else 'NO'} (model: {openrouter_model})")
if not openrouter_api_key:
    print("WARNING: OPENROUTER_API_KEY is not set!")
receipt_ocr = ReceiptOCRGenAI(
    openrouter_api_key=openrouter_api_key,
    openrouter_model=openrouter_model,
)

# Expense categories for business tax purposes
EXPENSE_CATEGORIES = [
    ('inventory', 'Inventory (Items for Resale)'),
    ('office_supplies', 'Office Supplies'),
    ('travel', 'Travel & Transportation'),
    ('meals', 'Meals & Entertainment'),
    ('equipment', 'Equipment & Technology'),
    ('advertising', 'Advertising & Marketing'),
    ('professional_services', 'Professional Services'),
    ('utilities', 'Utilities'),
    ('rent', 'Rent & Facility Costs'),
    ('insurance', 'Insurance'),
    ('other', 'Other Business Expenses')
]

CATEGORY_LABELS = dict(EXPENSE_CATEGORIES)
CATEGORY_SHORT = {
    'inventory': 'Inventory', 'office_supplies': 'Office', 'travel': 'Travel', 'meals': 'Meals',
    'equipment': 'Equipment', 'advertising': 'Advertising', 'professional_services': 'Services',
    'utilities': 'Utilities', 'rent': 'Rent', 'insurance': 'Insurance', 'other': 'Other',
}


@app.context_processor
def inject_inbox_count():
    """Number of scanned receipts waiting in the inbox (shown on the nav)."""
    if not current_user.is_authenticated:
        return {'inbox_count': 0}
    try:
        return {'inbox_count': scan_store.count_open(current_user.id)}
    except sqlite3.Error:
        return {'inbox_count': 0}


@app.context_processor
def inject_category_labels():
    """Expose category code -> label to every template (replaces per-template copies)."""
    return {'cat_labels': CATEGORY_LABELS, 'cat_short': CATEGORY_SHORT}


class ReceiptForm(FlaskForm):
    file = FileField('Receipt Image', validators=[
        FileRequired(),
        FileAllowed(['jpg', 'jpeg', 'png', 'pdf'], 'Only JPG, PNG, and PDF files are allowed!')
    ])
    submit = SubmitField('Upload and Process')

PAYMENT_METHOD_CHOICES = [
    ('', '— Select —'),
    ('card', 'Card'),
    ('cash', 'Cash'),
    ('mixed', 'Mixed (Card + Cash)'),
    ('other', 'Other'),
]

class ExpenseForm(FlaskForm):
    merchant_name = StringField('Merchant Name', validators=[DataRequired()])
    location = StringField('Location (City, State)', validators=[Optional()])
    address = StringField('Full Address', validators=[Optional()])
    store_number = StringField('Store #', validators=[Optional(), Length(max=50)])
    transaction_number = StringField('Transaction #', validators=[Optional(), Length(max=100)])
    amount = FloatField('Paid Today / CC Charge', validators=[InputRequired(), NumberRange(min=0)])
    date = DateField('Date', validators=[DataRequired()], default=date.today)
    category = SelectField('Category', choices=EXPENSE_CATEGORIES, validators=[DataRequired()])
    receipt_total = FloatField('Receipt Total', validators=[Optional(), NumberRange(min=0)])
    subtotal = FloatField('Subtotal', validators=[Optional(), NumberRange(min=0)])
    tax_amount = FloatField('Tax Amount', validators=[Optional(), NumberRange(min=0)])
    discount_amount = FloatField('Discount', validators=[Optional(), NumberRange(min=0)])
    store_credit_used = FloatField('Store Credit / Rewards', validators=[Optional(), NumberRange(min=0)])
    prior_payments = FloatField('Previous Payments (Layaway)', validators=[Optional(), NumberRange(min=0)])
    payment_method = SelectField('Payment Method', choices=PAYMENT_METHOD_CHOICES, validators=[Optional()])
    payment_notes = StringField('Payment Notes', validators=[Optional(), Length(max=500)])
    tax_rate = FloatField('Tax Rate (%)', validators=[Optional(), NumberRange(min=0)])
    raw_json = HiddenField('Raw JSON')
    description = TextAreaField('Description')
    submit = SubmitField('Save Expense')

class BulkReceiptForm(FlaskForm):
    files = FileField('Receipt Images', validators=[
        FileRequired(),
        FileAllowed(['jpg', 'jpeg', 'png', 'pdf'], 'Only JPG, PNG, and PDF files are allowed!')
    ], render_kw={'multiple': True})
    submit = SubmitField('Upload and Process All')


class BulkReviewDecisionForm(FlaskForm):
    review_id = StringField('Review ID', validators=[DataRequired()], render_kw={'type': 'hidden'})
    submit = SubmitField('Save Selected')

class LoginForm(FlaskForm):
    username = StringField('Username', validators=[DataRequired(), Length(min=3, max=20)])
    password = PasswordField('Password', validators=[DataRequired()])
    remember = BooleanField('Keep me signed in', default=True)
    submit = SubmitField('Login')

class LocationForm(FlaskForm):
    name = StringField('Location Name', validators=[DataRequired(), Length(max=100)])
    address = StringField('Full Address', validators=[DataRequired()])
    category = SelectField('Default Category', choices=[('', '---')] + EXPENSE_CATEGORIES, validators=[Optional()])
    submit = SubmitField('Save Location')

class RegisterForm(FlaskForm):
    username = StringField('Username', validators=[DataRequired(), Length(min=3, max=20)])
    password = PasswordField('Password', validators=[DataRequired(), Length(min=6)])
    submit = SubmitField('Register')

class User(UserMixin):
    def __init__(self, id, username, password_hash):
        self.id = id
        self.username = username
        self.password_hash = password_hash

@login_manager.user_loader
def load_user(user_id):
    conn = sqlite3.connect('receipts.db')
    cursor = conn.cursor()
    cursor.execute('SELECT id, username, password_hash FROM users WHERE id = ?', (user_id,))
    user_data = cursor.fetchone()
    conn.close()
    
    if user_data:
        return User(user_data[0], user_data[1], user_data[2])
    return None

def init_db():
    """Initialize the database with required tables."""
    conn = sqlite3.connect('receipts.db', timeout=30)
    try:
        conn.execute('PRAGMA journal_mode=WAL')
        conn.execute('PRAGMA busy_timeout=30000')
    except sqlite3.Error:
        pass
    cursor = conn.cursor()
    
    # Users table for authentication
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')
    
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS expenses (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            merchant_name TEXT NOT NULL,
            location TEXT,
            address TEXT,
            amount REAL NOT NULL,
            date DATE NOT NULL,
            category TEXT NOT NULL,
            description TEXT,
            receipt_filename TEXT,
            file_hash TEXT,
            subtotal REAL DEFAULT 0,
            tax_amount REAL DEFAULT 0,
            receipt_total REAL DEFAULT 0,
            discount_amount REAL DEFAULT 0,
            store_credit_used REAL DEFAULT 0,
            prior_payments REAL DEFAULT 0,
            payment_method TEXT DEFAULT '',
            payment_notes TEXT DEFAULT '',
            store_number TEXT DEFAULT '',
            transaction_number TEXT DEFAULT '',
            reprocessed_at TIMESTAMP,
            tax_rate REAL,
            raw_json TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE
        )
    ''')
    
    # Add table for individual items
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS receipt_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            expense_id INTEGER NOT NULL,
            sku TEXT,
            description TEXT NOT NULL,
            price REAL NOT NULL,
            quantity INTEGER DEFAULT 1,
            raw_line TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (expense_id) REFERENCES expenses (id) ON DELETE CASCADE
        )
    ''')

    # Locations table for address matching
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS locations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            address TEXT NOT NULL,
            city TEXT,
            state TEXT,
            zip_code TEXT,
            category TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE
        )
    ''')
    
    # Add user_id column if it doesn't exist (for existing databases)
    try:
        cursor.execute('ALTER TABLE locations ADD COLUMN user_id INTEGER')
        conn.commit()
    except sqlite3.OperationalError:
        pass

    # Store numbers (e.g. E0205) that identify a location on receipts that carry no address
    try:
        cursor.execute('ALTER TABLE locations ADD COLUMN store_codes TEXT')
        conn.commit()
    except sqlite3.OperationalError:
        pass
    
    # App settings table (e.g. OpenRouter API key / model overrides)
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS app_settings (
            key TEXT PRIMARY KEY,
            value TEXT,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')

    # History snapshots saved before batch re-processing overwrites an expense
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS expense_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            expense_id INTEGER NOT NULL,
            old_date DATE,
            old_amount REAL,
            old_subtotal REAL,
            old_tax_amount REAL,
            old_discount_amount REAL,
            old_store_credit_used REAL,
            old_prior_payments REAL,
            old_payment_notes TEXT,
            reason TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')

    # Add additional columns if they don't exist (handle each separately so one failure doesn't stop the rest)
    for col_sql in [
        'ALTER TABLE expenses ADD COLUMN location TEXT',
        'ALTER TABLE expenses ADD COLUMN address TEXT',
        'ALTER TABLE expenses ADD COLUMN subtotal REAL DEFAULT 0',
        'ALTER TABLE expenses ADD COLUMN tax_amount REAL DEFAULT 0',
        'ALTER TABLE expenses ADD COLUMN receipt_total REAL DEFAULT 0',
        'ALTER TABLE expenses ADD COLUMN discount_amount REAL DEFAULT 0',
        'ALTER TABLE expenses ADD COLUMN store_credit_used REAL DEFAULT 0',
        'ALTER TABLE expenses ADD COLUMN prior_payments REAL DEFAULT 0',
        "ALTER TABLE expenses ADD COLUMN payment_method TEXT DEFAULT ''",
        "ALTER TABLE expenses ADD COLUMN payment_notes TEXT DEFAULT ''",
        "ALTER TABLE expenses ADD COLUMN store_number TEXT DEFAULT ''",
        "ALTER TABLE expenses ADD COLUMN transaction_number TEXT DEFAULT ''",
        'ALTER TABLE expenses ADD COLUMN reprocessed_at TIMESTAMP',
        'ALTER TABLE expenses ADD COLUMN tax_rate REAL',
        'ALTER TABLE expenses ADD COLUMN raw_json TEXT',
        'ALTER TABLE expense_history ADD COLUMN old_receipt_total REAL',
        "ALTER TABLE expense_history ADD COLUMN old_payment_method TEXT DEFAULT ''",
        "ALTER TABLE expense_history ADD COLUMN old_store_number TEXT DEFAULT ''",
        "ALTER TABLE expense_history ADD COLUMN old_transaction_number TEXT DEFAULT ''"
    ]:
        try:
            cursor.execute(col_sql)
            conn.commit()
        except sqlite3.OperationalError:
            # Column already exists, ignore
            pass
    
    # Add quantity column to receipt_items if it doesn't exist
    try:
        cursor.execute('ALTER TABLE receipt_items ADD COLUMN quantity INTEGER DEFAULT 1')
        conn.commit()
    except sqlite3.OperationalError:
        pass  # Column already exists

    # Create indexes for better query performance
    index_statements = [
        'CREATE INDEX IF NOT EXISTS idx_expenses_user_id ON expenses(user_id)',
        'CREATE INDEX IF NOT EXISTS idx_expenses_date ON expenses(date)',
        'CREATE INDEX IF NOT EXISTS idx_expenses_category ON expenses(category)',
        'CREATE INDEX IF NOT EXISTS idx_expenses_user_date ON expenses(user_id, date)',
        'CREATE INDEX IF NOT EXISTS idx_receipt_items_expense_id ON receipt_items(expense_id)',
    ]
    for idx_sql in index_statements:
        try:
            cursor.execute(idx_sql)
        except sqlite3.OperationalError:
            pass
    conn.commit()

    # Backfill missing subtotals for expenses based on actual item quantities
    try:
        cursor.execute('''
            UPDATE expenses 
            SET subtotal = (
                SELECT COALESCE(SUM(ri.price * ri.quantity), 0)
                FROM receipt_items ri 
                WHERE ri.expense_id = expenses.id
            )
            WHERE subtotal IS NULL AND id IN (
                SELECT DISTINCT expense_id 
                FROM receipt_items
            )
        ''')
        conn.commit()
    except sqlite3.Error as e:
        print(f"Error updating subtotals: {e}")
        pass
    
    # Migrate PDF filenames to image filenames if images exist
    try:
        cursor.execute('''
            SELECT id, receipt_filename FROM expenses 
            WHERE receipt_filename LIKE '%.pdf'
        ''')
        pdf_expenses = cursor.fetchall()
        
        migrated_count = 0
        for expense_id, pdf_filename in pdf_expenses:
            # Check if corresponding image file exists
            base_name = os.path.splitext(pdf_filename)[0]
            image_filename = f"{base_name}.jpg"
            image_path = os.path.join(app.config['UPLOAD_FOLDER'], image_filename)
            
            if os.path.exists(image_path):
                # Update the database to use the image filename
                cursor.execute('''
                    UPDATE expenses 
                    SET receipt_filename = ? 
                    WHERE id = ?
                ''', (image_filename, expense_id))
                migrated_count += 1
                print(f"Migrated expense {expense_id}: {pdf_filename} -> {image_filename}")
        
        if migrated_count > 0:
            conn.commit()
            print(f"Successfully migrated {migrated_count} PDF filenames to image filenames")
    except sqlite3.Error as e:
        print(f"Error during PDF filename migration: {e}")
        pass
    
    # Add file_hash column if it doesn't exist (for existing databases)
    try:
        cursor.execute('ALTER TABLE expenses ADD COLUMN file_hash TEXT')
        conn.commit()
    except sqlite3.OperationalError:
        pass  # Column already exists
    
    # Add user_id column if it doesn't exist (for existing databases)
    try:
        cursor.execute('ALTER TABLE expenses ADD COLUMN user_id INTEGER')
        conn.commit()
        
        # If we just added the user_id column, we need to migrate existing data
        cursor.execute('SELECT COUNT(*) FROM expenses WHERE user_id IS NULL')
        orphaned_expenses = cursor.fetchone()[0]
        
        if orphaned_expenses > 0:
            # Find or create the "keithanderson" user for existing data
            cursor.execute('SELECT id FROM users WHERE username = ?', ('keithanderson',))
            keith_user = cursor.fetchone()
            
            if keith_user:
                keith_user_id = keith_user[0]
                print(f"Migrating {orphaned_expenses} existing expenses to user 'keithanderson' (ID: {keith_user_id})")
            else:
                # Create the keithanderson user if it doesn't exist
                from flask_bcrypt import Bcrypt
                temp_bcrypt = Bcrypt()
                temp_password = temp_bcrypt.generate_password_hash('changeme123').decode('utf-8')
                cursor.execute('INSERT INTO users (username, password_hash) VALUES (?, ?)', 
                              ('keithanderson', temp_password))
                keith_user_id = cursor.lastrowid
                print(f"Created user 'keithanderson' (ID: {keith_user_id}) and migrating {orphaned_expenses} existing expenses")
                print("IMPORTANT: Default password is 'changeme123' - please change it after login!")
            
            # Migrate all orphaned expenses to keithanderson
            cursor.execute('UPDATE expenses SET user_id = ? WHERE user_id IS NULL', (keith_user_id,))
            conn.commit()
            print(f"Successfully migrated {orphaned_expenses} expenses to user 'keithanderson'")
            
    except sqlite3.OperationalError:
        pass  # Column already exists
    
    scan_store.init_table(conn)
    conn.commit()
    conn.close()

def calculate_file_hash(filepath):
    """Calculate SHA256 hash of a file."""
    sha256_hash = hashlib.sha256()
    with open(filepath, "rb") as f:
        for byte_block in iter(lambda: f.read(4096), b""):
            sha256_hash.update(byte_block)
    return sha256_hash.hexdigest()


def infer_category_from_merchant(merchant_name, forced_category=None):
    """Map a merchant name to a best-guess category when possible."""
    if forced_category:
        return forced_category

    if not merchant_name:
        return 'other'

    merchant = merchant_name.lower()
    if any(word in merchant for word in ['pawn', 'estate', 'garage', 'yard', 'auction', 'thrift', 'flea']):
        return 'inventory'
    if any(word in merchant for word in ['restaurant', 'cafe', 'food', 'deli', 'bbq']):
        return 'meals'
    if any(word in merchant for word in ['gas', 'fuel', 'shell', 'exxon', 'uber', 'lyft', 'travel', 'hotel', 'motel']):
        return 'travel'
    if any(word in merchant for word in ['office', 'staples', 'depot', 'amazon', 'best buy', 'microcenter']):
        return 'office_supplies'
    if any(word in merchant for word in ['ads', 'marketing', 'facebook', 'google ads']):
        return 'advertising'
    return 'other'


def serialize_items(raw_items):
    """Normalize OCR item payloads into JSON-safe dictionaries."""
    serialized = []
    if not raw_items:
        return serialized

    for item in raw_items:
        try:
            price_val = item.get('price')
            price = float(price_val) if price_val not in (None, '') else None
        except (TypeError, ValueError):
            price = None

        try:
            qty_val = item.get('quantity')
            quantity = int(qty_val) if qty_val not in (None, '') else 1
        except (TypeError, ValueError):
            quantity = 1

        serialized.append({
            'sku': item.get('sku'),
            'description': item.get('description', '').strip() or 'Item',
            'price': price,
            'quantity': quantity,
            'raw_line': item.get('raw_line')
        })

    return serialized


def get_bulk_review_path(review_id):
    return os.path.join(BULK_REVIEW_FOLDER, f'{review_id}.json')


def save_bulk_review_payload(review_id, payload):
    with open(get_bulk_review_path(review_id), 'w', encoding='utf-8') as handle:
        json.dump(payload, handle)


def load_bulk_review_payload(review_id):
    path = get_bulk_review_path(review_id)
    if not os.path.exists(path):
        return None
    with open(path, 'r', encoding='utf-8') as handle:
        return json.load(handle)


def cleanup_entry_files(entry):
    """Remove any temporary files associated with a bulk entry."""
    for key in ['uploaded_path', 'processed_path']:
        filepath = entry.get(key)
        if filepath and os.path.exists(filepath):
            try:
                os.remove(filepath)
            except OSError:
                continue

def check_for_duplicates(merchant_name, amount, date, file_hash=None, user_id=None):
    """Check for potential duplicate receipts for a specific user.

    Primary signal is an identical amount + date combination for the user.
    Merchant name is treated as advisory because vendors sometimes get renamed
    or reclassified. We still perform file-hash checks when available."""
    conn = sqlite3.connect('receipts.db')
    cursor = conn.cursor()
    
    duplicates = {
        'exact_file': [],
        'exact_match': [],
        'similar': []
    }
    
    normalized_merchant = merchant_name.strip() if merchant_name else ''
    normalized_date = str(date).strip() if date else ''
    try:
        normalized_amount = float(amount) if amount not in (None, '') else None
    except (TypeError, ValueError):
        normalized_amount = None

    # Attempt to normalize date string to YYYY-MM-DD
    parsed_date = None
    if normalized_date:
        try:
            parsed_date = datetime.strptime(normalized_date, '%Y-%m-%d').date()
        except ValueError:
            try:
                parsed_date = datetime.fromisoformat(normalized_date).date()
            except ValueError:
                parsed_date = None
    normalized_date = parsed_date.isoformat() if parsed_date else ''

    has_core_fields = bool(normalized_date and normalized_amount is not None)

    # If no user_id provided, use current user
    if user_id is None and current_user.is_authenticated:
        user_id = current_user.id
    
    if user_id is None:
        # Can't check duplicates without a user context
        conn.close()
        return duplicates
    
    # Check for exact file hash match
    if file_hash:
        cursor.execute('''
            SELECT id, merchant_name, amount, date, receipt_filename
            FROM expenses 
            WHERE file_hash = ? AND user_id = ?
        ''', (file_hash, user_id))
        duplicates['exact_file'] = cursor.fetchall()
    
    if has_core_fields:
        # Fetch all receipts with the same amount and date for this user
        cursor.execute('''
            SELECT id, merchant_name, amount, date, receipt_filename
            FROM expenses
            WHERE amount = ? AND date = ? AND user_id = ?
        ''', (normalized_amount, normalized_date, user_id))
        amount_date_matches = cursor.fetchall()

        for row in amount_date_matches:
            row_merchant = (row[1] or '').strip().lower()
            norm_merchant_lower = normalized_merchant.lower()
            if norm_merchant_lower and row_merchant:
                ratio = difflib.SequenceMatcher(None, norm_merchant_lower, row_merchant).ratio()
                if ratio >= 0.7:
                    duplicates['exact_match'].append(row)
                else:
                    duplicates['similar'].append(row)
            else:
                # If either merchant is blank, treat amount+date match as exact
                duplicates['exact_match'].append(row)

    conn.close()
    return duplicates

@app.route('/manifest.webmanifest')
def web_manifest():
    """PWA manifest: lets the site be installed to the home screen and open straight on the scan screen."""
    response = send_from_directory(app.static_folder, 'manifest.webmanifest', mimetype='application/manifest+json')
    response.headers['Cache-Control'] = 'no-cache'
    return response


@app.route('/sw.js')
def service_worker():
    """Served from the site root so its scope covers every page."""
    response = send_from_directory(app.static_folder, 'sw.js', mimetype='application/javascript')
    response.headers['Cache-Control'] = 'no-cache'
    response.headers['Service-Worker-Allowed'] = '/'
    return response


@app.route('/offline')
def offline_page():
    return render_template('offline.html')


def is_safe_redirect_url(target):
    """Allow only relative in-app redirect paths (blocks open redirects)."""
    if not target or not target.startswith('/') or target.startswith('//'):
        return False
    parsed = urlparse(target)
    return not parsed.scheme and not parsed.netloc


@app.route('/login', methods=['GET', 'POST'])
def login():
    if current_user.is_authenticated:
        return redirect(url_for('index'))
    
    form = LoginForm()
    if form.validate_on_submit():
        conn = sqlite3.connect('receipts.db')
        cursor = conn.cursor()
        cursor.execute('SELECT id, username, password_hash FROM users WHERE username = ?', (form.username.data,))
        user_data = cursor.fetchone()
        conn.close()
        
        if user_data and bcrypt.check_password_hash(user_data[2], form.password.data):
            user = User(user_data[0], user_data[1], user_data[2])
            login_user(user, remember=form.remember.data)
            flash('Logged in successfully!', 'success')
            next_page = request.args.get('next')
            return redirect(next_page) if is_safe_redirect_url(next_page) else redirect(url_for('index'))
        else:
            flash('Invalid username or password.', 'error')
    
    return render_template('login.html', form=form)

@app.route('/register', methods=['GET', 'POST'])
def register():
    if current_user.is_authenticated:
        return redirect(url_for('index'))
    
    form = RegisterForm()
    if form.validate_on_submit():
        conn = sqlite3.connect('receipts.db')
        cursor = conn.cursor()
        
        # Check if username already exists
        cursor.execute('SELECT id FROM users WHERE username = ?', (form.username.data,))
        if cursor.fetchone():
            flash('Username already exists. Please choose a different one.', 'error')
            conn.close()
            return render_template('register.html', form=form)
        
        # Create new user
        password_hash = bcrypt.generate_password_hash(form.password.data).decode('utf-8')
        cursor.execute('INSERT INTO users (username, password_hash) VALUES (?, ?)', 
                      (form.username.data, password_hash))
        conn.commit()
        conn.close()
        
        flash('Registration successful! Please log in.', 'success')
        return redirect(url_for('login'))
    
    return render_template('register.html', form=form)

@app.route('/logout')
@login_required
def logout():
    logout_user()
    flash('You have been logged out.', 'info')
    return redirect(url_for('login'))

def clean_merchant_name(name):
    """Clean common AI artifacts from merchant names."""
    if not name:
        return name
    # Remove trailing symbols like #, *, -, etc.
    name = re.sub(r'[\s#\*\-]+$', '', name)
    # Correct common OCR misreadings
    name = name.replace('Walmart#', 'Walmart')
    return name.strip()

def correct_location_by_zip(address, current_location):
    """Fallback to correct Reno/Sparks based on Zip Code if AI misidentifies."""
    if not address:
        return current_location
    
    # Sparks Zips
    if any(zip_code in address for zip_code in ['89431', '89434', '89436', '89441']):
        return 'Sparks, NV'
    # Reno Zips
    if any(zip_code in address for zip_code in ['89501', '89502', '89503', '89506', '89509', '89511', '89512', '89519', '89521', '89523']):
        return 'Reno, NV'
        
    return current_location

def find_matching_location(address_str, user_id=None):
    """Try to match an extracted address against the locations database using fuzzy logic."""
    if not address_str:
        return None
        
    if user_id is None and current_user.is_authenticated:
        user_id = current_user.id
        
    if user_id is None:
        return None
        
    conn = sqlite3.connect('receipts.db')
    cursor = conn.cursor()
    
    # Try exact match first
    cursor.execute('SELECT id, name, category, address FROM locations WHERE address = ? AND user_id = ?', (address_str, user_id))
    match = cursor.fetchone()
    
    if not match:
        # Try fuzzy matching
        cursor.execute('SELECT id, name, category, address FROM locations WHERE user_id = ?', (user_id,))
        all_locations = cursor.fetchall()
        
        best_ratio = 0
        best_match = None
        
        # Normalize the input string
        input_norm = address_str.lower().strip()
        
        for loc in all_locations:
            loc_address = loc[3]
            if not loc_address:
                continue
                
            # Normalize target string
            target_norm = loc_address.lower().strip()
            
            # Use SequenceMatcher for fuzzy comparison
            ratio = difflib.SequenceMatcher(None, input_norm, target_norm).ratio()
            
            # If ratio is high enough (0.8 is usually a good threshold for addresses)
            if ratio > 0.8 and ratio > best_ratio:
                best_ratio = ratio
                best_match = loc
        
        if best_match:
            print(f"DEBUG: Fuzzy match found (Score: {best_ratio:.2f}): {best_match[1]}")
            match = best_match
            
    conn.close()
    return match

@app.route('/locations')
@login_required
def locations_page():
    """Manage known locations with spending statistics (placed with the same logic as the spending page)."""
    conn = sqlite3.connect('receipts.db')
    cursor = conn.cursor()
    cursor.execute('SELECT id, name, address, category, store_codes FROM locations WHERE user_id = ? ORDER BY name ASC', (current_user.id,))
    locations = cursor.fetchall()
    conn.close()

    index, expenses = _load_store_index(current_user.id)
    current_year = datetime.now().strftime('%Y')
    current_month = datetime.now().strftime('%Y-%m')
    spend = defaultdict(lambda: {'count': 0, 'all': 0.0, 'year': 0.0, 'month': 0.0})
    for e in expenses:
        location_id = index.resolve(e['merchant_name'], e['address'])['location_id']
        if location_id is None:
            continue
        s_ = spend[location_id]
        amount, when = e['amount'] or 0, e['date'] or ''
        s_['count'] += 1
        s_['all'] += amount
        if when.startswith(current_year):
            s_['year'] += amount
        if when.startswith(current_month):
            s_['month'] += amount

    location_stats = [{
        'id': loc_id, 'name': name, 'address': address, 'category': category,
        'store_codes': _parse_store_codes(codes)[0],
        'all_time_count': spend[loc_id]['count'], 'all_time_total': spend[loc_id]['all'],
        'year_total': spend[loc_id]['year'], 'month_total': spend[loc_id]['month'],
    } for loc_id, name, address, category, codes in locations]

    form = LocationForm()
    return render_template('locations.html', locations=location_stats, form=form, current_year=current_year)

@app.route('/locations/add', methods=['POST'])
@login_required
def add_location():
    """Add a new location."""
    form = LocationForm()
    if form.validate_on_submit():
        conn = sqlite3.connect('receipts.db')
        cursor = conn.cursor()
        cursor.execute('''
            INSERT INTO locations (user_id, name, address, category)
            VALUES (?, ?, ?, ?)
        ''', (current_user.id, form.name.data, form.address.data, form.category.data))
        conn.commit()
        conn.close()
        flash('Location added successfully!', 'success')
    else:
        flash('Failed to add location. Please check the form.', 'error')
    return redirect(url_for('locations_page'))

@app.route('/locations/delete/<int:location_id>', methods=['POST'])
@login_required
def delete_location(location_id):
    """Delete a location."""
    conn = sqlite3.connect('receipts.db')
    cursor = conn.cursor()
    cursor.execute('DELETE FROM locations WHERE id = ? AND user_id = ?', (location_id, current_user.id))
    conn.commit()
    conn.close()
    flash('Location deleted.', 'success')
    return redirect(url_for('locations_page'))

@app.route('/locations/quick_add', methods=['POST'])
@login_required
def quick_add_location():
    """Quickly add a location from the review screen."""
    name = request.form.get('merchant_name')
    address = request.form.get('address')
    category = request.form.get('category')
    
    if not (name and address):
        return jsonify({'success': False, 'error': 'Name and address are required'})
        
    try:
        conn = sqlite3.connect('receipts.db')
        cursor = conn.cursor()
        cursor.execute('''
            INSERT INTO locations (user_id, name, address, category)
            VALUES (?, ?, ?, ?)
        ''', (current_user.id, name, address, category))
        conn.commit()
        cursor.execute('SELECT id FROM locations WHERE id = LAST_INSERT_ROWID()')
        new_id = cursor.fetchone()[0]
        conn.close()
        return jsonify({'success': True, 'location_id': new_id})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)})

@app.route('/locations/reprocess_all', methods=['POST'])
@login_required
def reprocess_all_locations():
    """Apply current location database to all past expenses."""
    try:
        conn = sqlite3.connect('receipts.db')
        cursor = conn.cursor()
        
        # Get all expenses for this user that have an address
        cursor.execute('''
            SELECT id, address, merchant_name, category 
            FROM expenses 
            WHERE user_id = ? AND (address IS NOT NULL AND address != '')
        ''', (current_user.id,))
        expenses = cursor.fetchall()
        
        updated_count = 0
        for exp_id, address, current_name, current_cat in expenses:
            # Clean name first
            address = address or ""
            
            # Reuse find_matching_location
            match = find_matching_location(address)
            
            if match:
                match_name = clean_merchant_name(match[1])
                match_cat = match[2]
                
                # Update if name index or cleaning makes it better, or if cat updated
                should_update = match_name != current_name
                if match_cat and (current_cat == 'other' or not current_cat or current_cat == 'None'):
                    should_update = True
                
                if should_update:
                    cursor.execute('''
                        UPDATE expenses 
                        SET merchant_name = ?, category = COALESCE(?, category)
                        WHERE id = ?
                    ''', (match_name, match_cat, exp_id))
                    updated_count += 1
        
        conn.commit()
        conn.close()
        flash(f'Successfully checked {len(expenses)} receipts. Updated {updated_count} records to match your business list.', 'success')
    except Exception as e:
        flash(f'Error during reprocessing: {str(e)}', 'error')
        
    return redirect(url_for('locations_page'))

@app.route('/')
@login_required
def index():
    """Home page showing recent expenses and upload form."""
    conn = sqlite3.connect('receipts.db')
    cursor = conn.cursor()
    
    # Get recent expenses for current user
    cursor.execute('''
        SELECT id, merchant_name, amount, date, category, description, location, address
        FROM expenses 
        WHERE user_id = ?
        ORDER BY date DESC, created_at DESC 
        LIMIT 10
    ''', (current_user.id,))
    recent_expenses = cursor.fetchall()
    
    # Get summary statistics for current user
    cursor.execute('SELECT COUNT(*), SUM(amount) FROM expenses WHERE user_id = ?', (current_user.id,))
    total_count, total_amount = cursor.fetchone()
    total_amount = total_amount or 0
    
    # Get category breakdown for current user
    cursor.execute('''
        SELECT category, SUM(amount), COUNT(*)
        FROM expenses 
        WHERE user_id = ?
        GROUP BY category 
        ORDER BY SUM(amount) DESC
    ''', (current_user.id,))
    category_breakdown = cursor.fetchall()

    # Get location breakdown for current month
    current_month = datetime.now().strftime('%m')
    current_year = datetime.now().strftime('%Y')
    cursor.execute('''
        SELECT 
            CASE 
                WHEN location LIKE '%Reno%' THEN 'Reno, NV'
                WHEN location LIKE '%Sparks%' THEN 'Sparks, NV'
                ELSE COALESCE(location, 'Other')
            END as loc_group,
            SUM(amount), COUNT(*)
        FROM expenses 
        WHERE user_id = ? AND strftime('%m', date) = ? AND strftime('%Y', date) = ?
        GROUP BY loc_group
        ORDER BY SUM(amount) DESC
    ''', (current_user.id, current_month, current_year))
    location_breakdown_month = cursor.fetchall()
    
    # Get all-time location breakdown
    cursor.execute('''
        SELECT 
            CASE 
                WHEN location LIKE '%Reno%' THEN 'Reno, NV'
                WHEN location LIKE '%Sparks%' THEN 'Sparks, NV'
                ELSE COALESCE(location, 'Other')
            END as loc_group,
            SUM(amount), COUNT(*)
        FROM expenses 
        WHERE user_id = ?
        GROUP BY loc_group
        ORDER BY SUM(amount) DESC
    ''', (current_user.id,))
    location_breakdown_all = cursor.fetchall()
    
    conn.close()
    
    form = ReceiptForm()
    
    return render_template('index.html', 
                         form=form,
                         recent_expenses=recent_expenses,
                         total_count=total_count,
                         total_amount=total_amount,
                         category_breakdown=category_breakdown,
                         location_breakdown=location_breakdown_month,
                         location_breakdown_all=location_breakdown_all)

def _ocr_cache_path(filename):
    return os.path.join(OCR_CACHE_FOLDER, f'{current_user.id}_{secure_filename(filename)}.json')


def stage_ocr_for_review(ocr_result, filename, file_hash):
    """Clean an OCR result, flag duplicates, park it on disk and return the review URL."""
    ocr_result['merchant_name'] = clean_merchant_name(ocr_result.get('merchant_name', ''))
    ocr_result['location'] = correct_location_by_zip(ocr_result.get('address', ''), ocr_result.get('location', ''))

    location_match = find_matching_location(ocr_result.get('address'))
    if location_match:
        ocr_result['merchant_name'] = location_match[1]
        if location_match[2]:
            ocr_result['category'] = location_match[2]
        ocr_result['location_match'] = {
            'id': location_match[0],
            'name': location_match[1],
            'category': location_match[2]
        }

    duplicates = None
    if ocr_result.get('merchant_name') and ocr_result.get('amount'):
        duplicates = check_for_duplicates(
            ocr_result['merchant_name'],
            ocr_result['amount'],
            ocr_result.get('date'),
            file_hash,
            current_user.id
        )

    ocr_result['file_hash'] = file_hash
    ocr_result['duplicates'] = duplicates
    if hasattr(ocr_result.get('date'), 'strftime'):
        ocr_result['date'] = ocr_result['date'].strftime('%Y-%m-%d')

    prune_staged_ocr()
    with open(_ocr_cache_path(filename), 'w', encoding='utf-8') as handle:
        json.dump(ocr_result, handle, default=str)
    return url_for('review_receipt', filename=filename)


def load_staged_ocr(filename):
    """Read a pending review draft. It stays on disk until saved/discarded so a refresh doesn't lose it."""
    path = _ocr_cache_path(filename)
    if not os.path.exists(path):
        return None
    with open(path, 'r', encoding='utf-8') as handle:
        return json.load(handle)


def discard_staged_ocr(filename):
    try:
        os.remove(_ocr_cache_path(filename))
    except (OSError, TypeError):
        pass


def prune_staged_ocr(max_age_hours=24):
    """Drop review drafts that were never saved."""
    cutoff = datetime.now().timestamp() - max_age_hours * 3600
    for name in os.listdir(OCR_CACHE_FOLDER):
        path = os.path.join(OCR_CACHE_FOLDER, name)
        try:
            if os.path.getmtime(path) < cutoff:
                os.remove(path)
        except OSError:
            pass


def prune_originals(originals_dir, max_age_days=14):
    """Untouched copies of cropped photos are kept briefly (to diagnose or undo a bad crop), then removed."""
    if not os.path.isdir(originals_dir):
        return
    cutoff = datetime.now().timestamp() - max_age_days * 86400
    for name in os.listdir(originals_dir):
        path = os.path.join(originals_dir, name)
        try:
            if os.path.getmtime(path) < cutoff:
                os.remove(path)
        except OSError:
            pass


@app.route('/upload', methods=['POST'])
@login_required
def upload_receipt():
    """Handle receipt upload and show processing screen."""
    form = ReceiptForm()
    
    if form.validate_on_submit():
        file = form.file.data
        filename = secure_filename(file.filename)
        
        # Add timestamp to filename to avoid conflicts
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_")
        filename = timestamp + filename
        
        filepath = os.path.join(app.config['UPLOAD_FOLDER'], filename)
        file.save(filepath)
        
        # Store filename in session for the AJAX processing
        session['processing_filename'] = filename
        
        # Create a simple form for CSRF token
        csrf_form = FlaskForm()
        
        # Show processing screen
        return render_template('processing.html', filename=filename, form=csrf_form)
    
    flash('Invalid file upload', 'error')
    return redirect(url_for('index'))

@app.route('/process_receipt_ajax', methods=['POST'])
@login_required
def process_receipt_ajax():
    """Process receipt via AJAX and return JSON response."""
    try:
        filename = request.form.get('filename')
        if not filename:
            return jsonify({'success': False, 'error': 'No filename provided'})
            
        filepath = os.path.join(app.config['UPLOAD_FOLDER'], filename)
        if not os.path.exists(filepath):
            return jsonify({'success': False, 'error': 'File not found'})
        
        # Calculate file hash for duplicate detection
        file_hash = calculate_file_hash(filepath)
        
        # Process the receipt with OCR
        print(f"Processing receipt: {filename}")
        ocr_result = receipt_ocr.process_receipt(filepath)
        print(f"OCR processing complete. Success: {ocr_result.get('success', False)}")
        print(f"OCR result keys: {list(ocr_result.keys()) if ocr_result else 'None'}")
        
        # DEBUG: Print OCR result keys and processed_filename
        print(f"DEBUG: OCR result keys: {list(ocr_result.keys())}")
        print(f"DEBUG: processed_filename in result: {ocr_result.get('processed_filename')}")
        print(f"DEBUG: converted_filename in result: {ocr_result.get('converted_filename')}")

        # Handle PDF conversion (filename change)
        processed_filename = ocr_result.get('processed_filename')
        if not processed_filename:
            processed_filename = ocr_result.get('converted_filename')
            
        if processed_filename:
            print(f"DEBUG: Updating filename from {filename} to {processed_filename}")
            filename = processed_filename

        if not ocr_result.get('success', False):
            return jsonify({
                'success': False, 
                'error': ocr_result.get('error', 'OCR processing failed')
            })
        
        return jsonify({
            'success': True,
            'redirect_url': stage_ocr_for_review(ocr_result, filename, file_hash)
        })

    except Exception as e:
        print(f"Error in AJAX processing: {str(e)}")
        import traceback
        traceback.print_exc()
        print(f"Error type: {type(e).__name__}")
        print(f"Error args: {e.args}")
        
        # Clean up the file on error
        filename = request.form.get('filename')
        if filename:
            filepath = os.path.join(app.config['UPLOAD_FOLDER'], filename)
            if os.path.exists(filepath):
                os.remove(filepath)
        
        return jsonify({'success': False, 'error': str(e)})

@app.route('/capture')
@login_required
def capture_page():
    """Mobile-first capture screen: take one or many photos of a receipt and read them together."""
    return render_template('capture.html', form=FlaskForm(), max_photos=MAX_CAPTURE_PHOTOS)


class CaptureInputError(Exception):
    """The uploaded photos can't be used (message is safe to show the user)."""
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def _capture_uploads():
    """Validate the multipart request and return (uploads, autocrop)."""
    if not FlaskForm().validate_on_submit():
        raise CaptureInputError('Session expired - reload the page and try again.')
    uploads = [f for f in request.files.getlist('photos') if f and f.filename]
    if not uploads:
        raise CaptureInputError('Add at least one photo.')
    if len(uploads) > MAX_CAPTURE_PHOTOS:
        raise CaptureInputError(f'Up to {MAX_CAPTURE_PHOTOS} photos per receipt.')
    return uploads, request.form.get('autocrop', '1') != '0'


def _remove_capture_files(cleanup, photo_paths):
    originals_dir = os.path.join(app.config['UPLOAD_FOLDER'], 'originals')
    leftovers = list(cleanup)
    if photo_paths:
        leftovers.append(os.path.splitext(photo_paths[0])[0] + '_receipt.jpg')       # stitched image
    leftovers += [os.path.join(originals_dir, os.path.basename(p)) for p in cleanup]
    for path in leftovers:
        if os.path.exists(path):
            try:
                os.remove(path)
            except OSError:
                pass


def _ingest_capture_photos(uploads, autocrop):
    """Save, de-duplicate and crop the uploaded photos.

    Returns (photo_paths, photo_hashes, notes, cleanup). On any failure the files saved so far are removed.
    """
    originals_dir = os.path.join(app.config['UPLOAD_FOLDER'], 'originals')
    prune_originals(originals_dir)
    batch = f"{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}"
    photo_paths, photo_hashes, notes, cleanup = [], [], [], []
    try:
        for position, upload in enumerate(uploads, 1):
            ext = os.path.splitext(secure_filename(upload.filename))[1].lower()
            if ext not in ('.jpg', '.jpeg', '.png'):
                raise CaptureInputError(f'Photo {position}: only JPG or PNG images are supported.')

            path = os.path.join(app.config['UPLOAD_FOLDER'], f'{batch}_{position}{ext}')
            upload.save(path)
            cleanup.append(path)

            digest = calculate_file_hash(path)
            if digest in photo_hashes:
                first = photo_hashes.index(digest) + 1
                notes.append({'level': 'warning',
                              'message': f'Photo {position} is an exact copy of photo {first} - skipped.'})
                os.remove(path)
                continue
            photo_hashes.append(digest)
            photo_paths.append(path)

            # Crop after hashing so duplicate detection always compares the untouched upload
            if autocrop and auto_crop_file(path, originals_dir=originals_dir).missed:
                notes.append({'level': 'info',
                              'message': f"Couldn't find the receipt edges in photo {position} - used the full photo."})
    except Exception:
        _remove_capture_files(cleanup, photo_paths)
        raise
    return photo_paths, photo_hashes, notes, cleanup


def _combined_hash(photo_hashes):
    return photo_hashes[0] if len(photo_hashes) == 1 else hashlib.sha256('|'.join(photo_hashes).encode()).hexdigest()


@app.route('/capture/process', methods=['POST'])
@login_required
def capture_process():
    """Read 1..N ordered photos as a single receipt right now and return the review URL."""
    try:
        uploads, autocrop = _capture_uploads()
        photo_paths, photo_hashes, notes, cleanup = _ingest_capture_photos(uploads, autocrop)
    except CaptureInputError as e:
        return jsonify({'success': False, 'error': str(e)}), e.status
    except Exception as e:
        app.logger.exception('Saving capture photos failed')
        return jsonify({'success': False, 'error': str(e)}), 500

    try:
        if len(photo_paths) == 1:
            ocr_result = receipt_ocr.process_receipt(photo_paths[0])
        else:
            ocr_result = receipt_ocr.process_receipt(photo_paths[0], photo_paths=photo_paths)
        file_hash = _combined_hash(photo_hashes)

        if not ocr_result.get('success', False):
            raise RuntimeError(ocr_result.get('error', 'OCR processing failed'))

        filename = (ocr_result.get('processed_filename') or ocr_result.get('converted_filename')
                    or os.path.basename(photo_paths[0]))
        ocr_result['photo_notes'] = notes + ocr_result.get('photo_notes', [])
        return jsonify({'success': True, 'redirect_url': stage_ocr_for_review(ocr_result, filename, file_hash)})

    except Exception as e:
        app.logger.exception('Capture processing failed')
        _remove_capture_files(cleanup, photo_paths)
        return jsonify({'success': False, 'error': str(e)}), 500


# ---- snap and go: save now, read in the background, approve later from the inbox -----------------------------

SCAN_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix='scan-reader')
SAME_AMOUNT_DATE = ('same_file', 'same_amount_date')          # reasons that mean "this is a duplicate"


def _norm_amount(value):
    try:
        return round(float(value), 2)
    except (TypeError, ValueError):
        return None


def _scan_summary(scan):
    """What the inbox/status endpoints show for a scan (merchant, amount, date from the best read so far)."""
    result = scan.get('result') or {}
    return {
        'merchant': result.get('merchant_name') or scan.get('quick_merchant'),
        'amount': result.get('amount') if result.get('amount') is not None else scan.get('quick_amount'),
        'date': result.get('date') or scan.get('quick_date'),
    }


def _duplicate_check_for_scan(user_id, merchant, amount, date, file_hash, scan_id):
    """Check a scan against saved expenses AND other receipts still waiting in the inbox.

    Returns {'status': 'new' | 'maybe' | 'duplicate', 'matches': [...]}. The same amount on the same date is
    the main signal; 'maybe' means that match was at a differently named store.
    """
    matches = []
    amount, date = _norm_amount(amount), (str(date)[:10] if date else None)
    saved = check_for_duplicates(merchant or '', amount, date, file_hash, user_id=user_id)
    for reason, rows in (('same_file', saved['exact_file']), ('same_amount_date', saved['exact_match']),
                         ('same_amount_date_other_store', saved['similar'])):
        for row in rows:
            matches.append({'kind': 'expense', 'reason': reason, 'id': row[0], 'merchant': row[1],
                            'amount': row[2], 'date': row[3]})

    for other in scan_store.other_open_scans(user_id, scan_id):
        info = _scan_summary(other)
        if file_hash and other.get('file_hash') == file_hash:
            reason = 'same_file'
        elif amount is not None and date and _norm_amount(info['amount']) == amount and str(info['date'] or '')[:10] == date:
            reason = 'same_amount_date'
        else:
            continue
        matches.append({'kind': 'scan', 'reason': reason, 'id': other['id'], 'merchant': info['merchant'],
                        'amount': info['amount'], 'date': info['date']})

    if any(m['reason'] in SAME_AMOUNT_DATE for m in matches):
        status = 'duplicate'
    elif matches:
        status = 'maybe'
    else:
        status = 'new'
    return {'status': status, 'matches': matches}


def _build_scan_entry(ocr_result, user_id, file_hash, filename):
    """Clean an OCR result into the dict that is stored, approved, or shown on the review screen."""
    merchant = clean_merchant_name((ocr_result.get('merchant_name') or '').strip())
    location = correct_location_by_zip(ocr_result.get('address', ''), ocr_result.get('location', ''))
    match = find_matching_location(ocr_result.get('address'), user_id=user_id)
    category, location_match = None, None
    if match:
        merchant, category = match[1], (match[2] or None)
        location_match = {'id': match[0], 'name': match[1], 'category': match[2]}
    category = category or infer_category_from_merchant(merchant)

    date_val = ocr_result.get('date')
    if hasattr(date_val, 'isoformat'):
        date_val = date_val.isoformat()
    entry = {k: ocr_result.get(k) for k in ('address', 'subtotal', 'tax_amount', 'receipt_total', 'tax_rate',
                                            'discount_amount', 'store_credit_used', 'prior_payments',
                                            'payment_method', 'payment_notes', 'store_number', 'transaction_number',
                                            'raw_text', 'method', 'page_count', 'is_multipage')}
    entry.update({
        'merchant_name': merchant, 'location': location, 'location_match': location_match, 'category': category,
        'amount': _norm_amount(ocr_result.get('amount')), 'date': str(date_val)[:10] if date_val else None,
        'items': serialize_items(ocr_result.get('items')), 'photo_notes': list(ocr_result.get('photo_notes') or []),
        'file_hash': file_hash, 'receipt_filename': filename,
    })
    return entry


def _review_reasons(entry, dup):
    """Why a read receipt needs a human look before it can be approved in one tap."""
    reasons = []
    if not entry.get('merchant_name'):
        reasons.append('Store name missing')
    if entry.get('amount') is None or entry['amount'] <= 0:
        reasons.append('Total missing or unreadable')
    if not entry.get('date'):
        reasons.append('Date missing')
    if dup['status'] == 'duplicate':
        reasons.append('Looks like a duplicate')
    elif dup['status'] == 'maybe':
        reasons.append('Same total and date as another receipt')
    return reasons


def _scan_paths(scan):
    folder = app.config['UPLOAD_FOLDER']
    return [os.path.join(folder, name) for name in (scan.get('photo_paths') or [])]


def _run_scan(scan_id):
    """Background reader: a quick merchant/total/date read (for the instant duplicate check), then the full read."""
    scan = scan_store.get_scan(scan_id)
    if not scan or scan['status'] != 'processing':
        return
    user_id = scan['user_id']
    try:
        photos = [p for p in _scan_paths(scan) if os.path.exists(p)]
        if not photos:
            raise RuntimeError('The uploaded photos are no longer on the server.')

        quick = receipt_ocr.quick_read([photos[0], photos[-1]] if len(photos) > 1 else photos)
        if quick and (quick['amount'] is not None or quick['date']):
            dup = _duplicate_check_for_scan(user_id, quick['merchant_name'], quick['amount'], quick['date'],
                                            scan['file_hash'], scan_id)
            scan_store.update_scan(scan_id, quick_merchant=quick['merchant_name'], quick_amount=quick['amount'],
                                   quick_date=quick['date'], quick_status='done',
                                   dup_status=dup['status'], dup_info=dup)
        else:
            scan_store.update_scan(scan_id, quick_status='failed')

        ocr_result = receipt_ocr.process_receipt(photos[0], photo_paths=photos if len(photos) > 1 else None)
        if not ocr_result.get('success', False):
            raise RuntimeError(ocr_result.get('error', 'Could not read this receipt'))

        filename = ocr_result.get('processed_filename') or ocr_result.get('converted_filename') or os.path.basename(photos[0])
        ocr_result['photo_notes'] = list(scan.get('notes') or []) + list(ocr_result.get('photo_notes') or [])
        entry = _build_scan_entry(ocr_result, user_id, scan['file_hash'], filename)
        for note in subtotal_note(entry['items'], entry.get('subtotal')):
            if note not in entry['photo_notes']:
                entry['photo_notes'].append(note)

        dup = _duplicate_check_for_scan(user_id, entry['merchant_name'], entry['amount'], entry['date'],
                                        scan['file_hash'], scan_id)
        reasons = _review_reasons(entry, dup)
        scan_store.update_scan(scan_id, status='needs_review' if reasons else 'ready', filename=filename, result=entry,
                               dup_status=dup['status'], dup_info=dup, notes=reasons, error=None)
    except Exception as exc:
        app.logger.exception('Scan %s failed', scan_id)
        scan_store.update_scan(scan_id, status='error', error=str(exc)[:300])


def _queue_scan(scan_id):
    if app.config.get('SCANS_SYNC'):                  # tests (and debugging) run the reader inline
        _run_scan(scan_id)
    else:
        SCAN_EXECUTOR.submit(_run_scan, scan_id)


@app.route('/capture/submit', methods=['POST'])
@login_required
def capture_submit():
    """Snap and go: save the photos, start reading in the background, and return straight away."""
    try:
        uploads, autocrop = _capture_uploads()
        photo_paths, photo_hashes, notes, _ = _ingest_capture_photos(uploads, autocrop)
    except CaptureInputError as e:
        return jsonify({'success': False, 'error': str(e)}), e.status
    except Exception as e:
        app.logger.exception('Saving capture photos failed')
        return jsonify({'success': False, 'error': str(e)}), 500

    scan_id = scan_store.create_scan(current_user.id, os.path.basename(photo_paths[0]), _combined_hash(photo_hashes),
                                     photo_count=len(photo_paths), photo_paths=[os.path.basename(p) for p in photo_paths],
                                     notes=notes)
    _queue_scan(scan_id)
    return jsonify({'success': True, 'scan_id': scan_id, 'status_url': url_for('scan_status', scan_id=scan_id)})


@app.route('/scans/<scan_id>/status')
@login_required
def scan_status(scan_id):
    scan = scan_store.get_scan(scan_id, current_user.id)
    if not scan:
        return jsonify({'success': False, 'error': 'Not found'}), 404
    dup = scan.get('dup_info') or {'status': scan.get('dup_status') or 'unknown', 'matches': []}
    return jsonify({
        'success': True, 'status': scan['status'], 'quick_status': scan['quick_status'],
        'dup_status': scan['dup_status'], 'matches': dup.get('matches', []), 'error': scan.get('error'),
        'reasons': scan.get('notes') if scan['status'] in ('needs_review', 'ready') else [],
        **_scan_summary(scan),
        'review_url': url_for('inbox_review', scan_id=scan_id) if scan['status'] in ('ready', 'needs_review') else None,
    })


def _insert_expense_from_entry(conn, user_id, entry, filename, file_hash):
    cursor = conn.cursor()
    cursor.execute('''
        INSERT INTO expenses (user_id, merchant_name, location, address, amount, date, category, description,
                              receipt_filename, file_hash, subtotal, tax_amount, receipt_total, discount_amount,
                              store_credit_used, prior_payments, payment_method, payment_notes,
                              store_number, transaction_number, tax_rate, raw_json)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    ''', (user_id, entry['merchant_name'], entry.get('location'), entry.get('address'), entry['amount'], entry['date'],
          entry.get('category') or 'other', entry.get('description'), filename, file_hash,
          entry.get('subtotal') if entry.get('subtotal') is not None else 0,
          entry.get('tax_amount') if entry.get('tax_amount') is not None else 0,
          entry.get('receipt_total') if entry.get('receipt_total') is not None else 0,
          entry.get('discount_amount') or 0,
          entry.get('store_credit_used') or 0, entry.get('prior_payments') or 0,
          (entry.get('payment_method') or '').strip(),
          (entry.get('payment_notes') or '').strip(),
          (entry.get('store_number') or '').strip(),
          (entry.get('transaction_number') or '').strip(),
          entry.get('tax_rate'), entry.get('raw_text')))
    expense_id = cursor.lastrowid
    for item in entry.get('items') or []:
        if item.get('description') and item.get('price') is not None:
            cursor.execute('INSERT INTO receipt_items (expense_id, sku, description, price, quantity, raw_line) '
                           'VALUES (?, ?, ?, ?, ?, ?)',
                           (expense_id, item.get('sku'), item['description'], item['price'],
                            item.get('quantity') or 1, item.get('raw_line')))
    return expense_id


def _approve_scan(scan, force=False):
    """Save a read receipt as an expense. Returns (ok, message). Re-checks duplicates first."""
    entry = scan.get('result')
    if scan['status'] not in ('ready', 'needs_review') or not entry:
        return False, 'This receipt is not ready yet.'
    if not (entry.get('merchant_name') and entry.get('amount') is not None and entry.get('date')):
        return False, 'Fill in the missing details first (use Review).'
    dup = _duplicate_check_for_scan(scan['user_id'], entry['merchant_name'], entry['amount'], entry['date'],
                                    scan['file_hash'], scan['id'])
    if dup['status'] == 'duplicate' and not force:
        scan_store.update_scan(scan['id'], status='needs_review', dup_status=dup['status'], dup_info=dup,
                               notes=_review_reasons(entry, dup))
        return False, 'Looks like a duplicate - review it or save anyway.'

    conn = sqlite3.connect('receipts.db', timeout=30)
    try:
        expense_id = _insert_expense_from_entry(conn, scan['user_id'], entry, scan['filename'], scan['file_hash'])
        conn.commit()
    finally:
        conn.close()
    scan_store.update_scan(scan['id'], status='saved', expense_id=expense_id)
    return True, 'Saved.'


def _discard_scan(scan):
    folder = app.config['UPLOAD_FOLDER']
    names = set(scan.get('photo_paths') or []) | ({scan['filename']} if scan.get('filename') else set())
    for name in names:
        for path in (os.path.join(folder, name), os.path.join(folder, 'originals', name)):
            if os.path.exists(path):
                try:
                    os.remove(path)
                except OSError:
                    pass
    scan_store.update_scan(scan['id'], status='discarded')


@app.route('/inbox')
@login_required
def inbox():
    scan_store.fail_stale()
    scans = scan_store.list_scans(current_user.id)
    for scan in scans:
        scan['summary'] = _scan_summary(scan)
    clean = [s for s in scans if s['status'] == 'ready' and s['dup_status'] == 'new']
    return render_template('inbox.html', scans=scans, clean_count=len(clean), form=FlaskForm())


def _inbox_post(scan_id=None):
    """Common checks for inbox actions: CSRF-valid form and (when given) a scan owned by this user."""
    if not FlaskForm().validate_on_submit():
        flash('Session expired - please try again.', 'error')
        return None, False
    scan = scan_store.get_scan(scan_id, current_user.id) if scan_id else None
    if scan_id and not scan:
        flash('That receipt was not found.', 'error')
        return None, False
    return scan, True


@app.route('/inbox/<scan_id>/approve', methods=['POST'])
@login_required
def inbox_approve(scan_id):
    scan, ok = _inbox_post(scan_id)
    if ok:
        done, message = _approve_scan(scan, force=request.form.get('force') == '1')
        flash(message if not done else f"Saved {scan['result']['merchant_name']} ${scan['result']['amount']:.2f}.",
              'success' if done else 'warning')
    return redirect(url_for('inbox'))


@app.route('/inbox/approve_ready', methods=['POST'])
@login_required
def inbox_approve_ready():
    _, ok = _inbox_post()
    if not ok:
        return redirect(url_for('inbox'))
    saved = held = 0
    for scan in scan_store.list_scans(current_user.id, ('ready',)):
        if scan['dup_status'] != 'new':
            continue
        done, _ = _approve_scan(scan)
        saved, held = saved + int(done), held + int(not done)
    flash(f'Saved {saved} receipt{"" if saved == 1 else "s"}.' + (f' {held} held back - check them.' if held else ''),
          'success' if not held else 'warning')
    return redirect(url_for('inbox'))


@app.route('/inbox/<scan_id>/discard', methods=['POST'])
@login_required
def inbox_discard(scan_id):
    scan, ok = _inbox_post(scan_id)
    if ok:
        _discard_scan(scan)
        flash('Receipt discarded.', 'success')
    return redirect(url_for('inbox'))


@app.route('/inbox/<scan_id>/retry', methods=['POST'])
@login_required
def inbox_retry(scan_id):
    scan, ok = _inbox_post(scan_id)
    if ok:
        if scan['status'] != 'error' or not any(os.path.exists(p) for p in _scan_paths(scan)):
            flash('This receipt can\'t be retried - discard it and scan again.', 'warning')
        else:
            scan_store.update_scan(scan_id, status='processing', error=None, quick_status='pending')
            _queue_scan(scan_id)
            flash('Reading it again.', 'success')
    return redirect(url_for('inbox'))


@app.route('/inbox/<scan_id>/review')
@login_required
def inbox_review(scan_id):
    """Open the full review screen for a scan (edit anything, then save)."""
    scan = scan_store.get_scan(scan_id, current_user.id)
    if not scan or not scan.get('result'):
        flash('That receipt is not ready for review yet.', 'warning')
        return redirect(url_for('inbox'))
    entry = dict(scan['result'])
    entry['scan_id'] = scan_id
    return redirect(stage_ocr_for_review(entry, scan['filename'], scan['file_hash']))


@app.route('/review/<filename>')
@login_required 
def review_receipt(filename):
    """Review page for processed receipt."""
    # Get OCR results from session
    ocr_result = load_staged_ocr(filename)
    if not ocr_result:
        flash('Receipt processing data not found. Please upload again.', 'error')
        return redirect(url_for('index'))
    
    # Get user's saved locations for quick selection
    conn = sqlite3.connect('receipts.db')
    cursor = conn.cursor()
    cursor.execute('SELECT name, address, category FROM locations WHERE user_id = ? ORDER BY name ASC', (current_user.id,))
    locations = [{'name': r[0], 'address': r[1], 'category': r[2]} for r in cursor.fetchall()]
    conn.close()

    # Populate raw_json if available
    form = ExpenseForm()
    if ocr_result.get('raw_text'):
        form.raw_json.data = ocr_result['raw_text']
    # Preselect the category (saved-store match first, then a guess from the merchant name)
    form.category.data = ocr_result.get('category') or infer_category_from_merchant(ocr_result.get('merchant_name'))
    
    return render_template('edit_expense.html', 
                         form=form,
                         ocr_result=ocr_result,
                         locations=locations,
                         filename=filename)

ALLOWED_DOC_EXTENSIONS = {'jpg', 'jpeg', 'png', 'webp', 'pdf'}


def _load_user_locations(user_id):
    conn = sqlite3.connect('receipts.db')
    try:
        rows = conn.execute(
            'SELECT name, address, category FROM locations WHERE user_id = ? ORDER BY name ASC',
            (user_id,)
        ).fetchall()
    finally:
        conn.close()
    return [{'name': r[0], 'address': r[1], 'category': r[2]} for r in rows]


def _extract_items_from_form(form_data):
    """Parse item_<i>_* fields submitted from edit_expense.html."""
    items = []
    items_count = form_data.get('items_count')
    if not items_count:
        return items
    try:
        count = int(items_count)
    except (ValueError, TypeError):
        return items
    for i in range(max(0, count)):
        sku = (form_data.get(f'item_{i}_sku') or '').strip() or None
        description = (form_data.get(f'item_{i}_description') or '').strip()
        price = (form_data.get(f'item_{i}_price') or '').strip()
        quantity = (form_data.get(f'item_{i}_quantity') or '1').strip()
        raw_line = form_data.get(f'item_{i}_raw_line')
        if description and price != '':
            try:
                items.append({
                    'sku': sku,
                    'description': description,
                    'price': float(price),
                    'quantity': int(quantity) if quantity else 1,
                    'raw_line': raw_line,
                })
            except ValueError:
                continue
    return items


def _save_expense_items(cursor, expense_id, items):
    for item in items:
        cursor.execute('''
            INSERT INTO receipt_items (expense_id, sku, description, price, quantity, raw_line)
            VALUES (?, ?, ?, ?, ?, ?)
        ''', (
            expense_id,
            item['sku'],
            item['description'],
            item['price'],
            item['quantity'],
            item['raw_line'],
        ))


def _save_optional_receipt_upload(file_storage):
    """Save an optional receipt/documentation upload. Returns (filename, file_hash, error)."""
    if not file_storage or not file_storage.filename:
        return None, None, None
    original = secure_filename(file_storage.filename)
    ext = os.path.splitext(original)[1].lstrip('.').lower()
    if ext not in ALLOWED_DOC_EXTENSIONS:
        return None, None, 'Unsupported file type. Please upload a JPG, PNG, WEBP, or PDF file.'
    timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
    unique_name = f"{timestamp}_{uuid.uuid4().hex[:6]}_{original}"
    filepath = os.path.join(app.config['UPLOAD_FOLDER'], unique_name)
    file_storage.save(filepath)
    return unique_name, calculate_file_hash(filepath), None


def _form_to_ocr_result(form, items, raw_text=None):
    """Build template-compatible dict from submitted form values so errors never wipe user input."""
    date_val = form.date.data.isoformat() if form.date.data else (request.form.get('date') or '')
    return {
        'merchant_name': form.merchant_name.data or '',
        'location': form.location.data or '',
        'address': form.address.data or '',
        'amount': form.amount.data if form.amount.data is not None else request.form.get('amount', ''),
        'date': date_val,
        'subtotal': form.subtotal.data if form.subtotal.data is not None else request.form.get('subtotal', ''),
        'tax_amount': form.tax_amount.data if form.tax_amount.data is not None else request.form.get('tax_amount', ''),
        'receipt_total': form.receipt_total.data if form.receipt_total.data is not None else request.form.get('receipt_total', ''),
        'discount_amount': form.discount_amount.data if form.discount_amount.data is not None else request.form.get('discount_amount', ''),
        'store_credit_used': form.store_credit_used.data if form.store_credit_used.data is not None else request.form.get('store_credit_used', ''),
        'prior_payments': form.prior_payments.data if form.prior_payments.data is not None else request.form.get('prior_payments', ''),
        'payment_method': form.payment_method.data if form.payment_method.data is not None else request.form.get('payment_method', ''),
        'payment_notes': form.payment_notes.data if form.payment_notes.data is not None else request.form.get('payment_notes', ''),
        'store_number': form.store_number.data if form.store_number.data is not None else request.form.get('store_number', ''),
        'transaction_number': form.transaction_number.data if form.transaction_number.data is not None else request.form.get('transaction_number', ''),
        'tax_rate': form.tax_rate.data if form.tax_rate.data is not None else request.form.get('tax_rate', ''),
        'raw_text': raw_text or form.raw_json.data,
        'items': items,
    }


@app.route('/expenses/new', methods=['GET', 'POST'])
@login_required
def new_expense():
    """Manually add an expense, with optional receipt or documentation upload."""
    form = ExpenseForm()
    locations = _load_user_locations(current_user.id)

    if request.method == 'POST':
        items = _extract_items_from_form(request.form)
        if form.validate_on_submit():
            doc_filename, doc_hash, upload_err = _save_optional_receipt_upload(request.files.get('receipt_file'))
            if upload_err:
                flash(upload_err, 'error')
                return render_template(
                    'edit_expense.html',
                    form=form,
                    ocr_result=_form_to_ocr_result(form, items),
                    locations=locations,
                    filename=None,
                    editing=False,
                    manual=True,
                )

            subtotal_value = form.subtotal.data if form.subtotal.data is not None else 0
            tax_amount_value = form.tax_amount.data if form.tax_amount.data is not None else 0
            discount_amount = form.discount_amount.data if form.discount_amount.data is not None else 0
            receipt_total_value = form.receipt_total.data if form.receipt_total.data is not None else round(subtotal_value + tax_amount_value - discount_amount, 2)
            store_credit_used = form.store_credit_used.data if form.store_credit_used.data is not None else 0
            prior_payments = form.prior_payments.data if form.prior_payments.data is not None else 0
            payment_method = (form.payment_method.data or '').strip()
            payment_notes = (form.payment_notes.data or '').strip()
            store_number = (form.store_number.data or '').strip()
            transaction_number = (form.transaction_number.data or '').strip()
            tax_rate_value = form.tax_rate.data if form.tax_rate.data is not None else None

            conn = sqlite3.connect('receipts.db')
            cursor = conn.cursor()
            cursor.execute('''
                INSERT INTO expenses (
                    user_id, merchant_name, location, address, amount, date, category,
                    description, receipt_filename, file_hash, subtotal, tax_amount,
                    receipt_total, discount_amount, store_credit_used, prior_payments,
                    payment_method, payment_notes, store_number, transaction_number,
                    tax_rate, raw_json
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ''', (
                current_user.id,
                form.merchant_name.data.strip(),
                (form.location.data or '').strip() or None,
                (form.address.data or '').strip() or None,
                form.amount.data,
                form.date.data,
                form.category.data,
                (form.description.data or '').strip() or None,
                doc_filename,
                doc_hash,
                subtotal_value,
                tax_amount_value,
                receipt_total_value,
                discount_amount,
                store_credit_used,
                prior_payments,
                payment_method,
                payment_notes,
                store_number,
                transaction_number,
                tax_rate_value,
                None,
            ))
            expense_id = cursor.lastrowid
            _save_expense_items(cursor, expense_id, items)
            conn.commit()
            conn.close()

            if request.form.get('save_action') == 'another':
                flash('Expense saved! Ready for the next one.', 'success')
                return redirect(url_for('new_expense'))

            flash('Expense saved successfully!', 'success')
            return redirect(url_for('view_expenses'))

        flash('Please check the highlighted fields below.', 'error')
        return render_template(
            'edit_expense.html',
            form=form,
            ocr_result=_form_to_ocr_result(form, items),
            locations=locations,
            filename=None,
            editing=False,
            manual=True,
        )

    # Optional prefill from a link, e.g. the COGS audit app's "add a receipt for this charge":
    # /expenses/new?merchant=...&amount=...&date=YYYY-MM-DD&category=inventory&description=...
    prefill = {'date': date.today().isoformat(), 'items': []}
    merchant = (request.args.get('merchant') or '').strip()[:100]
    if merchant:
        prefill['merchant_name'] = merchant
    try:
        amount = round(abs(float(request.args.get('amount', ''))), 2)
        if amount:
            prefill['amount'] = f'{amount:.2f}'
    except ValueError:
        pass
    try:
        prefill['date'] = date.fromisoformat(request.args.get('date', '')).isoformat()
    except ValueError:
        pass
    if request.args.get('category') in dict(EXPENSE_CATEGORIES):
        form.category.data = request.args['category']
    if request.args.get('description'):
        form.description.data = request.args['description'].strip()[:500]

    return render_template(
        'edit_expense.html',
        form=form,
        ocr_result=prefill,
        locations=locations,
        filename=None,
        editing=False,
        manual=True,
    )


@app.route('/save_expense', methods=['POST'])
@login_required
def save_expense():
    """Save expense to database."""
    form = ExpenseForm()
    items = _extract_items_from_form(request.form)
    filename = (request.form.get('filename') or '').strip() or None
    
    if form.validate_on_submit():
        conn = sqlite3.connect('receipts.db')
        cursor = conn.cursor()
        
        # Get file hash from form data
        file_hash = (request.form.get('file_hash') or '').strip() or None
        
        # Check if this was a PDF that was converted to an image
        processed_filename = (request.form.get('processed_filename') or '').strip() or None
        if processed_filename:
            actual_filename = processed_filename
            print(f"Using converted image filename: {actual_filename} (original: {filename})")
        else:
            actual_filename = filename
        
        subtotal_value = form.subtotal.data if form.subtotal.data is not None else 0
        tax_amount_value = form.tax_amount.data if form.tax_amount.data is not None else 0
        discount_amount = form.discount_amount.data if form.discount_amount.data is not None else 0
        receipt_total_value = form.receipt_total.data if form.receipt_total.data is not None else round(subtotal_value + tax_amount_value - discount_amount, 2)
        store_credit_used = form.store_credit_used.data if form.store_credit_used.data is not None else 0
        prior_payments = form.prior_payments.data if form.prior_payments.data is not None else 0
        payment_method = (form.payment_method.data or '').strip()
        payment_notes = (form.payment_notes.data or '').strip()
        store_number = (form.store_number.data or '').strip()
        transaction_number = (form.transaction_number.data or '').strip()
        tax_rate_value = form.tax_rate.data if form.tax_rate.data is not None else None
        
        # Insert the main expense including advanced totals
        cursor.execute('''
            INSERT INTO expenses (user_id, merchant_name, location, address, amount, date, category, description, receipt_filename, file_hash, subtotal, tax_amount, receipt_total, discount_amount, store_credit_used, prior_payments, payment_method, payment_notes, store_number, transaction_number, tax_rate, raw_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ''', (
            current_user.id,
            form.merchant_name.data,
            form.location.data,
            form.address.data,
            form.amount.data,
            form.date.data,
            form.category.data,
            form.description.data,
            actual_filename,
            file_hash,
            subtotal_value,
            tax_amount_value,
            receipt_total_value,
            discount_amount,
            store_credit_used,
            prior_payments,
            payment_method,
            payment_notes,
            store_number,
            transaction_number,
            tax_rate_value,
            form.raw_json.data
        ))
        
        expense_id = cursor.lastrowid
        _save_expense_items(cursor, expense_id, items)
        
        conn.commit()
        conn.close()
        if filename:
            discard_staged_ocr(filename)
        scan_id = request.form.get('scan_id')
        if scan_id and scan_store.get_scan(scan_id, current_user.id):
            scan_store.update_scan(scan_id, status='saved', expense_id=expense_id)
        
        flash('Expense saved successfully!', 'success')
        return redirect(url_for('index'))
    
    flash('Error saving expense. Please check the form.', 'error')
    return render_template(
        'edit_expense.html',
        form=form,
        ocr_result=_form_to_ocr_result(form, items),
        locations=_load_user_locations(current_user.id),
        filename=filename,
        editing=False,
        manual=not bool(filename),
    )

# ---- spending by store / city ---------------------------------------------------------------------

SPENDING_PERIODS = [('this_month', 'This month'), ('last_month', 'Last month'), ('last_30', 'Last 30 days'),
                    ('this_year', 'This year'), ('last_year', 'Last year'), ('all', 'All time')]
DEFAULT_SPENDING_PERIOD = 'this_year'
CITY_SQL = (
    "CASE WHEN location LIKE '%Reno%' THEN 'Reno, NV' WHEN location LIKE '%Sparks%' THEN 'Sparks, NV' "
    "WHEN location IS NULL OR TRIM(location) = '' THEN 'Unknown' ELSE TRIM(location) END"
)


def _month_start(d):
    return d.replace(day=1)


def _month_end(d):
    return (d.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)


def _parse_iso_date(value):
    try:
        return datetime.strptime((value or '').strip(), '%Y-%m-%d').date()
    except ValueError:
        return None


def spending_range(period, start_raw=None, end_raw=None, today=None):
    """Resolve a period choice to (key, label, start, end); start/end are dates or None (open ended)."""
    today = today or datetime.now().date()
    if period == 'custom':
        start, end = _parse_iso_date(start_raw), _parse_iso_date(end_raw)
        if start and end and start > end:
            start, end = end, start
        if start or end:
            fmt = lambda d: f"{d:%b} {d.day}, {d.year}"
            label = f"{fmt(start) if start else 'the beginning'} to {fmt(end) if end else 'today'}"
            return 'custom', label, start, end
        period = DEFAULT_SPENDING_PERIOD
    if period not in dict(SPENDING_PERIODS):
        period = DEFAULT_SPENDING_PERIOD

    label = dict(SPENDING_PERIODS)[period]
    if period == 'this_month':
        return period, label, _month_start(today), _month_end(today)
    if period == 'last_month':
        last = _month_start(today) - timedelta(days=1)
        return period, label, _month_start(last), last
    if period == 'last_30':
        return period, label, today - timedelta(days=29), today
    if period == 'this_year':
        return period, label, today.replace(month=1, day=1), today.replace(month=12, day=31)
    if period == 'last_year':
        return period, label, datetime(today.year - 1, 1, 1).date(), datetime(today.year - 1, 12, 31).date()
    return 'all', label, None, None


def _month_iter(start, end):
    d = _month_start(start)
    while d <= end:
        yield d
        d = (d + timedelta(days=32)).replace(day=1)


def _city_of(location):
    text = (location or '').strip()
    if not text:
        return 'Unknown'
    if 'reno' in text.lower():
        return 'Reno, NV'
    if 'sparks' in text.lower():
        return 'Sparks, NV'
    return text


def _load_store_index(user_id):
    """The user's receipts plus a StoreIndex that places each one at a physical store."""
    conn = sqlite3.connect('receipts.db')
    conn.row_factory = sqlite3.Row
    try:
        expenses = [dict(r) for r in conn.execute(
            'SELECT id, merchant_name, address, location, amount, date FROM expenses WHERE user_id = ?', (user_id,))]
        locations = [dict(r) for r in conn.execute(
            'SELECT id, name, address, store_codes FROM locations WHERE user_id = ?', (user_id,))]
    finally:
        conn.close()
    return StoreIndex(locations, expenses), expenses


def _trend_from_rows(pairs, start, end):
    """Spend per day (up to ~5 weeks), per month, or per year (beyond 3 years), zero-filled so gaps are visible.

    ``pairs`` are (iso_date, amount). Every receipt lands in exactly one bucket, so the columns always add up to
    the headline total.
    """
    dated = [(_parse_iso_date(d), a) for d, a in pairs]
    dated = [(d, a) for d, a in dated if d]
    if start is None or end is None:                   # open-ended: use the receipts' own first / last dates
        if not dated:
            return 'month', []
        start, end = start or min(d for d, _ in dated), end or max(d for d, _ in dated)

    span = (end - start).days
    bucket = 'day' if span <= 35 else 'year' if span > 36 * 31 else 'month'
    key_of = {'day': lambda d: d.isoformat(), 'month': lambda d: d.strftime('%Y-%m'), 'year': lambda d: str(d.year)}[bucket]
    totals = defaultdict(float)
    for d, amount in dated:
        totals[key_of(d)] += amount or 0

    buckets = []
    if bucket == 'day':
        for i in range(span + 1):
            d = start + timedelta(days=i)
            buckets.append({'key': d.isoformat(), 'label': str(d.day), 'full': d.strftime('%b ') + str(d.day)})
    elif bucket == 'month':
        months = list(_month_iter(start, end))
        for d in months:
            label = d.strftime("%b '%y") if len(months) > 12 else d.strftime('%b')
            buckets.append({'key': d.strftime('%Y-%m'), 'label': label, 'full': d.strftime('%B %Y')})
    else:
        for year in range(start.year, end.year + 1):
            buckets.append({'key': str(year), 'label': str(year), 'full': str(year)})
    for b in buckets:
        b['total'] = round(totals.get(b['key'], 0), 2)

    top = max((b['total'] for b in buckets), default=0)
    step = 1 if len(buckets) <= 12 else (5 if bucket == 'day' else 3)
    for i, b in enumerate(buckets):
        b['ratio'] = (b['total'] / top) if top else 0
        b['show_label'] = i % step == 0 or (bucket != 'day' and i == len(buckets) - 1)
    return bucket, buckets


def _group_rows(entries, field, total_override=None):
    """[(name, total, count, last_date)] for receipts grouped on ``field`` (case-insensitive), biggest first."""
    groups = {}
    for e in entries:
        g = groups.setdefault(e[field].strip().lower(), {'name': e[field].strip(), 'total': 0.0, 'count': 0, 'last': ''})
        g['total'] += e['amount'] or 0
        g['count'] += 1
        g['last'] = max(g['last'], e['date'] or '')
    return sorted(groups.values(), key=lambda g: (-g['total'], g['name'].lower()))


def _filter_by_store(index, rows, store=None, brand=None, merchant_key='merchant_name', address_key='address'):
    """Keep only the receipts that resolve to a store / brand (used by the expenses list and the exports)."""
    if not store and not brand:
        return rows
    store, brand = (store or '').strip().lower(), (brand or '').strip().lower()
    kept = []
    for row in rows:
        resolved = index.resolve(row[merchant_key], row[address_key])
        if (not store or resolved['store'].lower() == store) and (not brand or resolved['brand'].lower() == brand):
            kept.append(row)
    return kept


@app.route('/spending')
@login_required
def spending():
    """How much has been spent at each store (or brand, or city), for a chosen period."""
    period, period_label, start, end = spending_range(
        request.args.get('period'), request.args.get('start_date'), request.args.get('end_date'))
    group = request.args.get('group') if request.args.get('group') in ('store', 'brand', 'city') else 'store'
    chosen = (request.args.get('store') or '').strip() if group != 'city' else ''

    index, everything = _load_store_index(current_user.id)
    start_iso, end_iso = (start.isoformat() if start else None), (end.isoformat() if end else None)
    entries = []
    for e in everything:
        if (start_iso and (e['date'] or '') < start_iso) or (end_iso and (e['date'] or '') > end_iso):
            continue
        resolved = index.resolve(e['merchant_name'], e['address'])
        entries.append({**e, 'store': resolved['store'], 'brand': resolved['brand'], 'placed': resolved['placed'],
                        'city': _city_of(e['location'])})

    link_args = {'period': period, 'group': group}
    if period == 'custom':
        link_args.update(start_date=start_iso or '', end_date=end_iso or '')

    grand_total = sum(e['amount'] or 0 for e in entries)
    top = max((g['total'] for g in _group_rows(entries, group)), default=0)

    def row_for(g, field, share_of, ratio_of, href_group=None):
        return {
            'name': g['name'], 'total': round(g['total'], 2), 'count': g['count'],
            'avg': round(g['total'] / g['count'], 2) if g['count'] else 0,
            'share': round(g['total'] / share_of * 100, 1) if share_of else 0,
            'ratio': (g['total'] / ratio_of) if ratio_of else 0, 'last_date': g['last'],
            'href': url_for('spending', **{**link_args, 'group': href_group, 'store': g['name']}) if href_group else None,
            'receipts_href': url_for('view_expenses', **({'brand': g['name']} if field == 'brand' else {'store': g['name']}
                                     if field == 'store' else {'location': g['name']}),
                                     start_date=start_iso or '', end_date=end_iso or ''),
        }

    rows = [row_for(g, group, grand_total, top, href_group=group if group != 'city' else None)
            for g in _group_rows(entries, group)]

    selected, recent, children = None, [], []
    scope = entries
    if chosen:
        scope = [e for e in entries if e[group].strip().lower() == chosen.lower()]
        selected = next((r for r in rows if r['name'].lower() == chosen.lower()), None) or {
            'name': chosen, 'total': 0, 'count': 0, 'avg': 0, 'share': 0, 'ratio': 0, 'last_date': None,
            'receipts_href': url_for('view_expenses', **({'brand': chosen} if group == 'brand' else {'store': chosen}))}
        recent = [{'id': e['id'], 'date': e['date'], 'amount': e['amount'], 'merchant': e['merchant_name'],
                   'store': e['store']}
                  for e in sorted(scope, key=lambda e: (e['date'] or '', e['id']), reverse=True)[:15]]
        if group == 'brand':                          # a brand breaks down into its stores
            sub_rows = _group_rows(scope, 'store')
            sub_top = max((g['total'] for g in sub_rows), default=0)
            children = [row_for(g, 'store', selected['total'], sub_top, href_group='store') for g in sub_rows]

    bucket, trend = _trend_from_rows([(e['date'], e['amount']) for e in scope], start, end)

    # store numbers on receipts that no saved location claims yet (one-time assignment)
    unassigned = []
    if not chosen and group in ('store', 'brand'):
        for item in index.unassigned_codes(everything)[:5]:
            item['locations'] = [{'id': l['id'], 'name': l['name']} for l in index.locations_of_brand(item['brand_key'])]
            unassigned.append(item)
    unplaced = [e for e in entries if not e['placed']]

    summary_total = selected['total'] if selected else round(grand_total, 2)
    summary_count = selected['count'] if selected else len(entries)
    return render_template(
        'spending.html', period=period, period_label=period_label, periods=SPENDING_PERIODS, group=group,
        start_date=start_iso or '', end_date=end_iso or '',
        rows=rows, selected=selected, recent=recent, children=children, trend=trend, bucket=bucket,
        total=summary_total, count=summary_count,
        average=round(summary_total / summary_count, 2) if summary_count else 0,
        group_count=len(rows), link_args=link_args, unassigned=unassigned,
        unplaced_count=len(unplaced), unplaced_total=round(sum(e['amount'] or 0 for e in unplaced), 2),
        form=FlaskForm())


def _parse_store_codes(text):
    """'e203, E0205 #2028' -> (['E0203', 'E0205', '2028'], ['junk', ...])."""
    good, bad = [], []
    for token in re.split(r'[,;\s]+', text or ''):
        if not token.strip():
            continue
        code = normalize_code(token)
        if code and code not in good:
            good.append(code)
        elif not code:
            bad.append(token)
    return good, bad


def _add_codes_to_location(conn, user_id, location_id, new_codes, replace=False):
    row = conn.execute('SELECT store_codes FROM locations WHERE id = ? AND user_id = ?', (location_id, user_id)).fetchone()
    if row is None:
        return False
    existing = [] if replace else _parse_store_codes(row[0])[0]
    merged = existing + [c for c in new_codes if c not in existing]
    conn.execute('UPDATE locations SET store_codes = ? WHERE id = ? AND user_id = ?', (','.join(merged), location_id, user_id))
    return True


@app.route('/locations/<int:location_id>/codes', methods=['POST'])
@login_required
def set_location_codes(location_id):
    """Replace a location's store numbers (the numbers receipts print for it, e.g. E0205)."""
    codes, bad = _parse_store_codes(request.form.get('store_codes'))
    conn = sqlite3.connect('receipts.db')
    try:
        ok = _add_codes_to_location(conn, current_user.id, location_id, codes, replace=True)
        conn.commit()
    finally:
        conn.close()
    if not ok:
        flash('Location not found.', 'error')
    else:
        flash('Store numbers saved.' + (f' Ignored: {", ".join(bad)}.' if bad else ''), 'warning' if bad else 'success')
    return redirect(url_for('locations_page'))


@app.route('/locations/assign_code', methods=['POST'])
@login_required
def assign_store_code():
    """From the spending page: 'receipts numbered E0205 belong to this saved location'."""
    code = normalize_code(request.form.get('code'))
    try:
        location_id = int(request.form.get('location_id', ''))
    except ValueError:
        location_id = None
    back = request.form.get('next') or ''
    back = back if back.startswith('/spending') else url_for('spending')
    if not (FlaskForm().validate_on_submit() and code and location_id):
        flash('Could not save that store number.', 'error')
        return redirect(back)
    conn = sqlite3.connect('receipts.db')
    try:
        ok = _add_codes_to_location(conn, current_user.id, location_id, [code])
        name = conn.execute('SELECT name FROM locations WHERE id = ? AND user_id = ?', (location_id, current_user.id)).fetchone()
        conn.commit()
    finally:
        conn.close()
    flash(f'#{code} now counts as {name[0]}.' if ok and name else 'Location not found.', 'success' if ok else 'error')
    return redirect(back)


@app.route('/expenses')
@login_required
def view_expenses():
    """View all expenses with filtering options."""
    # Get filter parameters
    category_filter = request.args.get('category', '')
    year_filter = request.args.get('year', '')
    month_filter = request.args.get('month', '')
    start_date = request.args.get('start_date', '')
    end_date = request.args.get('end_date', '')
    location_filter = request.args.get('location', '')
    search_query = request.args.get('q', '')
    store_filter = request.args.get('store', '').strip()
    brand_filter = request.args.get('brand', '').strip()
    sort_by = request.args.get('sort', 'date_desc')  # Default sort
    
    conn = sqlite3.connect('receipts.db')
    cursor = conn.cursor()
    
    # Build query with filters (always filter by current user)
    query = '''
        SELECT e.id, e.merchant_name, e.amount, e.date, e.category, e.description, e.receipt_filename,
               e.tax_amount, e.discount_amount, e.tax_rate, e.subtotal, e.location, e.address,
               COUNT(ri.id) as item_count,
               e.receipt_total, e.store_credit_used, e.prior_payments, e.payment_method,
               e.payment_notes, e.store_number, e.transaction_number
        FROM expenses e
        LEFT JOIN receipt_items ri ON e.id = ri.expense_id
        WHERE e.user_id = ?
    '''
    params = [current_user.id]
    conditions = []
    
    if category_filter:
        conditions.append('e.category = ?')
        params.append(category_filter)
    
    if year_filter:
        conditions.append('strftime("%Y", e.date) = ?')
        params.append(year_filter)
    
    if month_filter:
        conditions.append('strftime("%m", e.date) = ?')
        params.append(f"{int(month_filter):02d}")

    if start_date:
        conditions.append('e.date >= ?')
        params.append(start_date)

    if end_date:
        conditions.append('e.date <= ?')
        params.append(end_date)

    if location_filter:
        conditions.append('(e.merchant_name LIKE ? OR e.location LIKE ? OR e.address LIKE ?)')
        params.extend([f'%{location_filter}%', f'%{location_filter}%', f'%{location_filter}%'])
    
    if search_query:
        conditions.append('e.merchant_name LIKE ?')
        params.append(f'%{search_query}%')
    
    if conditions:
        query += ' AND ' + ' AND '.join(conditions)
    
    query += ' GROUP BY e.id'
    
    # Add sorting
    if sort_by == 'date_asc':
        query += ' ORDER BY e.date ASC, e.created_at ASC'
    elif sort_by == 'amount_desc':
        query += ' ORDER BY e.amount DESC'
    elif sort_by == 'amount_asc':
        query += ' ORDER BY e.amount ASC'
    elif sort_by == 'merchant':
        query += ' ORDER BY e.merchant_name ASC'
    else:  # date_desc (default)
        query += ' ORDER BY e.date DESC, e.created_at DESC'
    
    cursor.execute(query, params)
    expenses = cursor.fetchall()
    if store_filter or brand_filter:                 # exact store / brand, placed the same way as the spending page
        index, _ = _load_store_index(current_user.id)
        expenses = [r for r in expenses if _filter_by_store(
            index, [{'merchant_name': r[1], 'address': r[12]}], store_filter, brand_filter)]
    
    # Get available years and months for filters (current user only)
    cursor.execute('SELECT DISTINCT strftime("%Y", date) FROM expenses WHERE user_id = ? ORDER BY date DESC', (current_user.id,))
    available_years = [row[0] for row in cursor.fetchall()]
    
    cursor.execute('''
        SELECT DISTINCT strftime("%m", date) as month, strftime("%Y", date) as year 
        FROM expenses WHERE user_id = ? 
        ORDER BY year DESC, month DESC
    ''', (current_user.id,))
    available_months = []
    for row in cursor.fetchall():
        month_num = int(row[0])
        month_name = datetime(2000, month_num, 1).strftime('%B')
        available_months.append((row[0], f"{month_name} {row[1]}"))

    # Fetch user's saved locations for the location filter dropdown
    cursor.execute('SELECT name FROM locations WHERE user_id = ? ORDER BY name ASC', (current_user.id,))
    known_locations = [row[0] for row in cursor.fetchall()]
    
    conn.close()
    
    return render_template('expenses.html', 
                         expenses=expenses,
                         categories=EXPENSE_CATEGORIES,
                         available_years=available_years,
                         available_months=available_months,
                         known_locations=known_locations,
                         current_category=category_filter,
                         current_year=year_filter,
                         current_month=month_filter,
                         current_start_date=start_date,
                         current_end_date=end_date,
                         current_location=location_filter,
                         current_sort=sort_by,
                         current_search=search_query,
                         current_store=store_filter,
                         current_brand=brand_filter)

@app.route('/export/<format>')
@login_required
def export_expenses(format):
    """Export expenses to Excel or CSV for tax purposes."""
    year = request.args.get('year')
    category = request.args.get('category')
    month = request.args.get('month')
    start_date = request.args.get('start_date')
    end_date = request.args.get('end_date')
    location = request.args.get('location')
    search_query = request.args.get('q')
    store_filter = (request.args.get('store') or '').strip()
    brand_filter = (request.args.get('brand') or '').strip()
    
    conn = sqlite3.connect('receipts.db')
    
    # Build query (always filter by current user)
    query = (
        'SELECT merchant_name, amount, date, category, subtotal, tax_amount, discount_amount, '
        'description, location, address, receipt_filename '
        'FROM expenses WHERE user_id = ?'
    )
    params = [current_user.id]
    conditions = []
    
    if year:
        conditions.append('strftime("%Y", date) = ?')
        params.append(str(year))
    
    if category:
        conditions.append('category = ?')
        params.append(category)
    
    if month:
        conditions.append('strftime("%m", date) = ?')
        params.append(f"{int(month):02d}")

    if start_date:
        conditions.append('date >= ?')
        params.append(start_date)

    if end_date:
        conditions.append('date <= ?')
        params.append(end_date)

    if location:
        conditions.append('(merchant_name LIKE ? OR location LIKE ? OR address LIKE ?)')
        params.extend([f'%{location}%', f'%{location}%', f'%{location}%'])

    if search_query:
        conditions.append('merchant_name LIKE ?')
        params.append(f'%{search_query}%')
    
    if conditions:
        query += ' AND ' + ' AND '.join(conditions)
    
    query += ' ORDER BY date ASC'
    
    # Load data into pandas DataFrame
    df = pd.read_sql_query(query, conn, params=params)
    conn.close()
    if (store_filter or brand_filter) and not df.empty:
        index, _ = _load_store_index(current_user.id)
        keep = [bool(_filter_by_store(index, [{'merchant_name': m, 'address': a}], store_filter, brand_filter))
                for m, a in zip(df['merchant_name'], df['address'])]
        df = df[keep]
    
    if df.empty:
        flash('No expenses found for the selected criteria.', 'warning')
        return redirect(url_for('view_expenses'))
    
    # Mark whether each row has a receipt/documentation file attached
    has_receipt_series = df['receipt_filename'].fillna('').astype(str).str.strip().ne('')
    df.insert(df.columns.get_loc('receipt_filename'), 'has_receipt', has_receipt_series.map({True: 'Yes', False: 'No'}))

    # Create summary
    total_amount = pd.to_numeric(df['amount'], errors='coerce').fillna(0).sum()
    total_subtotal = pd.to_numeric(df['subtotal'], errors='coerce').fillna(0).sum()
    total_tax = pd.to_numeric(df['tax_amount'], errors='coerce').fillna(0).sum()
    total_discount = pd.to_numeric(df['discount_amount'], errors='coerce').fillna(0).sum()
    missing_receipt_count = int((~has_receipt_series).sum())
    category_summary = df.groupby('category')['amount'].sum().to_dict()
    
    # Add summary rows, padded to however many columns the export has
    def pad(*cells):
        return list(cells) + [''] * (len(df.columns) - len(cells))

    summary_data = [
        pad(),
        pad('SUMMARY'),
        pad('Total Amount:', f'${total_amount:.2f}'),
        pad('Total Subtotal:', f'${total_subtotal:.2f}'),
        pad('Total Tax:', f'${total_tax:.2f}'),
        pad('Total Discount:', f'${total_discount:.2f}'),
        pad('Expenses Without Receipt:', str(missing_receipt_count)),
        pad(),
        pad('Category Breakdown:'),
    ]

    for cat_code, cat_name in EXPENSE_CATEGORIES:
        if cat_code in category_summary:
            summary_data.append(pad(cat_name, f'${category_summary[cat_code]:.2f}'))

    # Add summary to DataFrame
    summary_df = pd.DataFrame(summary_data, columns=df.columns)
    df_with_summary = pd.concat([df, summary_df], ignore_index=True)
    
    # Create output
    output = io.BytesIO()
    
    if format == 'excel':
        with pd.ExcelWriter(output, engine='openpyxl') as writer:
            df_with_summary.to_excel(writer, sheet_name='Expenses', index=False)
        
        output.seek(0)
        
        # Build filename with filters
        filename_parts = ['business_expenses']
        if year:
            filename_parts.append(str(year))
        if month:
            month_name = datetime(2000, int(month), 1).strftime('%m_%B')
            filename_parts.append(month_name)
        if category:
            filename_parts.append(category)
        
        filename = '_'.join(filename_parts) + '.xlsx'
        mimetype = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    
    elif format == 'csv':
        df_with_summary.to_csv(output, index=False)
        output.seek(0)
        
        # Build filename with filters
        filename_parts = ['business_expenses']
        if year:
            filename_parts.append(str(year))
        if month:
            month_name = datetime(2000, int(month), 1).strftime('%m_%B')
            filename_parts.append(month_name)
        if category:
            filename_parts.append(category)
        
        filename = '_'.join(filename_parts) + '.csv'
        mimetype = 'text/csv'
    
    else:
        flash('Invalid export format', 'error')
        return redirect(url_for('view_expenses'))
    
    return send_file(
        output,
        mimetype=mimetype,
        as_attachment=True,
        download_name=filename
    )

@app.route('/delete_expense/<int:expense_id>', methods=['POST'])
@login_required
def delete_expense(expense_id):
    """Delete an expense and its associated receipt file."""
    csrf_form = FlaskForm()
    if not csrf_form.validate_on_submit():
        flash('Invalid delete request. Please try again.', 'error')
        return redirect(url_for('view_expenses'))

    next_page = request.form.get('next') or request.args.get('next')
    issue_filter = request.form.get('issue') or request.args.get('issue')

    conn = sqlite3.connect('receipts.db')
    conn.execute('PRAGMA foreign_keys = ON')
    cursor = conn.cursor()
    
    # Get the receipt filename before deletion (ensure it belongs to current user)
    cursor.execute('SELECT receipt_filename FROM expenses WHERE id = ? AND user_id = ?', (expense_id, current_user.id))
    result = cursor.fetchone()
    
    if result:
        filename = result[0]
        
        # Delete from database (PRAGMA foreign_keys cascades to receipt_items)
        cursor.execute('DELETE FROM expenses WHERE id = ? AND user_id = ?', (expense_id, current_user.id))
        conn.commit()
        
        # Delete file if it exists
        if filename:
            filepath = os.path.join(app.config['UPLOAD_FOLDER'], filename)
            if os.path.exists(filepath):
                os.remove(filepath)
        
        flash('Expense deleted successfully!', 'success')
    else:
        flash('Expense not found!', 'error')
    
    conn.close()

    if next_page == 'issues':
        if issue_filter:
            return redirect(url_for('issue_dashboard', issue=issue_filter))
        return redirect(url_for('issue_dashboard'))
    if next_page == 'dashboard':
        return redirect(url_for('index'))
    return redirect(url_for('view_expenses'))

@app.route('/uploads/<filename>')
@login_required
def uploaded_file(filename):
    """Serve uploaded receipt images (requires login; blocks other users' saved receipts)."""
    conn = sqlite3.connect('receipts.db')
    try:
        owners = [r[0] for r in conn.execute(
            'SELECT DISTINCT user_id FROM expenses WHERE receipt_filename = ?', (filename,)
        ).fetchall()]
    finally:
        conn.close()
    if owners and current_user.id not in owners:
        return "Forbidden", 403
    try:
        return send_from_directory(app.config['UPLOAD_FOLDER'], filename)
    except Exception as e:
        print(f"Error serving file {filename}: {e}")
        return "File not found", 404

@app.route('/expense/<int:expense_id>/items')
@login_required
def view_expense_items(expense_id):
    """View individual items for a specific expense."""
    conn = sqlite3.connect('receipts.db')
    conn.row_factory = sqlite3.Row
    try:
        # Ownership is enforced in the query itself
        expense = conn.execute('''
            SELECT id, merchant_name, amount, date, category, description, receipt_filename,
                   subtotal, tax_amount, discount_amount, tax_rate
            FROM expenses
            WHERE id = ? AND user_id = ?
        ''', (expense_id, current_user.id)).fetchone()

        if not expense:
            flash('Expense not found!', 'error')
            return redirect(url_for('view_expenses'))

        items = [dict(row) for row in conn.execute('''
            SELECT id, sku, description, price, quantity, raw_line
            FROM receipt_items
            WHERE expense_id = ?
            ORDER BY id
        ''', (expense_id,))]
    finally:
        conn.close()

    for item in items:
        item['quantity'] = item['quantity'] if item['quantity'] is not None else 1
        item['line_total'] = (item['price'] or 0) * item['quantity']

    return render_template('expense_items.html',
                         expense=dict(expense),
                         items=items,
                         items_total=sum(item['line_total'] for item in items))

@app.route('/view_raw_text/<filename>')
def view_raw_text(filename):
    """View the raw OCR text extracted from a receipt image for debugging."""
    try:
        filepath = os.path.join(app.config['UPLOAD_FOLDER'], filename)
        if not os.path.exists(filepath):
            flash('Receipt file not found!', 'error')
            return redirect(url_for('index'))
        
        # Extract raw text using OCR
        raw_text = receipt_ocr.extract_text_from_image(filepath)
        
        # Also get the cleaned text
        cleaned_text = receipt_ocr.preprocess_text_for_genai(raw_text)
        
        return render_template('raw_text.html', 
                             filename=filename,
                             raw_text=raw_text,
                             cleaned_text=cleaned_text)
    
    except Exception as e:
        flash(f'Error extracting text: {str(e)}', 'error')
        return redirect(url_for('index'))

def parse_date_string(date_str):
    """Robustly parse date strings from DB or AI."""
    if not date_str:
        return datetime.now().date()
    if isinstance(date_str, datetime):
        return date_str.date()
    if hasattr(date_str, 'date'): # already a date object
        return date_str
        
    # Try various formats
    for fmt in ('%Y-%m-%d', '%m/%d/%Y', '%Y/%m/%d', '%d-%m-%Y', '%Y-%m-%d %H:%M:%S'):
        try:
            return datetime.strptime(str(date_str).split(' ')[0], fmt).date()
        except (ValueError, TypeError):
            continue
    return datetime.now().date()

@app.route('/edit_expense/<int:expense_id>')
@login_required
def edit_expense(expense_id):
    """Edit an existing expense."""
    try:
        conn = sqlite3.connect('receipts.db')
        cursor = conn.cursor()
        
        # Get expense details (ensure it belongs to current user)
        cursor.execute('''
             SELECT id, merchant_name, amount, date, category, description, receipt_filename,
                 subtotal, tax_amount, discount_amount, tax_rate, location, address, raw_json,
                 store_credit_used, prior_payments, payment_notes,
                 receipt_total, payment_method, store_number, transaction_number
            FROM expenses 
            WHERE id = ? AND user_id = ?
        ''', (expense_id, current_user.id))
        expense = cursor.fetchone()
        
        if not expense:
            flash('Expense not found!', 'error')
            return redirect(url_for('view_expenses'))
        
        # Get individual items
        cursor.execute('''
            SELECT id, sku, description, price, quantity, raw_line
            FROM receipt_items 
            WHERE expense_id = ?
            ORDER BY id
        ''', (expense_id,))
        items = cursor.fetchall()

        # Get user's saved locations
        cursor.execute('SELECT name, address, category FROM locations WHERE user_id = ? ORDER BY name ASC', (current_user.id,))
        locations = [{'name': r[0], 'address': r[1], 'category': r[2]} for r in cursor.fetchall()]
        conn.close()
        
        # Check if we have reprocessed data (disk cache preferred; fallback to session)
        reprocessed_data = _pop_reprocessed_ocr(expense_id)
        
        # Create form and populate with existing data
        form = ExpenseForm()
        
        if reprocessed_data:
            # Use reprocessed data
            form.merchant_name.data = reprocessed_data.get('merchant_name')
            form.location.data = reprocessed_data.get('location')
            form.address.data = reprocessed_data.get('address')
            form.amount.data = reprocessed_data.get('amount')
            form.date.data = parse_date_string(reprocessed_data.get('date'))
                
            form.category.data = reprocessed_data.get('category') or expense[4] or 'other'
            form.receipt_total.data = reprocessed_data.get('receipt_total')
            form.subtotal.data = reprocessed_data.get('subtotal')
            form.tax_amount.data = reprocessed_data.get('tax_amount')
            form.discount_amount.data = reprocessed_data.get('discount_amount')
            form.store_credit_used.data = reprocessed_data.get('store_credit_used')
            form.prior_payments.data = reprocessed_data.get('prior_payments')
            form.payment_method.data = (reprocessed_data.get('payment_method') or '').strip()
            form.payment_notes.data = reprocessed_data.get('payment_notes') or ''
            form.store_number.data = reprocessed_data.get('store_number') or ''
            form.transaction_number.data = reprocessed_data.get('transaction_number') or ''
            form.tax_rate.data = reprocessed_data.get('tax_rate')
            form.raw_json.data = reprocessed_data.get('raw_text')
            form.description.data = expense[5] # keep original description
            
            ocr_result = reprocessed_data
            ocr_result['method'] = 'reprocessed'
        else:
            # Use existing database data
            form.merchant_name.data = expense[1]
            form.location.data = expense[11]
            form.address.data = expense[12]
            form.amount.data = expense[2]
            form.date.data = parse_date_string(expense[3])
            form.category.data = expense[4]
            form.description.data = expense[5]
            form.receipt_total.data = expense[17] if expense[17] is not None else 0
            form.subtotal.data = expense[7]
            form.tax_amount.data = expense[8]
            form.discount_amount.data = expense[9]
            form.store_credit_used.data = expense[14] if expense[14] is not None else 0
            form.prior_payments.data = expense[15] if expense[15] is not None else 0
            form.payment_method.data = (expense[18] or '').strip()
            form.payment_notes.data = expense[16] or ''
            form.store_number.data = expense[19] or ''
            form.transaction_number.data = expense[20] or ''
            form.tax_rate.data = expense[10]
            form.raw_json.data = expense[13]
            
            # Try to match address to a known location for existing record
            location_match_data = None
            match = find_matching_location(expense[12])
            if match:
                location_match_data = {
                    'id': match[0],
                    'name': match[1],
                    'category': match[2]
                }
            
            # Create OCR result-like structure for template compatibility
            ocr_result = {
                'merchant_name': expense[1],
                'location': expense[11],
                'address': expense[12],
                'amount': expense[2],
                'date': expense[3],
                'receipt_total': expense[17] if expense[17] is not None else 0,
                'subtotal': expense[7],
                'tax_amount': expense[8],
                'discount_amount': expense[9],
                'store_credit_used': expense[14] if expense[14] is not None else 0,
                'prior_payments': expense[15] if expense[15] is not None else 0,
                'payment_method': expense[18] or '',
                'payment_notes': expense[16] or '',
                'store_number': expense[19] or '',
                'transaction_number': expense[20] or '',
                'tax_rate': expense[10],
                'raw_text': expense[13],
                'location_match': location_match_data,
                'items': [
                    {
                        'sku': item[1],
                        'description': item[2],
                        'price': item[3],
                        'quantity': item[4] if item[4] is not None else 1,
                        'raw_line': item[5]
                    }
                    for item in items
                ],
                'method': 'edit_existing',
            }
        
        return render_template('edit_expense.html', 
                             form=form,
                             ocr_result=ocr_result,
                             locations=locations,
                             filename=expense[6],
                             expense_id=expense_id,
                             editing=True)
    except Exception as e:
        print(f"CRITICAL ERROR in edit_expense: {str(e)}")
        traceback.print_exc()
        flash(f"Error loading expense: {str(e)}", 'error')
        return redirect(url_for('view_expenses'))

def _resolve_receipt_file_path(filename):
    """Safely resolve a stored receipt filename inside UPLOAD_FOLDER (with .pdf fallback)."""
    if not filename:
        return None, None
    safe_name = os.path.basename(filename)
    upload_dir = os.path.abspath(app.config['UPLOAD_FOLDER'])
    candidate = os.path.abspath(os.path.join(upload_dir, safe_name))
    if os.path.commonpath([upload_dir, candidate]) == upload_dir and os.path.isfile(candidate):
        return candidate, safe_name
    base_name = os.path.splitext(safe_name)[0]
    pdf_name = f"{base_name}.pdf"
    pdf_candidate = os.path.abspath(os.path.join(upload_dir, pdf_name))
    if os.path.commonpath([upload_dir, pdf_candidate]) == upload_dir and os.path.isfile(pdf_candidate):
        return pdf_candidate, pdf_name
    return None, None


def _parse_keep_existing_date(source, default=True):
    """Parse keep_existing_date from form or JSON payload; defaults to True (date-locked)."""
    if source is None:
        return default
    if hasattr(source, 'getlist'):
        vals = [str(v).strip().lower() for v in source.getlist('keep_existing_date')]
        if not vals:
            return default
        if any(v in ('1', 'true', 'on', 'yes') for v in vals):
            return True
        return False
    if isinstance(source, dict):
        if 'keep_existing_date' not in source or source['keep_existing_date'] is None:
            return default
        val = source['keep_existing_date']
        if isinstance(val, bool):
            return val
        return str(val).strip().lower() not in ('0', 'false', 'no', 'off', '')
    return default


def _reprocess_cache_path(expense_id):
    os.makedirs(OCR_CACHE_FOLDER, exist_ok=True)
    return os.path.join(OCR_CACHE_FOLDER, f'reprocess_{int(expense_id)}.json')


def _save_reprocessed_ocr(expense_id, data):
    path = _reprocess_cache_path(expense_id)
    with open(path, 'w', encoding='utf-8') as f:
        json.dump(data, f)


def _pop_reprocessed_ocr(expense_id):
    path = _reprocess_cache_path(expense_id)
    if os.path.exists(path):
        try:
            with open(path, 'r', encoding='utf-8') as f:
                data = json.load(f)
            os.remove(path)
            return data
        except Exception:
            pass
    return session.pop(f'reprocessed_ocr_{expense_id}', None)


@app.route('/reprocess_expense/<int:expense_id>', methods=['POST'])
@login_required
def reprocess_expense(expense_id):
    """Re-run Vision OCR for an existing expense (date-locked by default)."""
    conn = sqlite3.connect('receipts.db')
    cursor = conn.cursor()
    cursor.execute(
        'SELECT receipt_filename, date, category FROM expenses WHERE id = ? AND user_id = ?',
        (expense_id, current_user.id)
    )
    expense = cursor.fetchone()
    conn.close()

    if not expense:
        flash('Expense not found!', 'error')
        return redirect(url_for('view_expenses'))

    filename, existing_date, existing_category = expense[0], expense[1], expense[2]
    if not filename:
        flash('No receipt file is attached to this expense.', 'warning')
        return redirect(url_for('edit_expense', expense_id=expense_id))

    filepath, _ = _resolve_receipt_file_path(filename)
    if not filepath:
        flash('Receipt image file not found on server.', 'error')
        return redirect(url_for('edit_expense', expense_id=expense_id))

    keep_existing_date = _parse_keep_existing_date(request.form, default=True)

    try:
        ocr_result = receipt_ocr.process_receipt(filepath)
        
        if ocr_result.get('success'):
            # Clean and correct data
            ocr_result['merchant_name'] = clean_merchant_name(ocr_result.get('merchant_name', ''))
            ocr_result['location'] = correct_location_by_zip(ocr_result.get('address', ''), ocr_result.get('location', ''))

            # Calculate file hash for consistency
            ocr_result['file_hash'] = calculate_file_hash(filepath)
            
            # Try to match address to a known location
            location_match = find_matching_location(ocr_result.get('address'))
            if location_match:
                print(f"DEBUG: Found matching location for reprocess: {location_match[1]}")
                ocr_result['merchant_name'] = location_match[1]
                if location_match[2]:
                    ocr_result['category'] = location_match[2]
                ocr_result['location_match'] = {
                    'id': location_match[0],
                    'name': location_match[1],
                    'category': location_match[2]
                }
            elif existing_category:
                ocr_result['category'] = existing_category

            # CRITICAL: Lock existing date by default unless explicitly unchecked or empty
            if keep_existing_date and existing_date:
                ocr_result['date'] = str(existing_date)
            else:
                if ocr_result.get('date') and hasattr(ocr_result['date'], 'isoformat'):
                    ocr_result['date'] = ocr_result['date'].isoformat()
                elif not ocr_result.get('date') and existing_date:
                    ocr_result['date'] = str(existing_date)

            _save_reprocessed_ocr(expense_id, ocr_result)
            date_note = ' (existing date preserved)' if (keep_existing_date and existing_date) else ''
            flash(f'Receipt reprocessed successfully{date_note}! Review and click Update expense to save.', 'success')
        else:
            flash(f"Reprocessing failed: {ocr_result.get('error', 'Unknown error')}", 'error')
            
    except Exception as e:
        flash(f"Error during reprocessing: {str(e)}", 'error')
        
    return redirect(url_for('edit_expense', expense_id=expense_id))


@app.route('/settings', methods=['GET', 'POST'])
@login_required
def settings_page():
    """Configure OpenRouter API key and vision model."""
    form = FlaskForm()
    if request.method == 'POST':
        if not form.validate_on_submit():
            flash('Session expired — please try again.', 'error')
            return redirect(url_for('settings_page'))
        new_model = (request.form.get('openrouter_model') or '').strip() or DEFAULT_OPENROUTER_MODEL
        new_key = (request.form.get('openrouter_api_key') or '').strip()
        clear_key = request.form.get('clear_openrouter_key') == '1'

        _set_app_setting('openrouter_model', new_model)
        if clear_key:
            _set_app_setting('openrouter_api_key', '')
        elif new_key:
            _set_app_setting('openrouter_api_key', new_key)

        _configure_ocr_client()
        flash(f'OCR settings saved ({receipt_ocr.default_model}).', 'success')
        return redirect(url_for('settings_page'))

    cfg = _get_ocr_settings()
    return render_template(
        'settings.html',
        form=form,
        is_configured=bool(receipt_ocr.provider),
        active_model=receipt_ocr.default_model,
        openrouter_model=cfg['openrouter_model'],
        key_source=cfg['openrouter_key_source'],
        has_openrouter_key=bool(cfg['openrouter_api_key']),
        has_env_openrouter_key=bool((os.getenv('OPENROUTER_API_KEY') or '').strip()),
    )


@app.route('/reprocess')
@login_required
def batch_reprocess_page():
    """Batch re-process existing receipts with date-locking and live progress."""
    conn = sqlite3.connect('receipts.db')
    try:
        rows = conn.execute(
            'SELECT DISTINCT strftime("%Y", date) AS yr FROM expenses '
            'WHERE user_id = ? AND date IS NOT NULL ORDER BY yr DESC',
            (current_user.id,)
        ).fetchall()
        available_years = [r[0] for r in rows if r[0]]
    finally:
        conn.close()

    requested_year = (request.args.get('year') or '').strip()
    if requested_year and requested_year in available_years:
        default_year = requested_year
    else:
        default_year = str(date.today().year) if str(date.today().year) in available_years else (available_years[0] if available_years else '')

    return render_template(
        'reprocess.html',
        form=FlaskForm(),
        available_years=available_years,
        default_year=default_year,
        active_provider=receipt_ocr.provider,
        active_model=receipt_ocr.default_model,
    )


@app.route('/api/reprocess/candidates')
@login_required
def api_reprocess_candidates():
    """Return existing receipts eligible for batch re-processing."""
    year = (request.args.get('year') or '').strip()
    only_missing = request.args.get('only_missing') == '1'

    sql = (
        'SELECT id, merchant_name, date, amount, receipt_filename, subtotal, payment_notes '
        'FROM expenses WHERE user_id = ? AND receipt_filename IS NOT NULL AND TRIM(receipt_filename) != ""'
    )
    params = [current_user.id]
    if year:
        if not year.isdigit():
            return jsonify({'success': False, 'error': 'year must be a number'}), 400
        sql += ' AND strftime("%Y", date) = ?'
        params.append(year)
    if only_missing:
        sql += ' AND (reprocessed_at IS NULL AND (payment_notes IS NULL OR TRIM(payment_notes) = ""))'
    sql += ' ORDER BY date DESC, id DESC'

    conn = sqlite3.connect('receipts.db')
    try:
        rows = conn.execute(sql, params).fetchall()
    finally:
        conn.close()

    candidates = []
    missing_files_count = 0
    for exp_id, merchant_name, exp_date, amount, receipt_filename, subtotal, payment_notes in rows:
        filepath, _ = _resolve_receipt_file_path(receipt_filename)
        if not filepath:
            missing_files_count += 1
            continue
        candidates.append({
            'id': exp_id,
            'merchant_name': merchant_name,
            'date': exp_date,
            'amount': amount,
            'receipt_filename': receipt_filename,
        })

    return jsonify({
        'success': True,
        'count': len(candidates),
        'missing_files_count': missing_files_count,
        'candidates': candidates,
    })


@app.route('/api/reprocess/<int:expense_id>', methods=['POST'])
@login_required
def api_reprocess_expense(expense_id):
    """Re-process one stored receipt in-place (preserves expense ID and locks date by default)."""
    payload = request.get_json(silent=True) or {}
    keep_existing_date = _parse_keep_existing_date(payload, default=True)
    protect_amount = payload.get('protect_amount', True)
    if isinstance(protect_amount, str):
        protect_amount = protect_amount.strip().lower() not in ('0', 'false', 'no', 'off', '')
    else:
        protect_amount = bool(protect_amount)

    # 1. Read expense details and close DB before slow network OCR call (allows safe parallel re-processing)
    conn = sqlite3.connect('receipts.db', timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            'SELECT id, merchant_name, date, amount, receipt_filename, subtotal, tax_amount, '
            'receipt_total, discount_amount, store_credit_used, prior_payments, payment_method, '
            'payment_notes, store_number, transaction_number, tax_rate '
            'FROM expenses WHERE id = ? AND user_id = ?',
            (expense_id, current_user.id)
        ).fetchone()
    finally:
        conn.close()

    if not row:
        return jsonify({'success': False, 'error': 'Expense not found'}), 404
    row = dict(row)

    filepath, _ = _resolve_receipt_file_path(row['receipt_filename'])
    if not filepath:
        return jsonify({'success': False, 'error': 'Receipt file not found on disk'}), 404

    try:
        result = receipt_ocr.process_receipt(filepath)
        if not result.get('success'):
            return jsonify({'success': False, 'error': result.get('error', 'OCR failed')}), 500

        existing_date = (str(row['date']).strip() if row['date'] is not None else '')
        ocr_date = result.get('date')
        if hasattr(ocr_date, 'isoformat'):
            ocr_date = ocr_date.isoformat()
        ocr_date_str = str(ocr_date).strip() if ocr_date else ''

        # CRITICAL: Never overwrite an existing saved date when keep_existing_date is True
        if keep_existing_date and existing_date:
            final_date = existing_date
            date_locked = True
        else:
            final_date = ocr_date_str or existing_date
            date_locked = False

        items = result.get('items') or []
        calculated_subtotal = 0.0
        for it in items:
            try:
                calculated_subtotal += float(it.get('price') or 0) * int(it.get('quantity') or 1)
            except (ValueError, TypeError):
                pass

        subtotal_val = result.get('subtotal')
        if subtotal_val is None and items:
            subtotal_val = round(calculated_subtotal, 2)
        if subtotal_val is None:
            subtotal_val = 0.0
        tax_amount_val = result.get('tax_amount')
        if tax_amount_val is None:
            tax_amount_val = 0.0
        discount_val = result.get('discount_amount')
        if discount_val is None:
            discount_val = 0.0
        receipt_total_val = result.get('receipt_total')
        if receipt_total_val is None:
            receipt_total_val = round(float(subtotal_val) + float(tax_amount_val) - float(discount_val), 2)
        store_credit_val = result.get('store_credit_used')
        if store_credit_val is None:
            store_credit_val = 0.0
        prior_payments_val = result.get('prior_payments')
        if prior_payments_val is None:
            prior_payments_val = 0.0
        payment_method_val = (result.get('payment_method') or '').strip()
        payment_notes_val = (result.get('payment_notes') or '').strip()
        store_number_val = (result.get('store_number') or '').strip()
        transaction_number_val = (result.get('transaction_number') or '').strip()
        tax_rate_val = result.get('tax_rate')

        new_amount = result.get('amount')
        try:
            final_amount = round(float(new_amount), 2) if new_amount is not None else row['amount']
        except (ValueError, TypeError):
            final_amount = row['amount']

        # Amount-change safety guard: block suspicious wild swings (e.g. illegible receipt)
        old_amt = float(row['amount'] or 0)
        if protect_amount and old_amt > 0 and final_amount is not None:
            diff = final_amount - old_amt
            abs_diff = abs(diff)
            pct_diff = abs_diff / old_amt
            total_deductions = float(store_credit_val) + float(prior_payments_val)
            explained_by_deductions = (
                total_deductions > 0
                and (
                    abs(diff + total_deductions) <= 2.0
                    or abs(diff + float(store_credit_val)) <= 2.0
                    or abs(diff + float(prior_payments_val)) <= 2.0
                )
                and float(store_credit_val) <= old_amt * 0.75
                and bool(payment_notes_val)
            )
            if abs_diff > 25.0 and pct_diff > 0.30 and not explained_by_deductions:
                return jsonify({
                    'success': False,
                    'flagged': True,
                    'id': expense_id,
                    'merchant_name': row['merchant_name'],
                    'date': final_date,
                    'old_amount': old_amt,
                    'proposed_amount': final_amount,
                    'error': (
                        f'Blocked large total change (${old_amt:.2f} → ${final_amount:.2f}; '
                        f'receipt_total=${float(receipt_total_val):.2f}, credit=${float(store_credit_val):.2f}, '
                        f'prior=${float(prior_payments_val):.2f}) — review manually'
                    ),
                })

        # 2. Open short-lived write transaction with generous busy timeout
        conn = sqlite3.connect('receipts.db', timeout=30)
        try:
            conn.execute('PRAGMA busy_timeout=30000')
            # Save snapshot to expense_history before overwriting so nothing is ever lost
            conn.execute('''
                INSERT INTO expense_history (
                    expense_id, old_date, old_amount, old_subtotal, old_tax_amount,
                    old_receipt_total, old_discount_amount, old_store_credit_used, old_prior_payments,
                    old_payment_method, old_payment_notes, old_store_number, old_transaction_number, reason
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ''', (
                expense_id, row['date'], row['amount'], row['subtotal'], row['tax_amount'],
                row['receipt_total'], row['discount_amount'], row['store_credit_used'], row['prior_payments'],
                row['payment_method'], row['payment_notes'], row['store_number'], row['transaction_number'],
                'batch_reprocess',
            ))

            # In-place UPDATE preserves expense.id (eBay Dashboard source_id stays intact)
            conn.execute('''
                UPDATE expenses
                SET date = ?,
                    amount = ?,
                    subtotal = ?,
                    tax_amount = ?,
                    receipt_total = ?,
                    discount_amount = ?,
                    store_credit_used = ?,
                    prior_payments = ?,
                    payment_method = ?,
                    payment_notes = ?,
                    store_number = ?,
                    transaction_number = ?,
                    tax_rate = ?,
                    raw_json = ?,
                    reprocessed_at = CURRENT_TIMESTAMP
                WHERE id = ? AND user_id = ?
            ''', (
                final_date,
                final_amount,
                subtotal_val,
                tax_amount_val,
                receipt_total_val,
                discount_val,
                store_credit_val,
                prior_payments_val,
                payment_method_val,
                payment_notes_val,
                store_number_val,
                transaction_number_val,
                tax_rate_val,
                result.get('raw_text'),
                expense_id,
                current_user.id,
            ))

            if items:
                conn.execute('DELETE FROM receipt_items WHERE expense_id = ?', (expense_id,))
                for it in items:
                    if it.get('description') and it.get('price') is not None:
                        try:
                            conn.execute('''
                                INSERT INTO receipt_items (expense_id, sku, description, price, quantity, raw_line)
                                VALUES (?, ?, ?, ?, ?, ?)
                            ''', (
                                expense_id,
                                it.get('sku'),
                                str(it['description']),
                                float(it['price']),
                                int(it.get('quantity') or 1),
                                it.get('raw_line'),
                            ))
                        except (ValueError, TypeError):
                            continue

            conn.commit()
        finally:
            conn.close()

        return jsonify({
            'success': True,
            'id': expense_id,
            'merchant_name': row['merchant_name'],
            'date': final_date,
            'date_locked': date_locked,
            'old_amount': row['amount'],
            'amount': final_amount,
            'receipt_total': receipt_total_val,
            'subtotal': subtotal_val,
            'tax_amount': tax_amount_val,
            'discount_amount': discount_val,
            'store_credit_used': store_credit_val,
            'prior_payments': prior_payments_val,
            'payment_method': payment_method_val,
            'payment_notes': payment_notes_val,
            'store_number': store_number_val,
            'transaction_number': transaction_number_val,
            'item_count': len(items),
        })
    except Exception as e:
        app.logger.error(f"Error in api_reprocess_expense({expense_id}): {e}")
        return jsonify({'success': False, 'error': str(e)}), 500

@app.route('/update_expense/<int:expense_id>', methods=['POST'])
@login_required
def update_expense(expense_id):
    """Update an existing expense."""
    form = ExpenseForm()
    items = _extract_items_from_form(request.form)

    conn = sqlite3.connect('receipts.db')
    cursor = conn.cursor()
    cursor.execute(
        'SELECT id, receipt_filename, file_hash, raw_json FROM expenses WHERE id = ? AND user_id = ?',
        (expense_id, current_user.id)
    )
    existing = cursor.fetchone()
    if not existing:
        conn.close()
        flash('Expense not found!', 'error')
        return redirect(url_for('view_expenses'))

    existing_filename, existing_hash, existing_raw_json = existing[1], existing[2], existing[3]

    if form.validate_on_submit():
        new_filename, new_hash, upload_err = _save_optional_receipt_upload(request.files.get('receipt_file'))
        if upload_err:
            conn.close()
            flash(upload_err, 'error')
            return render_template(
                'edit_expense.html',
                form=form,
                ocr_result=_form_to_ocr_result(form, items, raw_text=existing_raw_json),
                locations=_load_user_locations(current_user.id),
                filename=existing_filename,
                expense_id=expense_id,
                editing=True,
            )

        final_filename = new_filename if new_filename else existing_filename
        final_hash = new_hash if new_filename else existing_hash

        subtotal_value = form.subtotal.data if form.subtotal.data is not None else 0
        tax_amount_value = form.tax_amount.data if form.tax_amount.data is not None else 0
        discount_amount = form.discount_amount.data if form.discount_amount.data is not None else 0
        receipt_total_value = form.receipt_total.data if form.receipt_total.data is not None else round(subtotal_value + tax_amount_value - discount_amount, 2)
        store_credit_used = form.store_credit_used.data if form.store_credit_used.data is not None else 0
        prior_payments = form.prior_payments.data if form.prior_payments.data is not None else 0
        payment_method = (form.payment_method.data or '').strip()
        payment_notes = (form.payment_notes.data or '').strip()
        store_number = (form.store_number.data or '').strip()
        transaction_number = (form.transaction_number.data or '').strip()
        tax_rate_value = form.tax_rate.data if form.tax_rate.data is not None else None

        cursor.execute('''
            UPDATE expenses 
            SET merchant_name = ?, location = ?, address = ?, amount = ?, date = ?, category = ?, description = ?,
                subtotal = ?, tax_amount = ?, receipt_total = ?, discount_amount = ?,
                store_credit_used = ?, prior_payments = ?, payment_method = ?, payment_notes = ?,
                store_number = ?, transaction_number = ?,
                tax_rate = ?, receipt_filename = ?, file_hash = ?
            WHERE id = ? AND user_id = ?
        ''', (
            form.merchant_name.data,
            form.location.data,
            form.address.data,
            form.amount.data,
            form.date.data,
            form.category.data,
            form.description.data,
            subtotal_value,
            tax_amount_value,
            receipt_total_value,
            discount_amount,
            store_credit_used,
            prior_payments,
            payment_method,
            payment_notes,
            store_number,
            transaction_number,
            tax_rate_value,
            final_filename,
            final_hash,
            expense_id,
            current_user.id
        ))
        
        # Ownership was verified above; now replace items for this expense
        cursor.execute('DELETE FROM receipt_items WHERE expense_id = ?', (expense_id,))
        _save_expense_items(cursor, expense_id, items)
        
        conn.commit()
        conn.close()

        # Remove replaced file from disk if a new one was uploaded
        if new_filename and existing_filename and existing_filename != new_filename:
            old_path = os.path.join(app.config['UPLOAD_FOLDER'], existing_filename)
            if os.path.exists(old_path):
                try:
                    os.remove(old_path)
                except OSError:
                    pass
        
        flash('Expense updated successfully!', 'success')
        return redirect(url_for('view_expenses'))
    
    conn.close()
    flash('Error updating expense. Please check the highlighted fields.', 'error')
    return render_template(
        'edit_expense.html',
        form=form,
        ocr_result=_form_to_ocr_result(form, items, raw_text=existing_raw_json),
        locations=_load_user_locations(current_user.id),
        filename=existing_filename,
        expense_id=expense_id,
        editing=True,
    )

@app.route('/update_expense_field/<int:expense_id>', methods=['POST'])
@login_required
def update_expense_field(expense_id):
    """Update a single field of an expense via AJAX."""
    try:
        data = request.get_json()
        field = data.get('field')
        value = data.get('value')
        
        if not field or value is None:
            return jsonify({'success': False, 'error': 'Missing field or value'})
        
        # Validate field name - allow editing of additional numeric fields
        allowed_fields = [
            'merchant_name', 'category', 'amount', 'receipt_total', 'tax_amount', 'discount_amount',
            'store_credit_used', 'prior_payments', 'payment_method', 'payment_notes',
            'store_number', 'transaction_number', 'subtotal', 'tax_rate'
        ]
        if field not in allowed_fields:
            return jsonify({'success': False, 'error': 'Invalid field name'})
        
        conn = sqlite3.connect('receipts.db')
        cursor = conn.cursor()
        
        # Check if expense belongs to current user
        cursor.execute('SELECT id FROM expenses WHERE id = ? AND user_id = ?', (expense_id, current_user.id))
        expense = cursor.fetchone()
        
        if not expense:
            return jsonify({'success': False, 'error': 'Expense not found'})
        
        # Update the field
        cursor.execute(f'''
            UPDATE expenses 
            SET {field} = ?
            WHERE id = ? AND user_id = ?
        ''', (value, expense_id, current_user.id))
        
        conn.commit()
        conn.close()
        
        return jsonify({'success': True})
        
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)})

@app.route('/bulk_upload')
@login_required
def bulk_upload_page():
    """Show the bulk upload page, surfacing any pending partial review."""
    form = BulkReceiptForm()
    pending_review_id = session.get('pending_bulk_review_id')
    pending_review = None
    if pending_review_id:
        payload = load_bulk_review_payload(pending_review_id)
        if payload and payload.get('user_id') == current_user.id and payload.get('entries'):
            pending_review = {
                'review_id': pending_review_id,
                'count': len(payload['entries']),
                'created_at': payload.get('created_at', '')
            }
    return render_template('bulk_upload.html', form=form, pending_review=pending_review)


@app.route('/bulk_upload/resume/<review_id>')
@login_required
def bulk_upload_resume(review_id):
    """Resume a partial bulk review that was interrupted."""
    payload = load_bulk_review_payload(review_id)
    if not payload or payload.get('user_id') != current_user.id:
        flash('That review session was not found or has expired.', 'error')
        return redirect(url_for('bulk_upload_page'))

    entries = payload.get('entries', [])
    summary_counts = {'ready': 0, 'duplicate': 0, 'needs_data': 0, 'error': 0}
    for entry in entries:
        status = entry.get('status', 'error')
        if status in summary_counts:
            summary_counts[status] += 1
    summary_counts['total'] = len(entries)
    summary_counts['auto_select'] = sum(1 for e in entries if e.get('status') == 'ready')

    decision_form = BulkReviewDecisionForm()
    decision_form.review_id.data = review_id

    conn = sqlite3.connect('receipts.db')
    cursor = conn.cursor()
    cursor.execute('SELECT id, name, address, category FROM locations WHERE user_id = ? ORDER BY name ASC', (current_user.id,))
    locations = [{'id': r[0], 'name': r[1], 'address': r[2], 'category': r[3]} for r in cursor.fetchall()]
    conn.close()

    flash(f'Resumed interrupted upload — {len(entries)} receipt(s) recovered.', 'info')
    return render_template(
        'bulk_upload_review.html',
        review_id=review_id,
        entries=entries,
        summary=summary_counts,
        decision_form=decision_form,
        locations=locations,
        categories=EXPENSE_CATEGORIES
    )

def _process_bulk_receipt_task(task):
    """Worker task executed in thread pool for parallel OCR and extraction."""
    entry = {
        'id': task['entry_id'],
        'original_filename': task['original_filename'],
        'issues': [],
        'status': 'ready',
        'can_save': True,
        'duplicate_flag': False,
        'uploaded_filename': task['stored_upload_name'],
        'uploaded_path': task['upload_path'],
        'processed_path': None
    }

    try:
        upload_path = task['upload_path']
        user_id = task['user_id']
        default_merchant = task['default_merchant']
        default_category = task['default_category']

        file_hash = calculate_file_hash(upload_path)
        ocr_result = receipt_ocr.process_receipt(upload_path)

        processed_filename = ocr_result.get('processed_filename') or ocr_result.get('converted_filename')
        processed_path = None
        receipt_filename = task['stored_upload_name']
        if processed_filename:
            processed_path = processed_filename if os.path.isabs(processed_filename) else os.path.join(app.config['UPLOAD_FOLDER'], processed_filename)
            receipt_filename = os.path.basename(processed_filename)
            entry['processed_filename'] = os.path.basename(processed_filename)
            entry['processed_path'] = processed_path

        amount_val = ocr_result.get('amount')
        try:
            amount = float(amount_val) if amount_val not in (None, '') else None
            amount = round(amount, 2) if amount is not None else None
        except (TypeError, ValueError):
            amount = None

        date_val = ocr_result.get('date')
        if isinstance(date_val, datetime):
            date_val = date_val.date().isoformat()
        elif hasattr(date_val, 'isoformat') and not isinstance(date_val, str):
            try:
                date_val = date_val.isoformat()
            except Exception:
                date_val = str(date_val)
        
        detected_merchant = clean_merchant_name((ocr_result.get('merchant_name') or '').strip())
        ocr_result['location'] = correct_location_by_zip(ocr_result.get('address', ''), ocr_result.get('location', ''))

        location_match = find_matching_location(ocr_result.get('address'), user_id=user_id)
        location_match_info = None
        category = None
        
        if location_match:
            location_match_info = {
                'id': location_match[0],
                'name': location_match[1],
                'category': location_match[2]
            }
            final_merchant = location_match[1]
            if location_match[2]:
                category = location_match[2]
        else:
            final_merchant = detected_merchant or default_merchant

        if not category:
            category = infer_category_from_merchant(final_merchant, default_category)

        duplicates = {'exact_file': [], 'exact_match': [], 'similar': []}
        duplicate_flag = False
        if amount is not None and date_val:
            duplicates = check_for_duplicates(final_merchant, amount, date_val, file_hash, user_id=user_id)
            duplicate_flag = bool(duplicates['exact_file'] or duplicates['exact_match'])

        entry.update({
            'merchant_name': final_merchant,
            'detected_merchant': detected_merchant,
            'location': ocr_result.get('location', ''),
            'address': ocr_result.get('address', ''),
            'location_match': location_match_info,
            'amount': amount,
            'date': date_val,
            'category': category,
            'page_count': ocr_result.get('page_count', 1),
            'is_multipage': ocr_result.get('is_multipage', False),
            'description': f"Auto-processed from bulk upload (Method: {ocr_result.get('method', 'unknown')})",
            'method': ocr_result.get('method', 'unknown'),
            'file_hash': file_hash,
            'receipt_filename': receipt_filename,
            'items': serialize_items(ocr_result.get('items')),
            'subtotal': ocr_result.get('subtotal') if ocr_result.get('subtotal') is not None else 0,
            'tax_amount': ocr_result.get('tax_amount') if ocr_result.get('tax_amount') is not None else 0,
            'receipt_total': ocr_result.get('receipt_total') if ocr_result.get('receipt_total') is not None else 0,
            'tax_rate': ocr_result.get('tax_rate'),
            'discount_amount': ocr_result.get('discount_amount') or 0,
            'store_credit_used': ocr_result.get('store_credit_used') or 0,
            'prior_payments': ocr_result.get('prior_payments') or 0,
            'payment_method': ocr_result.get('payment_method') or '',
            'payment_notes': ocr_result.get('payment_notes') or '',
            'store_number': ocr_result.get('store_number') or '',
            'transaction_number': ocr_result.get('transaction_number') or '',
            'raw_json': ocr_result.get('raw_text'),
            'duplicate_flag': duplicate_flag,
            'duplicate_examples': [{
                'id': dup[0],
                'merchant_name': dup[1],
                'amount': dup[2],
                'date': dup[3]
            } for dup in duplicates.get('exact_match', [])[:5]],
            'duplicate_file_match': bool(duplicates.get('exact_file'))
        })

        entry['can_save'] = bool(final_merchant and amount is not None and date_val)

        if not entry['can_save']:
            entry['status'] = 'needs_data'
            if not final_merchant:
                entry['issues'].append('Merchant missing')
            if amount is None:
                entry['issues'].append('Amount missing or unreadable')
            if not date_val:
                entry['issues'].append('Date missing')
        elif duplicate_flag:
            entry['status'] = 'duplicate'
            entry['issues'].append('Matches an existing receipt with the same amount and date.')
        else:
            entry['status'] = 'ready'

    except Exception as e:
        entry['status'] = 'error'
        entry['issues'].append(f'Processing failed: {str(e)}')
        entry['can_save'] = False
        cleanup_entry_files(entry)
        entry['uploaded_path'] = None
        entry['processed_path'] = None

    return entry

@app.route('/bulk_upload', methods=['POST'])
@login_required
def bulk_upload_receipts():
    """Handle bulk receipt upload with concurrent processing."""
    form = BulkReceiptForm()

    if not form.validate_on_submit():
        flash('Invalid file upload', 'error')
        return redirect(url_for('bulk_upload_page'))

    files = request.files.getlist('files')
    if not files or files[0].filename == '':
        flash('No files selected', 'error')
        return redirect(url_for('bulk_upload_page'))

    # Check total file size before processing
    total_size = 0
    for upload in files:
        total_size += len(upload.read())
    for upload in files:
        upload.seek(0)

    if total_size > app.config['MAX_CONTENT_LENGTH']:
        flash(f'Total file size ({total_size / 1024 / 1024:.1f}MB) exceeds limit (100MB). Please upload fewer files.', 'error')
        return redirect(url_for('bulk_upload_page'))

    default_merchant = request.form.get('default_merchant', '').strip()
    default_category = request.form.get('default_category', '').strip() or None

    # Step 1: Save all uploaded files to disk first
    upload_tasks = []
    review_id = str(uuid.uuid4())
    session['pending_bulk_review_id'] = review_id

    for file_obj in files:
        if not file_obj or file_obj.filename == '':
            continue
        try:
            safe_name = secure_filename(file_obj.filename)
            timestamp = datetime.now().strftime('%Y%m%d_%H%M%S_')
            stored_upload_name = timestamp + safe_name
            upload_path = os.path.join(app.config['UPLOAD_FOLDER'], stored_upload_name)
            file_obj.save(upload_path)

            upload_tasks.append({
                'entry_id': str(uuid.uuid4()),
                'original_filename': file_obj.filename,
                'stored_upload_name': stored_upload_name,
                'upload_path': upload_path,
                'user_id': current_user.id,
                'default_merchant': default_merchant,
                'default_category': default_category
            })
        except Exception as save_err:
            print(f"Error saving file {file_obj.filename}: {save_err}")

    if not upload_tasks:
        flash('No valid files could be saved.', 'error')
        return redirect(url_for('bulk_upload_page'))

    # Step 2: Execute OCR tasks in parallel with ThreadPoolExecutor (max 2 workers to stay well under TPM/RPM limits)
    review_entries = []
    summary_counts = {'ready': 0, 'duplicate': 0, 'needs_data': 0, 'error': 0}
    max_workers = min(2, len(upload_tasks))

    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        future_to_task = {executor.submit(_process_bulk_receipt_task, task): task for task in upload_tasks}
        
        for future in as_completed(future_to_task):
            try:
                entry = future.result()
                review_entries.append(entry)
                if entry['status'] in summary_counts:
                    summary_counts[entry['status']] += 1
                
                # Persist incremental progress
                save_bulk_review_payload(review_id, {
                    'id': review_id,
                    'user_id': current_user.id,
                    'created_at': datetime.utcnow().isoformat(),
                    'entries': review_entries
                })
            except Exception as fut_err:
                print(f"Thread execution error: {fut_err}")

    summary_counts['total'] = len(review_entries)
    summary_counts['auto_select'] = sum(1 for entry in review_entries if entry['status'] == 'ready')

    decision_form = BulkReviewDecisionForm()
    decision_form.review_id.data = review_id

    # Fetch locations for the quick store selector in bulk review
    conn = sqlite3.connect('receipts.db')
    cursor = conn.cursor()
    cursor.execute('SELECT id, name, address, category FROM locations WHERE user_id = ? ORDER BY name ASC', (current_user.id,))
    locations = [{'id': r[0], 'name': r[1], 'address': r[2], 'category': r[3]} for r in cursor.fetchall()]
    conn.close()

    flash('Receipts analyzed. Review duplicates before saving.', 'info')
    return render_template(
        'bulk_upload_review.html',
        review_id=review_id,
        entries=review_entries,
        summary=summary_counts,
        decision_form=decision_form,
        locations=locations,
        categories=EXPENSE_CATEGORIES
    )

    flash('Receipts analyzed. Review duplicates before saving.', 'info')
    return render_template(
        'bulk_upload_review.html',
        review_id=review_id,
        entries=review_entries,
        summary=summary_counts,
        decision_form=decision_form,
        locations=locations,
        categories=EXPENSE_CATEGORIES
    )

@app.route('/bulk_upload/confirm', methods=['POST'])
@login_required
def bulk_upload_confirm():
    """Persist the receipts the user approved from the review screen."""
    form = BulkReviewDecisionForm()
    if not form.validate_on_submit():
        flash('Unable to verify that review submission. Please try again.', 'error')
        return redirect(url_for('bulk_upload_page'))

    review_id = form.review_id.data
    payload = load_bulk_review_payload(review_id)
    if not payload or payload.get('user_id') != current_user.id:
        flash('That review session expired. Please upload the receipts again.', 'error')
        return redirect(url_for('bulk_upload_page'))

    selected_ids = set(request.form.getlist('selected_entries'))
    removed_ids = set(request.form.getlist('removed_entries'))
    cancel_batch = request.form.get('cancel_batch') == '1'

    results = []
    processed_count = 0
    error_count = 0
    skipped_count = 0

    for entry in payload.get('entries', []):
        entry_id = entry.get('id')
        should_save = entry_id in selected_ids and not cancel_batch
        
        # Check if basic info is presence in entry or form override
        form_merchant = request.form.get(f'merchant_{entry_id}')
        form_amount = request.form.get(f'amount_{entry_id}')
        form_date = request.form.get(f'date_{entry_id}')
        
        has_basic_data = (entry.get('merchant_name') and entry.get('amount') is not None and entry.get('date')) or \
                         (form_merchant and form_amount and form_date)

        if should_save and has_basic_data:
            try:
                # Use form overrides if present
                merchant_name = form_merchant or entry.get('merchant_name')
                location = request.form.get(f'location_{entry_id}') or entry.get('location')
                address = request.form.get(f'address_{entry_id}') or entry.get('address')
                category = request.form.get(f'category_{entry_id}') or entry.get('category') or 'other'
                
                try:
                    amount = float(form_amount) if form_amount else entry.get('amount')
                except (TypeError, ValueError):
                    amount = entry.get('amount')
                
                date = form_date or entry.get('date')

                conn = sqlite3.connect('receipts.db')
                try:
                    cursor = conn.cursor()

                    cursor.execute('''
                        INSERT INTO expenses (
                            user_id, merchant_name, location, address, amount, date, category,
                            description, receipt_filename, file_hash,
                            subtotal, tax_amount, receipt_total, discount_amount,
                            store_credit_used, prior_payments, payment_method, payment_notes,
                            store_number, transaction_number, tax_rate, raw_json
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ''', (
                        current_user.id,
                        merchant_name,
                        location,
                        address,
                        amount,
                        date,
                        category,
                        entry.get('description'),
                        entry.get('receipt_filename'),
                        entry.get('file_hash'),
                        entry.get('subtotal') if entry.get('subtotal') is not None else 0,
                        entry.get('tax_amount') if entry.get('tax_amount') is not None else 0,
                        entry.get('receipt_total') if entry.get('receipt_total') is not None else 0,
                        entry.get('discount_amount') or 0,
                        entry.get('store_credit_used') or 0,
                        entry.get('prior_payments') or 0,
                        entry.get('payment_method') or '',
                        entry.get('payment_notes') or '',
                        entry.get('store_number') or '',
                        entry.get('transaction_number') or '',
                        entry.get('tax_rate'),
                        entry.get('raw_json')
                    ))

                    expense_id = cursor.lastrowid
                    for item in entry.get('items', []):
                        if item.get('description') and item.get('price') is not None:
                            cursor.execute('''
                                INSERT INTO receipt_items (expense_id, sku, description, price, quantity, raw_line)
                                VALUES (?, ?, ?, ?, ?, ?)
                            ''', (
                                expense_id,
                                item.get('sku'),
                                item.get('description'),
                                item.get('price'),
                                item.get('quantity', 1),
                                item.get('raw_line')
                            ))

                    conn.commit()
                finally:
                    conn.close()

                results.append({
                    'filename': entry.get('original_filename'),
                    'status': 'success',
                    'merchant': merchant_name or 'Unknown',
                    'amount': amount,
                    'date': date,
                    'category': category,
                    'method': entry.get('method'),
                    'note': 'Saved (duplicate previously flagged)' if entry.get('duplicate_flag') else 'Saved'
                })
                processed_count += 1
            except Exception as exc:
                results.append({
                    'filename': entry.get('original_filename'),
                    'status': 'error',
                    'merchant': (form_merchant or entry.get('merchant_name')) or 'Unknown',
                    'amount': form_amount or entry.get('amount'),
                    'date': form_date or entry.get('date'),
                    'error': str(exc)
                })
                error_count += 1
                cleanup_entry_files(entry)
        else:
            reason = 'Batch cancelled' if cancel_batch else 'Removed by user' if entry_id in removed_ids else 'Not selected'
            results.append({
                'filename': entry.get('original_filename'),
                'status': 'skipped',
                'merchant': entry.get('merchant_name') or entry.get('detected_merchant') or 'Unknown',
                'amount': entry.get('amount'),
                'date': entry.get('date'),
                'error': reason
            })
            skipped_count += 1
            cleanup_entry_files(entry)

    # Delete the review cache file once processed and clear the session pointer
    review_path = get_bulk_review_path(review_id)
    if os.path.exists(review_path):
        try:
            os.remove(review_path)
        except OSError:
            pass
    session.pop('pending_bulk_review_id', None)

    flash(
        f"Saved {processed_count} receipt(s). {skipped_count} skipped and {error_count} errored.",
        'success' if error_count == 0 else 'warning'
    )

    return render_template(
        'bulk_upload_results.html',
        results=results,
        processed_count=processed_count,
        skipped_count=skipped_count,
        error_count=error_count
    )


@app.route('/check_duplicates', methods=['POST'])
@login_required
def check_duplicates_ajax():
    """AJAX endpoint to check for duplicates while user is filling form."""
    try:
        data = request.get_json()
        merchant_name = data.get('merchant_name', '').strip()
        amount = data.get('amount')
        date = data.get('date')
        
        if not merchant_name or not amount or not date:
            return jsonify({'duplicates': None})
        
        duplicates = check_for_duplicates(merchant_name, float(amount), date)
        
        # Format the response for frontend
        response = {
            'has_duplicates': bool(duplicates['exact_file'] or duplicates['exact_match'] or duplicates['similar']),
            'duplicates': {
                'exact_file': len(duplicates['exact_file']),
                'exact_match': len(duplicates['exact_match']),
                'similar': len(duplicates['similar'])
            }
        }
        
        return jsonify(response)
        
    except Exception as e:
        return jsonify({'error': str(e)}), 400


@app.route('/issues')
@login_required
def issue_dashboard():
    """Central hub for locating and fixing problematic expenses."""
    issue_filter = request.args.get('issue', 'all')

    conn = sqlite3.connect('receipts.db')
    cursor = conn.cursor()

    # Duplicate groups (amount + date collisions)
    cursor.execute('''
        SELECT amount, date, COUNT(*)
        FROM expenses
        WHERE user_id = ?
        GROUP BY amount, date
        HAVING COUNT(*) > 1
        ORDER BY date DESC
    ''', (current_user.id,))
    duplicate_groups = []
    for amount, date_value, count in cursor.fetchall():
        cursor.execute('''
            SELECT id, merchant_name, amount, date, category
            FROM expenses
            WHERE user_id = ? AND amount = ? AND date = ?
            ORDER BY id DESC
        ''', (current_user.id, amount, date_value))
        entries = cursor.fetchall()
        duplicate_groups.append({
            'amount': amount,
            'date': date_value,
            'count': count,
            'expenses': [{
                'id': row[0],
                'merchant_name': row[1],
                'amount': row[2],
                'date': row[3],
                'category': row[4]
            } for row in entries]
        })

    # Invalid amounts (null or <= 0)
    cursor.execute('''
        SELECT id, merchant_name, amount, date, category
        FROM expenses
        WHERE user_id = ? AND (amount IS NULL OR amount <= 0)
        ORDER BY date DESC
    ''', (current_user.id,))
    invalid_amounts = [{
        'id': row[0],
        'merchant_name': row[1],
        'amount': row[2],
        'date': row[3],
        'category': row[4]
    } for row in cursor.fetchall()]

    # Missing category assignments
    cursor.execute('''
        SELECT id, merchant_name, amount, date
        FROM expenses
        WHERE user_id = ? AND (category IS NULL OR category = '')
        ORDER BY date DESC
    ''', (current_user.id,))
    missing_categories = [{
        'id': row[0],
        'merchant_name': row[1],
        'amount': row[2],
        'date': row[3]
    } for row in cursor.fetchall()]

    conn.close()

    issue_counts = {
        'duplicates': len(duplicate_groups),
        'invalid_amounts': len(invalid_amounts),
        'missing_categories': len(missing_categories)
    }
    issue_counts['total'] = sum(issue_counts.values())

    return render_template(
        'issues.html',
        active_issue=issue_filter,
        duplicates=duplicate_groups,
        invalid_amounts=invalid_amounts,
        missing_categories=missing_categories,
        issue_counts=issue_counts,
        csrf_form=FlaskForm()
    )

@app.route('/get_expense_items/<int:expense_id>')
@login_required
def get_expense_items(expense_id):
    conn = None
    try:
        conn = sqlite3.connect('receipts.db')
        cursor = conn.cursor()
        
        # Get expense details with tax information
        cursor.execute('''
            SELECT id, amount, tax_amount, discount_amount, tax_rate, subtotal,
                   receipt_filename, merchant_name, date, user_id
            FROM expenses
            WHERE id = ? AND user_id = ?
        ''', (expense_id, current_user.id))
        
        expense = cursor.fetchone()
        if not expense:
            return jsonify({'success': False, 'error': 'Expense not found'})
        
        # Get items
        cursor.execute('''
            SELECT id, sku, description, price, quantity
            FROM receipt_items
            WHERE expense_id = ?
            ORDER BY id
        ''', (expense_id,))
        
        items = [{
            'id': row[0],
            'sku': row[1],
            'description': row[2],
            'price': row[3],
            'quantity': row[4] if row[4] is not None else 1
        } for row in cursor.fetchall()]
        
        # Calculate items total directly from the items list (price * quantity)
        items_total = sum((item['price'] or 0) * item['quantity'] for item in items)
        item_count = len(items)
        
        print(f"Getting items for expense {expense_id}: {item_count} items, total=${items_total:.2f}")
        for item in items:
            print(f"  Item {item['id']}: {item['description']} - ${item['price']:.2f} x {item['quantity']} = ${item['price'] * item['quantity']:.2f}")
        
        # Calculate tax amount if not set
        tax_amount = expense[2]  # tax_amount from expense
        if tax_amount is None:
            # Calculate tax as the difference between total and items total
            tax_amount = expense[1] - items_total  # amount - items_total
        
        # Derive discount if not provided or mismatch
        if expense[3] is None or expense[3] == 0:
            discount_amount = round(expense[1] - items_total, 2)
            if discount_amount < 0:
                discount_amount = abs(discount_amount)
        else:
            discount_amount = expense[3]
        
        # Calculate tax rate if not set
        tax_rate = expense[4]
        if tax_rate is None:
            # Calculate tax rate as the difference between tax_amount and amount
            tax_rate = tax_amount / expense[1] if expense[1] != 0 else 0
        
        # Calculate subtotal
        calculated_subtotal = items_total + tax_amount - discount_amount
        
        # Convert expense tuple to dictionary with proper field names
        expense_dict = {
            'id': expense[0],
            'amount': expense[1],
            'tax_amount': tax_amount,
            'discount_amount': discount_amount,
            'tax_rate': tax_rate,
            'subtotal': calculated_subtotal,
            'receipt_file': expense[6],
            'merchant': expense[7],
            'date': expense[8],
            'item_count': item_count,
            'items_total': items_total
        }
        
        return jsonify({
            'success': True,
            'expense': expense_dict,
            'items': items
        })
        
    except Exception as e:
        app.logger.error(f"Error getting expense items: {str(e)}")
        return jsonify({'success': False, 'error': str(e)})
    finally:
        if conn:
            conn.close()

@app.route('/delete_uploaded_file', methods=['POST'])
@login_required
def delete_uploaded_file():
    """Delete an uploaded file that user wants to cancel."""
    try:
        data = request.get_json()
        filename = data.get('filename')
        
        if not filename:
            return jsonify({'success': False, 'error': 'No filename provided'}), 400
        
        # Security check - ensure filename is in uploads folder and secure
        secure_fname = secure_filename(filename)
        if secure_fname != filename:
            return jsonify({'success': False, 'error': 'Invalid filename'}), 400
        
        filepath = os.path.join(app.config['UPLOAD_FOLDER'], filename)
        discard_staged_ocr(filename)
        scan_store.discard_by_filename(current_user.id, filename)
        
        # Check if file exists and delete it
        if os.path.exists(filepath):
            os.remove(filepath)
            return jsonify({'success': True, 'message': 'File deleted successfully'})
        else:
            return jsonify({'success': True, 'message': 'File already deleted or not found'})
            
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500

@app.route('/reanalyze_receipt/<int:expense_id>', methods=['POST'])
@login_required
def reanalyze_receipt(expense_id):
    print(f"\n=== Starting re-analyze for expense {expense_id} ===")
    try:
        # Fetch expense details
        print(f"Fetching expense details for ID {expense_id}")
        conn = sqlite3.connect('receipts.db')
        conn.row_factory = sqlite3.Row  # This enables dictionary-like access
        cursor = conn.cursor()
        expense = conn.execute("""
            SELECT * FROM expenses 
            WHERE id = ? AND user_id = ?
        """, (expense_id, current_user.id)).fetchone()
        
        if not expense:
            return jsonify({'success': False, 'error': 'Expense not found'}), 404
            
        if not expense['receipt_filename']:
            return jsonify({'success': False, 'error': 'No receipt found for this expense'}), 400
            
        # Get receipt path
        receipt_path = os.path.join(app.config['UPLOAD_FOLDER'], expense['receipt_filename'])
        print(f"Looking for receipt at: {receipt_path}")
        
        if not os.path.exists(receipt_path):
            # If the file doesn't exist, it might be an old PDF that was converted to an image
            # Try looking for a PDF version of this filename
            base_name = os.path.splitext(expense['receipt_filename'])[0]
            pdf_path = os.path.join(app.config['UPLOAD_FOLDER'], f"{base_name}.pdf")
            
            if os.path.exists(pdf_path):
                receipt_path = pdf_path
                print(f"Found PDF version at: {receipt_path}")
            else:
                return jsonify({'success': False, 'error': 'Receipt file not found'}), 404
        
        # Process receipt using configured Vision OCR client (OpenRouter / OpenAI fallback)
        print("Processing receipt with Vision OCR")
        result = receipt_ocr.process_receipt(receipt_path)
        
        if not result.get('success'):
            error_msg = result.get('error', 'Failed to process receipt')
            print(f"Error in re-analyze: {error_msg}")
            return jsonify({'success': False, 'error': error_msg}), 500
            
        # Get tax, discount, receipt_total, store credit, prior payments, payment method/notes, store/trans #
        tax_amount = result.get('tax_amount', 0.0) or 0.0
        tax_rate = result.get('tax_rate')
        discount_amount = result.get('discount_amount', 0.0) or 0.0
        store_credit_used = result.get('store_credit_used', 0.0) or 0.0
        prior_payments = result.get('prior_payments', 0.0) or 0.0
        payment_method = (result.get('payment_method') or '').strip()
        payment_notes = (result.get('payment_notes') or '').strip()
        store_number = (result.get('store_number') or '').strip()
        transaction_number = (result.get('transaction_number') or '').strip()
        
        # For thrift stores, explicitly set tax to 0 if not found
        merchant_name = (result.get('merchant_name') or '').lower()
        if any(store in merchant_name for store in ['thrift', 'st vincent', 'vincent', 'goodwill', 'salvation army']):
            if tax_amount == 0.0 and tax_rate is None:
                print("Thrift store detected - setting tax to 0")
                tax_amount = 0.0
                tax_rate = 0.0
        
        print(f"Tax amount: {tax_amount}, Tax rate: {tax_rate}")
            
        # Delete existing items first
        conn.execute("DELETE FROM receipt_items WHERE expense_id = ?", (expense_id,))
        
        # Insert new items
        items = result.get('items', [])
        print(f"Found {len(items)} items in receipt")
        
        calculated_subtotal = 0.0
        for item in items:
            price = float(item.get('price', 0.0))
            quantity = int(item.get('quantity', 1))
            item_total = price * quantity
            calculated_subtotal += item_total
            
            conn.execute("""
                INSERT INTO receipt_items (expense_id, description, price, quantity, sku, raw_line)
                VALUES (?, ?, ?, ?, ?, ?)
            """, (
                expense_id,
                item.get('description', ''),
                price,
                quantity,
                item.get('sku', ''),
                json.dumps(item)  # Store the full item data
            ))
        
        print(f"Calculated subtotal from items: {calculated_subtotal}")
        final_subtotal = result.get('subtotal') if result.get('subtotal') is not None else calculated_subtotal
        receipt_total = result.get('receipt_total')
        if receipt_total is None:
            receipt_total = round(float(final_subtotal) + float(tax_amount) - float(discount_amount), 2)

        # Update expense with all extracted financial & reconciliation fields
        conn.execute("""
            UPDATE expenses 
            SET subtotal = ?, tax_amount = ?, receipt_total = ?, discount_amount = ?,
                store_credit_used = ?, prior_payments = ?, payment_method = ?, payment_notes = ?,
                store_number = ?, transaction_number = ?, tax_rate = ?
            WHERE id = ?
        """, (
            final_subtotal,
            tax_amount,
            receipt_total,
            discount_amount,
            store_credit_used,
            prior_payments,
            payment_method,
            payment_notes,
            store_number,
            transaction_number,
            tax_rate,
            expense_id
        ))
        
        conn.commit()
        conn.close()
        
        return jsonify({
            'success': True,
            'message': f'Successfully re-analyzed receipt with {len(items)} items'
        })
        
    except Exception as e:
        print(f"Error in re-analyze: {str(e)}")
        print(traceback.format_exc())
        return jsonify({'success': False, 'error': str(e)}), 500

@app.route('/update_item/<int:item_id>', methods=['POST'])
@login_required
def update_item(item_id):
    """Update an item's description or price."""
    try:
        data = request.get_json()
        field = data.get('field')
        value = data.get('value')
        
        if field not in ['description', 'price', 'quantity']:
            return jsonify({'success': False, 'error': 'Invalid field'}), 400
            
        conn = sqlite3.connect('receipts.db')
        cursor = conn.cursor()
        
        # Get expense_id for this item to verify ownership
        cursor.execute('''
            SELECT e.id, e.user_id 
            FROM receipt_items ri
            JOIN expenses e ON ri.expense_id = e.id
            WHERE ri.id = ?
        ''', (item_id,))
        result = cursor.fetchone()
        
        if not result:
            return jsonify({'success': False, 'error': 'Item not found'}), 404
            
        expense_id, user_id = result
        
        if user_id != current_user.id:
            return jsonify({'success': False, 'error': 'Unauthorized'}), 403
            
        # Update the item
        cursor.execute(f'''
            UPDATE receipt_items 
            SET {field} = ?
            WHERE id = ?
        ''', (value, item_id))
        
        conn.commit()
        conn.close()
        
        return jsonify({
            'success': True,
            'expense_id': expense_id
        })
        
    except Exception as e:
        print(f"Error updating item: {str(e)}")
        return jsonify({'success': False, 'error': str(e)}), 500

@app.route('/delete_item/<int:item_id>', methods=['POST'])
@login_required
def delete_item(item_id):
    """Delete an item."""
    try:
        conn = sqlite3.connect('receipts.db')
        cursor = conn.cursor()
        
        # Get expense_id for this item to verify ownership
        cursor.execute('''
            SELECT e.id, e.user_id 
            FROM receipt_items ri
            JOIN expenses e ON ri.expense_id = e.id
            WHERE ri.id = ?
        ''', (item_id,))
        result = cursor.fetchone()
        
        if not result:
            return jsonify({'success': False, 'error': 'Item not found'}), 404
            
        expense_id, user_id = result
        
        if user_id != current_user.id:
            return jsonify({'success': False, 'error': 'Unauthorized'}), 403
            
        # Delete the item
        cursor.execute('DELETE FROM receipt_items WHERE id = ?', (item_id,))
        
        conn.commit()
        conn.close()
        
        return jsonify({
            'success': True,
            'expense_id': expense_id
        })
        
    except Exception as e:
        print(f"Error deleting item: {str(e)}")
        return jsonify({'success': False, 'error': str(e)}), 500

@app.route('/save_item_changes/<int:expense_id>', methods=['POST'])
@login_required
def save_item_changes(expense_id):
    try:
        data = request.get_json()
        changes = data.get('changes', [])
        
        if not changes:
            return jsonify({'success': False, 'error': 'No changes provided'})
        
        # Get database connection
        conn = sqlite3.connect('receipts.db')
        cursor = conn.cursor()
        
        try:
            # Verify expense ownership
            cursor.execute('''
                SELECT user_id FROM expenses 
                WHERE id = ? AND user_id = ?
            ''', (expense_id, current_user.id))
            
            if not cursor.fetchone():
                return jsonify({'success': False, 'error': 'Unauthorized'})
            
            # Process each change
            for change in changes:
                item_id = change.get('item_id')
                print(f"Processing change for item {item_id}: {change}")
                
                # Verify item ownership through expense
                cursor.execute('''
                    SELECT ri.id FROM receipt_items ri
                    JOIN expenses e ON ri.expense_id = e.id
                    WHERE ri.id = ? AND e.id = ? AND e.user_id = ?
                ''', (item_id, expense_id, current_user.id))
                
                if not cursor.fetchone():
                    print(f"Skipping unauthorized item {item_id}")
                    continue  # Skip unauthorized items
                
                if change.get('deleted'):
                    # Delete item
                    print(f"Deleting item {item_id}")
                    cursor.execute('DELETE FROM receipt_items WHERE id = ?', (item_id,))
                else:
                    # Update item
                    updates = []
                    params = []
                    
                    if 'description' in change:
                        updates.append('description = ?')
                        params.append(change['description'])
                    
                    if 'price' in change:
                        updates.append('price = ?')
                        params.append(change['price'])
                    
                    if 'quantity' in change:
                        updates.append('quantity = ?')
                        params.append(change['quantity'])
                    
                    if updates:
                        params.append(item_id)
                        query = f'''
                            UPDATE receipt_items 
                            SET {', '.join(updates)}
                            WHERE id = ?
                        '''
                        print(f"Updating item {item_id} with query: {query}, params: {params}")
                        cursor.execute(query, params)
            
            # Recalculate subtotal based on item quantities
            cursor.execute('''
                UPDATE expenses
                SET subtotal = (
                    SELECT COALESCE(SUM(price * COALESCE(quantity, 1)), 0)
                    FROM receipt_items
                    WHERE expense_id = ?
                )
                WHERE id = ?
            ''', (expense_id, expense_id))
            
            # Log the update for debugging
            cursor.execute('''
                SELECT subtotal, 
                       (SELECT COUNT(*) FROM receipt_items WHERE expense_id = ?) as item_count,
                       (SELECT SUM(price * COALESCE(quantity, 1)) FROM receipt_items WHERE expense_id = ?) as calculated_total
                FROM expenses WHERE id = ?
            ''', (expense_id, expense_id, expense_id))
            debug_info = cursor.fetchone()
            print(f"Updated expense {expense_id}: subtotal={debug_info[0]}, items={debug_info[1]}, calculated={debug_info[2]}")
            
            conn.commit()
            return jsonify({'success': True})
            
        except Exception as e:
            conn.rollback()
            raise e
        finally:
            conn.close()
            
    except Exception as e:
        app.logger.error(f"Error saving item changes: {str(e)}")
        return jsonify({'success': False, 'error': str(e)})


# ---------------------------------------------------------------------------
# Read-only API for other local apps (the COGS audit app pulls receipts from here
# to match them against bank/card statements).
#   Auth: header  X-API-Key: <AUDIT_API_KEY>   (API is off while AUDIT_API_KEY is unset)
#   Whose receipts: AUDIT_API_USER (a username); may be left unset when there is one user.
# ---------------------------------------------------------------------------

def _api_user_id():
    """The user the API key acts for, or an error response tuple."""
    expected = os.getenv('AUDIT_API_KEY', '')
    given = request.headers.get('X-API-Key', '')
    if not expected:
        return None, (jsonify({'error': 'API disabled: AUDIT_API_KEY is not set'}), 503)
    if not hmac.compare_digest(given.encode(), expected.encode()):
        return None, (jsonify({'error': 'Unauthorized'}), 401)
    conn = sqlite3.connect('receipts.db')
    try:
        username = os.getenv('AUDIT_API_USER', '').strip()
        if username:
            rows = conn.execute('SELECT id FROM users WHERE username = ?', (username,)).fetchall()
        else:
            rows = conn.execute('SELECT id FROM users').fetchall()
    finally:
        conn.close()
    if len(rows) != 1:
        msg = (f'AUDIT_API_USER {username!r} not found' if username
               else 'More than one user: set AUDIT_API_USER to the username to share')
        return None, (jsonify({'error': msg}), 503)
    return rows[0][0], None


def _api_expense_dict(row):
    d = dict(row)
    d['has_receipt'] = bool(d.pop('receipt_filename'))
    d['subtotal'] = d.get('subtotal') if d.get('subtotal') is not None else 0.0
    d['tax_amount'] = d.get('tax_amount') if d.get('tax_amount') is not None else 0.0
    d['discount_amount'] = d.get('discount_amount') if d.get('discount_amount') is not None else 0.0
    d['receipt_total'] = d.get('receipt_total') if d.get('receipt_total') is not None else 0.0
    d['store_credit_used'] = d.get('store_credit_used') if d.get('store_credit_used') is not None else 0.0
    d['prior_payments'] = d.get('prior_payments') if d.get('prior_payments') is not None else 0.0
    d['payment_method'] = d.get('payment_method') or ''
    d['payment_notes'] = d.get('payment_notes') or ''
    d['store_number'] = d.get('store_number') or ''
    d['transaction_number'] = d.get('transaction_number') or ''
    d['url'] = url_for('edit_expense', expense_id=d['id'], _external=True)
    return d


_API_EXPENSE_SQL = (
    'SELECT e.id, e.date, e.merchant_name, e.amount, e.receipt_total, e.subtotal, e.tax_amount, e.discount_amount, '
    'e.store_credit_used, e.prior_payments, e.payment_method, e.payment_notes, '
    'e.store_number, e.transaction_number, '
    'e.category, e.description, e.location, e.address, e.receipt_filename, e.file_hash, e.created_at, '
    '(SELECT COUNT(*) FROM receipt_items i WHERE i.expense_id = e.id) AS item_count '
    'FROM expenses e WHERE e.user_id = ?'
)


@app.route('/api/v1/expenses')
def api_list_expenses():
    """List expenses. Filters: year, start_date, end_date (YYYY-MM-DD, inclusive),
    category (comma-separated, e.g. inventory,equipment)."""
    user_id, err = _api_user_id()
    if err:
        return err
    sql, params = _API_EXPENSE_SQL, [user_id]
    year = request.args.get('year', '').strip()
    if year:
        if not year.isdigit():
            return jsonify({'error': 'year must be a number'}), 400
        sql += ' AND strftime("%Y", e.date) = ?'
        params.append(year)
    for arg, op in (('start_date', '>='), ('end_date', '<=')):
        value = request.args.get(arg, '').strip()
        if value:
            try:
                params.append(date.fromisoformat(value).isoformat())
            except ValueError:
                return jsonify({'error': f'{arg} must be YYYY-MM-DD'}), 400
            sql += f' AND e.date {op} ?'
    categories = [c.strip() for c in request.args.get('category', '').split(',') if c.strip()]
    if categories:
        sql += f' AND e.category IN ({",".join("?" * len(categories))})'
        params.extend(categories)
    sql += ' ORDER BY e.date, e.id'

    conn = sqlite3.connect('receipts.db')
    conn.row_factory = sqlite3.Row
    try:
        expenses = [_api_expense_dict(r) for r in conn.execute(sql, params)]
    finally:
        conn.close()
    return jsonify({
        'count': len(expenses),
        'total': round(sum(e['amount'] or 0 for e in expenses), 2),
        'categories': [{'value': v, 'label': label} for v, label in EXPENSE_CATEGORIES],
        'new_expense_url': url_for('new_expense', _external=True),
        'expenses': expenses,
    })


@app.route('/api/v1/expenses/<int:expense_id>')
def api_get_expense(expense_id):
    """One expense with its line items."""
    user_id, err = _api_user_id()
    if err:
        return err
    conn = sqlite3.connect('receipts.db')
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(_API_EXPENSE_SQL + ' AND e.id = ?', (user_id, expense_id)).fetchone()
        if not row:
            return jsonify({'error': 'Not found'}), 404
        expense = _api_expense_dict(row)
        expense['items'] = [dict(r) for r in conn.execute(
            'SELECT description, sku, price, quantity FROM receipt_items WHERE expense_id = ? ORDER BY id',
            (expense_id,))]
    finally:
        conn.close()
    return jsonify(expense)


@app.route('/api/v1/expenses/<int:expense_id>/image')
def api_get_expense_image(expense_id):
    """Serve the stored receipt image/PDF file for an expense (X-API-Key auth)."""
    user_id, err = _api_user_id()
    if err:
        return err
    conn = sqlite3.connect('receipts.db')
    try:
        row = conn.execute(
            'SELECT receipt_filename FROM expenses WHERE id = ? AND user_id = ?',
            (expense_id, user_id),
        ).fetchone()
    finally:
        conn.close()

    if not row or not row[0]:
        return jsonify({'error': 'Receipt image not found'}), 404

    filepath, safe_name = _resolve_receipt_file_path(row[0])
    if not filepath:
        return jsonify({'error': 'Receipt image file not found'}), 404

    mime_type, _ = mimetypes.guess_type(filepath)
    if not mime_type:
        ext = os.path.splitext(filepath)[1].lower()
        mime_type = {
            '.jpg': 'image/jpeg',
            '.jpeg': 'image/jpeg',
            '.png': 'image/png',
            '.webp': 'image/webp',
            '.gif': 'image/gif',
            '.pdf': 'application/pdf',
        }.get(ext, 'application/octet-stream')

    return send_file(filepath, mimetype=mime_type, download_name=safe_name)


@app.route('/api/push_receipt/<int:expense_id>', methods=['POST'])
@login_required
def push_receipt(expense_id):
    dashboard_url = app.config.get('EBAY_DASHBOARD_URL', '').strip()
    if not dashboard_url:
        return jsonify({'success': False, 'error': 'EBAY_DASHBOARD_URL not configured'}), 503

    conn = sqlite3.connect('receipts.db')
    cursor = conn.cursor()
    try:
        cursor.execute(
            'SELECT id, merchant_name, location, address, amount, date, category, '
            'subtotal, tax_amount, receipt_total, tax_rate, discount_amount, '
            'store_credit_used, prior_payments, payment_method, payment_notes, '
            'store_number, transaction_number, receipt_filename, file_hash '
            'FROM expenses WHERE id = ? AND user_id = ?',
            (expense_id, current_user.id)
        )
        row = cursor.fetchone()
        if not row:
            return jsonify({'success': False, 'error': 'Expense not found'}), 404

        (exp_id, merchant_name, location, address, amount, date,
         category, subtotal, tax_amount, receipt_total, tax_rate, discount_amount,
         store_credit_used, prior_payments, payment_method, payment_notes,
         store_number, transaction_number, receipt_filename, file_hash) = row

        cursor.execute(
            'SELECT description, sku, price, quantity FROM receipt_items WHERE expense_id = ?',
            (expense_id,)
        )
        items = [
            {'description': r[0], 'sku': r[1], 'price': r[2], 'quantity': r[3]}
            for r in cursor.fetchall()
        ]
    finally:
        conn.close()

    payload = {
        'date': date,
        'merchant_name': merchant_name,
        'amount': amount,
        'receipt_total': receipt_total if receipt_total is not None else 0.0,
        'subtotal': subtotal if subtotal is not None else 0.0,
        'tax_amount': tax_amount if tax_amount is not None else 0.0,
        'tax_rate': tax_rate,
        'discount_amount': discount_amount if discount_amount is not None else 0.0,
        'store_credit_used': store_credit_used if store_credit_used is not None else 0.0,
        'prior_payments': prior_payments if prior_payments is not None else 0.0,
        'payment_method': payment_method or '',
        'payment_notes': payment_notes or '',
        'store_number': store_number or '',
        'transaction_number': transaction_number or '',
        'has_receipt': bool(receipt_filename),
        'category': category,
        'address': address,
        'location': location,
        'source_id': exp_id,
        'file_hash': file_hash,
        'items': items,
    }

    import requests as _requests
    try:
        resp = _requests.post(
            dashboard_url,
            json=payload,
            headers={'X-API-Key': app.config.get('EBAY_DASHBOARD_API_KEY', '')},
            timeout=10,
        )
        resp.raise_for_status()
        dashboard_id = resp.json().get('id')
        return jsonify({'success': True, 'dashboard_id': dashboard_id})
    except _requests.exceptions.RequestException as e:
        return jsonify({'success': False, 'error': str(e)}), 502


@app.route('/api/push_all_receipts', methods=['POST'])
@login_required
def push_all_receipts():
    """Push all receipts for the current user to the eBay dashboard."""
    dashboard_url = app.config.get('EBAY_DASHBOARD_URL', '').strip()
    if not dashboard_url:
        return jsonify({'success': False, 'error': 'EBAY_DASHBOARD_URL not configured'}), 503

    api_key = app.config.get('EBAY_DASHBOARD_API_KEY', '')
    import requests as _requests

    conn = sqlite3.connect('receipts.db')
    cursor = conn.cursor()
    try:
        cursor.execute(
            'SELECT id, merchant_name, location, address, amount, date, category, '
            'subtotal, tax_amount, receipt_total, tax_rate, discount_amount, '
            'store_credit_used, prior_payments, payment_method, payment_notes, '
            'store_number, transaction_number, receipt_filename, file_hash '
            'FROM expenses WHERE user_id = ? ORDER BY date DESC',
            (current_user.id,)
        )
        rows = cursor.fetchall()
    finally:
        conn.close()

    pushed = 0
    skipped = 0
    errors = []

    for row in rows:
        (exp_id, merchant_name, location, address, amount, date,
         category, subtotal, tax_amount, receipt_total, tax_rate, discount_amount,
         store_credit_used, prior_payments, payment_method, payment_notes,
         store_number, transaction_number, receipt_filename, file_hash) = row

        conn2 = sqlite3.connect('receipts.db')
        c2 = conn2.cursor()
        try:
            c2.execute(
                'SELECT description, sku, price, quantity FROM receipt_items WHERE expense_id = ?',
                (exp_id,)
            )
            items = [{'description': r[0], 'sku': r[1], 'price': r[2], 'quantity': r[3]}
                     for r in c2.fetchall()]
        finally:
            conn2.close()

        payload = {
            'date': date, 'merchant_name': merchant_name, 'amount': amount,
            'receipt_total': receipt_total if receipt_total is not None else 0.0,
            'subtotal': subtotal if subtotal is not None else 0.0,
            'tax_amount': tax_amount if tax_amount is not None else 0.0,
            'tax_rate': tax_rate,
            'discount_amount': discount_amount if discount_amount is not None else 0.0,
            'store_credit_used': store_credit_used if store_credit_used is not None else 0.0,
            'prior_payments': prior_payments if prior_payments is not None else 0.0,
            'payment_method': payment_method or '',
            'payment_notes': payment_notes or '',
            'store_number': store_number or '',
            'transaction_number': transaction_number or '',
            'has_receipt': bool(receipt_filename),
            'category': category,
            'address': address, 'location': location,
            'source_id': exp_id, 'file_hash': file_hash, 'items': items,
        }
        try:
            resp = _requests.post(
                dashboard_url, json=payload,
                headers={'X-API-Key': api_key}, timeout=10,
            )
            resp.raise_for_status()
            data = resp.json()
            if resp.status_code == 200:
                skipped += 1  # duplicate
            else:
                pushed += 1
        except Exception as e:
            errors.append(f"receipt {exp_id}: {e}")

    return jsonify({
        'success': True,
        'pushed': pushed,
        'skipped_duplicates': skipped,
        'errors': errors,
        'total': len(rows),
    })