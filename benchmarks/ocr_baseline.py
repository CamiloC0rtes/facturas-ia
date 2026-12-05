"""Real parser/OCR benchmark with fictional documents; no paid APIs."""
import json
import os
import platform
import resource
import sys
import time
from datetime import date
from pathlib import Path

import cv2
import pytesseract
from facturas.pipeline import Pipeline

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import generar_demo as demo

def main():
    pdf = demo.factura_pdf()
    cases = {
        "native.pdf": pdf,
        "scan.pdf": demo.escanear(pdf),
        "blurred.pdf": demo.escanear(pdf, blur=21, ruido=3),
        "inconsistent.pdf": demo.factura_pdf(total_override=1350000),
        "invoice.xml": demo.factura_xml(),
        "invoice.zip": demo.factura_zip(),
    }
    results = []
    for name, data in cases.items():
        for attempt in range(3):
            pipeline = Pipeline(hoy=date(2026, 12, 4))
            start, cpu = time.perf_counter(), time.process_time()
            if name.endswith(".zip"):
                result = pipeline.procesar_zip(data, name)
            elif name.endswith(".xml"):
                result = pipeline.procesar(None, name, xml=data)
            else:
                result = pipeline.procesar(data, name)
            results.append({"case": name, "attempt": attempt + 1,
                            "seconds": time.perf_counter() - start,
                            "python_cpu_seconds": time.process_time() - cpu,
                            "decision": result.decision.value,
                            "method": result.metodo_texto,
                            "draft": result.cobro is not None})
    print(json.dumps({"platform": platform.platform(), "python": platform.python_version(),
                      "logical_cpus": os.cpu_count(), "opencv_threads": cv2.getNumThreads(),
                      "tesseract": str(pytesseract.get_tesseract_version()),
                      "peak_self_rss_kib_linux": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
                      "peak_child_rss_kib_linux": resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss,
                      "results": results}, indent=2))

if __name__ == "__main__":
    main()
