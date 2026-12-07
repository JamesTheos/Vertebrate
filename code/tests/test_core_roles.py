"""
E02-S1: the core role set (Guest, Operator, Supervisor, System Administrator, Super User).

Operator and Supervisor carry exactly today's demo keys (Operator, Production
Manager), so moving the demo users onto them cannot change anyone's access.
"""
import pytest

from core import roles as core_roles


class TestCoreRoleSet:

    def test_names(self):
        assert list(core_roles.CORE_ROLES) == [
            'Guest', 'Operator', 'Supervisor', 'System Administrator', 'Super User']

    def test_super_user_name_is_fixed(self):
        assert core_roles.SUPER_USER == 'Super User'

    def test_guest_sees_home_only(self):
        assert core_roles.CORE_ROLES['Guest'] == []

    def test_operator_and_supervisor_have_todays_demo_keys(self):
        import seed_demo
        assert sorted(core_roles.CORE_ROLES['Operator']) == sorted(seed_demo.ROLES['Operator'])
        assert sorted(core_roles.CORE_ROLES['Supervisor']) == sorted(seed_demo.ROLES['Production Manager'])

    def test_system_administrator_keys(self):
        assert sorted(core_roles.CORE_ROLES['System Administrator']) == sorted([
            'user-management', 'role-management', 'plant-configuration',
            'process-configuration', 'audit-view'])

    def test_every_key_is_a_known_permission_key(self):
        import seed_demo
        for name, keys in core_roles.CORE_ROLES.items():
            assert set(keys) <= set(seed_demo.ALL_PERMISSION_KEYS), name


SPEC = {'pytest_core_a': ['batch'], 'pytest_core_b': []}


@pytest.fixture
def clean_spec_roles(app):
    from models import db, Role, RolePermission, UserRoles

    def _clean():
        with app.app_context():
            for name in SPEC:
                role = Role.query.filter_by(name=name).first()
                if role:
                    RolePermission.query.filter_by(role_id=role.id).delete()
                    UserRoles.query.filter_by(role_id=role.id).delete()
                    db.session.delete(role)
            db.session.commit()
    _clean()
    yield
    _clean()


def _keys(app, name):
    from models import Role
    with app.app_context():
        role = Role.query.filter_by(name=name).first()
        return None if role is None else sorted(p.key for p in role.permissions)


class TestSeedCoreRoles:

    def test_creates_missing_roles_with_their_keys(self, app, clean_spec_roles):
        with app.app_context():
            core_roles.seed_core_roles(SPEC)
        assert _keys(app, 'pytest_core_a') == ['batch']
        assert _keys(app, 'pytest_core_b') == []

    def test_is_idempotent(self, app, clean_spec_roles):
        from models import Role
        with app.app_context():
            core_roles.seed_core_roles(SPEC)
            core_roles.seed_core_roles(SPEC)
            assert Role.query.filter_by(name='pytest_core_a').count() == 1
        assert _keys(app, 'pytest_core_a') == ['batch']

    def test_never_overwrites_an_existing_role(self, app, clean_spec_roles):
        """Admins may edit core roles; a restart must not undo that."""
        from models import db, Role, Permission
        with app.app_context():
            role = Role(name='pytest_core_a')
            perm = Permission.query.filter_by(key='sampling').first() or Permission(key='sampling')
            role.permissions.append(perm)
            db.session.add(role)
            db.session.commit()
            core_roles.seed_core_roles(SPEC)
        assert _keys(app, 'pytest_core_a') == ['sampling']

    def test_seeding_emits_no_sqlalchemy_warning(self, app, clean_spec_roles):
        """Attaching permissions to a role not yet in the session made the next
        Permission query autoflush and raise SAWarning ('not in session')."""
        import warnings
        from sqlalchemy.exc import SAWarning
        spec = {'pytest_core_a': ['batch', 'sampling', 'pid'], 'pytest_core_b': ['batch']}
        with app.app_context(), warnings.catch_warnings():
            warnings.simplefilter('error', SAWarning)
            core_roles.seed_core_roles(spec)
        assert _keys(app, 'pytest_core_a') == ['batch', 'pid', 'sampling']
        assert _keys(app, 'pytest_core_b') == ['batch']

    def test_create_app_seeds_every_core_role(self, app):
        from models import Role
        with app.app_context():
            names = {r.name for r in Role.query.all()}
        assert set(core_roles.CORE_ROLES) <= names


def test_all_permission_keys_match_the_demo_seed():
    import seed_demo
    assert core_roles.ALL_PERMISSION_KEYS == seed_demo.ALL_PERMISSION_KEYS


class TestDemoUsersOnCoreRoles:
    """E02-S4: demo users move onto core roles; the old roles stay in the seed."""

    def _roles(self, username):
        import seed_demo
        return next(roles for u, _, roles, _ in seed_demo.USERS if u == username)

    def test_user_admin_is_super_user_and_keeps_admin_all(self):
        assert self._roles('User_Admin') == ['Admin-All', core_roles.SUPER_USER]

    def test_prod_manager_is_supervisor(self):
        assert self._roles('prod.manager') == ['Supervisor']

    def test_operator_is_operator(self):
        assert self._roles('operator') == ['Operator']

    def test_old_roles_are_still_seeded(self):
        import seed_demo
        assert 'Production Manager' in seed_demo.ROLES and 'Operator' in seed_demo.ROLES

    def test_seed_roles_creates_core_roles(self, app, monkeypatch):
        import seed_demo
        from models import Role
        monkeypatch.setattr(seed_demo, 'changes', [])
        with app.app_context():
            seed_demo.seed_roles()
            names = {r.name for r in Role.query.all()}
        assert set(core_roles.CORE_ROLES) <= names


class TestGetRoleByName:
    """E02-S5: role-management.html's Edit button calls GET /get-role/<name>; it was never registered."""

    def test_returns_name_and_permission_keys(self, app, client):
        from tests._auth import login_as, TEST_ROLE
        login_as(app, client, perms=('role-management', 'batch'))
        try:
            resp = client.get(f'/get-role/{TEST_ROLE}')
            assert resp.status_code == 200
            body = resp.get_json()
            assert body['name'] == TEST_ROLE
            assert sorted(p['key'] for p in body['permissions']) == ['batch', 'role-management']
        finally:
            client.post('/logoutUser', content_type='application/json')

    def test_unknown_role_is_404(self, app, client):
        from tests._auth import login_as
        login_as(app, client, perms=('role-management',))
        try:
            assert client.get('/get-role/pytest-no-such-role').status_code == 404
        finally:
            client.post('/logoutUser', content_type='application/json')
