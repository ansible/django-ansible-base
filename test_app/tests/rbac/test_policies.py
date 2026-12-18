import pytest
from django.contrib.auth.models import AnonymousUser
from django.test import override_settings

from ansible_base.rbac.policies import can_change_user, check_can_remove_assignment, visible_users
from test_app.models import User


@pytest.mark.django_db
def test_org_admin_can_not_change_superuser(org_admin_rd, organization):
    org_admin = User.objects.create(username='org-admin')
    org_admin_rd.give_permission(org_admin, organization)

    admin = User.objects.create(username='new-superuser', is_superuser=True)
    assert not can_change_user(org_admin, admin)


@pytest.mark.django_db
def test_unrelated_can_not_change_user():
    alice = User.objects.create(username='alice')
    bob = User.objects.create(username='bob')

    for first, second in [(alice, bob), (bob, alice)]:
        assert not can_change_user(first, second)


@pytest.mark.django_db
def test_superuser_can_change_new_user(admin_user):
    alice = User.objects.create(username='alice')
    assert can_change_user(admin_user, alice)


@pytest.mark.django_db
def test_user_can_manage_themselves():
    """Default can_self_edit=True allows self-edit."""
    alice = User.objects.create(username='alice')
    assert can_change_user(alice, alice)


@pytest.mark.django_db
def test_user_cannot_manage_themselves_when_self_edit_disabled():
    """can_self_edit=False blocks self-edit when ALLOW_USER_EMAIL_SELF_EDIT is off (default)."""
    alice = User.objects.create(username='alice')
    assert not can_change_user(alice, alice, can_self_edit=False)


@pytest.mark.django_db
@override_settings(ALLOW_USER_EMAIL_SELF_EDIT=True)
def test_self_edit_setting_overrides_can_self_edit_false():
    """ALLOW_USER_EMAIL_SELF_EDIT=True allows self-edit even when can_self_edit=False."""
    alice = User.objects.create(username='alice')
    assert can_change_user(alice, alice, can_self_edit=False)


@pytest.mark.django_db
def test_superuser_can_manage_themselves_even_when_self_edit_disabled(admin_user):
    assert can_change_user(admin_user, admin_user, can_self_edit=False)


@pytest.mark.django_db
def test_org_admin_can_manage_themselves_when_self_edit_disabled(org_admin_rd, organization):
    alice = User.objects.create(username='alice')
    org_admin_rd.give_permission(alice, organization)
    assert can_change_user(alice, alice, can_self_edit=False)


@pytest.mark.django_db
def test_org_member_cannot_manage_themselves_when_self_edit_disabled(org_member_rd, organization):
    alice = User.objects.create(username='alice')
    org_member_rd.give_permission(alice, organization)
    assert not can_change_user(alice, alice, can_self_edit=False)


@pytest.mark.django_db
@override_settings(ALLOW_USER_EMAIL_SELF_EDIT=True)
def test_org_member_can_self_edit_when_setting_enabled(org_member_rd, organization):
    """With ALLOW_USER_EMAIL_SELF_EDIT=True, even can_self_edit=False is overridden."""
    alice = User.objects.create(username='alice')
    org_member_rd.give_permission(alice, organization)
    assert can_change_user(alice, alice)
    assert can_change_user(alice, alice, can_self_edit=False)


@pytest.mark.django_db
@override_settings(ALLOW_USER_EMAIL_SELF_EDIT=True)
def test_setting_does_not_affect_other_user_changes():
    """ALLOW_USER_EMAIL_SELF_EDIT only controls self-edit, not editing other users."""
    alice = User.objects.create(username='alice')
    bob = User.objects.create(username='bob')
    assert not can_change_user(alice, bob)


@pytest.mark.django_db
@override_settings(ALLOW_USER_EMAIL_SELF_EDIT=True, MANAGE_ORGANIZATION_AUTH=False)
def test_self_edit_setting_requires_manage_org_auth():
    """ALLOW_USER_EMAIL_SELF_EDIT should not bypass the MANAGE_ORGANIZATION_AUTH gate
    for the opt-in self_edit_setting path (can_self_edit=False), e.g. email/username."""
    alice = User.objects.create(username='alice')
    assert not can_change_user(alice, alice, can_self_edit=False)


@pytest.mark.django_db
@override_settings(MANAGE_ORGANIZATION_AUTH=False)
def test_unconditional_self_edit_bypasses_manage_org_auth_gate():
    """Unconditional self-edit (can_self_edit=True, the default) must work regardless
    of MANAGE_ORGANIZATION_AUTH: a normal user must always be able to manage their own
    record (e.g. change their own password)."""
    alice = User.objects.create(username='alice')
    assert can_change_user(alice, alice)


@pytest.mark.django_db
@override_settings(MANAGE_ORGANIZATION_AUTH=False)
def test_email_self_edit_setting_does_not_cross_wire_into_other_self_edit_settings():
    """ALLOW_USER_EMAIL_SELF_EDIT must not cross-wire into an unrelated opt-in
    self_edit_setting name."""
    with override_settings(ALLOW_USER_EMAIL_SELF_EDIT=True):
        alice = User.objects.create(username='alice')
        assert not can_change_user(alice, alice, can_self_edit=False, self_edit_setting='ALLOW_USER_SOME_OTHER_FIELD_SELF_EDIT')


@pytest.mark.django_db
@override_settings(MANAGE_ORGANIZATION_AUTH=False)
def test_org_admin_cannot_change_email_when_manage_org_auth_disabled(org_admin_rd, org_member_rd, organization):
    """Org admins cannot change others' email (nor their own, via the admin-only
    self_edit_setting path) when MANAGE_ORGANIZATION_AUTH is off. Unconditional
    self-edit (can_self_edit=True, the default) is unaffected by this setting."""
    org_admin = User.objects.create(username='org-admin')
    member = User.objects.create(username='member')
    org_admin_rd.give_permission(org_admin, organization)
    org_member_rd.give_permission(member, organization)
    assert not can_change_user(org_admin, org_admin, can_self_edit=False)
    assert not can_change_user(org_admin, member, can_self_edit=False)
    assert can_change_user(org_admin, org_admin)
    assert not can_change_user(org_admin, member)


@pytest.mark.django_db
@override_settings(MANAGE_ORGANIZATION_AUTH=False)
def test_unconditional_self_edit_false_blocks_self_edit_when_manage_org_auth_disabled():
    """unconditional_self_edit=False restores the pre-fix behavior for
    callers (e.g. check_can_remove_assignment) that must not pick up the new
    unconditional self-edit bypass: can_self_edit=True alone is not enough
    once MANAGE_ORGANIZATION_AUTH is disabled."""
    alice = User.objects.create(username='alice')
    assert not can_change_user(alice, alice, unconditional_self_edit=False)


@pytest.mark.django_db
def test_unconditional_self_edit_false_allows_self_edit_when_manage_org_auth_enabled():
    """With unconditional_self_edit=False, self-edit still works once
    MANAGE_ORGANIZATION_AUTH is enabled (its registered default) -- this is the
    exact pre-fix behavior that check_can_remove_assignment must keep."""
    alice = User.objects.create(username='alice')
    assert can_change_user(alice, alice, unconditional_self_edit=False)


@pytest.mark.django_db
def test_none_request_user_returns_false():
    alice = User.objects.create(username='alice')
    assert not can_change_user(None, alice)


@pytest.mark.django_db
def test_none_target_user_returns_false():
    alice = User.objects.create(username='alice')
    assert not can_change_user(alice, None)


def test_both_none_returns_false():
    assert not can_change_user(None, None)


@pytest.mark.django_db
@override_settings(MANAGE_ORGANIZATION_AUTH=False)
def test_non_superuser_cannot_change_user_when_manage_org_auth_disabled():
    alice = User.objects.create(username='alice')
    bob = User.objects.create(username='bob')
    assert not can_change_user(alice, bob)
    assert can_change_user(alice, alice)
    assert not can_change_user(alice, alice, can_self_edit=False)


@pytest.mark.django_db
@override_settings(MANAGE_ORGANIZATION_AUTH=False)
def test_superuser_can_still_change_user_when_manage_org_auth_disabled(admin_user):
    alice = User.objects.create(username='alice')
    assert can_change_user(admin_user, alice)
    assert can_change_user(admin_user, admin_user)


@pytest.mark.django_db
def test_update_fields_bypass_vector(org_member_rd, organization):
    """Partial save(update_fields=['first_name']) followed by full save must still enforce email policy."""
    from crum import impersonate
    from rest_framework.exceptions import ValidationError

    unprivileged = User.objects.create(username='unprivileged-user')

    target = User.objects.create(username='target-user', email='original@example.com')
    org_member_rd.give_permission(target, organization)

    with impersonate(unprivileged):
        target.first_name = 'Updated'
        target.save(update_fields=['first_name'])

        target.email = 'hacked@example.com'
        with pytest.raises(ValidationError):
            target.save()

    target.refresh_from_db()
    assert target.email == 'original@example.com'
    assert target.first_name == 'Updated'


@pytest.mark.django_db
def test_deferred_only_load_enforces_email_policy(org_member_rd, organization):
    """User loaded via .only('id') must still enforce email policy."""
    from crum import impersonate
    from rest_framework.exceptions import ValidationError

    member = User.objects.create(username='deferred-member', email='original@example.com')
    org_member_rd.give_permission(member, organization)

    deferred = User.objects.only('id', 'username').get(pk=member.pk)
    with impersonate(deferred):
        deferred.email = 'hacked@example.com'
        with pytest.raises(ValidationError):
            deferred.save()

    member.refresh_from_db()
    assert member.email == 'original@example.com'


@pytest.mark.django_db
@override_settings(MANAGE_ORGANIZATION_AUTH=False)
def test_user_cannot_remove_own_role_assignment_when_manage_org_auth_disabled(org_member_rd, organization):
    """check_can_remove_assignment calls can_change_user with
    unconditional_self_edit=False: self-role-removal is an unrelated RBAC
    control from this self-edit fix, so it keeps its pre-existing,
    MANAGE_ORGANIZATION_AUTH-gated behavior rather than picking up the new
    unconditional self-edit bypass -- see test_remove_object_assignment_yourself
    in test_assignment_permissions.py for the MANAGE_ORGANIZATION_AUTH=True case."""
    from rest_framework.exceptions import PermissionDenied

    alice = User.objects.create(username='alice')
    assignment = org_member_rd.give_permission(alice, organization)

    # Sanity check: alice has no change permission on the organization itself,
    # so this is solely exercising the self-edit path.
    assert not alice.has_obj_perm(organization, 'change')

    with pytest.raises(PermissionDenied):
        check_can_remove_assignment(alice, assignment)


@pytest.mark.django_db
@override_settings(MANAGE_ORGANIZATION_AUTH=False)
def test_user_cannot_remove_others_role_assignment_when_manage_org_auth_disabled(org_member_rd, organization):
    """The self-edit fix must not extend to removing someone else's assignment."""
    from rest_framework.exceptions import PermissionDenied

    alice = User.objects.create(username='alice')
    bob = User.objects.create(username='bob')
    assignment = org_member_rd.give_permission(bob, organization)

    with pytest.raises(PermissionDenied):
        check_can_remove_assignment(alice, assignment)


@pytest.mark.django_db
def test_visible_users_anonymous_user():
    User.objects.create(username='alice')
    User.objects.create(username='bob', is_superuser=True)

    qs = visible_users(AnonymousUser())
    assert not qs.exists()
