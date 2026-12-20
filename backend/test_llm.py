from backend.core.llm import get_llm


def main():
    llm = get_llm()

    response = llm.invoke(
        "Explain how RAG works in five bullet points."
    )

    print(response.content)


if __name__ == "__main__":
    main()