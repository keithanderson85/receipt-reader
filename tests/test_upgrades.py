"""Tests for OpenRouter OCR, credits/layaways, date-locked re-processing, and API image endpoint."""
import json
import os
import sqlite3
from pathlib import Path

import pytest

from conftest import make_jpeg
from receipt_ocr_genai import DEFAULT_OPENROUTER_MODEL, OPENROUTER_BASE_URL, ReceiptOCRGenAI

KEY = {'X-API-Key': 'k-123'}


@pytest.fixture
def api(A, anon, monkeypatch):
    monkeypatch.setenv('AUDIT_API_KEY', 'k-123')
    monkeypatch.delenv('AUDIT_API_USER', raising=False)
    return anon


def test_openrouter_client_configuration_and_json_retry(tmp_path, monkeypatch):
    or_client = ReceiptOCRGenAI(
        openrouter_api_key='sk-or-test',
        openrouter_model='google/gemini-2.5-flash',
    )
    or_client.json_retry_delay = 0
    assert or_client.provider == 'openrouter'
    assert or_client.default_model == DEFAULT_OPENROUTER_MODEL
    assert str(or_client.openai_client.base_url).rstrip('/') == OPENROUTER_BASE_URL

    # Simulate truncated/invalid JSON on attempt 1, then valid markdown-fenced JSON on attempt 2
    img_path = tmp_path / 'retry.jpg'
    img_path.write_bytes(make_jpeg(label='retry'))
    attempts = []

    def flaky_call(*args, **kwargs):
        attempts.append(1)
        if len(attempts) == 1:
            return '{"merchant_name": "Cut Off", "amount": '
        return '```json\n{"merchant_name": "Metro Pawn", "amount": 42.0, "subtotal": 42.0, "tax_amount": 0, "date": "2026-06-01", "items": [],}\n```'

    monkeypatch.setattr(or_client, 'call_openai_with_retry', flaky_call)
    res = or_client.process_receipt(str(img_path))
    assert res['success'] is True
    assert len(attempts) == 2
    assert res['merchant_name'] == 'Metro Pawn'
    assert res['amount'] == 42.0


def test_ocr_extracts_discount_store_credit_prior_payments_and_notes(tmp_path, monkeypatch):
    eng = ReceiptOCRGenAI(openrouter_api_key='sk-or-test', openrouter_model='google/gemini-2.5-flash')
    img_path = tmp_path / 'layaway.jpg'
    img_path.write_bytes(make_jpeg(label='layaway'))

    payload = {
        'merchant_name': 'Metro Pawn #E0205',
        'address': '800 W. 5th St, Reno, NV 89503',
        'location': 'Reno, NV',
        'transaction_number': '1115977399',
        'date': '2026-11-28',
        'subtotal': 807.00,
        'tax_amount': 66.70,
        'tax_rate': 8.26,
        'discount_amount': 0.0,
        'receipt_total': 873.70,
        'store_credit_used': 16.00,
        'prior_payments': 0.0,
        'amount': 857.70,
        'payment_method': 'card',
        'payment_notes': 'Total $873.70 · Rewards credit $16.00 · Credit Card $857.70',
        'items': [{'description': 'META VR', 'price': 160.00, 'quantity': 1, 'sku': '142059168306', 'discount': 0}],
    }
    monkeypatch.setattr(eng, 'call_openai_with_retry', lambda *a, **k: json.dumps(payload))

    res = eng.process_receipt(str(img_path))
    assert res['success'] is True
    assert res['method'] == 'openrouter_vision_1p'
    assert res['subtotal'] == 807.00
    assert res['tax_amount'] == 66.70
    assert res['receipt_total'] == 873.70
    assert res['discount_amount'] == 0.0
    assert res['store_credit_used'] == 16.00
    assert res['prior_payments'] == 0.0
    assert res['amount'] == 857.70
    assert res['payment_method'] == 'card'
    assert res['store_number'] == '14205'  # extracted from 12-digit SKU prefix
    assert res['transaction_number'] == '1115977399'
    assert res['payment_notes'] == 'Total $873.70 · Rewards credit $16.00 · Credit Card $857.70'


def test_settings_ui_updates_openrouter_model_and_key(A, client):
    resp = client.get('/settings')
    assert resp.status_code == 200
    assert b'OpenRouter Vision Model' in resp.data

    post = client.post('/settings', data={
        'openrouter_model': 'google/gemini-2.5-pro',
        'openrouter_api_key': 'sk-or-from-ui',
    }, follow_redirects=True)
    assert post.status_code == 200
    assert A.receipt_ocr.provider == 'openrouter'
    assert A.receipt_ocr.default_model == 'google/gemini-2.5-pro'

    # Clear key override reverts to env OPENROUTER_API_KEY
    post2 = client.post('/settings', data={
        'openrouter_model': 'google/gemini-2.5-flash',
        'clear_openrouter_key': '1',
    }, follow_redirects=True)
    assert post2.status_code == 200
    assert A.receipt_ocr.provider == 'openrouter'
    assert A.receipt_ocr.default_model == 'google/gemini-2.5-flash'


def test_edit_expense_displays_and_saves_credit_layaway_and_notes(client, add_expense, db):
    exp_id = add_expense(
        merchant='EZ Pawn',
        amount=150.0,
        date='2026-05-01',
        subtotal=300.0,
        tax_amount=0.0,
        discount_amount=0.0,
        store_credit_used=50.0,
        prior_payments=100.0,
        payment_notes='Prior layaway $100.00 · Store credit $50.00 · Visa $150.00',
    )
    html = client.get(f'/edit_expense/{exp_id}').get_data(as_text=True)
    assert '50.00' in html
    assert '100.00' in html
    assert 'Prior layaway $100.00' in html

    resp = client.post(f'/update_expense/{exp_id}', data={
        'merchant_name': 'EZ Pawn',
        'amount': '125.00',
        'date': '2026-05-01',
        'category': 'inventory',
        'subtotal': '300.00',
        'tax_amount': '0.00',
        'discount_amount': '25.00',
        'store_credit_used': '50.00',
        'prior_payments': '100.00',
        'payment_notes': 'Updated breakdown',
        'items_count': '0',
    }, follow_redirects=False)
    assert resp.status_code == 302
    row = db('SELECT amount, discount_amount, store_credit_used, prior_payments, payment_notes FROM expenses WHERE id = ?', exp_id)[0]
    assert row == (125.0, 25.0, 50.0, 100.0, 'Updated breakdown')


def test_batch_reprocess_locks_existing_date_by_default_and_preserves_id(A, client, ocr, add_expense, db):
    upload_dir = Path(A.app.config['UPLOAD_FOLDER'])
    (upload_dir / 'rec1.jpg').write_bytes(make_jpeg(label='rec1'))

    exp_id = add_expense(
        merchant='Metro Pawn',
        amount=300.0,
        date='2026-06-15',
        category='inventory',
        receipt_filename='rec1.jpg',
    )

    # OCR misreads 2026 as 2023!
    ocr.response = {
        'merchant_name': 'Metro Pawn',
        'address': '1 Main St, Reno, NV 89501',
        'location': 'Reno, NV',
        'date': '2023-06-15',
        'subtotal': 300.0,
        'tax_amount': 0.0,
        'tax_rate': 0.0,
        'discount_amount': 20.0,
        'store_credit_used': 30.0,
        'prior_payments': 100.0,
        'amount': 150.0,
        'payment_notes': 'Prior layaway $100.00 · Store credit $30.00 · Cash $150.00',
        'items': [{'description': 'Watch', 'price': 300.0, 'quantity': 1, 'sku': 'W1', 'discount': 0}],
    }

    cand = client.get('/api/reprocess/candidates?year=2026').get_json()
    assert cand['success'] is True and cand['count'] == 1
    assert cand['candidates'][0]['id'] == exp_id

    # Default (no keep_existing_date passed -> True) MUST preserve 2026-06-15
    # And amount is Paid Today ($150 = receipt_total $280 - credit $30 - prior $100)
    res = client.post(f'/api/reprocess/{exp_id}', json={}).get_json()
    assert res['success'] is True
    assert res['id'] == exp_id
    assert res['date'] == '2026-06-15'
    assert res['date_locked'] is True
    assert res['amount'] == 150.0
    assert res['receipt_total'] == 280.0
    assert res['store_credit_used'] == 30.0
    assert res['prior_payments'] == 100.0
    assert res['payment_notes'] == 'Prior layaway $100.00 · Store credit $30.00 · Cash $150.00'

    row = db('SELECT id, date, amount, receipt_total, discount_amount, store_credit_used, prior_payments, payment_notes FROM expenses WHERE id = ?', exp_id)[0]
    assert row == (exp_id, '2026-06-15', 150.0, 280.0, 20.0, 30.0, 100.0, 'Prior layaway $100.00 · Store credit $30.00 · Cash $150.00')

    # Explicitly unchecking keep_existing_date allows date update
    res2 = client.post(f'/api/reprocess/{exp_id}', json={'keep_existing_date': False}).get_json()
    assert res2['success'] is True
    assert res2['date'] == '2023-06-15'
    assert res2['date_locked'] is False


def test_single_reprocess_preserves_date_by_default(A, client, ocr, add_expense):
    upload_dir = Path(A.app.config['UPLOAD_FOLDER'])
    (upload_dir / 'rec2.jpg').write_bytes(make_jpeg(label='rec2'))
    exp_id = add_expense(merchant='Pawn', amount=100.0, date='2026-07-04', receipt_filename='rec2.jpg')
    ocr.response['date'] = '2023-07-04'
    ocr.response['store_credit_used'] = 25.0
    ocr.response['prior_payments'] = 50.0
    ocr.response['amount'] = 25.0
    ocr.response['payment_notes'] = 'Layaway $50 · Credit $25 · Cash $25'

    resp = client.post(f'/reprocess_expense/{exp_id}', data={'keep_existing_date': ['0', '1']}, follow_redirects=True)
    html = resp.get_data(as_text=True)
    assert resp.status_code == 200
    assert '2026-07-04' in html
    assert '2023-07-04' not in html
    assert 'Layaway $50' in html


def test_api_v1_exposes_new_fields_and_image_endpoint(A, api, client, other_client, add_expense, monkeypatch):
    monkeypatch.setenv('AUDIT_API_USER', 'alice')
    upload_dir = Path(A.app.config['UPLOAD_FOLDER'])
    jpg_bytes = make_jpeg(label='api-img')
    (upload_dir / 'receipt_a.jpg').write_bytes(jpg_bytes)
    (upload_dir / 'receipt_b.pdf').write_bytes(b'%PDF-1.4 test pdf')

    exp_jpg = add_expense(
        user_id=1,
        merchant='Metro Pawn',
        amount=150.0,
        subtotal=300.0,
        tax_amount=0.0,
        discount_amount=0.0,
        store_credit_used=50.0,
        prior_payments=100.0,
        payment_notes='Prior layaway $100.00 · Store points $50.00 · Visa *6699 $150.00',
        receipt_filename='receipt_a.jpg',
    )
    exp_pdf = add_expense(user_id=1, merchant='Doc Store', amount=50.0, receipt_filename='receipt_b.pdf')
    exp_none = add_expense(user_id=1, merchant='Cash Store', amount=20.0, receipt_filename=None)
    exp_other = add_expense(user_id=2, merchant='Bob Store', amount=10.0, receipt_filename='receipt_a.jpg')

    # List endpoint
    list_body = api.get('/api/v1/expenses', headers=KEY).get_json()
    by_id = {e['id']: e for e in list_body['expenses']}
    assert by_id[exp_jpg]['store_credit_used'] == 50.0
    assert by_id[exp_jpg]['prior_payments'] == 100.0
    assert by_id[exp_jpg]['payment_notes'] == 'Prior layaway $100.00 · Store points $50.00 · Visa *6699 $150.00'
    assert by_id[exp_jpg]['has_receipt'] is True

    # Single endpoint
    single = api.get(f'/api/v1/expenses/{exp_jpg}', headers=KEY).get_json()
    assert single['store_credit_used'] == 50.0
    assert single['prior_payments'] == 100.0
    assert single['payment_notes'] == 'Prior layaway $100.00 · Store points $50.00 · Visa *6699 $150.00'

    # Image endpoint: auth, JPEG, PDF, 404 for missing & other user
    assert api.get(f'/api/v1/expenses/{exp_jpg}/image').status_code == 401
    r_jpg = api.get(f'/api/v1/expenses/{exp_jpg}/image', headers=KEY)
    assert r_jpg.status_code == 200
    assert r_jpg.mimetype == 'image/jpeg'
    assert r_jpg.data == jpg_bytes

    r_pdf = api.get(f'/api/v1/expenses/{exp_pdf}/image', headers=KEY)
    assert r_pdf.status_code == 200
    assert r_pdf.mimetype == 'application/pdf'
    assert r_pdf.data == b'%PDF-1.4 test pdf'

    assert api.get(f'/api/v1/expenses/{exp_none}/image', headers=KEY).status_code == 404
    assert api.get(f'/api/v1/expenses/{exp_other}/image', headers=KEY).status_code == 404


def test_webhook_push_includes_new_fields(A, client, add_expense, monkeypatch):
    A.app.config['EBAY_DASHBOARD_URL'] = 'http://dashboard.local/api/receipts'
    A.app.config['EBAY_DASHBOARD_API_KEY'] = 'dash-key'
    exp_id = add_expense(
        merchant='Metro Pawn',
        amount=150.0,
        subtotal=300.0,
        tax_amount=0.0,
        discount_amount=0.0,
        store_credit_used=50.0,
        prior_payments=100.0,
        payment_notes='Prior layaway $100.00 · Store points $50.00 · Visa *6699 $150.00',
    )

    captured = {}

    class DummyResp:
        status_code = 201
        def raise_for_status(self): pass
        def json(self): return {'id': 999}

    import requests
    def fake_post(url, json=None, headers=None, timeout=None):
        captured['url'] = url
        captured['json'] = json
        captured['headers'] = headers
        return DummyResp()

    monkeypatch.setattr(requests, 'post', fake_post)
    resp = client.post(f'/api/push_receipt/{exp_id}').get_json()
    assert resp['success'] is True and resp['dashboard_id'] == 999
    assert captured['json']['store_credit_used'] == 50.0
    assert captured['json']['prior_payments'] == 100.0
    assert captured['json']['payment_notes'] == 'Prior layaway $100.00 · Store points $50.00 · Visa *6699 $150.00'
    assert captured['json']['source_id'] == exp_id
