"""Verify every delivered sample with Garmin's official FIT SDK.

The SDK's Python decoder rejects compressed timestamp headers outright, so
the original ``activity_with_correlation.fit`` is expected to report a
decode error while its *corrected* output must decode cleanly.  All bad
samples must be refused with a 422-style error and a byte offset.
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.fit_time import FitFormatError, correct_fit  # noqa: E402
from garmin_fit_sdk import Decoder, Stream  # noqa: E402

SAMPLES = os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "samples")


def garmin_decode(path: str):
    decoder = Decoder(Stream.from_file(path))
    return decoder.read()


def main() -> int:
    failures = 0

    good = os.path.join(SAMPLES, "activity_with_correlation.fit")
    data = open(good, "rb").read()
    _messages, errors = garmin_decode(good)
    print(f"[original] {os.path.basename(good)}: "
          f"{len(errors)} decode error(s) "
          f"(compressed headers unsupported by this SDK build)")

    corrected, report = correct_fit(data)
    corrected_path = os.path.join(SAMPLES, "_verify_corrected.fit")
    with open(corrected_path, "wb") as fh:
        fh.write(corrected)
    try:
        _messages, errors = garmin_decode(corrected_path)
    finally:
        os.unlink(corrected_path)
    if errors:
        failures += 1
        print(f"[FAIL] corrected file errors: {errors}")
    else:
        print(f"[ok] corrected file decodes with zero errors "
              f"(delta={report.delta}s, shifted={report.shifted_fields}, "
              f"elapsed={report.elapsed_fields})")

    no_corr = os.path.join(SAMPLES, "activity_no_correlation.fit")
    raw = open(no_corr, "rb").read()
    out, report = correct_fit(raw)
    if out != raw:
        failures += 1
        print("[FAIL] file without correlation message was modified")
    else:
        print("[ok] file without timestamp_correlation returned unchanged")

    for name in sorted(os.listdir(SAMPLES)):
        if not name.startswith("bad_"):
            continue
        path = os.path.join(SAMPLES, name)
        try:
            correct_fit(open(path, "rb").read())
        except FitFormatError as exc:
            print(f"[ok] {name}: rejected at byte {exc.offset} "
                  f"({exc.message})")
        else:
            failures += 1
            print(f"[FAIL] {name}: malformed file was accepted")

    print("RESULT:", "PASS" if failures == 0 else f"{failures} FAILURE(S)")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
