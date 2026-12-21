from datetime import timedelta

from django.db import models, transaction
from django.utils import timezone

from apps.shared.mixins import TimeStampModelMixin
from apps.shared.utils.video.video_cache import TTL, VideoFiles, VideoKey


class VideoCache(TimeStampModelMixin):
    class Kind(models.TextChoices):
        PUBLIC = "public", "Публичная ссылка"
        PRIVATE = "private", "Внутренний"

    PUBLIC_TTL = timedelta(days=30)

    kind = models.CharField(
        "Тип кэша", max_length=10, choices=Kind.choices, default=Kind.PUBLIC, db_default=Kind.PUBLIC
    )
    service = models.CharField("Сервис", max_length=32, blank=True, default="", db_default="")
    variant = models.CharField("Вариант", max_length=64, blank=True, default="", db_default="")
    metadata = models.JSONField("Метаданные", default=dict, db_default={}, blank=True)
    size_bytes = models.PositiveBigIntegerField("Размер, байт", null=True, blank=True)
    hits = models.PositiveBigIntegerField("Попадания", default=0, db_default=0)
    channel_id = models.CharField("ID канала", max_length=100)
    video_id = models.CharField("ID видео", max_length=100, null=True)
    filename = models.CharField("Название файла", max_length=1024)
    video = models.FileField("Видео", blank=True, upload_to="commands/media_command/video/", max_length=1024)
    source_url = models.URLField("Ссылка на источник", blank=True, max_length=1024)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["channel_id", "video_id"], condition=models.Q(kind="public"), name="unique_public_video"
            ),
            models.UniqueConstraint(
                fields=["service", "video_id", "variant"],
                condition=models.Q(kind="private"),
                name="unique_private_video",
            ),
        ]
        verbose_name = "Кэш видео"
        verbose_name_plural = "Кэши видео"

    def __str__(self):
        return self.filename

    @property
    def expires_at(self):
        return self.created_at + (TTL if self.kind == self.Kind.PRIVATE else self.PUBLIC_TTL)

    def register_hit(self):
        type(self).objects.filter(pk=self.pk).update(hits=models.F("hits") + 1)

    @classmethod
    def _private_entries(cls, key: VideoKey):
        return cls.objects.filter(
            kind=cls.Kind.PRIVATE, service=key.service, video_id=key.video_id, variant=key.variant
        )

    @classmethod
    def find_private(cls, key: VideoKey):
        return cls._private_entries(key).first()

    @classmethod
    def store_private(cls, key: VideoKey, filename: str, size: int, metadata: dict, previous_id: int | None):
        with transaction.atomic():
            # A stalled worker can outlive its Redis lease. Never delete a newer
            # generation: the unique constraint will reject the stale insert.
            if previous_id is not None:
                cls._private_entries(key).filter(pk=previous_id).delete()
            cls.objects.create(
                kind=cls.Kind.PRIVATE,
                service=key.service,
                video_id=key.video_id,
                variant=key.variant,
                filename=filename,
                size_bytes=size,
                metadata=metadata,
            )

    @classmethod
    def delete_expired(cls):
        now = timezone.now()
        cls.objects.filter(
            models.Q(kind=cls.Kind.PRIVATE, created_at__lte=now - TTL)
            | models.Q(kind=cls.Kind.PUBLIC, created_at__lte=now - cls.PUBLIC_TTL)
        ).delete()
        transaction.on_commit(cls._delete_orphans)

    @classmethod
    def _delete_orphans(cls):
        active = cls.objects.filter(kind=cls.Kind.PRIVATE).values_list("service", "filename")
        VideoFiles.delete_orphans(set(active))
