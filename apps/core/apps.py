from django.apps import AppConfig


class CoreConfig(AppConfig):
    name = "apps.core"
    label = "core"

    def ready(self):
        from apps.core.secrets import check_placeholder_secrets

        check_placeholder_secrets()
