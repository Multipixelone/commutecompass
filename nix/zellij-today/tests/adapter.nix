{ pkgs }:
let
  fakeToday = pkgs.writeShellScriptBin "today" ''
    if [ "$#" -ne 1 ] || [ "$1" != --compact ]; then
      exit 91
    fi
    if IFS= read -r line; then
      exit 92
    fi
    case "$TODAY_TEST_MODE" in
      ready)
        printf '%s\n' '42m · prep 16:30'
        echo 'diagnostic, not badge text' >&2
        ;;
      empty) ;;
      fail)
        echo 'diagnostic, not badge text' >&2
        exit 42
        ;;
      hung)
        trap "" TERM
        # Self-bounding even if the adapter stops enforcing its kill grace.
        exec ${pkgs.coreutils}/bin/sleep 8
        ;;
      *) exit 93 ;;
    esac
  '';
  inherit (import ../default.nix {
    inherit pkgs;
    today = fakeToday;
    # The independent adapter check must not need the plugin build.
    zjstatus = throw "adapter must not depend on the plugin";
  }) adapter;
in
pkgs.runCommand "zellij-today-adapter-test" { } ''
  run() {
    TODAY_TEST_MODE="$1" ${adapter}/bin/zellij-today <stdin >stdout 2>stderr
  }

  printf '%s\n' 'caller input must not be inherited' >stdin
  run ready
  printf '%s\n' '42m · prep 16:30' >expected
  cmp expected stdout
  test ! -s stderr

  run empty
  test ! -s stdout
  test ! -s stderr

  status=0
  run fail || status=$?
  test "$status" -eq 42
  test ! -s stdout
  test ! -s stderr

  status=0
  run hung || status=$?
  # GNU timeout returns 128 + SIGKILL when the child ignores SIGTERM.
  test "$status" -eq 137
  test ! -s stdout

  touch "$out"
''
