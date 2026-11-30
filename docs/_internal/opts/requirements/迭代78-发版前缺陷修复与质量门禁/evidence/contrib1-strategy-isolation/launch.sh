#!/bin/zsh
set -u
base=/tmp/iteration78-implementation/contrib1-isolation
variant=$1
case=$2
case $case in
 brake_ma) folder=brake_exp;;
 *) folder=$case;;
esac
if [ "$variant" = new ]; then snapshot_dir=$base/new; else snapshot_dir=$base/old_$folder; fi
cd /tmp
PYTHONPATH="$snapshot_dir" /Users/yunjinqi/opt/anaconda3/bin/conda run --no-capture-output -n base python "$base/run_case.py" "$case" "$base/runs/${variant}_${case}.json" > "$base/runs/${variant}_${case}.out" 2>&1
