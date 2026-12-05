"""Process pool tests without provider calls or real customer data."""
import asyncio
import os
import time
from concurrent.futures import ProcessPoolExecutor

import pymupdf
import pytest

from facturas.ocr_pool import OCRPool, worker_info
from facturas.texto import PDFProtegido, extraer_texto


def _wait(seconds):
    time.sleep(seconds)
    return os.getpid()


def test_process_pool_native_pdf_and_worker_limits():
    with pymupdf.open() as doc:
        page = doc.new_page()
        page.insert_text((50, 50), "Factura de prueba sintetica. " * 3)
        pdf = doc.tobytes()
    expected = extraer_texto(pdf)

    async def run():
        pool = OCRPool(workers=1, native_threads=1)
        try:
            info = await pool.run(worker_info)
            result = await pool.extraer_texto(pdf)
            images = await pool.imagenes_pdf(pdf)
            assert info["pid"] != os.getpid()
            assert info["opencv_threads"] == 1
            assert info["omp_thread_limit"] == "1"
            assert result == expected
            assert images[0].startswith(b"\x89PNG")
        finally:
            await pool.aclose()
        with pytest.raises(RuntimeError, match="closed"):
            await pool.extraer_texto(pdf)

    asyncio.run(run())


def test_cancellation_keeps_worker_slot_until_completion():
    async def run():
        pool = OCRPool(workers=1)
        try:
            await pool.run(worker_info)  # warm up spawn
            task = asyncio.create_task(pool.run(_wait, 0.6))
            # Confirm that the first task has acquired its slot.
            for _ in range(100):
                if pool._slots.locked():
                    break
                await asyncio.sleep(.01)
            assert pool._slots.locked()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            second = asyncio.create_task(pool.run(worker_info))
            await asyncio.sleep(.05)
            assert not second.done()
            assert pool._slots.locked()
            await asyncio.wait_for(second, timeout=10)
        finally:
            await pool.aclose()

    asyncio.run(run())


def test_protected_pdf_exception_survives_process_boundary():
    with pymupdf.open() as doc:
        doc.new_page()
        pdf = doc.tobytes(encryption=pymupdf.PDF_ENCRYPT_AES_256,
                          owner_pw="owner-test", user_pw="user-test")

    async def run():
        pool = OCRPool(workers=1)
        try:
            with pytest.raises(PDFProtegido):
                await pool.extraer_texto(pdf)
            assert (await pool.run(worker_info))["pid"] != os.getpid()
        finally:
            await pool.aclose()

    asyncio.run(run())
