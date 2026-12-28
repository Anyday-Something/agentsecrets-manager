"""A table border split across two reads must not drop its row. Run: python3 test_split_output.py"""
import os
import tempfile

import agentsecrets_gui as gui

with tempfile.TemporaryDirectory() as d:
    gui.CLI = os.path.join(d, "cli")
    with open(gui.CLI, "w") as f:
        # \342\224\202 is the table border; the pause splits it between two reads.
        f.write("#!/bin/sh\nprintf '│ Key │\\n│ A │\\n\\342'; sleep 0.3; printf '\\224\\202 B │\\n'\n")
    os.chmod(gui.CLI, 0o700)
    code, out = gui.run_cli(["secrets", "list"])
    assert [r[0] for r in gui.table_rows(out)] == ["A", "B"], out
print("ok")
