#!/bin/sh
# Run every release-testing technique for pgchangeling itself and write qa/report.json and
# qa/REPORT.md.
#
#   qa/run.sh            everything
#   qa/run.sh --only ep  the techniques named (comma-separated)
#
# The oracle is the documented behaviour (qa/oracle/documented.py); the units are the real
# replay and compare functions, reached through qa/port/serve.py. The black-box and gray-box
# techniques and mutation run in `pgchangeling qa run`; the white-box ones in
# qa/white_harness.py, which replays the tapes through the real functions while they are
# measured (see that file for why); then `qa check` gates.
set -eu
cd "$(dirname "$0")/.."
QA_ROOT="$PWD"
export QA_ROOT
only="ep,bva,decision,state,usecase,errorguess,pairwise,oat,fuzz,pattern,mutation,regression,matrix,artifact,security"
white="yes"
if [ "${1:-}" = "--only" ]; then
    only=$2
    case ",$2," in *,statement,*|*,branch,*|*,path,*|*,condition,*|*,mcc,*|*,mcdc,*|*,loop,*|*,dataflow,*|*,static,*) ;; *) white="no" ;; esac
fi
uv run -q pgchangeling qa run --only "$only" -j 8 --install-tools
if [ "$white" = "yes" ]; then
    uv run -q python qa/white_harness.py
fi
uv run -q pgchangeling qa check
