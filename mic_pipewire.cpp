// 48 kHz mono bridge. PipeWire callbacks run on a private, non-RT loop.
// No blocking I/O, Python calls or inference from a PipeWire callback.
#include <pipewire/pipewire.h>
#include <spa/param/audio/format-utils.h>
#include <modules/audio_processing/include/audio_processing.h>
#include <algorithm>
#include <array>
#include <cstdlib>
#include <unordered_map>
#include <cstring>
#include <memory>
#include <mutex>

namespace {
constexpr unsigned block = 480;
struct Fifo {
    // Limit queuing when inference stalls or capture and playback clocks differ.
    static constexpr unsigned capacity = block * 12;
    std::array<float, capacity> samples{};
    unsigned head = 0, count = 0;
    void drop(unsigned n) { head = (head + n) % capacity; count -= n; }
    void append(const float *p, unsigned n) {
        if (n > capacity) { p += n - capacity; n = capacity; }
        if (count + n > capacity) drop(count + n - capacity);
        unsigned tail = (head + count) % capacity, first = std::min(n, capacity - tail);
        std::copy_n(p, first, samples.data() + tail);
        std::copy_n(p + first, n - first, samples.data());
        count += n;
    }
    void take(float *p, unsigned n) {
        unsigned used = std::min(count, n), first = std::min(used, capacity - head);
        std::copy_n(samples.data() + head, first, p);
        std::copy_n(samples.data(), used - first, p + first);
        std::fill(p + used, p + n, 0.f);
        drop(used);
    }
};
struct Bridge;
struct Endpoint {
    Bridge *b;
    unsigned kind; // 0 = source, 1 = input, 2 = speaker monitor
    pw_stream *stream = nullptr;
    Fifo fifo;
    bool connected = false;
    bool streaming = false;
    void close() {
        if (stream) { auto *s = stream; stream = nullptr; pw_stream_destroy(s); }
        connected = streaming = false;
        fifo.count = 0;
    }
    bool open(const char *target);
};
struct Bridge {
    pw_thread_loop *loop = nullptr;
    Endpoint out{this,0}, in{this,1}, ref{this,2};
    bool failed = false, changed = true;
    // Some graphs keep a virtual source STREAMING even without a single link.
    // Track actual consumers on the same thread loop as the stream callbacks.
    spa_hook registry_listener{};
    std::unordered_map<uint32_t, uint32_t> links;
    bool has_consumer() const {
        if (!out.streaming) return false;
        uint32_t node = pw_stream_get_node_id(out.stream);
        return std::any_of(links.begin(), links.end(), [node](const auto &link) {
            return link.second == node;
        });
    }
    rtc::scoped_refptr<webrtc::AudioProcessing> echo;
    ~Bridge() {
        if (loop) {
            pw_thread_loop_stop(loop);
            if (registry_listener.link.next) spa_hook_remove(&registry_listener);
            in.close(); ref.close(); out.close();
            pw_thread_loop_destroy(loop);
        }
    }
};
const pw_registry_events registry_events = [] {
    pw_registry_events events{};
    events.version = PW_VERSION_REGISTRY_EVENTS;
    events.global = [](void *data, uint32_t id, uint32_t, const char *type, uint32_t,
                       const spa_dict *props) {
        if (!props || std::strcmp(type, PW_TYPE_INTERFACE_Link)) return;
        const char *output = spa_dict_lookup(props, PW_KEY_LINK_OUTPUT_NODE);
        if (!output) return;
        auto &b = *static_cast<Bridge *>(data);
        b.links[id] = std::strtoul(output, nullptr, 10);
        b.changed = true;
        pw_thread_loop_signal(b.loop, false);
    };
    events.global_remove = [](void *data, uint32_t id) {
        auto &b = *static_cast<Bridge *>(data);
        if (b.links.erase(id)) {
            b.changed = true;
            pw_thread_loop_signal(b.loop, false);
        }
    };
    return events;
}();
void state_change(void *userdata, pw_stream_state, pw_stream_state state, const char *) {
    auto &ep = *static_cast<Endpoint *>(userdata);
    if (!ep.stream) return;
    auto &b = *ep.b;
    if (state == PW_STREAM_STATE_PAUSED || state == PW_STREAM_STATE_STREAMING)
        ep.connected = true;
    if (state == PW_STREAM_STATE_ERROR || (state == PW_STREAM_STATE_UNCONNECTED && ep.connected)) {
        if (!ep.kind) b.failed = true;
        ep.connected = false;
    }
    ep.streaming = state == PW_STREAM_STATE_STREAMING;
    if (!ep.streaming) ep.fifo.count = 0;
    b.changed = true;
    pw_thread_loop_signal(b.loop, false);
}
void process(void *userdata) {
    auto &ep = *static_cast<Endpoint *>(userdata);
    auto *buf = pw_stream_dequeue_buffer(ep.stream);
    if (!buf) return;
    spa_data &d = buf->buffer->datas[0];
    if (d.data && d.chunk) {
        if (ep.kind) {
            unsigned off = std::min(d.chunk->offset, d.maxsize);
            unsigned n = std::min(d.chunk->size, d.maxsize - off) / sizeof(float);
            auto *data = reinterpret_cast<const float *>(static_cast<char *>(d.data) + off);
            if (!(d.chunk->flags & SPA_CHUNK_FLAG_CORRUPTED))
                ep.fifo.append(data, n);
            if (ep.kind == 1 && ep.fifo.count >= block)
                pw_thread_loop_signal(ep.b->loop, false);
        } else {
            unsigned n = std::min<uint64_t>(buf->requested ? buf->requested : block, d.maxsize / sizeof(float));
            ep.fifo.take(static_cast<float *>(d.data), n);
            d.chunk->offset = 0; d.chunk->stride = sizeof(float);
            d.chunk->size = n * sizeof(float); d.chunk->flags = 0;
            buf->size = n;
        }
    }
    pw_stream_queue_buffer(ep.stream, buf);
}
const pw_stream_events events = [] {
    pw_stream_events e{};
    e.version = PW_VERSION_STREAM_EVENTS;
    e.state_changed = state_change;
    e.process = process;
    return e;
}();
bool Endpoint::open(const char *target) {
    auto *props = pw_properties_new(PW_KEY_MEDIA_TYPE,"Audio", PW_KEY_MEDIA_ROLE,"Filter",
        PW_KEY_NODE_LATENCY,"480/48000", PW_KEY_NODE_RATE,"1/48000",
        PW_KEY_NODE_NAME, kind==0 ? "z13_ai_mic" : kind==1 ? "z13_ai_capture" : "z13_ai_reference",
        PW_KEY_NODE_DESCRIPTION, kind==0 ? "Z13 AI Microphone" : kind==1 ? "Z13 Mic Input" : "Z13 Echo Reference",
        nullptr);
    if (!kind) {
        pw_properties_set(props, PW_KEY_MEDIA_CLASS, "Audio/Source");
        pw_properties_set(props, PW_KEY_NODE_VIRTUAL, "true");
        pw_properties_set(props, PW_KEY_PRIORITY_SESSION, "1");
        pw_properties_set(props, "audio.position", "[ MONO ]");
    } else {
        pw_properties_set(props, PW_KEY_MEDIA_CATEGORY, "Capture");
        if (kind == 2) pw_properties_set(props, PW_KEY_STREAM_CAPTURE_SINK, "true");
        if (target && *target) {
            pw_properties_set(props, PW_KEY_TARGET_OBJECT, target);
            pw_properties_set(props, "node.dont-fallback", "true");
            pw_properties_set(props, "node.dont-move", "true");
        }
    }
    stream = pw_stream_new_simple(pw_thread_loop_get_loop(b->loop), "Z13 Studio Microphone",
                                  props, &events, this);
    if (!stream) return false;
    uint8_t mem[1024];
    spa_pod_builder builder = SPA_POD_BUILDER_INIT(mem, sizeof(mem));
    spa_audio_info_raw audio{};
    audio.format = SPA_AUDIO_FORMAT_F32;
    audio.rate = 48000; audio.channels = 1; audio.position[0] = SPA_AUDIO_CHANNEL_MONO;
    const spa_pod *params[] = {spa_format_audio_raw_build(&builder, SPA_PARAM_EnumFormat, &audio)};
    auto flags = PW_STREAM_FLAG_MAP_BUFFERS | (kind ? PW_STREAM_FLAG_AUTOCONNECT : 0);
    return pw_stream_connect(stream, kind ? PW_DIRECTION_INPUT : PW_DIRECTION_OUTPUT, PW_ID_ANY,
                             static_cast<pw_stream_flags>(flags), params, 1) >= 0;
}
struct Guard {
    pw_thread_loop *loop;
    Guard(Bridge *b):loop(b->loop) { pw_thread_loop_lock(loop); }
    ~Guard() { pw_thread_loop_unlock(loop); }
};
}
extern "C" {
Bridge *mic_open() {
    static std::once_flag init;
    std::call_once(init, []{ pw_init(nullptr,nullptr); });
    auto b = std::make_unique<Bridge>();
    b->loop = pw_thread_loop_new("z13-mic", nullptr);
    if (!b->loop || pw_thread_loop_start(b->loop) < 0) return nullptr;
    Guard guard(b.get());
    if (!b->out.open(nullptr)) return nullptr;
    auto *core = pw_stream_get_core(b->out.stream);
    if (!core) return nullptr;
    auto *registry = pw_core_get_registry(core, PW_VERSION_REGISTRY, 0);
    if (!registry || pw_registry_add_listener(registry, &b->registry_listener,
                                               &registry_events, b.get()) < 0) return nullptr;
    return b.release();
}
void mic_close(Bridge *b) { delete b; }
int mic_capture(Bridge *b, const char *target, int enable_echo) {
    Guard guard(b);
    b->ref.close();
    b->echo = nullptr;
    if (!target || !b->in.stream || std::strcmp(target,
            pw_properties_get(pw_stream_get_properties(b->in.stream), PW_KEY_TARGET_OBJECT) ?: "")) {
        b->in.close();
        b->out.fifo.count = 0;
        if (target && !b->in.open(target)) return -1;
    }
    if (target && enable_echo) {
        if (!b->ref.open(nullptr)) return -2;
        b->echo = webrtc::AudioProcessingBuilder().Create();
        if (!b->echo) return -2;
        webrtc::AudioProcessing::Config config;
        config.echo_canceller.enabled = true;
        b->echo->ApplyConfig(config);
    }
    return 0;
}
// Bitmask: connected, consumer active, capture ready, echo reference ready, frame ready.
int mic_read(Bridge *b, float *input, float *reverse, int ms) {
    Guard guard(b);
    timespec deadline;
    pw_thread_loop_get_time(b->loop, &deadline, int64_t(ms)*1000000);
    while (!b->changed && !b->failed && b->in.fifo.count < block)
        if (pw_thread_loop_timed_wait_full(b->loop, &deadline) < 0) break;
    b->changed = false;
    if (b->failed) return -1;
    int mask = b->out.connected | b->has_consumer()<<1 | b->in.streaming<<2 | b->ref.streaming<<3;
    if (b->in.fifo.count >= block) {
        b->in.fifo.take(input, block);
        while (b->ref.fifo.count >= block*4) b->ref.fifo.drop(block);
        b->ref.fifo.take(reverse, block);
        mask |= 16;
    }
    return mask;
}
int mic_cancel(Bridge *b, float *input, float *reverse) {
    if (!b->echo) return -1;
    const webrtc::StreamConfig cfg(48000,1);
    auto &audio = *b->echo;
    if (audio.ProcessReverseStream(&reverse, cfg, cfg, &reverse)) return -2;
    audio.set_stream_delay_ms(20);
    return audio.ProcessStream(&input, cfg, cfg, &input);
}
void mic_write(Bridge *b, const float *samples) {
    Guard guard(b);
    if (b->out.streaming) b->out.fifo.append(samples, block);
}
}
