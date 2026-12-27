"""CPU ONNX adapter for BAAI/bge-small-en-v1.5 (CLS pooling)."""

from pathlib import Path

import numpy as np
import onnxruntime as ort
from tokenizers import Tokenizer


class OnnxBGE:
    max_seq_length = 512

    def __init__(self, directory: str = "model") -> None:
        path = Path(directory)
        self._tokenizer = Tokenizer.from_file(str(path / "tokenizer.json"))
        self._tokenizer.no_padding()
        self._tokenizer.no_truncation()
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 1
        opts.inter_op_num_threads = 1
        self._session = ort.InferenceSession(
            str(path / "model.onnx"),
            sess_options=opts,
            providers=["CPUExecutionProvider"],
        )

    def get_sentence_embedding_dimension(self) -> int:
        return 384

    def tokenizer(
        self, text: str, *, add_special_tokens: bool = True, truncation: bool = False
    ):
        if truncation:
            raise ValueError("Unexpected truncation request.")
        return {
            "input_ids": self._tokenizer.encode(
                text, add_special_tokens=add_special_tokens
            ).ids
        }

    def encode(
        self,
        texts,
        *,
        batch_size=16,
        normalize_embeddings=True,
        convert_to_numpy=True,
        show_progress_bar=False,
    ):
        single = isinstance(texts, str)
        texts = [texts] if single else texts
        rows = []
        for start in range(0, len(texts), batch_size):
            batch = self._tokenizer.encode_batch(texts[start : start + batch_size])
            length = max(len(e.ids) for e in batch)
            if length > self.max_seq_length:
                raise ValueError("Embedding input exceeds sequence limit.")
            ids = np.zeros((len(batch), length), dtype=np.int64)
            masks = np.zeros_like(ids)
            types = np.zeros_like(ids)
            for i, e in enumerate(batch):
                ids[i, : len(e.ids)] = e.ids
                masks[i, : len(e.ids)] = e.attention_mask
                types[i, : len(e.ids)] = e.type_ids
            hidden = self._session.run(
                ["last_hidden_state"],
                {"input_ids": ids, "attention_mask": masks, "token_type_ids": types},
            )[0]
            cls = hidden[:, 0, :]
            if normalize_embeddings:
                cls = cls / np.linalg.norm(cls, axis=1, keepdims=True)
            rows.append(cls)
        result = np.concatenate(rows, axis=0)
        return result[0] if single else result
