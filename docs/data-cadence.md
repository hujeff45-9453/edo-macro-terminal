# Data cadence

Checked 2026-12-07 against the publisher pages linked below and against the
`data.json` then on GitHub Pages (`updated_at` **2026-12-07 06:06:33**
Asia/Taipei, from the merge deploy at 22:06 UTC). Where a publisher does not
print a clock time, the table says so.

Times under **Taipei** use Eastern Standard Time (UTC−5), which is 13 hours
behind Taipei. From the second Sunday in March through the first Sunday in
November, Eastern Daylight Time is 12 hours behind Taipei. "ET" means
`America/New_York`.

The old site rebuilt everything on a 12-hour cron and set
`next_refresh_ts = now + 12h`. The 06:06 Taipei deploy therefore advertised
18:06 as the next update. GitHub's cron is best-effort: the 12:00 UTC run on
2026-12-06 did not start until 19:57 UTC (run 47694600827), and the 00:00 UTC
run on 2026-12-07 had not produced a deploy by 01:52 UTC. Globex had already
reopened (Sunday 18:00 ET / Monday 07:00 Taipei) with Friday's WTI still on
the page.

## Snapshot in that data.json

| Metric | Source the site reads | Cadence | Typical publish (ET) | Taipei (EST) | as_of in that file |
| --- | --- | --- | --- | --- | --- |
| wti | Yahoo Finance `CL=F` (CME WTI). Detail view also stores a 6-month `CL<M><YY>.NYM` strip on `forward_curve`, with M1 aligned to the continuous headline after the nearby month rolls | Live, Globex | Sun 18:00–Fri 17:00, halt 17:00–18:00 Mon–Thu | Mon 07:00–Sat 06:00, halt 06:00–07:00 Tue–Fri | 2026-12-04 |
| brent | Yahoo Finance `BZ=F` (ICE Brent). Detail view also stores a 6-month `BZ<M><YY>.NYM` strip on `forward_curve`, with M1 aligned to the continuous headline after the nearby month rolls | Live, same electronic window | Same window as WTI for the poll | Same as WTI | 2026-12-04 |
| us10y | Yahoo Finance `^TNX` (CBOE 10-year yield index) | Live during the cash session | Weekdays about 08:00–17:00 | Weekdays 21:00–06:00+1 | 2026-12-04 |
| us2y | U.S. Treasury daily par yield curve CSV, FRED `DGS2` if that CSV fails | Daily official close | Quotes taken ~15:30. The CSV is usually up by 18:00. [Treasury methodology](https://home.treasury.gov/policy-issues/financing-the-government/interest-rate-statistics/treasury-yield-curve-methodology) | By 07:00 the next calendar day | 2026-12-03 |
| fed | NY Fed EFFR `markets.newyorkfed.org` | Daily, next morning | About 09:00 on the next business day, for the prior session. A same-day revision, if any, is about 14:30 and only when it moves more than 1 bp. [NY Fed](https://www.newyorkfed.org/markets/reference-rates/effr) | 22:00 the same calendar day | 2026-12-03 |
| zq | Yahoo Finance CBOT 30-day fed funds futures | Live, Globex | Same Globex window as WTI | Same as WTI | 2026-12-04 |
| sr3 | NY Fed SOFR minus FRED `IORB`, basis points. SR3 futures strip kept on `contracts` | Daily | SOFR for the prior business day, about 08:00 ET (21:00 Taipei). IORB steps on the FOMC effective date, the day after the announcement. [NY Fed SOFR](https://www.newyorkfed.org/markets/reference-rates/sofr) | 21:00 the same calendar day | — |
| cds | WorldGovernmentBonds US 5-year sovereign CDS | Daily close | No clock is published. The series is one point per day; the poll treats a missing weekday as late after 22:00 ET | After 11:00 the next calendar day if it is still missing | 2026-12-06 |
| vix | Yahoo Finance `^VIX` | Live while Cboe disseminates | Weekdays about 03:15–09:15 and 09:30–16:15 (Cboe VIX white paper: global trading hours plus the regular session) | 16:15–22:15 and 22:30–05:15+1 | 2026-12-04 |
| vix3m | Yahoo Finance `^VIX3M` | Live, same windows as VIX | Cboe documents the 09:30–16:15 calculation clearly; this poll uses the same two windows as VIX | Same as VIX | 2026-12-04 |
| cboe_pcr | Cboe daily options JSON, equity put/call | Daily close | The file is an end-of-day print, usually by 18:00 and often earlier. Intraday ratios exist on Cboe's site; this series is the daily file. [Cboe market statistics](https://www.cboe.com/markets/us/options/market-statistics/daily/) | By 07:00 the next calendar day | 2026-12-04 |
| dealer_gex | Cboe delayed SPX options (`cdn-api.cboe.com`); SPY chain fallback | Daily (OI after cash close) | Open interest settles after the session. Polled 17:30–22:00 ET like `cboe_pcr`; cached so the ~15 MB chain is not re-downloaded every 30 minutes. On failure the prior Net GEX / Flip reading is kept and labeled with its data date. | By 07:00 the next calendar day | — |
| spx_breadth_50 | Wikipedia S&P 500 constituents (weekly cache) + Yahoo 1y daily closes | Daily close | Equal-weight % of names above their 50-day SMA (also stores % above 200DMA). Refreshed once per session after the close; if fewer than 480 constituents succeed, the prior series is retained. | By 07:00 the next calendar day | — |
| aaii | AAII sentiment survey table | Weekly | Voting is Thu 00:01–Wed 23:59 ET. Results are posted Thursday morning. AAII does not print a clock; one secondary writeup says 09:30. The table dates the row by the Wednesday the vote closed (this file's as_of is 2026-12-02, the Wednesday before the Thu Dec 3 release). [AAII](https://www.aaii.com/sentimentsurvey) | Thursday evening, about 21:00–01:00+1 | 2026-12-02 |
| naaim | StockCharts `!NAAIM` (official naaim.org table is paid and was frozen at 2026-09-09) | Weekly | Managers report Wednesday's close. The number is released Thursday during the cash session, about 10:00; a holiday can slip it to Friday. StockCharts may stamp Thursday or Friday. [NAAIM FAQ](https://naaim.org/programs/naaim-exposure-index/faqs/), [StockCharts](https://chartschool.stockcharts.com/table-of-contents/index-and-market-indicator-catalog/decisionpoint-sentiment-indicators) | Thursday about 23:00, or Friday | 2026-12-04 |
| bofa_bb | BofA Flow Show via Google News RSS + Bing News RSS fallback | Weekly, not monthly | The Flow Show is published Thursday evening through Friday morning ET. Marked stale if older than 8 days; seed history is never served as fresh. | Friday morning through Friday night | 2026-11-20 |
| margin_debt | FINRA margin statistics via the thetrading.tools CSV | Monthly | FINRA publishes month M in the third week of M+1 (they say the third week; the mirror can be the same day or the next). No clock time. [FINRA](https://www.finra.org/rules-guidance/key-topics/margin-accounts/margin-statistics) | Same calendar dates | 2026-10 |
| insider_ratio | GuruFocus USA overall insider buy/sell, via the Google News headline | Monthly | GuruFocus labels the series by month and says the current month can change daily on their own page. The free headline this site can read updates when that monthly label changes (snapshot 0.52 for 2026-12, matching GuruFocus on 2026-12-01). Intra-month revisions are not polled. [GuruFocus](https://www.gurufocus.com/economic_indicators/4359/insider-buysell-ratio-usa-overall-market) | First days of the month | 2026-12 |
| gold | gold-api.com `XAU` spot, history shaped from Yahoo `GC=F` | Live, Globex / OTC | Same electronic window as WTI. Spot itself is quoted by gold-api around the clock while that market is open | Same as WTI | 2026-12-06 |
| silver | gold-api.com `XAG` plus Yahoo `SI=F` | Live | Same as gold | Same as WTI | 2026-12-06 |
| copper | gold-api.com `HG` plus Yahoo `HG=F` | Live | Same as gold | Same as WTI | 2026-12-06 |
| jmic | UKMTO JMIC Advisory Update PDFs (`ukmto.org/partner-products/jmic-products` + Sitecore products API) | Weekly badge, checked at least daily (12h gap) | Roughly twice weekly (every 3–4 days) plus ad-hoc Advisory Notes; no fixed publish clock | Same calendar dates | 2026-12-10 |

`us2y` in that snapshot is 2026-12-03. Checked again at 2026-12-07 03:02Z: the Treasury year CSV, the Treasury XML feed, FRED `DGS2`, and the H.15 table all still ended on 2026-12-03. Friday was a normal trading day (SIFMA did not close it). The fetch keeps those official rows and appends the missing session from CNBC's US2Y daily bar (Tradeweb on-the-run), which already had 4.806 for 2026-12-04. It does not overwrite a Treasury close. On the overlapping day, Dec 3, CNBC printed 4.862 against Treasury's 4.86.

`^TNX` is not the Treasury constant-maturity 10-year. That official 10-year is on the same daily CSV as `us2y` (by about 18:00 ET). The card is the CBOE/Yahoo index, which moves through the cash session, so it is refreshed as a live quote. `us2y` stays the official daily close.

## How each group refreshes

A workflow runs every 30 minutes (`*/30 * * * *`), on every push to `main`, and on `workflow_dispatch`. The 30-minute grid is fixed in UTC. `next_refresh_ts` is the next :00 or :30, not "12 hours after this deploy". Concurrency is scoped per job (`pages-build-*`, `pages-deploy`, `pages-rearm`) with no workflow-level concurrency group, so a forced `full` dispatch never queues behind the previous poll's 30-minute `rearm` sleep.

GitHub has not been creating those schedule runs reliably. Each successful build therefore arms the next due refresh itself: `rearm` sleeps until the following UTC half-hour and `workflow_dispatch`es `mode=due`. `GITHUB_TOKEN` is allowed to start `workflow_dispatch`. A second `rearm` waits behind `pages-rearm` and then exits without dispatching (`cancel-in-progress: false` so GitHub does not mark the workflow cancelled). A live quote taken well before the session close (the 10-year was stuck on an 08:22 ET tick) is fetched once after the close.

The job downloads the `data.json` already on Pages and fetches only the keys that are due. It deploys when a value, `as_of`, staleness flag, or error state changes (or when the run is a full refresh, or a push that changed the page). A check that finds nothing writes nothing to Pages.

Attempt times are kept in the Actions cache. Inside a source's publish window the next 30-minute run tries again. Outside that window, a series that is still behind is retried every 2 hours, so a skipped cron costs at most one extra slot rather than a full day. A failed fetch keeps the previous `value` and `as_of`, records `fetch_error={at, msg}` and `last_ok_at`, and persists `payload.errors` across runs until the key recovers.

**Live** (`wti`, `brent`, `gold`, `silver`, `copper`, `vix`, `vix3m`, `zq`, `us10y`). While that session is open, the poll takes a new snapshot if the last attempt is at least 25 minutes old, and deploys when the rounded price changed. When the session is closed the poll leaves the last print alone. Server-side `annotate` keeps open-session quotes marked `live` and sets `stale: true` if `quote_ts` is older than 90 minutes during an open session. For the first 120 minutes after a Globex open (Sunday 18:00 ET and the Mon–Thu 18:00 reopen), the prior session's closing stamp is not treated as stale while Yahoo is still publishing that last print. Fetchers also lift a newer 1-minute bar onto the quote when the regular stamp is more than 20 minutes old. The page's `quoteFreshness` shows **即時 / LIVE** when under 20 minutes old and **收盤 / CLOSE** otherwise. `as_of` is the `America/New_York` calendar date of the quote, and `quote_ts` is the exchange timestamp in UTC. A new session is appended to `history` instead of being written over the previous day's bar.

**Daily** (`us2y`, `fed`, `sr3`, `cds`, `cboe_pcr`, `dealer_gex`, `spx_breadth_50`). The poll starts before the usual publish time (Treasury from 15:30 ET, SOFR from 07:50 ET, EFFR from 08:50 ET, Cboe / GEX / breadth from 17:30 ET, CDS from 16:00 ET) and keeps going until the print is the one that should already exist. After the window, a late file is retried every 2 hours. `sr3` is the SOFR−IORB spread in basis points. SOFR is the prior business day's rate. IORB is held flat between FOMC effective dates. The SR3 futures strip stays on `payload.metrics.sr3.contracts`; Yahoo's chart for those symbols returns only the latest quote, so that stub is not the card's history. The liquidity composite reuses this spread. It does not fetch it again. `dealer_gex` stores Net GEX and Gamma Flip history in `data/gex_history.json` (30 trading days). `spx_breadth_50` caches the Wikipedia ticker list weekly in `data/sp500_tickers.json` and the breadth series in `data/breadth_history.json`.

**Weekly** (`aaii`, `naaim`, `bofa_bb`, `jmic`). AAII is polled Thursday 08:00–16:30 ET until the Wednesday date advances. NAAIM is polled Thursday 09:30–16:30 and, if the week is still missing, Friday 09:30–16:30. BofA is polled Thursday 18:00 ET through Friday 20:00 ET, and any reading older than 8 days is retried every 2 hours because the news echo often lags. A snippet number is kept only as the current print: a figure tied to an earlier month or year is ignored, a second headline within 4 days does not open a new point (a move of at most 0.3 revises the earlier date), and a one-step move above 2.0 is rejected. History that already fails those checks — the Pages point for 2026-12-19 at 9.4, after 5.6 on 2026-12-18 — is due on the next poll, including the due-mode run after a merge, and that point is dropped so the series returns to 5.6. No committed seed contains 9.4; the bad point exists only in the Pages `data.json` the workflow downloads as `previous-data.json`.

**JMIC Maritime Threat Levels (`jmic`).** Fetched server-side by `jmic.py` from UKMTO's JMIC Products page (`https://www.ukmto.org/partner-products/jmic-products`) via its backing Sitecore JSON API (`sccd.royalnavy.mod.uk/api/ukmto/products/filtered`, falling back to `sc.royalnavy.mod.uk`, `/latest`, and finally a raw HTML `*.pdf` link scan if the page/API structure changes). Although badged `weekly`, `is_due("jmic")` checks UKMTO at least every 12 hours so ad-hoc Advisory Notes (such as Blockade Updates) and bi-weekly numbered Updates are not missed. Marked stale when `as_of` is older than 10 days or when `fetch_error` is set; on failure the previous good reading is preserved with both `stale: true` and `fetch_error` so `#stale-banner` surfaces it.

One-year history is persisted in `data/jmic_history.json` (120 numbered Updates from #1 on `2026-03-01` through #121 on `2026-12-10`; incremental runs only download new PDFs). Known archive gaps: (1) Dec 2025–Feb 2026 only had JMIC Weekly Dashboards (Red Sea Houthi summaries) without the 9-area threat matrix; (2) Update #49 does not exist on UKMTO's archive between #48 (`2026-05-21`) and #50 (`2026-05-26`); (3) Updates #1–#7 reported an overall `Critical` rating only, Updates #8–#33 used prose statements, and Updates #34–#50 used grouped regional rows (`Somali Coast / Somali Basin` was added in Update #37). JMIC PDF naming maps to canonical keys as: `Strait of Hormuz` → `strait_of_hormuz` (pinned), `Gulf of Oman` → `gulf_of_oman` (pinned), `Arabian Gulf` → `persian_gulf`, `Arabian Sea` → `arabian_sea`, `Gulf of Aden` → `gulf_of_aden`, `Bab el-Mandeb / Southern Red Sea` → `bab_el_mandeb`, `Somali Coast / Somali Basin` → `somalia`, `Northern Red Sea / Suez Canal` → `northern_red_sea`, and `Eastern Mediterranean` → `eastern_med`. Whenever either pinned area downgrades from `Severe` to `Substantial`, `turning_signal` flips `true` to highlight the war-risk insurance easing signal.

**Liquidity.** Dollar amounts are $ billions. `walcl` is FRED `WALCL` (H.4.1 total assets, millions divided by 1,000) and `reserves` is FRED `WRESBAL`, both the Wednesday level released Thursday about 16:15 ET. The poll treats that Wednesday as due from 16:00–21:00 ET Thursday, then every 2 hours if it is still missing. `tga` is the Treasury Daily Treasury Statement closing balance (fiscaldata.treasury.gov, no key). That file leaves `close_today_bal` null and puts the closing balance on `open_today_bal` for the TGA closing-balance row; the value is millions, divided by 1,000. If the statement fails, the card falls back to weekly FRED `WTREGEN` (ALFRED if FRED returns 403) and says so in `source`. Session D's statement is published by 16:00 ET on the next business day, so a Monday morning poll still treats Thursday's TGA as current. The poll tries for the new statement from 15:30–20:30 ET and marks TGA stale only after 16:30 ET if that print is still missing. `rrp` is FRED `RRPONTSYD` and `srf` is FRED `RPONTSYD` (already $ billions), same next-morning guarantee, with a 13:00–20:00 ET window for the same-day print. `hy_oas` is FRED `BAMLH0A0HYM2` (percent). Session D is expected on FRED by about 10:00 ET the next business morning; the poll does not treat the same afternoon as late. `nfci` is FRED `NFCI`, released Wednesday about 10:00 ET for the week ending the prior Friday. `net_liq` is WALCL − TGA − ON RRP, with weekly WALCL carried forward, and stores the 1-week and 4-week change (5 and 20 business days). `liq_score` is the composite below. Neither derived series is fetched on its own. They are rebuilt whenever a refresh runs, and a missing one is due so the first deploy after this change fills them. FRED graph CSV needs no API key. The request omits a browser User-Agent, which otherwise stalls the download. As of 2026-12-20 the FRED graph host has been answering Akamai HTTP 403; the same series is then read from ALFRED (`alfred.stlouisfed.org/graph/alfredgraph.csv`), whose header is `SERIES_YYYYMMDD`. A 403 is not retried. A 404 or a dropped connection is retried three times in the same run. A successful ALFRED fallback is a clean fetch: `fetch_error` is cleared, the key is omitted from `payload.errors`, and the series is not marked stale solely because FRED returned 403. If both hosts fail, the previous good print is kept with `fetch_error` and `last_ok_at`. The first deploy's WALCL request returned 404 while the same URL answered 200 a minute later, so `net_liq` and `liq_score` were not written. A metric left at `status: error` is due again on the next poll, rather than waiting out the 2-hour catch-up used for a stale but valid print.

The composite z-scores each input over the last 252 business days and signs it so easier liquidity is positive: 4-week change in net liquidity +30%, reserve balances +15%, SOFR−IORB −25%, SRF usage −5%, high-yield OAS −15%, NFCI −10%. `score = clip(50 + 20 × weighted z, 0, 100)`. Fifty is neutral. ≥60 is easy, 40–60 is neutral, below 40 is tight. A missing input is dropped and the other weights are scaled to 1. Weekly prints stay flat between releases. The same paragraph is on the page in 繁體中文 and English (`method_zh` / `method_en` on `liq_score`). Charts keep at least one year. There is no intraday print. SOFR−IORB remains the most timely market-price input.

**Monthly** (`margin_debt`, `insider_ratio`). Margin debt is quiet until the 15th–25th, then the previous month is checked every 2 hours; from the 22nd that month is expected to be present. The insider ratio is checked every 2 hours until `as_of` is the current month, then left alone. The Google News headline keeps the latest month in the feed. A month older than the stored print, a month more than one ahead of today, a value outside 0.05–2.50, or a reading more than triple the stored print is ignored.

Scheduled snapshots also pause on the NYSE holiday list in `refresh_plan.py`. The button does not.

Existing `payload.metrics` keys still use `value` and `as_of`. Liquidity keys were added beside them: `walcl`, `tga`, `rrp`, `reserves`, `srf`, `hy_oas`, `nfci`, `net_liq`, `liq_score`. Dollar cards also carry `display_override`, `liquidity_sign` (+1 when a rise is easier liquidity), and `chart_style: long`. `net_liq` adds `change_1w` and `change_4w`. `liq_score` adds `score_band`, `weighted_z`, `contributions`, and the method text. Each metric also carries `cadence`, `freshness` (`live`, `last_close`, or `official`), and, when we have them, `quote_ts`, `fetched_at`, `session`, `yahoo_symbol`, and `spot_code`. `payload.order`, `payload.derived` (`fomc_implied`, `vix_ratio`, the spreads), `value`, and `as_of` stay where they are. `payload.refresh_id` and `payload.updated_at` are how a caller tells a refresh finished.

## The refresh button

The button does not wait for GitHub. It asks the browser for the live symbols and leaves the official series on the last published print.

Yahoo's chart host does not send `Access-Control-Allow-Origin`, so the page cannot call it directly. The button races verified free CORS proxies in parallel via `Promise.any` (4s timeout each):

1. `https://proxy.cors.dev/` in front of `https://query1.finance.yahoo.com/v7/finance/spark` (one request for every Yahoo symbol, including the ZQ contracts already in `data.json`).
2. `https://corsproxy.net/?u=` in front of `https://query2.finance.yahoo.com/v7/finance/spark`.
3. `https://cors.tools/proxy?url=` in front of `https://query1.finance.yahoo.com/v7/finance/spark`.

Spot gold, silver, and copper come straight from `https://api.gold-api.com/price/{XAU|XAG|HG}`, which sends `Access-Control-Allow-Origin: *`, with an 8-second timeout and one retry. No proxy and no key. If that call fails, the card keeps the previous spot and the button names the metal and transport (`gold-api.com`); it does not silently substitute the futures price.

The button locks on the press: it is disabled, greyed, outlined, and a ring spins beside the label. Any failed keys are automatically retried once after 3 seconds. Successful live quotes are persisted in `sessionStorage` so a page reload keeps fresher browser quotes. It unlocks only after every live request (and any auto-retry) has settled. A total or partial failure names the failed transport in the note under the button along with the elapsed seconds.

That browser check, with Globex open and the equity session closed, moved WTI from 83.15 (badge 收盤, as_of 2026-12-04) to 83.82 (badge 即時, as_of 2026-12-06), gold from 3795.15 to 3762.40, and the Brent−WTI spread from +$8.48 to +$8.57. VIX stayed 21.67, badged 收盤.

While the button is locked, the 30-minute countdown and the background reload of `data.json` do not clear it or overwrite a newer quote.

## Full refresh for the 08:32 ET premarket read

`workflow_dispatch` on `.github/workflows/update-dashboard.yml` refetches every metric, deploys Pages, and writes the id you supply into `refresh_id`, `payload.refresh_id`, and `payload.last_full_refresh = {id, at}`. `payload.refresh_mode` is `"full"`. Because a subsequent scheduled `due` run advances `payload.refresh_id` while preserving `payload.last_full_refresh`, callers should match `payload.last_full_refresh.id == $RID`. `payload.updated_at` (Asia/Taipei, `YYYY-MM-DD HH:MM:SS`) moves forward even if a number happened to match. A push deploy does not do this: push uses mode `due` and will not adopt your id.

The token needs permission to dispatch workflows on `hujeff45-9453/edo-macro-terminal` (`actions: write`). The call returns **204** with an empty body.

```bash
RID="premarket-$(date -u +%Y%m%dT%H%M%SZ)"
DISPATCHED_AT=$(date -u +%Y-%m-%dT%H:%M:%SZ)

curl -fsSL -o /dev/null -w '%{http_code}\n' -X POST \
  -H "Authorization: Bearer $GITHUB_TOKEN" \
  -H "Accept: application/vnd.github+json" \
  -H "X-GitHub-Api-Version: 2022-11-28" \
  "https://api.github.com/repos/hujeff45-9453/edo-macro-terminal/actions/workflows/update-dashboard.yml/dispatches" \
  -d "{\"ref\":\"main\",\"inputs\":{\"mode\":\"full\",\"refresh_id\":\"${RID}\"}}"

# Poll for at least 6 minutes (360s). Check BOTH the Actions run status via API
# AND data.json (payload.last_full_refresh.id == $RID).
DEADLINE=$(( $(date +%s) + 360 ))
while (( $(date +%s) < DEADLINE )); do
  # 1. Inspect the workflow_dispatch run status via GitHub Actions API
  RUN_STATE=$(curl -fsSL \
    -H "Authorization: Bearer $GITHUB_TOKEN" \
    -H "Accept: application/vnd.github+json" \
    "https://api.github.com/repos/hujeff45-9453/edo-macro-terminal/actions/workflows/update-dashboard.yml/runs?event=workflow_dispatch&created=>=${DISPATCHED_AT}&per_page=5" \
    | python3 -c 'import json,sys; runs=json.load(sys.stdin).get("workflow_runs") or []; r=runs[0] if runs else {}; print(r.get("status",""), r.get("conclusion",""))')
  if [[ "$RUN_STATE" == *"failure"* || "$RUN_STATE" == *"cancelled"* ]]; then
    echo "workflow_dispatch run failed: $RUN_STATE" >&2
    exit 1
  fi

  # 2. Check published data.json (cache-busted) for payload.last_full_refresh.id
  GOT_ID=$(curl -fsSL -H 'Cache-Control: no-cache' \
    "https://hujeff45-9453.github.io/edo-macro-terminal/data.json?t=$(date +%s)" \
    | python3 -c 'import json,sys; p=json.load(sys.stdin)["payload"]; print((p.get("last_full_refresh") or {}).get("id") or p.get("refresh_id",""))')
  if [[ "$GOT_ID" == "$RID" ]]; then
    echo "Refreshed: $RID (run: $RUN_STATE)"
    break
  fi
  sleep 15
done
```

`refresh_id` is 1–80 characters from `[A-Za-z0-9._:-]`. An id outside that set is ignored and the run generates `full-YYYYmmddTHHMMSSZ` instead, which is harder to match, so send a compliant id.

Poll for **at least 6 minutes** (360s+) to cover runner queue, upstream HTTP retries (up to the 150s fetch deadline), Pages deployment, and CDN propagation. Always check the GitHub Actions run status via API (`GET /repos/hujeff45-9453/edo-macro-terminal/actions/workflows/update-dashboard.yml/runs?event=workflow_dispatch&per_page=5`) alongside `data.json`, and verify `payload.last_full_refresh.id` so a concurrent or later `due` poll cannot mask a forced refresh.

EFFR for the previous business day is published around **09:00 ET**. A full refresh at **08:32 ET** on Monday still has Thursday's rate (Friday's rate posts Monday morning). Treasury's Friday close, the Cboe file, and the live quotes are already due at 08:32. Read EFFR again after 09:00 if that morning's print is required.

`value` and `as_of` on each metric are still the fields to curl. Live prices from the full refresh are the snapshot taken during the job, with `quote_ts` beside them. The button on the page is a later, separate quote and does not rewrite `data.json`.
