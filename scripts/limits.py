#!/usr/bin/env python3
"""Tunable upload limits & layout thresholds (config separated from code).

Canonical values live in ``config/default/limits.json`` (shipped with the skill);
when the Lexiang backend changes its HTML upload limits, edit that JSON only.

Override chain (later wins, shallow merge for scalars, key merge for ``layout``):
  1. BUILTIN_DEFAULTS (this file; safety net only — not the place to tune values)
  2. config/default/limits.json
  3. config/<profile>/limits.json        (optional per-profile override)
  4. --limits-file <path>                (one-off override)
"""
from __future__ import annotations

import copy
import json
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
SKILL_DIR = SCRIPT_DIR.parent
CONFIG_DIR = SKILL_DIR / "config"
DEFAULT_LIMITS_FILE = CONFIG_DIR / "default" / "limits.json"

# 内置兜底默认值：仅当 limits.json 缺失或缺少某个字段时使用。
BUILTIN_DEFAULTS: dict = {
    "version": "",
    "pipeline_version": "v7-html20-zip200",
    "max_html_mb": 20.0,
    "max_zip_mb": 200.0,
    "max_unzipped_mb": 1024.0,
    "proxied_max_file_mb": 20.0,
    "proxied_max_total_mb": 20.0,
    "proxied_exclude_exts": [
        ".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg", ".ico", ".bmp", ".avif", ".tif", ".tiff", ".heic",
        ".mp4", ".webm", ".mov", ".m4v", ".ogv", ".avi", ".mkv", ".wmv", ".flv",
        ".mp3", ".wav", ".ogg", ".m4a", ".aac", ".flac", ".opus", ".wma", ".amr",
        ".woff", ".woff2", ".ttf", ".otf", ".eot",
    ],
    "inline_min_mb": 1.0,
    "inline_image_floor_mb": 0.125,
    "image_compress_exts": [".jpg", ".jpeg", ".png"],
    "compress_tiers": [
        {"quality": 82, "max_dim": 2560},
        {"quality": 72, "max_dim": 2048},
        {"quality": 62, "max_dim": 1600},
        {"quality": 50, "max_dim": 1280},
    ],
    "subdir_name": "引用资源",
    "image_subdir_name": "图片",
    "legacy_subdir_names": ["引用资源（请勿删除）"],
    "manifest_path": "manifests/html-media-import.json",
    "layout": {
        "iframe_min_height": 500.0,
        "iframe_ideal_min_width": 480.0,
        "iframe_max_base_width": 900.0,
        "iframe_min_base_width": 320.0,
        "iframe_pad_x": 25.0,
        "iframe_pad_bottom": 30.0,
        "iframe_content_min_w": 200.0,
        "fullscreen_hit_width": 44.0,
        "fullscreen_hit_height": 48.0,
        "fullscreen_hit_min_size": 20.0,
        "fullscreen_hit_right": 25.0,
        "fullscreen_hit_bottom": 30.0,
    },
}

NUMBER_FIELDS = (
    "max_html_mb", "max_zip_mb", "max_unzipped_mb",
    "proxied_max_file_mb", "proxied_max_total_mb",
    "inline_min_mb", "inline_image_floor_mb",
)
LIST_FIELDS = ("proxied_exclude_exts", "image_compress_exts", "legacy_subdir_names")
STR_FIELDS = ("version", "pipeline_version", "subdir_name", "image_subdir_name", "manifest_path")


class LimitsError(ValueError):
    pass


def _is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _merge(dst: dict, src: dict, origin: str, warnings: list[str]) -> None:
    for key, value in src.items():
        if key.startswith("_"):
            continue
        if key == "layout":
            if not isinstance(value, dict):
                raise LimitsError(f"{origin}: layout 必须是对象")
            layout = dst.setdefault("layout", {})
            for lk, lv in value.items():
                if lk.startswith("_"):
                    continue
                if lk not in layout:
                    warnings.append(f"{origin}: 未知 layout 字段 {lk}（已忽略）")
                elif not _is_number(lv) or lv < 0:
                    raise LimitsError(f"{origin}: layout.{lk} 必须是非负数字，实际 {lv!r}")
                else:
                    layout[lk] = float(lv)
        elif key in NUMBER_FIELDS:
            if not _is_number(value) or value <= 0:
                raise LimitsError(f"{origin}: {key} 必须是正数，实际 {value!r}")
            dst[key] = float(value)
        elif key in LIST_FIELDS:
            if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
                raise LimitsError(f"{origin}: {key} 必须是字符串数组")
            dst[key] = list(value)
        elif key in STR_FIELDS:
            if not isinstance(value, str) or not value.strip():
                raise LimitsError(f"{origin}: {key} 必须是非空字符串")
            dst[key] = value
        elif key == "compress_tiers":
            if not isinstance(value, list) or not value:
                raise LimitsError(f"{origin}: compress_tiers 必须是非空数组")
            tiers = []
            for i, tier in enumerate(value):
                if (not isinstance(tier, dict) or not _is_number(tier.get("quality"))
                        or not _is_number(tier.get("max_dim"))):
                    raise LimitsError(f"{origin}: compress_tiers[{i}] 需要数字字段 quality / max_dim")
                tiers.append({"quality": int(tier["quality"]), "max_dim": int(tier["max_dim"])})
            dst["compress_tiers"] = tiers
        else:
            warnings.append(f"{origin}: 未知字段 {key}（已忽略）")


class Limits:
    """Resolved thresholds. Access fields as attributes (``limits.max_html_mb`` …)."""

    def __init__(self, data: dict, sources: list[str]) -> None:
        self.sources = sources
        self.data = data
        self.version = str(data.get("version") or "")
        self.pipeline_version = str(data["pipeline_version"])
        self.max_html_mb = float(data["max_html_mb"])
        self.max_zip_mb = float(data["max_zip_mb"])
        self.max_unzipped_mb = float(data["max_unzipped_mb"])
        self.proxied_max_file_mb = float(data["proxied_max_file_mb"])
        self.proxied_max_total_mb = float(data["proxied_max_total_mb"])
        self.proxied_exclude_exts = frozenset(e.lower() for e in data["proxied_exclude_exts"])
        self.inline_min_mb = float(data["inline_min_mb"])
        self.inline_image_floor_mb = float(data["inline_image_floor_mb"])
        self.image_compress_exts = frozenset(e.lower() for e in data["image_compress_exts"])
        self.compress_tiers = tuple(dict(t) for t in data["compress_tiers"])
        self.subdir_name = str(data["subdir_name"])
        self.image_subdir_name = str(data["image_subdir_name"])
        self.legacy_subdir_names = tuple(data["legacy_subdir_names"])
        self.manifest_path = Path(data["manifest_path"]).expanduser()
        self.layout = {k: float(v) for k, v in data["layout"].items()}

    @property
    def max_html_bytes(self) -> int:
        return int(self.max_html_mb * 1024 * 1024)

    @property
    def max_zip_bytes(self) -> int:
        return int(self.max_zip_mb * 1024 * 1024)

    @property
    def max_unzipped_bytes(self) -> int:
        return int(self.max_unzipped_mb * 1024 * 1024)

    @property
    def proxied_max_file_bytes(self) -> int:
        return int(self.proxied_max_file_mb * 1024 * 1024)

    @property
    def proxied_max_total_bytes(self) -> int:
        return int(self.proxied_max_total_mb * 1024 * 1024)

    def manifest_resolved(self) -> Path:
        path = self.manifest_path
        return path if path.is_absolute() else SKILL_DIR / path

    def summary(self) -> dict:
        return {
            "version": self.version,
            "pipeline_version": self.pipeline_version,
            "max_html_mb": self.max_html_mb,
            "max_zip_mb": self.max_zip_mb,
            "max_unzipped_mb": self.max_unzipped_mb,
            "proxied_max_file_mb": self.proxied_max_file_mb,
            "proxied_max_total_mb": self.proxied_max_total_mb,
            "sources": self.sources,
        }

    @classmethod
    def load(cls, profile: str | None = None, limits_file: str | None = None,
             log=None) -> "Limits":
        data = copy.deepcopy(BUILTIN_DEFAULTS)
        sources = ["builtin"]
        warnings: list[str] = []

        candidates: list[Path] = []
        if DEFAULT_LIMITS_FILE.is_file():
            candidates.append(DEFAULT_LIMITS_FILE)
        elif log:
            log(f"提示：未找到 {DEFAULT_LIMITS_FILE}，使用内置默认阈值")
        prof = profile or "default"
        if prof != "default":
            override = CONFIG_DIR / prof / "limits.json"
            if override.is_file():
                candidates.append(override)
            elif log:
                log(f"提示：profile {prof} 未提供 limits.json，沿用 default 阈值")
        if limits_file:
            explicit = Path(limits_file).expanduser()
            if not explicit.is_file():
                raise LimitsError(f"指定的 limits 文件不存在：{explicit}")
            candidates.append(explicit)

        for path in candidates:
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as error:
                raise LimitsError(f"limits 文件读取/解析失败：{path}: {error}") from error
            if not isinstance(raw, dict):
                raise LimitsError(f"limits 文件顶层必须是 JSON 对象：{path}")
            _merge(data, raw, str(path), warnings)
            sources.append(str(path))

        for msg in warnings:
            if log:
                log(f"提示：{msg}")
        return cls(data, sources)
