from backend.ingestion.file_filter import discover_files


def main():

    repository_path = "data/repositories/psf_requests"

    files = discover_files(repository_path)

    print(f"Total supported files found: {len(files)}")

    for file in files[:20]:
        print(file)


if __name__ == "__main__":
    main()