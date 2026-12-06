"""模型中心目录准确性回归测试（上下文窗口、防陈旧静态字段泄露、排序与系列归属）。

    python tests/_test_model_catalog_accuracy.py
"""
import os
import sys
import threading
import types

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from _suite_head import bootstrap, check, declare_suite, finish  # noqa: E402

P, A = bootstrap()  # noqa: F401
import qoder_wb_compat as WB  # noqa: E402

declare_suite(__file__, ["qoder_proxy.py", "qoder_wb_compat.py"])

print("\n[1] model_entry: context_length uses max(context_config), tiers sorted ascending")
meta_180k_1m = {
    "key": "smodel",
    "display_name": "Sonus",
    "enable": True,
    "price_factor": 8.0,
    "max_input_tokens": 180000,
    "context_config": {
        "1M": {"token_count": 1000000},
        "200K": {"token_count": 200000, "is_default": True},
        "400K": {"token_count": 400000},
    },
}
me_s = P.model_entry("smodel", meta_180k_1m, realm="intl")
check("Sonus context_length uses 1M from context_config",
      me_s.get("context_length") == 1000000, me_s.get("context_length"))
check("Sonus preserves raw max_input_tokens=180000",
      me_s.get("max_input_tokens") == 180000, me_s.get("max_input_tokens"))
check("Sonus context_window_labels sorted ascending",
      me_s.get("context_window_labels") == ["200K", "400K", "1M"]
      and me_s.get("context_windows") == [200000, 400000, 1000000]
      and me_s.get("context_window_default") == "200K",
      (me_s.get("context_window_labels"), me_s.get("context_windows"), me_s.get("context_window_default")))

meta_null_max_in = {
    "key": "kmodel",
    "display_name": "Kimi-K2.8-Preview",
    "enable": True,
    "price_factor": 0.8,
    "context_config": {
        "1M": {"token_count": 1000000},
        "200K": {"token_count": 200000, "is_default": True},
        "400K": {"token_count": 400000},
    },
}
me_k = P.model_entry("kmodel", meta_null_max_in, realm="intl")
check("Kimi-K2.8-Preview without max_input_tokens still reports 1M context_length",
      me_k.get("context_length") == 1000000 and "max_input_tokens" not in me_k,
      (me_k.get("context_length"), me_k.get("max_input_tokens")))

meta_eff = {
    "key": "efficient",
    "display_name": "Efficient",
    "enable": True,
    "price_factor": 0.0,
    "is_free": True,
    "max_input_tokens": 200000,
    "context_config": {"200K": {"token_count": 200000, "is_default": True}},
}
me_eff = P.model_entry("efficient", meta_eff, realm="intl")
check("Efficient reports 200K context_length",
      me_eff.get("context_length") == 200000
      and me_eff.get("context_window_labels") == ["200K"],
      (me_eff.get("context_length"), me_eff.get("context_window_labels")))
check("Efficient keeps localized name '经济'",
      me_eff.get("name_local") == "经济", me_eff.get("name_local"))

meta_q4 = {
    "key": "qmodel_latest",
    "display_name": "Qwen4-Max",
    "enable": True,
    "price_factor": 0.4,
    "max_input_tokens": 1000000,
}
me_q4 = P.model_entry("qmodel_latest", meta_q4, realm="intl")
check("Qwen4-Max omits redundant name_local identical to display_name",
      "name_local" not in me_q4, me_q4.get("name_local"))

print("\n[2] merge_catalog: live order preserved & stale static promo/free NOT leaked")
live_intl = [
    ("auto", {"key": "auto", "display_name": "Auto", "enable": True, "source": "system",
              "is_default": True, "price_factor": 0.3, "max_input_tokens": 200000,
              "context_config": {"1M": {"token_count": 1000000}, "200K": {"token_count": 200000, "is_default": True}, "400K": {"token_count": 400000}}}),
    ("ultimate", {"key": "ultimate", "display_name": "Ultimate", "enable": True, "source": "system",
                  "price_factor": 2.0, "max_input_tokens": 1000000,
                  "context_config": {"1M": {"token_count": 1000000}, "200K": {"token_count": 200000, "is_default": True}, "400K": {"token_count": 400000}}}),
    ("fast", {"key": "fast", "display_name": "Fast", "enable": True, "source": "system",
              "price_factor": 0.6, "max_input_tokens": 200000,
              "context_config": {"1M": {"token_count": 1000000}, "200K": {"token_count": 200000, "is_default": True}, "400K": {"token_count": 400000}}}),
    ("efficient", meta_eff),
    ("qmodel_latest", {"key": "qmodel_latest", "display_name": "Qwen4-Max", "enable": True, "source": "system",
                       "price_factor": 0.4, "max_input_tokens": 1000000,
                       "context_config": {"1M": {"token_count": 1000000}, "200K": {"token_count": 200000, "is_default": True}, "400K": {"token_count": 400000}}}),
    ("qmodel_38max", {"key": "qmodel_38max", "display_name": "Qwen3.8-Max", "enable": True, "source": "system",
                      "price_factor": 0.5, "max_input_tokens": 180000,
                      "context_config": {"1M": {"token_count": 1000000}, "200K": {"token_count": 200000, "is_default": True}, "400K": {"token_count": 400000}}}),
]
merged = P.merge_catalog(live_intl, realm="intl")
merged_keys = [k for k, _ in merged]
merged_map = dict(merged)
check("live order preserved (Fast stays 3rd right after Ultimate, not at bottom)",
      merged_keys == ["auto", "ultimate", "fast", "efficient", "qmodel_latest", "qmodel_38max"],
      merged_keys)
check("live qmodel_38max does NOT inherit stale is_free=True from static snapshot",
      not merged_map["qmodel_38max"].get("is_free"),
      merged_map["qmodel_38max"].get("is_free"))
check("live qmodel_latest (Qwen4-Max) does NOT inherit stale Qwen3.7-Max promotion",
      "promotion" not in merged_map["qmodel_latest"]
      and "original_price_factor" not in merged_map["qmodel_latest"],
      {k: merged_map["qmodel_latest"].get(k) for k in ("promotion", "original_price_factor")})

print("\n[3] _infer_series & _build_model_catalog")
check("Sonus and Cantus consistently classified as Qoder",
      WB._infer_series("Sonus") == "Qoder" and WB._infer_series("Cantus") == "Qoder",
      (WB._infer_series("Sonus"), WB._infer_series("Cantus")))
check("Actual Claude model still classified as Claude",
      WB._infer_series("claude-sonnet-4-6") == "Claude",
      WB._infer_series("claude-sonnet-4-6"))

# Build catalog against entries including a paid model carrying legacy is_free=True
# AND a model whose off_peak snapshot had active=True while off_peak_active_now=False.
px_stub = types.SimpleNamespace(
    CURRENT_REALM="intl",
    _lock=threading.Lock(),
    _models_cache={},
    _offline_models_cache={},
    qoder_catalog=P.qoder_catalog,
    supported_efforts=P.supported_efforts,
    is_model_banned=lambda m, realm=None: False,
    _load_models_cache=lambda r: [],
    model_entry=lambda mid, meta, realm=None: (
        {
            **P.model_entry(mid, meta, realm=realm),
            **({"off_peak_active_now": False} if mid == "qmodel_38max" else {}),
        }
    ),
    fetch_models=lambda realm=None, allow_network=True: [
        ("efficient", meta_eff),
        ("smodel", meta_180k_1m),
        ("cmodel", {**meta_180k_1m, "key": "cmodel", "display_name": "Cantus", "price_factor": 4.0}),
        ("kmodel", meta_null_max_in),
        ("qmodel_38max", {
            "key": "qmodel_38max",
            "display_name": "Qwen3.8-Max",
            "enable": True,
            "price_factor": 0.5,
            "is_free": True,  # legacy static-like flag on paid 0.5x model
            "max_input_tokens": 180000,
            "context_config": {"1M": {"token_count": 1000000}, "200K": {"token_count": 200000, "is_default": True}, "400K": {"token_count": 400000}},
            "promotion": {
                "active": True,  # stale night-time capture flag
                "badge": {"zh": "错峰 4 折"},
                "discount_factor": 0.4,
                "before_promotion_price_factor": 0.5,
                "window_start": "22:00",
                "window_end": "08:00",
            },
        }),
    ],
)
cat = WB._build_model_catalog(px_stub, ui_realm="global", force=False)
by_id = {m["id"]: m for m in cat["models"]}

check("paid Qwen3.8-Max (x0.5) never shows badge:限时免费 even with legacy is_free=True",
      by_id["Qwen3.8-Max"]["credits"] == "x0.5"
      and "badge:限时免费" not in by_id["Qwen3.8-Max"]["tags"],
      (by_id["Qwen3.8-Max"]["credits"], by_id["Qwen3.8-Max"]["tags"]))
check("off_peak_active_now=False overrides stale snapshot promotion.active=True",
      "badge:错峰 4 折" not in by_id["Qwen3.8-Max"]["tags"]
      and by_id["Qwen3.8-Max"]["credits"] == "x0.5",
      (by_id["Qwen3.8-Max"]["credits"], by_id["Qwen3.8-Max"]["tags"]))
check("truly free Efficient (0.0x) DOES show free + badge:限时免费 + name_local=经济",
      by_id["Efficient"]["credits"] == "free"
      and "badge:限时免费" in by_id["Efficient"]["tags"]
      and by_id["Efficient"]["name_local"] == "经济",
      (by_id["Efficient"]["credits"], by_id["Efficient"]["tags"], by_id["Efficient"]["name_local"]))
check("Kimi-K2.8-Preview catalog row reports 1M context_length & sorted labels",
      by_id["Kimi-K2.8-Preview"]["context_length"] == 1000000
      and by_id["Kimi-K2.8-Preview"]["context_window_labels"] == ["200K", "400K", "1M"]
      and by_id["Kimi-K2.8-Preview"]["context_window_default"] == "200K",
      by_id["Kimi-K2.8-Preview"])
check("summary max_context is 1,000,000 and all 5 models count as large_context",
      cat["summary"]["max_context"] == 1000000 and cat["summary"]["large_context"] == 5,
      cat["summary"])

finish()
