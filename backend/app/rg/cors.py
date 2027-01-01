"""Exact CORS for the RateGun routes.

These routes use a session cookie, and a browser refuses credentials with the
«*» origin the rest of the API may be configured with. This answers for them
with the site's own address only, whatever CORS_ORIGINS says.
"""
from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import Response


class RateGunCors:
    def __init__(self, app, prefix: str, origin: str):
        self.app, self.prefix, self.origin = app, prefix, origin

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not scope["path"].startswith(self.prefix):
            return await self.app(scope, receive, send)
        allowed = Headers(scope=scope).get("origin") == self.origin

        def set_headers(headers):
            for name in [k for k in headers.keys() if k.lower().startswith("access-control-")]:
                del headers[name]
            headers.add_vary_header("Origin")
            if allowed:
                headers["Access-Control-Allow-Origin"] = self.origin
                headers["Access-Control-Allow-Credentials"] = "true"

        if scope["method"] == "OPTIONS":
            response = Response(status_code=204)
            set_headers(response.headers)
            if allowed:
                response.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, DELETE"
                response.headers["Access-Control-Allow-Headers"] = "Content-Type"
                response.headers["Access-Control-Max-Age"] = "600"
            return await response(scope, receive, send)

        async def with_headers(message):
            if message["type"] == "http.response.start":
                set_headers(MutableHeaders(scope=message))
            await send(message)

        return await self.app(scope, receive, with_headers)
