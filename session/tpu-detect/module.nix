# tpu-detect: a text detector on the phone's Tensor G5 TPU, for native Nix (Nix-on-Droid with
# the android-native-nix ROM patches). Enable in home.nix:
#
#   tpuDetect.enable = true;
#
# then `home-manager switch`. `tpu-detect -p` reads 960x960 RGB frames on stdin and writes one
# JSON line of text boxes per frame; `tpu-detect -n 5 IN.f32 OUT.f32` runs raw float32 frames
# (benchmarks). Used by art-ask (../art-ask) to give Claude full-resolution crops of the writing
# in an artwork. Background and measurements: lineage-rango-android-native-nix,
# docs/art-feed-claude.md.
#
# - The model: PP-OCRv5 mobile's text detector (PaddlePaddle, Apache-2.0), converted to a static
#   960x960 TFLite with float16 weights (recipe in ./convert, NOTICE in ./NOTICE.md).
# - The runner: LiteRT's CompiledModel C API (libLiteRt.so from Maven
#   com.google.ai.edge.litert:litert 2.4.0, headers from the v2.4.0 litert_cc_sdk), built here
#   with clang --target=aarch64-linux-android + the NDK r30 sysroot.
# - The TPU: the Tensor compiler plugin from Maven litert-npu-runtime-google-tensor 2.4.0
#   (Apache-2.0) compiles the .tflite on the phone when it's loaded (~3 s, once per process)
#   through the vendor compiler in /vendor/lib64/libedgetpu_litert.so; then ~12 ms per frame.
#   No Tensor SDK sign-up or x86 toolchain needed.
# - Android lets a command-line program load libraries only from permitted paths (/data yes;
#   /nix and /vendor no), so the wrapper copies the store files and the vendor EdgeTPU
#   libraries into ~/.local/lib/tpu-detect and runs the copy (re-copied when either changes).
#   Tested on a Pixel 10 Pro Fold (Tensor G5); other Tensor phones may need a different
#   vendor library list.
{ config, lib, pkgs, ... }:
let
  ndkZip = pkgs.fetchurl {
    url = "https://dl.google.com/android/repository/android-ndk-r30-linux.zip";
    hash = "sha256-dTYR9BDQAs/NPz3C70mq1TIInTGAtDbAYKkL8Py2TfI=";
  };
  # only what the cross build needs: the sysroot and clang's runtime
  ndk = pkgs.runCommand "android-ndk-r30-sysroot" { nativeBuildInputs = [ pkgs.unzip ]; } ''
    unzip -q ${ndkZip} \
      'android-ndk-r30/toolchains/llvm/prebuilt/linux-x86_64/sysroot/usr/include/*' \
      'android-ndk-r30/toolchains/llvm/prebuilt/linux-x86_64/sysroot/usr/lib/aarch64-linux-android/*' \
      'android-ndk-r30/toolchains/llvm/prebuilt/linux-x86_64/lib/clang/*'
    mv android-ndk-r30/toolchains/llvm/prebuilt/linux-x86_64 $out
  '';
  tensorRuntime = pkgs.fetchurl {
    url = "https://dl.google.com/android/maven2/com/google/ai/edge/litert/litert-npu-runtime-google-tensor/2.4.0/litert-npu-runtime-google-tensor-2.4.0.aar";
    hash = "sha256-RbbWhmaaIODnkhq8FKO2YXrnImoFr/jaZDviwHe0iIM=";
  };
  litertAar = pkgs.fetchurl {
    url = "https://dl.google.com/android/maven2/com/google/ai/edge/litert/litert/2.4.0/litert-2.4.0.aar";
    hash = "sha256-E5JsmPNUF7b+TxBPeAq4aXR7SmnwipHM0iQBPGv3FhU=";
  };
  litertSdk = pkgs.fetchurl {
    url = "https://github.com/google-ai-edge/LiteRT/releases/download/v2.4.0/litert_cc_sdk.zip";
    hash = "sha256-LUZ3DS2CROIfP4l7avB9eFE9AODWxoozKJdoG0JSwFI=";
  };
  build = pkgs.runCommand "tpu-detect-0.1" {
    nativeBuildInputs = [ pkgs.unzip pkgs.llvmPackages.clang-unwrapped pkgs.llvmPackages.lld ];
  } ''
    unzip -q ${litertAar} 'jni/arm64-v8a/libLiteRt.so'
    mv jni/arm64-v8a/libLiteRt.so .
    unzip -q ${tensorRuntime} 'jni/arm64-v8a/*'
    unzip -q ${litertSdk}
    # the SDK ships build_config.h only as a CMake template; GPU + NPU stay enabled
    sed -e 's/#cmakedefine01 \(LITERT_BUILD_CONFIG_DISABLE_[A-Z]*\)/#define \1 0/' \
      litert_cc_sdk/litert/build_common/build_config.h.in > litert_cc_sdk/litert/build_common/build_config.h
    mkdir -p $out/lib/tpu-detect
    # clang doesn't know Android's dynamic loader → name it explicitly
    clang --target=aarch64-linux-android35 --sysroot=${ndk}/sysroot \
      -resource-dir ${ndk}/lib/clang/21 -fuse-ld=lld \
      -Wl,-dynamic-linker,/system/bin/linker64 -O2 -Wall -Werror -Ilitert_cc_sdk \
      ${./tpu-detect.c} -o $out/lib/tpu-detect/tpu-detect -L. -lLiteRt
    cp libLiteRt.so jni/arm64-v8a/libLiteRtDispatch_GoogleTensor.so \
      jni/arm64-v8a/libLiteRtCompilerPlugin_google_tensor.so $out/lib/tpu-detect/
    cp ${./ppocrv5-mobile-det-960-fp16.tflite} $out/lib/tpu-detect/det960.tflite
  '';
  # vendor libraries the TPU runtime loads (Pixel 10 / Tensor G5, from NEEDED + dlopen)
  vendorLibs = [
    "libedgetpu_litert.so" "libedgetpu_client.google.so" "libedgetpu_tachyon.google.so"
    "libedgetpu_util.so" "libgxp.so" "libbase.so" "com.google.edgetpu_app_service-V10-ndk.so"
    "com.google.edgetpu_vendor_service-V2-ndk.so" "libcutils.so" "libutils.so" "libfmq.so"
    "android.hardware.common.fmq-V1-ndk.so" "android.hardware.common-V2-ndk.so" "libc++.so"
  ];
  wrapper = pkgs.writeShellScriptBin "tpu-detect" ''
    set -uo pipefail
    d=$HOME/.local/lib/tpu-detect
    want="${build} $(cd /vendor/lib64 && stat -c '%n %s %Y' ${toString vendorLibs})"
    if [ "$(cat "$d/.stamp" 2>/dev/null)" != "$want" ]; then
      rm -rf "$d" && mkdir -p "$d" || exit 1
      cp ${build}/lib/tpu-detect/* "$d"/ && chmod -R u+w "$d" && chmod 755 "$d"/tpu-detect || exit 1
      for l in ${toString vendorLibs}; do cp "/vendor/lib64/$l" "$d/" || exit 1; done
      printf '%s' "$want" > "$d/.stamp"
    fi
    LD_LIBRARY_PATH=$d TMPDIR=''${TMPDIR:-$d} exec "$d/tpu-detect" -m "$d/det960.tflite" -d "$d" -c "$d" "$@"
  '';
in
{
  options.tpuDetect.enable = lib.mkEnableOption "tpu-detect (PP-OCRv5 text detector on the Tensor TPU)";
  config = lib.mkIf config.tpuDetect.enable { home.packages = [ wrapper ]; };
}
