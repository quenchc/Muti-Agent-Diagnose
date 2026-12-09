import os
from pathlib import Path

BGE = ("bge-m3", "5617a9f61b028005a4858fdac845db406aefb181")
RERANKER = ("bge-reranker-v2-m3", "953dc6f6f85a1b2dbfca4c34a2796e7dde08d41e")
BGE_WEIGHTS = "pytorch_model.bin"
RERANKER_WEIGHTS = "model.safetensors"
BGE_WEIGHTS_SHA256 = "b5e0ce3470abf5ef3831aa1bd5553b486803e83251590ab7ff35a117cf6aad38"
RERANKER_WEIGHTS_SHA256 = "d9e3e081faff1eefb84019509b2f5558fd74c1a05a2c7db22f74174fcedb5286"


class InvalidModelInput(ValueError):
    pass


def _model_source(model: tuple[str, str], weights: str):
    name, revision = model
    local = (
        Path(os.environ.get("CXO_MODEL_CACHE", "/var/lib/cxo-models")) / "weights" / name / revision
    )
    if (local / weights).is_file():
        return str(local), {"local_files_only": True, "trust_remote_code": False}
    return f"BAAI/{name}", {"revision": revision, "trust_remote_code": False}


def load_embeddings():
    import torch
    from transformers import AutoModel, AutoTokenizer

    source, options = _model_source(BGE, BGE_WEIGHTS)
    tokenizer = AutoTokenizer.from_pretrained(source, **options)
    model = AutoModel.from_pretrained(source, use_safetensors=False, **options).to("cpu").eval()

    def embed(texts: list[str], max_tokens: int):
        inputs = tokenizer(texts, padding=True, return_tensors="pt")
        if inputs["input_ids"].shape[1] > max_tokens:
            raise InvalidModelInput("Embedding input exceeds the requested token ceiling")
        with torch.inference_mode():
            hidden = model(**inputs).last_hidden_state[:, 0]
            return torch.nn.functional.normalize(hidden, dim=1).tolist()

    return embed


def load_reranker():
    import torch
    from transformers import AutoModelForSequenceClassification, AutoTokenizer

    if not torch.cuda.is_available():
        raise RuntimeError("CUDA is required for BAAI/bge-reranker-v2-m3")
    source, options = _model_source(RERANKER, RERANKER_WEIGHTS)
    tokenizer = AutoTokenizer.from_pretrained(source, **options)
    model = AutoModelForSequenceClassification.from_pretrained(
        source,
        dtype=torch.float16,
        device_map="cuda:0",
        use_safetensors=True,
        **options,
    ).eval()

    def rerank(query: str, passages: list[str], max_tokens: int):
        inputs = tokenizer([query] * len(passages), passages, padding=True, return_tensors="pt")
        if inputs["input_ids"].shape[1] > max_tokens:
            raise InvalidModelInput("Reranker input exceeds the requested token ceiling")
        with torch.inference_mode():
            logits = model(**inputs.to("cuda:0")).logits.flatten().float()
            scores = logits.sigmoid().tolist()
        return {
            "scores": scores,
            "device": str(model.device),
            "gpu_peak_allocated_bytes": torch.cuda.max_memory_allocated(),
            "gpu_peak_reserved_bytes": torch.cuda.max_memory_reserved(),
        }

    return rerank
