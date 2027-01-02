"""CLI entry point for building, checking, formatting, authoring, diffing, and releasing FT3 V1."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

from .author import diff_catalog, fmt_catalog, new_technique, redirect_stream_to_devnull, write_stdout_text
from .catalog import load_catalog
from .export import OUTPUTS, render_catalog, stale_outputs, write_outputs
from .interop import export_stix_bundle
from .release import build_release_assets, run_release_filter


def _print_error_chain(exc: BaseException) -> None:
    """Print exception message, all __notes__, and chained __cause__ / unsuppressed __context__."""
    seen: set[int] = set()
    cur: BaseException | None = exc
    first = True
    try:
        while cur is not None and id(cur) not in seen:
            seen.add(id(cur))
            prefix = "FT3 catalog error: " if first else "  caused by: "
            detail = str(cur) if str(cur) else type(cur).__name__
            sys.stderr.write(f"{prefix}{detail}\n")
            first = False
            for note in getattr(cur, "__notes__", ()):
                sys.stderr.write(f"  note: {note}\n")
            if cur.__cause__ is not None:
                cur = cur.__cause__
            elif not cur.__suppress_context__ and cur.__context__ is not None:
                cur = cur.__context__
            else:
                cur = None
        sys.stderr.flush()
    except (BrokenPipeError, OSError):
        redirect_stream_to_devnull(sys.stderr)


def _add_root_arg(parser: argparse.ArgumentParser, *, is_subparser: bool) -> None:
    kwargs: dict[str, object] = {"type": Path, "help": "repository root"}
    if is_subparser:
        kwargs["default"] = argparse.SUPPRESS
    else:
        kwargs["default"] = Path.cwd()
    parser.add_argument("--root", **kwargs)  # type: ignore[arg-type]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m ft3_tools")
    _add_root_arg(parser, is_subparser=False)
    subparsers = parser.add_subparsers(dest="command", required=True)

    p_check = subparsers.add_parser("check", help="validate YAML catalog and generated outputs")
    _add_root_arg(p_check, is_subparser=True)

    p_build = subparsers.add_parser("build", help="regenerate root JSON/CSV catalog outputs")
    _add_root_arg(p_build, is_subparser=True)

    p_fmt = subparsers.add_parser("fmt", help="format canonical catalog YAML and retired-uuids.json")
    p_fmt.add_argument("--check", action="store_true", help="exit 3 if any file is non-canonical")
    _add_root_arg(p_fmt, is_subparser=True)

    p_new = subparsers.add_parser("new", help="create a new technique or sub-technique")
    p_new.add_argument("--name", required=True, help="technique name")
    p_new.add_argument("--tactic", required=True, help="exact active tactic name")
    p_new.add_argument("--description", required=True, help="non-blank description")
    p_new.add_argument("--parent", default=None, help="active parent top-level ID (FT###)")
    p_new.add_argument("--detection", default="", help="optional detection guidance")
    p_new.add_argument("--date", default=None, help="MM/DD/YYYY date (defaults to today)")
    _add_root_arg(p_new, is_subparser=True)

    p_diff = subparsers.add_parser("diff", help="diff techniques and registry against a Git ref")
    p_diff.add_argument("--base", required=True, help="baseline Git ref")
    diff_fmt = p_diff.add_mutually_exclusive_group()
    diff_fmt.add_argument("--json", action="store_true", help="emit canonical schema_version=1 JSON")
    diff_fmt.add_argument("--markdown", action="store_true", help="emit readable Markdown release-notes summary")
    p_diff.add_argument(
        "--allow-missing-registry",
        action="store_true",
        help="opt-in for inspecting pre-registry baseline commits",
    )
    _add_root_arg(p_diff, is_subparser=True)

    p_rel_assets = subparsers.add_parser("release-assets", help="build deterministic release assets")
    p_rel_assets.add_argument("--tag", required=True, help="canonical vMAJOR.MINOR.PATCH release tag")
    p_rel_assets.add_argument("--out-dir", required=True, type=str, help="empty or new output directory outside root")
    p_rel_assets.add_argument("--published-tags", required=True, type=Path, help="JSON array of published stable tags")
    _add_root_arg(p_rel_assets, is_subparser=True)

    p_rel_filter = subparsers.add_parser("release-filter", help="filter paginated GitHub Releases JSON to stable tags")
    p_rel_filter.add_argument("--input", required=True, type=Path, help="paginated releases JSON file")
    p_rel_filter.add_argument("--output", required=True, type=Path, help="output JSON array path")
    _add_root_arg(p_rel_filter, is_subparser=True)

    p_stix = subparsers.add_parser("export-stix", help="export deterministic STIX 2.1 bundle (FT3_STIX.json)")
    p_stix.add_argument("--tag", required=True, help="canonical vMAJOR.MINOR.PATCH release tag")
    p_stix.add_argument("--out-dir", required=True, type=str, help="empty or new output directory outside root")
    _add_root_arg(p_stix, is_subparser=True)

    try:
        args = parser.parse_args(argv)
        if args.command == "check":
            catalog = load_catalog(args.root)
            rendered = render_catalog(catalog)
            stale = stale_outputs(args.root, rendered)
            if stale:
                sys.stderr.write("stale generated files: " + ", ".join(stale) + "\n")
                return 1
            return 0 if write_stdout_text("generated catalog files are current\n") else 1
        if args.command == "build":
            catalog = load_catalog(args.root)
            rendered = render_catalog(catalog)
            write_outputs(args.root, rendered)
            return 0 if write_stdout_text(f"generated {len(OUTPUTS)} FT3 V1 catalog files\n") else 1
        if args.command == "fmt":
            return fmt_catalog(args.root, check=args.check)
        if args.command == "new":
            return new_technique(
                args.root,
                name=args.name,
                tactic=args.tactic,
                description=args.description,
                parent=args.parent,
                detection=args.detection,
                edit_date=args.date,
            )
        if args.command == "diff":
            return diff_catalog(
                args.root,
                args.base,
                as_json=args.json,
                as_markdown=args.markdown,
                allow_missing_registry=args.allow_missing_registry,
            )
        if args.command == "release-assets":
            return build_release_assets(
                args.root,
                tag=args.tag,
                out_dir=args.out_dir,
                published_tags_path=args.published_tags,
            )
        if args.command == "release-filter":
            return run_release_filter(args.input, args.output)
        if args.command == "export-stix":
            return export_stix_bundle(args.root, tag=args.tag, out_dir=args.out_dir)
    except KeyboardInterrupt as exc:
        _print_error_chain(exc)
        return 130
    except (OSError, ValueError) as exc:
        _print_error_chain(exc)
        return 1
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
