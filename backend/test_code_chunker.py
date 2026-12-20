
from collections import Counter

from backend.ingestion.code_parser import parse_python_files
from backend.ingestion.code_chunker import create_code_chunks


REPOSITORY_PATH = "data/repositories/psf_requests"


def main():
    code_units = parse_python_files(REPOSITORY_PATH)

    chunks = create_code_chunks(code_units)

    print(f"\nTotal code units: {len(code_units)}")
    print(f"Total code chunks: {len(chunks)}")

    print("\nChunk breakdown:")

    breakdown = Counter(chunk["type"] for chunk in chunks)

    for chunk_type, count in breakdown.items():
        print(f"{chunk_type}: {count}")

    print("\nSample chunks:")

    for chunk in chunks[:5]:
        print("\n" + "=" * 60)
        print(f"Type: {chunk['type']}")
        print(f"Name: {chunk['name']}")
        print(f"Parent: {chunk['parent_name']}")
        print(f"File: {chunk['file_path']}")
        print(
            f"Lines: {chunk['start_line']} - "
            f"{chunk['end_line']}"
        )
        print(f"Chunk ID: {chunk['chunk_id']}")
        print(f"Code:\n{chunk['content'][:500]}")


if __name__ == "__main__":
    main()
