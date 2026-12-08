import ast
import importlib
import os
import sys
from asyncio import gather
from contextlib import suppress
from logging import getLogger
from pkgutil import iter_modules

from anyio import Path

SYSTEM_MODULES = {"reload", "cache_manager", "id_mapper"}
persist_blacklist = set()
persist_whitelist = set()
_logger = getLogger("AHA")


def _load_priority(path: str):
    try:
        with open(path, "rb") as f:
            body = ast.parse(f.read()).body
        return int(
            ast.literal_eval(
                next(
                    n.value
                    for n in body
                    if isinstance(n, ast.Assign) and any(getattr(t, "id", "") == "__aha_priority__" for t in n.targets)
                )
            )
        )
    except OSError, SyntaxError, ValueError, TypeError, StopIteration:
        return 0


async def disable_modules(*mods: str):
    tasks = []
    for root in __path__:
        root = Path(root)
        for mod in mods:
            tasks.extend(
                (
                    (root / mod).rename(root / f"DISABLED{mod}"),
                    (root / f"{mod}.py").rename(root / f"DISABLED{mod}.py"),
                )
            )
    with suppress(OSError):
        await gather(*tasks)


async def enable_modules(*mods: str):
    tasks = []
    for root in __path__:
        root = Path(root)
        for mod in mods:
            tasks.extend(
                (
                    (root / f"DISABLED{mod}").rename(root / mod),
                    (root / f"DISABLED{mod}.py").rename(root / f"{mod}.py"),
                )
            )
    with suppress(OSError):
        await gather(*tasks)


async def init_load_mod(exclude: set = None):
    """
    Args:
        exclude: 与 `__name__` 的相对模块名。
    """
    from core.i18n import _, load_locales

    _checked_paths = set()
    modules = {}

    if exclude:
        exclude.update(persist_blacklist)
    else:
        exclude = persist_blacklist

    for finder, module_name, is_pkg in iter_modules(__path__):
        if (
            module_name.startswith("DISABLED")
            or module_name in exclude
            or persist_whitelist
            and module_name not in persist_whitelist
            or (f"{__name__}.{module_name}") in globals()
        ):
            continue
        if (module_path := os.path.join(finder.path, module_name if is_pkg else f"{module_name}.py")) in _checked_paths:
            continue

        _checked_paths.add(module_path)
        modules[f"{__name__}.{module_name}"] = (
            module_name,
            _load_priority(os.path.join(module_path, "__init__.py") if is_pkg else module_path),
        )

    await load_locales(*modules)

    _logger.info(_("module.import"))
    loaded = 0
    for mod, (shorter, __) in sorted(modules.items(), key=lambda kv: (-kv[1][1], kv[0])):
        try:
            globals()[mod] = importlib.import_module(mod)
            loaded += 1
        except Exception:
            _logger.warning(_("module.import.error") % shorter, exc_info=True)
    # _logger.info(_("module.import.done") % loaded)


async def reload_modules(disable: set[str] = None):
    from core.cache import clear_all_cache
    from core.config import cfg
    from core.expr import redirect_extractors, unregister_module_fields
    from core.i18n import _, load_locales
    from core.dispatcher import clear_handlers, process_clean, process_start
    from services.apscheduler import sched
    from services.data_store import clean_data_store
    from utils.misc import uninstall_module

    clear_handlers()
    await process_clean()
    await sched.reset_temp_sched()
    await clean_data_store()
    unregister_module_fields()
    clear_all_cache()
    await cfg.reload_and_save()

    # 重载 Python 模块
    current_module_prefix = f"{__name__}."
    modules = []
    root_module_names = set()
    root_module_shorter_names = set()
    exclueded = set()
    for modname in tuple(sys.modules):
        if not modname.startswith(current_module_prefix) or ".database" in modname:
            continue

        aha_mod = modname if (pos := modname.find(".", modname.find(".") + 1)) == -1 else modname[:pos]
        shorter_mod = aha_mod[8:]

        # 排除模块
        if disable and shorter_mod in disable:
            if shorter_mod not in exclueded:
                # 重命名文件
                mod_path = Path(sys.modules[aha_mod].__file__.replace(f"{os.sep}__init__.py", ""))
                try:
                    await mod_path.rename(mod_path.parent / f"DISABLED{mod_path.name}")
                except OSError:
                    _logger.error(_("module.disable.error") % shorter_mod, exc_info=True)

                exclueded.add(shorter_mod)
                uninstall_module(aha_mod)
                globals()[aha_mod] = None
            continue

        modules.append(sys.modules[modname])
        root_module_names.add(aha_mod)
        root_module_shorter_names.add(shorter_mod)

    await load_locales(*root_module_names)

    # 先子模块后父包，同级按加载优先级降序
    modules.sort(key=lambda m: (-m.__name__.count("."), -_load_priority(m.__file__), m.__name__))
    _logger.info(_("module.reload"))
    for module in modules:
        try:
            importlib.reload(module)
        except Exception:
            _logger.error(_("module.import.error") % module.__name__, exc_info=True)
    redirect_extractors()
    await process_start()

    _logger.info(_("module.reload.done") % len(root_module_names))
    await init_load_mod(exclude=root_module_shorter_names)


async def load_modules(*modules: str):
    """自动启用模块"""
    from core.i18n import _, load_locales

    await load_locales(*(full_names := [f"{__name__}.{mod}" for mod in modules]))
    loaded = []
    for i, mod in enumerate(full_names):
        for root in __path__:
            with suppress(OSError):
                await ((root := Path(root)) / f"DISABLED{modules[i]}").rename(root / modules[i])
            with suppress(OSError):
                await (root / f"DISABLED{modules[i]}.py").rename(root / f"{modules[i]}.py")
        try:
            globals()[mod] = importlib.import_module(mod)
            loaded.append(modules[i])
        except Exception:
            _logger.warning(_("module.import.error") % mod, exc_info=True)
    _logger.info(_("module.import.done.with_names") % " ".join(loaded))
    return loaded
