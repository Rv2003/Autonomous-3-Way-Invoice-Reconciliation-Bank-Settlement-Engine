import json
import logging
import os
import socket
import threading
import time
from pathlib import Path

import psycopg
import redis
from psycopg.types.json import Jsonb

from app.extraction.ocr_bridge import extract_from_ocr_result
from main import initialize_ocr, process_document

STREAM = "ocr:jobs"
GROUP = "ocr-workers"
DEAD_LETTER_STREAM = "ocr:jobs:dead"
MAX_ATTEMPTS = int(os.getenv("OCR_MAX_ATTEMPTS", "3"))
if MAX_ATTEMPTS < 1:
    raise ValueError("OCR_MAX_ATTEMPTS must be at least 1")
JOB_TTL_SECONDS = 7 * 24 * 60 * 60
REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379/0")
DEFAULT_APP_DIR = Path(__file__).resolve().parents[1] / "BACKEND"
APP_DIR = Path(os.getenv("APP_DIR", str(DEFAULT_APP_DIR))).resolve()
UPLOAD_DIR = Path(os.getenv("UPLOAD_DIR", str(APP_DIR / "uploads"))).resolve()
DATABASE_SETTINGS = {
    "host": os.getenv("DB_HOST", "localhost"),
    "port": int(os.getenv("DB_PORT", "5432")),
    "dbname": os.getenv("DB_NAME", "invoice_reconciliation"),
    "user": os.getenv("DB_USER", "invoice_app"),
    "password": os.getenv("DB_PASSWORD", "password123"),
}


def job_key(job_id):
    return "ocr:job:" + job_id


def ensure_group(client):
    try:
        client.xgroup_create(STREAM, GROUP, id="0", mkstream=True)
    except redis.exceptions.ResponseError as exc:
        if "BUSYGROUP" not in str(exc):
            raise


def resolve_file_path(file_path):
    candidate = Path(file_path)
    if not candidate.is_absolute():
        candidate = APP_DIR / candidate
    resolved = candidate.resolve(strict=True)
    try:
        resolved.relative_to(UPLOAD_DIR)
    except ValueError as exc:
        raise ValueError("Job file path is outside the upload directory") from exc
    if not resolved.is_file():
        raise ValueError("Job file path is not a regular file")
    if resolved.stat().st_size > 25 << 20:
        raise ValueError("Job file exceeds the 25 MiB limit")
    return resolved


def update_document(job, status, result=None, extraction=None, error=None):
    document_id = job.get("document_id")
    if not document_id:
        return False

    doc_type = None
    extracted_text = None
    extracted_data = None
    if result is not None:
        extracted_text = "\n".join(
            line["text"]
            for page in result["pages"]
            for line in page["lines"]
        )
        payload = dict(result)
        if extraction is not None:
            doc_type = extraction.get("document_type")
            payload["extraction"] = extraction
        extracted_data = Jsonb(payload)

    with psycopg.connect(**DATABASE_SETTINGS) as connection:
        cursor = connection.execute(
            """
            UPDATE pdfs
            SET status = %s,
                doc_type = %s,
                extracted_text = %s,
                extracted_data = %s,
                error_message = %s,
                processed_at = CASE WHEN %s = 'processing' THEN NULL ELSE now() END
            WHERE id = %s
            """,
            (
                status,
                doc_type,
                extracted_text,
                extracted_data,
                error[:2000] if error else None,
                status,
                document_id,
            ),
        )
        if cursor.rowcount != 1:
            raise ValueError("No PDF document found for OCR job " + document_id)
    return True


def process_message(client, consumer, message_id, fields):
    job = json.loads(fields["payload"])
    job_id = job["job_id"]
    attempts = int(job.get("attempt", 0)) + 1
    document_id = job.get("document_id", "")
    logging.info(
        "event=JOB_RECEIVED component=ocr-worker job_id=%s document_id=%s stream_id=%s",
        job_id,
        document_id,
        message_id,
    )
    file_path = resolve_file_path(job["file_path"])

    update_document(job, "processing")
    client.hset(
        job_key(job_id),
        mapping={"status": "processing", "attempts": attempts},
    )

    result = process_document(
        file_path,
        bool(job.get("force_ocr", False)),
        job_id,
        document_id or "-",
        component="ocr-worker",
    )
    extraction = extract_from_ocr_result(result).model_dump(mode="json")
    logging.info(
        "event=EXTRACTION_COMPLETED component=ocr-worker job_id=%s document_id=%s doc_type=%s line_items=%s needs_review=%s",
        job_id,
        document_id,
        extraction.get("document_type"),
        len(extraction.get("line_items", [])),
        extraction.get("needs_review"),
    )
    enriched_result = {**result, "extraction": extraction}
    saved_to_database = update_document(
        job,
        "done",
        result=result,
        extraction=extraction,
    )
    if saved_to_database:
        logging.info(
            "event=RESULT_SAVED component=ocr-worker job_id=%s document_id=%s store=postgresql",
            job_id,
            document_id,
        )

    pipeline = client.pipeline(transaction=True)
    pipeline.hset(
        job_key(job_id),
        mapping={
            "status": "done",
            "attempts": attempts,
            "result": json.dumps(enriched_result),
        },
    )
    pipeline.expire(job_key(job_id), JOB_TTL_SECONDS)
    pipeline.xack(STREAM, GROUP, message_id)
    pipeline.xdel(STREAM, message_id)
    pipeline.execute()

    logging.info(
        "event=RESULT_SAVED component=ocr-worker job_id=%s document_id=%s store=redis",
        job_id,
        document_id,
    )
    logging.info(
        "event=JOB_ACKNOWLEDGED component=ocr-worker job_id=%s document_id=%s stream_id=%s reason=completed",
        job_id,
        document_id,
        message_id,
    )
    if job.get("remove_file_on_completion"):
        remove_job_file(file_path)
    logging.info(
        "%s completed OCR job %s for document %s",
        consumer,
        job_id,
        document_id,
    )


def remove_job_file(file_path):
    try:
        file_path.unlink(missing_ok=True)
    except OSError:
        logging.exception("could not remove OCR job file %s", file_path)


def handle_failure(client, message_id, fields, exc):
    job = json.loads(fields["payload"])
    attempts = int(job.get("attempt", 0)) + 1
    job_id = job["job_id"]
    error = str(exc)
    document_id = job.get("document_id", "")
    will_retry = attempts < MAX_ATTEMPTS
    logging.error(
        "event=JOB_FAILED component=ocr-worker job_id=%s document_id=%s attempt=%s retrying=%s error=%r",
        job_id,
        document_id,
        attempts,
        will_retry,
        error,
        exc_info=(type(exc), exc, exc.__traceback__),
    )

    if will_retry:
        time.sleep(min(2 ** attempts, 30))
        job["attempt"] = attempts
        pipeline = client.pipeline(transaction=True)
        pipeline.xadd(STREAM, {"payload": json.dumps(job)})
        pipeline.hset(
            job_key(job_id),
            mapping={"status": "queued", "attempts": attempts, "error": error[:2000]},
        )
        pipeline.expire(job_key(job_id), JOB_TTL_SECONDS)
        pipeline.xack(STREAM, GROUP, message_id)
        pipeline.xdel(STREAM, message_id)
        pipeline.execute()
        logging.info(
            "event=JOB_ACKNOWLEDGED component=ocr-worker job_id=%s document_id=%s stream_id=%s reason=retry_enqueued",
            job_id,
            document_id,
            message_id,
        )
        return

    update_document(job, "failed", error=error)
    dead_letter = {
        **job,
        "attempt": attempts,
        "error": error[:2000],
    }
    pipeline = client.pipeline(transaction=True)
    pipeline.xadd(DEAD_LETTER_STREAM, {"payload": json.dumps(dead_letter)})
    pipeline.hset(
        job_key(job_id),
        mapping={"status": "failed", "attempts": attempts, "error": error[:2000]},
    )
    pipeline.expire(job_key(job_id), JOB_TTL_SECONDS)
    pipeline.xack(STREAM, GROUP, message_id)
    pipeline.xdel(STREAM, message_id)
    pipeline.execute()
    logging.info(
        "event=JOB_ACKNOWLEDGED component=ocr-worker job_id=%s document_id=%s stream_id=%s reason=dead_lettered",
        job_id,
        document_id,
        message_id,
    )

    if job.get("remove_file_on_completion"):
        remove_job_file(Path(job["file_path"]))


def run_worker():
    client = redis.Redis.from_url(REDIS_URL, decode_responses=True)
    consumer = os.getenv("WORKER_NAME", socket.gethostname())
    client.ping()
    ensure_group(client)
    initialize_ocr()
    logging.info("%s started consuming %s", consumer, STREAM)
    claim_cursor = "0-0"

    try:
        while True:
            claim_cursor, pending, _ = client.xautoclaim(
                STREAM,
                GROUP,
                consumer,
                min_idle_time=60000,
                start_id=claim_cursor,
                count=1,
            )
            if pending:
                message_id, fields = pending[0]
                try:
                    process_claim(client, consumer, message_id, fields)
                except Exception as exc:
                    handle_failure(client, message_id, fields, exc)
                continue
            if claim_cursor == "0-0":
                messages = client.xreadgroup(
                    GROUP,
                    consumer,
                    {STREAM: ">"},
                    count=1,
                    block=5000,
                )
                for _, jobs in messages:
                    for message_id, fields in jobs:
                        try:
                            process_claim(client, consumer, message_id, fields)
                        except Exception as exc:
                            handle_failure(client, message_id, fields, exc)
    finally:
        client.close()


def refresh_claim(client, consumer, message_id, stop):
    while not stop.wait(20):
        try:
            client.xclaim(
                STREAM,
                GROUP,
                consumer,
                min_idle_time=0,
                message_ids=[message_id],
                idle=0,
                justid=True,
            )
        except redis.exceptions.RedisError:
            logging.exception("could not refresh claim for OCR message %s", message_id)


def process_claim(client, consumer, message_id, fields):
    stop = threading.Event()
    heartbeat = threading.Thread(
        target=refresh_claim,
        args=(client, consumer, message_id, stop),
        daemon=True,
    )
    heartbeat.start()
    try:
        process_message(client, consumer, message_id, fields)
    finally:
        stop.set()
        heartbeat.join()


if __name__ == "__main__":
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(message)s",
    )
    run_worker()
