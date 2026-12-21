#!/usr/bin/env python
# encoding: utf-8
"""
*Render the IDs and projects a `rename` can retitle*

Deliberately a stub. The logic lives in `aardvark_jd.alfred`,
where pytest reaches it.
"""

import json
import sys

from aardvark_jd.alfred import items


def main():
    json.dump(items.rename_payload(json.load(sys.stdin)), sys.stdout)


if __name__ == "__main__":
    main()
