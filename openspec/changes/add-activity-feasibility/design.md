## Context

today/projection.py ends gaps at prep. Filtering gaps alone cannot price a different onward journey.

## Goals / Non-Goals

Assess one requested itinerary, not the globally best route. No reservation, auto-shortening or calendar mutation.

## Decisions

Use a bounded private companion assessment request with opaque place and commitment references, exact bounds, evidence version, earliest start, mode and explicit activity, transition and prep costs. Evaluate prepared evidence only. Round trips must finish before verified adjusted prep. Direct mode substitutes the onward leg, preserves required work prep and arrival buffers and checks all other commitments. Do not assume an origin.

Calculate elapsed UTC costs including waits; grade the remaining margin internally. Return only grade, reasons, component durations and evidence validity. Use fresh Today evidence for now and separately versioned outlook evidence for future requests, never a disconnected plan alone.

## Risks / Trade-offs

[False precision] → missing legs or unverified policy mean unknown. [Race] → check revision again before responding.

## Migration Plan

Start with fixtures for both modes; enable future requests only with #1. Disable assessment independently of blocks.

## Policy decisions

Use the upper bound of each explicit range for the entire assessment, including route timing. A fixed duration is a range with equal endpoints. State the assumption (for example, “planning for 45 minutes”), never the leftover margin. Tight is a warning. Never silently shorten a task. Editable recurring presets are future work, not required timers or logging.

The [adult ADHD review](https://www.mdpi.com/1660-4601/20/4/3098) reports varied findings across timing tasks. The upper bound is a conservative product choice, not a clinical correction factor or a guarantee.
