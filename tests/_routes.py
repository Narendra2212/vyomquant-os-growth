"""The app's routes as one flat, ordered list, for tests that inspect the route table.

FastAPI 0.16x keeps each included router as an `_IncludedRouter` wrapper instead of copying its
routes into `app.routes`, so walking `app.routes` directly now sees only the handful of routes
declared on the app itself. Serving is unaffected; this restores the flat view tests need. Each
route keeps its own object (path, methods, endpoint, dependencies), in mount order.
"""
from __future__ import annotations

import copy


def flat_routes(app) -> list:
    out: list = []

    def walk(routes, prefix: str = "") -> None:
        for route in routes:
            inner = getattr(route, "original_router", None)
            if inner is not None:
                ctx = getattr(route, "include_context", None)
                walk(inner.routes, prefix + (getattr(ctx, "prefix", "") or ""))
                continue
            if prefix and getattr(route, "path", None) is not None:
                route = copy.copy(route)
                route.path = prefix + route.path
            out.append(route)

    walk(app.router.routes)
    return out
