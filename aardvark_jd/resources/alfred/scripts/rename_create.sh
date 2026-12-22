#!/bin/zsh --no-rcs
#
# `rename`, step 4: rename the folder and its index entry; the mirrors follow in the background.
#

set -u

scriptDir="${0:A:h}"
source "${scriptDir}/_resolve.sh"

if ! aardvark_resolve; then
    aardvark_emit_create_error "aardvark could not be found - run \`${AARDVARK_INSTALL_COMMAND}\` in a terminal"
fi

result="$("$aardvarkBinary" rename "${id:-}" "${title:-}" --json 2>/dev/null)"

if [ -z "$result" ]; then
    aardvark_emit_create_error "aardvark returned nothing"
fi

print -r -- "$result"
