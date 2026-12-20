import os
import sys
from pathlib import Path


def setup():
    os.environ["WINSKYDIVE_PREVIEW"] = "1"
    # Set the bundled library path before importing tkinter. Some Windows Tcl
    # environments fail to resolve absolute paths on the first interpreter.
    for key, folder in (("TCL_LIBRARY", "tcl8.6"), ("TK_LIBRARY", "tk8.6")):
        path = Path(sys.base_prefix) / "tcl" / folder
        if path.is_dir():
            try:
                os.environ[key] = Path(os.path.relpath(path)).as_posix()
            except ValueError:
                os.environ[key] = path.as_posix()


if __name__ == "__main__":
    setup()
    from skydive.app import main
    main()
