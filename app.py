"""Compliance & Risk Agent — the whole backend in one module.

Flow: upload PDFs -> semantic retrieval (API embeddings + SQLite cosine, lexical fallback) ->
an LLM returns a structured Pydantic ``AgentAnswer`` -> auto-draft one Finding + one Risk ->
citation guard -> a human approves the finding and grades the residual risk.

Sections, in order:
  1. Config     — env-driven settings; LLM provider auto-detected from the .env key
  2. Schemas    — the AgentAnswer structured-output contract
  3. Store      — SQLite system-of-record + embedding blobs + PDF ingest
  4. Agent      — LangChain tools + LangGraph graph (retrieve -> analyze -> draft -> guard)
  5. Approvals  — human-in-the-loop gate
  6. API        — FastAPI app + static SPA
"""
from array import array
import io
import json
import logging
import math
import os
import re
import sqlite3
import sys
import time
import warnings
from contextlib import contextmanager
from functools import lru_cache
from typing import List, Literal, Optional

# langchain-openai's structured-output wrapper triggers a benign pydantic
# serializer warning about its internal `parsed` field; the returned data is
# correct. Silence just that one so real warnings stay visible.
warnings.filterwarnings("ignore", message=r"Pydantic serializer warnings",
                        category=UserWarning, module=r"pydantic\..*")

from fastapi import FastAPI, HTTPException, UploadFile
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from langchain_core.tools import tool
from langgraph.graph import END, StateGraph
from pydantic import BaseModel, Field
from pypdf import PdfReader
from starlette.responses import Response
from typing_extensions import TypedDict

# =============================================================================
# 1. Config  —  drop ONE provider key into .env and that provider is used
# =============================================================================
log = logging.getLogger("grc")

_ROOT = os.path.dirname(os.path.abspath(__file__))

# Load .env by ABSOLUTE path so it is found no matter what directory the server
# (or a test, IDE run config, systemd unit, …) is started from. `load_dotenv()`
# with no argument only searches upward from the current working directory, which
# is the usual reason a key in .env silently fails to take effect.
try:
    from dotenv import load_dotenv

    _dotenv_path = os.path.join(_ROOT, ".env")
    _dotenv_loaded = load_dotenv(_dotenv_path)
except ImportError:  # optional; real environment variables still work
    _dotenv_path, _dotenv_loaded = None, False


def _env(*names: str, default: Optional[str] = None) -> Optional[str]:
    """First non-empty value among the given env var names, else ``default``."""
    for n in names:
        v = os.getenv(n)
        if v and v.strip():
            return v.strip()
    return default


GEMINI_API_KEY = _env("GEMINI_API_KEY", "GOOGLE_API_KEY")
OPENAI_API_KEY = _env("OPENAI_API_KEY")
ANTHROPIC_API_KEY = _env("ANTHROPIC_API_KEY")

# Each LangChain integration reads its own canonical var — mirror ours into them,
# and remove empty keys from os.environ so SDKs do not fail trying to use empty strings.
for _canonical, _value in (
    ("GOOGLE_API_KEY", GEMINI_API_KEY),
    ("OPENAI_API_KEY", OPENAI_API_KEY),
    ("ANTHROPIC_API_KEY", ANTHROPIC_API_KEY),
):
    if _value:
        os.environ[_canonical] = _value
    elif _canonical in os.environ and not os.environ[_canonical].strip():
        del os.environ[_canonical]

GEMINI_MODEL = _env("GEMINI_MODEL", "GRC_GEMINI_MODEL", default="gemini-2.5-flash")
OPENAI_MODEL = _env("OPENAI_MODEL", "GRC_OPENAI_MODEL", default="gpt-4o-mini")
ANTHROPIC_MODEL = _env("ANTHROPIC_MODEL", "GRC_ANTHROPIC_MODEL", default="claude-haiku-4-5-20251001")
OLLAMA_MODEL = _env("OLLAMA_MODEL", "GRC_OLLAMA_MODEL", default="qwen3:8b")
OLLAMA_URL = _env("OLLAMA_URL", "GRC_OLLAMA_URL", default="http://localhost:11434")


def _detect_mode() -> str:
    explicit = os.getenv("GRC_LLM_MODE")
    if explicit and explicit != "auto":
        return explicit
    if GEMINI_API_KEY:
        return "gemini"
    if OPENAI_API_KEY:
        return "openai"
    if ANTHROPIC_API_KEY:
        return "anthropic"
    return "mock"


LLM_MODE = _detect_mode()
# our mode -> (LangChain provider id, model id) for init_chat_model()
_PROVIDER_MAP = {
    "gemini": ("google_genai", GEMINI_MODEL),
    "openai": ("openai", OPENAI_MODEL),
    "anthropic": ("anthropic", ANTHROPIC_MODEL),
    "ollama": ("ollama", OLLAMA_MODEL),
    "mock": ("mock", "mock"),
}
LLM_PROVIDER, LLM_MODEL = _PROVIDER_MAP.get(LLM_MODE, ("mock", "mock"))
LLM_MODEL_KWARGS: dict = {} if LLM_MODE in ("mock", "ollama") else {"temperature": 0}
if LLM_MODE == "ollama":
    LLM_MODEL_KWARGS["base_url"] = OLLAMA_URL


_raw_gemini_embed = _env("GEMINI_EMBEDDING_MODEL", "GRC_GEMINI_EMBEDDING_MODEL",
                          default="models/gemini-embedding-001")
GEMINI_EMBEDDING_MODEL = (
    _raw_gemini_embed if _raw_gemini_embed.startswith("models/")
    else f"models/{_raw_gemini_embed}"
)
OPENAI_EMBEDDING_MODEL = _env("OPENAI_EMBEDDING_MODEL", "GRC_OPENAI_EMBEDDING_MODEL",
                              default="text-embedding-3-small")
EMBEDDING_DIM = int(_env("EMBEDDING_DIM", "GRC_EMBEDDING_DIM", default="768"))


def _embed_backends_to_try() -> list:
    """Ordered list of (backend_id, provider, model_name) for semantic search.

    Returns [] in mock/lexical mode (no network calls); falls back to pure-Python
    lexical scoring over SQLite chunks when no embedding API is available."""
    explicit = (os.getenv("GRC_EMBED_MODE") or "auto").strip().lower()
    if explicit in ("mock", "lexical", "none") or LLM_MODE == "mock":
        return []
    if explicit == "gemini":
        return [(f"gemini:{GEMINI_EMBEDDING_MODEL}:{EMBEDDING_DIM}", "gemini", GEMINI_EMBEDDING_MODEL)] if GEMINI_API_KEY else []
    if explicit == "openai":
        return [(f"openai:{OPENAI_EMBEDDING_MODEL}:{EMBEDDING_DIM}", "openai", OPENAI_EMBEDDING_MODEL)] if OPENAI_API_KEY else []
    backends = []
    if GEMINI_API_KEY:
        backends.append((f"gemini:{GEMINI_EMBEDDING_MODEL}:{EMBEDDING_DIM}", "gemini", GEMINI_EMBEDDING_MODEL))
    if OPENAI_API_KEY:
        backends.append((f"openai:{OPENAI_EMBEDDING_MODEL}:{EMBEDDING_DIM}", "openai", OPENAI_EMBEDDING_MODEL))
    return backends


def llm_status() -> dict:
    """What provider will actually be used, and why — surfaced at startup and at
    GET /api/health so a misconfigured key is obvious instead of silent."""
    keys = [n for n, v in (("gemini", GEMINI_API_KEY), ("openai", OPENAI_API_KEY),
                            ("anthropic", ANTHROPIC_API_KEY)) if v]
    emb = _embed_backends_to_try()
    return {
        "mode": LLM_MODE,
        "provider": LLM_PROVIDER,
        "model": LLM_MODEL,
        "embedding_mode": emb[0][1] if emb else "lexical",
        "embedding_model": emb[0][2] if emb else "lexical",
        "embedding_dim": EMBEDDING_DIM if emb else None,
        "forced_by_GRC_LLM_MODE": bool(os.getenv("GRC_LLM_MODE") and os.getenv("GRC_LLM_MODE") != "auto"),
        "api_keys_detected": keys,
        "dotenv_path": _dotenv_path,
        "dotenv_loaded": _dotenv_loaded,
    }


_status = llm_status()
# Printed to stderr so it always shows in the server console regardless of how
# logging is configured — the fastest way to see what the server will actually do.
if _status["mode"] == "mock" and not _status["forced_by_GRC_LLM_MODE"]:
    print(
        f"[grc] LLM: no API key found (looked in {_dotenv_path}, loaded={_dotenv_loaded}) — "
        f"using the offline 'mock' analyzer. Put GEMINI_API_KEY / OPENAI_API_KEY / "
        f"ANTHROPIC_API_KEY in that .env file for real reasoning.",
        file=sys.stderr,
    )
else:
    print(
        f"[grc] LLM: mode={_status['mode']} provider={_status['provider']} "
        f"model={_status['model']} keys={_status['api_keys_detected'] or 'none'} "
        f"(.env loaded={_dotenv_loaded})",
        file=sys.stderr,
    )

CHUNK_SIZE = int(_env("CHUNK_SIZE", "GRC_CHUNK_SIZE", default="700"))
CHUNK_OVERLAP = int(_env("CHUNK_OVERLAP", "GRC_CHUNK_OVERLAP", default="100"))

DB_PATH = os.getenv("GRC_DB", os.path.join(_ROOT, "data", "grc.db"))
SAMPLE_DOCS = os.path.join(_ROOT, "sample_docs")
os.makedirs(SAMPLE_DOCS, exist_ok=True)
if os.path.isdir(os.path.join(_ROOT, "static")):
    STATIC_DIR = os.path.join(_ROOT, "static")
elif os.path.isdir(os.path.join(_ROOT, "app", "static")):
    STATIC_DIR = os.path.join(_ROOT, "app", "static")
else:
    STATIC_DIR = os.path.join(_ROOT, "static")


# =============================================================================
# 2. Schemas  —  what the LLM must return for every compliance question
# =============================================================================
class Citation(BaseModel):
    filename: str
    chunk_id: int


class FindingDraft(BaseModel):
    title: str
    description: str


class RiskDraft(BaseModel):
    title: str
    description: str
    inherent_score: Literal["Low", "Medium", "High"]


class Drafts(BaseModel):
    finding: FindingDraft
    risk: RiskDraft


class AgentAnswer(BaseModel):
    answer: str = Field(
        ...,
        description=(
            "Direct answer to THIS user question. If the chunks do not address the question, "
            "say so instead of summarizing unrelated document text."
        ),
    )
    citations: List[Citation] = Field(
        default_factory=list,
        description="Evidence used. filename/chunk_id MUST come from the provided chunks — never invent one.",
    )
    has_gap: bool = Field(
        ...,
        description=(
            "True only if THIS question is about compliance/risk AND the evidence shows a gap "
            "relevant to that question. False for greetings, chit-chat, off-topic asks, or when "
            "the chunks do not answer the question."
        ),
    )
    drafts: Optional[Drafts] = Field(
        None, description="A Finding + Risk to draft. Present only when has_gap is true; never set a residual score.",
    )


# =============================================================================
# 3. Store  —  SQLite is the system-of-record; Chroma only holds embeddings
# =============================================================================
_SCHEMA = """
CREATE TABLE IF NOT EXISTS documents (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    filename     TEXT UNIQUE,
    uploaded_at  REAL,
    n_chunks     INTEGER
);
CREATE TABLE IF NOT EXISTS doc_chunks (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    doc_id       INTEGER,
    filename     TEXT,
    chunk_index  INTEGER,
    text         TEXT
);
CREATE TABLE IF NOT EXISTS chunk_embeddings (
    chunk_id     INTEGER PRIMARY KEY,
    model        TEXT,
    vector       BLOB
);
CREATE TABLE IF NOT EXISTS findings (
    id           TEXT PRIMARY KEY,
    title        TEXT,
    description  TEXT,
    citations    TEXT,          -- JSON list of {filename, chunk_id}
    status       TEXT,          -- proposed | official
    created_at   REAL,
    approved_at  REAL
);
CREATE TABLE IF NOT EXISTS risks (
    id             TEXT PRIMARY KEY,
    title          TEXT,
    description    TEXT,
    inherent_score TEXT,        -- Low | Medium | High
    residual_score TEXT,        -- NULL until a human grades it
    mitigation     TEXT,
    finding_id     TEXT,
    status         TEXT,        -- proposed | official
    created_at     REAL,
    approved_at    REAL
);
"""


@contextmanager
def _conn():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db():
    with _conn() as c:
        c.executescript(_SCHEMA)


def reset_db():
    with _conn() as c:
        for t in ("chunk_embeddings", "documents", "doc_chunks", "findings", "risks"):
            c.execute(f"DELETE FROM {t}")
        c.execute("DELETE FROM sqlite_sequence WHERE name IN ('documents','doc_chunks')")


# --- documents / chunks --------------------------------------------------
def add_document(filename, chunks):
    """Insert a document and its chunks. Returns (doc_id, chunk_rows) where
    chunk_rows = [{id, chunk_index, text}, ...] in input order — the caller needs
    those ids to index the chunks into the vector store."""
    with _conn() as c:
        c.execute(
            "DELETE FROM chunk_embeddings WHERE chunk_id IN (SELECT id FROM doc_chunks WHERE filename=?)",
            (filename,),
        )
        c.execute("DELETE FROM doc_chunks WHERE filename=?", (filename,))
        c.execute("DELETE FROM documents WHERE filename=?", (filename,))
        cur = c.execute(
            "INSERT INTO documents(filename, uploaded_at, n_chunks) VALUES (?,?,?)",
            (filename, time.time(), len(chunks)),
        )
        doc_id = cur.lastrowid
        rows = []
        for i, t in enumerate(chunks):
            cur2 = c.execute(
                "INSERT INTO doc_chunks(doc_id, filename, chunk_index, text) VALUES (?,?,?,?)",
                (doc_id, filename, i, t),
            )
            rows.append({"id": cur2.lastrowid, "chunk_index": i, "text": t})
    return doc_id, rows


def get_chunks_by_ids(ids):
    """Fetch chunks by id, preserving the order of `ids` (similarity rank)."""
    if not ids:
        return []
    with _conn() as c:
        placeholders = ",".join("?" * len(ids))
        rows = {
            r["id"]: dict(r)
            for r in c.execute(f"SELECT * FROM doc_chunks WHERE id IN ({placeholders})", ids)
        }
    return [rows[i] for i in ids if i in rows]


def list_documents():
    with _conn() as c:
        return [dict(r) for r in c.execute("SELECT * FROM documents ORDER BY id")]


def all_chunks():
    with _conn() as c:
        return [dict(r) for r in c.execute("SELECT * FROM doc_chunks ORDER BY id")]


def chunk_exists(chunk_id):
    with _conn() as c:
        return c.execute("SELECT 1 FROM doc_chunks WHERE id=?", (chunk_id,)).fetchone() is not None


def document_exists(filename):
    with _conn() as c:
        return c.execute("SELECT 1 FROM documents WHERE filename=?", (filename,)).fetchone() is not None


# --- findings / risks --------------------------------------------------
def _next_id(table, prefix):
    with _conn() as c:
        n = c.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    return f"{prefix}-{n + 1:02d}"


def _finding_by_title(title):
    with _conn() as c:
        r = c.execute("SELECT * FROM findings WHERE title=?", (title,)).fetchone()
        return dict(r) if r else None


def create_finding(title, description, citations):
    existing = _finding_by_title(title)
    if existing:
        return existing["id"]
    fid = _next_id("findings", "FND")
    with _conn() as c:
        c.execute(
            "INSERT INTO findings(id,title,description,citations,status,created_at) VALUES (?,?,?,?,?,?)",
            (fid, title, description, json.dumps(citations), "proposed", time.time()),
        )
    return fid


def _risk_by_title(title):
    with _conn() as c:
        r = c.execute("SELECT * FROM risks WHERE title=?", (title,)).fetchone()
        return dict(r) if r else None


def create_risk(title, description, inherent_score, finding_id):
    existing = _risk_by_title(title)
    if existing:
        return existing["id"]
    rid = _next_id("risks", "RSK")
    with _conn() as c:
        c.execute(
            "INSERT INTO risks(id,title,description,inherent_score,residual_score,finding_id,status,created_at)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (rid, title, description, inherent_score, None, finding_id, "proposed", time.time()),
        )
    return rid


def get_finding(fid):
    with _conn() as c:
        r = c.execute("SELECT * FROM findings WHERE id=?", (fid,)).fetchone()
        return dict(r) if r else None


def get_risk(rid):
    with _conn() as c:
        r = c.execute("SELECT * FROM risks WHERE id=?", (rid,)).fetchone()
        return dict(r) if r else None


def list_findings():
    with _conn() as c:
        rows = [dict(r) for r in c.execute("SELECT * FROM findings ORDER BY id")]
    for r in rows:
        r["citations"] = json.loads(r["citations"] or "[]")
    return rows


def list_risks():
    with _conn() as c:
        return [dict(r) for r in c.execute("SELECT * FROM risks ORDER BY id")]


def _set_finding_official(fid):
    with _conn() as c:
        c.execute("UPDATE findings SET status='official', approved_at=? WHERE id=?", (time.time(), fid))


def _set_risk_graded(rid, residual_score, mitigation):
    with _conn() as c:
        c.execute(
            "UPDATE risks SET residual_score=?, mitigation=?, status='official', approved_at=? WHERE id=?",
            (residual_score, mitigation, time.time(), rid),
        )


# --- vector index: SQLite float32 blobs + API embeddings (lexical fallback) ---
def _l2_normalize(vec: list) -> list:
    norm = math.sqrt(sum(float(x) * float(x) for x in vec))
    if not norm:
        return [float(x) for x in vec]
    return [float(x) / norm for x in vec]


def _pack_vec(vec: list) -> bytes:
    return array("f", _l2_normalize(vec)).tobytes()


def _unpack_vec(blob: bytes) -> array:
    arr = array("f")
    arr.frombytes(blob)
    return arr


def _dot(a, b) -> float:
    return sum(x * y for x, y in zip(a, b))


@lru_cache(maxsize=4)
def _embed_client(provider: str, model_name: str):
    if provider == "gemini":
        from langchain_google_genai import GoogleGenerativeAIEmbeddings

        return GoogleGenerativeAIEmbeddings(model=model_name)
    if provider == "openai":
        from langchain_openai import OpenAIEmbeddings

        return OpenAIEmbeddings(
            model=model_name,
            dimensions=EMBEDDING_DIM,
            max_retries=1,
            request_timeout=20,
        )
    raise ValueError(f"Unsupported embedding provider: {provider}")


def _embed_texts(provider: str, model_name: str, texts: list) -> list:
    client = _embed_client(provider, model_name)
    if provider == "gemini":
        return client.embed_documents(texts, output_dimensionality=EMBEDDING_DIM)
    return client.embed_documents(texts)


def _embed_query(provider: str, model_name: str, query: str) -> list:
    client = _embed_client(provider, model_name)
    if provider == "gemini":
        return client.embed_query(query, output_dimensionality=EMBEDDING_DIM)
    return client.embed_query(query)


def _store_embeddings(backend_id: str, chunk_ids: list, vectors: list) -> None:
    with _conn() as c:
        c.executemany(
            "INSERT OR REPLACE INTO chunk_embeddings(chunk_id, model, vector) VALUES (?,?,?)",
            [(cid, backend_id, _pack_vec(vec)) for cid, vec in zip(chunk_ids, vectors)],
        )


def _lexical_similar(query: str, chunks: list, n_results: int) -> list:
    """Zero-dependency fallback ranker used in mock/offline mode or if embedding APIs fail."""
    tokens = _content_tokens(query)
    if not tokens:
        return [c["id"] for c in chunks[:n_results]]
    specific = tokens - _GENERIC_TOKENS
    scored = []
    for c in chunks:
        text = c["text"].lower()
        hits = {t for t in tokens if t in text}
        if not hits:
            continue
        score = len(hits) + len(hits & specific)
        scored.append((score, -c["id"], c["id"]))
    scored.sort(reverse=True)
    return [cid for _, _, cid in scored[:n_results]]


def index_chunks(filename: str, rows: list):
    """(Re)embed all chunks for `filename` into SQLite. `rows` = [{id, chunk_index, text}, ...]."""
    with _conn() as c:
        if rows:
            ids = [r["id"] for r in rows]
            placeholders = ",".join("?" * len(ids))
            c.execute(f"DELETE FROM chunk_embeddings WHERE chunk_id IN ({placeholders})", ids)
        else:
            c.execute(
                "DELETE FROM chunk_embeddings WHERE chunk_id IN (SELECT id FROM doc_chunks WHERE filename=?)",
                (filename,),
            )
    if not rows:
        return
    texts = [r["text"] for r in rows]
    chunk_ids = [r["id"] for r in rows]
    for backend_id, provider, model_name in _embed_backends_to_try():
        try:
            vectors = _embed_texts(provider, model_name, texts)
            _store_embeddings(backend_id, chunk_ids, vectors)
            return
        except Exception as e:  # noqa: BLE001 — fall through to next provider or lexical
            log.warning("Embedding ingest failed via %s (%s): %s", backend_id, type(e).__name__, e)


def query_similar(query: str, n_results: int = 6) -> list:
    """Chunk ids ranked by cosine similarity to `query` (lexical fallback if offline)."""
    with _conn() as c:
        chunks = [dict(r) for r in c.execute("SELECT id, text FROM doc_chunks ORDER BY id")]
    if not chunks:
        return []
    for backend_id, provider, model_name in _embed_backends_to_try():
        try:
            q_vec = _l2_normalize(_embed_query(provider, model_name, query))
            with _conn() as c:
                existing = {
                    r["chunk_id"]: r["vector"]
                    for r in c.execute(
                        "SELECT chunk_id, vector FROM chunk_embeddings WHERE model=?",
                        (backend_id,),
                    )
                }
            # Lazily backfill chunks uploaded offline or under a different embedding model.
            missing = [ch for ch in chunks if ch["id"] not in existing]
            if missing:
                new_vecs = _embed_texts(provider, model_name, [ch["text"] for ch in missing])
                _store_embeddings(backend_id, [ch["id"] for ch in missing], new_vecs)
                for ch, vec in zip(missing, new_vecs):
                    existing[ch["id"]] = _pack_vec(vec)
            scored = []
            for ch in chunks:
                blob = existing.get(ch["id"])
                if not blob:
                    continue
                vec = _unpack_vec(blob)
                if len(vec) != len(q_vec):
                    continue
                scored.append((_dot(q_vec, vec), ch["id"]))
            if scored:
                scored.sort(key=lambda x: -x[0])
                return [cid for _, cid in scored[:n_results]]
        except Exception as e:  # noqa: BLE001 — fall through to next provider or lexical
            log.warning("Embedding query failed via %s (%s): %s", backend_id, type(e).__name__, e)
    return _lexical_similar(query, chunks, n_results)


def vector_reset():
    """Drop all stored chunk embeddings (used by /api/reset)."""
    with _conn() as c:
        c.execute("DELETE FROM chunk_embeddings")


# --- PDF ingest --------------------------------------------------------
def extract_text(data: bytes) -> str:
    reader = PdfReader(io.BytesIO(data))
    return "\n".join((page.extract_text() or "") for page in reader.pages).strip()


def chunk_text(text: str, size=CHUNK_SIZE, overlap=CHUNK_OVERLAP):
    text = " ".join(text.split())
    if not text:
        return []
    chunks, start = [], 0
    while start < len(text):
        end = start + size
        chunks.append(text[start:end])
        start = end - overlap
    return chunks


def ingest_pdf(filename: str, data: bytes) -> dict:
    text = extract_text(data)
    chunks = chunk_text(text)
    _doc_id, rows = add_document(filename, chunks)
    index_chunks(filename, rows)  # embed + store alongside SQLite
    return {"filename": filename, "n_chunks": len(chunks), "chars": len(text)}


# =============================================================================
# 4. Agent  —  LangChain tools + LangGraph: retrieve -> analyze -> draft -> guard
# =============================================================================
SYSTEM_PROMPT = (
    "You are a compliance and risk analyst in a chat. Answer the user's latest question "
    "directly — do not recycle a stock finding just because it appears in retrieved text.\n"
    "Evidence chunks are excerpts from uploaded policy/regulatory/assessment documents. "
    "Use a chunk only when it actually helps answer THIS question. Never invent facts or "
    "documents. Cite the exact chunk_id(s) you relied on.\n"
    "If the question is a greeting, small talk, or something the documents cannot cover "
    "(weather, sports, trivia, news, etc.), reply briefly, explain you only analyze the "
    "uploaded compliance files, set has_gap=false, leave citations empty, and omit drafts. "
    "Do not mention unrelated gaps (DPA, GDPR, etc.) in that case.\n"
    "If the question is on-topic but the chunks do not contain the answer, say the uploaded "
    "documents do not cover it; has_gap=false; no drafts.\n"
    "Decide has_gap: true only when this question is about compliance/risk AND the evidence "
    "shows a gap, deficiency, missing control, or unmitigated risk that is relevant to the "
    "question. If the answer text says something is missing, unmet, or blocking for this "
    "question, has_gap MUST be true; otherwise false.\n"
    "When has_gap=true you MUST populate drafts with exactly one Finding and one Risk, "
    "the Risk's inherent_score being High/Medium/Low by severity. Never assign a residual "
    "risk score — that is reserved for a human reviewer. When has_gap=false, omit drafts."
)


def _build_prompt(question: str, chunks: list) -> str:
    context = "\n\n".join(
        f"[chunk_id={c['id']} file={c['filename']}]\n{c['text']}" for c in chunks
    ) or "(none — the retrieved text is not about this question)"
    return (
        f"Evidence chunks:\n{context}\n\n"
        f"Question: {question}\n\n"
        "Answer that question. Ignore evidence that is off-topic for it."
    )


@lru_cache(maxsize=8)
def _structured_model(mode: str):
    """Build the chat model once per provider and bind our Pydantic output schema."""
    from langchain.chat_models import init_chat_model

    provider, model = _PROVIDER_MAP.get(mode, ("mock", "mock"))
    kwargs: dict = {} if mode in ("mock", "ollama") else {"temperature": 0}
    if mode == "ollama":
        kwargs["base_url"] = OLLAMA_URL
    return init_chat_model(model, model_provider=provider, **kwargs).with_structured_output(AgentAnswer)


def _llm_modes_to_try() -> list:
    """Primary provider first, then any other configured key (OpenAI is often blocked)."""
    explicit = os.getenv("GRC_LLM_MODE")
    if explicit and explicit != "auto":
        return [explicit]
    modes = []
    if GEMINI_API_KEY:
        modes.append("gemini")
    if OPENAI_API_KEY:
        modes.append("openai")
    if ANTHROPIC_API_KEY:
        modes.append("anthropic")
    if LLM_MODE not in modes and LLM_MODE != "mock":
        modes.insert(0, LLM_MODE)
    return modes or [LLM_MODE]


def _llm_analyze(question: str, chunks: list) -> AgentAnswer:
    messages = [("system", SYSTEM_PROMPT), ("human", _build_prompt(question, chunks))]
    last_err = None
    for mode in _llm_modes_to_try():
        if mode == "mock":
            return _mock_analyze(question, chunks)
        try:
            return _structured_model(mode).invoke(messages)
        except Exception as e:  # noqa: BLE001 — try the next configured provider
            last_err = e
            log.warning("LLM provider %s failed (%s): %s", mode, type(e).__name__, e)
            continue
    raise last_err


_SMALLTALK = re.compile(
    r"^\s*(hi+|hello|hey+|yo|howdy|thanks|thank you|thx|ok|okay|cool|bye|goodbye|"
    r"good\s*(morning|afternoon|evening)|how are you|what'?s up)"
    r"[\s!.?]*\s*$",
    re.I,
)
_STOPWORDS = {
    "the", "a", "an", "and", "or", "to", "of", "in", "on", "for", "with", "from",
    "by", "is", "are", "was", "were", "be", "been", "being", "do", "does", "did",
    "can", "could", "should", "would", "we", "our", "you", "your", "us", "this",
    "that", "these", "those", "what", "which", "who", "whom", "how", "when",
    "where", "why", "based", "uploaded", "docs", "documents", "please", "tell",
    "me", "about", "just", "any", "also", "into", "over", "under", "have", "has",
    "had", "not", "will", "may", "might", "shall", "need", "know", "ask", "there",
    "here", "pdf", "file", "files",
}
_SHORT_KEEP = {"eu", "uk", "us", "ai", "dpa", "scc"}
# Too common in every GRC PDF to count as "this chunk is about the question".
_GENERIC_TOKENS = {
    "data", "customer", "information", "company", "process", "processing",
    "security", "policy", "document", "assessment", "control", "requirement",
    "organization", "personal",
}


def _smalltalk_reply(question: str) -> Optional[str]:
    q = (question or "").strip()
    if not q or not _SMALLTALK.match(q):
        return None
    if re.search(r"thank", q, re.I):
        return (
            "You're welcome. Ask whenever you want to check a control, policy, "
            "or onboarding question against the uploaded documents."
        )
    if re.search(r"bye", q, re.I):
        return "Goodbye. Ask another compliance question anytime, or use Reset demo to start fresh."
    return (
        "Hello — I'm the compliance & risk assistant. Ask about your uploaded policies, "
        "assessments, or regulations (for example GDPR onboarding or encryption), and I'll "
        "answer from those documents."
    )


def _content_tokens(question: str) -> set:
    tokens = set()
    for w in re.findall(r"[a-z0-9]+", (question or "").lower()):
        if w in _SHORT_KEEP or (len(w) >= 3 and w not in _STOPWORDS):
            tokens.add(w)
    return tokens


def _chunks_matching_question(question: str, chunks: list) -> list:
    """Keep retrieved chunks that actually share meaning with the question.

    Vector search always returns *something* from a small corpus, so greetings and
    off-topic asks otherwise get the same DPA paragraph every time."""
    tokens = _content_tokens(question)
    if not tokens or not chunks:
        return []
    specific = tokens - _GENERIC_TOKENS
    scored = []
    for c in chunks:
        text = c["text"].lower()
        hits = {t for t in tokens if t in text}
        score = len(hits)
        if not score:
            continue
        if specific and not (hits & specific) and score < 2:
            continue
        scored.append((score, c))
    scored.sort(key=lambda x: -x[0])
    if not scored:
        return []
    best = scored[0][0]
    return [c for s, c in scored if s >= max(1, best - 1)]


def _unanswered_reply(question: str) -> str:
    return (
        "I couldn't find anything in the uploaded compliance documents that answers that. "
        "I only analyze those files — not weather, news, or general trivia. "
        f"Your question was: “{question.strip()}”. "
        "Try asking about a control, policy, regulation, or assessment in the ingested PDFs."
    )


# Ordered most-specific-first so a strong deficiency phrase always wins over a
# weak generic word like "gap" that might just appear in a section heading.
_GAP_SIGNALS = (
    "not executed", "has not", "have not", "has failed to", "failure to",
    "no signed", "not been executed", "no dpa", "does not have", "lacks",
    "non-compliant", "deficient", "missing", "not in place", "unresolved", "gap",
)


def _rank_sentences(question: str, chunks: list):
    """Score sentences by overlap with the question.

    Sentences in a relevant chunk inherit half the chunk score so a DPA clause
    in an onboarding assessment still ranks when the user asked about GDPR, even
    if that one sentence does not repeat those words."""
    tokens = _content_tokens(question)
    specific = tokens - _GENERIC_TOKENS

    def overlap(text: str) -> int:
        sl = text.lower()
        hits = {t for t in tokens if t in sl}
        if not hits:
            return 0
        return len(hits) + 2 * len(hits & specific)

    ranked = []
    for c in chunks:
        c_score = overlap(c["text"])
        if not c_score:
            continue
        inherited = (c_score + 1) // 2
        for sentence in re.split(r"(?<=[.!?])\s+", c["text"]):
            sentence = sentence.strip()
            if not sentence:
                continue
            score = max(overlap(sentence), inherited)
            ranked.append((score, c, sentence))
    ranked.sort(key=lambda x: -x[0])
    return ranked


def _mock_analyze(question: str, chunks: list) -> AgentAnswer:
    """Deterministic, offline stand-in for a real LLM call — used when no API key
    is configured so the demo and tests never need a key or network. Reasons over
    sentences that match the question, not the first gap anywhere in retrieval."""
    ranked = _rank_sentences(question, chunks)
    if not ranked:
        return AgentAnswer(answer=_unanswered_reply(question),
                            citations=[], has_gap=False, drafts=None)

    citations, seen = [], set()
    for _, c, _ in ranked:
        key = (c["filename"], c["id"])
        if key in seen:
            continue
        seen.add(key)
        citations.append(Citation(filename=c["filename"], chunk_id=c["id"]))
        if len(citations) >= 3:
            break

    best = ranked[0][0]
    top_sents = [(c, s) for sc, c, s in ranked if sc >= max(1, best - 2)]
    for signal in _GAP_SIGNALS:
        for gap_chunk, sentence in top_sents:
            if signal not in sentence.lower():
                continue
            answer = (
                f"The evidence points to an open compliance gap: {sentence} "
                f"(source: {gap_chunk['filename']}#{gap_chunk['id']})."
            )
            drafts = Drafts(
                finding=FindingDraft(
                    title=f"Compliance gap identified in {gap_chunk['filename']}",
                    description=sentence,
                ),
                risk=RiskDraft(
                    title=f"Risk arising from gap in {gap_chunk['filename']}",
                    description=f"An unremediated gap may expose the organization to regulatory or "
                                f"operational risk: {sentence}",
                    inherent_score="High",
                ),
            )
            return AgentAnswer(answer=answer, citations=citations, has_gap=True, drafts=drafts)

    snippet, src = ranked[0][2], ranked[0][1]
    answer = f"Based on the uploaded documents: {snippet} (source: {src['filename']})"
    return AgentAnswer(answer=answer, citations=citations, has_gap=False, drafts=None)


def _to_state(result: AgentAnswer) -> dict:
    drafts = None
    if result.has_gap and result.drafts:
        drafts = {
            "finding": {
                "title": result.drafts.finding.title,
                "description": result.drafts.finding.description,
                "citations": [c.model_dump() for c in result.citations],
            },
            "risk": {
                "title": result.drafts.risk.title,
                "description": result.drafts.risk.description,
                "inherent_score": result.drafts.risk.inherent_score,
            },
        }
    return {
        "answer": result.answer,
        "citations": [c.model_dump() for c in result.citations],
        "drafts": drafts,
    }


def analyze(question: str, chunks: list) -> dict:
    """RAG reasoning step: chunks -> structured AgentAnswer -> graph state dict.

    A failure in the LLM call (bad/missing key, no quota, rate limit, network,
    missing provider package) is caught here and returned as a normal answer with
    a warning, so /api/chat stays HTTP 200 and the UI shows *why* it failed
    instead of a blank "undefined" bubble."""
    if not list_documents():
        return {
            "answer": "No documents have been ingested yet. Upload the sample PDFs first.",
            "citations": [],
            "drafts": None,
        }
    scoped = _chunks_matching_question(question, chunks)
    if not scoped:
        return {
            "answer": _unanswered_reply(question),
            "citations": [],
            "drafts": None,
        }
    if LLM_PROVIDER == "mock":
        return _to_state(_mock_analyze(question, scoped))
    try:
        return _to_state(_llm_analyze(question, scoped))
    except Exception as e:  # noqa: BLE001 — surface any provider failure to the user
        log.exception("LLM call failed (mode=%s model=%s)", LLM_MODE, LLM_MODEL)
        detail = f"{type(e).__name__}: {e}"
        policy_block = "not allowed by policy" in str(e).lower() or type(e).__name__ == "PermissionDeniedError"
        hint = (
            "This is a policy/permission block on the provider API (key scopes, IP allowlist, "
            "unsupported region, or a local network filter) — not a missing .env key. "
            "Gemini is preferred when GOOGLE_API_KEY is set; otherwise add Anthropic or set "
            "GRC_LLM_MODE=mock for the offline analyzer."
            if policy_block else
            f"Check the API key in {_dotenv_path} and the account's quota/access."
        )
        return {
            "answer": (
                f"The {LLM_MODE} model ({LLM_MODEL}) could not be reached, so no analysis was produced. "
                f"{hint} Details: {detail}"
            ),
            "citations": [],
            "drafts": None,
            "error": f"{type(e).__name__}: {e}",
        }


# --- LangChain tools the agent can call --------------------------------
@tool
def search_documents(query: str) -> list:
    """Semantic search over ingested PDF chunks (SQLite vectors + API embeddings,
    lexical fallback offline). Returns a ranked list of {id, filename, chunk_index, text}."""
    return get_chunks_by_ids(query_similar(query, n_results=6))


@tool
def draft_finding(title: str, description: str, citations: list) -> str:
    """Create a compliance finding in 'proposed' status. Returns its id (e.g. FND-01)."""
    return create_finding(title, description, citations)


@tool
def draft_risk(title: str, description: str, inherent_score: str, finding_id: str = "") -> str:
    """Create a risk in 'proposed' status with an inherent score but NO residual score
    (residual grading is reserved for a human). Returns its id (e.g. RSK-01)."""
    return create_risk(title, description, inherent_score, finding_id or None)


# --- citation guardrail ----------------------------------------------
def guard_citations(citations: list) -> dict:
    """Every citation must point at a real ingested doc / chunk; drop the rest."""
    clean, warnings = [], []
    for c in citations or []:
        fn, cid = c.get("filename"), c.get("chunk_id")
        if not document_exists(fn):
            warnings.append(f"Dropped citation to unknown document '{fn}'.")
            continue
        if cid is not None and not chunk_exists(cid):
            warnings.append(f"Dropped citation with fabricated chunk id {cid} ('{fn}').")
            continue
        clean.append(c)
    if citations and not clean:
        warnings.append("All citations were rejected — answer is unsupported.")
    return {"ok": bool(clean) or not citations, "citations": clean, "warnings": warnings}


# --- LangGraph orchestrator -----------------------------------------
class AgentState(TypedDict, total=False):
    question: str
    chunks: list
    answer: str
    citations: list
    drafts: Optional[dict]
    drafted: dict
    warnings: list
    error: Optional[str]


def _node_retrieve(state: AgentState) -> AgentState:
    return {"chunks": search_documents.invoke({"query": state["question"]})}


def _node_analyze(state: AgentState) -> AgentState:
    return analyze(state["question"], state["chunks"])


def _node_draft(state: AgentState) -> AgentState:
    drafts = state.get("drafts")
    if not drafts:
        return {"drafted": {}}
    # A Finding/Risk with the same title is reused rather than duplicated. Detect
    # that up front so the UI can say "already tracked" instead of "drafted" —
    # otherwise a repeat question looks like it silently did nothing.
    pre_finding = _finding_by_title(drafts["finding"]["title"])
    pre_risk = _risk_by_title(drafts["risk"]["title"])
    fid = draft_finding.invoke({
        "title": drafts["finding"]["title"],
        "description": drafts["finding"]["description"],
        "citations": drafts["finding"]["citations"],
    })
    rid = draft_risk.invoke({
        "title": drafts["risk"]["title"],
        "description": drafts["risk"]["description"],
        "inherent_score": drafts["risk"]["inherent_score"],
        "finding_id": fid,
    })
    f, r = get_finding(fid), get_risk(rid)
    return {"drafted": {
        "finding_id": fid,
        "risk_id": rid,
        "finding_status": (f or {}).get("status"),
        "risk_status": (r or {}).get("status"),
        "reused": bool(pre_finding or pre_risk),
    }}


def _node_guard(state: AgentState) -> AgentState:
    res = guard_citations(state.get("citations", []))
    return {"citations": res["citations"], "warnings": res["warnings"]}


def _build_graph():
    g = StateGraph(AgentState)
    g.add_node("retrieve", _node_retrieve)
    g.add_node("analyze", _node_analyze)
    g.add_node("draft", _node_draft)
    g.add_node("guard", _node_guard)
    g.set_entry_point("retrieve")
    g.add_edge("retrieve", "analyze")
    g.add_edge("analyze", "draft")
    g.add_edge("draft", "guard")
    g.add_edge("guard", END)
    return g.compile()


_GRAPH = _build_graph()


def run_agent(question: str) -> dict:
    talk = _smalltalk_reply(question)
    if talk:
        return {"answer": talk, "citations": [], "warnings": [], "drafted": {}}
    out = _GRAPH.invoke({"question": question})
    warnings = list(out.get("warnings", []))
    if out.get("error"):
        warnings.append(f"LLM error: {out['error']}")
    return {
        "answer": out.get("answer", ""),
        "citations": out.get("citations", []),
        "warnings": warnings,
        "drafted": out.get("drafted", {}),
    }


# =============================================================================
# 5. Approvals  —  human-in-the-loop gate
# =============================================================================
VALID_SCORES = {"Low", "Medium", "High"}


def pending_approvals() -> dict:
    return {
        "findings": [f for f in list_findings() if f["status"] == "proposed"],
        "risks": [r for r in list_risks() if r["status"] == "proposed"],
    }


def approve_finding(fid: str) -> dict:
    if not get_finding(fid):
        raise KeyError(f"unknown finding {fid}")
    _set_finding_official(fid)
    return get_finding(fid)


def grade_risk(rid: str, residual_score: str, mitigation: str = "") -> dict:
    if not get_risk(rid):
        raise KeyError(f"unknown risk {rid}")
    if residual_score not in VALID_SCORES:
        raise ValueError(f"residual_score must be one of {sorted(VALID_SCORES)}")
    _set_risk_graded(rid, residual_score, mitigation)
    return get_risk(rid)


# =============================================================================
# 6. API  —  FastAPI + static SPA
# =============================================================================
class _NoCacheStatic(StaticFiles):
    """Serve static assets with no caching — handy while iterating on the demo UI."""

    def file_response(self, *args, **kwargs) -> Response:
        resp = super().file_response(*args, **kwargs)
        resp.headers["Cache-Control"] = "no-store"
        return resp


app = FastAPI(title="Compliance & Risk Agent")
init_db()


class ChatIn(BaseModel):
    message: str


class GradeIn(BaseModel):
    residual_score: str
    mitigation: str = ""


@app.post("/api/upload")
async def upload(files: list[UploadFile]):
    if not files:
        raise HTTPException(400, "No files selected. Please select at least one PDF file.")
    results = []
    for f in files:
        if not f.filename or not f.filename.lower().endswith(".pdf"):
            raise HTTPException(400, f"'{f.filename or 'Unnamed file'}' is not a PDF")
        try:
            results.append(ingest_pdf(f.filename, await f.read()))
        except Exception as e:
            log.exception("Ingestion failed for %s", f.filename)
            # Roll back any partial database insertions for this document
            try:
                with _conn() as c:
                    c.execute(
                        "DELETE FROM chunk_embeddings WHERE chunk_id IN (SELECT id FROM doc_chunks WHERE filename=?)",
                        (f.filename,),
                    )
                    c.execute("DELETE FROM doc_chunks WHERE filename=?", (f.filename,))
                    c.execute("DELETE FROM documents WHERE filename=?", (f.filename,))
            except Exception:
                pass
            raise HTTPException(500, f"Ingestion failed for '{f.filename}': {e}")
    return {"ingested": results, "documents": list_documents()}


@app.get("/api/health")
def health():
    """Which LLM the server resolved and whether .env was picked up."""
    return llm_status()


@app.post("/api/chat")
def chat(body: ChatIn):
    return run_agent(body.message)


@app.get("/api/approvals")
def get_approvals():
    return pending_approvals()


@app.post("/api/approvals/finding/{fid}/approve")
def approve_finding_endpoint(fid: str):
    try:
        return approve_finding(fid)
    except KeyError as e:
        raise HTTPException(404, str(e))


@app.post("/api/approvals/risk/{rid}/grade")
def grade_risk_endpoint(rid: str, body: GradeIn):
    try:
        return grade_risk(rid, body.residual_score, body.mitigation)
    except KeyError as e:
        raise HTTPException(404, str(e))
    except ValueError as e:
        raise HTTPException(422, str(e))


@app.get("/api/registers")
def registers():
    return {
        "documents": list_documents(),
        "findings": list_findings(),
        "risks": list_risks(),
    }


@app.post("/api/reset")
def reset():
    reset_db()
    vector_reset()
    return {"ok": True}


@app.get("/")
def index():
    index_file = os.path.join(STATIC_DIR, "index.html") if os.path.isdir(STATIC_DIR) else ""
    if index_file and os.path.isfile(index_file):
        return FileResponse(index_file, headers={"Cache-Control": "no-store"})
    return HTMLResponse(
        "<!DOCTYPE html><html><head><title>Compliance & Risk Agent API</title></head>"
        "<body style='font-family:sans-serif;padding:2rem;line-height:1.6;'>"
        "<h2>Compliance & Risk Assessment Agent API is running</h2>"
        "<p>Static UI directory was not found. API endpoints and documentation are active:</p>"
        "<ul>"
        "<li><a href='/docs'>Interactive API Documentation (Swagger)</a></li>"
        "<li><a href='/api/health'>Health Check (/api/health)</a></li>"
        "<li><a href='/api/registers'>Current Registers (/api/registers)</a></li>"
        "</ul></body></html>"
    )


if os.path.isdir(STATIC_DIR):
    app.mount("/", _NoCacheStatic(directory=STATIC_DIR), name="static")


if __name__ == "__main__":
    import uvicorn

    port = int(os.environ.get("PORT", "8001"))
    reload = os.environ.get("RELOAD", "true").lower() in ("1", "true", "yes")
    print(f"[grc] Starting server at http://localhost:{port} (reload={reload})")
    uvicorn.run("app:app", host="0.0.0.0", port=port, reload=reload)

