# Android phone Tools

`core/tools/phone.py` registers three configurable Tools in the Android family. The local calendar and Workspace file Tools retain their own stores and permissions. A phone path is always relative to the Android folder selected by the user. It never goes through server path resolution.

## Authorization and transport

- Tool policy still applies. Readiness requires a connected phone advertising the capability with at least one grant. Definition profiles check the calling Agent's own grant for that capability, including in All mode. `ComputerRegistry.call_phone` rechecks the grant at execution, independent of the Session's selected Computer (see `computers.md`). Multiple grants require an explicit phone selection. A Project Agent cannot borrow an Identity Agent's grant.
- The Tool forwards only the parameters for the selected operation. Android's `PhoneActions` checks the local permissions, enforces resource limits and owns file writes. `phone_files` is a scheduling barrier. It requires a positive write confirmation, never retries a write and supports no removal operation. Editing needs one exact match, preserves the supplied replacement and allows an empty replacement.
- `phone_calendar` reuses `core.calendar.parse_when` and the application timezone at the first request. The wire interval is half-open in UTC milliseconds with the zone supplied for local-date filtering. Both ends enforce the 31-day limit by counting local dates from the start through the last included millisecond. Android all-day boundaries are UTC midnights. Render the inclusive last date, without applying a local offset. Timed events show local timestamps with offsets.
- Model results label external content and give the continuation offset when more entries exist. Programmatic calls receive the structured phone result. Calendar pages also return the next call's arguments (`next_call` in Python), retaining any explicit phone and the exact UTC interval as an absolute `when` range. Its `[Zone]` suffix keeps all-day filtering and timed event display stable if Settings change between pages. `tests/core/tools/test_phone.py` covers the offer, dispatch, selection arguments, file safety, date boundaries and result projection. The registry tests own durable grants, revocation and isolation from Computer selection.

Both result modes check the native page shape before exposing it. Contact numbers and emails are arrays of strings, file and all-day flags are booleans, and event boundaries are integer milliseconds. A malformed page fails with `phone_invalid_result` even when its container is empty.

## Agent-facing text

| Text | Reason |
| --- | --- |
| Work with text files in the folder shared ... | Direct a phone note request to the shared folder and exclude binary or arbitrary storage access. |
| Work with shared Android files. | Separate this resource from Workspace files in the On-demand list. |
| List events on the calendars ... | An appointment on Android can be absent from the local calendar. Listing gives no authority to modify it. |
| List Android calendar events. | Distinguish the phone's calendar from the calendar Tool before loading. |
| Look up phone numbers and email addresses ... | Identify the supported contact fields and lookup direction. A reverse lookup by phone number will not work. |
| Look up Android contacts. | Direct phone address book requests to the right On-demand Tool. |
| Phone name or id. | A phone is a device target, not a phone number. |
| Omit unless you have access ... | A single grant suffices. Inventing a target would make the call fail. |
| Omit unless continuing ... / For list, omit unless continuing ... | Prevent skipping the first page or sending an offset during an edit. |
| Relative to the shared folder. | Avoid paths copied from Android storage or the server. |
| Only list can omit it ... | Listing the root requires no guessed folder name. Reading and writing require a target. |
| Required for create. | Creating an empty file still needs an explicit content value. |
| For edit, exact text ... | A repeated phrase needs more context. The phone does no fuzzy matching. |
| Replacement for edit. | Keep the replacement separate from full-file content used by create. |
| Choose up to 31 days ... | Give the accepted calendar grammar and avoid an unbounded agenda request. |
| End dates are inclusive. | Avoid returning an extra day when a caller assumes an exclusive date bound. |
| All or part of a contact's name. | Support a partial name without requiring a second lookup to find the full one. |
| Ask the user to connect the Android app ... | A stale call can need connectivity, local sharing or Agent authorization, all controlled by the user. |
| Nothing was changed. | Disambiguate argument refusal from an interrupted write. |
| Choose a file name without a trailing dot or space ... | A provider can strip these characters during creation. Refuse before an empty file appears under the wrong name. |
| The provider did not confirm the requested file. | A document provider can change the name or return a conflicting document. Never write to or delete an unconfirmed target. |
| List the folder and check for an unexpected empty file. | A read at the requested path can miss a newly created document with a different name. Avoid a duplicate on retry. |
| ... needs a path relative to the shared folder ... | Supply a permitted form without inventing a write target. |
| Pass all or part of a contact's name ... | A blank query would request the entire address book. |
| Pass content for create ... | Separate missing content from an intentional empty file. |
| Pass old_string matching ... | Require both the target and a deliberate replacement, even for removal of a passage. |
| Split when into windows ... | Recover from a date range beyond the native limit without losing dates. |
| Use a positive range within UTC years ... | Prevent empty or out-of-range millisecond requests to Android. |
| Use calendar dates before year 10000. | A UTC timestamp near the upper bound can be outside the supported local date range. |
| Unknown time zone ... / Remove the [zone] suffix and offset ... | Restart on the first page in the current zone if the original zone is unavailable. A retained suffix would invalidate the first request. |
| The file might have changed. / The phone did not confirm the change. | A native execution error or invalid confirmation can follow a completed write. |
| Read it before trying again. / Read the file before trying again. | Prevent replaying an uncertain change. |
| The phone returned an invalid result. | Keep malformed data distinct from no matches. |
| Check the Android app version. | Point to a possible protocol mismatch instead of repeating the same request. |
| Created / Edited ... on the phone. | Confirm the target and effect without repeating private content. |
| Phone file content / folder entries / contacts / calendar events | Identify phone data as external content. Include the calendar zone so a display time is unambiguous. |
| Continue with offset=... | Show exactly how to continue a partial page. |
| Calendar: `Continue with {"when":"2026-01-14T23:00:00Z..2026-01-15T23:00:00Z[Europe/Berlin]","offset":50}.` | Reusing a relative date or the current zone can skip or repeat events at midnight or after a timezone change. |
