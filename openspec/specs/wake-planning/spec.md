# Wake Planning Specification

## Purpose

Define how CommuteCompass chooses the next wake from calendar plans, the configured fallback and one-shot manual intent, and how it publishes that choice to Home Assistant (HA). Ringing, snoozing and dismissal are specified in `alarm-control`.

## Requirements

### Requirement: Planning days and elapsed time
The planner SHALL assign an event by its start to the half-open `America/New_York` planning day [04:00, next 04:00). It SHALL choose among wakes by civil morning, and SHALL compare instants and subtract leads in elapsed UTC time. Moving a first ring across midnight or 04:00 SHALL NOT change which day owns the event or fallback.

#### Scenario: Fallback clock is before the boundary
- **WHEN** the configured fallback is 03:30
- **THEN** the planning day beginning at 04:00 uses 03:30 on the following civil date
- **AND** that fallback competes with calendar wakes for that same civil morning, including events starting at or after 04:00

#### Scenario: Early event belongs to the preceding planning day
- **WHEN** a future event starts at 03:00 and the previous planning day's fallback has elapsed
- **THEN** the event is owned by the preceding planning day
- **THEN** its wake remains eligible for the upcoming civil morning

#### Scenario: Window crosses a daylight-saving transition
- **WHEN** a wake window spans a skipped or repeated local hour
- **THEN** the first ring precedes the final deadline by the configured number of elapsed minutes

#### Scenario: Multi-day event overlaps later days
- **WHEN** the calendar returns an already-started event for a later planning day
- **THEN** that event does not anchor or block the later day's wake

### Requirement: Automatic wake geometry
With the wake window enabled, the planner SHALL derive a calendar final deadline from a healthy plan's buffered `leave_at`, or a fallback final deadline from `alarm.fallback_time`. It SHALL subtract `prep_advance_minutes` once to obtain the published final, then subtract `first_alarm_lead_minutes` to obtain the first ring. Route departure time SHALL NOT anchor the window.

#### Scenario: Calendar window
- **WHEN** a healthy plan has a `leave_at`
- **THEN** the published final is `leave_at` minus the shared advance
- **THEN** the first ring is that final minus the first-alarm lead

#### Scenario: Empty day
- **WHEN** planning succeeds and no event supplies an earlier wake
- **THEN** the fallback time is the base final deadline, not the first ring

#### Scenario: Calendar and fallback windows compete
- **WHEN** both windows exist for one civil morning
- **THEN** the window with the earlier effective final is selected

#### Scenario: Plan without a leave time
- **WHEN** a healthy plan has `prep_at` but no `leave_at`
- **THEN** its wake is `prep_at` minus `wake_lead_minutes`, with no window deadline or shared advance

#### Scenario: Window disabled
- **WHEN** the wake window is disabled
- **THEN** the wake is the earlier of the first prep time minus `wake_lead_minutes` and the fallback time
- **THEN** no window deadline or shared advance applies

### Requirement: Selection of the next future wake
The planner SHALL evaluate the current and next planning days and select a future automatic first ring or a still-live manual deadline, subject to calendar conflicts. It SHALL search a third day only when neither yields an automatic or manual candidate. An elapsed first wake SHALL NOT cause a second automatic wake for the same civil morning.

#### Scenario: Manual window already open
- **WHEN** the selected manual first ring has passed but its final deadline is still ahead
- **THEN** republishing keeps the original first ring and final rather than rolling to another day

#### Scenario: Today's wake has passed
- **WHEN** today's first wake has elapsed and a later event remains today
- **THEN** the next civil morning's wake is selected
- **THEN** the remaining event can still supply the nap cap

#### Scenario: Published early wake has rung
- **WHEN** a published automatic wake before 04:00 has elapsed and planning restarts later that morning
- **THEN** no second automatic wake is selected for that morning

### Requirement: Recalculated prep times
When planning a calendar window, the planner SHALL apply the stored manual prep shift once to the new prep time only for the same calendar ID, event ID and start instant. This shift SHALL NOT move `leave_at` or the wake window derived from it. It is distinct from `alarm.window.prep_advance_minutes`.

#### Scenario: Adjusted prep-only event
- **WHEN** a virtual appointment still starts at 12:00, fresh planning gives 11:45 prep and the saved shift is ten minutes earlier
- **THEN** 11:35 is the prep time used for the Shortcut and for computing a prep-based wake
- **AND** moving the appointment to 13:00 with the same ID and prep interval gives 12:45, not 12:35

### Requirement: Nap cap publication
For a fresh computation the planner SHALL publish as `next_prep_at` the earliest effective first-alarm time among healthy plans with a future `prep_at`, excluding the shared advance. Consumers SHALL NOT subtract a wake lead again.

#### Scenario: Future prep but elapsed cap
- **WHEN** prep is still ahead but the corresponding unadvanced first ring has passed
- **THEN** the cap can already be due even though that first ring is not a future automatic wake

#### Scenario: Shared advance is configured
- **WHEN** a calendar window uses a nonzero shared advance
- **THEN** its wake and final move earlier while `next_prep_at` stays unchanged

#### Scenario: Only the fallback applies
- **WHEN** no eligible plan exists
- **THEN** the published nap cap is empty

### Requirement: Manual deadline selection
A manual wake SHALL be a single-use final deadline that receives no shared advance. It SHALL replace the fallback for its civil date. A live, strictly earlier calendar final on that date SHALL win unless the intent is forced, and the conflict SHALL be reported. Manual intent, forced or not, SHALL NOT remove an automatic wake for an earlier civil morning.

#### Scenario: Earlier calendar final without force
- **WHEN** the calendar's effective final precedes the manual deadline on the same civil date
- **THEN** the calendar window is selected with a conflict warning and no manual snooze budget

#### Scenario: Earlier calendar final with force
- **WHEN** the same conflict exists and the manual intent is forced
- **THEN** the manual deadline is selected and the warning remains

#### Scenario: Counted manual wake
- **WHEN** a manual wake specifies N snoozes from 0 through 12
- **THEN** the first ring is exactly N × 600 seconds before the requested final
- **THEN** the global first-alarm lead, final lead and snooze interval do not affect that geometry

#### Scenario: Count omitted
- **WHEN** a manual wake has no snooze count
- **THEN** its first ring uses the configured first-alarm lead

#### Scenario: Manual deadline expires
- **WHEN** a non-dry-run publication loads an intent whose deadline is not in the future
- **THEN** the intent is retired and ordinary selection resumes

### Requirement: Partial wake protection
A failed day fetch or an incomplete future plan SHALL NOT discard usable candidates from the same or another fetched day. The planner SHALL continue normal civil-morning and manual selection and attach a degraded-planning warning without raw provider or event details. When current calendar evidence and a valid retained publication compete, it SHALL protect the earlier automatic first ring and the nap cap independently, subject to manual conflict rules.

#### Scenario: Later event has an unresolved location
- **WHEN** a healthy commute has 08:00 leave, 15 minutes of shared advance and a 60-minute first lead, but a later event is unresolved
- **THEN** absent an earlier wake or manual override, the planner selects 06:45 first ring, 07:45 final and 07:00 nap cap, even with a later retained fallback
- **AND** the warning identifies `location_unresolved`

#### Scenario: Retained and fresh timings differ
- **WHEN** an eligible retained automatic first ring precedes the fresh one, but the fresh cap is earlier
- **THEN** the retained wake and final stay together without another advance, and the fresh cap and event label are used
- **AND** in the reverse case the fresh wake wins and an earlier still-future retained cap supplies its own label

#### Scenario: Forced manual deadline with partial evidence
- **WHEN** an earlier healthy calendar final conflicts with a forced manual deadline on the same civil date and another event fails planning
- **THEN** the manual window wins, the calendar can still supply the nap cap and the warning reports the conflict

#### Scenario: Only an ordinary fallback wins
- **WHEN** planning is degraded, no manual intent is selected and the ordinary fallback wins
- **THEN** that fallback and the fresh cap remain candidates only if a calendar first wake would still be eligible without fallback on that or a later civil morning
- **AND** future prep with only an elapsed first wake is not sufficient

### Requirement: Recovery from incomplete planning
If no usable fresh calendar choice remains, the planner SHALL NOT treat a failure as a verified empty day. It SHALL preserve an eligible retained publication or usable manual deadline under the manual conflict rules, otherwise compute a safety fallback, and report the degraded result.

#### Scenario: Retained wake is valid
- **WHEN** planning fails completely and the last successful publication is valid, still ahead and not displaced by manual intent
- **THEN** its effective wake and final are retained without another advance

#### Scenario: No retained or manual wake is usable
- **WHEN** recovery has neither a usable calendar wake nor a retained or manual choice
- **THEN** the next planning day's fallback is used, except that a still-future fallback set before 04:00 keeps its upcoming civil occurrence
- **AND** a civil morning already recorded as elapsed is skipped

#### Scenario: Manual intent was cleared
- **WHEN** the last publication depended on manual intent that has since been cleared, replaced or expired
- **THEN** that publication is not retained

#### Scenario: First run after upgrade
- **WHEN** a live publication has no travel generation or local publication history and the degraded calendar or fallback result has no manual binding
- **THEN** a valid future HA wake can be retained, with the same independent timing comparison if fresh calendar evidence remains
- **AND** an explicit counted policy found there is not adopted without matching local intent

#### Scenario: Location incident repeats
- **WHEN** unresolved locations are the only cause and neither the blockers nor the effective timing has materially changed
- **THEN** a delivered notification is not repeated
- **THEN** failed delivery is limited to three attempts spaced at least 60 seconds apart

### Requirement: Publication boundary
CommuteCompass SHALL publish wake, final and nap-cap values through the configured HA script, and SHALL use only the selected schedule contract. HA SHALL remain responsible for helper storage, nap scheduling, skip handling, wake-light scheduling and phone automation. A failed publication SHALL NOT replace the last successful publication.

#### Scenario: Legacy publication at home
- **WHEN** the legacy script call returns HTTP 2xx and no travel rearm is pending
- **THEN** publication is recorded as successful without helper readback

#### Scenario: Version 1 publication
- **WHEN** the `v1` contract is selected
- **THEN** success requires the schedule helper to contain the exact canonical snapshot
- **THEN** at most two attempts reuse the same identity and body, with no legacy fallback

#### Scenario: Response lost after commit
- **WHEN** a `v1` call reports failure but exact readback succeeds
- **THEN** publication succeeds

#### Scenario: Dry run
- **WHEN** publication is requested as a dry run
- **THEN** live planning state, the OAuth token file and HA are not changed
- **THEN** calendar and routing providers can still be contacted

### Requirement: Publication refresh
While alarms are enabled and the poll's original planning day has not ended, `poll` SHALL request publication when none has succeeded, at least 15 elapsed minutes have passed since the last success, or the earliest non-errored prep instant differs before and after alert and location replanning. Background publication failure SHALL NOT fail the calling job.

#### Scenario: Poll crosses 04:00
- **WHEN** the live clock has reached the end of the original planning day by the publication check
- **THEN** poll skips this refresh rather than combining the previous day's trigger with the new day's clock

#### Scenario: Refresh becomes due
- **WHEN** 15 minutes have elapsed since the last successful publication
- **THEN** `poll` requests publication

#### Scenario: Recent publication
- **WHEN** 14 minutes have elapsed and the earliest prep time is unchanged
- **THEN** `poll` does not request publication

### Requirement: Tomorrow Shortcut target
The `tomorrow` job SHALL select the earliest `prep_at` across the remaining early starts of the upcoming civil morning and the next planning day. With the Shortcut enabled and HA configured, a live run SHALL send that time as `alarm_at` only if it is still future at the push check. Incomplete evidence SHALL leave the existing Shortcut target unchanged. The job SHALL NOT replace stored plans or pings.

#### Scenario: Event before 04:00
- **WHEN** the evening job finds events on both sides of the coming 04:00 boundary
- **THEN** both are considered and the earliest prep is sent

#### Scenario: Calendar coverage is incomplete or conflicting
- **WHEN** a required fetch fails or the same occurrence has conflicting versions
- **THEN** this job neither updates the Shortcut target nor republishes the wake

#### Scenario: One plan fails
- **WHEN** calendar coverage is complete but a candidate plan is incomplete
- **THEN** the Shortcut target is not updated
- **AND** enabled wake publication still considers healthy candidates, including a prep-only wake without a final, and reports the failure

#### Scenario: No target to send
- **WHEN** there are no events or the earliest prep has elapsed
- **THEN** no Shortcut update is sent

### Requirement: Travel suppression and rearm
Wake publication SHALL be withheld while travel mode is active or its state is unreadable. Returning home SHALL leave wakes disarmed until a newly computed, non-retained wake is published and confirmed by HA readback.

#### Scenario: Travel begins during planning
- **WHEN** the travel generation changes after computation starts
- **THEN** the computed wake is not published

#### Scenario: Legacy rearm
- **WHEN** rearm is pending and the legacy script returns HTTP success
- **THEN** wakes rearm only if the UTC wake, nap-cap and applicable final helpers and the manual policy match the publication

#### Scenario: Fallback after return
- **WHEN** calendar planning fails after return but a newly computed fallback is published and confirmed
- **THEN** wakes can rearm without reusing a pre-travel publication

#### Scenario: Older publication finishes late
- **WHEN** a publication from an earlier travel generation attempts to rearm
- **THEN** the current rearm state remains pending

#### Scenario: Overdue reminders on return
- **WHEN** travel mode is cleared
- **THEN** overdue pings are consumed without sending and future pings remain
- **THEN** travel mode stays active if that cleanup fails

## Evidence

Test names below were inspected, not executed for this baseline. HA behavior is represented by mocks and the documented contract; this is not evidence of a deployed integration.

- Sources: `src/commutecompass/alarm.py`, `src/commutecompass/alarm_contract.py`, `src/commutecompass/alarm_state.py`, `src/commutecompass/travel.py`, `src/commutecompass/timeutil.py`, `src/commutecompass/config.py`, `src/commutecompass/ha_client.py`, `src/commutecompass/jobs/tomorrow.py`, `src/commutecompass/jobs/poll.py`
- Geometry and selection: `tests/test_alarm.py` (`test_window_wake_is_leave_deadline_minus_first_lead`, `test_departure_without_leave_deadline_keeps_prep_wake`, `test_event_after_noon_caps_at_fallback`, `test_window_wake_across_dst_fall_back`, `test_passed_wake_rolls_to_tomorrow`, `test_elapsed_early_tomorrow_wake_searches_third_day`); `tests/test_alarm_calendar_advance.py` (`test_fixed_plan_advances_whole_window_but_not_route_or_nap_cap`, `test_calendar_fallback_selection_compares_effective_finals`, `test_retained_effective_deadline_is_not_advanced_twice`)
- Manual selection: `tests/test_alarm_manual.py` (`test_earlier_calendar_deadline_wins_unless_forced`, `test_future_manual_does_not_skip_earlier_day`, `test_manual_active_window_survives_republish_then_expires`, `test_cleared_manual_publication_is_not_retained`); `tests/test_manual_snooze_count.py` (`test_explicit_count_sets_exact_first_ring_not_global_lead`, `test_explicit_budget_belongs_only_to_manual_winner`)
- Recovery: `tests/test_alarm_recovery.py` (`test_evening_keeps_early_calendar_wake_after_its_logical_day_fallback`, `test_elapsed_0300_wake_does_not_rearm_same_morning_after_restart`, `test_multiday_overlap_does_not_reanchor_on_each_day`, `test_retains_future_success_on_error_and_persists_only_success`, `test_initial_upgrade_preserves_future_live_wake`, `test_same_location_incident_warns_once_across_job_publishers`, `test_failed_location_warning_retries_are_bounded`, `test_default_dry_run_isolates_provider_writes`)
- Publication: `tests/test_alarm.py` (`test_legacy_default_publish_keeps_script_and_clears_manual_policy`, `test_v1_call_success_without_exact_readback_raises`, `test_v1_retry_reuses_identity_and_body`, `test_v1_lost_response_with_visible_commit_succeeds`, `test_poll_publishes_periodically`)
- Partial evidence: `src/commutecompass/alarm.py` (`_day_candidates`, `_compute_wake`, `_protect_earliest`, `compute_wake`, `_retain_live_on_upgrade`); `tests/test_alarm_recovery.py` (`test_later_unresolved_event_preserves_early_departure_and_nap_cap`, `test_incomplete_plan_has_only_fixed_cause`, `test_historical_uncertainty_and_elapsed_imminent_leave_are_not_degraded`); `tests/test_alarm.py` (`test_future_prep_cap_can_be_already_due`, `test_partial_planning_publishes_warned_next_day_safety_fallback`); `tests/test_alarm_manual.py` (`test_degraded_planning_retains_earlier_same_day_calendar_unless_forced`)
- Prep inheritance: `src/commutecompass/models.py` (`Plan.same_occurrence`, `Plan.inherit_manual_prep`), `src/commutecompass/jobs/tomorrow.py` (`plan_window`); `tests/test_plan_reminder_consistency.py` (`test_plan_window_inherits_adjustment_only_for_same_start`)
- Shortcut and boundary: `tests/test_jobs_tomorrow.py` (`test_fetch_window_is_next_logical_day`, `test_legacy_shortcut_preserves_early_civil_morning_prep`, `test_partial_calendar_failure_does_not_publish`, `test_partial_plan_failure_skips_prep_push_but_preserves_prep_only_wake`, `test_conflicting_occurrence_across_windows_does_not_publish`, `test_morning_pings_not_touched`); `tests/test_scheduling_coverage.py` (`test_shortcut_incomplete_page_cannot_authorize_later_replacement`); `tests/test_alarm.py` (`test_early_fallback_does_not_mask_cross_boundary_commute`)
- Travel: `tests/test_alarm_travel.py` (`test_publish_fails_closed_on_unreadable_travel_state`, `test_pretravel_wake_is_never_retained_after_return`, `test_legacy_rearm_requires_authoritative_helper_readback`, `test_v1_rearm_follows_exact_schedule_readback`); `tests/test_travel.py` (`test_travel_set_during_computation_withholds_publication`, `test_stale_generation_cannot_clear_pending_rearm`, `test_clear_consumes_due_pings_but_keeps_future_ones`, `test_failed_overdue_sweep_leaves_travel_on`)
- Contract documentation: `docs/alarm-design.md`, `docs/alarm-ha-contract.md`, `README.md`. The design uses 04:00. Its general retention rule does not detail partial results: the earlier healthy wake can beat a later retained publication. Independent selection when the earlier cap and wake come from different results, and the poll cutoff at 04:00, are based on source inspection.
