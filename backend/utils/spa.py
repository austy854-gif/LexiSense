"""Serve the built frontend from the single-container API process."""

from pathlib import Path

from fastapi.responses import FileResponse, JSONResponse

from utils.env import get_env


def mount_spa(app, root_dir: Path, logger):
    """Register the SPA fallback route when a frontend build exists.

    Registered last so all /api routes take precedence; unknown non-API paths
    fall back to index.html. Returns the configured build directory.
    """
    frontend_build_dir = Path(
        get_env("FRONTEND_BUILD_DIR", str(root_dir / "static"))
    )

    if not (frontend_build_dir / "index.html").is_file():
        logger.info(
            "Frontend build not found; serving API only",
            extra={"dir": str(frontend_build_dir)},
        )
        return frontend_build_dir

    frontend_root = frontend_build_dir.resolve()

    @app.get("/{full_path:path}", include_in_schema=False)
    async def serve_spa(full_path: str):
        if full_path == "api" or full_path.startswith("api/"):
            return JSONResponse({"detail": "Not Found"}, status_code=404)
        candidate = (frontend_root / full_path).resolve()
        if full_path and candidate.is_file() and frontend_root in candidate.parents:
            return FileResponse(candidate)
        # Missing assets (anything with a file extension, or under /static/)
        # get a real 404 instead of index.html; only route-like paths fall
        # back to the SPA shell.
        last = full_path.rsplit("/", 1)[-1]
        if full_path.startswith("static/") or "." in last:
            return JSONResponse({"detail": "Not Found"}, status_code=404)
        return FileResponse(frontend_root / "index.html")

    return frontend_build_dir
