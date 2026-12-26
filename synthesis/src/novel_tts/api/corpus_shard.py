"""Explicitly gated shard REST adapter.

An isolated FastAPI instance may include this router for tests. Adoption must
explicitly register the router after receiver/storage benchmarks and approval.
"""
from __future__ import annotations
import json

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool

from ..services import corpus_shard_v1 as shard, corpus_transfer_v2 as package, library

router=APIRouter(prefix="/api/v1/reader",tags=["experimental-corpus-shard"])


async def read_request(request):
    raw=bytearray()
    size=request.headers.get("content-length")
    if size and (not size.isdecimal() or len(size)>9 or int(size)>shard.MAX_REQUEST_BYTES):
        raise HTTPException(413,"SQLite 分片选择请求过大")
    async for block in request.stream():
        if len(raw)+len(block)>shard.MAX_REQUEST_BYTES:
            raise HTTPException(413,"SQLite 分片选择请求过大")
        raw.extend(block)
    return json.loads(raw)


@router.get("/pool-shard-v1/capabilities")
def shard_capabilities():
    return shard.capabilities()


@router.post("/books/{book_id}/pool-shard-v1/chapters")
async def shard_chapters(book_id:str,request:Request):
    try:
        payload=await read_request(request)
        return await run_in_threadpool(shard.describe,library,book_id,payload)
    except FileNotFoundError as exc:
        raise HTTPException(404,str(exc)) from exc
    except (ValueError,TypeError,UnicodeError) as exc:
        raise HTTPException(400,str(exc)) from exc


@router.post("/books/{book_id}/pool-shard-v1/catalog")
async def shard_catalog(book_id:str,request:Request):
    try:
        payload=await read_request(request)
        return await run_in_threadpool(shard.describe_catalog,library,book_id,payload)
    except FileNotFoundError as exc:
        raise HTTPException(404,str(exc)) from exc
    except (ValueError,TypeError,UnicodeError) as exc:
        raise HTTPException(400,str(exc)) from exc


@router.post("/books/{book_id}/pool-shard-v1")
async def shard_prepare(book_id:str,request:Request):
    try:
        payload=await read_request(request)
        return await run_in_threadpool(shard.store.prepare,library,book_id,payload)
    except package.PackageBusy as exc:
        raise HTTPException(503,str(exc),headers={"Retry-After":"2"}) from exc
    except FileNotFoundError as exc:
        raise HTTPException(404,str(exc)) from exc
    except (ValueError,TypeError,UnicodeError) as exc:
        raise HTTPException(400,str(exc)) from exc


@router.get("/books/{book_id}/pool-shard-v1/{package_id}")
def shard_download(book_id:str,package_id:str,request:Request):
    try:
        lease=shard.store.lease(library.validate_id(book_id),package_id,request.headers.get("range"),request.headers.get("if-range"))
        headers=dict(lease.headers)
        headers["X-Pool-Shard-SHA256"]=headers["X-Pool-Package-SHA256"]
        return StreamingResponse(lease.chunks(),status_code=lease.status,headers=headers,
            media_type="application/vnd.sqlite3",background=BackgroundTask(lease.close))
    except package.BadRange as exc:
        raise HTTPException(416,str(exc),headers={"Content-Range":f"bytes */{exc.size}"}) from exc
    except package.PackageExpired as exc:
        raise HTTPException(410,str(exc)) from exc
    except package.PackageMissing as exc:
        raise HTTPException(404,str(exc)) from exc
    except package.PackageBusy as exc:
        raise HTTPException(503,str(exc),headers={"Retry-After":"2"}) from exc
    except (ValueError,TypeError) as exc:
        raise HTTPException(400,str(exc)) from exc


@router.delete("/books/{book_id}/pool-shard-v1/{package_id}")
def shard_release(book_id:str,package_id:str):
    try:
        return shard.store.release(library.validate_id(book_id),package_id)
    except package.PackageMissing as exc:
        raise HTTPException(404,str(exc)) from exc
    except (ValueError,TypeError) as exc:
        raise HTTPException(400,str(exc)) from exc
