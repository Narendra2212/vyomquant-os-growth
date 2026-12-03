"""Import the application and report the connector registry.

A file rather than `python -c`, because the quoting needed to pass a one-liner through
PowerShell into WSL into bash into Python is its own source of bugs.
"""

import os

os.environ.setdefault("GROWTH_API_KEY", "k")
os.environ.setdefault("ADMIN_PASSWORD", "p")
os.environ.setdefault("ADMIN_USER", "admin")
os.environ.setdefault("PRODUCT_WEBHOOK_SECRET", "s")
os.environ.setdefault("SMTP_FROM", "n@vyomquant.in")

from growth_api.app import main, publishing  # noqa: E402

print("IMPORT_OK")
print("live connectors:", sorted(publishing.CONNECTORS) or "(none, all off by default)")
routes = sorted(r.path for r in main.app.routes if getattr(r, "path", "").startswith("/admin"))
print("accounts route present:", "/admin/publishing/accounts" in routes)
print("composer route present:", "/admin/creative/composer" in routes)
print("video route present:", "/admin/video" in routes)
