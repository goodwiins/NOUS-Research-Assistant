"""Resource budget for plain-text document ingestion.

The upload byte limit is much larger than the safe input to spaCy and to the
pipeline's whole-document word/sentence lists. Keep these caps shared by the
upload validator and worker so retries of older documents cannot bypass them.
The current file-type mapper also sends .doc and .docx to DocumentType.TEXT;
they share this budget until they have a separate parser.
"""

import os
import re

# Stay at or below spaCy's default one-million-character input limit. The token and
# sentence caps also bound Python list expansion for short-token input.
MAX_TEXT_INGESTION_BYTES = 1_000_000
MAX_TEXT_INGESTION_TOKENS = 50_000
MAX_TEXT_INGESTION_SENTENCES = 20_000
_SENTENCE_DELIMITERS = frozenset(".!?。！？")


class TextIngestionLimitExceeded(ValueError):
    """The document exceeds the plain-text processing budget."""


def check_text_file_size(size_bytes: int) -> None:
    """Reject oversized text before a worker downloads or reads it."""
    if size_bytes < 0 or size_bytes > MAX_TEXT_INGESTION_BYTES:
        raise TextIngestionLimitExceeded("Text file exceeds processing size limit")


def check_text_density(text: str) -> None:
    """Bound word and punctuation tokens without building whole-text lists."""
    if len(text) > MAX_TEXT_INGESTION_BYTES:
        raise TextIngestionLimitExceeded("Text file exceeds processing size limit")
    if (
        sum(char in _SENTENCE_DELIMITERS for char in text)
        > MAX_TEXT_INGESTION_SENTENCES
    ):
        raise TextIngestionLimitExceeded("Text file exceeds sentence limit")
    # spaCy also tokenizes punctuation in a single whitespace-delimited word.
    for count, _ in enumerate(re.finditer(r"\w+|[^\w\s]", text), start=1):
        if count > MAX_TEXT_INGESTION_TOKENS:
            raise TextIngestionLimitExceeded("Text file exceeds token limit")


def read_bounded_text_file(file_path: str, *, allow_latin1: bool = False) -> str:
    """Read with a byte cap while preserving each caller's decode policy."""
    check_text_file_size(os.path.getsize(file_path))
    with open(file_path, "rb") as file:
        data = file.read(MAX_TEXT_INGESTION_BYTES + 1)
    check_text_file_size(len(data))
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        if not allow_latin1:
            raise
        text = data.decode("latin-1")
    check_text_density(text)
    return text
