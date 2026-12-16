"""P3b3 本地 embedding（ONNX bge-small-zh-v1.5）：纯本机推理，不联网、不调 A、不建向量库。

边界（卡面 P3b3）：

- **懒加载**：首次 ``embed`` 才 import ``onnxruntime`` / ``tokenizers`` 并建 session；
  进程内只建一次，失败也只记一次（后续调用直接返回 ``None``，不再重试加载）；
- 池化口径：``last_hidden_state`` 的 **CLS**（第 0 个 token）+ **L2 归一化**，
  ``max_length=512``（超长截断），按 ``BATCH_SIZE`` 批量推理；
- **失败不抛**：模型目录缺失、依赖缺失、文件损坏、推理异常一律返回 ``None``，
  由上层 :func:`app.knowledge.hybrid.hybrid_rank` 回退纯 BM25；
- **进程内 LRU 缓存**文本向量（默认 512 条）：同一段候选文本第二次直接命中，
  不再跑推理（``cache_hit_count`` 反映命中次数，供 stats 观测）；
- 模型路径取 ``LOCAL_EMBED_MODEL_PATH``（默认 ``/models/bge-small-zh-v1.5``，容器内只读卷），
  找不到时再试本机开发目录 ``D:\\new\\models\\bge-small-zh-v1.5``；显式传入 ``model_dir``
  （测试/程序化装配）时**只认该目录**，不再回退到开发目录；
- 不读 transcript、不写库、不做跨进程共享（重启后缓存自然消失）。
"""

from __future__ import annotations

from collections import OrderedDict
from pathlib import Path
from threading import Lock
from typing import Any, Sequence

from app.config import DEFAULT_LOCAL_EMBED_MODEL_PATH, get_settings
from app.log import get_logger

logger = get_logger("knowledge.embed")

#: 容器内默认模型目录（compose 把宿主 ``${LOCAL_EMBED_MODEL_DIR:-../models}`` 只读挂到 ``/models``）。
DEFAULT_MODEL_DIR = DEFAULT_LOCAL_EMBED_MODEL_PATH
#: 本机开发 fallback（Windows 上直接跑 pytest/真实模型验证时用；容器里不存在会被跳过）。
FALLBACK_MODEL_DIRS: tuple[str, ...] = (r"D:\new\models\bge-small-zh-v1.5",)
MODEL_FILENAME = "model.onnx"
TOKENIZER_FILENAME = "tokenizer.json"
#: BGE 输入上限（超长截断，避免 OOM 与超长延迟）。
MAX_LENGTH = 512
#: 一次推理的文本条数。
BATCH_SIZE = 16
#: 进程内文本向量 LRU 上限。
CACHE_MAX = 512


def _text(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text or None


class LocalEmbedder:
    """ONNX 句向量：``embed(texts)`` 成功返回 ``list[list[float]]``，任何失败返回 ``None``。"""

    def __init__(
        self,
        model_dir: str | Path | None = None,
        *,
        batch_size: int = BATCH_SIZE,
        cache_max: int = CACHE_MAX,
    ) -> None:
        self._configured_dir = str(model_dir).strip() if model_dir else None
        self._batch_size = max(1, int(batch_size))
        self._cache_max = max(1, int(cache_max))
        self._cache: OrderedDict[str, tuple[float, ...]] = OrderedDict()
        self._lock = Lock()
        self._session: Any = None
        self._tokenizer: Any = None
        self._input_names: frozenset[str] = frozenset()
        self._output_name = ""
        self._ready = False
        self._failed = False
        self._cache_hits = 0

    # ---------------- 只读观测 ----------------

    @property
    def available(self) -> bool:
        """模型文件是否就位（只查目录，不加载、不推理）。"""
        return self._resolve_dir() is not None

    @property
    def loaded(self) -> bool:
        """session/tokenizer 是否已成功加载。"""
        return self._ready

    def prewarm(self) -> bool:
        """进程启动时预加载模型，避免第一个用户承担 95MB 模型加载。"""
        return self._ensure_ready()

    @property
    def cache_hit_count(self) -> int:
        """进程内向量缓存累计命中次数（stats.embedding_cached 用相邻两次快照差）。"""
        return self._cache_hits

    @property
    def cache_size(self) -> int:
        return len(self._cache)

    # ---------------- 对外接口 ----------------

    def embed(self, texts: Sequence[str]) -> list[list[float]] | None:
        """把文本批量编码成 L2 归一化向量；模型不可用/推理失败返回 ``None``（不抛异常）。"""
        items = self._normalize_texts(texts)
        if items is None:
            return None
        if not items:
            return []
        if not self._ensure_ready():
            return None
        try:
            return self._embed_items(items)
        except Exception as exc:  # 推理层任何异常都只降级，不把 500 抛给提问者
            logger.warning(
                "local_embed_failed",
                extra={"reason": type(exc).__name__, "texts": len(items)},
            )
            return None

    # ---------------- 内部：文本 / 路径 / 加载 ----------------

    @staticmethod
    def _normalize_texts(texts: Sequence[str]) -> list[str] | None:
        if isinstance(texts, str):
            return [texts]
        if not isinstance(texts, (list, tuple)):
            return None
        return [_text(item) or "" for item in texts]

    def _candidate_dirs(self) -> list[Path]:
        if self._configured_dir:
            # 显式指定的目录只认它：否则“传入 tmp 空目录”也会意外命中本机开发模型
            raw = [self._configured_dir]
        else:
            raw = [get_settings().local_embed_model_path, *FALLBACK_MODEL_DIRS]
        dirs: list[Path] = []
        seen: set[str] = set()
        for value in raw:
            text = _text(value)
            if text is None:
                continue
            path = Path(text)
            key = str(path).lower()
            if key in seen:
                continue
            seen.add(key)
            dirs.append(path)
        return dirs

    def _resolve_dir(self) -> Path | None:
        """第一个同时含 model.onnx 与 tokenizer.json 的目录。"""
        for path in self._candidate_dirs():
            if (path / MODEL_FILENAME).is_file() and (path / TOKENIZER_FILENAME).is_file():
                return path
        return None

    def _ensure_ready(self) -> bool:
        """建 session（只一次）；失败后永久返回 False，避免每次提问都重试加载 95MB。"""
        with self._lock:
            if self._ready:
                return True
            if self._failed:
                return False
            model_dir = self._resolve_dir()
            if model_dir is None:
                self._failed = True
                logger.warning("local_embed_unavailable", extra={"reason": "model_missing"})
                return False
            try:
                import onnxruntime as ort
                from tokenizers import Tokenizer

                tokenizer = Tokenizer.from_file(str(model_dir / TOKENIZER_FILENAME))
                tokenizer.enable_truncation(max_length=MAX_LENGTH)
                options = ort.SessionOptions()
                options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
                session = ort.InferenceSession(
                    str(model_dir / MODEL_FILENAME),
                    sess_options=options,
                    providers=["CPUExecutionProvider"],
                )
                input_names = frozenset(item.name for item in session.get_inputs())
                outputs = session.get_outputs()
            except Exception as exc:
                self._failed = True
                logger.warning(
                    "local_embed_unavailable",
                    extra={"reason": type(exc).__name__, "model_dir": str(model_dir)},
                )
                return False
            self._tokenizer = tokenizer
            self._session = session
            self._input_names = input_names
            self._output_name = next(
                (item.name for item in outputs if item.name == "last_hidden_state"),
                outputs[0].name if outputs else "last_hidden_state",
            )
            self._ready = True
            logger.info("local_embed_ready", extra={"model_dir": str(model_dir)})
            return True

    # ---------------- 内部：缓存 + 推理 ----------------

    def _embed_items(self, items: list[str]) -> list[list[float]] | None:
        vectors: list[list[float] | None] = [None] * len(items)
        pending: list[tuple[int, str]] = []
        with self._lock:
            for index, text in enumerate(items):
                cached = self._cache.get(text)
                if cached is None:
                    pending.append((index, text))
                    continue
                self._cache.move_to_end(text)
                self._cache_hits += 1
                vectors[index] = list(cached)

        if pending:
            encoded = self._encode_batch([text for _, text in pending])
            if len(encoded) != len(pending):
                raise RuntimeError("embedding batch size mismatch")
            with self._lock:
                for (index, text), vector in zip(pending, encoded):
                    vectors[index] = vector
                    self._cache[text] = tuple(vector)
                    self._cache.move_to_end(text)
                    while len(self._cache) > self._cache_max:
                        self._cache.popitem(last=False)

        if any(vector is None for vector in vectors):
            return None
        return [vector for vector in vectors if vector is not None]

    def _encode_batch(self, texts: list[str]) -> list[list[float]]:
        """一次前向：tokenizer 编码 → ONNX ``last_hidden_state`` → CLS + L2。"""
        import numpy as np

        encodings = self._tokenizer.encode_batch(list(texts))
        width = max((len(encoding.ids) for encoding in encodings), default=1) or 1
        input_ids = np.zeros((len(encodings), width), dtype=np.int64)
        attention_mask = np.zeros((len(encodings), width), dtype=np.int64)
        token_type_ids = np.zeros((len(encodings), width), dtype=np.int64)
        for row, encoding in enumerate(encodings):
            length = len(encoding.ids)
            input_ids[row, :length] = encoding.ids
            attention_mask[row, :length] = 1
            type_ids = list(getattr(encoding, "type_ids", []) or [])
            for position in range(min(length, len(type_ids))):
                token_type_ids[row, position] = type_ids[position]

        candidates = {
            "input_ids": input_ids,
            "attention_mask": attention_mask,
            "token_type_ids": token_type_ids,
        }
        feeds = {name: value for name, value in candidates.items() if name in self._input_names}
        hidden = self._session.run([self._output_name], feeds)[0]
        hidden = np.asarray(hidden)
        cls = hidden[:, 0, :].astype(np.float64)
        norms = np.linalg.norm(cls, axis=1, keepdims=True)
        norms[norms == 0.0] = 1.0
        normalized = cls / norms
        return [[float(value) for value in row] for row in normalized]


__all__ = [
    "BATCH_SIZE",
    "CACHE_MAX",
    "DEFAULT_MODEL_DIR",
    "FALLBACK_MODEL_DIRS",
    "LocalEmbedder",
    "MAX_LENGTH",
    "MODEL_FILENAME",
    "TOKENIZER_FILENAME",
]
