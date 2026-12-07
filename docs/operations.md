# Operations

## Backups

Use `scripts/backup.sh` daily and retain encrypted PostgreSQL dumps for at least 30 days.
Cookie jars are deliberately excluded from database backups. Target RPO is 24 hours and
RTO is 4 hours. Run `scripts/restore.sh` monthly in an isolated database, then verify the
selected Reclaude account, device-cycle evidence, and unresolved REVOKE actions before
enabling device quota tasks. Do not recreate device balances from the legacy upstream
member snapshot; see the [device-ledger rollout gate](device-ledger-rollout.md).

## Account and recovery

In an administrator private chat, `/task [name]` reports task state and the live account
inventory, including account IDs, full emails, lifecycle, and health. When the platform
queues the current account for replacement (for example after a ban), the same output
adds a `换号队列` line with the queue status, position, and target plan tier. `/account [name]`
shares the same handler but is open to every user in private chat and appears in the
public command menu; group invocations are ignored. Account inventory failures do not hide task details. `/status` keeps each
user's personal device quota separate from the organization account summary; the latter
contains only the masked current account email, bound status, 5-hour and 7-day windows,
reset times, managed-device estimate, and snapshot time. The `/me` lookup is scoped to
the configured organization ID.

The configured organization is expected to have exactly one healthy bound account. The
device loop, task start, and authorization checks discover that account from the live
organization inventory; there is no manual account-selection command. When its
`account_id` changes, the write latch closes, active device totals are captured as the
new cycle baselines, and the task starts a new local accounting generation. Previous
cycles remain history, a task that was STOPPED stays stopped, and a task that was RUNNING
resumes only after the reset succeeds. An ambiguous or failed inventory leaves the old
identity and history intact and retries with writes closed.

A `401` forces all quota tasks to STOPPED and closes the write latch. After repairing the
dedicated session, run `/task` (or `/account`), verify the
persisted account, and explicitly start only the tasks that should resume.
`/recovery_enable` rechecks the live bound account and leaves all tasks STOPPED. Normal
API calls do not silently retry password login.

An UNKNOWN AUTH remains reserved. Device-list queries never infer that an UNKNOWN AUTH
succeeded, and users must not resend its authorization link. For manual or automatic
REVOKE timeouts, the background reconciliation loop lists the full organization device
inventory and checks every armed unresolved revoke, including user/admin deauth and older
cycles. It never repeats the POST.

## Device tasks and quota

Each Reclaude organization has one device-scoped task. Create it with `/newtask <name>
[limit]`; use `/member` to find local numeric user IDs for `/addtaskmember` and
`/deletetaskmember`. The default scope is `ALL`; adding members changes it to `ALLOWLIST`,
deleting from `ALL` changes it to `EXCLUDE`, and `/addtaskmember <name> all` restores
`ALL`. `/task` reports task state and the latest device-cycle evidence. `/taskusers` shows
local users, their device association, and device-ledger usage.

`/deletetaskmember` also revokes each removed user's open device association in that
task, as an admin deauth that does not depend on the task state or write latch. The
scope change commits first, so a removed user cannot complete a new authorization; it is
not rolled back when a revoke fails. The reply lists each device: confirmed, pending
background reconciliation, or not revoked. An association whose authorization is still
pending or UNKNOWN cannot be revoked yet. After an authentication failure, the remaining
devices are skipped. Run `/deauthuser <email>` for any device that was not revoked. The
user's binding and ledger history are kept; `/addtaskmember` restores scope but does not
re-authorize the device.

### Carpool seats

The task limit is a per-seat amount. Each round it is `(previous estimate - $100) /
total seats`, rounded down to cents (default 4 seats). A user's effective limit is the
per-seat amount times the seats they occupy (default 1), plus current-cycle adjustments
and transfers. Enforcement, `/auth`, `/send`, `/status` and `/taskusers` all use it.

- `/settaskseats [task] <n>` sets the total (1-100). It is rejected when the seats held by
  bound, active, in-scope users already exceed `n`.
- `/seatmode [task] now|next` selects how a total change applies; without a mode it shows
  the current one. `now` (default) keeps the current round's pool and re-splits it per
  seat immediately. `next` schedules the total for the next round opening (natural sync
  or `/reset`). A round opened without a valid estimate also keeps the carried-over pool
  and re-splits it when the total changed.
- `/setuserseats [task] <local-id> <n>` sets one user's seats; their limit changes
  immediately. It is rejected when it would push held seats beyond the total, or beyond a
  smaller scheduled total. `/addtaskmember` (including `all`) follows the same rule. Setting
  1 restores the default.
- An existing quota lock is sticky: raising seats mid-round does not unlock the user.
- In `ALL` scope a new `/bind` adds a one-seat user without a check; `/task` and
  `/taskusers` show the held seats so an overflow can be corrected.

Migration `0020_task_seats` adds the seat columns and table; existing tasks start with 4
seats and immediate mode, so allocations are unchanged. Its downgrade refuses while any
non-default seat configuration exists.

`/starttask` opens automatic quota actions for the configured device task. `/stoptask`
stops those actions while device sampling continues. `/stopstats` pauses the shared cycle
and usage sampling loop; `/startstats` resumes it. With statistics stopped, old snapshots
are not treated as fresh evidence. Sampling failures stay pending and are retried without
an age cutoff or conversion to zero.

The device loop waits five minutes between rounds. A normal round fetches `/me` once
and usage once per active device (four devices means about five requests per five
minutes, excluding retries and manual commands). Authorization still checks `/me`
immediately. Initial authorization and pre-revoke samples remain immediate; confirmed
revocation schedules one follow-up at one hour, executed by the first due polling round.
Pending older staged follow-ups are consolidated into that schedule; completed history
is retained. Failed requests retain the normal retry policy. Quota enforcement also
runs on this five-minute loop, so it is not an instantaneous spending cutoff.

`/taskusers` also shows the selected account's 5-hour and 7-day windows. Its optional
weekly estimate is `confirmed device-ledger spend in the current local period * 100 /
live 7-day utilization percent`. The numerator is summed once per user ledger for the
whole task and period, so it includes associations that ended during the period and
their confirmed post-revoke sample; it is independent of the current member scope and
does not sum device-history totals or quota transfers. The display labels the result as
an estimate based on managed device spend, not an upstream account limit.

Unknown or review-state users do not hide other known ledger amounts. Missing ledgers,
old samples, pending final samples, and imported spend are included whenever their
user ledger already has a finite confirmed amount; unknown amounts are skipped rather
than replaced with zero. The estimate is hidden only when there is no known spend,
spend is zero, utilization is zero or invalid, the live account or reset time does not
match the saved cycle, or the cycle changes across the request. Account-window lookup
failures only remove this summary; the member ledger rows remain available. An empty
current member scope still receives the account summary.

The task's write state and `RecoveryGate.write_enabled` both guard automatic quota revoke.
Manual `/deauth` and `/deauthuser` do not depend on the automatic write latch. Manual
`/auth` still requires current task scope and verified quota evidence. Admin
`/authuser <email> <device_id>` resolves an already-bound local user; it never creates one.
For the initial migration only, `/authuser <email> <device_id> [task] --used 500`
records $500 of confirmed cycle consumption and captures the device's current `all`
total as the baseline for subsequent increments. It does not add or subtract quota.
The user must have no prior device association and no current-cycle ledger. Repeating
the same active association and original amount is idempotent; a different amount is
rejected. A failed baseline query leaves no association or partial import. Ordinary
commands without `--used` retain their existing behavior. Imported consumption remains
part of the user's cycle total after device changes, and follows normal quota enforcement.
Admin `/deauthuser <email>` uses the same identity lookup. Ban only disables a local user
and does not revoke a device. `/unbind` refuses while an association is open; complete
`/deauthuser` and wait for confirmed revocation first.

New and self-rebound users receive a 30-day binding expiry; repeating the same bound `/bind`
does not extend it. Existing users at the `0021_user_binding_expiration` migration expire at
2026-12-02 00:00:00 Beijing time. An independent worker revokes an expired user's open device
as `SYSTEM/EXPIRED` and marks the user unbound only after every association has ended. Failed
or uncertain revocations remain bound and are retried; expired users cannot authorize devices
or restore themselves through `/bind`. Admin `/renew <TelegramID> [days]` defaults to 30 days,
extends from the later of now and the previous expiry, restores an expired user to bound, and
shows the new Beijing expiry. Use `/member` to copy the Telegram ID and inspect each expiry.

Quota usage is cumulative across device changes. Transfers and limit increases do not
unlock a quota lock. A fresh, verified account/cycle reading with weekly use below 100%
allows final-24-hour authorization and exempts automatic quota deauth. The bot sends a
durable `/auth` notice only while the user remains bound, active, and in the current task
scope.

Device quotas use subscription-equivalent dollars: all `claude-fable-*` models
(and the `claude-fable` family name) count at 2.5 times REC's API amount; other models
count at their API amount. Each segment charges the change in the API total plus
1.5 times the change in its Fable subtotal. Both are captured at import/reset, so usage from
before the baseline is excluded. Explicit `--used` amounts are already confirmed
quota spend and are not multiplied. REC snapshots retain their original API totals
and complete model payloads for reconciliation. Nonzero samples require a complete
`models.breakdown` whose amounts reconcile exactly with `overview.total_usd`.

Migration `0019_fable_billing` corrects the current round, including ended device
associations, using archived snapshots matched by organization, device, `all` range,
timestamp, and API amount. Missing or conflicting evidence preserves the previous
confirmed spend and marks the ledger for review; it is never treated as zero Fable
usage. Such incomplete billing cannot produce an account-capacity estimate. Earlier
rounds' ledger amounts are retained; late samples for an earlier round without Fable
baselines require review. Old capacity estimates are invalidated and rebuilt by
normal sampling. Existing task limits, adjustments, transfers, locks, and explicit
import amounts keep their nominal values; the next round uses the corrected estimate.
The upgrade can therefore bring a user to their existing quota threshold.

Migration `0022_fable_2_5x_billing` recalculates the current round from its stored
API and raw Fable endpoints, including ended device associations, without requiring
the original snapshots again. Valid segments move from twice to 2.5 times Fable's
API amount; incomplete billing, review states, and ledger high-water marks are
preserved. Earlier rounds remain unchanged, old capacity estimates are invalidated,
and each current ledger receives a `DEVICE_FABLE_RATE_MIGRATED` audit record.

Before upgrading, retain a database backup. Once Fable endpoint data is recorded,
the billing migrations refuse a downgrade that would mix corrected balances with
an old accounting formula. Restore the matching pre-upgrade backup and code when
rolling back these billing changes.

## Incident records

stdout contains JSON structlog events with request/job IDs and no Cookies, full emails,
response bodies, or authorization headers. Repeated device-usage GET failure logs include
only association/job IDs, the attempt count, and a fixed safe error code. Mutating actions
are also immutable rows in `audit_logs`.


## Reset a device task's local quota period

In an administrator private chat, send `/reset <task-name>` (for example,
`/reset device`). If REC itself needs a quota reset, perform it there first. This
command only changes the bot's accounting; it does not request a REC quota reset,
approve devices, or revoke devices.

The bot reads the current account period and every still-active associated device's
`range=all` total before committing. It closes the old local period and creates a
new one ending at REC's reported weekly reset time. New usage is zero and each
user's effective allowance returns to the task's configured amount; old adjustments
and transfers remain in history and do not carry over. Active devices use the newly
collected totals as their baselines, so subsequent usage alone counts. Bindings,
member scope, task running/stopped state, and the write latch are preserved.

A failed required query or changed device/account state aborts the reset without
partially clearing users' balances. Resolve pending/unknown authorization or revoke
operations before resetting. A repeated delivery of the same Telegram command is
idempotent; sending a new `/reset` message intentionally starts another local period,
even within the same REC week. Historical ledgers remain available. Eligible users
previously revoked for quota receive the existing reauthorization notification on
the next statistics round; they must manually `/auth` again. If statistics are
paused, notifications wait until `/startstats` resumes the loop.
