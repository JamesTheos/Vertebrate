"""Core role set (E02).

Roles reuse the existing roles / permissions tables. Operator and Supervisor carry
exactly today's demo keys (seed_demo.ROLES 'Operator' and 'Production Manager'),
so moving users onto them keeps their access. The seed only creates missing roles
and never edits an existing one: administrators may change core roles at runtime.
"""
from models import db, Role, Permission

SUPER_USER = 'Super User'   # fixed name: passes every permission check, cannot be removed

CORE_ROLES = {
    'Guest': [],   # home page only
    'Operator': ['workflow-overview', 'process-instructions', 'pid',
                 'design-space-representation', 'data-tree'],
    'Supervisor': ['manufacturing-orders', 'order-management', 'workflow-overview', 'data-tree'],
    'System Administrator': ['user-management', 'role-management', 'plant-configuration',
                             'process-configuration', 'audit-view'],
    SUPER_USER: [],   # needs no keys: permission checks pass it by name
}


def seed_core_roles(spec=None):
    """Create each role of ``spec`` (default CORE_ROLES) that does not exist yet. Idempotent."""
    spec = CORE_ROLES if spec is None else spec
    created = False
    for name, keys in spec.items():
        if Role.query.filter_by(name=name).first():
            continue
        role = Role(name=name)
        for key in keys:
            perm = Permission.query.filter_by(key=key).first()
            if not perm:
                perm = Permission(key=key)
                db.session.add(perm)
                db.session.flush()
            role.permissions.append(perm)
        db.session.add(role)
        created = True
    if created:
        db.session.commit()
