"""Shared login helper for tests that call guarded routes.

E01 put a login (and later a permission) in front of every non-public route.
Tests that exercised those routes anonymously now log in first with
``login_as(app, client, perms)``, which creates a dedicated test user whose
role holds exactly the given permission keys. No real or demo password is used.
"""
import json

TEST_USER = 'pytest_e01_user'
TEST_ROLE = 'pytest_e01_role'
TEST_PW = 'pytest-e01-pw'   # test-only value, never a real credential


def ensure_test_user(app, perms=()):
    """Create (or update) the test user so its role holds exactly ``perms``."""
    from werkzeug.security import generate_password_hash
    from models import db, User, Role, Permission, RolePermission, UserRoles
    with app.app_context():
        role = Role.query.filter_by(name=TEST_ROLE).first()
        if not role:
            role = Role(name=TEST_ROLE)
            db.session.add(role)
            db.session.flush()
        RolePermission.query.filter_by(role_id=role.id).delete()
        for key in perms:
            perm = Permission.query.filter_by(key=key).first()
            if not perm:
                perm = Permission(key=key)
                db.session.add(perm)
                db.session.flush()
            db.session.add(RolePermission(role_id=role.id, permission_id=perm.id))
        user = User.query.filter_by(username=TEST_USER).first()
        if not user:
            user = User(username=TEST_USER, password=generate_password_hash(TEST_PW))
            db.session.add(user)
            db.session.flush()
        if not UserRoles.query.filter_by(user_id=user.uid, role_id=role.id).first():
            db.session.add(UserRoles(user_id=user.uid, role_id=role.id))
        db.session.commit()
        return user.uid


def login_as(app, client, perms=()):
    """Log out, then log in as the test user holding ``perms``. Returns the response."""
    ensure_test_user(app, perms)
    client.post('/logoutUser', content_type='application/json')
    resp = client.post('/loginUser',
                       data=json.dumps({'username': TEST_USER, 'password': TEST_PW}),
                       content_type='application/json')
    assert resp.status_code == 200, f'test login failed: {resp.status_code}'
    return resp


SUPER_TEST_USER = 'pytest_e02_super'


def login_as_super_user(app, client):
    """Log in as a test user whose only role is the core Super User role (no keys)."""
    from werkzeug.security import generate_password_hash
    from models import db, User, Role, UserRoles
    from core.roles import SUPER_USER, seed_core_roles
    with app.app_context():
        seed_core_roles()
        role = Role.query.filter_by(name=SUPER_USER).first()
        user = User.query.filter_by(username=SUPER_TEST_USER).first()
        if not user:
            user = User(username=SUPER_TEST_USER, password=generate_password_hash(TEST_PW))
            db.session.add(user)
            db.session.flush()
        UserRoles.query.filter_by(user_id=user.uid).delete()
        db.session.add(UserRoles(user_id=user.uid, role_id=role.id))
        db.session.commit()
    client.post('/logoutUser', content_type='application/json')
    resp = client.post('/loginUser',
                       data=json.dumps({'username': SUPER_TEST_USER, 'password': TEST_PW}),
                       content_type='application/json')
    assert resp.status_code == 200, f'super user login failed: {resp.status_code}'
    return resp
