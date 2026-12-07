"""Core role set (E02).

Roles reuse the existing roles / permissions tables. Operator and Supervisor carry
exactly today's demo keys (seed_demo.ROLES 'Operator' and 'Production Manager'),
so moving users onto them keeps their access. The seed only creates missing roles
and never edits an existing one: administrators may change core roles at runtime.
"""
from models import db, Role, Permission

SUPER_USER = 'Super User'   # fixed name: passes every permission check, cannot be removed

# Every permission key a route or the sidebar checks (same list as seed_demo.ALL_PERMISSION_KEYS)
ALL_PERMISSION_KEYS = [
    "manufacturing-orders", "order-management", "workflow-overview",
    "batch", "process-instructions", "sampling", "equipment", "equipment-overview",
    "pid", "3d-view", "design-space-definition", "design-space-representation",
    "product-analytics", "process-qbd-analytics", "plant-configuration",
    "process-configuration", "workflow-management", "user-management",
    "role-management", "data-tree", "audit-view", "aas_export",
]


def is_super_user(user):
    """True when ``user`` holds the fixed Super User role."""
    return any(getattr(r, 'name', None) == SUPER_USER for r in (getattr(user, 'roles', None) or []))


def user_permission_keys(user):
    """Permission keys of the user's roles; the super user gets every key."""
    if is_super_user(user):
        return set(ALL_PERMISSION_KEYS) | {p.key for p in Permission.query.all()}
    return {perm.key for role in user.roles for perm in role.permissions}

CORE_ROLES = {
    'Guest': [],   # home page only
    'Operator': ['workflow-overview', 'process-instructions', 'pid',
                 'design-space-representation', 'data-tree'],
    'Supervisor': ['manufacturing-orders', 'order-management', 'workflow-overview', 'data-tree'],
    'System Administrator': ['user-management', 'role-management', 'plant-configuration',
                             'process-configuration', 'audit-view'],
    SUPER_USER: [],   # needs no keys: permission checks pass it by name
}


def seed_core_roles(spec=None, commit=True):
    """Create each role of ``spec`` (default CORE_ROLES) that does not exist yet. Idempotent."""
    spec = CORE_ROLES if spec is None else spec
    created = False
    for name, keys in spec.items():
        if Role.query.filter_by(name=name).first():
            continue
        role = Role(name=name)
        db.session.add(role)   # in the session before permissions attach, so autoflush can save the links
        for key in keys:
            perm = Permission.query.filter_by(key=key).first()
            if not perm:
                perm = Permission(key=key)
                db.session.add(perm)
                db.session.flush()
            role.permissions.append(perm)
        created = True
    if created:
        db.session.commit() if commit else db.session.flush()


def refuse_super_user_change(attempt):
    """Audit a refused change to the fixed Super User role and answer 403 (E02-S3)."""
    from flask import jsonify
    from audit_trail import log_audit
    log_audit(
        action_type='SYSTEM',
        record_type='ROLE',
        record_id=SUPER_USER,
        new_value=attempt,
        change_reason=f'Refused: {attempt}. The Super User role is fixed.',
    )
    return jsonify({'message': f'The {SUPER_USER} role is fixed: {attempt} is not allowed.'}), 403
