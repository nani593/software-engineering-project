from backend.ingestion.github_loader import clone_repository


def main():

    repository_url = (
        "https://github.com/psf/requests"
    )

    repository_path = clone_repository(repository_url)

    print("Repository cloned successfully!")
    print("Location:", repository_path)


if __name__ == "__main__":
    main()