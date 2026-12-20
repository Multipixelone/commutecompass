use super::*;
use std::time::Duration;

const ADAPTER: &str = "/fixture/bin/zellij-today";
const COMPACT_LINE: &str = "42m · prep 16:30";
const COLS: usize = 40;

// On a native Cargo test target, Zellij's host command shim is a no-op.
fn load(entries: &[(&str, &str)]) -> State {
    let mut plugin = State::default();
    plugin.load(
        entries
            .iter()
            .map(|&(key, value)| (key.to_owned(), value.to_owned()))
            .collect(),
    );
    plugin.update(Event::PermissionRequestResult(PermissionStatus::Granted));
    plugin.state.cols = COLS;
    plugin
}

fn render(plugin: &mut State) -> String {
    plugin
        .module_config
        .render_bar(plugin.state.clone(), plugin.widget_map.clone())
}

fn launch(command: &mut TodayCommand, now: Instant) -> BTreeMap<String, String> {
    let mut result = None;
    assert!(!command.poll(now, |executable, context| {
        assert_eq!(executable, ADAPTER);
        result = Some(context);
    }));
    result.expect("poll should launch the adapter with a result context")
}

fn result_event(
    context: BTreeMap<String, String>,
    status: Option<i32>,
    stdout: &[u8],
) -> Event {
    Event::RunCommandResult(status, stdout.to_vec(), Vec::new(), context)
}

// The result event handler hardcodes Instant::now(). Use the scheduler's
// explicit clock to produce deterministic completions, but call the real
// output setter so failure to invalidate the rendered cache still fails.
fn finish(
    plugin: &mut State,
    at: Instant,
    context: &BTreeMap<String, String>,
    status: Option<i32>,
    stdout: &[u8],
) {
    let output = plugin
        .today
        .as_mut()
        .unwrap()
        .complete(at, &context[TODAY_GENERATION_KEY], status, stdout)
        .expect("an on-time current result must be accepted, even when hiding the badge");
    plugin.set_today_output(output);
}

#[test]
fn empty_success_removes_the_entire_styled_badge() {
    let surrounding_bar = [
        ("format_left", "L"),
        ("format_right", "R"),
        ("format_space", "#[bg=blue]"),
    ];
    let without_badge = render(&mut load(&surrounding_bar));
    let mut config = surrounding_bar.to_vec();
    config.extend([
        ("format_center", "#[bold]{today}"),
        ("today_format", "Trip #[fg=red]{output}"),
        ("today_command", ADAPTER),
    ]);
    let mut plugin = load(&config);
    assert_eq!(render(&mut plugin), without_badge);

    let start = Instant::now();
    let at = |seconds| start + Duration::from_secs(seconds);
    let first = launch(plugin.today.as_mut().unwrap(), at(0));
    let stdout = format!("{COMPACT_LINE}\n");
    finish(&mut plugin, at(1), &first, Some(0), stdout.as_bytes());
    let visible = render(&mut plugin);
    assert!(console::strip_ansi_codes(&visible).contains(&format!("Trip {COMPACT_LINE}")));
    assert!(visible.contains(&format!("\x1b[31m{COMPACT_LINE}\x1b[0m")));

    let next = launch(plugin.today.as_mut().unwrap(), at(15));
    finish(&mut plugin, at(16), &next, Some(0), b"");
    // Stripping ANSI here would miss resets from a styled but nonempty center.
    assert_eq!(render(&mut plugin), without_badge);
}

#[test]
fn failed_or_invalid_result_hides_previous_plain_badge() {
    for (reason, status, stdout) in [
        ("nonzero exit", Some(42), &b"partial stdout"[..]),
        ("missing exit code", None, &b"partial stdout"[..]),
        ("invalid UTF-8", Some(0), &b"\xff\n"[..]),
        ("multiple lines", Some(0), &b"first\nsecond\n"[..]),
        ("terminal escapes", Some(0), &b"\x1b[31mtext\n"[..]),
    ] {
        let mut plugin = load(&[("format_left", "{today}"), ("today_command", ADAPTER)]);
        let start = Instant::now();
        let at = |seconds| start + Duration::from_secs(seconds);
        let first = launch(plugin.today.as_mut().unwrap(), at(0));
        finish(&mut plugin, at(1), &first, Some(0), COMPACT_LINE.as_bytes());
        assert_eq!(render(&mut plugin).trim_end(), COMPACT_LINE);

        let next = launch(plugin.today.as_mut().unwrap(), at(15));
        finish(&mut plugin, at(16), &next, status, stdout);
        assert_eq!(render(&mut plugin), " ".repeat(COLS), "{reason}");
    }
}

#[test]
fn timer_removes_a_visible_badge_when_the_next_result_never_arrives() {
    let mut plugin = load(&[("format_left", "{today}"), ("today_command", ADAPTER)]);
    // Backdate both launches so the second one has certainly expired by the
    // time the real event handler reads its clock, without having to sleep.
    let start = Instant::now() - Duration::from_secs(30);
    let at = |seconds| start + Duration::from_secs(seconds);
    let first = launch(plugin.today.as_mut().unwrap(), at(0));
    finish(&mut plugin, at(1), &first, Some(0), COMPACT_LINE.as_bytes());
    let late = launch(plugin.today.as_mut().unwrap(), at(15));
    assert_eq!(render(&mut plugin).trim_end(), COMPACT_LINE);

    assert!(!plugin.update(result_event(late.clone(), Some(0), b"already expired")));
    assert!(plugin.update(Event::Timer(1.0)));
    assert!(!plugin.update(result_event(late, Some(0), b"do not resurrect")));
    assert_eq!(render(&mut plugin), " ".repeat(COLS));
}

#[test]
fn late_or_replayed_result_cannot_take_the_current_generations_slot() {
    let config = BTreeMap::from([("today_command".to_owned(), ADAPTER.to_owned())]);
    let mut command = TodayCommand::new(&config).unwrap();
    let start = Instant::now();
    let at = |seconds| start + Duration::from_secs(seconds);
    let unexpected_launch = |_: &str, _: BTreeMap<String, String>| panic!("polled too soon");

    let old = launch(&mut command, at(0));
    let old = &old[TODAY_GENERATION_KEY];
    assert!(!command.poll(at(1), unexpected_launch));
    assert_eq!(command.complete(at(5), old, Some(0), b"late"), None);
    assert!(command.poll(at(5), unexpected_launch));
    assert!(!command.poll(at(10), unexpected_launch));

    let current = launch(&mut command, at(15));
    let current = &current[TODAY_GENERATION_KEY];
    assert_ne!(old, current);
    assert_eq!(command.complete(at(16), old, Some(0), b"older"), None);
    assert_eq!(
        command.complete(at(16), current, Some(0), b"current"),
        Some("current".to_owned())
    );
    assert_eq!(command.complete(at(17), current, Some(0), b"replay"), None);
    assert!(!command.poll(at(18), unexpected_launch));
}

#[test]
fn absent_or_relative_command_is_inert_and_a_command_alone_does_not_opt_in() {
    for path in [None, Some("zellij-today")] {
        let mut config = vec![("format_center", "#[bold]{today}")];
        config.extend(path.map(|path| ("today_command", path)));
        let mut plugin = load(&config);
        assert!(plugin.today.is_none(), "configured command: {path:?}");
        assert_eq!(render(&mut plugin), " ".repeat(COLS));
    }

    let plugin = load(&[("format_left", "L"), ("today_command", ADAPTER)]);
    assert!(plugin.today.is_none(), "command alone enabled polling");
}
