from django.db import models, transaction
from django.dispatch import receiver

from apps.commands.media_command.models import VideoCache
from apps.shared.utils.video.video_cache import VideoFiles


@receiver(models.signals.post_delete, sender=VideoCache)
def delete_file_with_record(instance, **kwargs):  # noqa
    """
    Deletes file from filesystem
    when corresponding `MediaFile` object is deleted.
    """
    if instance.kind == VideoCache.Kind.PRIVATE:
        transaction.on_commit(
            VideoFiles(instance.service, instance.filename).delete, using=kwargs["using"], robust=True
        )
    elif instance.video:
        transaction.on_commit(lambda: instance.video.delete(save=False), using=kwargs["using"], robust=True)
