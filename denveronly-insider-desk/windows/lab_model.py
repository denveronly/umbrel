"""Только числа. Нет eval, pickle, произвольных файлов и загрузки библиотек на сервер."""

import math

FEATURES = [
    "source_price",
    "ask",
    "spread",
    "log_usd",
    "relative",
    "voters",
    "delay",
    "repeat",
    "phase",
    "fee",
    "depth",
    "category",
]


def validate(model):
    if model["features"] != FEATURES or not 1 <= len(model["trees"]) <= 300:
        raise ValueError("schema")

    def number(x):
        if type(x) not in (int, float) or not math.isfinite(x) or abs(x) > 1e10:
            raise ValueError("number")

    for v in [model["bias"], model["scale"]]:
        number(v)
    for splits, leaves in model["trees"]:
        if len(splits) > 7 or len(leaves) != 2 ** len(splits):
            raise ValueError("depth")
        for i, v in splits:
            if type(i) != int or not 0 <= i < len(FEATURES):
                raise ValueError("index")
            number(v)
        for v in leaves:
            number(v)
    for key in ("train", "test", "brier", "baseline", "market", "cutoff", "end"):
        number(model[key])
    if any(not 0 <= model[k] <= 1 for k in ("market", "baseline", "brier")):
        raise ValueError("scores")
    if model["train"] < 100 or model["test"] < 30:
        raise ValueError("sample")
    return model


def probability(model, x):
    if not model:
        return None
    import struct

    vals = struct.unpack("12f", struct.pack("12f", *x))
    score = sum(
        leaves[sum(1 << j for j, (i, v) in enumerate(s) if vals[i] > v)]
        for s, leaves in model["trees"]
    )
    return 1 / (
        1 + math.exp(-max(-40, min(40, model["bias"] + model["scale"] * score)))
    )
