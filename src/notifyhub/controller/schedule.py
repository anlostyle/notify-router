import asyncio
import inspect
import os
import time

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.schedulers.base import STATE_PAUSED, STATE_RUNNING, STATE_STOPPED
from apscheduler.triggers.cron import CronTrigger
from .server import server
from ..plugin_pool_context import bind_plugin_context, current_plugin_id


_scheduler = BackgroundScheduler(timezone="Asia/Shanghai")


def _run(func, task_id, plugin_id=None):
    # 兼容只传 2 个参数的旧调用：从 task_id 前缀推导插件归属
    resolved_plugin_id = plugin_id or (str(task_id).split(":", 1)[0] if ":" in str(task_id) else None)
    with bind_plugin_context(resolved_plugin_id):
        store = server._store
        started = time.time()
        run_id = store.start_task_run(task_id) if store else None
        try:
            result = func()
            if inspect.isawaitable(result):
                asyncio.run(result)
        except Exception as exc:
            if store and run_id:
                store.finish_task_run(task_id, run_id, started, str(exc))
            raise
        if store and run_id:
            store.finish_task_run(task_id, run_id, started)


def register_cron_job(cron_expr, desc, func, random_delay_seconds=0):
    plugin_id = current_plugin_id.get() or os.environ.get("PLUGIN_ID") or "system"
    task_id = f"{plugin_id}:{getattr(func, '__name__', desc)}"
    if server._store:
        server._store.register_task(task_id, plugin_id, desc, "scheduled", cron_expr)
    return _scheduler.add_job(
        _run,
        CronTrigger.from_crontab(cron_expr, timezone="Asia/Shanghai"),
        args=[func, task_id],
        kwargs={"plugin_id": plugin_id},
        id=task_id,
        name=desc,
        replace_existing=True,
        jitter=max(0, int(random_delay_seconds or 0)),
        coalesce=True,
        max_instances=1,
    )


def start_scheduler():
    if _scheduler.state == STATE_STOPPED:
        _scheduler.start()
    elif _scheduler.state == STATE_PAUSED:
        _scheduler.resume()


def pause_scheduler():
    if _scheduler.state == STATE_RUNNING:
        _scheduler.pause()


def resume_scheduler():
    if _scheduler.state == STATE_PAUSED:
        _scheduler.resume()
    elif _scheduler.state == STATE_STOPPED:
        _scheduler.start()


def stop_scheduler():
    if _scheduler.state != STATE_STOPPED:
        _scheduler.shutdown(wait=False)


def _plugin_jobs(plugin_id):
    prefix = f"{plugin_id}:"
    return [job for job in _scheduler.get_jobs() if str(job.id).startswith(prefix)]


def registered_task_ids(plugin_id=None):
    if plugin_id is None:
        return [job.id for job in _scheduler.get_jobs()]
    return [job.id for job in _plugin_jobs(plugin_id)]


def pause_plugin_jobs(plugin_id):
    """仅暂停指定插件的定时任务，不影响同池其他插件。"""
    paused = []
    for job in _plugin_jobs(plugin_id):
        job.pause()
        paused.append(job.id)
    return paused


def resume_plugin_jobs(plugin_id):
    """仅恢复指定插件的定时任务。"""
    resumed = []
    for job in _plugin_jobs(plugin_id):
        job.resume()
        resumed.append(job.id)
    return resumed


def remove_plugin_jobs(plugin_id):
    """仅移除指定插件的定时任务。"""
    removed = []
    for job in _plugin_jobs(plugin_id):
        try:
            job.remove()
        except Exception:
            continue
        removed.append(job.id)
    return removed
