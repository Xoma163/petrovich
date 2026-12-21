from django.apps import AppConfig


class MediaCommandConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.commands.media_command"
    verbose_name = "Команды медиа"

    def ready(self):
        from apps.commands.media_command import signals  # noqa: F401
