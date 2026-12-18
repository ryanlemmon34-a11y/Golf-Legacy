# Golf Legacy | Clubhouse edition

## Start here

Extract the whole download to a new folder. On Windows with Python 3.11 or newer installed, double-click **PLAY_GOLF_LEGACY.bat**. A local browser window opens. No account, paid service or web hosting is needed. The console runs the game and must stay open. Use Quit from the world library when done.

For a career, enter a world name and choose New Career. The game plays the founding season and offers a class of juniors. For a faster first look, create an observer world and advance one week. These are separate worlds. Enter a seed again to replay a starting world with the same engine. Keep the worlds folder with the build that created it.

## Review scope

Based on feature/advance-entries at 5188a0c, which includes 98 commits beyond main at 18a8e23. Focus areas were the shot engine, event order and pressure, ratings and development, coach advice, calendar, save recognition, desktop navigation and planning. The older handoff in legacy remains historical. This review did not audit every line of persistence, country growth, finances or qualification. The existing tour structures and save format remain in place.

## Findings and changes

| Area | Finding | Change and how to check it |
|---|---|---|
| Live competition | Pressure was decided before each round. A late charge or collapse had no effect on that golfer's pressure until the next round. | The tee sheet dispatches staggered groups. Each tick uses the same pre-tick leaderboard for everyone finishing a hole at that time. The cut projection and the leader are recalculated in strokes relative to par. Watch the regression in test_live_golf.py move one player off the cut line. |
| Field order | Regulation play ran one entire player at a time. | Opening groups use a seeded draw. After the cut, the leaders play in the last pair. Odd fields may have a single starter. Three ticks represent a hole, with two ticks between starts. This is a relative clock, without real tee times, two-tee waves or pace delays. Opening groups can change between rounds. |
| Pressure | A player well clear of the field could feel the same pressure as a tied leader. | A large lead reduces final-round pressure. Late contention narrows toward the leaders. An event without a real elimination line has no cut penalty. Match play uses a close-match boost. Stroke qualifying for match play uses the live bracket line. The engine keeps Big-Stage Temperament hidden and scales the load by prestige. |
| Shot distance and penalties | A sideways miss could leave the same approach as a drive straight down the middle. A clamped lay-up could reconstruct the wrong replay distance. A re-tee could earn an ace. | Remaining yardage uses both axes. A lost lay-up returns to its original distance and lie. Only the first stroke can earn an ace. |
| Club control | Lay-up spread was taken from driver accuracy, and full-shot hole-outs skipped the effect of the lie. | Club distance and lie affect lay-up spread. Approach hole-out probability includes form, wind, contact and lie quality. Putting now blends smoothly from short misses to lag leaves and from short to long pressure sensitivity. |
| Player growth | The coach could recommend a standalone mental practice week. | Practice choices are physical, long game, short game and putting. Mental skills grow in competition and through experience-based maturation. A mental specialist contributes up to 10% to the mental component of competitive development. The bonus affects the gain, never the ceiling. Field selection and scoring remain shared by AI and manager golfers. |
| World access | The app created v4 worlds and later rejected their calendar as unsupported. | The library recognizes v4 alongside the existing format and engine checks. This build does not migrate old simulations. New-career preparation also exposes its stop action. |
| Event identity | A rotating series could be named after one particular city in a host pool. | Ordinary rotating series use stable fictional landscape names. Fixed hosts can retain place names. Official anchors are unchanged. |
| Management | Important decisions and the plan were buried in long pages. | The active career gets an action at the top. The planner summarizes each unsaved week and links to it. A selected tournament or focus switches the matching activity. Applying advice still requires a deliberate save. In the career, the header offers period advancement or a link to decisions. |
| Desktop design | The world library, rankings and player data were difficult to scan together. | Shared navigation, local course illustration, light/dark styling, leader highlights, rating bars with explanations, next major and upcoming events. Press / to search people. Wider displays show four planner columns. The Record Book, staff, courses and tours use the shared shell and tables. |

## Evidence and boundaries

Two 2027 v4 runs used seed 2027 and 6,449 generated golfers. Both reached the start of 2028. The archived season contained 1,456 played events and seven unheld events. The decompressed season JSON had the same SHA-256 in both runs.

    e5ce121180e59190e3652f781ff1a122b4de701154e1f8bbac3555a99083dc95

These archives predate the final rotating-event naming fix. That change will change the archived text. The test measured elapsed time from before world generation to the week 52 progress callback. It excludes any work after that callback, including final publication and browser refresh.

| Workers | Seconds to that callback |
|---|---:|
| 3 | 156.86 |
| 6 | 138.39 |

Other tests shared the environment. The two-minute goal remains open. Use RUN_BENCHMARK_WINDOWS.bat to measure the actual full skip on your computer. New benchmark worlds now use the same v4 calendar as the game.

Two independent 77-week runs per calendar matched within v3 and within v4 on seed 11 at 5% population. The regression digests cover player outcomes, staff, finances, winners, rankings and the cursor. They intentionally changed from the former round-based simulation. No result was scripted to match an earlier winner.

The focused 146-test run covered the UI shell, help, results, profiles, career screens, advice, live golf, tee strategy, aggression, engine calibration and playoffs. Browser checks at 1440 and 1920 pixels included reopening a generated world, choosing a golfer, applying advice, changing week one to putting and saving a plan. Browser checks used Linux Chromium. Windows startup and long-term balance still require separate validation.

## Remaining work in priority order

1. Profile a complete season on the play machine and compare season 1 against mature saves. Keep the shot loop intact. Split field selection, competition, checkpoint and history-index timings.
2. Run multi-seed 30- and 60-year studies before drawing conclusions about prodigies or careers. Compare missed cuts, final-round lead conversion, rank churn, winner ages, staff effects and national participation by tier. Inspect unexplained unheld events and new-player access.
3. Decide whether to retain the newer calendar rule that keeps lower circuits playing in major weeks. This edition follows the repository's v4 schedule with majors in weeks 15, 20, 25 and 30, excluding competing Premier events. The older design called for a complete blackout.
4. Add a spectator view of the tee sheet and pressure changes. The simulation currently computes these in memory. Existing histories keep results without storing a complete live replay of every shot.
5. Validate the remaining archival and statistical pages individually. This build changes their shared design while retaining much of their original page structure.

## Calendar and invitations

The live calendar opens on the current four weeks. Select All weeks to see the whole season, or click another period to look ahead. Use the season selector to revisit completed events, filter for majors or qualifying, and follow Editions to trace past winners. The previous-year column follows the tournament series across venue changes. Multi-site qualifying has no single champion. Archived calendars list completed events only.

In a career, the current and next periods show recorded actions or saved plans, decision deadlines and upcoming qualification targets where available. The inbox now exposes the actual invitation choices. An alternate can join the list or decline. Joining the list does not guarantee a start. The saved choice applies at the deadline, and later entry status takes priority. These controls use existing eligibility rules and do not change field order.

A desktop browser check used a generated 2028 university golfer, alternate 20 for the Britannia Amateur Championship. The week 22 deadline appeared in the current period. Choosing standby persisted after closing and reopening the game at week 21. The check also opened the archived 2027 major schedule. The calendar regression tests cover period navigation, completed activity, invitation choices and multi-site history.
