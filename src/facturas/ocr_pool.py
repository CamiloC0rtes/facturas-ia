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


def _initialize_worker(threads: int) -> None:
    # Tesseract inherits these limits when pytesseract starts a subprocess.
    os.environ["OMP_THREAD_LIMIT"] = str(threads)
    os.environ["OMP_NUM_THREADS"] = str(threads)
    import cv2
    cv2.setNumThreads(threads)


def worker_info() -> dict:
    import cv2
    return {"pid": os.getpid(), "opencv_threads": cv2.getNumThreads(),
            "omp_thread_limit": os.environ.get("OMP_THREAD_LIMIT")}


class OCRPool:
    def __init__(self, workers: int = 2, native_threads: int = 1):
        if workers < 1 or native_threads < 1:
            raise ValueError("workers and native_threads must be positive")
        self._loop = asyncio.get_running_loop()
        self._slots = asyncio.Semaphore(workers)
        self._executor = ProcessPoolExecutor(
            max_workers=workers, mp_context=get_context("spawn"),
            initializer=_initialize_worker, initargs=(native_threads,),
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
