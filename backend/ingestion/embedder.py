from __future__ import annotations

import os
from typing import TYPE_CHECKING, Optional

import numpy as np

if TYPE_CHECKING:
    from sentence_transformers import SentenceTransformer as SentenceTransformerModel

from backend.ingestion.code_chunker import format_embedding_document

DEFAULT_MODEL_NAME = "BAAI/bge-small-en-v1.5"
BGE_QUERY_INSTRUCTION = "Represent this sentence for searching relevant passages: "


def SentenceTransformer(model_name: str):
    """Import PyTorch only when the normal local backend is selected."""
    from sentence_transformers import SentenceTransformer as load_model

    return load_model(model_name)


class CodeEmbedder:
    def __init__(
        self,
        model_name: str = DEFAULT_MODEL_NAME,
        model: Optional[SentenceTransformerModel] = None,
    ) -> None:
        if model is None:
            if os.getenv("ATLAS_ONNX_MODEL_DIR"):
                from backend.ingestion.onnx_model import OnnxBGE

                if model_name != DEFAULT_MODEL_NAME:
                    raise ValueError(
                        "ONNX deployment supports only the pinned BGE model."
                    )
                model = OnnxBGE(os.environ["ATLAS_ONNX_MODEL_DIR"])
            else:
                model = SentenceTransformer(model_name)
        self.model = model
        self.embedding_dimension = self.model.get_sentence_embedding_dimension()
        self.max_sequence_length = self.model.max_seq_length

        if (
            not isinstance(self.embedding_dimension, int)
            or isinstance(self.embedding_dimension, bool)
            or self.embedding_dimension <= 0
        ):
            raise ValueError("The embedding model must expose a valid dimension.")
        if (
            not isinstance(self.max_sequence_length, int)
            or isinstance(self.max_sequence_length, bool)
            or self.max_sequence_length <= 0
        ):
            raise ValueError("The embedding model must expose a valid sequence limit.")

    def prepare_document(self, chunk: dict) -> str:
        """Add code metadata to the source code before embedding it."""
        if not isinstance(chunk, dict):
            raise TypeError("Each code chunk must be a dictionary.")

        required_fields = ("type", "file_path", "content")
        missing_fields = [field for field in required_fields if field not in chunk]
        if missing_fields:
            raise ValueError(
                "Code chunk is missing required fields: " + ", ".join(missing_fields)
            )

        for field in required_fields:
            value = chunk[field]
            if not isinstance(value, str) or not value.strip():
                raise ValueError(
                    f"Code chunk field '{field}' must be a non-empty string."
                )

        for field in ("name", "parent_name"):
            value = chunk.get(field)
            if value is not None and not isinstance(value, str):
                raise ValueError(
                    f"Code chunk field '{field}' must be a string or None."
                )

        return format_embedding_document(chunk)

    def _validate_sequence_length(self, text: str, label: str) -> None:
        tokenized = self.model.tokenizer(
            text,
            add_special_tokens=True,
            truncation=False,
        )
        token_count = len(tokenized["input_ids"])
        if token_count > self.max_sequence_length:
            raise ValueError(
                f"{label} contains {token_count} tokens, exceeding the model "
                f"maximum sequence length of {self.max_sequence_length}; "
                "split the code chunk before embedding."
            )

    def _validate_embeddings(
        self,
        embeddings: np.ndarray,
        expected_shape: tuple[int, ...],
    ) -> np.ndarray:
        embeddings = np.asarray(embeddings)
        if embeddings.shape != expected_shape:
            raise RuntimeError(
                f"Embedding model returned shape {embeddings.shape}; "
                f"expected {expected_shape}."
            )
        if not np.isfinite(embeddings).all():
            raise RuntimeError("Embedding model returned non-finite values.")

        norms = np.linalg.norm(embeddings, axis=-1)
        if not np.allclose(norms, 1.0, rtol=1e-4, atol=1e-4):
            raise RuntimeError("Embedding model returned non-normalized vectors.")
        return embeddings

    def embed_documents(
        self,
        chunks: list[dict],
        batch_size: int = 16,
    ) -> np.ndarray:
        if not isinstance(chunks, list):
            raise TypeError("chunks must be a list.")
        if not isinstance(batch_size, int) or isinstance(batch_size, bool):
            raise TypeError("batch_size must be a positive integer.")
        if batch_size <= 0:
            raise ValueError("batch_size must be a positive integer.")

        if not chunks:
            return np.empty(
                (0, self.embedding_dimension),
                dtype=np.float32,
            )

        texts = []
        for index, chunk in enumerate(chunks):
            text = self.prepare_document(chunk)
            label = chunk.get(
                "chunk_id",
                chunk.get("file_path", f"chunk {index}"),
            )
            self._validate_sequence_length(text, f"Code chunk '{label}'")
            texts.append(text)

        embeddings = self.model.encode(
            texts,
            batch_size=batch_size,
            normalize_embeddings=True,
            convert_to_numpy=True,
            show_progress_bar=True,
        )
        return self._validate_embeddings(
            embeddings,
            (len(texts), self.embedding_dimension),
        )

    def embed_query(self, query: str) -> np.ndarray:
        if not isinstance(query, str):
            raise TypeError("query must be a string.")
        if not query.strip():
            raise ValueError("query must not be empty.")

        query_text = BGE_QUERY_INSTRUCTION + query
        self._validate_sequence_length(query_text, "Query")

        embedding = self.model.encode(
            query_text,
            normalize_embeddings=True,
            convert_to_numpy=True,
        )
        return self._validate_embeddings(
            embedding,
            (self.embedding_dimension,),
        )
