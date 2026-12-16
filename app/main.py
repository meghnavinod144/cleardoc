"""ClearDoc API — entry point.

This file defines our web API: the "front door" of the backend.
Run it with:  uvicorn app.main:app --reload
"""

import json
import uuid
from pathlib import Path

from fastapi import Depends, FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import auth, extraction, llm, ocr, rag, speech
from app.database import Base, SessionLocal, engine
from app.models import Chunk, Document, User

# Create any tables that don't exist yet (reads the models' definitions).
Base.metadata.create_all(bind=engine)

from fastapi.staticfiles import StaticFiles  # noqa: E402

app = FastAPI(
    title="ClearDoc API",
    description="Understand everyday documents: upload, explain, guide.",
    version="0.2.0",
)

UPLOAD_DIR = Path("data/uploads")
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

ALLOWED_TYPES = {"application/pdf", "image/jpeg", "image/png"}
MAX_BYTES = 10 * 1024 * 1024  # 10 MB

# Serve the frontend's extra files (manifest, icons) under /static.
app.mount("/static", StaticFiles(directory="app/static"), name="static")


def get_db():
    """Dependency: hand each request its own database session,
    and guarantee it's closed afterwards, even if the request crashes."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


@app.get("/")
def home():
    """Serve the frontend: one HTML page, from this same server."""
    return FileResponse("app/static/index.html")


@app.get("/health")
def health() -> dict:
    """Liveness check: monitoring systems call this to ask 'are you up?'"""
    return {"status": "ok", "service": "cleardoc-api", "version": "0.2.0"}


# ------------------------------------------------------------------ auth --

class Credentials(BaseModel):
    email: str
    password: str


@app.post("/auth/signup", status_code=201)
def signup(body: Credentials, request: Request, db: Session = Depends(get_db)) -> dict:
    auth.rate_limit(request)
    if len(body.password) < 8:
        raise HTTPException(status_code=422, detail="Password must be at least 8 characters.")
    email = body.email.strip().lower()
    if db.query(User).filter(User.email == email).first():
        raise HTTPException(status_code=409, detail="An account with this email already exists.")
    user = User(id=str(uuid.uuid4()), email=email,
                password_hash=auth.hash_password(body.password))
    db.add(user)
    db.commit()
    return {"token": auth.create_token(user.id)}


@app.post("/auth/login")
def login(body: Credentials, request: Request, db: Session = Depends(get_db)) -> dict:
    auth.rate_limit(request)
    user = db.query(User).filter(User.email == body.email.strip().lower()).first()
    # Same error for wrong email and wrong password — never reveal
    # which one failed (that would let attackers probe for accounts).
    if user is None or not auth.verify_password(body.password, user.password_hash):
        raise HTTPException(status_code=401, detail="Wrong email or password.")
    return {"token": auth.create_token(user.id)}


def owned_document(document_id: str, user_id: str, db: Session) -> Document:
    """Fetch a document ONLY if it belongs to this user.

    A document that exists but belongs to someone else returns the same
    404 as one that doesn't exist — we never confirm other people's
    documents exist. This one function is the per-user isolation.
    """
    doc = db.get(Document, document_id)
    if doc is None or doc.owner_id != user_id:
        raise HTTPException(status_code=404, detail="Document not found.")
    return doc


@app.post("/documents", status_code=201)
async def upload_document(
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    user_id: str = Depends(auth.current_user_id),
) -> dict:
    """Accept a document (PDF or photo), store the file, record it in the DB."""
    if file.content_type not in ALLOWED_TYPES:
        raise HTTPException(
            status_code=415,
            detail=f"Unsupported file type: {file.content_type}. "
            f"Allowed: PDF, JPEG, PNG.",
        )

    contents = await file.read()
    if len(contents) > MAX_BYTES:
        raise HTTPException(status_code=413, detail="File too large (max 10 MB).")

    doc_id = str(uuid.uuid4())
    extension = Path(file.filename or "upload").suffix.lower()
    destination = UPLOAD_DIR / f"{doc_id}{extension}"
    destination.write_bytes(contents)

    # NEW: record the document in the database — the app's memory.
    record = Document(
        id=doc_id,
        owner_id=user_id,
        original_filename=file.filename or "upload",
        content_type=file.content_type,
        size_bytes=len(contents),
        stored_path=str(destination),
        status="received",
    )
    db.add(record)      # stage the new row
    db.commit()         # actually write it (like Git commit: make it permanent)

    return {
        "document_id": doc_id,
        "original_filename": record.original_filename,
        "size_bytes": record.size_bytes,
        "status": record.status,
    }


@app.post("/documents/{document_id}/ocr")
def run_ocr(document_id: str, db: Session = Depends(get_db),
            user_id: str = Depends(auth.current_user_id)) -> dict:
    """Run OCR on a stored document: pixels in, text out.

    Separate endpoint (instead of OCR-inside-upload) so uploads stay fast
    and OCR failures can be retried without re-uploading.
    """
    doc = owned_document(document_id, user_id, db)
    result = ocr.extract_text(doc.stored_path)

    # Save the outcome + move the bookmark (status) forward.
    doc.raw_text = result["text"]
    doc.ocr_confidence = result["confidence"]
    doc.status = "ocr_done"
    db.commit()

    return {
        "document_id": doc.id,
        "status": doc.status,
        "confidence": result["confidence"],
        "word_count": result["word_count"],
        "text_preview": result["text"][:400],
    }


@app.post("/documents/{document_id}/extract")
def run_extraction(document_id: str, db: Session = Depends(get_db),
                   user_id: str = Depends(auth.current_user_id)) -> dict:
    """Turn the OCR text blob into labeled, validated fields (via the LLM)."""
    doc = owned_document(document_id, user_id, db)
    if doc.status != "ocr_done" or not doc.raw_text:
        raise HTTPException(
            status_code=409,  # 409 Conflict: valid request, wrong state
            detail=f"Document must be OCR'd first (current status: {doc.status}).",
        )

    try:
        kind, fields = extraction.extract_fields(doc.raw_text)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error))
    except Exception as error:  # provider/network failure → named, not a 500
        raise HTTPException(status_code=502, detail=f"LLM provider error: {error}")

    payload = {"document_kind": kind, **fields.model_dump()}
    doc.extracted_fields = json.dumps(payload)
    doc.status = "extracted"
    db.commit()

    return {
        "document_id": doc.id,
        "status": doc.status,
        "fields": payload,
    }


@app.post("/documents/{document_id}/index")
def index_document(document_id: str, db: Session = Depends(get_db),
                   user_id: str = Depends(auth.current_user_id)) -> dict:
    """Chunk the document text and store each chunk with its embedding.
    After this, the document is ready to answer questions."""
    doc = owned_document(document_id, user_id, db)
    if not doc.raw_text:
        raise HTTPException(status_code=409, detail="Run OCR first.")

    # Re-indexing? Clear old chunks so we never store duplicates.
    db.query(Chunk).filter(Chunk.document_id == document_id).delete()

    pieces = rag.chunk_text(doc.raw_text)
    embedder_name, vectors = rag.embed_chunks(pieces)
    for position, (piece, vector) in enumerate(zip(pieces, vectors)):
        db.add(Chunk(
            id=str(uuid.uuid4()),
            document_id=document_id,
            position=position,
            text=piece,
            embedding=json.dumps({"embedder": embedder_name, "vector": vector}),
        ))
    doc.status = "ready"

    # PRIVACY: the original file is no longer needed — raw_text and
    # chunks carry everything. Delete it so a breach of storage can't
    # leak the user's actual document image.
    if doc.stored_path:
        Path(doc.stored_path).unlink(missing_ok=True)
        doc.stored_path = ""
    db.commit()
    return {"document_id": document_id, "chunks_indexed": len(pieces), "status": doc.status}


@app.post("/transcribe")
async def transcribe_audio(file: UploadFile = File(...)) -> dict:
    """Fallback voice input: audio in, text out (browser path is primary)."""
    if not speech.available():
        raise HTTPException(
            status_code=503,
            detail="Server speech model not installed; use a browser with "
            "built-in speech recognition (Chrome), or install a Vosk model.",
        )
    audio = await file.read()
    try:
        return {"text": speech.transcribe(audio)}
    except Exception as error:
        raise HTTPException(status_code=422, detail=f"Could not transcribe: {error}")


class AskRequest(BaseModel):
    question: str
    language: str = "English"  # the user's preferred answer language


@app.post("/documents/{document_id}/ask")
def ask_question(document_id: str, body: AskRequest, db: Session = Depends(get_db),
                 user_id: str = Depends(auth.current_user_id)) -> dict:
    """RAG in action: retrieve the relevant chunks, answer ONLY from them."""
    doc = owned_document(document_id, user_id, db)
    if doc.status != "ready":
        raise HTTPException(status_code=409, detail=f"Index the document first (status: {doc.status}).")

    rows = db.query(Chunk).filter(Chunk.document_id == document_id).all()
    stored = []
    for r in rows:
        saved = json.loads(r.embedding)
        if isinstance(saved, list):  # saved before vectors carried a name
            saved = {"embedder": "words", "vector": saved}
        stored.append({"text": r.text, "position": r.position,
                       "embedding": saved["vector"], "embedder": saved["embedder"]})

    search, retrieved = rag.retrieve(body.question, stored, top_k=3)
    prompt = rag.build_answer_prompt(body.question, retrieved, body.language)
    try:
        answer = llm.get_llm().complete(prompt)
    except Exception as error:  # provider failure → named, not a bare 500
        raise HTTPException(status_code=502, detail=f"LLM provider error: {error}")

    return {
        "document_id": document_id,
        "question": body.question,
        "answer": answer,
        "search": search,  # "meaning" or "words"
        # Citations: exactly which excerpts the answer is grounded in.
        "sources": [
            {"excerpt": c["position"], "score": c["score"], "text": c["text"]}
            for c in retrieved
        ],
    }


@app.get("/documents/{document_id}")
def get_document(document_id: str, db: Session = Depends(get_db),
                 user_id: str = Depends(auth.current_user_id)) -> dict:
    """Look up ONE document by its id — the payoff of returning document_id."""
    doc = owned_document(document_id, user_id, db)
    return {
        "document_id": doc.id,
        "original_filename": doc.original_filename,
        "content_type": doc.content_type,
        "size_bytes": doc.size_bytes,
        "status": doc.status,
        "created_at": doc.created_at.isoformat(),
    }


@app.get("/documents")
def list_documents(db: Session = Depends(get_db),
                   user_id: str = Depends(auth.current_user_id)) -> list[dict]:
    """List recent documents, newest first."""
    docs = db.execute(
        select(Document).where(Document.owner_id == user_id)
        .order_by(Document.created_at.desc()).limit(50)
    ).scalars()
    return [
        {"document_id": d.id, "original_filename": d.original_filename,
         "status": d.status, "created_at": d.created_at.isoformat()}
        for d in docs
    ]
