"""
E02-S6: /UpdateUser no longer lets any logged-in user change their own roles.

Changing the role set needs user-management (the Super User passes). The
profile page always sends the current roles, so an unchanged role list is
still accepted and username/password changes keep working for everyone.
"""
import json

import pytest

from tests._auth import login_as, TEST_USER, TEST_ROLE


def _role_id(app, name):
    from models import db, Role
    with app.app_context():
        role = Role.query.filter_by(name=name).first()
        if not role:
            role = Role(name=name)
            db.session.add(role)
            db.session.commit()
        return role.id


def _roles(app, username):
    from models import User
    with app.app_context():
        return sorted(r.name for r in User.query.filter_by(username=username).first().roles)


def _refusals(app):
    from models import AuditLog
    with app.app_context():
        return AuditLog.query.filter_by(action_type='SYSTEM', record_type='USER', field_name='role').count()


def _post(client, payload):
    return client.post('/UpdateUser', data=json.dumps(payload), content_type='application/json')


@pytest.fixture(autouse=True)
def _logout_after(client):
    yield
    client.post('/logoutUser', content_type='application/json')


class TestOwnRoleChange:

    def test_user_without_key_cannot_change_own_roles(self, app, client):
        other = _role_id(app, 'pytest_e02_s6_other')
        login_as(app, client, perms=())
        before = _refusals(app)
        resp = _post(client, {'roles': [other]})
        assert resp.status_code == 403
        assert _roles(app, TEST_USER) == [TEST_ROLE]
        assert _refusals(app) == before + 1

    def test_refused_request_changes_nothing_else(self, app, client):
        other = _role_id(app, 'pytest_e02_s6_other')
        login_as(app, client, perms=())
        _post(client, {'username': 'pytest_e02_s6_renamed', 'roles': [other]})
        from models import User
        with app.app_context():
            assert User.query.filter_by(username=TEST_USER).first() is not None

    def test_unchanged_roles_from_profile_page_are_accepted(self, app, client):
        login_as(app, client, perms=())
        resp = _post(client, {'password': 'pytest-e01-pw', 'roles': [_role_id(app, TEST_ROLE)]})
        assert resp.status_code == 200
        assert _roles(app, TEST_USER) == [TEST_ROLE]

    def test_user_management_holder_may_change_own_roles(self, app, client):
        other = _role_id(app, 'pytest_e02_s6_other')
        login_as(app, client, perms=('user-management',))
        try:
            resp = _post(client, {'roles': [_role_id(app, TEST_ROLE), other]})
            assert resp.status_code == 200
            assert _roles(app, TEST_USER) == sorted([TEST_ROLE, 'pytest_e02_s6_other'])
        finally:
            from models import db, User, UserRoles
            with app.app_context():
                u = User.query.filter_by(username=TEST_USER).first()
                UserRoles.query.filter_by(user_id=u.uid, role_id=other).delete()
                db.session.commit()
