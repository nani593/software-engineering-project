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
    def __init__(self, vector_scale=1.0, dimension=384, tokenizer=None):
        self.max_seq_length = 512
        self.tokenizer = tokenizer if tokenizer is not None else _FakeTokenizer()
        self.vector_scale = vector_scale
        self.dimension = dimension
        self.embedding_output = None
        self.calls = []

    def get_sentence_embedding_dimension(self):
        return self.dimension

    def encode(self, inputs, **kwargs):
        self.calls.append((inputs, kwargs))
        if self.embedding_output is not None:
            return self.embedding_output

        vector = np.full(
            self.dimension,
            self.vector_scale / np.sqrt(self.dimension),
            dtype=np.float32,
        )
        if isinstance(inputs, str):
            return vector
        return np.tile(vector, (len(inputs), 1))


def _create_test_embedder(model):
    return CodeEmbedder(model=model)


@pytest.fixture(scope="module")
def real_bge_tokenizer():
    try:
        from transformers import AutoTokenizer

        return AutoTokenizer.from_pretrained(
            embedder_module.DEFAULT_MODEL_NAME,
            local_files_only=True,
        )
    except (ImportError, OSError) as exc:
        pytest.skip(f"Local BGE tokenizer is unavailable: {exc}")


def _token_count(tokenizer, text):
    return len(
        tokenizer(
            text,
            add_special_tokens=True,
            truncation=False,
        )["input_ids"]
    )


def _sample_chunk(content="def request_url(): return '/resource'"):
    return {
        "chunk_id": "client.py:1-1",
        "type": "function",
        "name": "request_url",
        "parent_name": None,
        "file_path": "client.py",
        "content": content,
    }


def test_embeddings_use_bge_conventions_and_are_normalized():
    model = _FakeModel()
    embedder = _create_test_embedder(model)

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


def test_empty_document_batch_returns_empty_matrix_without_encoding():
    model = _FakeModel()
    embedder = _create_test_embedder(model)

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
        {"type": "function", "file_path": "client.py", "content": "code",
         "parent_name": 1},
    ],
)
def test_malformed_chunks_are_rejected(chunk):
    model = _FakeModel()
    embedder = _create_test_embedder(model)

    with pytest.raises(ValueError):
        embedder.embed_documents([chunk])

    assert model.calls == []


def test_invalid_chunk_type_is_rejected_before_encoding():
    model = _FakeModel()
    embedder = _create_test_embedder(model)

    with pytest.raises(TypeError, match="Each code chunk must be a dictionary"):
        embedder.embed_documents(["not a chunk"])

    assert model.calls == []


def test_oversized_document_is_rejected_before_encoding():
    model = _FakeModel()
    model.max_seq_length = 16
    embedder = _create_test_embedder(model)
    chunk = _sample_chunk(" ".join(["token"] * 30))

    with pytest.raises(ValueError, match="exceeding the model maximum sequence"):
        embedder.embed_documents([chunk])

    assert model.calls == []


def test_blank_and_oversized_queries_are_rejected():
    model = _FakeModel()
    model.max_seq_length = 16
    embedder = _create_test_embedder(model)

    with pytest.raises(ValueError, match="query must not be empty"):
        embedder.embed_query("  ")
    with pytest.raises(ValueError, match="exceeding the model maximum sequence"):
        embedder.embed_query(" ".join(["search"] * 30))

    assert model.calls == []


@pytest.mark.parametrize(
    ("batch_size", "error_type"),
    [(0, ValueError), (-1, ValueError), (True, TypeError), (1.5, TypeError)],
)
def test_batch_size_must_be_positive(batch_size, error_type):
    model = _FakeModel()
    embedder = _create_test_embedder(model)

    with pytest.raises(error_type, match="batch_size must be a positive integer"):
        embedder.embed_documents([_sample_chunk()], batch_size=batch_size)

    assert model.calls == []


@pytest.mark.parametrize("operation", ["documents", "query"])
def test_non_normalized_model_output_is_rejected(operation):
    model = _FakeModel(vector_scale=2.0)
    embedder = _create_test_embedder(model)

    with pytest.raises(RuntimeError, match="non-normalized"):
        if operation == "documents":
            embedder.embed_documents([_sample_chunk()])
        else:
            embedder.embed_query("Find URL construction")


def test_wrong_embedding_dimensions_are_rejected():
    model = _FakeModel()
    model.embedding_output = np.ones((1, 383), dtype=np.float32)
    embedder = _create_test_embedder(model)

    with pytest.raises(RuntimeError, match=r"expected \(1, 384\)"):
        embedder.embed_documents([_sample_chunk()])


@pytest.mark.parametrize("value", [np.nan, np.inf, -np.inf])
def test_non_finite_embedding_values_are_rejected(value):
    model = _FakeModel()
    model.embedding_output = np.full((1, 384), value, dtype=np.float32)
    embedder = _create_test_embedder(model)

    with pytest.raises(RuntimeError, match="non-finite"):
        embedder.embed_documents([_sample_chunk()])


def test_zero_length_embedding_vector_is_rejected():
    model = _FakeModel()
    model.embedding_output = np.zeros(384, dtype=np.float32)
    embedder = _create_test_embedder(model)

    with pytest.raises(RuntimeError, match="non-normalized"):
        embedder.embed_query("Find URL construction")


def test_multiple_document_chunks_have_expected_output_shape():
    model = _FakeModel()
    embedder = _create_test_embedder(model)

    embeddings = embedder.embed_documents(
        [_sample_chunk(), _sample_chunk("class Client: pass")]
    )

    assert embeddings.shape == (2, 384)
    assert len(model.calls) == 1


def test_default_bge_configuration_returns_384_dimensions(monkeypatch):
    model = _FakeModel()
    loaded_models = []

    def load_model(model_name):
        loaded_models.append(model_name)
        return model

    monkeypatch.setattr(embedder_module, "SentenceTransformer", load_model)
    embedder = CodeEmbedder()
    embeddings = embedder.embed_documents([_sample_chunk()])

    assert loaded_models == ["BAAI/bge-small-en-v1.5"]
    assert embeddings.shape == (1, 384)


def test_injected_model_can_be_shared_without_loading_another(monkeypatch):
    model = _FakeModel()

    def unexpected_model_load(model_name):
        raise AssertionError(f"Unexpected model load: {model_name}")

    monkeypatch.setattr(
        embedder_module,
        "SentenceTransformer",
        unexpected_model_load,
    )

    first_embedder = CodeEmbedder(model=model)
    second_embedder = CodeEmbedder(model=model)

    assert first_embedder.model is model
    assert second_embedder.model is model


@pytest.mark.parametrize("operation", ["documents", "query"])
def test_real_bge_tokenizer_accepts_input_at_sequence_limit(
    real_bge_tokenizer,
    operation,
):
    model = _FakeModel(tokenizer=real_bge_tokenizer)
    embedder = _create_test_embedder(model)

    if operation == "documents":
        chunk = _sample_chunk("pass")
        text = embedder.prepare_document(chunk)
    else:
        text = embedder_module.BGE_QUERY_INSTRUCTION + "Find URL construction"

    model.max_seq_length = _token_count(real_bge_tokenizer, text)
    embedder.max_sequence_length = model.max_seq_length
    if operation == "documents":
        embeddings = embedder.embed_documents([chunk])
        assert embeddings.shape == (1, 384)
    else:
        embedding = embedder.embed_query("Find URL construction")
        assert embedding.shape == (384,)

    assert len(model.calls) == 1


@pytest.mark.parametrize("operation", ["documents", "query"])
def test_real_bge_tokenizer_rejects_oversized_input_before_encoding(
    real_bge_tokenizer,
    operation,
):
    model = _FakeModel(tokenizer=real_bge_tokenizer)
    embedder = _create_test_embedder(model)

    if operation == "documents":
        short_chunk = _sample_chunk("pass")
        long_chunk = _sample_chunk(" ".join(["request"] * 200))
        short_text = embedder.prepare_document(short_chunk)
        long_text = embedder.prepare_document(long_chunk)
    else:
        short_text = embedder_module.BGE_QUERY_INSTRUCTION + "Find URL construction"
        long_query = " ".join(["search"] * 200)
        long_text = embedder_module.BGE_QUERY_INSTRUCTION + long_query

    model.max_seq_length = _token_count(real_bge_tokenizer, short_text)
    embedder.max_sequence_length = model.max_seq_length
    assert _token_count(real_bge_tokenizer, long_text) > model.max_seq_length

    with pytest.raises(ValueError, match="exceeding the model maximum sequence"):
        if operation == "documents":
            embedder.embed_documents([long_chunk])
        else:
            embedder.embed_query(long_query)

    assert model.calls == []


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
