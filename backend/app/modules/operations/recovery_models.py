"""Pinned external model files that are revalidated outside of the backup."""

_LAYOUT = "8f39ad3c0b4c58e9c2d2c84a38465abf757272d8"
_TABLES = "fc0f2d45e2218ea24bce5045f58a389aed16dc23"
FEATURES = {
    "BAAI/bge-m3": "embedding",
    "BAAI/bge-reranker-v2-m3": "rerank",
    "deepseek-ai/DeepSeek-V4.1-Flash": "context_budget",
}


def visual_models():
    hf = "huggingface/hub"
    entries = [
        (
            "docling-project/docling-layout-heron",
            _LAYOUT,
            f"{hf}/models--docling-project--docling-layout-heron/snapshots/{_LAYOUT}/model.safetensors",
            "00333a43451945aaf89db8ca9c0a17e75d1537c17db60fdb91aa95f4c7929e0c",
        ),
        (
            "docling-project/docling-models",
            _TABLES,
            f"{hf}/models--docling-project--docling-models/snapshots/{_TABLES}/"
            "model_artifacts/tableformer/accurate/tableformer_accurate.safetensors",
            "2a7d6c924b3cd12fb99a09280ca9c33a89c5d60b93253617d2e088c1a40374d9",
        ),
        (
            "RapidOCR/PP-OCRv6",
            "rapidocr-3.10.0",
            "rapidocr/PP-OCRv6_det_small.onnx",
            "090f04abcd9d9a7498bc4ebf677e4cb9bdce1fe4197ddb7e529f1ef44e1ff94f",
        ),
        (
            "RapidOCR/PP-OCRv6",
            "rapidocr-3.10.0",
            "rapidocr/PP-OCRv6_rec_small.onnx",
            "6f327246b50388f3c176ae304bd95767ea6dc0c9ae92153ef8cbe210b3c14884",
        ),
        (
            "RapidOCR/PP-OCRv6",
            "rapidocr-3.10.0",
            "rapidocr/ch_ppocr_mobile_v2.0_cls_mobile.onnx",
            "e47acedf663230f8863ff1ab0e64dd2d82b838fceb5957146dab185a89d6215c",
        ),
    ]
    return [
        {
            "model": name,
            "revision": revision,
            "path": path,
            "sha256": digest,
            "feature": "visual_parse",
            "layout": "cache",
        }
        for name, revision, path, digest in entries
    ]
