"""Service-authenticated endpoints for the hosted Arbiter report store."""

import os
from functools import lru_cache
from typing import Annotated

import boto3
from botocore.exceptions import BotoCoreError, ClientError
from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, StringConstraints
from starlette.concurrency import run_in_threadpool

from src.api.services.arbiter_report_store import (
    MAX_REPORT_BYTES,
    InvalidArbiterReportError,
    S3ArbiterReportStore,
)
from src.middleware.auth import ARBITER_REPORTS_PATH

router = APIRouter(tags=["arbiter-reports"])


class ReportLookup(BaseModel):
    """The site proxy's org/repo lookup body."""

    org: Annotated[str, StringConstraints(min_length=1, max_length=39)]
    repo: Annotated[str, StringConstraints(min_length=1, max_length=100)]


@lru_cache(maxsize=1)
def _store_for_bucket(bucket: str) -> S3ArbiterReportStore:
    return S3ArbiterReportStore(bucket=bucket, client=boto3.client("s3"))


def _store() -> S3ArbiterReportStore:
    bucket = (
        os.getenv("ARBITER_REPORTS_BUCKET") or os.getenv("HOKUSAI_CONTRIBUTIONS_BUCKET", "")
    ).strip()
    if not bucket:
        raise HTTPException(503, "Arbiter report storage not configured")
    return _store_for_bucket(bucket)


@router.post(ARBITER_REPORTS_PATH, response_class=Response)
def fetch_report(lookup: ReportLookup) -> Response:
    """Return the original report JSON for the site proxy."""
    try:
        body = _store().fetch(lookup.org, lookup.repo)
    except ValueError as exc:
        raise HTTPException(422, "Invalid repository slug") from exc
    except (BotoCoreError, ClientError) as exc:
        raise HTTPException(503, "Arbiter report storage unavailable") from exc
    if body is None:
        raise HTTPException(404, "Arbiter report not found")
    return Response(body, media_type="application/json", headers={"Cache-Control": "no-store"})


def _ingest(body: bytes) -> None:
    _store().store(body)


@router.put(ARBITER_REPORTS_PATH, status_code=204, response_class=Response)
async def ingest_report(request: Request) -> Response:
    """Write a validated v1 or v2 report to the hosted store."""
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_REPORT_BYTES:
            raise HTTPException(413, "Arbiter report exceeds size limit")
        body.extend(chunk)
    try:
        await run_in_threadpool(_ingest, bytes(body))
    except InvalidArbiterReportError as exc:
        raise HTTPException(422, str(exc)) from exc
    except (BotoCoreError, ClientError) as exc:
        raise HTTPException(503, "Arbiter report storage unavailable") from exc
    return Response(status_code=204)
