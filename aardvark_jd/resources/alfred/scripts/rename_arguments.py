#!/usr/bin/env python
# encoding: utf-8
"""
*Render `rename`'s title-only field, with the current title beside it*

Deliberately a stub. The logic lives in `aardvark_jd.alfred.rows`,
where pytest reaches it.
"""

import json
import os
import sys

from aardvark_jd.alfred import rows

BACK_LABEL = "Choose something else to rename"


def main():
    query = sys.argv[1] if len(sys.argv) > 1 else ""
    step = rows.title_only_items(query, BACK_LABEL, currentTitle=os.environ.get("current_title") or "")
    json.dump({"items": step}, sys.stdout)


if __name__ == "__main__":
    main()
