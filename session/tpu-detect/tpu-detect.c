// tpu-detect: run a fixed-shape .tflite (the PP-OCRv5 mobile text detector, 1x960x960x3 float32
// in, 1x960x960x1 text probability out) on the Tensor G5 TPU through LiteRT's CompiledModel C
// API. The art feed's "Read the text" sends Claude full-resolution crops of where this finds
// writing (lineage-rango-android-native-nix docs/art-feed-claude.md).
//
//   tpu-detect -m MODEL [-b npu|cpu] [-d DISPATCH_DIR] [-c COMPILER_PLUGIN_DIR] [-n RUNS]
//              IN.f32 OUT.f32 [IN.f32 OUT.f32 ...]
//     IN = raw float32 NHWC input (already normalised), OUT = raw float32 output.
//     -c: where libLiteRtCompilerPlugin_google_tensor.so is — the on-device (JIT) compile of a
//     plain .tflite for the TPU (the plugin calls the vendor compiler in libedgetpu_litert.so).
//     Prints setup/compile time and per-run times on stderr.
//   tpu-detect -m MODEL -p [-b …] [-d …] [-c …]                 pipe mode (art-ask keeps it running):
//     stdin: frames of 960*960*3 bytes, RGB, letterboxed by the caller (image top-left, rest 0);
//     stdout: one JSON line per frame: {"ok":true,"ms":T,"boxes":[[x0,y0,x1,y1,score],…]} in
//     frame pixels — DB post-processing done here (prob > 0.3, connected regions, mean prob
//     >= 0.6, expanded by area*1.5/perimeter like PaddleOCR's unclip, on the axis-aligned box).
//     The first line, {"ready":true,"compile_s":…}, comes once the model is compiled.
//     (libedgetpu_litert prints on stdout → stdout is moved to a private fd and fd 1 to stderr.)
//
// LiteRT (libLiteRt.so, Maven com.google.ai.edge.litert:litert 2.4.0) and its C API headers
// (litert_cc_sdk v2.4.0) are Apache-2.0.
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

#include "litert/c/litert_common.h"
#include "litert/c/litert_compiled_model.h"
#include "litert/c/litert_environment.h"
#include "litert/c/litert_environment_options.h"
#include "litert/c/litert_model.h"
#include "litert/c/litert_options.h"
#include "litert/c/litert_tensor_buffer.h"
#include "litert/c/litert_tensor_buffer_requirements.h"

static double now(void) {
  struct timespec t;
  clock_gettime(CLOCK_MONOTONIC, &t);
  return t.tv_sec + t.tv_nsec / 1e9;
}

#define CHECK(x) do { LiteRtStatus s_ = (x); if (s_ != kLiteRtStatusOk) { \
  fprintf(stderr, "tpu-detect: %s failed (%d)\n", #x, s_); exit(1); } } while (0)

static void *slurp(const char *path, size_t want) {
  FILE *f = fopen(path, "rb");
  if (!f) { perror(path); exit(1); }
  void *buf = malloc(want);
  size_t got = fread(buf, 1, want, f);
  fclose(f);
  if (got != want) { fprintf(stderr, "tpu-detect: %s: %zu bytes, want %zu\n", path, got, want); exit(1); }
  return buf;
}

// ---- DB post-processing (PaddleOCR DBPostProcess, axis-aligned) ------------------------
#define S 960
static int db_boxes(const float *prob, FILE *out, double ms) {
  static unsigned char seen[S * S];
  static int stack[S * S];
  memset(seen, 0, sizeof seen);
  fprintf(out, "{\"ok\":true,\"ms\":%.1f,\"boxes\":[", ms);
  int n = 0;
  for (int start = 0; start < S * S && n < 1000; start++) {
    if (seen[start] || prob[start] <= 0.3f) continue;
    int top = 0, minx = S, miny = S, maxx = -1, maxy = -1, count = 0;
    double sum = 0;
    stack[top++] = start;
    seen[start] = 1;
    while (top) {
      int i = stack[--top], x = i % S, y = i / S;
      sum += prob[i]; count++;
      if (x < minx) minx = x;
      if (x > maxx) maxx = x;
      if (y < miny) miny = y;
      if (y > maxy) maxy = y;
      for (int dy = -1; dy <= 1; dy++)
        for (int dx = -1; dx <= 1; dx++) {
          int nx = x + dx, ny = y + dy;
          if (nx < 0 || ny < 0 || nx >= S || ny >= S) continue;
          int j = ny * S + nx;
          if (!seen[j] && prob[j] > 0.3f) { seen[j] = 1; stack[top++] = j; }
        }
    }
    double w = maxx - minx + 1, h = maxy - miny + 1, score = sum / count;
    if (w < 3 || h < 3 || score < 0.6) continue;
    double d = (w * h) * 1.5 / (2 * (w + h));
    if (w + 2 * d < 5 || h + 2 * d < 5) continue;
    double x0 = minx - d, y0 = miny - d, x1 = maxx + 1 + d, y1 = maxy + 1 + d;
    fprintf(out, "%s[%.0f,%.0f,%.0f,%.0f,%.3f]", n ? "," : "",
            x0 < 0 ? 0 : x0, y0 < 0 ? 0 : y0, x1 > S ? S : x1, y1 > S ? S : y1, score);
    n++;
  }
  fprintf(out, "]}\n");
  fflush(out);
  return n;
}

static size_t bytes_of(const LiteRtRankedTensorType *t) {
  size_t n = 4;                                   // float32 only
  for (unsigned i = 0; i < t->layout.rank; i++) n *= (size_t)t->layout.dimensions[i];
  return n;
}

int main(int argc, char **argv) {
  const char *model_path = NULL, *backend = "npu", *dispatch = ".", *plugin = NULL;
  int runs = 1, opt, pipe_mode = 0;
  while ((opt = getopt(argc, argv, "m:b:d:c:n:p")) != -1) {
    switch (opt) {
      case 'm': model_path = optarg; break;
      case 'b': backend = optarg; break;
      case 'd': dispatch = optarg; break;
      case 'c': plugin = optarg; break;
      case 'n': runs = atoi(optarg); break;
      case 'p': pipe_mode = 1; break;
      default: goto usage;
    }
  }
  if (!model_path || (!pipe_mode && ((argc - optind) < 2 || (argc - optind) % 2))) {
  usage:
    fprintf(stderr, "usage: %s -m MODEL [-b npu|cpu] [-d DISPATCH_DIR] [-c PLUGIN_DIR] (-p | [-n RUNS] IN.f32 OUT.f32 ...)\n", argv[0]);
    return 2;
  }
  FILE *out = stdout;
  if (pipe_mode) {                    // keep stdout for our JSON; library chatter → stderr
    int fd = dup(1);
    dup2(2, 1);
    out = fdopen(fd, "w");
  }
  double t0 = now();
  LiteRtEnvOption env_opts[2];
  int n_env = 0;
  env_opts[n_env].tag = kLiteRtEnvOptionTagDispatchLibraryDir;
  env_opts[n_env].value.type = kLiteRtAnyTypeString;
  env_opts[n_env++].value.str_value = dispatch;
  if (plugin) {
    env_opts[n_env].tag = kLiteRtEnvOptionTagCompilerPluginLibraryDir;
    env_opts[n_env].value.type = kLiteRtAnyTypeString;
    env_opts[n_env++].value.str_value = plugin;
  }
  LiteRtEnvironment env;
  CHECK(LiteRtCreateEnvironment(n_env, env_opts, &env));
  LiteRtModel model;
  CHECK(LiteRtCreateModelFromFile(env, model_path, &model));
  LiteRtOptions options;
  CHECK(LiteRtCreateOptions(&options));
  LiteRtHwAcceleratorSet acc = strcmp(backend, "cpu") == 0 ? kLiteRtHwAcceleratorCpu
                                                          : (kLiteRtHwAcceleratorNpu | kLiteRtHwAcceleratorCpu);
  CHECK(LiteRtSetOptionsHardwareAccelerators(options, acc));
  LiteRtCompiledModel cm;
  CHECK(LiteRtCreateCompiledModel(env, model, options, &cm));
  double t1 = now();

  LiteRtSignature sig;
  CHECK(LiteRtGetModelSignature(model, 0, &sig));
  LiteRtTensor tin, tout;
  CHECK(LiteRtGetSignatureInputTensorByIndex(sig, 0, &tin));
  CHECK(LiteRtGetSignatureOutputTensorByIndex(sig, 0, &tout));
  LiteRtRankedTensorType in_t, out_t;
  CHECK(LiteRtGetRankedTensorType(tin, &in_t));
  CHECK(LiteRtGetRankedTensorType(tout, &out_t));
  LiteRtTensorBufferRequirements rin, rout;
  CHECK(LiteRtGetCompiledModelInputBufferRequirements(cm, 0, 0, &rin));
  CHECK(LiteRtGetCompiledModelOutputBufferRequirements(cm, 0, 0, &rout));
  LiteRtTensorBuffer bin, bout;
  CHECK(LiteRtCreateManagedTensorBufferFromRequirements(env, &in_t, rin, &bin));
  CHECK(LiteRtCreateManagedTensorBufferFromRequirements(env, &out_t, rout, &bout));
  size_t in_bytes = bytes_of(&in_t), out_bytes = bytes_of(&out_t);
  fprintf(stderr, "tpu-detect: %s, backend %s, setup+compile %.2f s, in %zu B, out %zu B\n",
          model_path, backend, t1 - t0, in_bytes, out_bytes);

  if (pipe_mode) {
    if (in_bytes != (size_t)S * S * 3 * 4 || out_bytes != (size_t)S * S * 4) {
      fprintf(out, "{\"ok\":false,\"error\":\"model is not 1x960x960x3 -> 1x960x960x1 float32\"}\n");
      return 1;
    }
    fprintf(out, "{\"ready\":true,\"compile_s\":%.2f}\n", t1 - t0);
    fflush(out);
    static unsigned char rgb[S * S * 3];
    // PaddleOCR feeds BGR with ImageNet mean/std in that channel order
    const float mean[3] = {0.485f, 0.456f, 0.406f}, std[3] = {0.229f, 0.224f, 0.225f};
    while (fread(rgb, 1, sizeof rgb, stdin) == sizeof rgb) {
      void *p;
      CHECK(LiteRtLockTensorBuffer(bin, &p, kLiteRtTensorBufferLockModeWrite));
      float *f = p;
      for (int i = 0; i < S * S; i++)
        for (int c = 0; c < 3; c++)
          f[i * 3 + c] = (rgb[i * 3 + (2 - c)] / 255.0f - mean[c]) / std[c];
      CHECK(LiteRtUnlockTensorBuffer(bin));
      double s0 = now();
      CHECK(LiteRtRunCompiledModel(cm, 0, 1, &bin, 1, &bout));
      double ms = 1000 * (now() - s0);
      CHECK(LiteRtLockTensorBuffer(bout, &p, kLiteRtTensorBufferLockModeRead));
      db_boxes(p, out, ms);
      CHECK(LiteRtUnlockTensorBuffer(bout));
    }
    return 0;
  }
  for (int a = optind; a + 1 < argc; a += 2) {
    void *data = slurp(argv[a], in_bytes), *p;
    CHECK(LiteRtLockTensorBuffer(bin, &p, kLiteRtTensorBufferLockModeWrite));
    memcpy(p, data, in_bytes);
    CHECK(LiteRtUnlockTensorBuffer(bin));
    free(data);
    double best = 1e9, sum = 0;
    for (int r = 0; r < runs; r++) {
      double s = now();
      CHECK(LiteRtRunCompiledModel(cm, 0, 1, &bin, 1, &bout));
      double d = now() - s;
      sum += d;
      if (d < best) best = d;
    }
    CHECK(LiteRtLockTensorBuffer(bout, &p, kLiteRtTensorBufferLockModeRead));
    FILE *f = fopen(argv[a + 1], "wb");
    if (!f || fwrite(p, 1, out_bytes, f) != out_bytes) { perror(argv[a + 1]); return 1; }
    fclose(f);
    CHECK(LiteRtUnlockTensorBuffer(bout));
    fprintf(stderr, "tpu-detect: %s: %d run(s), first+mean %.1f ms, best %.1f ms\n",
            argv[a], runs, 1000 * sum / runs, 1000 * best);
  }
  LiteRtDestroyTensorBuffer(bin);
  LiteRtDestroyTensorBuffer(bout);
  LiteRtDestroyCompiledModel(cm);
  LiteRtDestroyOptions(options);
  LiteRtDestroyModel(model);
  LiteRtDestroyEnvironment(env);
  return 0;
}
