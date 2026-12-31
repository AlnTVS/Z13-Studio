#include <aie_api/aie.hpp>
#include <cstdint>

extern "C" void rnnoise_dot(const int8_t *input, const int8_t *weights, int32_t *output) {
  constexpr unsigned columns = 384;
  constexpr unsigned rows = 16;
  constexpr unsigned width = 64;
  for (unsigned row = 0; row < rows; ++row) {
    auto acc = aie::mul(aie::load_v<width>(input), aie::load_v<width>(weights));
    for (unsigned col = width; col < columns; col += width) {
      acc = aie::mac(acc, aie::load_v<width>(input + col),
                     aie::load_v<width>(weights + col));
    }
    output[row] = aie::reduce_add(acc.to_vector<int32_t>());
    weights += columns;
  }
}
