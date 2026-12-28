"""Hot-reloading local family hotword list for MLX and FunASR backends."""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

_CJK_NUM_RE = re.compile(r"^[\u4E00-\u9FA50-9]+$")
_DEFAULT_MAX_TERMS = 80
_RECOMMENDED_MAX_TERMS = 60
MAX_HOTWORDS_BYTES = 65536


def load_seg_dict_keys(seg_dict_path: Path | None) -> set[str] | None:
    """Load known token keys from SeACo-Paraformer's seg_dict for OOV filtering."""
    if seg_dict_path is None or not seg_dict_path.is_file():
        return None
    keys: set[str] = set()
    with seg_dict_path.open("r", encoding="utf-8") as fh:
        for line in fh:
            parts = line.strip().split()
            if parts:
                keys.add(parts[0])
    return keys


def discover_seaco_seg_dict() -> Path | None:
    """Locate cached ModelScope SeACo-Paraformer seg_dict if present."""
    candidates = [
        Path.home()
        / ".cache/modelscope/models/iic--speech_seaco_paraformer_large_asr_nat-zh-cn-16k-common-vocab8404-pytorch/snapshots/master/seg_dict",
        Path.home()
        / ".cache/modelscope/hub/models/iic/speech_seaco_paraformer_large_asr_nat-zh-cn-16k-common-vocab8404-pytorch/seg_dict",
    ]
    for p in candidates:
        if p.is_file():
            return p
    return None


def _is_token_in_vocab(word: str, seg_keys: set[str]) -> bool:
    low = word.lower()
    if low in seg_keys:
        return True
    if _CJK_NUM_RE.match(low):
        return all(ch in seg_keys for ch in low)
    return False


def parse_hotword_lines(
    raw_text: str,
    *,
    seg_keys: set[str] | None = None,
    max_terms: int = _DEFAULT_MAX_TERMS,
) -> tuple[list[str], list[str]]:
    """Parse human-editable hotword text into (valid_terms, skipped_warnings).

    Supports `#` full-line and inline comments, deduplication, length guards,
    and optional SeACo seg_dict OOV validation so `<unk>` never poisons attention.
    """
    valid: list[str] = []
    skipped: list[str] = []
    seen: set[str] = set()

    for line in raw_text.splitlines():
        # Strip inline or full-line '#' comments
        cleaned = line.split("#", 1)[0].strip()
        if not cleaned:
            continue
        # Normalize internal whitespace
        cleaned = " ".join(cleaned.split())
        key = cleaned.lower()
        if key in seen:
            continue

        # Single CJK character hotwords cause aggressive homophone bias; guard against them.
        if len(cleaned) < 2:
            skipped.append(f"'{cleaned}' (too short; use >=2 chars)")
            continue

        if seg_keys is not None:
            tokens = cleaned.split()
            oov = [tok for tok in tokens if not _is_token_in_vocab(tok, seg_keys)]
            if oov:
                skipped.append(f"'{cleaned}' (OOV in seg_dict: {', '.join(oov)})")
                continue

        seen.add(key)
        valid.append(cleaned)
        if len(valid) >= max_terms:
            skipped.append(f"(reached max_terms={max_terms}; remaining lines ignored)")
            break

    return valid, skipped


class HotwordStore:
    """Watches a local UTF-8 hotwords file and hot-reloads it when modified on disk."""

    def __init__(
        self,
        path: str | Path,
        *,
        seg_dict_path: Path | None = None,
        max_terms: int = _DEFAULT_MAX_TERMS,
        write_runtime_file: bool = True,
    ) -> None:
        self.path = Path(path)
        self.max_terms = max_terms
        self._seg_keys = load_seg_dict_keys(seg_dict_path)
        self._write_runtime_file = write_runtime_file
        self._runtime_path = self.path.parent / f".{self.path.stem}.runtime.txt"
        self._last_sig: tuple[int, int] | None = None
        self._terms: list[str] = []
        self._version: int = 0
        self._missing_logged: bool = False

    @property
    def terms(self) -> list[str]:
        return list(self._terms)

    @property
    def version(self) -> int:
        return self._version

    def _refresh_if_needed(self) -> None:
        try:
            st = self.path.stat()
        except FileNotFoundError:
            if self._terms or not self._missing_logged:
                self._terms = []
                self._last_sig = None
                self._missing_logged = True
                self._remove_runtime_file()
                print(
                    f"[HOTWORDS] File not found ({self.path}); running without hotwords.",
                    flush=True,
                )
            return

        sig = (st.st_mtime_ns, st.st_size)
        if sig == self._last_sig:
            return

        self._missing_logged = False
        try:
            raw = self.path.read_text(encoding="utf-8")
        except OSError as exc:
            print(f"[HOTWORDS] Failed reading {self.path}: {exc}", file=sys.stderr, flush=True)
            return

        terms, skipped = parse_hotword_lines(raw, seg_keys=self._seg_keys, max_terms=self.max_terms)
        self._last_sig = sig
        self._terms = terms
        self._version += 1

        if self._write_runtime_file:
            if terms:
                tmp = self._runtime_path.with_suffix(".tmp")
                tmp.write_text("\n".join(terms) + "\n", encoding="utf-8")
                os.replace(tmp, self._runtime_path)
            else:
                self._remove_runtime_file()

        print(f"[HOTWORDS] Loaded {len(terms)} term(s) (v{self._version}), skipped {len(skipped)}", flush=True)
        if len(terms) > _RECOMMENDED_MAX_TERMS:
            print(
                f"[HOTWORDS] Warning: {len(terms)} terms exceeds recommended {_RECOMMENDED_MAX_TERMS}; "
                "too many hotwords may hurt general accuracy.",
                file=sys.stderr,
                flush=True,
            )

    def _remove_runtime_file(self) -> None:
        try:
            self._runtime_path.unlink(missing_ok=True)
        except OSError:
            pass

    def get_terms(self) -> list[str]:
        """Return current parsed hotwords list (auto-reloading if file changed)."""
        self._refresh_if_needed()
        return list(self._terms)

    def get_funasr_arg(self) -> str | None:
        """Return a FunASR-compatible hotword file path (or None if empty)."""
        self._refresh_if_needed()
        if not self._terms or not self._write_runtime_file:
            return None
        return str(self._runtime_path)

    def close(self) -> None:
        self._remove_runtime_file()


def inspect_hotwords_file(
    path: str | Path,
    *,
    seg_keys: set[str] | None = None,
    max_terms: int = _DEFAULT_MAX_TERMS,
) -> dict[str, object]:
    """Read and parse a local hotwords file for display and validation in the admin UI."""
    target = Path(path)
    if target.is_symlink():
        raise ValueError("拒绝读取符号链接热词文件")
    exists = target.is_file()
    raw = target.read_text(encoding="utf-8") if exists else ""
    terms, skipped = parse_hotword_lines(raw, seg_keys=seg_keys, max_terms=max_terms)
    return {
        "path": str(target),
        "exists": exists,
        "text": raw,
        "terms": terms,
        "skipped": skipped,
        "count": len(terms),
        "maxTerms": max_terms,
        "recommendedMax": _RECOMMENDED_MAX_TERMS,
        "overRecommended": len(terms) > _RECOMMENDED_MAX_TERMS,
    }


def save_hotwords_file(
    path: str | Path,
    text: str,
    *,
    seg_keys: set[str] | None = None,
    max_terms: int = _DEFAULT_MAX_TERMS,
) -> dict[str, object]:
    """Atomically write edited hotwords text to disk (mode 0600) so HotwordStore auto-reloads it."""
    if not isinstance(text, str):
        raise ValueError("热词内容必须为文本")
    if "\x00" in text:
        raise ValueError("热词内容包含非法空字符")
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    if normalized and not normalized.endswith("\n"):
        normalized += "\n"
    encoded = normalized.encode("utf-8")
    if len(encoded) > MAX_HOTWORDS_BYTES:
        raise ValueError(f"热词内容过长（最多 {MAX_HOTWORDS_BYTES // 1024} KB）")

    target = Path(path)
    if target.is_symlink() or target.parent.is_symlink():
        raise ValueError("拒绝写入符号链接路径")
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, encoded)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, target)
    return inspect_hotwords_file(target, seg_keys=seg_keys, max_terms=max_terms)


def suggest_member_hotwords(
    existing_terms: list[str],
    members: list[dict[str, object]],
    *,
    seg_keys: set[str] | None = None,
) -> list[str]:
    """Return valid (>=2 chars) member names & aliases not already in `existing_terms`."""
    existing_keys = {" ".join(t.split()).lower() for t in existing_terms}
    candidates: list[str] = []
    seen: set[str] = set()
    for m in members:
        raw_vals = [m.get("name"), *(m.get("aliases") or [])]
        for raw in raw_vals:
            val = " ".join(str(raw or "").split()).strip()
            if len(val) < 2:
                continue
            key = val.lower()
            if key in existing_keys or key in seen:
                continue
            valid, _ = parse_hotword_lines(val, seg_keys=seg_keys, max_terms=1)
            if valid:
                seen.add(key)
                candidates.append(valid[0])
    return candidates


def merge_member_hotwords(
    path: str | Path,
    members: list[dict[str, object]],
    *,
    seg_keys: set[str] | None = None,
    max_terms: int = _DEFAULT_MAX_TERMS,
) -> dict[str, object]:
    """Append missing member names & aliases to the local hotwords file while preserving comments."""
    info = inspect_hotwords_file(path, seg_keys=seg_keys, max_terms=max_terms)
    existing_terms = list(info["terms"])  # type: ignore[arg-type]
    remaining_slots = max(0, max_terms - len(existing_terms))
    suggestions = suggest_member_hotwords(existing_terms, members, seg_keys=seg_keys)
    to_add = suggestions[:remaining_slots]
    if not to_add:
        return {**info, "added": []}

    raw = str(info["text"])
    header = "# 家庭成员称呼（自动同步）"
    block = "\n".join(to_add) + "\n"
    if not raw.strip():
        updated = f"{header}\n{block}"
    elif header in raw:
        sep = "" if raw.endswith("\n") else "\n"
        updated = f"{raw}{sep}{block}"
    else:
        sep = "\n" if raw.endswith("\n") else "\n\n"
        updated = f"{raw}{sep}{header}\n{block}"

    saved = save_hotwords_file(path, updated, seg_keys=seg_keys, max_terms=max_terms)
    return {**saved, "added": to_add}
