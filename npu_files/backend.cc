#include <algorithm>
#include <array>
#include <chrono>
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <fstream>
#include <memory>
#include <stdexcept>
#include <string>
#include <utility>
#include <vector>

#include <xrt/xrt_bo.h>
#include <xrt/xrt_device.h>
#include <xrt/xrt_hw_context.h>
#include <xrt/xrt_kernel.h>

extern "C" {
#include "rnnoise.h"
#include "nnet.h"
}

namespace {
constexpr int frame_size = 480;
constexpr int columns = 384;
constexpr int rows = 1152;
constexpr unsigned max_layers = 7;

class Session {
 public:
  explicit Session(const std::string &directory)
      : denoiser(rnnoise_create(nullptr), rnnoise_destroy),
        device(0),
        context(device, device.register_xclbin(xrt::xclbin(directory + "/aie.xclbin"))),
        kernel(context, "rnnoise_dot"),
        input(device, columns, xrt::bo::flags::host_only, kernel.group_id(3)),
        output(device, rows * sizeof(int32_t), xrt::bo::flags::host_only, kernel.group_id(5)) {
    if (!denoiser) throw std::runtime_error("RNNoise initialization failed");
    std::ifstream code(directory + "/insts_main_sequence.bin", std::ios::binary | std::ios::ate);
    const auto length = code.tellg();
    if (length <= 0 || length % 4 != 0 || length > 1024 * 1024)
      throw std::runtime_error("Invalid XDNA2 instruction binary");
    instructions = xrt::bo(device, length, xrt::bo::flags::cacheable, kernel.group_id(1));
    code.seekg(0);
    if (!code.read(instructions.map<char *>(), length))
      throw std::runtime_error("Cannot read XDNA2 instruction binary");
    instruction_words = length / 4;
    instructions.sync(XCL_BO_SYNC_BO_TO_DEVICE);
    layers.reserve(max_layers);
  }

  bool dot(const LinearLayer &layer, float *result, const float *features) {
    if (!layer.weights || layer.float_weights || !layer.scale ||
        layer.nb_inputs != columns || layer.nb_outputs > rows ||
        layer.nb_outputs <= 0 || layer.nb_outputs % 8 != 0)
      return false;
    auto &weights = find_weights(layer);
    auto *quantized = input.map<int8_t *>();
    for (int col = 0; col < columns; ++col)
      quantized[col] = static_cast<int8_t>(std::floor(0.5 + 127 * features[col]));
    input.sync(XCL_BO_SYNC_BO_TO_DEVICE);
    auto run = kernel(3, instructions, instruction_words, input, weights, output);
    if (run.wait(std::chrono::milliseconds(200)) != ERT_CMD_STATE_COMPLETED)
      throw std::runtime_error("XDNA2 dispatch failed");
    output.sync(XCL_BO_SYNC_BO_FROM_DEVICE);
    const auto *sums = output.map<int32_t *>();
    for (int row = 0; row < layer.nb_outputs; ++row)
      result[row] = sums[row] * layer.scale[row];
    if (layer.bias)
      for (int row = 0; row < layer.nb_outputs; ++row)
        result[row] += layer.bias[row];
    if (layer.diag)
      for (int row = 0; row < layer.nb_outputs; ++row)
        result[row] += layer.diag[row] * features[row % columns];
    ++dispatches;
    return true;
  }

  std::unique_ptr<DenoiseState, decltype(&rnnoise_destroy)> denoiser;
  std::array<char, 512> failure{};
  uint64_t dispatches = 0;

 private:
  xrt::bo &find_weights(const LinearLayer &layer) {
    for (auto &[key, buffer] : layers)
      if (key == &layer) return buffer;
    if (layers.size() == max_layers)
      throw std::runtime_error("Unexpected RNNoise model layers");
    xrt::bo buffer(device, rows * columns, xrt::bo::flags::host_only, kernel.group_id(4));
    auto *matrix = buffer.map<int8_t *>();
    std::memset(matrix, 0, rows * columns);
    auto *weights = layer.weights;
    auto *index = layer.weights_idx;
    for (int row = 0; row < layer.nb_outputs; row += 8) {
      const int blocks = index ? *index++ : columns / 4;
      for (int block = 0; block < blocks; ++block) {
        const int col = index ? *index++ : 4 * block;
        for (int lane = 0; lane < 8; ++lane)
          std::memcpy(matrix + (row + lane) * columns + col, weights + 4 * lane, 4);
        weights += 32;
      }
    }
    buffer.sync(XCL_BO_SYNC_BO_TO_DEVICE);
    return layers.emplace_back(&layer, std::move(buffer)).second;
  }

  xrt::device device;
  xrt::hw_context context;
  xrt::kernel kernel;
  xrt::bo instructions;
  uint32_t instruction_words = 0;
  xrt::bo input;
  xrt::bo output;
  std::vector<std::pair<const LinearLayer *, xrt::bo>> layers;
};

thread_local Session *current = nullptr;

void write_error(char *buffer, size_t size, const char *description) {
  if (buffer && size) std::snprintf(buffer, size, "%s", description);
}
}  // namespace

extern "C" int z13_npu_dot(const LinearLayer *layer, float *result, const float *features) {
  if (!current || current->failure[0]) return 0;
  try {
    return current->dot(*layer, result, features);
  } catch (const std::exception &error) {
    write_error(current->failure.data(), current->failure.size(), error.what());
    return 0;
  }
}

#define API extern "C" __attribute__((visibility("default")))

API void *z13_npu_open(const char *assets, char *error, size_t error_size) {
  try {
    return new Session(assets);
  } catch (const std::exception &problem) {
    write_error(error, error_size, problem.what());
    return nullptr;
  }
}

API int z13_npu_process(void *session, const float *input, float *output, float *vad,
                       char *error, size_t error_size) {
  auto &state = *static_cast<Session *>(session);
  if (!state.failure[0]) {
    std::array<float, frame_size> samples;
    for (int i = 0; i < frame_size; ++i)
      samples[i] = input[i] * 32768.0f;
    current = &state;
    *vad = rnnoise_process_frame(state.denoiser.get(), samples.data(), samples.data());
    current = nullptr;
    for (int i = 0; i < frame_size; ++i)
      output[i] = std::clamp(samples[i] / 32768.0f, -1.0f, 1.0f);
  }
  if (!state.failure[0]) return 0;
  write_error(error, error_size, state.failure.data());
  return -1;
}

API uint64_t z13_npu_dispatches(void *session) {
  return static_cast<Session *>(session)->dispatches;
}

API void z13_npu_close(void *session) {
  delete static_cast<Session *>(session);
}
