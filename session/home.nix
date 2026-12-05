# Your own part of the native profile: packages, dotfiles, ssh config, …
{ pkgs, ... }:
{
  home.packages = with pkgs; [
    git
    htop
    python3
  ];

  # Workstation (ROM build 24+): Claude Code on the phone's Workstation screen — see
  # workstation/module.nix. Sign in once with `claude` in the terminal.
  # workstation.enable = true;
  # workstation.hosts = [ "mybox" ];   # ssh host aliases for remote projects/terminals

  # Art feed × Claude (ROM build 26+): "Tell me more" / "Read the text" — art-ask/module.nix;
  # on Tensor G5 phones tpu-detect finds the writing first (tpu-detect/module.nix)
  # artAsk.enable = true;
  # tpuDetect.enable = true;
}
