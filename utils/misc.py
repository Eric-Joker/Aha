import os
import pickle
import re
import shlex
import sys
from array import array
from base64 import b64encode
from collections.abc import AsyncIterable, AsyncIterator, MutableSequence, MutableSet
from contextlib import suppress
from decimal import ROUND_HALF_UP, Decimal
from functools import wraps
from gc import collect
from logging import Logger
from multiprocessing import current_process
from time import time
from weakref import WeakValueDictionary

from aiofiles import open
from ssrjson import JSONEncodeError
from ssrjson import dumps_to_bytes as json_dumps

from models.exc import ExactlyOneTruthyValueError


def round_decimal(num: Decimal, digits=2):
    return num.quantize(Decimal(f'0.{"0" * digits}'), rounding=ROUND_HALF_UP).normalize()


def decimal2str(d):
    if len(parts := (formatted := format(d, "f")).split(".")) == 2:
        # 去除右侧的零和小数点
        parts[1] = parts[1].rstrip("0")
        return f"{parts[0]}.{parts[1]}" if parts[1] else parts[0]
    return formatted


def check_single_true(raise_exc=True, *args, **kwargs):
    """要求参数中恰好有一个值的布尔值为True。

    Args:
        raise_exc: 如果为True，则在条件不满足时抛出异常；否则返回False。
    """
    all_values = args + tuple(kwargs.values())
    if sum(bool(v) for v in all_values) == 1:
        return True

    if raise_exc:
        if args:
            error_msg = f"Expected exactly one truthy value, but got the values: [{', '.join(repr(v) for v in all_values)}]"
        else:
            error_msg = f"Expected exactly one truthy value, but got the keyword arguments: {', '.join(f"{k}={v!r}" for k, v in kwargs.items())}"
        raise ExactlyOneTruthyValueError(error_msg)
    return False


def is_one_instance_of_other(a, b):
    """是否其中有一方是另一方的类或其子类的实例"""
    return isinstance(a, b.__class__) or isinstance(b, a.__class__)


def uninstall_module(module_name):
    modnames = [modname for modname in list(sys.modules) if modname.startswith(f"{module_name}.")]
    modnames.sort(key=lambda name: name.count("."), reverse=True)
    for modname in modnames:
        del sys.modules[modname]


def commented2basic(obj):
    from ruamel.yaml.comments import CommentedMap, CommentedSeq

    if isinstance(obj, CommentedMap):
        return {k: commented2basic(v) for k, v in obj.items()}
    elif isinstance(obj, CommentedSeq):
        return [commented2basic(item) for item in obj]
    else:
        return obj


def make_exc_picklable(exc: BaseException, logger: Logger = None):
    if is_pickleable(exc):
        return exc

    exc_type = exc.__class__
    try:
        new_exc = exc_type(*exc.args)
    except Exception:
        if logger:
            logger.exception("", exc_info=exc)
        try:
            if not is_pickleable(new_exc := exc_type()):
                new_exc = Exception() if issubclass(exc_type, Exception) else BaseException()
        except Exception:
            new_exc = Exception() if issubclass(exc_type, Exception) else BaseException()

    # 复制所有可 pickle 的属性
    for attr_name in dir(exc):
        with suppress(AttributeError, TypeError):
            if attr_name.startswith("_") or not is_pickleable(attr_value := getattr(exc, attr_name)):
                continue
            setattr(new_exc, attr_name, attr_value)

    return new_exc


def is_pickleable(obj):
    try:
        pickle.dumps(obj)
        return True
    except pickle.PickleError, TypeError, AttributeError:
        return False


# region stream dumps json
def _try_dumps(obj):
    if obj is None:
        return b"null"
    elif isinstance(obj, bool):
        return b"true" if obj else b"false"
    try:
        return json_dumps(obj)
    except JSONEncodeError:
        return


async def stream_async_json(obj):
    if result := _try_dumps(obj):
        yield result
        return

    elif isinstance(obj, dict):
        if not obj:
            yield b"{}"
            return

        first, result, async_gen_items = True, bytearray(b"{"), []
        for key, value in obj.items():
            if json := _try_dumps(value):
                if not first:
                    result.append(44)  # ,
                first = False
                result.extend(json_dumps(key))
                result.append(58)  # :
                result.extend(json)
            else:
                async_gen_items.append((key, value))

        if async_gen_items:
            for key, value in async_gen_items:
                if not first:
                    result.append(44)  # ,
                result.extend(json_dumps(key))
                result.append(58)  # :
                yield result
                result = bytearray()

                async for chunk in stream_async_json(value):
                    yield chunk
                first = False
        else:
            yield result

        yield b"}"

    elif isinstance(obj, (list, tuple)):
        if not obj:
            yield b"[]"
            return

        first, result = True, bytearray(b"[")
        for value in obj:
            if json := _try_dumps(value):
                if not first:
                    result.append(44)  # ,
                result.extend(json)
            else:
                if first:
                    yield result
                    result = bytearray()
                elif result:
                    result.append(44)  # ,
                    yield result
                    result = bytearray()
                else:
                    yield b","
                async for chunk in stream_async_json(value):
                    yield chunk
            first = False
        if result:
            result.append(93)  # ]
            yield result
        else:
            yield b"]"

    elif isinstance(obj, AsyncIterable):
        yield b'"'
        async for chunk in obj:
            yield chunk
        yield b'"'

    else:
        yield json_dumps(obj)


# endregion
async def stream_base64(file) -> AsyncIterator[bytes]:
    """流式产出 base64:// 文本。"""
    async with open(file, "rb") as f:
        yield b"base64://"
        while data := await f.read(1_048_575):
            yield b64encode(data)


def slots_extend(slots, *items):
    if slots.__class__ is str:
        return (slots, *items)
    elif isinstance(slots, MutableSet):
        slots |= items
        return slots
    elif isinstance(slots, MutableSequence):
        slots.extend(i for i in items if i not in slots)
        return slots
    else:
        (slots := [s for s in slots if s not in items]).extend(items)
        return slots


class PerProcessSingletonMeta(type):
    """进程内单例元类。线程不安全。"""

    _instances = WeakValueDictionary()

    def __new__(mcs, name, bases, namespace):
        if slots := namespace.get("__slots__"):
            namespace["__slots__"] = slots_extend(slots, "__weakref__")
        return super().__new__(mcs, name, bases, namespace)

    def __call__(cls, *args, **kwargs):
        collect()
        if cls in cls._instances:
            return cls._instances[cls]
        cls._instances[cls] = instance = super().__call__(*args, **kwargs)
        return instance

    def __getattr__(cls, name: str):
        if name.startswith("_"):
            raise AttributeError(name)
        try:
            return getattr(cls._instances.get(cls), name)
        except AttributeError as e:
            from core.i18n import _

            raise RuntimeError(_("models.pre_proc_singleton_meta.getattr_error") % cls.__qualname__) from e


class SingletonMeta(PerProcessSingletonMeta):
    """仅主进程可创建单例的元类。线程不安全。"""

    def __call__(cls, *args, **kwargs):
        if current_process().name != "MainProcess":
            from core.i18n import _

            raise ImportError(
                f"Refusing to create class '{cls.__qualname__}' in a subprocess, as this may violate the singleton pattern."
            )
        return super().__call__(*args, **kwargs)


# region fuck cmd
if os.name == "nt":
    import asyncio
    import asyncio.subprocess

    import _winapi

    _original_CreateProcess = _winapi.CreateProcess
    VON_PATTERN = re.compile(r"/v:(?:on|off)", re.IGNORECASE)

    @wraps(_winapi.CreateProcess)
    def CreateProcess(application_name, command_line: str, *args):
        splited = command_line.partition("cmd.exe")
        if splited[1] and not any(VON_PATTERN.fullmatch(a) for a in shlex.split(splited[2], posix=False)):
            return _original_CreateProcess(application_name, f"{splited[0]}{splited[1]} /v:on{splited[2]}", *args)
        return _original_CreateProcess(application_name, command_line, *args)

    _winapi.CreateProcess = CreateProcess

    _original_create_subprocess_shell = asyncio.subprocess.create_subprocess_shell
    SET_PATTERN = re.compile(r'(?:^|\s+)set\s+(?:/.\s+)*(("?)[^=]++)=.+?(?:("?)|&|\||\)|>|<|$)', re.IGNORECASE)

    @wraps(asyncio.subprocess.create_subprocess_shell)
    async def create_subprocess_shell(cmd: str, *args, **kwargs):
        if len(lines := cmd.splitlines()) > 1:
            declared_vars = set()
            for line in lines:
                if m := SET_PATTERN.search(line):
                    declared_vars.add(re.escape(m[1].lstrip(m[2]) if m[3] else m[1]))
            replaced = re.sub(rf'%({"|".join(declared_vars)})%', r"!\1!", cmd)
            cmd = " & ".join(f"({x})" for x in replaced.splitlines())

        return await _original_create_subprocess_shell(cmd, *args, **kwargs)

    asyncio.subprocess.create_subprocess_shell = asyncio.create_subprocess_shell = create_subprocess_shell


# endregion
# region rate limiter
WAY = 8  # 每组槽数
_SLOT_BYTES = 20  # 'q' 8 + 'I' 4 + 'd' 8
_U64 = 0xFFFFFFFFFFFFFFFF


class SlotTable:
    __slots__ = ("_hash", "_count", "_start", "_mask")

    def __init__(self, sets: int):
        cap = sets * WAY
        self._hash = array("q", [0]) * cap
        self._count = array("I", [0]) * cap
        self._start = array("d", [float("-inf")]) * cap  # 空槽恒小于任何 deadline
        self._mask = sets - 1

    @classmethod
    def from_budget(cls, budget: int):
        return cls(1 << (max(1, budget // (_SLOT_BYTES * WAY)).bit_length() - 1))

    @property
    def capacity(self):
        return len(self._hash)

    def acquire(self, hashed: int, limit: int, window: float) -> bool:
        """登记一次请求，返回是否放行。"""
        now = time()
        h, c, s = self._hash, self._count, self._start
        deadline = now - window

        # 自己的槽
        for i in range(base := ((hashed & _U64) >> 32 & self._mask) * WAY, end := base + WAY):
            if h[i] == hashed:
                if s[i] > deadline:
                    if c[i] >= limit:
                        return False
                    c[i] += 1
                else:
                    c[i] = 1
                    s[i] = now
                return True

        # 空槽或过期槽
        for i in range(base, end):
            if s[i] <= deadline:
                h[i] = hashed
                c[i] = 1
                s[i] = now
                return True

        target = base
        for i in range(target + 1, end):
            if c[i] < c[target]:
                target = i
        if c[target] >= limit:
            return False
        c[target] += 1
        return True


# endregion
