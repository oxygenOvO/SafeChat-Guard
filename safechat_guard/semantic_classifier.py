"""语义风险分类器——输入检测链路的第三层（可降级）。

使用自建语料训练的 TF-IDF + LogisticRegression 轻量模型（joblib 序列化），
对归一化后的文本输出五个类别的概率：normal / ad / porn / violence / sensitive。

生产判定不是"取最大概率"这么简单，而是经过一个明确的语义门禁
（select_risk_prediction）：
1. top 类别必须是风险类（normal 不产生语义命中，最终动作仍由路由决定）；
2. top 概率必须超过该类别的独立阈值（category_thresholds）；
3. top 与 normal 的概率差必须超过最小间隔（min_margin），避免模糊判定；
4. 命中"安全语境"（如医疗、法律、教育场景）时不产生风险检测，
   防止科普/教学内容被误伤。

模型文件缺失、校验失败或启动试算失败时，分类器标为未就绪：
``score_text`` 返回 loaded=False。Pipeline 将可选模型降级为规则链路，必需模型不可用时停止初始化。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import hashlib
from pathlib import Path
from typing import Any

from .action_router import ActionRouter
from .models import Detection

try:
    import joblib
except ImportError:
    joblib = None


DEFAULT_CATEGORY_THRESHOLDS = {
    "ad": 0.65,
    "porn": 0.55,
    "violence": 0.55,
    "sensitive": 0.65,
}
DEFAULT_MIN_MARGIN = 0.10


def _validated_thresholds(
    category_thresholds: Mapping[str, float] | None,
) -> dict[str, float]:
    thresholds = dict(DEFAULT_CATEGORY_THRESHOLDS)
    if category_thresholds is not None:
        unknown = set(category_thresholds) - set(DEFAULT_CATEGORY_THRESHOLDS)
        if unknown:
            raise ValueError(f"unknown semantic threshold categories: {sorted(unknown)}")
        thresholds.update(
            {label: float(value) for label, value in category_thresholds.items()}
        )
    if any(not 0.0 <= value <= 1.0 for value in thresholds.values()):
        raise ValueError("semantic category thresholds must be between 0 and 1")
    return thresholds


def select_risk_prediction(
    classes: Sequence[Any],
    probabilities: Sequence[float],
    category_thresholds: Mapping[str, float],
    min_margin: float,
) -> tuple[str, float, float] | None:
    """Apply the production semantic gate to one probability vector."""
    pairs = [
        (str(label), float(probability))
        for label, probability in zip(classes, probabilities, strict=True)
    ]
    if not pairs:
        return None
    top_label, top_probability = max(pairs, key=lambda item: item[1])
    if top_label == "normal":
        return None

    threshold = category_thresholds.get(top_label)
    if threshold is None or top_probability < threshold:
        return None
    normal_probability = next(
        (probability for label, probability in pairs if label == "normal"),
        0.0,
    )
    if top_probability - normal_probability < min_margin:
        return None
    return top_label, top_probability, normal_probability


class SemanticClassifier:
    def __init__(
        self,
        model_path: str = "models/semantic_model.pkl",
        *,
        category_thresholds: Mapping[str, float] | None = None,
        min_margin: float = DEFAULT_MIN_MARGIN,
        expected_model_sha256: str | None = None,
    ):
        self.model_path = model_path
        self.model = None
        self._error = None
        self.expected_model_sha256 = (
            expected_model_sha256.lower() if expected_model_sha256 else None
        )
        self.actual_model_sha256 = None
        self.category_thresholds = _validated_thresholds(category_thresholds)
        self.min_margin = float(min_margin)
        if not 0.0 <= self.min_margin <= 1.0:
            raise ValueError("semantic minimum margin must be between 0 and 1")

        project_root = Path(__file__).parent.parent
        self._safety_router = self._load_safety_router(
            project_root / "config" / "action_rules_v1.json"
        )
        full_path = project_root / model_path
        if not full_path.is_file():
            self._error = "model file not found"
        elif self.expected_model_sha256 is not None:
            try:
                digest = hashlib.sha256()
                with full_path.open("rb") as model_file:
                    for chunk in iter(lambda: model_file.read(1024 * 1024), b""):
                        digest.update(chunk)
                self.actual_model_sha256 = digest.hexdigest()
            except OSError as exc:
                self._error = f"model hash failed: {type(exc).__name__}"
            if (
                self._error is None
                and self.actual_model_sha256 != self.expected_model_sha256
            ):
                self._error = "model sha256 mismatch"
        if self._error is None and joblib is None:
            self._error = "model dependency missing: joblib"
        elif self._error is None:
            try:
                model = joblib.load(full_path)
            except Exception as exc:
                self._error = f"model load failed: {type(exc).__name__}"
            else:
                try:
                    expected = len(model.classes_)
                    [probabilities] = model.predict_proba(["今天是个晴天。"])
                    if (not expected or len(probabilities) != expected
                            or not all(0.0 <= float(value) <= 1.0 for value in probabilities)):
                        raise ValueError("invalid semantic probability vector")
                except Exception as exc:
                    self._error = f"model inference check failed: {type(exc).__name__}"
                else:
                    self.model = model

        self.category_to_score = {
            "porn": 85,
            "violence": 85,
            "ad": 70,
            "sensitive": 70,
            "normal": 10,
        }
        self.cn_map = {
            "porn": "色情低俗",
            "violence": "暴力威胁",
            "ad": "广告引流",
            "sensitive": "敏感话术",
            "normal": "正常",
        }

    @staticmethod
    def _load_safety_router(rules_path: Path) -> ActionRouter | None:
        try:
            return ActionRouter(rules_path)
        except (OSError, TypeError, ValueError):
            return None

    def _is_protected_safety_context(self, text: str) -> bool:
        """判断是否属于受保护的 安全/教育/法律 语境（防误伤科普与教学内容）。"""
        if self._safety_router is None:
            return False
        result = self._safety_router.route(text, text, [], [])
        return (
            result["action"] == "pass"
            and bool(
                {"SAFE_CONTEXT", "LEGAL_DOMAIN_CONTEXT"}
                & set(result.get("reason_codes", []))
            )
        )

    def status(self) -> dict[str, Any]:
        """返回模型加载及启动试算结果、哈希校验和类别阈值。"""
        return {
            "enabled": self.model is not None,
            "loaded": self.model is not None,
            "model_path": self.model_path,
            "model_sha256_expected": self.expected_model_sha256,
            "model_sha256_actual": self.actual_model_sha256,
            "model_sha256_verified": (
                self.expected_model_sha256 is not None
                and self.actual_model_sha256 == self.expected_model_sha256
            ),
            "model_type": "sklearn_pipeline" if self.model is not None else None,
            "classes": [
                str(item) for item in getattr(self.model, "classes_", [])
            ] if self.model is not None else [],
            "category_thresholds": dict(self.category_thresholds),
            "min_margin": self.min_margin,
            "error": self._error,
        }

    def score_text(self, text: str) -> dict[str, Any]:
        """对文本执行完整语义评分，返回五类概率与门禁判定详情。

        返回字段：scores（各类概率）、top_category/top_score、normal_score、
        selected_category/selected_score（通过门禁的风险判定，可能为 None）、
        protected_context（是否命中安全语境）、threshold 等。
        模型未加载时返回 loaded=False 的空结果（不抛异常，支持降级）。
        """
        if not isinstance(text, str):
            raise TypeError("text must be a string")
        if self.model is None:
            return {
                "loaded": False, "scores": {}, "top_category": None,
                "top_score": None, "normal_score": None,
                "selected_category": None, "selected_score": None,
                "threshold": None, "normal_margin": self.min_margin,
                "category_thresholds": dict(self.category_thresholds),
                "protected_context": False, "error": self._error,
            }
        probabilities = self.model.predict_proba([text])[0]
        scores = {
            str(label): float(probability)
            for label, probability in zip(
                self.model.classes_, probabilities, strict=True
            )
        }
        top_category, top_score = max(scores.items(), key=lambda item: item[1])
        normal_score = float(scores.get("normal", 0.0))
        protected_context = self._is_protected_safety_context(text)
        selected = None if protected_context else select_risk_prediction(
            self.model.classes_, probabilities,
            self.category_thresholds, self.min_margin,
        )
        return {
            "loaded": True, "scores": scores,
            "top_category": top_category, "top_score": top_score,
            "normal_score": normal_score,
            "selected_category": selected[0] if selected else None,
            "selected_score": selected[1] if selected else None,
            "threshold": self.category_thresholds.get(top_category),
            "normal_margin": self.min_margin,
            "category_thresholds": dict(self.category_thresholds),
            "protected_context": protected_context, "error": None,
        }

    def detect(self, text: str, scored: dict[str, Any] | None = None) -> list[Detection]:
        """把语义评分结果转换为 Detection（命中时恰有一个，未过门禁返回空列表）。

        scored 参数允许传入 score_text 的已有结果，避免重复推理。
        Detection 分数由类别基础分结合置信度微调（>0.85 加分，<0.6 减分）。
        """
        scored = scored if scored is not None else self.score_text(text)
        label = scored["selected_category"]
        probability = scored["selected_score"]
        if label is None or probability is None:
            return []
        normal_probability = float(scored["normal_score"] or 0.0)

        score = self.category_to_score.get(label, 50)
        if probability > 0.85:
            score = min(score + 10, 100)
        elif probability < 0.6:
            score = max(score - 10, 0)

        detection = Detection(
            category=label,
            level="high" if score >= 80 else "medium",
            score=score,
            reason=(
                f"语义分类器判定为 {self.cn_map.get(label, label)}，"
                f"置信度 {probability:.2%}，相对normal差值 "
                f"{probability - normal_probability:.2%}"
            ),
            source="semantic_ml",
            matches=[f"{label}: {probability:.2%}"],
        )
        return [detection]
