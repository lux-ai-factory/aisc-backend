"""The test stamp: a new evaluation records the latest AI card version and the revision its card is at.

A pre_save receiver, so that the upstream evaluation route and model stay as they
are. It runs inside save(); the async route's asave() runs
save() in a worker thread, so the sync helper works in both. The version is
read on the database the evaluation is saved to (`using`), which is its
project's own.
"""
from django.db.models.signals import pre_save
from django.dispatch import receiver

from aisc_backend.models.evaluation import Evaluation
from aisc_backend.repositories.system_version_repository import latest_card_state_sync


@receiver(pre_save, sender=Evaluation, dispatch_uid="aisc_evaluation_system_stamp")
def stamp_the_latest_system_version(sender, instance, raw=False, **kwargs):
    """A new evaluation records the card state (version, revision) that is the latest when it starts; it is
    never restamped."""
    if raw or not instance._state.adding or instance.system_id is not None or instance.project_id is None:
        return
    state = latest_card_state_sync(instance.project.platform_project_id, using=kwargs.get("using"))
    if state is not None:
        instance.system_id, instance.card_revision = state
