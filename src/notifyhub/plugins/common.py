import inspect
import os
from contextlib import nullcontext

from ..plugin_pool_context import bind_plugin_context, current_plugin_id


# 元素保持 (plugin_id, desc, func) 三元组，兼容旧读取方式
_after_setup_hooks = []
# 与 _after_setup_hooks 一一对应：注册时所处的插件上下文（共享池加载期间绑定），未知为 None
_after_setup_owners = []


def after_setup(plugin_id, desc=""):
    def decorator(func):
        _after_setup_hooks.append((plugin_id, desc, func))
        _after_setup_owners.append(current_plugin_id.get())
        return func

    return decorator


def _iter_hooks():
    for index, (hook_plugin_id, desc, func) in enumerate(list(_after_setup_hooks)):
        owner = _after_setup_owners[index] if index < len(_after_setup_owners) else None
        yield hook_plugin_id, desc, func, owner


async def run_after_setup_hooks(logger, plugin_id=None, *, plugin_aliases=None):
    """执行 after_setup 钩子。

    - 未指定 plugin_id / plugin_aliases：保持原行为执行全部钩子（单插件 Worker 与主进程），
      仅在注册归属或 PLUGIN_ID 已知时绑定上下文；
    - 指定时：仅执行归属于该插件的钩子，确保共享池中激活插件 A 不会误触发插件 B。
      归属优先按注册时绑定的加载上下文判断，其次按钩子声明的 plugin_id 判断。
    """
    legacy_call = plugin_id is None and plugin_aliases is None
    aliases = set(plugin_aliases or ())
    if plugin_id is not None:
        aliases.add(plugin_id)
    for hook_plugin_id, desc, func, owner in _iter_hooks():
        if legacy_call:
            # 旧版全量调用：仅在注册时有明确归属或进程设置了 PLUGIN_ID 时绑定，
            # 否则保持原上下文（不改变历史 system:<func> 任务 ID）
            bound_id = owner or os.environ.get("PLUGIN_ID") or None
        else:
            belongs = owner in aliases if owner is not None else hook_plugin_id in aliases
            if not belongs:
                continue
            bound_id = plugin_id if plugin_id is not None else (owner or hook_plugin_id)
        try:
            with bind_plugin_context(bound_id) if bound_id else nullcontext():
                result = func()
                if inspect.isawaitable(result):
                    await result
            logger.info("plugin initialized: %s %s", hook_plugin_id, desc)
        except Exception:
            logger.exception("plugin initialization failed: %s %s", hook_plugin_id, desc)
