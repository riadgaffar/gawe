"""The extraction child (M37 D5): `python -I -m gawe.core.documents._child <kind> <limits-json>`.

It sets its own memory and CPU limits (Linux) before reading anything, reads the file from
standard input, and writes one JSON object to standard output: the text and marks, or a refusal
code. Any crash, or a limit killing it, is a non-zero exit, which the parent reads as
`document_unreadable`.
"""

import json
import sys
from dataclasses import asdict, fields
from typing import Any


def apply_limits(memory_bytes: int, cpu_seconds: int) -> bool:
    """Hard address-space and CPU limits for this process. Linux only; False elsewhere."""
    if not sys.platform.startswith("linux"):
        return False
    import resource

    resource.setrlimit(resource.RLIMIT_AS, (memory_bytes, memory_bytes))
    resource.setrlimit(resource.RLIMIT_CPU, (cpu_seconds, cpu_seconds))
    return True


def main(argv: list[str]) -> int:
    from gawe.core.documents import DocumentError, Limits, extract_in_process

    kind, raw = argv[0], json.loads(argv[1])
    known = {f.name for f in fields(Limits)}
    limits = Limits(**{k: v for k, v in raw.items() if k in known})
    apply_limits(limits.memory_bytes, limits.cpu_seconds)
    data = sys.stdin.buffer.read(limits.max_file_bytes + 1)
    reply: dict[str, Any]
    try:
        result = extract_in_process(kind, data, limits)
        reply = {"ok": True, "text": result.text, "marks": asdict(result.marks)}
    except DocumentError as exc:
        reply = {"ok": False, "code": exc.code}
    except MemoryError:
        return 3
    sys.stdout.write(json.dumps(reply))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
