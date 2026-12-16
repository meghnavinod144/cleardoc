"""RAG — Retrieval-Augmented Generation.

The open-book exam, in three moves:
  1. CHUNK: split the document text into small pieces.
  2. EMBED + STORE: turn each chunk into a vector (a list of numbers
     representing meaning) and keep it.
  3. RETRIEVE: when a question arrives, embed the question too, find the
     chunks whose vectors are closest, and hand ONLY those to the LLM:
     "answer using this, and nothing else."

Two ways to search, behind the same socket pattern as llm.py:

  - GeminiEmbedder finds text with the same MEANING. "How much power did I
    use?" finds "Units Consumed 412 kWh", though they share no words.
  - WordEmbedder finds text with the same WORDS. It needs no key and no
    network, so it is the fallback when the AI service is not available.

Vectors from different embedders can't be compared, so every stored vector
is saved together with the name of the embedder that made it.
"""

import hashlib
import logging
import math
import os
import re

from app.llm import ProviderError, post_json

log = logging.getLogger(__name__)

DIMENSIONS = 256  # length of a word vector


def _normalized(vector: list[float]) -> list[float]:
    length = math.sqrt(sum(v * v for v in vector)) or 1.0
    return [v / length for v in vector]


class WordEmbedder:
    """Offline embedder: a hashed bag-of-words vector.

    Each word is hashed to one of 256 slots; the vector counts words per
    slot, then is normalized. Documents sharing words get similar vectors.
    """

    name = "words"

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [self.embed_question(t) for t in texts]

    def embed_question(self, text: str) -> list[float]:
        vector = [0.0] * DIMENSIONS
        for word in re.findall(r"\w+", text.lower()):
            slot = int(hashlib.md5(word.encode()).hexdigest(), 16) % DIMENSIONS
            vector[slot] += 1.0
        return _normalized(vector)


class GeminiEmbedder:
    """Semantic embedder: Google turns each text into 768 numbers that
    stand for its meaning. Works across languages too."""

    API_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:batchEmbedContents"
    SIZE = 768

    def __init__(self, api_key: str):
        self.api_key = api_key
        self.model = os.environ.get("GEMINI_EMBED_MODEL", "gemini-embedding-2")
        self.name = f"{self.model}/{self.SIZE}"

    def _embed(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        body = post_json(
            self.API_URL.format(model=self.model),
            {"requests": [
                {"model": f"models/{self.model}",
                 "content": {"parts": [{"text": text}]},
                 "outputDimensionality": self.SIZE}
                for text in texts
            ]},
            {"x-goog-api-key": self.api_key},
        )
        vectors = [e["values"] for e in body.get("embeddings", [])]
        if len(vectors) != len(texts):
            raise ProviderError(f"asked for {len(texts)} embeddings, got {len(vectors)}")
        return [_normalized(v) for v in vectors]

    # This model is told the job inside the text: what is a question, and
    # what is a passage that may answer it.
    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return self._embed([f"title: none | text: {t}" for t in texts])

    def embed_question(self, text: str) -> list[float]:
        return self._embed([f"task: question answering | query: {text}"])[0]


def get_embedder():
    """Search by meaning when a Gemini key is set, otherwise by words."""
    key = os.environ.get("GEMINI_API_KEY")
    return GeminiEmbedder(key) if key else WordEmbedder()


def embed_chunks(texts: list[str]) -> tuple[str, list[list[float]]]:
    """Embed a document's chunks. Returns (embedder name, vectors).
    If the AI service fails, the document still gets indexed by words."""
    embedder = get_embedder()
    try:
        return embedder.name, embedder.embed_documents(texts)
    except ProviderError as error:
        log.warning("search by meaning is not available, using words: %s", error)
        words = WordEmbedder()
        return words.name, words.embed_documents(texts)


def chunk_text(text: str, max_chars: int = 240) -> list[str]:
    """Split document text into retrieval-sized pieces.

    Why chunk at all? Retrieval precision: a question about the due date
    should fetch the 3 lines around 'Due Date', not the whole document.
    We split on lines and pack them into ~240-char chunks, never breaking
    a line in half (a bill's facts live on lines).
    """
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    chunks, current = [], ""
    for line in lines:
        if len(current) + len(line) + 1 > max_chars and current:
            chunks.append(current)
            current = line
        else:
            current = f"{current}\n{line}" if current else line
    if current:
        chunks.append(current)
    return chunks


def cosine_similarity(a: list[float], b: list[float]) -> float:
    """How close two vectors point: 1.0 = same direction, 0 = unrelated.
    This one formula is what 'vector search' ranks results with."""
    return sum(x * y for x, y in zip(a, b))  # vectors are pre-normalized


def _rank(question_vector, vectors, stored_chunks, top_k) -> list[dict]:
    scored = [
        {**chunk, "score": round(cosine_similarity(question_vector, vector), 3)}
        for chunk, vector in zip(stored_chunks, vectors)
    ]
    scored.sort(key=lambda c: c["score"], reverse=True)
    return scored[:top_k]


def retrieve_by_words(question: str, stored_chunks: list[dict], top_k: int = 3) -> list[dict]:
    """Word search, computed from the text itself, so it always works."""
    words = WordEmbedder()
    return _rank(words.embed_question(question),
                 words.embed_documents([c["text"] for c in stored_chunks]),
                 stored_chunks, top_k)


def retrieve(question: str, stored_chunks: list[dict], top_k: int = 3) -> tuple[str, list[dict]]:
    """Find the chunks most similar to the question.

    stored_chunks: [{"text", "embedding", "embedder", "position"}, ...]
    Returns (how we searched, the top_k chunks with their scores).
    """
    embedder = get_embedder()
    if embedder.name != "words" and all(c["embedder"] == embedder.name for c in stored_chunks):
        try:
            vector = embedder.embed_question(question)
            return "meaning", _rank(vector, [c["embedding"] for c in stored_chunks],
                                    stored_chunks, top_k)
        except ProviderError as error:
            log.warning("search by meaning failed, using words: %s", error)
    return "words", retrieve_by_words(question, stored_chunks, top_k)


ANSWER_PROMPT = """You are ClearDoc, an assistant that explains documents honestly.
Answer the user's question using ONLY the document excerpts below.
Rules:
- If the excerpts do not contain the answer, say you cannot find it in the
  document — never guess.
- Quote the exact figures from the excerpts when you use them.
- Be brief and plain-spoken.

DOCUMENT EXCERPTS:
{context}

QUESTION: {question}

Reply in {language}. If the document is in another language, translate the
facts faithfully — numbers and dates exactly as printed.

ANSWER:"""


def build_answer_prompt(question: str, retrieved: list[dict], language: str = "English") -> str:
    context = "\n---\n".join(f"[excerpt {c['position']}] {c['text']}" for c in retrieved)
    return ANSWER_PROMPT.format(context=context, question=question, language=language)
