# art-ask: Claude for the art feed of the device build (lineage-rango-android-native-nix,
# extras/ArtFeed, ROM build 26+; docs/art-feed-claude.md). "Tell me more" about an artwork and
# "Read the text" (transcription + translation of inscriptions, calligraphy, seals), with
# follow-up questions. Runs Claude Code here, in the unprivileged native-Nix app, through
# Anthropic's Claude Agent SDK on the user's own Claude login — no API key, and Claude gets no
# tools at all. Enable in home.nix:
#
#   artAsk.enable = true;
#   tpuDetect.enable = true;   # optional (Tensor G5): find the writing first, send crops
#
# then `home-manager switch` and sign in once with `claude` in the terminal. The art feed
# starts `art-askd start <token>` through Nix-on-Droid's RUN_COMMAND (the ROM pre-grants it
# to the art feed) and talks to the abstract socket @lineage.rango.art-ask; every request
# carries the token. Log: ~/.cache/art-ask.log.
{ config, lib, pkgs, ... }:
let
  cfg = config.artAsk;
  # the SDK's nixpkgs package misses its sniffio dependency; pillow builds the crops
  python = pkgs.python3.withPackages (p: [ p.claude-agent-sdk p.sniffio p.pillow ]);
  models = lib.optionalString (cfg.readModel != null) ''export ART_ASK_MODEL_READ="''${ART_ASK_MODEL_READ:-${cfg.readModel}}" ''
    + lib.optionalString (cfg.aboutModel != null) ''export ART_ASK_MODEL_ABOUT="''${ART_ASK_MODEL_ABOUT:-${cfg.aboutModel}}" '';
  # RUN_COMMAND starts this without a login environment: set one up (PATH must include the
  # profile, or Claude Code never answers); a running server is replaced (newest token wins)
  artAskd = pkgs.writeShellScriptBin "art-askd" ''
    APP=/data/data/com.termux.nix
    export USER=nix-on-droid HOME=$APP/files/home TMPDIR=$APP/cache LANG=C.UTF-8
    export PATH=$HOME/.nix-profile/bin:$APP/files/bin:/system/bin
    ${models}
    mkdir -p "$TMPDIR/run" && chmod 700 "$TMPDIR/run"
    case "''${1:-status}" in
      start)
        [ ''${#2} -ge 32 ] || { echo "usage: art-askd start TOKEN [TCP-PORT]"; exit 2; }
        port=''${3:-0}; case "$port" in *[!0-9]*) echo "bad port"; exit 2 ;; esac
        ${pkgs.procps}/bin/pkill -u "$(id -u)" -f '/bin/python3 -I [^ ]*-art-ask\.py' 2>/dev/null
        mkdir -p "$HOME/.cache" "$TMPDIR"
        ART_ASK_TOKEN="$2" \
          ${pkgs.util-linux}/bin/setsid "$HOME/.nix-profile/bin/bash" -l -c \
          'exec ${python}/bin/python3 -I ${./art-ask.py} --claude ${cfg.claudePackage}/bin/claude --tcp-port "$0"' "$port" \
          >"$HOME/.cache/art-ask.log" 2>&1 </dev/null & ;;
      stop) ${pkgs.procps}/bin/pkill -u "$(id -u)" -f '/bin/python3 -I [^ ]*-art-ask\.py' ;;
      status) ${pkgs.procps}/bin/pgrep -u "$(id -u)" -f '/bin/python3 -I [^ ]*-art-ask\.py' >/dev/null \
                && echo running || echo "not running" ;;
      *) echo "usage: art-askd start TOKEN [TCP-PORT] | stop | status"; exit 2 ;;
    esac
  '';
in
{
  options.artAsk = {
    enable = lib.mkEnableOption "art-ask (Claude for the device build's art feed)";
    readModel = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      example = "claude-opus-5-5";
      description = "Model for reading writing (default: art-ask's, Sonnet 5.5).";
    };
    aboutModel = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      description = "Model for \"Tell me more\" (default: art-ask's, Sonnet 5.5).";
    };
    claudePackage = lib.mkOption {
      type = lib.types.package;
      default = pkgs.claude-code;
      defaultText = lib.literalExpression "pkgs.claude-code";
      description = "Claude Code (unfree: allow it in the nixpkgs import).";
    };
  };
  config = lib.mkIf cfg.enable { home.packages = [ artAskd cfg.claudePackage ]; };
}
