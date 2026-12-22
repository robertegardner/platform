from contextlib import asynccontextmanager
import hmac
import os
import threading

import numpy as np
from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse
from faster_whisper import WhisperModel

MODEL = os.getenv("WHISPER_MODEL", "small.en")
DEVICE = os.getenv("WHISPER_DEVICE", "cuda")
COMPUTE = os.getenv("WHISPER_COMPUTE", "float16")
MAX_UPLOAD_BYTES = int(os.getenv("WHISPER_MAX_UPLOAD_BYTES", str(10 << 20)))  # 10 MB
MAX_CONCURRENT = max(1, int(os.getenv("WHISPER_MAX_CONCURRENT", "1")))
DEFAULT_FORBIDDEN_TOKENS = frozenset({"", "change-me", "changeme"})

_model = None
_model_lock = threading.Lock()
_TRANSCRIBE_SEM = threading.BoundedSemaphore(MAX_CONCURRENT)


def require_token() -> str:
    """Require a non-default WHISPER_TOKEN secret."""
    token = os.getenv("WHISPER_TOKEN", "").strip()
    if token in DEFAULT_FORBIDDEN_TOKENS:
        raise RuntimeError("WHISPER_TOKEN must be set to a non-default secret")
    return token


def _check_bearer(auth_header: str, expected_token: str) -> bool:
    return hmac.compare_digest(auth_header or "", f"Bearer {expected_token}")


def get_model():
    global _model
    with _model_lock:
        if _model is None:
            print(f"[whisper] loading {MODEL} on {DEVICE}/{COMPUTE}...", flush=True)
            _model = WhisperModel(MODEL, device=DEVICE, compute_type=COMPUTE)
            print("[whisper] ready", flush=True)
        return _model


@asynccontextmanager
async def lifespan(_app: FastAPI):
    require_token()
    get_model()
    yield


app = FastAPI(lifespan=lifespan)


@app.middleware("http")
async def _auth_and_size_guard(request: Request, call_next):
    """Reject unauthenticated or oversized requests BEFORE FastAPI parses multipart."""
    if request.url.path == "/health":
        return await call_next(request)
    try:
        expected = require_token()
    except RuntimeError:
        return JSONResponse({"detail": "service not configured"}, status_code=503)
    if not _check_bearer(request.headers.get("authorization", ""), expected):
        return JSONResponse({"detail": "bad token"}, status_code=401)
    cl = request.headers.get("content-length")
    if cl is not None:
        try:
            length = int(cl)
        except ValueError:
            return JSONResponse({"detail": "invalid content-length"}, status_code=400)
        if length < 0:
            return JSONResponse({"detail": "invalid content-length"}, status_code=400)
        if length > MAX_UPLOAD_BYTES:
            return JSONResponse({"detail": "payload too large"}, status_code=413)
    return await call_next(request)


@app.get("/health")
def health():
    return {"ok": True, "model": MODEL, "device": DEVICE}


@app.post("/transcribe")
def transcribe(
    audio: UploadFile = File(...),
    sample_rate: int = 16000,
):
    if sample_rate != 16000:
        raise HTTPException(400, "expected 16kHz")
    raw = audio.file.read(MAX_UPLOAD_BYTES + 1)
    if len(raw) > MAX_UPLOAD_BYTES:
        raise HTTPException(413, "audio too large")
    if len(raw) % 2 != 0:
        raise HTTPException(400, "expected 16-bit PCM")
    pcm = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    model = get_model()
    with _TRANSCRIBE_SEM:
        segments, info = model.transcribe(
            pcm,
            language="en",
            beam_size=1,
            vad_filter=True,
            vad_parameters={"min_silence_duration_ms": 400},
            condition_on_previous_text=False,
            no_speech_threshold=0.55,
        )
        text = " ".join(s.text.strip() for s in segments).strip()
    return {
        "text": text,
        "duration": info.duration,
        "lang_prob": info.language_probability,
    }
