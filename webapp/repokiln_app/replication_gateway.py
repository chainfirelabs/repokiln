"""Read-only in-cluster snapshot server; never expose directly through ingress."""

import hmac
import os
from pathlib import Path
import uuid
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse


def create_app(root=None, token_path=None):
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    root = Path(root or "/mirror/.replication")

    @app.get("/healthz")
    def health():
        return {"status": "ok"}

    @app.get("/{generation}/{path:path}")
    def read(generation: str, path: str, request: Request):
        token = (
            Path(
                token_path
                or os.environ.get("REPLICATION_GATEWAY_TOKEN", "/gateway/token")
            )
            .read_text()
            .strip()
        )
        if len(token) < 32 or not hmac.compare_digest(
            request.headers.get("authorization", ""), "Bearer " + token
        ):
            raise HTTPException(401, "Unauthorized")
        try:
            if str(uuid.UUID(generation)) != generation:
                raise ValueError()
            if path != "manifest.json" and not path.startswith("files/"):
                raise ValueError()
            parts = Path(path).parts
            if not parts or any(p in (".", "..") or p.startswith(".") for p in parts):
                raise ValueError()
            base = root / generation
            candidate = base
            for part in parts:
                candidate = candidate / part
                if candidate.is_symlink():
                    raise ValueError()
            if base.is_symlink() or root.is_symlink() or not candidate.is_file():
                raise ValueError()
            candidate.resolve(strict=True).relative_to(base.resolve(strict=True))
        except (ValueError, OSError):
            raise HTTPException(404, "Snapshot file not found") from None
        return FileResponse(candidate, media_type="application/octet-stream")

    return app
