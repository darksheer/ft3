"""Deterministic release asset builder and tag filter for FT3 V1."""

from __future__ import annotations

import hashlib
import os
import re
import secrets
import stat
from collections.abc import Sequence
from datetime import date, datetime, timezone
from pathlib import Path, PureWindowsPath
from typing import Any

from .author import build_diff_payload, write_stdout_text
from .catalog import (
    Catalog,
    CatalogError,
    _check_git_repo_isolated,
    _ls_tree_blob,
    _parse_json_strict,
    _require_catalog_dir,
    _resolve_commit_sha,
    _run_git,
    canonical_json_bytes,
    load_base_snapshot,
    load_catalog,
    parse_yaml_bytes,
    read_regular_file,
)
from .export import _write_fd, render_catalog, stale_outputs


SEMVER_RE: re.Pattern[str] = re.compile(
    r"v(?:0|[1-9][0-9]{0,17})\.(?:0|[1-9][0-9]{0,17})\.(?:0|[1-9][0-9]{0,17})\Z"
)
ISO_DATE_RE: re.Pattern[str] = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}\Z")

ASSET_MAP: tuple[tuple[str, str], ...] = (
    ("FT3_Tactics.csv", "Fraud Tools Tactics and Techniques - FT3 - Tactics.csv"),
    ("FT3_Tactics.json", "FT3_Tactics.json"),
    ("FT3_Techniques.csv", "Fraud Tools Tactics and Techniques - FT3 - Techniques.csv"),
    ("FT3_Techniques.json", "FT3_Techniques.json"),
    ("retired-uuids.json", "catalog/retired-uuids.json"),
)
INTEROP_FILES: tuple[str, ...] = ("FT3_STIX.json",)
EXPECTED_RELEASE_FILES: frozenset[str] = frozenset(
    {*(name for name, _ in ASSET_MAP), *INTEROP_FILES, "diff.json", "manifest.json", "SHA256SUMS"}
)

SemVerKey = tuple[tuple[int, str], tuple[int, str], tuple[int, str]]


def parse_semver(tag: Any) -> SemVerKey:
    """Validate canonical vMAJOR.MINOR.PATCH (<=18 digits each) and return portable sort key."""
    if not isinstance(tag, str) or not SEMVER_RE.fullmatch(tag):
        raise CatalogError(f"invalid canonical SemVer tag: {tag!r}")
    parts = tag[1:].split(".")
    return ((len(parts[0]), parts[0]), (len(parts[1]), parts[1]), (len(parts[2]), parts[2]))


def format_prev_tag_output(previous_tag: str | None) -> str:
    """Emit empty string when previous_tag is None so 'None' never reaches CLI flags."""
    return "" if previous_tag is None else previous_tag


def filter_published_stable_tags(pages: Any) -> list[str]:
    """Validate paginated GitHub Releases JSON and return sorted unique published stable tags."""
    if not isinstance(pages, list):
        raise CatalogError("releases payload must be a JSON array of pages")
    tags: set[str] = set()
    for page_idx, page in enumerate(pages):
        if not isinstance(page, list):
            raise CatalogError(f"releases page {page_idx} must be a JSON array")
        for item_idx, entry in enumerate(page):
            if not isinstance(entry, dict):
                raise CatalogError(f"releases[{page_idx}][{item_idx}] must be a JSON object")
            draft = entry.get("draft")
            prerelease = entry.get("prerelease")
            if type(draft) is not bool or type(prerelease) is not bool:
                raise CatalogError(
                    f"releases[{page_idx}][{item_idx}] must have boolean draft and prerelease fields"
                )
            if draft or prerelease:
                continue
            tag_name = entry.get("tag_name")
            parse_semver(tag_name)
            tags.add(tag_name)
    return sorted(tags, key=parse_semver)


def _is_junction(st: os.stat_result) -> bool:
    mount_point_tag = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", None)
    return (
        mount_point_tag is not None
        and getattr(st, "st_reparse_tag", 0) == mount_point_tag
    )


def _write_new_file_exclusive(path: Path, data: bytes, *, dir_fd: int | None = None) -> None:
    """Create a brand-new regular file exclusively, fsync, and close once."""
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_BINARY", 0)
    )
    if dir_fd is not None:
        fd = os.open(path.name, flags, 0o666, dir_fd=dir_fd)
    else:
        fd = os.open(path, flags, 0o666)
    write_exc: BaseException | None = None
    try:
        _write_fd(fd, data)
        os.fsync(fd)
    except BaseException as exc:
        write_exc = exc
        raise
    finally:
        try:
            os.close(fd)
        except BaseException as close_err:
            if write_exc is not None:
                write_exc.add_note(f"close failed for {path}: {close_err}")
            else:
                raise


def _atomic_write_file(path: Path, data: bytes) -> None:
    """Atomically write bytes to path, rejecting an existing symlink or non-regular file."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        pass
    except OSError as exc:
        raise CatalogError(f"{path}: cannot inspect output path: {exc}") from exc
    else:
        if stat.S_ISLNK(st.st_mode) or _is_junction(st) or not stat.S_ISREG(st.st_mode):
            raise CatalogError(f"{path}: output path must be a regular file")
    parent = path.parent
    if not parent.is_dir():
        raise CatalogError(f"{parent}: output parent directory does not exist")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    tmp_path: Path | None = None
    fd: int | None = None
    for _ in range(64):
        probe = parent / f".ft3-rel-{secrets.token_hex(6)}"
        try:
            fd = os.open(probe, flags, 0o666)
        except FileExistsError:
            continue
        tmp_path = probe
        break
    else:
        raise CatalogError(f"{parent}: unable to allocate temporary file")
    assert fd is not None and tmp_path is not None
    replaced = False
    write_exc: BaseException | None = None
    try:
        try:
            _write_fd(fd, data)
            os.fsync(fd)
        except BaseException as exc:
            write_exc = exc
            raise
        finally:
            try:
                os.close(fd)
            except BaseException as close_err:
                if write_exc is not None:
                    write_exc.add_note(f"close failed for {tmp_path}: {close_err}")
                else:
                    raise
        os.replace(tmp_path, path)
        replaced = True
    finally:
        if not replaced:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def run_release_filter(input_path: Path, output_path: Path) -> int:
    """Filter paginated GitHub Releases JSON into canonical sorted published stable tag array."""
    try:
        raw = read_regular_file(input_path)[0]
    except OSError as exc:
        raise CatalogError(f"{input_path}: cannot read releases file: {exc}") from exc
    data = _parse_json_strict(raw, str(input_path), "releases JSON", reject_bom=True)
    tags = filter_published_stable_tags(data)
    _atomic_write_file(output_path, canonical_json_bytes(tags))
    return 0


def _raw_trailing_dot_or_dotdot(raw: str) -> bool:
    stripped = raw.rstrip("/") if os.name != "nt" else raw.rstrip("/\\")
    if not stripped:
        return True
    seps = ("/",) if os.name != "nt" else ("/", "\\")
    idx = max((stripped.rfind(sep) for sep in seps), default=-1)
    tail = stripped[idx + 1 :]
    return tail in ("", ".", "..")


def _check_stat_dir(path: Path, label: str) -> None:
    try:
        st = path.stat()
    except OSError as exc:
        raise CatalogError(f"{label}: cannot inspect directory: {exc}") from exc
    if not stat.S_ISDIR(st.st_mode):
        raise CatalogError(f"{label}: path component is not a directory")


def _validate_symlink_target_prefixes(step: Path, *, max_depth: int = 20) -> None:
    """On Windows, reject symlinks whose target traverses missing or non-directory components before '..'."""
    try:
        st = os.lstat(step)
    except OSError as exc:
        raise CatalogError(f"--out-dir component {step} is invalid: {exc}") from exc
    if not stat.S_ISLNK(st.st_mode):
        return
    if max_depth <= 0:
        raise CatalogError(f"--out-dir symlink indirection exceeded max depth: {step}")
    try:
        raw_target = os.readlink(step)
    except OSError as exc:
        raise CatalogError(f"--out-dir symlink {step} cannot be read: {exc}") from exc
    if raw_target[:8].upper() == "\\\\?\\UNC\\":
        raw_target = "\\\\" + raw_target[8:]
    elif (
        raw_target.startswith("\\\\?\\")
        and len(raw_target) >= 6
        and raw_target[4].isalpha()
        and raw_target[5] == ":"
    ):
        raw_target = raw_target[4:]
    target_path = Path(raw_target)
    if target_path.is_absolute():
        walk_cur = Path(target_path.anchor)
        walk_parts = target_path.parts[1:]
    else:
        walk_cur = step.parent
        walk_parts = target_path.parts
    for tseg in walk_parts:
        if tseg in ("", "."):
            continue
        if tseg == "..":
            walk_cur = walk_cur.parent
            _check_stat_dir(walk_cur, f"--out-dir symlink target parent {walk_cur}")
            continue
        walk_cur = walk_cur / tseg
        _validate_symlink_target_prefixes(walk_cur, max_depth=max_depth - 1)
        _check_stat_dir(walk_cur, f"--out-dir symlink target component {walk_cur}")


def _resolve_safe_out_dir(root: Path, out_dir: str | Path) -> Path:
    """Validate --out-dir strictly outside root without creating any directories."""
    raw = str(out_dir)
    if not raw or "\x00" in raw:
        raise CatalogError(f"invalid --out-dir: {raw!r}")
    if _raw_trailing_dot_or_dotdot(raw):
        raise CatalogError(f"invalid --out-dir (root-only or trailing '.'/'..'): {raw!r}")
    raw_path = Path(raw)
    if not raw_path.name or raw_path.name in (".", ".."):
        raise CatalogError(f"invalid --out-dir final component: {raw!r}")

    if os.name == "nt":
        if raw_path.anchor and not raw_path.is_absolute():
            raise CatalogError(f"anchored non-absolute Windows --out-dir is not allowed: {raw!r}")
        check_parts = raw_path.parts[1:] if raw_path.anchor else raw_path.parts
        for part in check_parts:
            part_win = PureWindowsPath(part)
            if part_win.drive or part_win.root or part_win.anchor or ":" in part:
                raise CatalogError(f"embedded Windows drive/root/anchor in --out-dir is not allowed: {raw!r}")

    raw_parent = raw_path.parent
    missing_tail: list[str] = []
    try:
        if raw_parent.anchor:
            cur = Path(raw_parent.anchor).resolve(strict=True)
            parts = raw_parent.parts[1:]
        else:
            cur = Path.cwd().resolve(strict=True)
            parts = raw_parent.parts
        _check_stat_dir(cur, f"--out-dir base {cur}")

        for seg in parts:
            if seg in ("", "."):
                continue
            if seg == "..":
                if missing_tail:
                    missing_tail.pop()
                else:
                    cur = cur.parent.resolve(strict=True)
                    _check_stat_dir(cur, f"--out-dir parent {cur}")
                continue
            if missing_tail:
                missing_tail.append(seg)
                continue
            step = cur / seg
            try:
                nxt = step.resolve(strict=True)
            except FileNotFoundError:
                try:
                    os.lstat(step)
                except FileNotFoundError:
                    missing_tail.append(seg)
                    continue
                except OSError as exc:
                    raise CatalogError(f"--out-dir component {step} is invalid: {exc}") from exc
                raise CatalogError(f"--out-dir component {step} is a dangling or broken symlink")
            else:
                if os.name == "nt":
                    _validate_symlink_target_prefixes(step)
                _check_stat_dir(step, f"--out-dir component {step}")
                _check_stat_dir(nxt, f"--out-dir resolved component {nxt}")
                cur = nxt
    except CatalogError:
        raise
    except (RuntimeError, OSError) as exc:
        raise CatalogError(f"invalid --out-dir {raw!r}: {exc}") from exc

    resolved_parent = cur.joinpath(*missing_tail) if missing_tail else cur
    candidate = resolved_parent / raw_path.name

    try:
        cand_st = os.lstat(candidate)
    except FileNotFoundError:
        pass
    except OSError as exc:
        raise CatalogError(f"invalid --out-dir {candidate}: {exc}") from exc
    else:
        if stat.S_ISLNK(cand_st.st_mode) or _is_junction(cand_st):
            raise CatalogError(f"--out-dir must not be a symlink or junction: {candidate}")
        if not stat.S_ISDIR(cand_st.st_mode):
            raise CatalogError(f"--out-dir exists and is not a directory: {candidate}")
        try:
            if any(candidate.iterdir()):
                raise CatalogError(f"--out-dir must be empty: {candidate}")
        except OSError as exc:
            raise CatalogError(f"cannot inspect --out-dir {candidate}: {exc}") from exc

    try:
        resolved_out = candidate.resolve()
        resolved_root = root.resolve(strict=True)
    except (RuntimeError, OSError) as exc:
        raise CatalogError(f"cannot resolve --out-dir {candidate}: {exc}") from exc

    if resolved_out.is_relative_to(resolved_root):
        raise CatalogError(f"--out-dir must be strictly outside repository root: {candidate}")

    for ancestor in (resolved_out, *resolved_out.parents):
        try:
            if os.path.samefile(ancestor, resolved_root):
                raise CatalogError(f"--out-dir must be strictly outside repository root: {candidate}")
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise CatalogError(f"cannot verify --out-dir isolation for {candidate}: {exc}") from exc

    return candidate


def _write_release_outputs_safely(candidate: Path, all_outputs: dict[str, bytes]) -> None:
    """Create missing dirs from anchor downward without following symlinks, verify empty, and write outputs."""
    parts = candidate.parts
    if not candidate.anchor or len(parts) < 2:
        raise CatalogError(f"invalid --out-dir destination: {candidate}")

    use_dir_fd = (
        hasattr(os, "O_DIRECTORY")
        and hasattr(os, "O_NOFOLLOW")
        and os.open in os.supports_dir_fd
        and os.mkdir in os.supports_dir_fd
    )
    if use_dir_fd:
        dir_flags = os.O_RDONLY | os.O_DIRECTORY
        nofollow_flags = dir_flags | os.O_NOFOLLOW
        dir_fd: int | None = None
        try:
            dir_fd = os.open(candidate.anchor, dir_flags)
            for part in parts[1:]:
                try:
                    nxt_fd = os.open(part, nofollow_flags, dir_fd=dir_fd)
                except FileNotFoundError:
                    os.mkdir(part, dir_fd=dir_fd)
                    nxt_fd = os.open(part, nofollow_flags, dir_fd=dir_fd)
                old_fd, dir_fd = dir_fd, nxt_fd
                os.close(old_fd)
            if os.listdir(dir_fd):
                raise CatalogError(f"--out-dir must be empty: {candidate}")
            for name in sorted(all_outputs):
                _write_new_file_exclusive(candidate / name, all_outputs[name], dir_fd=dir_fd)
        except CatalogError:
            raise
        except OSError as exc:
            raise CatalogError(f"cannot safely create or write --out-dir {candidate}: {exc}") from exc
        finally:
            if dir_fd is not None:
                try:
                    os.close(dir_fd)
                except OSError:
                    pass
        return

    # Windows fallback: walk downward from anchor checking lstat on every component.
    cur = Path(candidate.anchor)
    try:
        st_root = os.lstat(cur)
        if not stat.S_ISDIR(st_root.st_mode):
            raise CatalogError(f"--out-dir anchor is not a directory: {cur}")
        for part in parts[1:]:
            cur = cur / part
            try:
                st = os.lstat(cur)
            except FileNotFoundError:
                cur.mkdir()
                st = os.lstat(cur)
            if stat.S_ISLNK(st.st_mode) or _is_junction(st) or not stat.S_ISDIR(st.st_mode):
                raise CatalogError(f"--out-dir component is not a regular directory: {cur}")
        if any(candidate.iterdir()):
            raise CatalogError(f"--out-dir must be empty: {candidate}")
        for name in sorted(all_outputs):
            _write_new_file_exclusive(candidate / name, all_outputs[name])
    except CatalogError:
        raise
    except OSError as exc:
        raise CatalogError(f"cannot safely create or write --out-dir {candidate}: {exc}") from exc


def _parse_ls_tree_recursive(root: Path, sha: str, prefix: str) -> dict[str, bytes]:
    raw = _run_git(root, ("ls-tree", "-r", "-z", sha, "--", prefix), binary=True)
    assert isinstance(raw, bytes)
    result: dict[str, bytes] = {}
    for entry in raw.split(b"\x00"):
        if not entry:
            continue
        try:
            meta, raw_path = entry.split(b"\t", 1)
            rel = raw_path.decode("utf-8")
            mode, obj_type, _oid = meta.decode("ascii").split(" ", 2)
        except (ValueError, UnicodeDecodeError) as exc:
            raise CatalogError(f"{sha}:{prefix}: malformed ls-tree output: {exc}") from exc
        if PureWindowsPath(rel).name == ".DS_Store" or Path(rel).name == ".DS_Store":
            raise CatalogError(f"{sha}:{rel}: .DS_Store is not allowed in release catalog tree")
        if obj_type != "blob" or mode not in ("100644", "100755"):
            raise CatalogError(f"{sha}:{rel}: must be a regular git blob (got {mode} {obj_type})")
        blob = _run_git(root, ("show", f"{sha}:{rel}"), binary=True)
        assert isinstance(blob, bytes)
        result[rel] = blob
    return result


def _walk_catalog_tree(root: Path) -> dict[str, bytes]:
    cat_root = root / "catalog"
    _require_catalog_dir(cat_root)
    result: dict[str, bytes] = {}
    stack: list[Path] = [cat_root]
    while stack:
        directory = stack.pop()
        try:
            entries = sorted(directory.iterdir(), key=lambda p: p.name)
        except OSError as exc:
            raise CatalogError(f"{directory}: cannot list catalog directory: {exc}") from exc
        for entry in entries:
            if entry.name == ".DS_Store":
                raise CatalogError(f"{entry}: .DS_Store is not allowed under catalog/ for releases")
            try:
                st = entry.lstat()
            except OSError as exc:
                raise CatalogError(f"{entry}: cannot inspect catalog entry: {exc}") from exc
            if stat.S_ISLNK(st.st_mode) or _is_junction(st):
                raise CatalogError(f"{entry}: symlink or junction is not allowed under catalog/")
            if stat.S_ISDIR(st.st_mode):
                stack.append(entry)
                continue
            if not stat.S_ISREG(st.st_mode):
                raise CatalogError(f"{entry}: non-regular entry is not allowed under catalog/")
            rel = entry.relative_to(root).as_posix()
            try:
                result[rel] = read_regular_file(entry)[0]
            except OSError as exc:
                raise CatalogError(f"{entry}: cannot read file: {exc}") from exc
    return result


def _commit_timestamp_utc(root: Path, ref: str) -> tuple[str, date]:
    raw_ts = _run_git(root, ("show", "--no-show-signature", "-s", "--format=%ct", f"{ref}^{{commit}}"))
    assert isinstance(raw_ts, str)
    text = raw_ts.strip()
    if not text.isdigit():
        raise CatalogError(f"{ref}: invalid commit timestamp: {raw_ts!r}")
    dt = datetime.fromtimestamp(int(text), tz=timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ"), dt.date()


def _verify_clean_provenance(root: Path, catalog: Catalog) -> tuple[str, str, dict[str, bytes], bytes]:
    _check_git_repo_isolated(root)
    status_out = _run_git(
        root,
        ("status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignore-submodules=none"),
        binary=True,
    )
    assert isinstance(status_out, bytes)
    if status_out:
        raise CatalogError("repository working tree must be completely clean for release-assets")

    ls_flags = _run_git(root, ("ls-files", "-v", "-z"), binary=True)
    assert isinstance(ls_flags, bytes)
    for rec in ls_flags.split(b"\x00"):
        if not rec:
            continue
        flag = chr(rec[0])
        if flag.islower() or flag == "S":
            path_text = rec[2:].decode("utf-8", errors="replace")
            raise CatalogError(f"{path_text}: assume-unchanged or skip-worktree flag is not allowed ({flag!r})")

    stale = stale_outputs(root, render_catalog(catalog))
    if stale:
        raise CatalogError(f"generated catalog files are stale: {', '.join(stale)}")

    head_sha = _resolve_commit_sha(root, "HEAD")
    head_catalog = _parse_ls_tree_recursive(root, head_sha, "catalog")
    wt_catalog = _walk_catalog_tree(root)
    if set(wt_catalog) != set(head_catalog):
        extra = sorted(set(wt_catalog) - set(head_catalog))
        missing = sorted(set(head_catalog) - set(wt_catalog))
        parts: list[str] = []
        if extra:
            parts.append(f"extra: {', '.join(extra)}")
        if missing:
            parts.append(f"missing: {', '.join(missing)}")
        raise CatalogError(f"working-tree catalog/ does not match HEAD tree ({'; '.join(parts)})")
    for rel, head_bytes in sorted(head_catalog.items()):
        if wt_catalog[rel] != head_bytes:
            raise CatalogError(f"{rel}: working-tree bytes differ from HEAD")

    asset_bytes: dict[str, bytes] = {}
    for asset_name, repo_rel in ASSET_MAP:
        if not _ls_tree_blob(root, head_sha, repo_rel):
            raise CatalogError(f"{head_sha}:{repo_rel}: missing regular blob in HEAD")
        head_blob = _run_git(root, ("show", f"{head_sha}:{repo_rel}"), binary=True)
        assert isinstance(head_blob, bytes)
        try:
            wt_blob = read_regular_file(root / repo_rel)[0]
        except OSError as exc:
            raise CatalogError(f"{repo_rel}: cannot read working-tree file: {exc}") from exc
        if wt_blob != head_blob:
            raise CatalogError(f"{repo_rel}: working-tree bytes differ from HEAD")
        asset_bytes[asset_name] = wt_blob

    if not _ls_tree_blob(root, head_sha, "CITATION.cff"):
        raise CatalogError(f"{head_sha}:CITATION.cff: missing regular blob in HEAD")
    head_citation = _run_git(root, ("show", f"{head_sha}:CITATION.cff"), binary=True)
    assert isinstance(head_citation, bytes)
    try:
        wt_citation = read_regular_file(root / "CITATION.cff")[0]
    except OSError as exc:
        raise CatalogError(f"CITATION.cff: cannot read working-tree file: {exc}") from exc
    if wt_citation != head_citation:
        raise CatalogError("CITATION.cff: working-tree bytes differ from HEAD")

    commit_time_utc, _commit_date = _commit_timestamp_utc(root, head_sha)
    return head_sha, commit_time_utc, asset_bytes, wt_citation


def _validate_citation(citation_bytes: bytes, tag: str, prev_commit_date_utc: date | None) -> None:
    data = parse_yaml_bytes(citation_bytes, "CITATION.cff")
    if not isinstance(data, dict):
        raise CatalogError("CITATION.cff: root must be a YAML mapping")
    version = data.get("version")
    expected_version = tag[1:]
    if type(version) is not str or version != expected_version:
        raise CatalogError(
            f"CITATION.cff: version must be string {expected_version!r} (got {version!r})"
        )
    raw_date = data.get("date-released")
    if type(raw_date) is date:
        rel_date = raw_date
    elif type(raw_date) is str and ISO_DATE_RE.fullmatch(raw_date):
        try:
            parsed = date.fromisoformat(raw_date)
        except ValueError as exc:
            raise CatalogError(f"CITATION.cff: invalid date-released: {raw_date!r}") from exc
        if parsed.isoformat() != raw_date:
            raise CatalogError(f"CITATION.cff: non-canonical date-released: {raw_date!r}")
        rel_date = parsed
    else:
        raise CatalogError(f"CITATION.cff: date-released must be YYYY-MM-DD (got {raw_date!r})")

    if prev_commit_date_utc is not None and rel_date < prev_commit_date_utc:
        raise CatalogError(
            f"CITATION.cff: date-released ({rel_date.isoformat()}) precedes previous tag commit date "
            f"({prev_commit_date_utc.isoformat()})"
        )


def _load_published_tags(published_tags_path: Path) -> list[str]:
    try:
        raw = read_regular_file(published_tags_path)[0]
    except OSError as exc:
        raise CatalogError(f"{published_tags_path}: cannot read published tags file: {exc}") from exc
    data = _parse_json_strict(raw, str(published_tags_path), "published tags JSON", reject_bom=True)
    if not isinstance(data, list):
        raise CatalogError(f"{published_tags_path}: expected a JSON array of canonical SemVer tags")
    for idx, item in enumerate(data):
        if not isinstance(item, str):
            raise CatalogError(f"{published_tags_path}[{idx}]: tag must be a string")
        parse_semver(item)
    return list(data)


def _select_previous_tag(root: Path, tag: str, published_tags: Sequence[str]) -> str | None:
    if not published_tags:
        return None
    max_published = max(published_tags, key=parse_semver)
    if parse_semver(tag) <= parse_semver(max_published):
        raise CatalogError(
            f"release tag {tag} must be strictly greater than highest published tag {max_published}"
        )
    merged_raw = _run_git(
        root,
        ("for-each-ref", "--merged", "HEAD", "--format=%(refname:strip=2)", "refs/tags"),
        binary=True,
    )
    assert isinstance(merged_raw, bytes)
    reachable_tags: set[bytes] = set()
    for line in merged_raw.split(b"\n"):
        if os.name == "nt" and line.endswith(b"\r"):
            line = line[:-1]
        if line:
            reachable_tags.add(line)
    if max_published.encode("utf-8") not in reachable_tags:
        raise CatalogError(
            f"highest published tag {max_published} is not reachable from HEAD"
        )
    return max_published


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def build_release_assets(
    root: Path,
    *,
    tag: str,
    out_dir: str | Path,
    published_tags_path: Path,
) -> int:
    """Validate everything in memory, then write the 9 deterministic release files outside root."""
    parse_semver(tag)
    candidate = _resolve_safe_out_dir(root, out_dir)
    published_tags = _load_published_tags(published_tags_path)
    catalog = load_catalog(root)
    head_sha, commit_time_utc, asset_bytes, citation_bytes = _verify_clean_provenance(root, catalog)
    previous_tag = _select_previous_tag(root, tag, published_tags)

    prev_commit_date_utc: date | None = None
    if previous_tag is None:
        diff_payload = build_diff_payload(
            base_ref=None,
            base_commit=None,
            base_rows_by_uuid=None,
            base_by_id=None,
            base_retired=None,
            base_renumbered=None,
            current=catalog,
            initial_release=True,
        )
    else:
        prev_ref = f"refs/tags/{previous_tag}"
        _, prev_commit_date_utc = _commit_timestamp_utc(root, prev_ref)
        base = load_base_snapshot(root, prev_ref, allow_missing_registry=False)
        diff_payload = build_diff_payload(
            base_ref=previous_tag,
            base_commit=base.commit,
            base_rows_by_uuid={u: dict(row) for u, row in base.rows_by_uuid.items()},
            base_by_id=dict(base.by_id),
            base_retired=dict(base.registry.retired_by_uuid),
            base_renumbered=dict(base.registry.renumbered_by_old_id),
            current=catalog,
            initial_release=False,
        )

    _validate_citation(citation_bytes, tag, prev_commit_date_utc)

    from .interop import STIX_FILENAME, render_stix_bundle

    stix_bytes = render_stix_bundle(catalog, tag=tag)
    interop_outputs: dict[str, bytes] = {STIX_FILENAME: stix_bytes}

    diff_bytes = canonical_json_bytes(diff_payload)
    manifest: dict[str, Any] = {
        "schema_version": 1,
        "tag": tag,
        "commit": head_sha,
        "previous_tag": previous_tag,
        "commit_time_utc": commit_time_utc,
        "counts": {
            "tactics": len(catalog.tactics),
            "techniques": len(catalog.techniques),
            "retired_uuids": len(catalog.registry.retired_by_uuid),
            "renumbered_ids": len(catalog.registry.renumbered_by_old_id),
            "reference_exceptions": len(catalog.reference_findings),
        },
        "assets": [
            {
                "name": asset_name,
                "source_path": repo_rel,
                "sha256": _sha256_hex(asset_bytes[asset_name]),
                "bytes": len(asset_bytes[asset_name]),
            }
            for asset_name, repo_rel in ASSET_MAP
        ],
        "interop_files": [
            {
                "name": interop_name,
                "sha256": _sha256_hex(interop_outputs[interop_name]),
                "bytes": len(interop_outputs[interop_name]),
            }
            for interop_name in INTEROP_FILES
        ],
        "diff_file": {
            "name": "diff.json",
            "sha256": _sha256_hex(diff_bytes),
            "bytes": len(diff_bytes),
        },
    }
    manifest_bytes = canonical_json_bytes(manifest)

    all_hashed: dict[str, bytes] = {
        **asset_bytes,
        **interop_outputs,
        "diff.json": diff_bytes,
        "manifest.json": manifest_bytes,
    }
    sha_lines = [
        f"{_sha256_hex(all_hashed[name])}  {name}\n"
        for name in sorted(all_hashed)
    ]
    sha256sums_bytes = "".join(sha_lines).encode("utf-8")
    all_outputs: dict[str, bytes] = {
        **all_hashed,
        "SHA256SUMS": sha256sums_bytes,
    }
    if frozenset(all_outputs) != EXPECTED_RELEASE_FILES:
        raise CatalogError("internal error: release output file set mismatch")

    # Validation and in-memory rendering complete — only now create out_dir and write files.
    _write_release_outputs_safely(candidate, all_outputs)

    return 0 if write_stdout_text(f"generated {len(all_outputs)} release files in {candidate}\n") else 1


# Re-export helpers only if needed by callers checking CLI output behavior.
__all__ = [
    "ASSET_MAP",
    "EXPECTED_RELEASE_FILES",
    "INTEROP_FILES",
    "ISO_DATE_RE",
    "SEMVER_RE",
    "build_release_assets",
    "filter_published_stable_tags",
    "format_prev_tag_output",
    "parse_semver",
    "run_release_filter",
]
