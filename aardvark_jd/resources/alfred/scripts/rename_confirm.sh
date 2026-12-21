#!/bin/zsh --no-rcs
#
# `rename`, step 3: the confirmation screen.
#

set -u

scriptDir="${0:A:h}"
source "${scriptDir}/_resolve.sh"

if ! aardvark_resolve; then
    aardvark_emit_resolution_failure
fi

"$aardvarkInterpreter" "${scriptDir}/rename_confirm.py" "${1:-}"
