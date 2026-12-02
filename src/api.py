"""
FastAPI backend for AnonymizationUI.
Endpoints: metadata, config, scan, synthetic generate/download.
Run: uvicorn src.api:app --reload
After pip install: python -m spacy download en_core_web_sm
"""

import io
import json
import logging
import math
import os
from typing import Any, List, Optional, Tuple

import pandas as pd
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from pathlib import Path



try:
    from src.generate_metada import generate_metadata, save_user_metadata_config
    from src.Gaussian_Coupla_syntheticdata_generator import generate_synthetic_data_with_config
except ImportError:
    from generate_metada import generate_metadata, save_user_metadata_config
    from Gaussian_Coupla_syntheticdata_generator import generate_synthetic_data_with_config

from http.cookies import SimpleCookie

from starlette.datastructures import Headers, MutableHeaders

try:
    from src.session_paths import (
        SessionPath, results_root, bind_session, unbind_session, is_valid_session_id,
        new_session_id, clear_current_session, start_purge_thread, SESSION_TTL, session_exists, create_session,
    )
except ImportError:
    from session_paths import (
        SessionPath, results_root, bind_session, unbind_session, is_valid_session_id,
        new_session_id, clear_current_session, start_purge_thread, SESSION_TTL, session_exists, create_session,
    )

app = FastAPI(title="AnonymizationUI API")



# --- Per-session isolation + embedding hardening ------------------------------------------
# CORS is off unless SAFE_CORS_ORIGINS is set (comma separated). Same-origin use (UI served by
# this app, or behind a reverse proxy next to CKAN) needs no CORS at all.
_cors = [o.strip() for o in os.environ.get("SAFE_CORS_ORIGINS", "").split(",") if o.strip()]
if _cors:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=_cors,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

_COOKIE = "safe_session"
_PUBLIC_PREFIX = os.environ.get("SAFE_PUBLIC_PREFIX", "").rstrip("/")  # e.g. /anonymize (Traefik StripPrefix)
_COOKIE_PATH = _PUBLIC_PREFIX or "/"
_HEADER = "x-safe-session"  # embed mode: token sent as header, so no (third-party) cookies are needed
_COOKIE_SAMESITE = os.environ.get("SAFE_COOKIE_SAMESITE", "lax")  # "none" only for cross-site framing (needs HTTPS)
_COOKIE_SECURE = os.environ.get("SAFE_COOKIE_SECURE", "0") == "1"


def _frame_ancestors(value: str) -> str:
    """'self https://ckan.example.org' -> \"'self' https://ckan.example.org\" (keywords get their CSP quotes)."""
    out = []
    for tok in value.split():
        tok = tok.strip("'\"")
        out.append("'%s'" % tok if tok in ("self", "none") else tok)
    return " ".join(out) or "'self'"


_FRAME_ANCESTORS = _frame_ancestors(os.environ.get("SAFE_FRAME_ANCESTORS", "self"))


class _SessionAndHeaders:
    """Pure ASGI middleware (no BaseHTTPMiddleware/call_next, whose behaviour differs between Starlette releases).

    - binds every /api/ request to its own results folder (cookie in standalone mode, X-SAFE-Session header
      in embed mode) - see session_paths.py
    - adds the frame-ancestors CSP and hardening headers to every response
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope["path"]
        headers = Headers(scope=scope)
        is_api = path.startswith("/api/")
        token, new_sid = None, None

        if is_api and path != "/api/session/new":
            hdr = headers.get(_HEADER)
            if hdr is not None:  # embed mode: only tokens issued by this server are accepted
                if not session_exists(hdr):
                    await JSONResponse({"detail": "session_expired"}, status_code=401)(scope, receive, send)
                    return
                sid = hdr
            else:                # standalone mode: first-party cookie
                sid = _read_cookie(headers.get("cookie"), _COOKIE)
                if not is_valid_session_id(sid):
                    sid = new_sid = new_session_id()
            token = bind_session(sid)

        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                out = MutableHeaders(scope=message)
                out["Content-Security-Policy"] = "frame-ancestors " + _FRAME_ANCESTORS
                out["X-Content-Type-Options"] = "nosniff"
                if is_api:
                    out["Cache-Control"] = "no-store"
                if new_sid:
                    out.append("Set-Cookie", _session_cookie(new_sid))
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            if token is not None:
                unbind_session(token)


def _read_cookie(header, name):
    if not header:
        return None
    try:
        jar = SimpleCookie()
        jar.load(header)
        return jar[name].value if name in jar else None
    except Exception:
        return None


def _session_cookie(sid: str) -> str:
    jar = SimpleCookie()
    jar[_COOKIE] = sid
    morsel = jar[_COOKIE]
    morsel["path"] = _COOKIE_PATH
    morsel["max-age"] = SESSION_TTL
    morsel["httponly"] = True
    morsel["samesite"] = _COOKIE_SAMESITE
    if _COOKIE_SECURE:
        morsel["secure"] = True
    return morsel.OutputString()


app.add_middleware(_SessionAndHeaders)


def _read_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return default


def _resolve_columns(names, columns):
    """The UI trims column names; map them back to the real header names (same rule as the generator)."""
    by_stripped = {str(c).strip(): c for c in columns}
    out = []
    for n in names or []:
        real = n if n in columns else by_stripped.get(str(n).strip())
        if real is not None and real not in out:
            out.append(real)
    return out


@app.get("/api/report/{table}")
def api_report(table: str):
    """Privacy-safe summary of an anonymization run, meant to be stored as resource metadata in CKAN.

    Contains column NAMES, counts, scores, method and versions - never cell values (the Presidio scan details
    with the actual PII values stay in the browser and are not part of this report)."""
    if not table or _safe_basename(table) != table:
        raise HTTPException(status_code=400, detail="Invalid table name")
    synth = os.path.join(_SYNTHETIC_DIR, f"synthetic_{table}.csv")
    if not os.path.isfile(synth):
        raise HTTPException(status_code=404, detail="No synthetic data for this table")

    columns = [str(c) for c in pd.read_csv(synth, nrows=0).columns]
    rows = sum(len(chunk) for chunk in pd.read_csv(synth, usecols=[0], chunksize=100000))
    cfg = _read_json(os.path.join(SessionPath("meta_data"), f"{table}_config.json"), {})
    run = _read_json(os.path.join(_SCORES_DIR, f"score_{table}.json"), {})
    exempt = _resolve_columns(cfg.get("exempt_columns"), columns)
    forced = [c for c in _resolve_columns(cfg.get("force_pii_columns"), columns) if c not in exempt]

    return {
        "schema": "safe-anonymization-report/1",
        "method": "Synthetic data generation (SDV " + str(run.get("synthesizer") or "GaussianCopulaSynthesizer") + ")",
        "tool": {
            "name": "SAFE-Service",
            "safe_version": os.environ.get("SAFE_VERSION") or None,
            "sdv_version": run.get("sdv_version"),
        },
        "created": run.get("created"),
        "table": table,
        "rows": rows,
        "columns": columns,
        "treatment": {
            "columns_synthesized": [c for c in columns if c not in exempt],
            "columns_copied_unchanged": exempt,   # exempt columns are copied back from the original
            "pii_flagged_columns": forced,        # columns the user confirmed as PII
        },
        "quality": {"overall_score": run.get("overall_score"), "properties": run.get("properties") or {}},
    }


@app.on_event("startup")
def _start_session_purger():
    start_purge_thread()


@app.post("/api/session/clear")
def api_session_clear():
    """Delete this session's raw uploads, configs and results (called after hand-over to CKAN)."""
    return {"cleared": clear_current_session()}


@app.post("/api/session/new")
def api_session_new():
    """Issue a session token for embed mode (client sends it back as X-SAFE-Session)."""
    return {"session_id": create_session()}




@app.on_event("startup")
def _check_presidio():
    """Verify Presidio is available at startup. Log clear instructions if not."""
    try:
        from presidio_analyzer import AnalyzerEngine
        _ = AnalyzerEngine()
        logging.info("Presidio AnalyzerEngine initialized successfully")
    except ImportError:
        logging.warning(
            "presidio_analyzer not installed. Run: pip install presidio-analyzer spacy && python -m spacy download en_core_web_sm"
        )
    except (OSError, Exception) as e:
        msg = str(e).lower()
        if "en_core" in msg or "spacy" in msg or "model" in msg:
            logging.warning("spacy language model missing. Run: python -m spacy download en_core_web_sm")
        else:
            logging.warning("Presidio init failed: %s", e)


_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SYNTHETIC_DIR = SessionPath("GaussianCopula_results", "synthetic_data")
_SCORES_DIR = SessionPath("GaussianCopula_results", "overall_scores")
_UPLOADED_DATA_DIR = SessionPath("uploaded_data")
_UI_DIR = os.path.join(_PROJECT_ROOT, "ui")
_SRC_DIR = os.path.join(_PROJECT_ROOT, "src")
_MAX_CELL_LENGTH = 10_000  # truncate cells longer than this for Presidio


def _safe_basename(filename: str) -> str:
    """Strip any directory part from a client-supplied upload filename (path traversal guard)."""
    return os.path.basename((filename or "").replace("\\", "/")) or "upload"


def _confine(path: str) -> str:
    """Only allow paths inside the current session workspace (the *_path endpoints took arbitrary server paths)."""
    root = os.path.realpath(str(results_root()))
    real = os.path.realpath(path)
    if real != root and not real.startswith(root + os.sep):
        raise HTTPException(status_code=403, detail="Path outside the session workspace")
    return real


def _json_safe(value: Any):
    """Recursively convert NaN/Inf floats to None for JSON-safe responses."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {k: _json_safe(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_json_safe(v) for v in value]
    return value


class MetadataGenerateRequest(BaseModel):
    input_path: str
    table_name: Optional[str] = None  # If set, only process this table


class MetadataGenerateFromUploadedRequest(BaseModel):
    """Generate metadata from results/uploaded_data. No path needed."""
    table_name: Optional[str] = None  # If set, only process this table; else all


class ConfigSaveRequest(BaseModel):
    source_file_path: str
    user_config: dict


class SyntheticGenerateRequest(BaseModel):
    input_path: Optional[str] = None  # Default: results/uploaded_data


class ScanRequest(BaseModel):
    """Request body for PII scan. Accepts flexible types; backend normalizes to strings."""
    headers: Optional[List[Any]] = None
    rows: Optional[List[List[Any]]] = None


@app.post("/api/metadata/generate")
def api_metadata_generate(req: MetadataGenerateRequest):
    """Generate SDV metadata for CSVs in the given folder. Returns status report."""
    path = _confine(req.input_path)
    if not os.path.exists(path):
        raise HTTPException(status_code=400, detail=f"Input path not found: {path}")
    if os.path.isfile(path):
        path = os.path.dirname(path)
    return generate_metadata(path, table_name=req.table_name)


@app.post("/api/metadata/generate-from-uploaded")
def api_metadata_generate_from_uploaded(req: Optional[MetadataGenerateFromUploadedRequest] = None):
    """Generate metadata for tables in results/uploaded_data. Body: { table_name?: string }."""
    os.makedirs(_UPLOADED_DATA_DIR, exist_ok=True)
    table_name = req.table_name if req else None
    return generate_metadata(_UPLOADED_DATA_DIR, table_name=table_name)


@app.post("/api/metadata/generate-from-upload")
def api_metadata_generate_from_upload(files: List[UploadFile] = File(...)):
    """
    Upload CSV/Excel files, persist to results/uploaded_data, then generate metadata.
    Excel files are converted to CSV for later synthetic generation.
    Returns the same status report as generate_metadata.
    """
    supported = (".csv", ".xls", ".xlsx")
    valid_files = [f for f in files if f.filename and f.filename.lower().endswith(supported)]
    if not valid_files:
        raise HTTPException(status_code=400, detail="No CSV or Excel files provided")

    os.makedirs(_UPLOADED_DATA_DIR, exist_ok=True)
    for f in valid_files:
        content = f.file.read()
        ext = os.path.splitext(f.filename)[1].lower()
        base_name = os.path.splitext(_safe_basename(f.filename))[0]
        csv_path = os.path.join(_UPLOADED_DATA_DIR, f"{base_name}.csv")
        if ext == ".csv":
            with open(csv_path, "wb") as out:
                out.write(content)
        else:
            df = pd.read_excel(io.BytesIO(content))
            df.to_csv(csv_path, index=False)
    return generate_metadata(_UPLOADED_DATA_DIR)


@app.post("/api/config/save")
def api_config_save(req: ConfigSaveRequest):
    """Save user config (exempt_columns, force_pii_columns) for a table."""
    return save_user_metadata_config(req.source_file_path, req.user_config)


@app.post("/api/anonymize")
def api_anonymize(
    files: List[UploadFile] = File(...),
    user_config: Optional[str] = Form(None),
    config_for_table: Optional[str] = Form(None),
):
    """
    One-click anonymization: upload files → generate metadata → save config → GaussianCopula synthesis.
    FormData: files (multipart), user_config (JSON string), config_for_table (e.g. "mydata.csv").
    """
    supported = (".csv", ".xls", ".xlsx")
    valid_files = [f for f in files if f.filename and f.filename.lower().endswith(supported)]
    if not valid_files:
        raise HTTPException(status_code=400, detail="No CSV or Excel files provided")

    os.makedirs(_UPLOADED_DATA_DIR, exist_ok=True)

    # 1. Save files to results/uploaded_data
    for f in valid_files:
        content = f.file.read()
        ext = os.path.splitext(f.filename)[1].lower()
        base_name = os.path.splitext(_safe_basename(f.filename))[0]
        csv_path = os.path.join(_UPLOADED_DATA_DIR, f"{base_name}.csv")
        if ext == ".csv":
            with open(csv_path, "wb") as out:
                out.write(content)
        else:
            df = pd.read_excel(io.BytesIO(content))
            df.to_csv(csv_path, index=False)

    # 2. Generate metadata
    meta_report = generate_metadata(_UPLOADED_DATA_DIR)
    if meta_report.get("status") == "error":
        raise HTTPException(status_code=500, detail=meta_report.get("summary", "Metadata generation failed"))

    # 3. Save user config if provided
    if user_config and config_for_table:
        try:
            cfg = json.loads(user_config)
            if isinstance(cfg, dict):
                save_user_metadata_config(config_for_table, cfg)
        except json.JSONDecodeError:
            logging.warning("Invalid user_config JSON in /api/anonymize, skipping config save")

    # 4. Run GaussianCopula synthesis
    synth_report = generate_synthetic_data_with_config(_UPLOADED_DATA_DIR)
    safe_report = _json_safe(synth_report)
    return {
        "status": safe_report.get("status", "unknown"),
        "processed_files": safe_report.get("processed_files", []),
        "errors": safe_report.get("errors", []),
        "summary": safe_report.get("summary", ""),
    }


def _normalize_scan_input(headers: Optional[List[Any]], rows: Optional[List[List[Any]]]) -> Tuple[List[str], List[List[str]]]:
    """Normalize headers and rows for Presidio: all strings, bounded length, consistent row length."""
    h = list(headers) if headers else []
    r = list(rows) if rows else []
    if not h:
        h = [f"col_{i}" for i in range(max((len(row) for row in r), default=1))]
    headers_out = [str(x) if x is not None and not (isinstance(x, float) and pd.isna(x)) else "" for x in h]
    ncols = len(headers_out)

    def _cell(v: Any) -> str:
        if v is None or (isinstance(v, float) and pd.isna(v)):
            return ""
        s = str(v).strip()
        if len(s) > _MAX_CELL_LENGTH:
            return s[:_MAX_CELL_LENGTH]
        return s

    rows_out = []
    for row in r:
        if not isinstance(row, (list, tuple)):
            continue
        arr = list(row)[:ncols]
        while len(arr) < ncols:
            arr.append("")
        rows_out.append([_cell(c) for c in arr])
    return headers_out, rows_out


@app.post("/api/scan")
def api_scan(req: ScanRequest):
    """PII scan using Presidio. Expects { headers, rows } from Step 2. Data is normalized before analysis."""
    headers_norm, rows_norm = _normalize_scan_input(req.headers, req.rows)
    if not headers_norm or not rows_norm:
        raise HTTPException(status_code=400, detail="headers and rows are required and must not be empty")

    try:
        from presidio_analyzer import AnalyzerEngine
    except ImportError as e:
        logging.exception("presidio_analyzer import failed")
        raise HTTPException(
            status_code=500,
            detail="presidio_analyzer not installed. Run: pip install presidio-analyzer spacy && python -m spacy download en_core_web_sm",
        ) from e

    try:
        analyzer = AnalyzerEngine()
    except (OSError, Exception) as e:
        msg = str(e).lower()
        if "en_core" in msg or "spacy" in msg or "model" in msg:
            raise HTTPException(
                status_code=500,
                detail="spacy language model missing. Run: python -m spacy download en_core_web_sm",
            ) from e
        logging.exception("AnalyzerEngine init failed")
        raise HTTPException(status_code=500, detail=f"Presidio init failed: {str(e)}") from e

    df = pd.DataFrame(rows_norm, columns=headers_norm)
    findings = []
    try:
        for col in df.columns:
            if df[col].dtype in ("object", "string"):
                for idx, value in df[col].items():
                    s = str(value).strip() if value is not None and not (isinstance(value, float) and pd.isna(value)) else ""
                    if not s:
                        continue
                    try:
                        for r in analyzer.analyze(text=s, language="en"):
                            findings.append({
                                "row": int(idx),
                                "column": str(col),
                                "value": s,
                                "pii_type": r.entity_type,
                                "confidence": float(r.score),
                            })
                    except Exception as e:
                        logging.warning("Presidio analyze failed for cell (%s, %s): %s", idx, col, e)
                        continue
    except Exception as e:
        logging.exception("Presidio scan failed")
        raise HTTPException(status_code=500, detail=f"Scan failed: {str(e)}") from e

    summary = {
        "total": len(findings),
        "columns": len({f["column"] for f in findings}),
        "highConfidence": len([f for f in findings if f["confidence"] >= 0.9]),
    }
    return {"summary": summary, "details": findings}


@app.post("/api/synthetic/generate")
def api_synthetic_generate(req: SyntheticGenerateRequest):
    """Run GaussianCopula synthesis. Uses results/uploaded_data if input_path not given."""
    path = _confine(req.input_path) if req.input_path else _UPLOADED_DATA_DIR
    if not os.path.exists(path):
        raise HTTPException(status_code=400, detail=f"Input path not found: {path}")
    return generate_synthetic_data_with_config(path)


@app.get("/api/synthetic/{table}", response_class=PlainTextResponse)
def api_synthetic_csv(table: str):
    """Return synthetic CSV for the given table name."""
    safe = "".join(c for c in table if c.isalnum() or c in "._-").strip() or "table"
    path = os.path.join(_SYNTHETIC_DIR, f"synthetic_{safe}.csv")
    if not os.path.isfile(path):
        raise HTTPException(status_code=404, detail=f"Synthetic file not found: {safe}")
    with open(path, "r", encoding="utf-8") as f:
        return f.read()


@app.get("/api/uploaded-tables")
def api_uploaded_tables():
    """List table names (filenames without .csv) in results/uploaded_data."""
    if not os.path.isdir(_UPLOADED_DATA_DIR):
        return {"tables": []}
    tables = []
    for f in os.listdir(_UPLOADED_DATA_DIR):
        if f.lower().endswith(".csv"):
            tables.append(os.path.splitext(f)[0])
    return {"tables": tables}


@app.get("/api/synthetic-tables")
def api_synthetic_tables():
    """List table names that have generated synthetic data, with quality scores when available."""
    if not os.path.isdir(_SYNTHETIC_DIR):
        return {"tables": [], "scores": {}}
    tables = []
    prefix = "synthetic_"
    suffix = ".csv"
    for f in os.listdir(_SYNTHETIC_DIR):
        if f.lower().endswith(suffix) and f.lower().startswith(prefix):
            name = f[len(prefix):-len(suffix)]
            tables.append(name)
    scores = {}
    if os.path.isdir(_SCORES_DIR):
        for t in tables:
            score_path = os.path.join(_SCORES_DIR, f"score_{t}.csv")
            if os.path.isfile(score_path):
                try:
                    df = pd.read_csv(score_path)
                    if "overall_score" in df.columns and len(df) > 0:
                        scores[t] = float(df["overall_score"].iloc[0])
                except Exception:
                    pass
    return {"tables": tables, "scores": scores}


@app.delete("/api/delete-all")
def api_delete_all():
    """
    Delete all raw uploaded data and all generated results (synthetic data,
    metadata, scores, quality reports). Leaves empty directories in place.
    Returns a summary of how many files were removed.
    """
    import shutil
 
    dirs_to_clear = [
        _UPLOADED_DATA_DIR,
        _SYNTHETIC_DIR,
        _SCORES_DIR,
        SessionPath("GaussianCopula_results", "quality_reports"),
        SessionPath("meta_data"),
    ]
 
    removed = 0
    errors = []
 
    for d in dirs_to_clear:
        if not os.path.isdir(d):
            continue
        for entry in os.listdir(d):
            full = os.path.join(d, entry)
            try:
                if os.path.isfile(full) or os.path.islink(full):
                    os.remove(full)
                    removed += 1
                elif os.path.isdir(full):
                    shutil.rmtree(full)
                    removed += 1
            except Exception as e:
                errors.append(f"{full}: {str(e)}")
 
    return {
        "status": "ok" if not errors else "partial",
        "removed": removed,
        "errors": errors,
        "message": f"Deleted {removed} file(s)/folder(s)." + (f" {len(errors)} error(s)." if errors else ""),
    }



@app.get("/")
def _root():
    """Redirect to UI for single-origin dev experience."""
    return RedirectResponse(url=_PUBLIC_PREFIX + "/ui/index.html")


if os.path.isdir(_UI_DIR):
    app.mount("/ui", StaticFiles(directory=_UI_DIR, html=True), name="ui")
if os.path.isdir(_SRC_DIR):
    app.mount("/src", StaticFiles(directory=_SRC_DIR), name="src")
