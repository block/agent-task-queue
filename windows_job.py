"""Windows CLI lifetime containment; descendants cannot outlive the queue owner."""

import ctypes
from ctypes import wintypes
import os
import time


class WindowsJob:
    def __init__(self, name):
        class BasicLimits(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_longlong),
                ("PerJobUserTimeLimit", ctypes.c_longlong),
                ("LimitFlags", wintypes.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD),
            ]

        class IoCounters(ctypes.Structure):
            _fields_ = [(name, ctypes.c_ulonglong) for name in (
                "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

        class ExtendedLimits(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", BasicLimits),
                ("IoInfo", IoCounters),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        self.api = ctypes.WinDLL("kernel32", use_last_error=True)
        self.api.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        self.api.CreateJobObjectW.restype = wintypes.HANDLE
        self.api.SetInformationJobObject.argtypes = [
            wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        self.api.SetInformationJobObject.restype = wintypes.BOOL
        self.api.QueryInformationJobObject.argtypes = [
            wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD)]
        self.api.QueryInformationJobObject.restype = wintypes.BOOL
        self.api.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        self.api.AssignProcessToJobObject.restype = wintypes.BOOL
        self.api.GetCurrentProcess.restype = wintypes.HANDLE
        self.api.CloseHandle.argtypes = [wintypes.HANDLE]
        self.api.CloseHandle.restype = wintypes.BOOL
        self.api.OpenJobObjectW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
        self.api.OpenJobObjectW.restype = wintypes.HANDLE
        self.api.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        self.api.OpenProcess.restype = wintypes.HANDLE
        self.api.IsProcessInJob.argtypes = [
            wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL)]
        self.api.IsProcessInJob.restype = wintypes.BOOL
        self.api.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
        self.api.TerminateProcess.restype = wintypes.BOOL
        self.api.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        self.api.WaitForSingleObject.restype = wintypes.DWORD
        self.handle = self.api.CreateJobObjectW(None, name)
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())
        if ctypes.get_last_error() == 183:
            self.api.CloseHandle(self.handle)
            raise RuntimeError(f"Windows queue job name already exists: {name}; retry with a new CLI.")
        limits = ExtendedLimits()
        limits.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not self.api.SetInformationJobObject(
                self.handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            raise ctypes.WinError(ctypes.get_last_error())
        if not self.api.AssignProcessToJobObject(self.handle, self.api.GetCurrentProcess()):
            raise ctypes.WinError(ctypes.get_last_error())
        # Retain this non-inheritable handle until owner exit, including abrupt termination.

    def child_pids(self, handle=None, exclude_owner=True):
        capacity = 64
        while True:
            class ProcessList(ctypes.Structure):
                _fields_ = [
                    ("assigned", wintypes.DWORD), ("listed", wintypes.DWORD),
                    ("pids", ctypes.c_size_t * capacity)]
            processes = ProcessList()
            if self.api.QueryInformationJobObject(
                    handle or self.handle, 3, ctypes.byref(processes), ctypes.sizeof(processes), None):
                return [int(pid) for pid in processes.pids[:processes.listed]
                        if not exclude_owner or pid != os.getpid()]
            error = ctypes.get_last_error()
            if error != 234:
                raise ctypes.WinError(error)
            capacity *= 2

    def stop_children(self):
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            pids = self.child_pids()
            if not pids:
                return
            for pid in pids:
                # Retain the identity handle, then verify membership before terminating.
                process = self.api.OpenProcess(0x00100000 | 0x0400 | 1, False, pid)
                if not process:
                    error = ctypes.get_last_error()
                    # Terminating processes can remain listed briefly but deny opens.
                    # Only the final empty job query permits releasing the slot.
                    if error in (5, 87):
                        continue
                    raise ctypes.WinError(error)
                try:
                    member = wintypes.BOOL()
                    if not self.api.IsProcessInJob(process, self.handle, ctypes.byref(member)):
                        raise RuntimeError(
                            f"Cannot verify job membership of child {pid}: "
                            f"{ctypes.WinError(ctypes.get_last_error())}; slot retained.")
                    if not member.value:
                        continue
                    if self.api.WaitForSingleObject(process, 0) == 0:
                        continue
                    if not self.api.TerminateProcess(process, 1):
                        error = ctypes.get_last_error()
                        if self.api.WaitForSingleObject(process, 5000) != 0:
                            raise RuntimeError(
                                f"Cannot stop verified job child {pid}: {ctypes.WinError(error)}; "
                                "slot retained. Inspect the owning Windows job.")
                    if self.api.WaitForSingleObject(process, 5000) != 0:
                        raise RuntimeError(
                            f"Windows queue child {pid} did not exit; slot retained. Inspect its job.")
                finally:
                    self.api.CloseHandle(process)
            time.sleep(0.01)
        raise RuntimeError(f"Windows queue job still has children: {self.child_pids()}")

    def recorded_job_active(self, name):
        """A temporary query handle must not delay kill-on-last-close across polling."""
        handle = self.api.OpenJobObjectW(4, False, name)
        if not handle:
            error = ctypes.get_last_error()
            if error == 2:
                return False
            raise ctypes.WinError(error)
        try:
            return bool(self.child_pids(handle, exclude_owner=False))
        finally:
            self.api.CloseHandle(handle)
