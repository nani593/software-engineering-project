import numpy as np
import pytest

from backend.ingestion import embedder as embedder_module
from backend.ingestion.code_chunker import create_code_chunks
from backend.ingestion.code_parser import parse_python_files
from backend.ingestion.embedder import CodeEmbedder

REPOSITORY_PATH = "data/repositories/psf_requests"


class _FakeTokenizer:
    def __call__(self, text, add_special_tokens, truncation):
        token_ids = text.split()
        if add_special_tokens:
            token_ids = ["[CLS]", *token_ids, "[SEP]"]
        return {"input_ids": token_ids}


class _FakeModel:
    max_seq_length = 512

    def __init__(self, vector_scale=1.0):
        self.tokenizer = _FakeTokenizer()
        self.vector_scale = vector_scale
        self.calls = []

    def get_sentence_embedding_dimension(self):
        return 384

    def encode(self, inputs, **kwargs):
        self.calls.append((inputs, kwargs))
        vector = np.full(
            384,
            self.vector_scale / np.sqrt(384),
            dtype=np.float32,
        )
        if isinstance(inputs, str):
            return vector
        return np.tile(vector, (len(inputs), 1))


def _create_test_embedder(monkeypatch, model):
    monkeypatch.setattr(
        embedder_module,
        "SentenceTransformer",
        lambda model_name: model,
    )
    return CodeEmbedder()


def _sample_chunk(content="def request_url(): return '/resource'"):
    return {
        "chunk_id": "client.py:1-1",
        "type": "function",
        "name": "request_url",
        "parent_name": None,
        "file_path": "client.py",
        "content": content,
    }


def test_embeddings_use_bge_conventions_and_are_normalized(monkeypatch):
    model = _FakeModel()
    embedder = _create_test_embedder(monkeypatch, model)

    document_embeddings = embedder.embed_documents([_sample_chunk()])
    query_embedding = embedder.embed_query("Find URL construction")

    assert document_embeddings.shape == (1, 384)
    assert query_embedding.shape == (384,)
    assert np.allclose(np.linalg.norm(document_embeddings, axis=1), 1.0)
    assert np.isclose(np.linalg.norm(query_embedding), 1.0)

    document_input, document_options = model.calls[0]
    query_input, query_options = model.calls[1]
    assert document_input[0].startswith("\nCode type: function")
    assert "Represent this sentence for searching relevant passages:" not in (
        document_input[0]
    )
    assert query_input == (
        "Represent this sentence for searching relevant passages: "
        "Find URL construction"
    )
    assert document_options["normalize_embeddings"] is True
    assert query_options["normalize_embeddings"] is True
    assert document_options["convert_to_numpy"] is True
    assert query_options["convert_to_numpy"] is True


def test_empty_document_batch_returns_empty_matrix_without_encoding(monkeypatch):
    model = _FakeModel()
    embedder = _create_test_embedder(monkeypatch, model)

    embeddings = embedder.embed_documents([])

    assert embeddings.shape == (0, 384)
    assert embeddings.dtype == np.float32
    assert model.calls == []


@pytest.mark.parametrize(
    "chunk",
    [
        {"type": "function", "file_path": "client.py"},
        {"type": "function", "file_path": "client.py", "content": ""},
        {"type": "function", "file_path": "client.py", "content": "code", "name": 1},
    ],
)
def test_malformed_chunks_are_rejected(monkeypatch, chunk):
    model = _FakeModel()
    embedder = _create_test_embedder(monkeypatch, model)

    with pytest.raises(ValueError):
        embedder.embed_documents([chunk])

    assert model.calls == []


def test_oversized_document_is_rejected_before_encoding(monkeypatch):
    model = _FakeModel()
    model.max_seq_length = 16
    embedder = _create_test_embedder(monkeypatch, model)
    chunk = _sample_chunk(" ".join(["token"] * 30))

    with pytest.raises(ValueError, match="exceeding the model maximum sequence"):
        embedder.embed_documents([chunk])

    assert model.calls == []


def test_blank_and_oversized_queries_are_rejected(monkeypatch):
    model = _FakeModel()
    model.max_seq_length = 16
    embedder = _create_test_embedder(monkeypatch, model)

    with pytest.raises(ValueError, match="query must not be empty"):
        embedder.embed_query("  ")
    with pytest.raises(ValueError, match="exceeding the model maximum sequence"):
        embedder.embed_query(" ".join(["search"] * 30))

    assert model.calls == []


def test_batch_size_must_be_positive(monkeypatch):
    model = _FakeModel()
    embedder = _create_test_embedder(monkeypatch, model)

    with pytest.raises(ValueError, match="batch_size must be a positive integer"):
        embedder.embed_documents([_sample_chunk()], batch_size=0)

    assert model.calls == []


def test_non_normalized_model_output_is_rejected(monkeypatch):
    model = _FakeModel(vector_scale=2.0)
    embedder = _create_test_embedder(monkeypatch, model)

    with pytest.raises(RuntimeError, match="non-normalized"):
        embedder.embed_query("Find URL construction")


def main():

    print("Extracting code units...")

    code_units = parse_python_files(REPOSITORY_PATH)

    print("Creating code chunks...")

    chunks = create_code_chunks(code_units)

    # Start with only 5 chunks for testing.
    sample_chunks = chunks[:5]

    print(f"Testing embeddings for {len(sample_chunks)} chunks")

    print("Loading embedding model...")

    embedder = CodeEmbedder()

    print("Generating document embeddings...")

    embeddings = embedder.embed_documents(sample_chunks)

    print("\nEmbedding results:")
    print("Shape:", embeddings.shape)
    print("Data type:", embeddings.dtype)

    print("\nTesting query embedding...")

    query = "Where is the URL prepared before making an HTTP request?"

    query_embedding = embedder.embed_query(query)

    print("Query embedding shape:", query_embedding.shape)

    print("\nEmbedding test completed successfully!")


if __name__ == "__main__":
    main()
