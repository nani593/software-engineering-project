
from collections import Counter

from backend.ingestion.code_parser import parse_python_files


def main():

    repository_path = "data/repositories/psf_requests"

    code_units = parse_python_files(repository_path)

    print(f"\nTotal code units extracted: {len(code_units)}")

    counts = Counter(
        unit["type"] for unit in code_units
    )

    print("\nCode unit breakdown:")

    for unit_type, count in counts.items():
        print(f"{unit_type}: {count}")

    print("\nSample extracted code units:")

    for unit in code_units[:5]:

        print("\n" + "=" * 60)

        print("Type:", unit["type"])
        print("Name:", unit["name"])
        print("File:", unit["file_path"])
        print("Lines:", unit["start_line"], "-", unit["end_line"])

        print("\nCode:")
        print(unit["content"][:500])


if __name__ == "__main__":
    main()
