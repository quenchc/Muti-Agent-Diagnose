import ctypes
import sys


def visible_device_count() -> int:
    try:
        driver = ctypes.CDLL("nvcuda.dll" if sys.platform == "win32" else "libcuda.so.1")
        count = ctypes.c_int()
        if driver.cuInit(0) == 0 and driver.cuDeviceGetCount(ctypes.pointer(count)) == 0:
            return count.value
    except (OSError, AttributeError):
        pass
    return 0
