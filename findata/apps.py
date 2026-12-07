from django.apps import AppConfig


class FinDataConfig(AppConfig):
    name = "findata"
    verbose_name = "FinData"
    default_auto_field = "django.db.models.BigAutoField"

    def ready(self):
        from django.contrib.auth.signals import user_logged_out

        from .transform.state import registry

        # Transform: a user who logs out leaves no data behind in memory.
        user_logged_out.connect(registry.forget_on_logout, dispatch_uid="transform_data_logout")
