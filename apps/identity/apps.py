from django.apps import AppConfig


class IdentityConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.identity"
    label = "identity"

    def ready(self) -> None:
        from django.db.models.signals import post_delete, post_save

        from apps.core.cache_utils import (
            active_policies_key,
            actor_roles_key,
            dojo_tz_key,
            invalidate_key,
            org_meta_key,
        )

        from .models import ConsentPolicy, Dojo, Organization, RoleAssignment

        def _invalidate_role(sender, instance, **kwargs):
            invalidate_key(actor_roles_key(instance.person_id))

        def _invalidate_dojo(sender, instance, **kwargs):
            invalidate_key(dojo_tz_key(instance.pk))

        def _invalidate_org(sender, instance, **kwargs):
            invalidate_key(org_meta_key(instance.pk))

        def _invalidate_policy(sender, instance, **kwargs):
            invalidate_key(active_policies_key(instance.organization_id))

        post_save.connect(_invalidate_role, sender=RoleAssignment, weak=False)
        post_delete.connect(_invalidate_role, sender=RoleAssignment, weak=False)
        post_save.connect(_invalidate_dojo, sender=Dojo, weak=False)
        post_delete.connect(_invalidate_dojo, sender=Dojo, weak=False)
        post_save.connect(_invalidate_org, sender=Organization, weak=False)
        post_delete.connect(_invalidate_org, sender=Organization, weak=False)
        post_save.connect(_invalidate_policy, sender=ConsentPolicy, weak=False)
        post_delete.connect(_invalidate_policy, sender=ConsentPolicy, weak=False)
