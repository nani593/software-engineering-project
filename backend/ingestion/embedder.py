from sentence_transformers import SentenceTransformer


class CodeEmbedder:

    def __init__(
        self,
        model_name="BAAI/bge-small-en-v1.5"
    ):
        self.model = SentenceTransformer(model_name)

    def prepare_document(self, chunk: dict) -> str:
        """
        Add code metadata to the source code
        before generating its embedding.
        """

        return f"""
Code type: {chunk['type']}
Function/Class name: {chunk.get('name')}
Parent: {chunk.get('parent_name')}
File: {chunk['file_path']}

Source code:
{chunk['content']}
"""

    def embed_documents(
        self,
        chunks: list[dict],
        batch_size: int = 16
    ):
        texts = [
            self.prepare_document(chunk)
            for chunk in chunks
        ]

        embeddings = self.model.encode(
            texts,
            batch_size=batch_size,
            normalize_embeddings=True,
            convert_to_numpy=True,
            show_progress_bar=True
        )

        return embeddings

    def embed_query(self, query: str):
        query_text = (
            "Represent this sentence for searching "
            "relevant passages: " + query
        )

        embedding = self.model.encode(
            query_text,
            normalize_embeddings=True,
            convert_to_numpy=True
        )

        return embedding
