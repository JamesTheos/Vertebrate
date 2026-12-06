"""
test_route_guards.py

Safety net for epic E01 (route guards) of the core-platform refactor.

1. Anonymous access: every registered route that is not in PUBLIC_ENDPOINTS must
   refuse a visitor who is not logged in (redirect to Home/login, 401 or 403).
   Routes that still answer anonymously today are listed in UNGUARDED_DEBT.  That
   list may only shrink: guard a route, then delete its line here.  A new route
   that is neither public nor guarded fails this test.

2. Role matrix: which HTML pages each demo user (seed_demo.py roles) can open.
   This pins today's access so a refactor cannot change it by accident.  When a
   change is intended (e.g. an admin page that was open to everyone by mistake),
   edit the matrix in the same commit and say why in the commit message.
"""

import json
import re

import pytest
from unittest.mock import patch

from tests._auth import login_as

# Routes anyone may call without logging in.
PUBLIC_ENDPOINTS = {
    'index_redirect',        # '/'      guest landing page with the login form
    'index',                 # '/index' same; unauthorized requests are sent here
    'initial_index',         # '/initial-index'
    'login_page',            # '/login' Docker HEALTHCHECK
    'Login_error',
    'Logout_message',
    'auth.loginUser',
    'auth.logoutUser',
    'favicon',
    'static',
}

# Endpoints that answered anonymous requests on main @ 397d90e (39 of them).  Only ever shrink.
UNGUARDED_DEBT = set()   # emptied by E01 S2: every non-public route now requires login

def _seeded_roles(username):
    import seed_demo
    return next(roles for u, _, roles, _ in seed_demo.USERS if u == username)


# Role lists come from seed_demo.USERS, so the matrix checks the roles the demo really seeds (E02-S4).
DEMO_USERS = [
    ('User_Admin', 'test-pw-admin', _seeded_roles('User_Admin')),
    ('prod.manager', 'test-pw-pm', _seeded_roles('prod.manager')),
    ('operator', 'test-pw-op', _seeded_roles('operator')),
]

# HTML pages each demo user can open today ('allow') or not ('deny').
#              path                           User_Admin prod.manager operator
ROLE_MATRIX = {
    '/':                            ('allow', 'allow', 'allow'),
    '/3d-view':                     ('allow', 'allow', 'allow'),
    '/aas-viewer':                  ('allow', 'deny',  'deny'),
    '/audit/':                      ('allow', 'deny',  'deny'),
    '/batch':                       ('allow', 'deny',  'deny'),
    '/data-tree':                   ('allow', 'allow', 'allow'),
    '/design-space-definition':     ('allow', 'deny',  'deny'),
    '/design-space-representation': ('allow', 'deny',  'allow'),
    '/equipment-overview':          ('allow', 'deny',  'deny'),
    '/index':                       ('allow', 'allow', 'allow'),
    '/initial-index':               ('allow', 'allow', 'allow'),
    '/login-error':                 ('allow', 'allow', 'allow'),
    '/logout-message':              ('allow', 'allow', 'allow'),
    '/manufacturing-orders':        ('allow', 'allow', 'deny'),
    '/order-management':            ('allow', 'allow', 'deny'),
    '/plantconfig':                 ('allow', 'deny',  'deny'),
    '/process-instructions':        ('allow', 'deny',  'allow'),
    '/process-qbd-analysis':        ('allow', 'deny',  'deny'),
    '/processconfig':               ('allow', 'deny',  'deny'),
    '/product_analytics':           ('allow', 'deny',  'deny'),   # E01 S2: its guards now apply
    '/role-management':             ('allow', 'deny',  'deny'),
    '/sampling':                    ('allow', 'deny',  'deny'),
    '/scada':                       ('allow', 'deny',  'allow'),
    '/settings':                    ('allow', 'allow', 'allow'),
    '/subscription-management':     ('allow', 'deny',  'deny'),    # E01 S3: needs user-management
    '/updated-user':                ('allow', 'allow', 'allow'),
    '/user-management':             ('allow', 'deny',  'deny'),
    '/user-profile':                ('allow', 'allow', 'allow'),
    '/workflow-management':         ('allow', 'deny',  'deny'),
    '/workflow-overview':           ('allow', 'allow', 'allow'),
}


def _rule_methods(app):
    """(endpoint, url, method) for every registered rule; URL params filled with 'x'."""
    out = []
    for rule in app.url_map.iter_rules():
        url = re.sub(r'<(?:[^:<>]+:)?[^<>]+>', 'x', rule.rule)
        for method in sorted(rule.methods - {'HEAD', 'OPTIONS'}):
            out.append((rule.endpoint, url, method))
    return sorted(out)


def _is_refused(resp):
    if resp.status_code in (401, 403):
        return True
    if resp.status_code in (301, 302, 303, 307, 308):
        location = resp.headers.get('Location', '')
        return any(p in location for p in ('/index', '/login', '/logout-message'))
    return False


@pytest.fixture()
def all_subscribed(app):
    """Every app subscribed, as in the demo, so subscription gates don't hide missing guards."""
    import seed_demo
    from models import db, Subscriptions
    with app.app_context():
        before = {s.apps: s.subscribed for s in Subscriptions.query.all()}
        old_startup = seed_demo.STARTUP
        seed_demo.STARTUP = False
        try:
            seed_demo.seed_subscriptions()
            db.session.commit()
        finally:
            seed_demo.STARTUP = old_startup
    yield
    with app.app_context():
        for sub in Subscriptions.query.all():
            if sub.apps in before:
                sub.subscribed = before[sub.apps]
            else:
                db.session.delete(sub)
        db.session.commit()


class TestAnonymousAccess:

    def test_debt_and_public_lists_name_real_endpoints(self, app):
        """A removed or renamed endpoint must leave both lists too."""
        endpoints = {rule.endpoint for rule in app.url_map.iter_rules()}
        assert not (UNGUARDED_DEBT - endpoints), 'debt list names unknown endpoints'
        assert not (PUBLIC_ENDPOINTS - endpoints), 'public list names unknown endpoints'
        assert not (UNGUARDED_DEBT & PUBLIC_ENDPOINTS)

    def test_every_non_public_route_refuses_anonymous_visitors(self, app, client, all_subscribed):
        open_routes = []
        for endpoint, url, method in _rule_methods(app):
            if endpoint in PUBLIC_ENDPOINTS or endpoint in UNGUARDED_DEBT:
                continue
            client.post('/logoutUser', content_type='application/json')
            resp = client.open(url, method=method, json={})
            if not _is_refused(resp):
                open_routes.append(f'{method} {url} ({endpoint}) -> {resp.status_code}')
        assert not open_routes, 'routes answer without login:\n' + '\n'.join(open_routes)


@pytest.fixture()
def demo_users(app, monkeypatch, all_subscribed):
    """Demo roles and users from seed_demo.py with test passwords; restored afterwards."""
    import seed_demo
    from models import db, User
    monkeypatch.setattr(seed_demo, 'STARTUP', False)
    monkeypatch.setattr(seed_demo, 'changes', [])
    monkeypatch.setattr(seed_demo, 'USERS', [(u, pw, roles, True) for u, pw, roles in DEMO_USERS])
    with app.app_context():
        admin = User.query.filter_by(username='User_Admin').first()
        saved_admin = (admin.password, list(admin.roles)) if admin else None
        seed_demo.seed_roles()
        seed_demo.seed_users()
        db.session.commit()
    yield {u: pw for u, pw, _ in DEMO_USERS}
    with app.app_context():
        for username in ('prod.manager', 'operator'):
            user = User.query.filter_by(username=username).first()
            if user:
                user.roles = []
                db.session.delete(user)
        if saved_admin:
            admin = User.query.filter_by(username='User_Admin').first()
            admin.password = saved_admin[0]
            admin.roles = [db.session.merge(r) for r in saved_admin[1]]
        db.session.commit()


def _login(client, username, password):
    client.post('/logoutUser', content_type='application/json')
    resp = client.post('/loginUser', data=json.dumps({'username': username, 'password': password}),
                       content_type='application/json')
    assert '/login-error' not in resp.headers.get('Location', ''), f'login failed for {username}'


def _outcome(resp):
    if resp.status_code in (401, 403) or 300 <= resp.status_code < 400:
        return 'deny'
    body = resp.get_data().decode('utf-8', 'replace') if resp.mimetype == 'text/html' else ''
    if 'subscription-denied' in body.lower():
        return 'deny'
    return 'allow'


class TestRoleMatrix:

    def test_matrix_covers_every_html_page(self, app):
        """Every parameter-free GET page is in the matrix (JSON APIs are not)."""
        get_rules = {r.rule for r in app.url_map.iter_rules() if 'GET' in r.methods and '<' not in r.rule}
        missing = {p for p in ROLE_MATRIX if p not in get_rules}
        assert not missing, f'matrix names routes that no longer exist: {sorted(missing)}'

    @pytest.mark.parametrize('user_index, username', [(i, u) for i, (u, _, _) in enumerate(DEMO_USERS)])
    def test_demo_user_opens_exactly_todays_pages(self, client, demo_users, user_index, username):
        _login(client, username, demo_users[username])
        changed = []
        for path, expected in ROLE_MATRIX.items():
            got = _outcome(client.get(path))
            if got != expected[user_index]:
                changed.append(f'{path}: expected {expected[user_index]}, got {got}')
        assert not changed, f'access changed for {username}:\n' + '\n'.join(changed)


class TestSubscriptionGate:

    def test_check_subscription_requires_login(self, app, client, all_subscribed):
        """A subscribed app must still refuse anonymous visitors (it used to render the page)."""
        client.post('/logoutUser', content_type='application/json')
        resp = client.get('/3d-view')   # guarded only by @check_subscription
        assert _is_refused(resp), resp.status_code

    def test_api_route_answers_json_401_when_anonymous(self, client):
        client.post('/logoutUser', content_type='application/json')
        resp = client.get('/api/released-orders')
        assert resp.status_code == 401
        assert resp.is_json


# E01 S3-S5: routes that now need a permission key on top of the login.
# (method, url, keys accepted, safe payload to prove a key holder gets through, or None
#  when the call would change real state; those are covered by the route's own tests)
PERMISSION_TABLE = [
    # S3 admin and configuration
    ('POST', '/registerUser',            ('user-management',),     {'username': 'pytest_e01_user', 'password': 'x', 'roles': []}),
    ('POST', '/get-role',                ('role-management',),     {}),
    ('POST', '/update-role',             ('role-management',),     {}),
    ('GET',  '/get-role/x',              ('role-management',),     None),   # E02-S5: now registered
    ('GET',  '/subscription-management', ('user-management',),     None),
    ('POST', '/subscription-management', ('user-management',),     {'subscribed': [], 'not_subscribed': []}),
    ('POST', '/save-plant-config',       ('plant-configuration',), None),
    # S4 orders, workflows and PLC commands (keys follow the pages that call each route)
    ('POST', '/api/workflows',                       ('process-instructions',),                     {}),
    ('GET',  '/api/released-orders',                 ('process-instructions',),                     None),
    ('GET',  '/api/get-workflow?orderNumber=x',      ('order-management', 'process-instructions'),  None),
    ('GET',  '/api/order-status',                    ('order-management', 'workflow-overview'),     None),
    ('POST', '/submit-order',                        ('manufacturing-orders',),                     None),
    ('GET',  '/get-released-workflows',              ('manufacturing-orders',),                     None),
    ('GET',  '/manufacturing-orders-data',           ('manufacturing-orders',),                     None),
    ('POST', '/manufacturing-orders-data',           ('manufacturing-orders',),                     {}),
    ('POST', '/save-workflow',                       ('process-configuration',),                    None),
    ('GET',  '/api/get-all-topics',                  ('process-configuration',),                    None),
    ('GET',  '/get-workflows',                       ('workflow-management',),                      None),
    ('GET',  '/get-workflow/pytest_wf_missing',      ('workflow-management',),                      None),
    ('POST', '/release-workflow/pytest_wf_missing',  ('workflow-management',),                      None),
    ('POST', '/deactivate-workflow/pytest_wf_missing', ('workflow-management',),                    None),
    ('POST', '/delete-workflow/pytest_wf_missing',   ('workflow-management',),                      None),
    ('GET',  '/get-all-workflows',                   ('workflow-management', 'workflow-overview'),  None),
    # S5 data, QbD and analytics (/data/<topic> stays login-only: the 3D view needs it without a key)
    ('POST', '/save-set',                 ('design-space-definition',),                                 None),
    ('GET',  '/get-sets',                 ('design-space-definition', 'design-space-representation'),   None),
    ('GET',  '/get-set/x',                ('design-space-definition', 'design-space-representation'),   None),
    ('GET',  '/get-latest-values',        ('design-space-definition', 'design-space-representation'),   None),
    ('GET',  '/api/process-qbd-analysis', ('process-qbd-analytics',),                                   None),
    ('GET',  '/get-products',             ('product-analytics',),                                       None),
    ('GET',  '/get-product-trend/x',      ('product-analytics',),                                       None),
]


def _call(client, method, url, payload):
    if method == 'GET':
        return client.get(url)
    return client.open(url, method=method, json=payload if payload is not None else {})


class TestPermissionTable:

    @pytest.mark.parametrize('method, url, keys, payload', PERMISSION_TABLE,
                             ids=[f'{m} {u}' for m, u, _, _ in PERMISSION_TABLE])
    def test_logged_in_user_without_key_gets_403(self, app, client, method, url, keys, payload):
        login_as(app, client, perms=())
        try:
            resp = _call(client, method, url, payload)
            assert resp.status_code == 403, f'{method} {url} answered {resp.status_code}'
        finally:
            client.post('/logoutUser', content_type='application/json')

    @pytest.mark.parametrize('method, url, keys, payload',
                             [(m, u, k, p) for m, u, k, p in PERMISSION_TABLE if p is not None or m == 'GET'],
                             ids=[f'{m} {u}' for m, u, _, p in PERMISSION_TABLE if p is not None or m == 'GET'])
    def test_each_accepted_key_gets_through(self, app, client, all_subscribed, method, url, keys, payload):
        try:
            for key in keys:
                login_as(app, client, perms=(key,))
                with patch('consumeWorkflows.get_all_topics', return_value=[]):   # no Kafka lookup
                    resp = _call(client, method, url, payload)
                assert resp.status_code != 403, f'{method} {url} refused holder of {key}'
                assert not _is_refused(resp), f'{method} {url} refused holder of {key}: {resp.status_code}'
        finally:
            client.post('/logoutUser', content_type='application/json')


class TestSuperUser:
    """E02-S2: the fixed Super User role passes every permission check without holding keys."""

    def test_super_user_opens_every_page(self, app, client, all_subscribed):
        from tests._auth import login_as_super_user
        login_as_super_user(app, client)
        try:
            denied = [p for p in ROLE_MATRIX if _outcome(client.get(p)) != 'allow']
            assert not denied, f'super user refused: {denied}'
        finally:
            client.post('/logoutUser', content_type='application/json')

    @pytest.mark.parametrize('method, url, keys, payload',
                             [(m, u, k, p) for m, u, k, p in PERMISSION_TABLE if p is not None or m == 'GET'],
                             ids=[f'{m} {u}' for m, u, _, p in PERMISSION_TABLE if p is not None or m == 'GET'])
    def test_super_user_passes_every_permission_check(self, app, client, all_subscribed, method, url, keys, payload):
        from tests._auth import login_as_super_user
        login_as_super_user(app, client)
        try:
            with patch('consumeWorkflows.get_all_topics', return_value=[]):
                resp = _call(client, method, url, payload)
            assert not _is_refused(resp), f'{method} {url} refused the super user: {resp.status_code}'
        finally:
            client.post('/logoutUser', content_type='application/json')

    def test_super_user_sees_every_sidebar_entry(self, app, client, all_subscribed):
        import seed_demo
        from tests._auth import login_as_super_user
        login_as_super_user(app, client)
        try:
            with app.test_request_context('/'):
                from flask_login import login_user
                from models import User
                from tests._auth import SUPER_TEST_USER
                login_user(User.query.filter_by(username=SUPER_TEST_USER).first())
                ctx = {}
                for proc in app.template_context_processors[None]:
                    ctx.update(proc())
            assert set(seed_demo.ALL_PERMISSION_KEYS) <= ctx['user_permissions']
        finally:
            client.post('/logoutUser', content_type='application/json')

    def test_super_user_reads_the_audit_api(self, app, client, all_subscribed):
        from tests._auth import login_as_super_user
        login_as_super_user(app, client)
        try:
            resp = client.get('/audit/api/stats')
            assert not _is_refused(resp), resp.status_code
        finally:
            client.post('/logoutUser', content_type='application/json')
