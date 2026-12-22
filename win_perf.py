# -*- coding: utf-8 -*-
"""编码期间的高性能保障（Windows 电源节流 / EcoQoS 解除 + 防睡眠）。

现象：程序窗口不在前台、或电脑息屏一段时间后，压片/导出速度骤降、CPU 占用变低。
原因不在程序自身逻辑，而是 Windows 的「电源节流（Power Throttling / EcoQoS）」：
系统会把失去前台、处于后台的进程标记为可节流，限制其 CPU 调度（在混合核心
CPU 上常被压到能效核），于是 ffmpeg 明明在跑却只吃一小部分算力。

本模块做两件事，全部只在 Windows 上生效（其他平台为空操作）：

1. **解除电源节流**：``SetProcessInformation(ProcessPowerThrottling)`` 把
   ControlMask 设为 EXECUTION_SPEED、StateMask 置 0，即显式退出 EcoQoS。
   需要对「宿主 Python 进程」和「ffmpeg 子进程」各调用一次（子进程不继承）。
2. **编码期间阻止系统睡眠**：``SetThreadExecutionState(ES_CONTINUOUS |
   ES_SYSTEM_REQUIRED)``，只阻止系统进入睡眠/现代待机，**不阻止息屏**
   （不要求显示器常亮）；编码结束调用 ``end_keep_awake`` 恢复电源计划。

用法（调用方无需判断平台，失败一律返回 False，绝不影响编码流程）::

    win_perf.disable_power_throttling()   # 宿主进程：启动时调用一次
    win_perf.apply_to_pid(pid) / apply_to_popen(proc)  # ffmpeg 子进程
    win_perf.begin_keep_awake()           # 编码开始
    win_perf.end_keep_awake()             # 编码结束（与 begin 同一线程）
"""

from __future__ import annotations

import ctypes
import os

IS_WINDOWS = os.name == "nt"

# SetProcessInformation 的 ProcessInformationClass
_PROCESS_POWER_THROTTLING = 4
# PROCESS_POWER_THROTTLING_STATE
_POWER_THROTTLING_VERSION = 1
_POWER_THROTTLING_EXECUTION_SPEED = 0x1
# OpenProcess 访问权限
_PROCESS_SET_INFORMATION = 0x0200
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
# SetThreadExecutionState 标志
_ES_CONTINUOUS = 0x80000000
_ES_SYSTEM_REQUIRED = 0x00000001

if IS_WINDOWS:
    try:
        from ctypes import wintypes

        _k32 = ctypes.WinDLL("kernel32", use_last_error=True)

        class _POWER_THROTTLING_STATE(ctypes.Structure):
            _fields_ = [
                ("Version", wintypes.ULONG),
                ("ControlMask", wintypes.ULONG),
                ("StateMask", wintypes.ULONG),
            ]

        _SetProcessInformation = _k32.SetProcessInformation
        _SetProcessInformation.argtypes = [
            wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD,
        ]
        _SetProcessInformation.restype = wintypes.BOOL

        _GetProcessInformation = _k32.GetProcessInformation
        _GetProcessInformation.argtypes = [
            wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD,
        ]
        _GetProcessInformation.restype = wintypes.BOOL

        _GetCurrentProcess = _k32.GetCurrentProcess
        _GetCurrentProcess.argtypes = []
        _GetCurrentProcess.restype = wintypes.HANDLE

        _OpenProcess = _k32.OpenProcess
        _OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        _OpenProcess.restype = wintypes.HANDLE

        _CloseHandle = _k32.CloseHandle
        _CloseHandle.argtypes = [wintypes.HANDLE]
        _CloseHandle.restype = wintypes.BOOL

        _SetThreadExecutionState = _k32.SetThreadExecutionState
        _SetThreadExecutionState.argtypes = [wintypes.DWORD]
        _SetThreadExecutionState.restype = wintypes.DWORD
    except Exception:  # noqa: BLE001 - 旧系统或受限环境：退化为空操作
        _k32 = None
else:
    _k32 = None


def disable_power_throttling(handle=None) -> bool:
    """关闭指定进程（默认当前进程）的电源节流（退出 EcoQoS）。

    成功返回 True；非 Windows、系统不支持或调用失败返回 False。
    """
    if _k32 is None:
        return False
    try:
        h = _GetCurrentProcess() if handle is None else handle
        state = _POWER_THROTTLING_STATE(
            _POWER_THROTTLING_VERSION,
            _POWER_THROTTLING_EXECUTION_SPEED,
            0,  # StateMask = 0 → 不启用执行速度节流
        )
        return bool(_SetProcessInformation(
            h, _PROCESS_POWER_THROTTLING,
            ctypes.byref(state), ctypes.sizeof(state),
        ))
    except Exception:  # noqa: BLE001
        return False


def is_execution_throttled(handle=None) -> bool | None:
    """查询指定进程（默认当前进程）当前是否被电源节流。

    返回 True/False；系统不支持或查询失败返回 None（仅诊断/测试使用）。
    """
    if _k32 is None:
        return None
    try:
        h = _GetCurrentProcess() if handle is None else handle
        state = _POWER_THROTTLING_STATE(_POWER_THROTTLING_VERSION, 0, 0)
        ok = _GetProcessInformation(
            h, _PROCESS_POWER_THROTTLING,
            ctypes.byref(state), ctypes.sizeof(state),
        )
        if not ok:
            return None
        return bool(state.StateMask & _POWER_THROTTLING_EXECUTION_SPEED)
    except Exception:  # noqa: BLE001
        return None


def apply_to_pid(pid: int) -> bool:
    """按进程号关闭电源节流（用于 QProcess 启动的 ffmpeg 等子进程）。"""
    if _k32 is None or not pid:
        return False
    handle = None
    try:
        handle = _OpenProcess(
            _PROCESS_SET_INFORMATION | _PROCESS_QUERY_LIMITED_INFORMATION,
            False, int(pid),
        )
        if not handle:
            return False
        return disable_power_throttling(handle)
    except Exception:  # noqa: BLE001
        return False
    finally:
        if handle:
            try:
                _CloseHandle(handle)
            except Exception:  # noqa: BLE001
                pass


def apply_to_popen(proc) -> bool:
    """关闭 ``subprocess.Popen`` 子进程的电源节流（复用已有进程句柄）。"""
    if _k32 is None:
        return False
    handle = getattr(proc, "_handle", None)
    if handle:
        try:
            if disable_power_throttling(int(handle)):
                return True
        except (TypeError, ValueError):
            pass
    return apply_to_pid(getattr(proc, "pid", 0))


def begin_keep_awake() -> bool:
    """声明当前线程正在编码：阻止系统睡眠/现代待机（仍允许息屏）。

    需与 :func:`end_keep_awake` 在同一线程成对调用（SetThreadExecutionState
    的执行状态按线程记录）。成功返回 True。
    """
    if _k32 is None:
        return False
    try:
        return bool(_SetThreadExecutionState(_ES_CONTINUOUS | _ES_SYSTEM_REQUIRED))
    except Exception:  # noqa: BLE001
        return False


def end_keep_awake() -> bool:
    """撤销 :func:`begin_keep_awake`，恢复系统按电源计划自动睡眠。"""
    if _k32 is None:
        return False
    try:
        return bool(_SetThreadExecutionState(_ES_CONTINUOUS))
    except Exception:  # noqa: BLE001
        return False
