"""UI-only bot visual identities stored separately from core runtime SQLite state."""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import asdict, dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile

from filelock import FileLock

AVATAR_SHAPES = ("circle", "squircle", "hex", "diamond", "orbit", "prism")
AVATAR_COLORS = ("cyan", "emerald", "amber", "violet", "rose", "sky")

_DEFAULT_PRESETS: dict[str, tuple[str, str]] = {
    "coder": ("hex", "cyan"),
    "reviewer": ("diamond", "amber"),
    "analyst": ("orbit", "emerald"),
}
_DEFAULT_PRIMARY = "analyst"


@dataclass(frozen=True, slots=True)
class UiProfile:
    shape: str
    color: str
    primary: bool = False

    def __post_init__(self) -> None:
        if self.shape not in AVATAR_SHAPES:
            raise ValueError(f"Unsupported avatar shape: {self.shape!r}")
        if self.color not in AVATAR_COLORS:
            raise ValueError(f"Unsupported avatar color: {self.color!r}")
        if type(self.primary) is not bool:
            raise TypeError("Primary flag must be a boolean")


def default_profile(bot_id: str, *, allow_default_primary: bool = True) -> UiProfile:
    if bot_id in _DEFAULT_PRESETS:
        shape, color = _DEFAULT_PRESETS[bot_id]
    else:
        digest = hashlib.sha256(bot_id.encode("utf-8")).digest()
        shape = AVATAR_SHAPES[digest[0] % len(AVATAR_SHAPES)]
        color = AVATAR_COLORS[digest[1] % len(AVATAR_COLORS)]
    return UiProfile(shape=shape, color=color, primary=allow_default_primary and bot_id == _DEFAULT_PRIMARY)


class UiProfileStore:
    """Persist visual avatar shapes, colors, and primary designation in ui_profiles.json."""

    def __init__(self, state_dir: Path) -> None:
        self._path = state_dir.resolve() / "ui_profiles.json"
        self._lock = FileLock(self._path.with_name(self._path.name + ".lock"), timeout=10)

    def _read_raw(self) -> dict[str, dict]:
        if not self._path.is_file():
            return {}
        data = json.loads(self._path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {}
        cleaned: dict[str, dict] = {}
        for bot_id, entry in data.items():
            if not isinstance(bot_id, str) or not isinstance(entry, dict):
                continue
            cleaned[bot_id] = entry
        return cleaned

    def _write_raw(self, data: dict[str, dict]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        encoded = json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        with NamedTemporaryFile("w", encoding="utf-8", dir=self._path.parent, prefix=".ui_profiles.", delete=False) as tmp:
            tmp_path = Path(tmp.name)
            tmp.write(encoded)
        if os.name == "posix":
            os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, self._path)

    def resolve_map(self, bot_ids: list[str]) -> dict[str, UiProfile]:
        with self._lock:
            raw = self._read_raw()
        has_explicit_primary = any(bool(entry.get("primary")) for entry in raw.values())
        resolved: dict[str, UiProfile] = {}
        for bot_id in bot_ids:
            entry = raw.get(bot_id)
            fallback = default_profile(bot_id, allow_default_primary=not has_explicit_primary)
            if entry is None:
                resolved[bot_id] = fallback
                continue
            shape = entry.get("shape", fallback.shape)
            color = entry.get("color", fallback.color)
            primary = bool(entry.get("primary", False))
            resolved[bot_id] = UiProfile(
                shape=shape if shape in AVATAR_SHAPES else fallback.shape,
                color=color if color in AVATAR_COLORS else fallback.color,
                primary=primary,
            )
        return resolved

    def get(self, bot_id: str) -> UiProfile:
        return self.resolve_map([bot_id])[bot_id]

    def update(
        self,
        bot_id: str,
        *,
        shape: str | None = None,
        color: str | None = None,
        primary: bool | None = None,
    ) -> UiProfile:
        with self._lock:
            raw = self._read_raw()
            has_explicit_primary = any(bool(entry.get("primary")) for entry in raw.values())
            current_entry = raw.get(bot_id)
            fallback = default_profile(bot_id, allow_default_primary=not has_explicit_primary)
            next_shape = shape if shape is not None else (
                current_entry.get("shape", fallback.shape) if current_entry else fallback.shape
            )
            next_color = color if color is not None else (
                current_entry.get("color", fallback.color) if current_entry else fallback.color
            )
            next_primary = primary if primary is not None else (
                bool(current_entry.get("primary", False)) if current_entry else fallback.primary
            )
            profile = UiProfile(shape=next_shape, color=next_color, primary=next_primary)
            if next_primary:
                for other_id in list(raw):
                    if other_id != bot_id and isinstance(raw[other_id], dict):
                        raw[other_id] = {**raw[other_id], "primary": False}
            raw[bot_id] = asdict(profile)
            self._write_raw(raw)
            return profile
