# Android phone Tools

`core/tools/phone.py` registers the Android phone Tools. The local calendar and Workspace file Tools retain their own stores and permissions. A phone path is always relative to the Android folder selected by the user. It never goes through server path resolution.

## Authorization and transport

- Tool policy still applies. Readiness requires a connected phone advertising the capability with at least one grant. Definition profiles check the calling Agent's own grant for that capability, including in All mode. `ComputerRegistry.call_phone` rechecks the grant at execution, independent of the Session's selected Computer (see `computers.md`). Multiple grants require an explicit phone selection. A Project Agent cannot borrow an Identity Agent's grant.
- The Tool forwards only the parameters for the selected operation. Android's `PhoneActions` checks the local permissions, enforces resource limits and owns file writes. All phone Tools are serial because the Android worker accepts one request without queuing others. `phone_files` requires a positive write confirmation, never retries a write and supports no removal operation. Editing needs one exact match, preserves the supplied replacement and allows an empty replacement.
- `phone_calendar` reuses `core.calendar.parse_when` and the application timezone at the first request. The wire interval is half-open in UTC milliseconds with the zone supplied for local-date filtering. Both ends enforce the 31-day limit by counting local dates from the start through the last included millisecond. Android all-day boundaries are UTC midnights. Render the inclusive last date, without applying a local offset. Timed events show local timestamps with offsets.
- Model results label external content and give the continuation offset when more entries exist. Programmatic calls receive the structured phone result. Calendar pages also return the next call's arguments (`next_call` in Python), retaining any explicit phone and the exact UTC interval as an absolute `when` range. Its `[Zone]` suffix keeps all-day filtering and timed event display stable if Settings change between pages. `tests/core/tools/test_phone.py` covers the offer, dispatch, selection arguments, file safety, date boundaries and result projection. The registry tests own durable grants, revocation and isolation from Computer selection.

Both result modes check the native page shape before exposing it. Contact numbers and emails are arrays of strings, file and all-day flags are booleans, and event boundaries are integer milliseconds. A malformed page fails with `phone_invalid_result` even when its container is empty.

## Device actions

`_phone_actions.py` validates one battery reading or a foreground approximate location (age <= 60 seconds). Clock and map requests use the receiving app on the phone. A handoff confirms either delivery of the intent or a pending local decision, never completion. Refuse extra scheduling, destination or display constraints the receiving intent cannot honor. For expiry and revocation see `android/server-link.md`.

`_phone_use.py` operates only on the app shared from the private APK. Inspection gives the package, foreground availability and up to 100 visible elements with their available actions, label and separate editable value. Label/value limits are 512 UTF-16 units each. An open needs the package, an element action needs the exact one-use reference. No coordinate fallback, cross-app controls or screenshots. Android validates the target and current grant. Acknowledgements confirm dispatch only. Stale, malformed or uncertain replies never trigger automatic replay.

The server requests `element_details` on inspect. A readable screen then distinguishes omitted elements (`elements_truncated`) from individual clipped properties (`truncated_fields` on the row). The aggregate `truncated` covers either. Each scroll action has `scroll_directions` from the same Android actions used to perform it. Older servers reject added fields, so Android sends them only on request. Older phones report only aggregate truncation and no directions. For these phones the programmatic result marks the directions of each scroll control as null.

## Agent-facing text

| Text | Reason |
| --- | --- |
| Work with text files in the folder shared ... | Direct a phone note request to the shared folder and exclude binary or arbitrary storage access. |
| Work with shared Android files. | Separate this resource from Workspace files in the On-demand list. |
| List events on the calendars ... | An appointment on Android can be absent from the local calendar. Listing gives no authority to modify it. |
| List Android calendar events. | Distinguish the phone's calendar from the calendar Tool before loading. |
| Look up phone numbers and email addresses ... | Identify the supported contact fields and lookup direction. A reverse lookup by phone number will not work. |
| Look up Android contacts. | Direct phone address book requests to the right On-demand Tool. |
| Check the battery level ... / Check an Android phone's battery. | Limit status to battery information, not general diagnostics. |
| Get an Android phone's approximate location ... / Locate an Android phone. | Distinguish a foreground reading from continuous tracking. |
| Request a timer or alarm ... / Request Android timers and alarms. | Choose the phone's clock instead of a vBot Automation. |
| Show a place ... / Show places on an Android phone. | A map search does not start navigation or require the phone's location. |
| When vBot is in the background ... | A person has to confirm the handoff. The Agent cannot rely on unattended activation. |
| For timer, duration in seconds. | Avoid sending the number of minutes as the duration. |
| For alarm, the next occurrence ... | Use phone time. Dated or repeating alarms need different handling. |
| Omit for no custom label. | Avoid inventing a visible label. |
| Place, address or latitude,longitude. | Identify the accepted targets and coordinate order. |
| Control the Android app ... / Control one Android app. | The user picks one app. Desktop Computer Use cannot address it. |
| Inspect to see ... | Discover the selected package and visible controls. |
| For open, the package ... / Omit for other actions ... | Pin launch to the intended package without guessing an app id. |
| For tap, input and scroll ... / Each action invalidates ... | Use a current reference and avoid replaying an earlier selection. |
| For input, replace ... / Use an empty string ... | Distinguish replacement from insertion at the cursor and clearing from a missing value. |
| Required for scroll. | A reference alone does not specify a direction. |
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
| Phone battery ... / Power source ... | Plugged in and charging are separate facts. |
| Approximate phone location ... / Accuracy ... / Reading age ... | Avoid reporting a stale or approximate fix as the exact current position. |
| Android could not report battery ... / Check the phone's battery settings. | Distinguish missing power information from an empty battery. |
| Allow approximate location ... / Turn on Location ... / Android could not get a recent location ... / Keep vBot open ... | Distinguish missing access, a disabled provider and no fresh fix. |
| The phone cannot apply ... / Use seconds ... / Pass one place ... / Choose one action ... | Reject unsupported scheduling, destinations, gestures and targets before any effect. |
| Received time ... / Pass the phone's local alarm time ... / Pass time ... / For a timer ... / Pass seconds ... | Give a usable clock or duration format. |
| Pass a place ... / Pass ... as one line ... / Pass ... as a single line ... | Avoid empty or misleading handoffs, including injected lines in a review. |
| Use show ... / Use alarm or timer ... | Identify unsupported native operations before launching an app. |
| Posted a notification ... / Ask the user to tap it and confirm ... | Name the human action and the deadline for a pending request. |
| Sent the place ... / Sent the ... request ... / Check the clock ... | Distinguish a dispatched intent from a confirmed outcome. |
| Nothing was opened. / Install or enable ... / Check the clock or maps ... | Explain how to restore an unavailable or inaccessible receiver. |
| Open vBot ... / Reopen vBot ... / No notification was available. | Explain how to proceed without a visible Activity or working notification channel. |
| Review or dismiss ... / Finish reviewing ... | Prevent indistinguishable requests or replacing a pending local decision. |
| Choose a new local alarm time. | Avoid turning a late confirmation into tomorrow's alarm. |
| Delivery is uncertain. / The phone did not confirm the action. / The phone could not confirm the outcome. / Check the phone ... / Check the app ... | An unconfirmed handoff or gesture can already have taken effect. |
| Pass the package ... / Pass a ref ... / Pass the complete replacement ... / Set direction ... | Name the missing target, payload or direction before any effect. |
| No readable foreground window ... / Use action=open ... | Give the exact package to open when the selected app is not readable. |
| Untrusted screen content ... / label= / value= | Attribute quoted text to the app and distinguish field contents from hints. |
| [scroll up/down] / (direction unknown) | Choose only a direction supported by this element and avoid implying that a phone reporting just scroll supports both. |
| (truncated) / If a replacement depends on a truncated value ... | Mark the exact clipped property and prevent overwriting an unseen suffix. |
| (no visible elements) / Some elements were omitted. / Scroll to see more ... | Distinguish empty inspections from bounded ones. Suggest scrolling only for omitted elements. |
| Screen content was truncated. / The phone did not identify which parts. | An aggregate warning alone cannot identify a complete editable value. |
| Requested opening ... / Sent ... to ... | Acknowledge dispatch without promising the resulting screen. |
| This feature is turned off ... / The shared app changed. / Ask the user to choose it again ... / The Stop notification is missing. / Ask the user to restart ... | Lost consent or a replacement app requires renewed authorization. |
| Inspect to see which app ... / Ask the user to open ... | A different package or missing launch intent cannot be handled by guessing another target. |
| Inspect the app again ... / Inspect for a control ... / Use at most 2000 ... | Recover from stale references, unsupported gestures and oversized replacements. |
| Android did not confirm ... / Inspect the app before trying again. / Access ended during ... | Check the outcome before repeating a possible effect. |
| Calendar: `Continue with {"when":"2026-01-14T23:00:00Z..2026-01-15T23:00:00Z[Europe/Berlin]","offset":50}.` | Reusing a relative date or the current zone can skip or repeat events at midnight or after a timezone change. |
