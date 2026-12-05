import io
import os
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager

os.environ.setdefault("FLAGS_use_mkldnn", "0")
os.environ.setdefault("PADDLE_PDX_ENABLE_MKLDNN_BYDEFAULT", "False")

import numpy as np
import pdfplumber
import pypdfium2 as pdfium
from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.concurrency import run_in_threadpool
from PIL import Image, UnidentifiedImageError
from paddleocr import PaddleOCR

DPI = int(os.getenv("OCR_DPI", "200"))
MIN_TEXT_CHARS = int(os.getenv("MIN_TEXT_CHARS", "40"))
DET_LIMIT_SIDE = int(os.getenv("OCR_DET_LIMIT_SIDE", "960"))
WORKERS = int(os.getenv("OCR_WORKERS", "1"))
MAX_UPLOAD_BYTES = 25 << 20
SCALE = DPI / 72.0

state = {}
jobs = {}
ocr_lock = threading.Lock()
pool = ThreadPoolExecutor(max_workers=WORKERS)


@asynccontextmanager
async def lifespan(app):
    state["ocr"] = PaddleOCR(
        lang="en",
        use_doc_orientation_classify=False,
        use_doc_unwarping=False,
        use_textline_orientation=False,
        text_det_limit_side_len=DET_LIMIT_SIDE,
        text_det_limit_type="max",
    )
    app.state.ocr = state["ocr"]
    yield


app = FastAPI(title="OCR service", lifespan=lifespan)


def text_layer_lines(page):
    lines = []
    for line in page.extract_text_lines():
        x0 = line["x0"] * SCALE
        x1 = line["x1"] * SCALE
        top = line["top"] * SCALE
        bottom = line["bottom"] * SCALE
        lines.append(
            {
                "text": line["text"],
                "box": [[x0, top], [x1, top], [x1, bottom], [x0, bottom]],
                "confidence": 1.0,
            }
        )
    return lines


def run_ocr(image: Image.Image, page_number: int):
    image_array = np.asarray(image.convert("RGB"))[:, :, ::-1]
    with ocr_lock:
        results = state["ocr"].predict(image_array)
    result = next(iter(results))
    lines = [
        {
            "text": text,
            "box": np.asarray(box).tolist(),
            "confidence": round(float(score), 4),
        }
        for text, score, box in zip(
            result["rec_texts"], result["rec_scores"], result["rec_polys"]
        )
    ]
    return {
        "page": page_number,
        "source": "ocr",
        "width": image.width,
        "height": image.height,
        "lines": lines,
    }


def process(data: bytes, force_ocr: bool = False):
    started_at = time.perf_counter()
    pages = []
    if data[:4] == b"%PDF":
        rendered = pdfium.PdfDocument(data)
        try:
            with pdfplumber.open(io.BytesIO(data)) as pdf:
                for index, page in enumerate(pdf.pages):
                    lines = [] if force_ocr else text_layer_lines(page)
                    if sum(len(line["text"]) for line in lines) >= MIN_TEXT_CHARS:
                        pages.append(
                            {
                                "page": index + 1,
                                "source": "text_layer",
                                "width": round(page.width * SCALE),
                                "height": round(page.height * SCALE),
                                "lines": lines,
                            }
                        )
                    else:
                        image = rendered[index].render(scale=SCALE).to_pil()
                        try:
                            pages.append(run_ocr(image, index + 1))
                        finally:
                            image.close()
        finally:
            rendered.close()
    else:
        try:
            with Image.open(io.BytesIO(data)) as image:
                pages.append(run_ocr(image, 1))
        except (UnidentifiedImageError, OSError) as exc:
            raise ValueError("Unsupported file: expected a PDF or an image") from exc
    return {"pages": pages, "seconds": round(time.perf_counter() - started_at, 3)}


async def read_upload(file: UploadFile):
    try:
        data = await file.read(MAX_UPLOAD_BYTES + 1)
    finally:
        await file.close()
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="File exceeds the 25 MiB limit")
    if not data:
        raise HTTPException(status_code=400, detail="Uploaded file is empty")
    return data


@app.get("/health")
def health():
    return {"status": "ok", "dpi": DPI, "det_limit_side": DET_LIMIT_SIDE}


@app.post("/ocr")
async def ocr_sync(file: UploadFile = File(...), force_ocr: bool = False):
    data = await read_upload(file)
    try:
        return await run_in_threadpool(process, data, force_ocr)
    except ValueError as exc:
        raise HTTPException(status_code=415, detail=str(exc)) from exc


def run_job(job_id: str, data: bytes, force_ocr: bool):
    jobs[job_id] = {"status": "processing"}
    try:
        jobs[job_id] = {"status": "done", "result": process(data, force_ocr)}
    except Exception as exc:
        jobs[job_id] = {"status": "failed", "error": str(exc)}


@app.post("/jobs", status_code=202)
async def create_job(file: UploadFile = File(...), force_ocr: bool = False):
    data = await read_upload(file)
    job_id = uuid.uuid4().hex
    jobs[job_id] = {"status": "pending"}
    pool.submit(run_job, job_id, data, force_ocr)
    return {"job_id": job_id}


@app.get("/jobs/{job_id}")
def get_job(job_id: str):
    if job_id not in jobs:
        raise HTTPException(status_code=404, detail="Unknown job")
    return jobs[job_id]
