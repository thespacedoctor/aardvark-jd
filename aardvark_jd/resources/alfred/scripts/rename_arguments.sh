#!/bin/zsh --no-rcs
#
# `rename`, step 2: the new title (one positional, no comma split).
#

set -u

scriptDir="${0:A:h}"
source "${scriptDir}/_resolve.sh"

if ! aardvark_resolve; then
    aardvark_emit_resolution_failure
fi

"$aardvarkInterpreter" "${scriptDir}/rename_arguments.py" "${1:-}"
