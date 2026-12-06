import logging

from django.apps import AppConfig

logger = logging.getLogger(__name__)


class CoreConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.core"
    label = "core"

    def ready(self):
        """Say once, at boot, what the security-relevant switches are set to.

        ⚠ Exists because "is MFA compulsory on this deployment?" has now been
        asked twice and could only be answered by reading the source and
        guessing at the environment. A container that behaves unexpectedly
        should be able to tell you why from its own logs.
        """
        from django.conf import settings

        from apps.core.version import display_version

        logger.info(
            "BokyDojo %s starting | MFA enforcement: %s | debug: %s",
            display_version(),
            "ON — privileged roles must enrol"
            if getattr(settings, "MFA_ENFORCEMENT_ENABLED", False)
            else "OFF — optional, never required",
            getattr(settings, "DEBUG", False),
        )

        from django.db.models.signals import post_delete, post_save

        from apps.core.cache_utils import bump_setting_version
        from apps.core.models import Setting

        def _invalidate_setting(sender, instance, **kwargs):
            bump_setting_version(getattr(instance, "organization_id", None))

        post_save.connect(_invalidate_setting, sender=Setting, weak=False)
        post_delete.connect(_invalidate_setting, sender=Setting, weak=False)
