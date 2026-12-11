"""Command line wrapper around the correction engine.

Usage::

    python -m scripts.correct_file input.fit output.fit
    python -m scripts.correct_file --inspect input.fit

With ``--inspect`` the file is only parsed/validated and a short summary is
printed, which is handy for probing malformed uploads.
"""

from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.fit_time import FitFormatError, correct_fit, parse_fit  # noqa: E402


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="FIT time corrector")
    parser.add_argument("input", help="source .fit file")
    parser.add_argument("output", nargs="?", help="destination .fit file")
    parser.add_argument("--inspect", action="store_true",
                        help="parse and print a summary without writing")
    args = parser.parse_args(argv)

    with open(args.input, "rb") as fh:
        data = fh.read()

    try:
        if args.inspect:
            parsed = parse_fit(data)
            summary = {
                "bytes": len(data),
                "data_records": len(parsed.records),
                "local_definitions": sorted(parsed.definitions),
                "correlation_present": parsed.correlation is not None,
                "correlation_header_offset": (
                    parsed.correlation.header_offset
                    if parsed.correlation else None),
            }
            print(json.dumps(summary, indent=2))
            return 0

        out, report = correct_fit(data)
    except FitFormatError as exc:
        print(json.dumps({"error": exc.message, "offset": exc.offset}),
              file=sys.stderr)
        return 422

    if not args.output:
        parser.error("an output path is required unless --inspect is used")
    with open(args.output, "wb") as fh:
        fh.write(out)
    print(json.dumps({
        "input": args.input,
        "output": args.output,
        "bytes_in": len(data),
        "bytes_out": len(out),
        "corrected": report.corrected,
        "delta_seconds": report.delta,
        "shifted_fields": report.shifted_fields,
        "expanded_compressed_headers": report.expanded_headers,
        "recomputed_elapsed_fields": report.elapsed_fields,
        "idempotent_resubmission": report.idempotent_resubmission,
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
