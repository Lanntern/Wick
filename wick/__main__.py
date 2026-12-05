"""``python -m wick``: the command line, or the app when run with no command."""

import sys

from .cli import main

if __name__ == "__main__":
    import multiprocessing

    multiprocessing.freeze_support()
    sys.exit(main())
