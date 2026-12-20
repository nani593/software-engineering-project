
from backend.ingestion.code_parser import parse_python_files
from backend.ingestion.code_chunker import create_code_chunks
from backend.ingestion.embedder import CodeEmbedder


REPOSITORY_PATH = "data/repositories/psf_requests"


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
