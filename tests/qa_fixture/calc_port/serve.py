"""Serve calc_port over the adapter protocol: one JSON request per line on stdin."""

import json
import sys

import calc_port

FUNCTIONS = {"calc:ratio": calc_port.ratio, "calc:slugify": calc_port.slugify,
             "calc:inc": calc_port.inc, "calc:reset": calc_port.reset}


def main() -> None:
    calc_port.BUG = sys.argv[1] if len(sys.argv) > 1 else ""
    for line in sys.stdin:
        req = json.loads(line)
        fn = FUNCTIONS.get(req["fn"])
        if fn is None:
            answer = {"unsupported": True}
        else:
            try:
                answer = {"result": fn(*req["args"], **req["kwargs"])}
            except Exception as exc:
                answer = {"error": type(exc).__name__}
        sys.stdout.write(json.dumps(answer) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
