# Workstation agent: ws-agent for the Workstation screen of the Nix bridge app (device repo
# lineage-rango-android-native-nix, docs/workstation.md, ROM build 24+; terminal tabs 25+).
# The screen is a privileged system app that only displays; this agent runs Claude Code
# (through Anthropic's Claude Agent SDK), the shells and the project files here, in the
# unprivileged native-Nix app. Enable in home.nix:
#
#   workstation.enable = true;
#   workstation.hosts = [ "mybox" ];   # optional: ssh host aliases for remote projects/terminals
#
# then `home-manager switch`, sign in once with `claude` in the terminal, and open
# Workstation. Nix-on-Droid must allow RUN_COMMAND from other apps
# (~/.termux/termux.properties: allow-external-apps = true) — that is how the screen starts
# `ws-agent-launch` with a one-time token.
{ config, lib, pkgs, ... }:
let
  cfg = config.workstation;
  # the SDK's nixpkgs package misses its sniffio dependency (import fails without it)
  python = pkgs.python3.withPackages (p: [ p.claude-agent-sdk p.sniffio ]);
  hosts = lib.concatStringsSep " " cfg.hosts;
  uiHosts = lib.concatStringsSep " " (if cfg.uiHosts == null then cfg.hosts else cfg.uiHosts);
  wsAgent = pkgs.writeShellScriptBin "ws-agent" ''
    export WS_AGENT_HOSTS="''${WS_AGENT_HOSTS-${hosts}}" WS_AGENT_UI_HOSTS="''${WS_AGENT_UI_HOSTS-${uiHosts}}"
    ${lib.optionalString (cfg.model != null) ''export WS_AGENT_MODEL="''${WS_AGENT_MODEL:-${cfg.model}}"''}
    exec ${python}/bin/python3 -I ${./ws-agent.py} --claude ${cfg.claudePackage}/bin/claude "$@"
  '';
  # `ws-agent-test --socket-only`: the transport/terminal/relay checks, no model calls
  wsAgentTest = pkgs.writeShellScriptBin "ws-agent-test" ''
    exec ${python}/bin/python3 -I ${./ws-agent-test.py} --agent ${wsAgent}/bin/ws-agent "$@"
  '';
  # started by the screen through Nix-on-Droid's RUN_COMMAND (no login shell there): the
  # session's environment, then ws-agent with the screen's arguments (--listen, --token, …)
  launch = pkgs.writeShellScriptBin "ws-agent-launch" ''
    APP=/data/data/com.termux.nix
    export USER=nix-on-droid HOME=$APP/files/home TMPDIR=$APP/cache LANG=C.UTF-8
    mkdir -p "$TMPDIR/run" "$HOME/.cache" && chmod 700 "$TMPDIR/run"
    export PATH=$HOME/.nix-profile/bin:/system/bin
    exec "$HOME/.nix-profile/bin/bash" -l -c \
      'exec ws-agent "$@" >>"$HOME/.cache/ws-agent.log" 2>&1' ws-agent "$@"
  '';
in
{
  options.workstation = {
    enable = lib.mkEnableOption "the Workstation agent (ws-agent) for the Nix bridge's Workstation screen";
    hosts = lib.mkOption {
      type = lib.types.listOf (lib.types.strMatching "[A-Za-z0-9._-]+");
      default = [ ];
      description = "ssh host aliases the screen may open remote projects and terminals on (ws-agent must be installed there too).";
    };
    uiHosts = lib.mkOption {
      type = lib.types.nullOr (lib.types.listOf lib.types.str);
      default = null;
      description = "The subset of hosts the screen offers (default: all of them).";
    };
    model = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      example = "claude-sonnet-5-5";
      description = "Model for Claude Code (default: Claude Code's own choice).";
    };
    claudePackage = lib.mkOption {
      type = lib.types.package;
      default = pkgs.claude-code;
      defaultText = lib.literalExpression "pkgs.claude-code";
      description = "Claude Code (unfree: allow it in the nixpkgs import). A newer build may be needed for newer models.";
    };
  };

  config = lib.mkIf cfg.enable {
    # tmux: every terminal tab runs in a tmux session (survives agent restarts, Reconnect)
    home.packages = [ wsAgent wsAgentTest launch cfg.claudePackage pkgs.tmux ];
  };
}
