from django.contrib import admin

from apps.commands.media_command.models import VideoCache
from apps.shared.mixins import TimeStampAdminMixin


@admin.register(VideoCache)
class VideoCacheAdmin(TimeStampAdminMixin):
    list_display = (
        "service",
        "kind",
        "video_id",
        "variant",
        "filename",
        "source_url",
        "size_bytes",
        "hits",
        "expires",
    )
    list_filter = ("service", "kind")
    readonly_fields = ("kind", "service", "variant", "size_bytes", "hits", "metadata")
    ordering = ("-created_at",)

    @admin.display(description="Истекает")
    def expires(self, obj):
        return obj.expires_at

    def get_readonly_fields(self, request, obj=None):
        if obj and obj.kind == VideoCache.Kind.PRIVATE:
            return [field.name for field in obj._meta.fields]
        return super().get_readonly_fields(request, obj)
