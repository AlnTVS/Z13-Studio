#!/usr/bin/env bash
set -euo pipefail

root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
source_dir=${1:-"$root/rnnoise-0.2"}
output_dir=${2:-"$root"}
xrt=${XILINX_XRT:?Set XILINX_XRT to the compatible XRT prefix}
scratch=$(mktemp -d)
trap 'rm -r -- "$scratch"' EXIT
mkdir -p -- "$output_dir"

python - "$source_dir/src/nnet.c" "$scratch/nnet.c" <<'PY'
import pathlib
import sys
source = pathlib.Path(sys.argv[1]).read_text()
needle = '#define SOFTMAX_HACK'
source = source.replace(needle, '''extern int z13_npu_dot(const LinearLayer *, float *, const float *);

static void compute_linear_with_npu(const LinearLayer *layer, float *out,
                                    const float *in, int arch) {
   if (!z13_npu_dot(layer, out, in)) compute_linear(layer, out, in, arch);
}

#undef compute_linear
#define compute_linear compute_linear_with_npu

''' + needle, 1)
pathlib.Path(sys.argv[2]).write_text(source)
PY
flags=(-O3 -DDISABLE_DEBUG_FLOAT -march=x86-64-v3 -fPIC -fvisibility=hidden -I"$source_dir/include" -I"$source_dir/src")
sources=(denoise rnn pitch kiss_fft celt_lpc nnet_default parse_lpcnet_weights rnnoise_data rnnoise_tables)
for name in "${sources[@]}"; do
    "${CC:-cc}" "${flags[@]}" -c "$source_dir/src/$name.c" -o "$scratch/$name.o"
done
"${CC:-cc}" "${flags[@]}" -c "$scratch/nnet.c" -o "$scratch/nnet.o"
"${CXX:-c++}" "${flags[@]}" -Wall -Wextra -std=c++20 -shared "$root/backend.cc" "$scratch/"*.o \
    -I"$xrt/include" -L"$xrt/lib" -Wl,-z,defs -lxrt_coreutil -lm -o "$output_dir/libz13-rnnoise-npu.so"
