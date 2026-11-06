"""Bound URL-encoded request bodies before accumulating them in memory."""
from fastapi import Request


async def read_bounded_body(request: Request, limit: int) -> bytes | None:
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > limit:
            return None
        body.extend(chunk)
    return bytes(body)
