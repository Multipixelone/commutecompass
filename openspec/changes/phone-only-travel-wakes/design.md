# Design

## Context

The home publisher refuses travel (`alarm.py`), the daemon masks home wake inputs away (`alarm_daemon.py`), and `wake_delivery.py` requires home for both instructions and commands. Removing those checks alone would expose old home times. Today is not wake authority.

## Goals / Non-Goals

Keep one master, one authoritative plan and existing phone grants. Do not infer travel from location, change nap behavior, activate NYC routes, alter Clock or add another phone protocol. Manual wake commands stay available during confirmed travel, with the deadline interpreted in the destination zone and delivered phone-only; their selection semantics (earlier wake wins, `--force`, explicit budget) are unchanged.

## Decisions

- Use the travel file's zone and generation. Keep destination candidates separate from HA home helpers and home history. Use calendar-only commitments like travel Today, existing no-departure wake lead and destination fallback policy. Preserve absolute event times and perform elapsed arithmetic in UTC. Trigger planning on travel transitions and recurring publication opportunities; do not rely on NYC morning or poll timers.
- Persist a private, generation-bound destination plan atomically. Recheck travel state before publication and consumption. Scope the existing wake ledger to the current generation; withdraw obsolete sessions explicitly. Preserve revision high-water, one-tap budgets, completion and duplicate-command history across restarts. Never send the destination or calendar details over wake v1.
- The daemon owns a silent destination session independent of desktop playback. Use the same registration, conditional action and final rules without player calls, desktop activity dismissal, HA home wake signals or automatic desktop audio timeouts. Preserve fresh away status to suppress home automations. Explicit master-off overrides travel; unknown input is not authority to arm or a confirmed dismissal. Return requires fresh home readback, never retained home data.

## Risks / Trade-offs

Offline phones can keep old registrations until a verified pull. Compare inventory after changing zones or disabling alarms. A stale HA status can leave independent home automations active; validate suppression separately. Calendar-only events without a departure use the existing single-ring rule, not an invented commute window.

## Migration Plan

Validate synthetic sessions before updating the infra pin. Verify runtime grants, gateway compatibility and HA suppression before enabling delivery. Keep the master off during setup and preserve Clock. Roll back by verifying the backup, withdrawing paired delivery, confirming phone cleanup and reverting the activation; do not delete session history.
