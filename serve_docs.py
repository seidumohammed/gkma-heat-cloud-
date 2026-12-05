"""Preview docs/ locally with HTTP range support, which GitHub Pages also provides.

    python serve_docs.py  ->  http://localhost:5651
"""

import sys
from functools import partial
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent / "tests"))
from test_pipeline import RangeHandler  # noqa: E402

if __name__ == "__main__":
    handler = partial(RangeHandler, directory=str(Path(__file__).parent / "docs"))
    print("Serving docs/ at http://localhost:5651")
    ThreadingHTTPServer(("127.0.0.1", 5651), handler).serve_forever()
