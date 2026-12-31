#!/usr/bin/env bash
set -euo pipefail

root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
toolchain=$(realpath "${1:?Pass the directory containing the extracted MLIR-AIE and Peano wheels}")
cd -- "$root"
"$toolchain/llvm-aie/bin/clang++" -O3 -std=c++20 --target=aie2p-none-unknown-elf \
    -D__AIE_API_AIE_ADF_HPP__ -I"$toolchain/mlir_aie/include" -fstack-size-section \
    -c gemv.cc -o gemv.o
PYTHONPATH="$toolchain:$toolchain/mlir_aie/python${PYTHONPATH:+:$PYTHONPATH}" python gemv.py > gemv.mlir
"$toolchain/mlir_aie/bin/aiecc" --peano="$toolchain/llvm-aie" --get-xclbin --get-npu-insts \
    --xclbin-kernel-name=rnnoise_dot gemv.mlir
