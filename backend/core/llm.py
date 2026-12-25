import os

from dotenv import load_dotenv
from langchain_groq import ChatGroq

load_dotenv()


class MissingLLMConfiguration(ValueError):
    """The answer provider has not been configured."""


def get_llm():

    api_key = os.getenv("GROQ_API_KEY")

    if not api_key:
        raise MissingLLMConfiguration("GROQ_API_KEY is missing")

    return ChatGroq(
        model=os.getenv(
            "GROQ_MODEL",
            "openai/gpt-oss-20b"
        ),
        temperature=0,
        max_retries=2,
        timeout=60
    )
