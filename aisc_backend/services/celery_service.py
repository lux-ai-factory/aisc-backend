import json
import uuid
import logging

from celery import Celery
from celery.result import AsyncResult
from celery.states import SUCCESS

from aisc_plugin_interface import TaskProgress
from config.settings import CELERY_BROKER_URL, REDIS_BACKEND_URL, CELERY_APP_NAME

logger = logging.getLogger(__name__)

celery: Celery = Celery(
    CELERY_APP_NAME, broker=CELERY_BROKER_URL, backend=REDIS_BACKEND_URL
)

RUN_EVAL_TASK = "aisc_eval.dispatch.run_evaluation"
RUN_PLUGIN_TASK = "aisc_eval.celery_tasks.run_plugin"
LIST_MODELS_TASK = "aisc_eval.celery_tasks.list_models"
DERIVE_DATASHAPE_TASK = "aisc_eval.celery_tasks.derive_datashape"


async def run_evaluation(evaluation_uuid: uuid.UUID):
    run_evaluation_task_result = celery.send_task(RUN_EVAL_TASK, args=[evaluation_uuid])
    return run_evaluation_task_result


async def start_list_models(spec: dict) -> str:
    """Dispatch a model listing to the eval worker and return its task id.

    The backend cannot run a browser-backed adapter, so the adapter is listed on
    the worker (ADR 0009). The call does not wait: a cold adapter build takes
    minutes, so the caller returns a ``warming`` handle and the UI polls
    :func:`get_list_models_state` / :func:`get_list_models_result`.
    """
    async_result = celery.send_task(LIST_MODELS_TASK, args=[spec])
    return async_result.id


async def get_list_models_state(job_id: str) -> str:
    """The celery state of a listing task (mirrors ``get_evaluation_task_state``)."""
    from asgiref.sync import sync_to_async

    def _state() -> str:
        try:
            return str(AsyncResult(job_id, app=celery).state)
        except Exception:  # noqa: BLE001 - a broker hiccup must not fail the poll
            return "UNKNOWN"

    return await sync_to_async(_state)()


async def get_list_models_result(job_id: str) -> dict | None:
    """The listing task's result when it has succeeded, else ``None``."""
    from asgiref.sync import sync_to_async

    def _result() -> dict | None:
        try:
            result = AsyncResult(job_id, app=celery)
            return result.result if result.successful() else None
        except Exception:  # noqa: BLE001 - a broker hiccup must not fail the poll
            return None

    return await sync_to_async(_result)()


async def derive_datashape(spec: dict, timeout: float) -> dict | None:
    """Derive a remote data shape on the eval worker and wait for the result.

    The backend cannot run a plugin-shipped/remote adapter (its dependencies are
    on the worker), so it dispatches here and blocks up to ``timeout`` seconds
    (ADR 0012). Returns the task result dict, or ``None`` on a timeout/broker
    error. The task itself never raises: a failure is ``{"datashape": None,
    "error": ...}``.
    """
    from asgiref.sync import sync_to_async

    async_result = celery.send_task(DERIVE_DATASHAPE_TASK, args=[spec])

    def _wait() -> dict | None:
        try:
            result = AsyncResult(async_result.id, app=celery).get(
                timeout=timeout, propagate=False
            )
            return result if isinstance(result, dict) else None
        except Exception:  # noqa: BLE001 - a timeout/broker hiccup is not fatal
            return None

    return await sync_to_async(_wait)()


async def get_evaluation_tasks_status(task_pid: uuid.UUID) -> dict[str, TaskProgress]:
    evaluation_task = AsyncResult(str(task_pid), app=celery)

    # evaluation task spawns subtasks for each plugin and should complete immediately
    if (
        evaluation_task.state == SUCCESS
        and isinstance(evaluation_task.result, dict)
        and "evaluation_pid" in evaluation_task.result
    ):
        plugin_task_ids = evaluation_task.result.get("plugin_task_ids", [])

        plugin_statuses = {}
        for task_id in plugin_task_ids:
            task_result = AsyncResult(task_id, app=celery)
            if (
                task_result.state == "RUNNING"
                and isinstance(task_result.info, dict)
                and "plugin_name" in task_result.info
            ):
                plugin_statuses[task_result.info["plugin_name"]] = task_result.info

        return plugin_statuses

    return {}


async def get_evaluation_task_state(task_pid: uuid.UUID) -> str:
    """The celery state of one evaluation's run task (a stable string, plus
    'NO_TASK' when the evaluation was never dispatched)."""
    if task_pid is None:
        return "NO_TASK"
    try:
        result = AsyncResult(str(task_pid), app=celery)
        return str(result.state)
    except Exception:  # noqa: BLE001 - a broker hiccup must not fail the listing
        return "UNKNOWN"


def _revoke_task(task_id: str) -> None:
    try:
        celery.control.revoke(task_id, terminate=True, signal="SIGTERM")
    except Exception:  # noqa: BLE001 - a broker hiccup must not fail the stop
        logger.warning("revoke failed for task %s", task_id)


async def stop_evaluation(evaluation_pid: uuid.UUID, task_pid: uuid.UUID) -> list[str]:
    """Revoke every celery task of one evaluation run (the eval task plus all
    plugin subtasks), so nothing keeps running after the user stops it."""
    ids = [str(task_pid)]
    try:
        raw = celery.backend.client.get(f"eval_tasks:{evaluation_pid}")
        if raw:
            ids += list(json.loads(raw))
    except Exception:  # noqa: BLE001 - a broker hiccup must not fail the stop
        logger.warning("could not read plugin task ids for evaluation %s", evaluation_pid)
    for task_id in ids:
        _revoke_task(task_id)
    return ids

