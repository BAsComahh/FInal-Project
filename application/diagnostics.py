"""Best-effort runtime logs and native memory probes for match diagnostics."""
import ctypes
from ctypes import wintypes
import faulthandler
import json
from pathlib import Path
from time import time


def open_fault_log(output_dir):
    stream = None
    try:
        output_dir.mkdir(parents=True, exist_ok=True)
        stream = (output_dir / "crash_traceback.log").open("a", encoding="utf-8")
        faulthandler.enable(file=stream, all_threads=True)
    except Exception:
        if stream is not None:
            stream.close()
        return None
    return stream


def close_fault_log(stream):
    if stream is not None:
        try:
            faulthandler.disable()
            stream.close()
        except Exception:
            pass


def write_runtime_diagnostics(session, event, *, request=None, error=None, extra=None):
    try:
        folder = Path(session.data.reference_folder) if session.data.reference_folder is not None else session.output_dir
        folder.mkdir(parents=True, exist_ok=True)
        metadata = (request or {}).get("metadata") or {}
        payload = {
            "wall_time": time(),
            "event": event,
            "generation": session.generation if request is None else request.get("generation", session.generation),
            "kind": None if request is None else request.get("kind"),
            "backend": session.worker.tracker_name,
            "source_frame_index": metadata.get("frame_index", session.source.frame_index if session.source is not None else None),
            "source_timestamp_seconds": metadata.get("timestamp_seconds"),
            "diagnostics": ((request or {}).get("runtime_diagnostics")
                            or (session.worker.diagnostics(request) if not session.worker.busy else session.worker.last_diagnostics)),
        }
        if error is not None:
            payload["error"] = str(error)
            payload["error_type"] = type(error).__name__ if isinstance(error, BaseException) else "Error"
        if request is not None and request.get("error_traceback"):
            payload["traceback"] = request["error_traceback"]
        if extra:
            payload.update(extra)
        with (folder / "runtime_diagnostics.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(payload, ensure_ascii=False) + "\n")
    except Exception:
        pass


def process_memory_mib():
    try:
        class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD),
                ("PageFaultCount", wintypes.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
            ]

        psapi = ctypes.WinDLL("psapi", use_last_error=True)
        psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESS_MEMORY_COUNTERS), wintypes.DWORD]
        psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        counters = _PROCESS_MEMORY_COUNTERS(cb=ctypes.sizeof(_PROCESS_MEMORY_COUNTERS))
        if psapi.GetProcessMemoryInfo(kernel32.GetCurrentProcess(), ctypes.byref(counters), counters.cb):
            return {
                "working_set_mib": round(counters.WorkingSetSize / (1024 ** 2), 2),
                "peak_working_set_mib": round(counters.PeakWorkingSetSize / (1024 ** 2), 2),
                "commit_mib": round(counters.PagefileUsage / (1024 ** 2), 2),
                "peak_commit_mib": round(counters.PeakPagefileUsage / (1024 ** 2), 2),
                "nonpaged_pool_kib": round(counters.QuotaNonPagedPoolUsage / 1024, 2),
            }
    except Exception:
        pass
    return {}


def gpu_memory_diagnostics(device):
    try:
        import torch

        if not torch.cuda.is_available():
            return {"available": False, "device": str(device or "cpu")}
        target = torch.device(device) if device and str(device).startswith("cuda") else torch.device(f"cuda:{torch.cuda.current_device()}")
        idx = target.index if target.index is not None else torch.cuda.current_device()
        return {
            "available": True,
            "device": f"cuda:{idx}",
            "thread_current_device": f"cuda:{torch.cuda.current_device()}",
            "gpu_name": torch.cuda.get_device_name(idx),
            "allocated_mib": round(torch.cuda.memory_allocated(idx) / (1024 ** 2), 2),
            "reserved_mib": round(torch.cuda.memory_reserved(idx) / (1024 ** 2), 2),
            "max_allocated_mib": round(torch.cuda.max_memory_allocated(idx) / (1024 ** 2), 2),
        }
    except Exception as error:
        return {"available": False, "device": str(device), "error": str(error)}
