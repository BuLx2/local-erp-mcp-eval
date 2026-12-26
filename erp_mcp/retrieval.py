"""
erp_mcp/retrieval.py
--------------------
Zero-dependency local BM25 retrieval over:
1. Technical datasheets & internal sales policy (`datasheets/*.md`)
2. Resolved field intervention tickets (`helpdesk_ticket` in SQLite)

Includes Unicode accent folding (é -> e, à -> a) and bilingual FR/EN
stopword filtering so French operational queries match English/French
datasheets reliably without needing an external embedding server.
"""

from __future__ import annotations

import math
import re
import sqlite3
import unicodedata
from dataclasses import dataclass
from pathlib import Path

DATASHEETS_DIR = Path(__file__).resolve().parent.parent / "datasheets"

STOPWORDS = {
    "the", "and", "for", "with", "from", "that", "this", "are", "was", "our",
    "les", "des", "une", "pour", "avec", "dans", "sur", "par", "est", "sont",
    "aux", "du", "de", "la", "le", "un", "et", "ou", "en", "au", "que", "qui",
    # TLD & corporate boilerplate tokens that otherwise collide across all Tunisian B2B emails/names
    "tn", "com", "org", "net", "tech", "http", "https", "www",
}


def normalize_tokens(text: str) -> list[str]:
    folded = unicodedata.normalize("NFKD", text.lower())
    ascii_text = "".join(ch for ch in folded if not unicodedata.combining(ch))
    raw_tokens = re.findall(r"[a-z0-9][a-z0-9\-]{1,}", ascii_text)
    expanded: list[str] = []
    for tok in raw_tokens:
        if tok not in STOPWORDS:
            expanded.append(tok)
        # Also split hyphenated SKUs like dc-srk-25 -> dc, srk, 25
        if "-" in tok:
            for part in tok.split("-"):
                if len(part) >= 2 and part not in STOPWORDS:
                    expanded.append(part)
    return expanded


@dataclass
class DocChunk:
    source: str
    title: str
    content: str
    tokens: list[str]


def load_corpus(conn: sqlite3.Connection | None = None, datasheets_dir: Path = DATASHEETS_DIR) -> list[DocChunk]:
    chunks: list[DocChunk] = []

    if datasheets_dir.exists():
        for md_path in sorted(datasheets_dir.glob("*.md")):
            raw = md_path.read_text(encoding="utf-8").strip()
            if not raw:
                continue
            lines = raw.splitlines()
            doc_header = lines[0].lstrip("# ").strip() if lines else md_path.stem
            # Datasheets are concise (~25 lines each); indexing each datasheet as one
            # atomic unit preserves SKU + List Price + technical specs together even when
            # a small model calls search_knowledge_base(..., top_k=1).
            chunks.append(
                DocChunk(
                    source=f"datasheet:{md_path.name}",
                    title=doc_header,
                    content=raw,
                    tokens=normalize_tokens(raw),
                )
            )

    if conn is not None:
        rows = conn.execute(
            """SELECT t.ref, p.name AS partner_name, t.title, t.stage, t.summary, t.resolution_notes
               FROM helpdesk_ticket t
               JOIN res_partner p ON p.id = t.partner_id"""
        ).fetchall()
        for r in rows:
            body = (
                f"Ticket {r['ref']} ({r['stage']}) — Client: {r['partner_name']}\n"
                f"Title: {r['title']}\n"
                f"Problem: {r['summary']}\n"
                f"Resolution: {r['resolution_notes'] or 'Open / pending field visit.'}"
            )
            chunks.append(
                DocChunk(
                    source=f"intervention:{r['ref']}",
                    title=f"{r['ref']}: {r['title']}",
                    content=body,
                    tokens=normalize_tokens(body),
                )
            )

    return chunks


def search_bm25(
    query: str,
    conn: sqlite3.Connection | None = None,
    top_k: int = 4,
    k1: float = 1.5,
    b: float = 0.75,
) -> list[dict]:
    corpus = load_corpus(conn=conn)
    q_tokens = normalize_tokens(query)
    if not corpus or not q_tokens:
        return []

    n_docs = len(corpus)
    avg_dl = sum(len(c.tokens) for c in corpus) / max(n_docs, 1)

    # Document frequencies
    df: dict[str, int] = {}
    for c in corpus:
        for t in set(c.tokens):
            df[t] = df.get(t, 0) + 1

    scored: list[tuple[float, DocChunk]] = []
    for c in corpus:
        dl = len(c.tokens)
        tf_map: dict[str, int] = {}
        for t in c.tokens:
            tf_map[t] = tf_map.get(t, 0) + 1

        score = 0.0
        for qt in q_tokens:
            tf = tf_map.get(qt, 0)
            if tf == 0:
                continue
            doc_freq = df.get(qt, 0)
            idf = math.log(1.0 + (n_docs - doc_freq + 0.5) / (doc_freq + 0.5))
            denom = tf + k1 * (1.0 - b + b * (dl / max(avg_dl, 1.0)))
            score += idf * ((tf * (k1 + 1.0)) / denom)

        if score > 0:
            scored.append((score, c))

    scored.sort(key=lambda pair: pair[0], reverse=True)
    return [
        {
            "rank": i + 1,
            "score": round(score, 3),
            "source": chunk.source,
            "title": chunk.title,
            "content": chunk.content,
        }
        for i, (score, chunk) in enumerate(scored[: max(1, min(top_k, 8))])
    ]
