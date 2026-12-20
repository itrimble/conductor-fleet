"""Optional CPU decision model. Only pinned data files are downloaded."""
import hashlib
import os
from pathlib import Path
import tempfile
from urllib.request import urlopen

from .trust import https_context

REVISION = "8d64b784777d2cf7d5527a0edab769bc323c84c1"
# SHA-256 manifest in the same order as a checksum file.
SHA256SUMS = """\
f10ac925e77c77a7d8214a0006c743477a47f718838961217066082a9b250938  config.json
f0b4dd30a096d74219314912e632f4a59f6a4bc513364d8f8a40afbfe4826c38  model.safetensors
c6abb691c8660a244a1828f7fd9681fd7108054b0376d4d7136bcf869df65ace  onnx/encoder_q8_xdown.onnx
38734bb17ef19f84c67b5eb5692bea19801ffd02cb5c5ffc11429e76b0242e08  tokenizer.json
"""
FILES = {name: digest for digest, name in (line.split() for line in SHA256SUMS.splitlines())}
REPOSITORY = "vllm-sr/vela3.1-pico-150m"


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def install(folder: Path):
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    for name, expected in FILES.items():
        target = folder / name
        if target.exists():
            if target.is_symlink() or digest(target) != expected:
                raise ValueError(f"Unexpected file at {target}. Use a new destination.")
            continue
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        url = f"https://huggingface.co/{REPOSITORY}/resolve/{REVISION}/{name}?download=true"
        print(f"Fetching {name}", flush=True)
        with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as body:
            temp = Path(body.name)
        try:
            with urlopen(url, timeout=75, context=https_context()) as src, temp.open("wb") as dest:
                if not src.geturl().startswith("https://"):
                    raise ValueError("Unexpected redirect")
                while chunk := src.read(2**20):
                    dest.write(chunk)
                    if dest.tell() > 650_000_000:
                        raise ValueError("Model file too large")
            if digest(temp) != expected:
                raise ValueError(f"Checksum mismatch in {name}")
            os.link(temp, target)
        finally:
            temp.unlink(missing_ok=True)


class DecisionModel:
    """Choice-only readout for Vela 3.1 Pico, using CPU and pinned tensors.

    Format and inference math from the Apache-2.0 upstream model card and
    encoder. No Python files or plugins are loaded from the model repository.
    """

    def __init__(self, folder: Path):
        import json
        import numpy as np
        import onnxruntime as ort
        from safetensors import safe_open
        from tokenizers import Tokenizer

        for name, expected in FILES.items():
            if (folder / name).is_symlink() or digest(folder / name) != expected:
                raise ValueError(f"Invalid model file {name}")
        self.np = np
        self.config = json.loads((folder / "config.json").read_bytes())
        self.tokenizer = Tokenizer.from_file(str(folder / "tokenizer.json")).compile()
        if self.tokenizer.get_vocab_size() != self.config["decision"]["n_vocab_base"]:
            raise ValueError("Tokenizer does not match checkpoint")
        options = ort.SessionOptions()
        options.intra_op_num_threads = 2
        options.inter_op_num_threads = 1
        options.add_session_config_entry("session.intra_op.allow_spinning", "0")
        self.encoder = ort.InferenceSession(
            str(folder / "onnx/encoder_q8_xdown.onnx"), options, providers=["CPUExecutionProvider"]
        )
        with safe_open(str(folder / "model.safetensors"), framework="numpy") as weights:
            self.params = {
                key: weights.get_tensor(key) for key in weights.keys()
                if key.startswith(("cls_mlp.", "w_o.", "w_q.", "w_p.", "norm.")) or key == "log_tau"
            }

    def _scores(self, states, markers, start):
        np, params = self.np, self.params

        def layer(x):
            centered = x - x.mean(axis=-1, keepdims=True)
            scaled = centered / np.sqrt(np.mean(centered**2, axis=-1, keepdims=True) + 1e-5)
            return params["norm.weight"] * scaled + params["norm.bias"]

        def project(prefix, x):
            return x @ params[prefix + ".weight"].T + params[prefix + ".bias"]

        def unit(x):
            return x / np.maximum(np.linalg.norm(x, axis=-1, keepdims=True), 1e-12)

        options = states[markers]
        query = project("w_q", layer(states[1]))
        value = unit(project("w_p", layer(states[start:-1].mean(axis=0))))
        keys = unit(project("w_o", layer(options)) + query)
        linear = project("cls_mlp.3", np.maximum(0, project("cls_mlp.0", options))).ravel()
        logits = (keys @ value) / np.exp(params["log_tau"]) + linear
        probabilities = np.exp(logits.astype(float) - logits.max())
        if not np.isfinite(probabilities).all():
            raise ValueError("Invalid classification result")
        return probabilities / probabilities.sum()

    def choose(self, text, question, choices, threshold=0.8):
        if not isinstance(text, str) or not text.strip() or len(text) > 4096:
            raise ValueError("Supply a short description")
        if not 2 <= len(choices) <= 16 or not 0 <= threshold <= 1:
            raise ValueError("Invalid decision criteria")

        def tokenize(value):
            return self.tokenizer.encode(value, add_special_tokens=False).ids

        tag = self.config["decision"]["marker_ids"]
        tokens = [self.config["bos_token_id"], tag["[Q]"], *tokenize(question)]
        markers = []
        for key, label in choices.items():
            markers.append(len(tokens))
            tokens.extend([tag["[O]"], *tokenize(f"{key}: {label}" if label else key)])
        tokens.append(tag["[SEP_SCHEMA]"])
        start = len(tokens)
        tokens.extend([tag["[SEG_user]"], *tokenize(text), self.config["eos_token_id"]])
        if len(tokens) > 1024:
            raise ValueError("Task exceeds the local classifier's token budget")
        indices = self.np.asarray([tokens], dtype=self.np.int64)
        feed = {"input_ids": indices, "attention_mask": self.np.ones_like(indices)}
        states = self.encoder.run(None, feed)[0][0]
        scores = dict(zip(choices, self._scores(states, markers, start).tolist(), strict=True))
        winner, other = sorted(scores, key=scores.get, reverse=True)[:2]
        abstain = scores[winner] < threshold or scores[winner] - scores[other] < 0.2
        return {"model": REPOSITORY, "choice": None if abstain else winner, "scores": scores,
                "role": "advisory", "revision": REVISION}
