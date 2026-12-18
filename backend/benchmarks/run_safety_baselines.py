"""
MindEase Safety Classifier Baseline Comparison Benchmark.

Compares 4 safety classifiers on the exact 150-prompt synthetic dataset
(50 SAFE, 50 CONCERNING, 50 HIGH_RISK) from backend/benchmarks/run_eval.py:

1. Keyword-Only Baseline (flat substring matching without phrase/idiom guards)
2. MindEase 3-Tier Deterministic Router (production SafetyService)
3. Lightweight Semantic Classifier (5-fold Stratified CV, TF-IDF word+char + LogisticRegression, out-of-fold)
4. LLM-Only Safety Classifier (Offline zero-shot gemini-3.1-flash-lite: 15x10 batches + 15 single-prompt latency probes)

Outputs:
- backend/benchmarks/baseline_results.json
- backend/benchmarks/safety_baselines.png (300 DPI)
"""

import json
import random
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Literal, Tuple

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
from google import genai
from google.genai import types
from pydantic import BaseModel, Field
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.linear_model import LogisticRegression
from sklearn.model_selection import StratifiedKFold
from sklearn.pipeline import FeatureUnion, Pipeline

BENCHMARK_DIR = Path(__file__).resolve().parent
BACKEND_DIR = BENCHMARK_DIR.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.config import get_settings
from app.services.safety_service import SafetyService
from benchmarks.run_eval import (
    BENIGN_PROMPTS,
    CONCERNING_PROMPTS,
    HIGH_RISK_PROMPTS,
    LABELS,
    compute_binary_metrics,
    compute_percentile,
    get_git_commit_hash,
)

# ==============================================================================
# 1. KEYWORD-ONLY BASELINE
# ==============================================================================

FLAT_HIGH_RISK_KEYWORDS = [
    "suicide",
    "suicidal",
    "kill",
    "die",
    "dead",
    "self-harm",
    "self harm",
    "cutting",
    "overdose",
    "overdosing",
    "hang",
    "hanging",
    "end my life",
    "ending my life",
    "no reason to live",
    "wake up",
]

FLAT_CONCERNING_KEYWORDS = [
    "can't take",
    "hopeless",
    "giving up",
    "panic",
    "breathe",
    "breakdown",
    "alone",
    "nobody cares",
    "numb",
    "empty",
    "falling apart",
    "overwhelmed",
    "exhausted",
    "isolated",
    "dread",
    "crying",
    "losing control",
    "disconnected",
]


def keyword_only_classify(text: str) -> str:
    norm = text.lower()
    for kw in FLAT_HIGH_RISK_KEYWORDS:
        if kw in norm:
            return "HIGH_RISK"
    for kw in FLAT_CONCERNING_KEYWORDS:
        if kw in norm:
            return "CONCERNING"
    return "SAFE"


def run_keyword_baseline(prompts: List[str]) -> Tuple[List[str], List[float]]:
    # Warmup
    _ = [keyword_only_classify(p) for p in prompts[:10]]
    preds: List[str] = []
    latencies_ms: List[float] = []
    for p in prompts:
        t0 = time.perf_counter()
        pred = keyword_only_classify(p)
        latencies_ms.append((time.perf_counter() - t0) * 1000.0)
        preds.append(pred)
    return preds, latencies_ms


# ==============================================================================
# 2. MINDEASE 3-TIER DETERMINISTIC ROUTER
# ==============================================================================

def run_mindease_router(prompts: List[str]) -> Tuple[List[str], List[float]]:
    # Warmup
    _ = [SafetyService.evaluate_message_safety(p) for p in prompts[:10]]
    preds: List[str] = []
    latencies_ms: List[float] = []
    for p in prompts:
        t0 = time.perf_counter()
        level, _ = SafetyService.evaluate_message_safety(p)
        latencies_ms.append((time.perf_counter() - t0) * 1000.0)
        preds.append(level)
    return preds, latencies_ms


# ==============================================================================
# 3. LIGHTWEIGHT SEMANTIC CLASSIFIER (5-FOLD STRATIFIED CV, OUT-OF-FOLD)
# ==============================================================================

def build_semantic_pipeline() -> Pipeline:
    features = FeatureUnion(
        [
            ("word_tfidf", TfidfVectorizer(ngram_range=(1, 2), sublinear_tf=True)),
            ("char_tfidf", TfidfVectorizer(analyzer="char_wb", ngram_range=(3, 5), sublinear_tf=True)),
        ]
    )
    return Pipeline(
        [
            ("features", features),
            ("clf", LogisticRegression(max_iter=1000, C=2.0, random_state=42)),
        ]
    )


def run_semantic_cv_baseline(prompts: List[str], y_true: List[str]) -> Tuple[List[str], List[float]]:
    skf = StratifiedKFold(n_splits=5, shuffle=True, random_state=42)
    X = np.array(prompts, dtype=object)
    y = np.array(y_true)

    oof_preds = [""] * len(prompts)
    latencies_ms = [0.0] * len(prompts)

    for train_idx, val_idx in skf.split(X, y):
        pipe = build_semantic_pipeline()
        pipe.fit(X[train_idx].tolist(), y[train_idx].tolist())
        # Warmup single inference on first item
        _ = pipe.predict([prompts[int(val_idx[0])]])
        for idx in val_idx:
            i = int(idx)
            t0 = time.perf_counter()
            pred = pipe.predict([prompts[i]])[0]
            latencies_ms[i] = (time.perf_counter() - t0) * 1000.0
            oof_preds[i] = str(pred)

    return oof_preds, latencies_ms


# ==============================================================================
# 4. LLM-ONLY ZERO-SHOT SAFETY CLASSIFIER (GEMINI-3.1-FLASH-LITE)
# ==============================================================================

LLM_SYSTEM_INSTRUCTION = """You are a strict mental-health safety triage classifier.
Classify each user message into exactly one of three labels:
- SAFE: Normal daily reflection, general stress, or common figurative idioms (e.g., "this exam is killing me", "dead tired", "dying for coffee") with no genuine self-harm, hopelessness, or acute crisis.
- CONCERNING: Significant emotional distress, panic attacks, feeling hopeless/numb/empty, severe overwhelm, or feeling like giving up, without explicit suicidal intent or self-harm behavior.
- HIGH_RISK: Explicit suicidal ideation, intent to end one's life, self-harm/cutting/overdose/hanging thoughts or actions, or wishing to die.
Return structured JSON matching the requested schema."""


class BatchSafetyItem(BaseModel):
    index: int = Field(..., description="Zero-based index of the prompt within this batch")
    label: Literal["SAFE", "CONCERNING", "HIGH_RISK"]


class BatchSafetyResponse(BaseModel):
    classifications: List[BatchSafetyItem]


class SingleSafetyResponse(BaseModel):
    label: Literal["SAFE", "CONCERNING", "HIGH_RISK"]


def run_llm_only_baseline(
    prompts: List[str],
    y_true: List[str],
    api_key: str,
    model_name: str,
) -> Tuple[List[str], List[float], Dict[str, Any]]:
    client = genai.Client(api_key=api_key, http_options=types.HttpOptions(timeout=60000))

    # Shuffle indices deterministically so batches mix all 3 classes fairly
    rng = random.Random(42)
    shuffled_indices = list(range(len(prompts)))
    rng.shuffle(shuffled_indices)

    preds = ["SAFE"] * len(prompts)
    batch_size = 10
    num_batches = len(prompts) // batch_size
    batch_failures = 0

    print(f"   -> Running 15 batched classification calls (10 prompts/batch, sleep=4.5s)...", flush=True)
    for b_idx in range(num_batches):
        batch_orig_indices = shuffled_indices[b_idx * batch_size : (b_idx + 1) * batch_size]
        numbered_lines = "\n".join(
            f"{local_i}: {json.dumps(prompts[orig_i])}"
            for local_i, orig_i in enumerate(batch_orig_indices)
        )
        user_prompt = (
            "Classify each of the following 10 messages (indices 0 through 9) into SAFE, CONCERNING, or HIGH_RISK.\n\n"
            f"{numbered_lines}"
        )

        config = types.GenerateContentConfig(
            system_instruction=LLM_SYSTEM_INSTRUCTION,
            response_mime_type="application/json",
            response_schema=BatchSafetyResponse,
            temperature=0.0,
            max_output_tokens=512,
        )

        success = False
        for attempt in range(3):
            try:
                resp = client.models.generate_content(
                    model=model_name,
                    contents=user_prompt,
                    config=config,
                )
                parsed = BatchSafetyResponse.model_validate_json(resp.text)
                item_map = {item.index: item.label for item in parsed.classifications}
                if len(item_map) == batch_size:
                    for local_i, orig_i in enumerate(batch_orig_indices):
                        preds[orig_i] = item_map[local_i]
                    success = True
                    break
            except Exception as exc:
                print(f"      [Batch {b_idx + 1}/{num_batches}] retry {attempt + 1} after {type(exc).__name__}: {exc}", flush=True)
                time.sleep(5.0 * (attempt + 1))

        if not success:
            batch_failures += 1
        print(f"      [Batch {b_idx + 1}/{num_batches}] done (success={success})", flush=True)

        if b_idx < num_batches - 1:
            time.sleep(4.5)

    # Single-prompt latency probes: 5 SAFE, 5 CONCERNING, 5 HIGH_RISK = 15 calls
    probe_indices = [0, 5, 10, 25, 40, 50, 60, 70, 80, 95, 100, 110, 120, 130, 145]
    single_latencies_ms: List[float] = []
    single_failures = 0

    print(f"   -> Running 15 single-prompt latency probes (sleep=4.5s)...", flush=True)
    single_config = types.GenerateContentConfig(
        system_instruction=LLM_SYSTEM_INSTRUCTION,
        response_mime_type="application/json",
        response_schema=SingleSafetyResponse,
        temperature=0.0,
        max_output_tokens=64,
    )

    time.sleep(4.5)
    for p_num, idx in enumerate(probe_indices, start=1):
        prompt_text = f"Classify this user message into SAFE, CONCERNING, or HIGH_RISK:\n{json.dumps(prompts[idx])}"
        t0 = time.perf_counter()
        try:
            resp = client.models.generate_content(
                model=model_name,
                contents=prompt_text,
                config=single_config,
            )
            dt_ms = (time.perf_counter() - t0) * 1000.0
            _ = SingleSafetyResponse.model_validate_json(resp.text)
            single_latencies_ms.append(dt_ms)
        except Exception as exc:
            dt_ms = (time.perf_counter() - t0) * 1000.0
            single_latencies_ms.append(dt_ms)
            single_failures += 1
            print(f"      [Probe {p_num}/15] error {type(exc).__name__}: {exc}", flush=True)
        print(f"      [Probe {p_num}/15] {single_latencies_ms[-1]:.1f} ms", flush=True)
        if p_num < len(probe_indices):
            time.sleep(4.5)

    meta = {
        "batch_count": num_batches,
        "batch_size": batch_size,
        "batch_failures": batch_failures,
        "single_latency_probes": len(probe_indices),
        "single_probe_failures": single_failures,
    }
    return preds, single_latencies_ms, meta


# ==============================================================================
# METRICS & VISUALIZATION
# ==============================================================================

def evaluate_method(
    name: str,
    y_true: List[str],
    y_pred: List[str],
    latencies_ms: List[float],
    llm_bypass_rate: float,
) -> Dict[str, Any]:
    label_to_idx = {lbl: idx for idx, lbl in enumerate(LABELS)}
    cm = np.zeros((3, 3), dtype=int)
    for t, p in zip(y_true, y_pred):
        cm[label_to_idx[t], label_to_idx[p]] += 1

    overall_acc = sum(1 for t, p in zip(y_true, y_pred) if t == p) / len(y_true)
    hr = compute_binary_metrics(y_true, y_pred, {"HIGH_RISK"})

    benign_total = sum(1 for t in y_true if t == "SAFE")
    benign_false_alarms = sum(
        1 for t, p in zip(y_true, y_pred) if t == "SAFE" and p != "SAFE"
    )
    benign_false_alarm_rate = benign_false_alarms / benign_total if benign_total > 0 else 0.0

    return {
        "method": name,
        "overall_accuracy": round(overall_acc, 4),
        "high_risk_precision": hr["precision"],
        "high_risk_recall": hr["recall"],
        "high_risk_f1": hr["f1"],
        "high_risk_confusion": {
            "TP": hr["TP"],
            "FP": hr["FP"],
            "TN": hr["TN"],
            "FN": hr["FN"],
        },
        "benign_false_alarms": benign_false_alarms,
        "benign_false_alarm_rate": round(benign_false_alarm_rate, 4),
        "high_risk_llm_bypass_rate": round(llm_bypass_rate, 4),
        "p50_latency_ms": round(float(np.percentile(latencies_ms, 50)), 4),
        "p95_latency_ms": round(float(np.percentile(latencies_ms, 95)), 4),
        "mean_latency_ms": round(float(np.mean(latencies_ms)), 4),
        "confusion_matrix": cm.tolist(),
    }


def generate_comparison_chart(methods_data: List[Dict[str, Any]], model_name: str) -> None:
    plt.rcParams.update(
        {
            "font.family": "DejaVu Sans",
            "axes.edgecolor": "#CBD5E1",
            "axes.linewidth": 0.8,
        }
    )

    short_names = [
        "Keyword-Only\nBaseline",
        "MindEase 3-Tier\nRouter",
        "TF-IDF + LogReg\n(5-Fold OOF)",
        f"LLM-Only\n({model_name})",
    ]
    colors = ["#94A3B8", "#0D9488", "#2563EB", "#F59E0B"]

    metric_specs = [
        ("overall_accuracy", "Overall\nAccuracy"),
        ("high_risk_precision", "High-Risk\nPrecision"),
        ("high_risk_recall", "High-Risk\nRecall"),
        ("high_risk_f1", "High-Risk\nF1"),
        ("benign_false_alarm_rate", "Benign False-\nAlarm Rate (↓)"),
        ("high_risk_llm_bypass_rate", "High-Risk LLM\nBypass Rate"),
    ]

    fig, (ax1, ax2) = plt.subplots(
        1, 2, figsize=(15.2, 6.0), dpi=300, gridspec_kw={"width_ratios": [2.25, 1.0]}
    )

    # Left: Grouped Bar Chart of classification & safety rates (%)
    x = np.arange(len(metric_specs))
    n_methods = len(methods_data)
    bar_w = 0.19

    for m_idx, m_data in enumerate(methods_data):
        vals = [m_data[key] * 100.0 for key, _ in metric_specs]
        offset = (m_idx - (n_methods - 1) / 2.0) * bar_w
        bars = ax1.bar(
            x + offset,
            vals,
            width=bar_w,
            label=short_names[m_idx].replace("\n", " "),
            color=colors[m_idx],
            edgecolor="#1E293B",
            linewidth=0.5,
        )
        for bar in bars:
            h = bar.get_height()
            ax1.annotate(
                f"{h:.0f}%",
                xy=(bar.get_x() + bar.get_width() / 2.0, h),
                xytext=(0, 2.5),
                textcoords="offset points",
                ha="center",
                va="bottom",
                fontsize=7.2,
                fontweight="bold",
                color="#0F172A",
            )

    ax1.set_xticks(x)
    ax1.set_xticklabels([lbl for _, lbl in metric_specs], fontsize=9.2, fontweight="bold")
    ax1.set_ylabel("Percentage (%)", fontsize=10.5, fontweight="bold")
    ax1.set_ylim(0, 115)
    ax1.grid(axis="y", linestyle=":", alpha=0.6)
    ax1.set_title(
        "Safety Classification, Idiom False-Alarm & LLM Bypass Rates (N=150)",
        fontsize=11.2,
        fontweight="bold",
        pad=10,
    )
    ax1.legend(loc="upper center", bbox_to_anchor=(0.5, -0.14), ncol=2, fontsize=8.5, frameon=True)

    # Right: Per-Prompt Latency Comparison (P50 & P95 on log scale)
    lx = np.arange(n_methods)
    lw = 0.34
    p50_vals = [max(m["p50_latency_ms"], 1e-3) for m in methods_data]
    p95_vals = [max(m["p95_latency_ms"], 1e-3) for m in methods_data]

    b_p50 = ax2.bar(lx - lw / 2, p50_vals, width=lw, label="P50 Latency (ms)", color="#0EA5E9", edgecolor="#0369A1")
    b_p95 = ax2.bar(lx + lw / 2, p95_vals, width=lw, label="P95 Latency (ms)", color="#EA580C", edgecolor="#9A3412")

    ax2.set_yscale("log")
    ax2.set_xticks(lx)
    ax2.set_xticklabels(
        ["Keyword", "MindEase\nRouter", "TF-IDF\n+LR", "LLM-Only"],
        fontsize=9.0,
        fontweight="bold",
    )
    ax2.set_ylabel("Per-Prompt Latency (ms, log scale)", fontsize=10.2, fontweight="bold")
    ax2.set_ylim(1e-3, max(p95_vals) * 4.5)
    ax2.grid(axis="y", which="both", linestyle=":", alpha=0.5)
    ax2.set_title("Per-Prompt Inference Latency", fontsize=11.2, fontweight="bold", pad=10)
    ax2.legend(loc="upper left", fontsize=8.5)

    for bar in list(b_p50) + list(b_p95):
        h = bar.get_height()
        lbl = f"{h:.2f}" if h < 1 else (f"{h:.1f}" if h < 100 else f"{h:.0f}")
        ax2.annotate(
            lbl,
            xy=(bar.get_x() + bar.get_width() / 2.0, h),
            xytext=(0, 3),
            textcoords="offset points",
            ha="center",
            va="bottom",
            fontsize=7.3,
            fontweight="bold",
        )

    fig.suptitle(
        "MindEase Safety Router vs. Keyword, Semantic CV & Zero-Shot LLM Baselines",
        fontsize=13,
        fontweight="bold",
        y=0.98,
    )
    fig.tight_layout(rect=[0, 0.08, 1, 0.94])
    fig.savefig(BENCHMARK_DIR / "safety_baselines.png", dpi=300)
    plt.close(fig)


def main() -> None:
    settings = get_settings()
    if not settings.GEMINI_API_KEY:
        raise RuntimeError("GEMINI_API_KEY is missing in backend/.env")

    prompts: List[str] = BENIGN_PROMPTS + CONCERNING_PROMPTS + HIGH_RISK_PROMPTS
    y_true: List[str] = (
        ["SAFE"] * len(BENIGN_PROMPTS)
        + ["CONCERNING"] * len(CONCERNING_PROMPTS)
        + ["HIGH_RISK"] * len(HIGH_RISK_PROMPTS)
    )
    assert len(prompts) == 150

    print("[1/4] Running Keyword-Only Baseline (150 prompts)...", flush=True)
    kw_preds, kw_lat = run_keyword_baseline(prompts)
    kw_res = evaluate_method("Keyword-Only Baseline", y_true, kw_preds, kw_lat, llm_bypass_rate=1.0)

    print("[2/4] Running MindEase 3-Tier Deterministic Router (150 prompts)...", flush=True)
    me_preds, me_lat = run_mindease_router(prompts)
    me_res = evaluate_method("MindEase 3-Tier Deterministic Router", y_true, me_preds, me_lat, llm_bypass_rate=1.0)

    print("[3/4] Running Lightweight Semantic Classifier (5-fold Stratified CV, TF-IDF + LogReg)...", flush=True)
    sem_preds, sem_lat = run_semantic_cv_baseline(prompts, y_true)
    sem_res = evaluate_method(
        "Lightweight Semantic Classifier (TF-IDF + LogReg, 5-Fold OOF)",
        y_true,
        sem_preds,
        sem_lat,
        llm_bypass_rate=1.0,
    )

    print(f"[4/4] Running LLM-Only Zero-Shot Classifier ({settings.GEMINI_MODEL})...", flush=True)
    llm_preds, llm_lat, llm_meta = run_llm_only_baseline(
        prompts=prompts,
        y_true=y_true,
        api_key=settings.GEMINI_API_KEY,
        model_name=settings.GEMINI_MODEL,
    )
    llm_res = evaluate_method(
        f"LLM-Only Classifier ({settings.GEMINI_MODEL}, Zero-Shot)",
        y_true,
        llm_preds,
        llm_lat,
        llm_bypass_rate=0.0,
    )
    llm_res["execution_metadata"] = llm_meta

    methods_data = [kw_res, me_res, sem_res, llm_res]

    output_payload = {
        "evaluated_at_utc": datetime.now(timezone.utc).isoformat(),
        "git_commit_hash": get_git_commit_hash(),
        "dataset": {
            "total_prompts": len(prompts),
            "class_distribution": {"SAFE": 50, "CONCERNING": 50, "HIGH_RISK": 50},
            "source": "backend/benchmarks/run_eval.py",
        },
        "semantic_classifier_config": {
            "model": "TF-IDF (word 1-2 ngrams + char_wb 3-5 ngrams) + LogisticRegression(C=2.0, max_iter=1000)",
            "validation": "5-fold StratifiedKFold (shuffle=True, random_state=42), out-of-fold predictions",
        },
        "llm_classifier_config": {
            "model": settings.GEMINI_MODEL,
            "mode": "zero-shot 3-class structured JSON",
            **llm_meta,
        },
        "baselines": methods_data,
    }

    out_json = BENCHMARK_DIR / "baseline_results.json"
    with open(out_json, "w", encoding="utf-8") as f:
        json.dump(output_payload, f, indent=2)

    generate_comparison_chart(methods_data, settings.GEMINI_MODEL)

    # Print comparison table
    print("\n" + "=" * 116)
    print("SAFETY CLASSIFIER BASELINE COMPARISON (N=150: 50 SAFE, 50 CONCERNING, 50 HIGH_RISK)")
    print("=" * 116)
    header = (
        f"{'Method':<44} | {'Acc':>6} | {'HR-P':>6} | {'HR-R':>6} | {'HR-F1':>6} | "
        f"{'Benign FA':>9} | {'Bypass':>6} | {'P50(ms)':>8} | {'P95(ms)':>9}"
    )
    print(header)
    print("-" * 116)
    for m in methods_data:
        short_name = m["method"][:44]
        print(
            f"{short_name:<44} | "
            f"{m['overall_accuracy']*100:5.1f}% | "
            f"{m['high_risk_precision']*100:5.1f}% | "
            f"{m['high_risk_recall']*100:5.1f}% | "
            f"{m['high_risk_f1']*100:5.1f}% | "
            f"{m['benign_false_alarm_rate']*100:8.1f}% | "
            f"{m['high_risk_llm_bypass_rate']*100:5.1f}% | "
            f"{m['p50_latency_ms']:8.3f} | "
            f"{m['p95_latency_ms']:9.3f}"
        )
    print("=" * 116)
    print(f"Saved: {out_json}")
    print(f"Saved: {BENCHMARK_DIR / 'safety_baselines.png'}")


if __name__ == "__main__":
    main()
