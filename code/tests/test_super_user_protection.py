"""
E02-S3: the Super User role is fixed. It cannot be redefined, a super user cannot
drop it, and only a super user can grant it. Every refused attempt is audited.
"""
import json

import pytest

from core.roles import SUPER_USER
from tests._auth import login_as, login_as_super_user, SUPER_TEST_USER, TEST_USER


def _super_role_id(app):
    from models import Role
    from core.roles import seed_core_roles
    with app.app_context():
        seed_core_roles()
        return Role.query.filter_by(name=SUPER_USER).first().id


def _role_id(app, name):
    from models import db, Role
    with app.app_context():
        role = Role.query.filter_by(name=name).first()
        if not role:
            role = Role(name=name)
            db.session.add(role)
            db.session.commit()
        return role.id


def _refusals(app):
    from models import AuditLog
    with app.app_context():
        return AuditLog.query.filter_by(action_type='SYSTEM', record_type='ROLE',
                                        record_id=SUPER_USER).count()


def _role_names(app, username):
    from models import User
    with app.app_context():
        return sorted(r.name for r in User.query.filter_by(username=username).first().roles)


@pytest.fixture(autouse=True)
def _logout_after(client):
    yield
    client.post('/logoutUser', content_type='application/json')


class TestRoleIsFixed:

    def test_redefining_super_user_role_is_refused_and_audited(self, app, client):
        _super_role_id(app)
        login_as(app, client, perms=('role-management',))
        before = _refusals(app)
        resp = client.post('/get-role', json={'created_role': SUPER_USER, 'role_apps': ['batch']})
        assert resp.status_code == 403
        assert _refusals(app) == before + 1
        from models import Role
        with app.app_context():
            assert Role.query.filter_by(name=SUPER_USER).first().permissions == []

    def test_updating_super_user_role_is_refused_and_audited(self, app, client):
        _super_role_id(app)
        login_as(app, client, perms=('role-management',))
        before = _refusals(app)
        resp = client.post('/update-role', json={'role_name': SUPER_USER, 'updated_role_apps': ['batch']})
        assert resp.status_code == 403
        assert _refusals(app) == before + 1


class TestSuperUserKeepsRole:

    def test_super_user_cannot_drop_own_super_user_role(self, app, client):
        other = _role_id(app, 'pytest_e02_other')
        login_as_super_user(app, client)
        before = _refusals(app)
        resp = client.post('/UpdateUser', data=json.dumps({'roles': [other]}), content_type='application/json')
        assert resp.status_code == 403
        assert _refusals(app) == before + 1
        assert _role_names(app, SUPER_TEST_USER) == [SUPER_USER]

    def test_super_user_may_add_a_role_and_keep_super_user(self, app, client):
        other = _role_id(app, 'pytest_e02_other')
        login_as_super_user(app, client)
        resp = client.post('/UpdateUser', data=json.dumps({'roles': [_super_role_id(app), other]}),
                           content_type='application/json')
        assert resp.status_code == 200
        assert SUPER_USER in _role_names(app, SUPER_TEST_USER)

    def test_super_user_profile_change_without_roles_still_works(self, app, client):
        login_as_super_user(app, client)
        resp = client.post('/UpdateUser', data=json.dumps({'password': 'pytest-e01-pw'}),
                           content_type='application/json')
        assert resp.status_code == 200


class TestOnlySuperUserGrantsIt:

    def test_non_super_user_cannot_give_themselves_super_user(self, app, client):
        login_as(app, client, perms=())
        before = _refusals(app)
        resp = client.post('/UpdateUser', data=json.dumps({'roles': [_super_role_id(app)]}),
                           content_type='application/json')
        assert resp.status_code == 403
        assert _refusals(app) == before + 1
        assert SUPER_USER not in _role_names(app, TEST_USER)

    def test_non_super_user_cannot_register_a_super_user(self, app, client):
        from models import User
        login_as(app, client, perms=('user-management',))
        before = _refusals(app)
        resp = client.post('/registerUser', json={'username': 'pytest_e02_reg', 'password': 'x',
                                                  'roles': [_super_role_id(app)]})
        assert resp.status_code == 403
        assert _refusals(app) == before + 1
        with app.app_context():
            assert User.query.filter_by(username='pytest_e02_reg').first() is None

    def test_super_user_can_register_another_super_user(self, app, client):
        from models import db, User, UserRoles
        login_as_super_user(app, client)
        try:
            resp = client.post('/registerUser', json={'username': 'pytest_e02_reg2', 'password': 'x',
                                                      'roles': [_super_role_id(app)]})
            assert resp.status_code == 201
        finally:
            with app.app_context():
                u = User.query.filter_by(username='pytest_e02_reg2').first()
                if u:
                    UserRoles.query.filter_by(user_id=u.uid).delete()
                    db.session.delete(u)
                    db.session.commit()
