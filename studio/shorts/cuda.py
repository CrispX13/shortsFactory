"""Expose the NVIDIA wheel DLLs to CTranslate2 on Windows."""
import ctypes
import os
import sys
from pathlib import Path

_directories = {}


def prepare_cuda():
    if sys.platform != "win32":
        return
    base = Path(sys.prefix) / "Lib" / "site-packages" / "nvidia"
    for name in ("cuda_runtime", "cuda_nvrtc", "cublas", "cudnn"):
        directory = base / name / "bin"
        if directory.is_dir() and str(directory) not in _directories:
            os.environ["PATH"] = str(directory) + os.pathsep + os.environ.get("PATH", "")
            # Keep handles alive: closing a handle removes its DLL search directory.
            _directories[str(directory)] = os.add_dll_directory(str(directory))
    try:
        ctypes.WinDLL("cublas64_12.dll")
        ctypes.WinDLL("cudnn64_9.dll")
    except OSError as error:
        raise RuntimeError(
            "Не загружаются библиотеки NVIDIA CUDA 12/cuDNN 9. "
            "В папке проекта выполните .venv\\Scripts\\python.exe -m pip install "
            "-r requirements-cuda.txt и перезапустите студию. "
            "Для работы без GPU выберите CPU в настройках распознавания."
        ) from error
