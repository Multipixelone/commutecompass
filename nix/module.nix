{ config, lib, pkgs, ... }:
let
  cfg = config.services.commutecompass;

  configPath = "/etc/commutecompass/config.toml";
  exe = "${cfg.package}/bin/commutecompass --config ${configPath}";
  sendWrapper = "${cfg.package}/share/commutecompass/openclaw-send.sh";

  stateDirName = lib.removePrefix "/var/lib/" cfg.dataDir;
  todayDir = dirOf cfg.today.socketPath;
  todayRunName = lib.removePrefix "/run/" todayDir;
  todayService = builtins.removeAttrs serviceDefaults.serviceConfig [
    "ExecStartPre" "StateDirectory" "StateDirectoryMode" "ReadWritePaths" "Environment"
  ];

  # Place notes live in a user's home, which ProtectHome hides (and a 0700 home
  # would block). Show the services that plan only this folder, read-only, at a
  # neutral path. "-" lets a unit start without it.
  placesMount = "/run/commutecompass-places";
  placesEnv = lib.optional (cfg.placesDir != null) "COMMUTECOMPASS_PLACES_DIR=${placesMount}";
  placesBind = lib.optionalAttrs (cfg.placesDir != null) {
    BindReadOnlyPaths = [ "\"-${cfg.placesDir}\":${placesMount}:norbind" ];
  };
  withPlaces = service: lib.recursiveUpdate service {
    serviceConfig = placesBind // {
      Environment = service.serviceConfig.Environment ++ placesEnv;
    };
  };

  # Wrapper for chat-driven skill invocations (skills/commutecompass/scripts/*).
  # The systemd units have EnvironmentFile= injected by the unit; interactive
  # shells don't, so we source the env file ourselves and bake in --config so
  # callers (and the model) don't have to set COMMUTECOMPASS_CONFIG.
  #
  # Requires the invoking user to be a member of cfg.group so it can read
  # cfg.environmentFile (which therefore must be mode 0440 or wider).
  skillWrapper = pkgs.writeShellApplication {
    name = "commutecompass-skill";
    runtimeInputs = [ cfg.package ];
    text = ''
      env_file=${lib.escapeShellArg cfg.environmentFile}
      if [ ! -r "$env_file" ]; then
        printf 'commutecompass-skill: cannot read %s\n' "$env_file" >&2
        printf 'commutecompass-skill: add your user to the %s group and ensure the file is group-readable (mode 0440 or wider)\n' ${lib.escapeShellArg cfg.group} >&2
        exit 1
      fi
      set -a
      # shellcheck disable=SC1090
      . "$env_file"
      set +a
      export COMMUTECOMPASS_CONFIG=${lib.escapeShellArg configPath}
      ${lib.optionalString (cfg.placesDir != null)
        "export COMMUTECOMPASS_PLACES_DIR=${lib.escapeShellArg cfg.placesDir}"}
      exec commutecompass --config ${lib.escapeShellArg configPath} "$@"
    '';
  };

  serviceDefaults = {
    after = [ "network-online.target" ];
    wants = [ "network-online.target" ];
    serviceConfig = {
      Type = "oneshot";
      User = cfg.user;
      Group = cfg.group;
      EnvironmentFile = cfg.environmentFile;
      Environment = [
        "OPENCLAW_TARGET=${cfg.openclaw.target}"
        "OPENCLAW_BIN=${cfg.openclaw.package}/bin/openclaw"
        "OPENCLAW_CHANNEL=${cfg.openclaw.channel}"
      ];
      StateDirectory = stateDirName;
      StateDirectoryMode = "0750";
      # init-db is idempotent (CREATE TABLE IF NOT EXISTS); cheap to run every tick
      ExecStartPre = "${exe} init-db";

      # Hardening — network-only Python app, no caps, no devices
      NoNewPrivileges = true;
      ProtectSystem = "strict";
      ProtectHome = true;
      PrivateTmp = true;
      PrivateDevices = true;
      ProtectKernelTunables = true;
      ProtectKernelModules = true;
      ProtectKernelLogs = true;
      ProtectControlGroups = true;
      ProtectClock = true;
      ProtectHostname = true;
      ProtectProc = "invisible";
      ProcSubset = "pid";
      RestrictAddressFamilies = [ "AF_UNIX" "AF_INET" "AF_INET6" ];
      RestrictNamespaces = true;
      RestrictRealtime = true;
      RestrictSUIDSGID = true;
      LockPersonality = true;
      MemoryDenyWriteExecute = true;
      SystemCallArchitectures = "native";
      SystemCallFilter = [ "@system-service" "~@privileged" "~@resources" ];
      CapabilityBoundingSet = [ "" ];
      AmbientCapabilities = [ "" ];
      UMask = "0077";
      ReadWritePaths = [ cfg.dataDir ];
    };
  };

  # pipefail propagates wrapper failures (openclaw down, target rejected) up
  # to systemd so the unit shows as failed instead of silently dropping the
  # message.
  mkService = subcommand: description:
    let
      wrapper = pkgs.writeShellApplication {
        name = "commutecompass-${lib.replaceStrings [ " " ] [ "-" ] subcommand}";
        text = ''
          set -o pipefail
          ${lib.escapeShellArg "${cfg.package}/bin/commutecompass"} --config ${lib.escapeShellArg configPath} ${lib.escapeShellArgs (lib.splitString " " subcommand)} | ${lib.escapeShellArg sendWrapper}
        '';
      };
    in lib.recursiveUpdate serviceDefaults {
      inherit description;
      serviceConfig.TimeoutStartSec = cfg.jobTimeouts.${subcommand};
      serviceConfig.ExecStart = lib.getExe wrapper;
    };

  # For subcommands that don't emit chat messages and so don't need the
  # openclaw pipe (e.g. `tomorrow` — pushes to HA, logs, no Telegram).
  mkPlainService = subcommand: description:
    lib.recursiveUpdate serviceDefaults {
      inherit description;
      serviceConfig.TimeoutStartSec = cfg.jobTimeouts.${subcommand} or "10min";
      serviceConfig.ExecStart = "${exe} ${subcommand}";
    };
in {
  options.services.commutecompass = {
    enable = lib.mkEnableOption "commutecompass NYC commute orchestrator";

    package = lib.mkOption {
      type = lib.types.package;
      default = pkgs.callPackage ./package.nix { };
      defaultText = lib.literalExpression "pkgs.callPackage ./package.nix { }";
      description = "The commutecompass package.";
    };

    user = lib.mkOption {
      type = lib.types.str;
      default = "commutecompass";
    };

    group = lib.mkOption {
      type = lib.types.str;
      default = "commutecompass";
    };

    createUser = lib.mkOption {
      type = lib.types.bool;
      default = true;
      description = ''
        Whether this module should declare `users.users.${"\${cfg.user}"}`.
        Set false when pointing `user` at a user that already exists (e.g. a
        login user that owns the openclaw state in its home directory).
      '';
    };

    createGroup = lib.mkOption {
      type = lib.types.bool;
      default = true;
      description = ''
        Whether this module should declare `users.groups.${"\${cfg.group}"}`.
        Set false when reusing an existing group such as `users`.
      '';
    };

    configFile = lib.mkOption {
      type = lib.types.path;
      description = "Path to commutecompass config.toml.";
    };

    venuesFile = lib.mkOption {
      type = lib.types.path;
      description = "Path to known_venues.yaml.";
    };

    placesDir = lib.mkOption {
      # A string, never a Nix path: a path literal would copy the notes to the store.
      type = lib.types.nullOr (lib.types.strMatching "/[^\"'\\:%$[:cntrl:]]*[^\"'\\:%$/[:cntrl:]]");
      default = null;
      example = "/home/example/vault/Places";
      description = ''
        Optional folder of Markdown place notes, read before known_venues.yaml.
        Write it as a quoted string. Only the path enters the Nix store.

        The planning services and Today see just this folder, read-only. Its
        parents may be private, but `user` must be able to read the folder and
        the notes themselves. A missing folder does not stop a service. Today
        needs a restart if the folder is created or replaced while it runs;
        edits to notes do not. Overrides `paths.places_dir` in config.toml.

        `commutecompass-skill` reads the original path as the invoking user, who
        needs access to it. A plain `commutecompass` command uses config.toml.
      '';
    };

    environmentFile = lib.mkOption {
      type = lib.types.path;
      description = ''
        Path to env file (e.g. agenix-decrypted secrets).

        Always required:
          GOOGLE_MAPS_API_KEY
          GOOGLE_OAUTH_CLIENT_SECRET
          OPENCODE_GO_TOKEN

        Required only when notify.mode = "telegram" in config.toml (i.e. the
        Python notifier sends to Telegram directly instead of emitting
        delimited stdout for the openclaw wrapper):
          TELEGRAM_BOT_TOKEN
          TELEGRAM_CHAT_ID

        Required only when [home_assistant].enabled = true:
          HOME_ASSISTANT_TOKEN

        May also set any env vars openclaw itself needs (e.g.
        OPENCLAW_CONFIG) — the service sandbox blocks $HOME, so openclaw
        cannot pick up ~/.config/openclaw/ on its own.
      '';
    };

    openclaw = {
      package = lib.mkOption {
        type = lib.types.package;
        description = ''
          Package providing `bin/openclaw`. The morning/poll services pipe
          their delimited stdout through this binary, which delivers each
          message to the configured channel.
        '';
      };

      target = lib.mkOption {
        type = lib.types.str;
        example = "-987654321";
        description = ''
          Delivery target passed as `openclaw message send --target`. For
          Telegram, a numeric chat id (negative for groups/supergroups).

          Rendered into the unit's Environment= and therefore world-readable
          via /nix/store. If the target itself must stay secret, drop this
          option and instead set OPENCLAW_TARGET in environmentFile.
        '';
      };

      channel = lib.mkOption {
        type = lib.types.str;
        default = "telegram";
        description = ''
          Channel name passed as `openclaw message send --channel`. Must
          match a channel registered in your openclaw config.
        '';
      };
    };

    jobTimeouts = lib.genAttrs [ "poll" "morning" "tomorrow" "gtfs-refresh" "alarm publish" ] (job:
      lib.mkOption {
        type = lib.types.str;
        default = if job == "poll" then "2min" else if job == "gtfs-refresh" then "30min" else "10min";
        description = ''
          systemd TimeoutStartSec for the ${job} oneshot job, including init-db.
          Keep application HTTP timeouts below this limit. A timeout terminates
          a hung run so the next timer activation can retry.
        '';
      });

    gtfsRefreshTime = lib.mkOption {
      type = lib.types.str;
      default = "*-*-* 04:30:00 America/New_York";
      description = "systemd OnCalendar expression for the daily static GTFS refresh, before the morning digest. Include an explicit timezone in overrides.";
    };

    morningTime = lib.mkOption {
      type = lib.types.str;
      default = "06:00:00 America/New_York";
      description = ''
        OnCalendar spec for the morning digest timer. Include an explicit
        timezone in overrides (for example America/New_York).

        The TOML key scheduling.morning_run_time is ignored when running under
        systemd; this option is the source of truth.
      '';
    };

    pollInterval = lib.mkOption {
      type = lib.types.str;
      default = "1min";
      description = ''
        OnUnitActiveSec for the poll timer.

        The TOML key scheduling.poll_interval_seconds is ignored when running
        under systemd; this option is the source of truth.
      '';
    };

    pollOnBootSec = lib.mkOption {
      type = lib.types.str;
      default = "1min";
      description = "OnBootSec delay before the first poll fires after boot.";
    };

    tomorrowTime = lib.mkOption {
      type = lib.types.str;
      default = "20:45:00 America/New_York";
      description = ''
        Include an explicit timezone in user-supplied OnCalendar expressions.
        OnCalendar spec for the tomorrow-alarm push timer (pull-model wake
        alarm — see README "Pull-model tomorrow alarm"). Should fire before
        the iOS Shortcuts automation that polls Home Assistant; the default
        20:45 leaves a 15-minute margin for the 21:00 Shortcut.

        A no-op when [home_assistant.tomorrow] is disabled in config.toml.
      '';
    };

    alarm = {
      enable = lib.mkEnableOption "PipeWire wake and nap alarm daemon and publish timer";
      runtimeDir = lib.mkOption {
        type = lib.types.str;
        default = "/run/user/1000";
        description = "XDG_RUNTIME_DIR of the user owning the PipeWire session; set user to that login user.";
      };
      publishTime = lib.mkOption {
        type = lib.types.str;
        default = "*:0/15 America/New_York";
        description = "OnCalendar schedule for alarm publish. Include an explicit timezone in overrides.";
      };
    };

    today = {
      enable = lib.mkEnableOption "the CommuteCompass Today Unix-socket service";
      socketPath = lib.mkOption {
        type = lib.types.str;
        default = "/run/commutecompass/today.sock";
        description = "Today socket in a dedicated /run/<directory> managed by the service.";
      };
      readerGroup = lib.mkOption {
        type = lib.types.nullOr lib.types.str;
        default = null;
        description = ''
          Existing group allowed to connect (socket mode 0660 instead of 0600).
          Use a dedicated group; this does not grant access to the main service's credentials.
          Members can read the schedule and event details. If today.blocks_calendar_id is
          set in config.toml, they can also create events on that one calendar.
        '';
      };
    };

    dataDir = lib.mkOption {
      type = lib.types.path;
      default = "/var/lib/commutecompass";
      description = ''
        State directory, exactly /var/lib/<name> so systemd's StateDirectory=
        can manage ownership and permissions. Name may contain only letters,
        digits, '.', '_' and '-', and must not be '.' or '..'. No nested
        directories, repeated slashes or trailing slash are allowed.
      '';
    };

    skill.users = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [];
      example = [ "tunnel" ];
      description = ''
        Login users that should be able to invoke the OpenClaw skill scripts
        (`skills/commutecompass/scripts/*.sh`) from an interactive shell —
        typically the user that runs the OpenClaw gateway.

        For each user listed, this module:
          - adds them to `services.commutecompass.group` so they can read
            `${configPath}` and `services.commutecompass.environmentFile`;
          - installs a `commutecompass-skill` wrapper in
            `environment.systemPackages` that sources the env file, sets
            `COMMUTECOMPASS_CONFIG=${configPath}`, and execs `commutecompass`.

        Security boundary: every listed user can read the entire service
        environmentFile, not just skill-specific credentials. This grants
        access to all configured API keys and Telegram/Home Assistant tokens.
        Add only users trusted with every service secret.

        The wrapper requires `services.commutecompass.environmentFile` to be
        group-readable (mode 0440 or wider). The default agenix mode `0400`
        is not enough; set `age.secrets.<name>.mode = "0440"` to match.
      '';
    };
  };

  config = lib.mkIf cfg.enable {
    assertions = [{
      assertion = builtins.match "^/var/lib/[A-Za-z0-9._-]+$" cfg.dataDir != null
        && !(builtins.elem (baseNameOf cfg.dataDir) [ "." ".." ]);
      message = "services.commutecompass.dataDir must be /var/lib/<name> with only letters, digits, '.', '_' or '-' in name (not '.' or '..'; got: ${cfg.dataDir})";
    } {
      assertion = cfg.placesDir == null || !(lib.hasPrefix builtins.storeDir cfg.placesDir);
      message = "services.commutecompass.placesDir must be a quoted path outside the Nix store, which is world-readable";
    }] ++ lib.optionals cfg.today.enable [{
      assertion = builtins.match "/run/[A-Za-z0-9_-][A-Za-z0-9._-]*/[A-Za-z0-9_-][A-Za-z0-9._-]*\\.sock" cfg.today.socketPath != null
        && builtins.stringLength cfg.today.socketPath < 104;
      message = "services.commutecompass.today.socketPath must be a short /run/<dedicated-directory>/<name>.sock path";
    } {
      assertion = cfg.today.readerGroup == null
        || builtins.match "[A-Za-z_][A-Za-z0-9_-]*" cfg.today.readerGroup != null;
      message = "services.commutecompass.today.readerGroup must be an existing Unix group name";
    }];

    # Expose the CLI system-wide so admins can run `commutecompass morning`,
    # `commutecompass send-test`, etc. from any shell. The CLI's --config
    # default is /etc/commutecompass/config.toml — same path environment.etc
    # below writes to — so no extra wrapping is needed.
    #
    # When skill.users is set, also ship the commutecompass-skill wrapper that
    # OpenClaw skill scripts call (it sources the env file the systemd units
    # otherwise inject via EnvironmentFile=).
    environment.systemPackages =
      [ cfg.package ] ++ lib.optional (cfg.skill.users != []) skillWrapper;

    users.users = lib.mkIf cfg.createUser {
      ${cfg.user} = {
        isSystemUser = true;
        group = cfg.group;
      };
    };
    users.groups = lib.mkMerge [
      (lib.mkIf cfg.createGroup { ${cfg.group} = {}; })
      (lib.mkIf (cfg.skill.users != []) {
        ${cfg.group}.members = cfg.skill.users;
      })
    ];

    environment.etc."commutecompass/config.toml" = {
      source = cfg.configFile;
      user = cfg.user;
      group = cfg.group;
      mode = "0640";
    };
    environment.etc."commutecompass/known_venues.yaml" = {
      source = cfg.venuesFile;
      user = cfg.user;
      group = cfg.group;
      mode = "0640";
    };

    # /etc/commutecompass/ itself; environment.etc only manages the files inside.
    # The z lines also chown pre-existing dirs from earlier (mis-)deploys.
    systemd.tmpfiles.rules = [
      "d /etc/commutecompass 0750 ${cfg.user} ${cfg.group} -"
      "z /etc/commutecompass 0750 ${cfg.user} ${cfg.group} -"
      "z ${cfg.dataDir}      0750 ${cfg.user} ${cfg.group} -"
    ];

    systemd.services."commutecompass-gtfs-refresh" = mkPlainService "gtfs-refresh" "commutecompass static GTFS refresh";
    systemd.services."commutecompass-morning"  = withPlaces (mkService      "morning"  "commutecompass morning digest");
    systemd.services."commutecompass-poll"     = withPlaces (mkService      "poll"     "commutecompass poll tick");
    systemd.services."commutecompass-tomorrow" = withPlaces (mkPlainService "tomorrow" "commutecompass tomorrow-alarm push");

    systemd.services."commutecompass-today" = lib.mkIf cfg.today.enable {
      description = "CommuteCompass Today service";
      wantedBy = [ "multi-user.target" ];
      inherit (serviceDefaults) after wants;
      serviceConfig = todayService // placesBind // lib.optionalAttrs (placesEnv != []) {
        Environment = placesEnv;
      } // {
        Type = "simple";
        ExecStart = lib.escapeShellArgs ([ "${cfg.package}/bin/commutecompass-today"
          "--config" configPath "--socket-path" cfg.today.socketPath
        ] ++ lib.optionals (cfg.today.readerGroup != null) [ "--reader-group" cfg.today.readerGroup ]);
        Group = if cfg.today.readerGroup == null then cfg.group else cfg.today.readerGroup;
        SupplementaryGroups = [ cfg.group ];
        RuntimeDirectory = todayRunName;
        RuntimeDirectoryMode = if cfg.today.readerGroup == null then "0700" else "0710";
        Restart = "on-failure";
        RestartSec = "5s";
        TimeoutStopSec = "5s";
        MemoryMax = "512M";
        TasksMax = 32;
      };
    };

    systemd.services."commutecompass-alarm" = lib.mkIf cfg.alarm.enable (
      lib.recursiveUpdate (mkPlainService "alarm daemon" "commutecompass PipeWire alarm daemon") {
        wantedBy = [ "multi-user.target" ];
        path = [ pkgs.pipewire pkgs.wireplumber pkgs.hypridle ];
        serviceConfig = {
          Type = "simple";
          Restart = "always";
          RestartSec = "5s";
          Environment = serviceDefaults.serviceConfig.Environment ++ [
            "XDG_RUNTIME_DIR=${cfg.alarm.runtimeDir}"
          ];
          # ProtectHome=yes also hides /run/user, including PipeWire's socket.
          # Keep homes read-only, but allow this user's runtime socket through.
          ProtectHome = "read-only";
          ReadWritePaths = serviceDefaults.serviceConfig.ReadWritePaths ++ [ cfg.alarm.runtimeDir ];
        };
      }
    );
    systemd.services."commutecompass-alarm-publish" = lib.mkIf cfg.alarm.enable (
      # Operational fallback/conflict warnings use the normal notifier framing.
      withPlaces (mkService "alarm publish" "commutecompass publish wake alarm")
    );
    systemd.timers."commutecompass-alarm-publish" = lib.mkIf cfg.alarm.enable {
      description = "Publish commutecompass wake alarm periodically";
      wantedBy = [ "timers.target" ];
      timerConfig = {
        OnCalendar = cfg.alarm.publishTime;
        Persistent = true;
      };
    };
    systemd.timers."commutecompass-gtfs-refresh" = {
      description = "Daily static GTFS refresh timer";
      wantedBy = [ "timers.target" ];
      timerConfig = {
        OnCalendar = cfg.gtfsRefreshTime;
        Persistent = true;
      };
    };

    systemd.timers."commutecompass-morning" = {
      description = "Daily morning digest timer";
      wantedBy = [ "timers.target" ];
      timerConfig = {
        OnCalendar = cfg.morningTime;
        Persistent = true;
      };
    };

    systemd.timers."commutecompass-poll" = {
      description = "Poll timer";
      wantedBy = [ "timers.target" ];
      timerConfig = {
        OnBootSec = cfg.pollOnBootSec;
        OnUnitActiveSec = cfg.pollInterval;
      };
    };

    systemd.timers."commutecompass-tomorrow" = {
      description = "Evening tomorrow-alarm push timer";
      wantedBy = [ "timers.target" ];
      timerConfig = {
        OnCalendar = cfg.tomorrowTime;
        # Persistent so a missed evening run (host down at 20:45) fires on
        # next boot. Still useful if the user wakes up the machine later that
        # evening — the alarm will be ready before the Shortcut polls at 21:00.
        Persistent = true;
      };
    };
  };
}
