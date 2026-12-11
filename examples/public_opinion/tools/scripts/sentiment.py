"""Run the upstream five-level sentiment classifier against a locally provisioned checkpoint."""

import hashlib
import os
from functools import lru_cache
from pathlib import Path

from cordate.errors import ResearchError
from cordate.shared_folder import io


@lru_cache(maxsize=1)
def load_model(directory):
    try:
        from transformers import AutoModelForSequenceClassification, AutoTokenizer
    except ImportError as exc:
        raise ResearchError(
            "sentiment_unconfigured", "请安装 cordate-profiles[sentiment]"
        ) from exc
    tokenizer = AutoTokenizer.from_pretrained(
        directory, local_files_only=True, trust_remote_code=False
    )
    model = AutoModelForSequenceClassification.from_pretrained(
        directory, local_files_only=True, trust_remote_code=False, use_safetensors=True
    )
    expected = ["Very Negative", "Negative", "Neutral", "Positive", "Very Positive"]
    if [
        model.config.id2label.get(i) for i in range(model.config.num_labels)
    ] != expected:
        raise ResearchError("invalid_model", "本工具需要原项目约定的五级情绪分类模型")
    with (Path(directory) / "model.safetensors").open("rb") as weights:
        weight_hash = hashlib.file_digest(weights, "sha256").hexdigest()
    return tokenizer, model.eval(), weight_hash


def classify(directory, texts):
    tokenizer, model, weight_hash = load_model(directory)
    import torch

    labels = ["非常负面", "负面", "中性", "正面", "非常正面"]
    cleaned = [" ".join(text.split()) for text in texts]
    if not all(cleaned):
        raise ResearchError("invalid_sample", "样本文本含空白行")
    result = []
    with torch.inference_mode():
        for offset in range(0, len(cleaned), 8):
            batch = cleaned[offset : offset + 8]
            tokens = tokenizer(
                batch,
                return_tensors="pt",
                padding=True,
                truncation=True,
                max_length=512,
            )
            scores = torch.softmax(model(**tokens).logits, dim=-1).tolist()
            for row in scores:
                index = max(range(5), key=row.__getitem__)
                result.append(
                    {
                        "index": len(result),
                        "label": labels[index],
                        "confidence": row[index],
                        "probabilities": dict(zip(labels, row)),
                    }
                )
    return {
        "architecture": model.config.model_type,
        "weights_sha256": weight_hash,
        "count": len(result),
        "observations": result,
    }


async def classify_sentiment(args, context):
    directory = os.environ.get("CORDATE_SENTIMENT_MODEL")
    if not directory or not Path(directory).is_dir():
        raise ResearchError(
            "sentiment_unconfigured",
            "请在节点上用 CORDATE_SENTIMENT_MODEL 指定本地五级模型目录",
        )
    await context.checkpoint()
    return await io(classify, directory, args["texts"])
