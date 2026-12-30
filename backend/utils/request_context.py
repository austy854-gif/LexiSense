"""Correlation id propagation for every response."""

import re
import uuid

from starlette.middleware.base import BaseHTTPMiddleware

from utils.logging_config import request_id_var

_ALLOWED_REQUEST_ID = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")


class RequestIDMiddleware(BaseHTTPMiddleware):
    """Honour an inbound ``X-Request-ID`` (or mint one) and echo it back.

    Without this the correlation id existed only inside log lines, so a client
    reporting a failure had nothing to quote and support could not tie a
    response back to its trace.
    """

    async def dispatch(self, request, call_next):
        incoming = request.headers.get("X-Request-ID", "")
        request_id = (
            incoming if _ALLOWED_REQUEST_ID.match(incoming) else str(uuid.uuid4())
        )
        request_id_var.set(request_id)
        try:
            response = await call_next(request)
        finally:
            # Reset so an id can never leak into a later request's context.
            request_id_var.set("")
        response.headers["X-Request-ID"] = request_id
        return response
