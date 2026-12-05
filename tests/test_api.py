"""Read-only API used by the COGS audit app, and the prefilled manual-entry link."""
import pytest

KEY = {'X-API-Key': 'k-123'}


@pytest.fixture
def api(A, anon, monkeypatch):
    monkeypatch.setenv('AUDIT_API_KEY', 'k-123')
    monkeypatch.delenv('AUDIT_API_USER', raising=False)
    return anon


def test_api_is_off_without_a_key(A, anon, client, monkeypatch):
    monkeypatch.delenv('AUDIT_API_KEY', raising=False)
    assert anon.get('/api/v1/expenses', headers=KEY).status_code == 503


@pytest.mark.parametrize('headers', [{}, {'X-API-Key': 'wrong'}])
def test_api_rejects_bad_key(api, client, headers):
    assert api.get('/api/v1/expenses', headers=headers).status_code == 401


def test_lists_expenses_with_stable_ids_and_filters(api, client, add_expense):
    a = add_expense(merchant='Metro Pawn', amount=100.0, date='2026-01-02', category='inventory',
                    receipt_filename='r.jpg', items=[('Drill', 100.0, 1)])
    add_expense(merchant='Shell', amount=40.0, date='2026-01-03', category='travel')
    add_expense(merchant='Old', amount=5.0, date='2025-12-31', category='inventory')

    body = api.get('/api/v1/expenses?year=2026&category=inventory', headers=KEY).get_json()
    assert body['count'] == 1 and body['total'] == 100.0
    e = body['expenses'][0]
    assert e['id'] == a and e['merchant_name'] == 'Metro Pawn' and e['date'] == '2026-01-02'
    assert e['has_receipt'] is True and e['item_count'] == 1
    assert e['address'] == '1 Main St' and e['location'] == 'Reno, NV'   # the audit app resolves store numbers from address
    assert e['url'].endswith(f'/edit_expense/{a}')
    assert 'receipt_filename' not in e

    both = api.get('/api/v1/expenses?start_date=2026-01-01&end_date=2026-01-03&category=inventory,travel',
                   headers=KEY).get_json()
    assert [x['merchant_name'] for x in both['expenses']] == ['Metro Pawn', 'Shell']


@pytest.mark.parametrize('query', ['year=20x6', 'start_date=01/02/2026'])
def test_bad_filters_are_rejected(api, client, query):
    assert api.get(f'/api/v1/expenses?{query}', headers=KEY).status_code == 400


def test_only_the_configured_users_expenses(api, client, other_client, add_expense, monkeypatch):
    add_expense(user_id=1, merchant='Alice Store')
    add_expense(user_id=2, merchant='Bob Store')
    assert api.get('/api/v1/expenses', headers=KEY).status_code == 503   # two users, none chosen

    monkeypatch.setenv('AUDIT_API_USER', 'bob')
    names = [e['merchant_name'] for e in api.get('/api/v1/expenses', headers=KEY).get_json()['expenses']]
    assert names == ['Bob Store']

    monkeypatch.setenv('AUDIT_API_USER', 'nobody')
    assert api.get('/api/v1/expenses', headers=KEY).status_code == 503


def test_single_expense_includes_items(api, client, other_client, add_expense, monkeypatch):
    monkeypatch.setenv('AUDIT_API_USER', 'alice')
    mine = add_expense(items=[('Saw', 12.5, 2)])
    theirs = add_expense(user_id=2)
    e = api.get(f'/api/v1/expenses/{mine}', headers=KEY).get_json()
    assert e['items'] == [{'description': 'Saw', 'sku': None, 'price': 12.5, 'quantity': 2}]
    assert api.get(f'/api/v1/expenses/{theirs}', headers=KEY).status_code == 404


def test_new_expense_form_prefills_from_link(client):
    html = client.get('/expenses/new?merchant=EZ+Pawn+%2312&amount=-45.5&date=2026-03-04'
                      '&category=inventory&description=From+Chase+statement').get_data(as_text=True)
    assert 'value="EZ Pawn #12"' in html
    assert 'value="45.50"' in html
    assert 'value="2026-03-04"' in html
    assert '<option selected value="inventory">' in html
    assert 'From Chase statement' in html


def test_new_expense_form_ignores_bad_prefill(client):
    resp = client.get('/expenses/new?amount=abc&date=nope&category=bogus')
    assert resp.status_code == 200
