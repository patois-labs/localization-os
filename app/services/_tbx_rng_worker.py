"""RelaxNG worker for app/services/tbx_conformance.py (#1069).

Run as a SCRIPT in a child process (`python -I _tbx_rng_worker.py <rng path> <cpu_s>`),
never imported by the app: the TBX document arrives on stdin, and the error strings of
validating it against the vendored TBX core RELAX NG leave on stdout as one JSON list.

Why a child: lxml records the node path of every validation error, and libxml2 builds that
path by counting each ancestor's preceding siblings, so N errors in a list of N siblings
cost N^2 (40,000 bad conceptEntry elements took about a minute). The parent sends a
document here only when that worst case is large, and kills this process at a wall-clock
limit, so a hostile file can hold neither a parse worker nor a core for long. On Linux and
macOS this process also sets a CPU limit and a 1 GiB address-space limit (#1237: the
parent's tree and this one were alive together, with no memory ceiling); Windows has the
parent's kill only. The tree is parsed without huge_tree, as the parent parses it.

Only the standard library and lxml are imported here.

Documented in: docs/architecture/terminology.md
"""

import json
import sys

_MAX_BYTES = 1 << 30


def main() -> int:
    rng_path, cpu_s = sys.argv[1], int(sys.argv[2])
    try:
        import resource

        resource.setrlimit(resource.RLIMIT_CPU, (cpu_s, cpu_s))
        resource.setrlimit(resource.RLIMIT_AS, (_MAX_BYTES, _MAX_BYTES))
    except (ImportError, ValueError, OSError):
        pass
    from lxml import etree

    data = sys.stdin.buffer.read()
    parser = etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=False)
    tree = etree.ElementTree(etree.fromstring(data, parser))
    rng = etree.RelaxNG(etree.parse(rng_path))
    errors = [] if rng.validate(tree) else [str(e) for e in rng.error_log]
    sys.stdout.write(json.dumps(errors))
    return 0


if __name__ == "__main__":
    sys.exit(main())
