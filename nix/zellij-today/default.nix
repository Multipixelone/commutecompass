{
  pkgs,
  zjstatus,
  today,
  cacheHome ? null,
}:
{
  # Override the final Crane derivation, leaving its locked sources for
  # dependencies, toolchain, and prebuilt Cargo dependency artifacts alone.
  plugin = zjstatus.overrideAttrs (old: {
    patches = (old.patches or [ ]) ++ [ ./today-widget.patch ];
  });

  adapter = pkgs.writeShellScriptBin "zellij-today" ''
    ${pkgs.lib.optionalString (cacheHome != null) "export XDG_CACHE_HOME=${pkgs.lib.escapeShellArg cacheHome}"}
    exec "${pkgs.coreutils}/bin/timeout" --kill-after=1s 2s \
      "${today}/bin/today" --compact </dev/null 2>/dev/null
  '';
}
