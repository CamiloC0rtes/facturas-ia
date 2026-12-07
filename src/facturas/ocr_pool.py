"""Bounded process execution for PyMuPDF and native OCR.

Workers use spawn and receive only serializable data. Cancellation does not
release a slot until the underlying process task actually finishes.
"""
from __future__ import annotations

import asyncio
from concurrent.futures import ProcessPoolExecutor
from multiprocessing import get_context
import os

from .texto import extraer_texto, imagenes_pdf, ocr_alternativo


def _initialize_worker(threads: int, memory_mb: int = 0) -> None:
    # Address-space cap per OCR process (PR-08a). Tesseract subprocesses inherit
    # it, so a pathological document fails with MemoryError instead of taking
    # the host down. 0 disables (e.g. platforms without RLIMIT_AS).
    if memory_mb:
        import resource
        limit = memory_mb * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
    # Tesseract inherits these limits when pytesseract starts a subprocess.
    os.environ["OMP_THREAD_LIMIT"] = str(threads)
    os.environ["OMP_NUM_THREADS"] = str(threads)
    import cv2
    cv2.setNumThreads(threads)


def worker_info() -> dict:
    import cv2
    import resource
    return {"pid": os.getpid(), "opencv_threads": cv2.getNumThreads(),
            "omp_thread_limit": os.environ.get("OMP_THREAD_LIMIT"),
            "address_space_limit": resource.getrlimit(resource.RLIMIT_AS)[0]}


class OCRPool:
    def __init__(self, workers: int = 2, native_threads: int = 1, memory_mb: int | None = None):
        if workers < 1 or native_threads < 1:
            raise ValueError("workers and native_threads must be positive")
        if memory_mb is None:
            memory_mb = int(os.getenv("FACTURAS_OCR_MAX_MEMORY_MB", "3072"))
        if memory_mb < 0 or (memory_mb and memory_mb < 512):
            raise ValueError("FACTURAS_OCR_MAX_MEMORY_MB must be 0 (off) or at least 512")
        self._loop = asyncio.get_running_loop()
        self._slots = asyncio.Semaphore(workers)
        self._executor = ProcessPoolExecutor(
            max_workers=workers, mp_context=get_context("spawn"),
            initializer=_initialize_worker, initargs=(native_threads, memory_mb),
        )
        self._closed = False

    async def run(self, function, *args):
        if asyncio.get_running_loop() is not self._loop:
            raise RuntimeError("OCRPool must be used on its owning event loop")
        if self._closed:
            raise RuntimeError("OCRPool is closed")
        await self._slots.acquire()
        try:
            if self._closed:
                raise RuntimeError("OCRPool is closed")
            future = self._loop.run_in_executor(self._executor, function, *args)
        except BaseException:
            self._slots.release()
            raise

        def finished(done):
            self._slots.release()
            # Retrieve failures even if the original caller was cancelled.
            if not done.cancelled():
                done.exception()

        future.add_done_callback(finished)
        return await asyncio.shield(future)

    async def extraer_texto(self, pdf: bytes):
        return await self.run(extraer_texto, pdf)

    async def imagenes_pdf(self, pdf: bytes):
        return await self.run(imagenes_pdf, pdf)

    async def ocr_alternativo(self, pdf: bytes):
        return await self.run(ocr_alternativo, pdf)

    async def aclose(self):
        if not self._closed:
            self._closed = True
            await asyncio.to_thread(self._executor.shutdown, wait=True, cancel_futures=True)
