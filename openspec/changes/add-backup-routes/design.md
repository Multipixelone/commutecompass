## Context

routing.py already requests alternatives but keeps one winner. Cached journeys lack trustworthy live identity.

## Goals / Non-Goals

Protect important trips after #11. No extra requests for same-response alternatives, automatic promotion, or competing schedule.

## Decisions

Within transit, rank remaining live candidates by changed first boarding line or system, then fewer shared transit segments, existing score and original provider index. Collapse identical ordered boarding patterns. Save compact alternatives scoped to occurrence, endpoints, mode, effective arrival target and plan generation. Validate each leg independently via gtfs_bridge; missing identity never supports realtime claims.

On disruption, recheck current coverage, affected segments and each option's own buffered reachability against the committed outcome. Suppress obsolete suggestions if a normal replan supersedes them. Offer one route name within the existing update, not another time. If immediate action is required, say so without a later target.

## Risks / Trade-offs

[Hidden shared bottlenecks] → diversity is not proof of independence; omit uncertain disruption matches. [Stale record] → invalidate on replacement or eligibility loss.

## Migration Plan

Read legacy records as empty. Start with capture disabled, verify offline fixtures, then enable for eligible calendars. Disable advisory reads and ignore stored extras to roll back.

## Policy decisions

Only important calendars qualify. Reuse the live response first. Allow other supported modes (for example walking) with independently verified timing under existing provider limits. Do not assume access to a vehicle or purchase anything. If evidence is unavailable, skip that mode. Check mode eligibility separately from primary route identity.
