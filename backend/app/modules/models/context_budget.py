import os
from hashlib import file_digest
from pathlib import Path

MAX_SEGMENTS = 12
MAX_TOKENS = 8_000
MAX_CANDIDATES = 90
SEPARATOR = "\n\n"
TOKENIZER_REPO = "deepseek-ai/DeepSeek-V4.1-Flash"
TOKENIZER_REVISION = "517ef625df97ec57aadc91b67506a57c20fdc5bb"
TOKENIZER_ID = f"{TOKENIZER_REPO}@{TOKENIZER_REVISION}"
TOKENIZER_SHA256 = "c90dfa01249db1be4245780a052ede752e1361c612ac6d08e2bdada7d599476b"


def choose(fragments, count_tokens, max_segments, max_tokens):
    indices = []
    accepted = []
    tokens = 0
    for index, fragment in enumerate(fragments):
        if len(indices) >= max_segments:
            break
        candidate = SEPARATOR.join([*accepted, fragment])
        total = count_tokens(candidate)
        if total <= max_tokens:
            indices.append(index)
            accepted.append(fragment)
            tokens = total
    return {"indices": indices, "tokens": tokens}


def load_context_budget():
    from huggingface_hub import hf_hub_download
    from tokenizers import Tokenizer

    cache = Path(os.environ.get("CXO_MODEL_CACHE", "/var/lib/cxo-models"))
    source = (
        cache / "weights" / TOKENIZER_REPO.split("/")[-1] / TOKENIZER_REVISION / "tokenizer.json"
    )
    if not source.is_file():
        source = Path(
            hf_hub_download(
                repo_id=TOKENIZER_REPO, filename="tokenizer.json", revision=TOKENIZER_REVISION
            )
        )
    with source.open("rb") as stream:
        if file_digest(stream, "sha256").hexdigest() != TOKENIZER_SHA256:
            raise ValueError("The context tokenizer does not match the locked model revision")
    tokenizer = Tokenizer.from_file(str(source))

    def count(text):
        return len(tokenizer.encode(text, add_special_tokens=False).ids)

    def budget(fragments, max_segments, max_tokens):
        return choose(fragments, count, max_segments, max_tokens) | {
            "tokenizer": TOKENIZER_ID,
        }

    return budget
