> [!WARNING]
> **Disclaimer**
>
> This tool is provided as-is, without warranty of any kind, and is not an official or supported Sumo Logic product. It is not covered by Sumo Logic Support, SLAs or product documentation.
>
> Deletion requests created by this tool permanently remove data once they are approved and processed. Deleted data cannot be recovered by you or by Sumo Logic.
>
> You are responsible for:
> - Reviewing the filter expression, time range and every request before it is approved
> - Running `--dry-run` and a small test before any full run
> - Confirming that deleting the data meets your organization's retention, legal hold and compliance requirements
> - Securing the access keys used with this tool and removing them when the work is complete
>
>
> By using this tool, you accept full responsibility for any data deleted as a result.

# Sumo Logic Bulk Deletion Request Creator

`sumo_bulk_deletion_requests.py` creates Sumo Logic data deletion requests in bulk. You give it a filter expression and a time range. It runs a batching search through the Search Job API, splits the matching data into batches that each stay under the per-request message limit, and creates one deletion request per batch through the Data Deletion Rules API, named in sequence (`<base>-PART1`, `<base>-PART2`, and so on).

Use it when the data you need to delete is larger than the per-request message limit, so it has to be split into many time-bounded requests.

The script only **creates** requests. Nothing is deleted until each request is approved in the Sumo Logic UI by the required number of reviewers.

---

## How it works

1. You enter the filter expression and time range for the data to delete.
2. The script adds the batching logic to your filter and runs it as a search job. The search counts matching messages per second and groups them into batches under the batch size (900,000 by default).
3. The script reads the batches straight from the search results and builds one deletion request per batch, using the same filter expression. The batches are also saved to a CSV as a record and for reruns.
4. After you confirm, it creates the requests, one every 5 seconds.
5. Reviewers approve the requests in the UI.

You can also skip the search and load a batches CSV you exported earlier. See [Using a CSV instead of the search](#using-a-csv-instead-of-the-search).

---

## Requirements

**Sumo Logic**

- Log Search Data Deletion enabled for the org (**Administration > Account Security Settings > Policies** in the new UI, **Administration > Security > Policies** in the classic UI). If the setting is missing from the UI, the feature has to be provisioned by Sumo Logic Support first.
- A role with **Manage Deletion Requests** (to create) and **View Deletion Requests**, plus permission to search the data being deleted.
- The Search Job API available on the org's plan.
- Reviewers with **Review Deletion Requests**. By default each request needs two approvers.
- An access ID and access key created by a user with that role. A key inherits its creator's permissions, so create a new key if a capability was added to the role after the key was made.

**Local machine**

- Python 3.8 or later. No third-party packages are needed.
- Network access to your deployment's API endpoint (for example `api.us2.sumologic.com`).

**Limits to plan around**

| Limit | Value |
|---|---|
| Messages per deletion request | 1,000,000 per the docs. Check with your account team whether this limit has been increased for your org. |
| Time range per request | 1 year maximum |
| Earliest deletable data | Ingested on or after February 1, 2024 |
| Request name | 127 characters |
| Reason | 255 characters |
| Filter expression | 15,000 characters |
| Out of scope | Audit and security indexes, including Cloud SIEM records |

The Data Deletion Rules API is marked Beta in Sumo Logic's API reference.

---

## Step 1: Create an access key

1. In Sumo Logic, go to **Administration > Security > Access Keys**.
2. Click **+ Add Access Key** and name it.
3. Copy the **Access ID** and **Access Key** right away. The key is shown only once.

Delete the key when the deletion work is finished.

---

## Step 2: Set up the terminal

**Mac or Linux**

```bash
cd ~/Downloads/sumo-bulk-deletion     # or wherever the script is
python3 --version
export SUMO_ACCESS_ID="your_access_id"
export SUMO_ACCESS_KEY="your_access_key"
```

**Windows (PowerShell)**

```powershell
cd $HOME\Downloads\sumo-bulk-deletion
python --version
$env:SUMO_ACCESS_ID="your_access_id"
$env:SUMO_ACCESS_KEY="your_access_key"
```

On Windows, use `python` instead of `python3` in every command below.

The environment variables only last for that terminal session. If you skip them, the script prompts for both and hides the key as you type.

---

## Step 3: Verify the connection

```bash
python3 sumo_bulk_deletion_requests.py --check
```

Choose your deployment when prompted. You can tell it from your login URL: `service.sumologic.com` is US1, `service.us2.sumologic.com` is US2, and so on.

| Result | Meaning |
|---|---|
| "Endpoint and credentials work" | Ready to continue. |
| 401 or 403 | The key's role is missing Manage Deletion Requests, or the key is wrong. |
| 404 `api_not_enabled` | Data deletion isn't enabled for the org yet. |
| 404 otherwise | Wrong deployment selected. |

Data deletion is disabled by default and has to be enabled before the API will accept requests. See the note in Sumo Logic's documentation: [Deletion Requests](https://www.sumologic.com/help/docs/manage/deletion-requests/#:~:text=Manage%20and%20View)-,NOTE,-By%20default%2C%20data)

---

## Step 4: Dry run

```bash
python3 sumo_bulk_deletion_requests.py --dry-run
```

The dry run runs the batching search and builds every payload, then prints them. It does **not** create any deletion requests.

**Prompts**

| Prompt | What to enter |
|---|---|
| Where do the batches come from? | `1` to run the batching search (default), `2` to load a CSV. |
| Deployment | Your org's deployment, by number or name (`us1`, `us2`, and so on). |
| Filter expression | The search that identifies the data to delete, for example `(_collector=example_collector) AND severity \| where severity = "INFO"`. Paste on one line, or enter several lines and finish with an empty line. Don't add the batching lines; the script adds them. |
| Time type | `1` Message Time (default) or `2` Receipt Time. Used for both the search and the deletion requests. |
| From / To | The search range, at most one year. Enter the whole range at the From prompt (`11/29/2026 7:13:01 AM to 12/02/2026 7:13:01 AM`) or each end separately. Accepted formats: `11/29/2026 7:13:01 AM` (same as the Sumo Logic time picker), `2026-11-29 07:13:01`, `2026-11-29T12:13:01Z` or with an offset like `-05:00`, epoch ms, `now`, or relative to now (`-30m`, `-24h`, `-7d`, `-2w`). |
| Time zone | Only asked when a time has no zone. Press Enter for this computer's local zone, or enter `UTC` or a name like `America/New_York`. Match the zone your Sumo Logic time picker uses. |
| Max messages per request (900000 is base limit) | Batch size. Defaults to 900,000, which is 10% under the documented limit. |
| Timeslice | `1` second (default), `2` minute or `3` hour. Smaller slices split batches more precisely. Use a larger slice if the search over a long range is too slow. |
| Base name | Shared prefix for every request, for example `origin-1234-202612-DEC`. |
| Starting part number | `1` for a fresh run. Use a higher number to continue a series. |
| Reason | Shown to approvers on every request. |
| Parsing | `1` Auto Parse (default) or `2` Manual. |

**Filter expression tips**

- Start with metadata (`_sourceCategory`, `_collector`, `_source`) before any pipes. The search runs faster and the deletion scope stays tight.
- Run the filter in the Sumo Logic UI over the same time range first, and confirm the results are exactly what you want deleted.
- Use Receipt Time only when the data has bad or backdated message timestamps and you know when it arrived.

**What the search does**

The script appends this to your filter expression and runs it over the time range you entered. The batch size and timeslice come from your answers.

```
<your filter expression>
| timeslice 1s
| count by _timeslice
| sort by _timeslice asc
| accum _count as running_total
| floor((running_total - _count) / 900000) as batch
| min(_timeslice) as batch_start_ms, max(_timeslice) as last_slice_ms, sum(_count) as batch_size, max(_count) as max_hour by batch
| last_slice_ms + 1000 as batch_end_ms
| formatDate(toLong(batch_start_ms), "yyyy-MM-dd'T'HH:mm:ss'Z'", "UTC") as batch_start
| formatDate(toLong(batch_end_ms), "yyyy-MM-dd'T'HH:mm:ss'Z'", "UTC") as batch_end
| fields batch, batch_start, batch_end, batch_size, max_hour
| sort by batch asc
```

If any single timeslice holds more messages than the batch size, that slice can't be split by time. The script stops and lists those slices. Narrow the filter expression and run again.

**Check the output before going live**

- The message total matches what you expect to delete.
- Names are in the expected format.
- `startMillis` and `endMillis` fall inside the range you searched.
- The `query` field is exactly the filter you intended.

---

## Step 5: Live run

```bash
python3 sumo_bulk_deletion_requests.py
```

The prompts are the same as the dry run. After the summary, the script asks for confirmation before it creates anything.

For a first run against a new org, start small: run it over a short time range that produces one or two batches. Confirm on the Deletion Requests page in the UI that the requests appear with the right names, time ranges and estimated message counts, then run the full range.

**During the run**

- Requests are created one every 5 seconds to stay within API rate limits.
- If the API returns 429 (rate limited), the script waits and retries up to 3 times.
- The batches from the search are saved as `deletion_batches_<timestamp>.csv` in the current folder.
- Any request that fails is written to a `..._FAILED_<timestamp>.csv` file in the same format. Fix the cause, then rerun with `--csv` and that file, setting the starting part number to the first failed part.

---

## Step 6: Approve and verify

1. Reviewers approve each request in the Deletion Requests page. Nothing is deleted before approval.
2. After the requests complete, run your filter expression over the same time range. It should return no results, or only what the filter intentionally left behind.
3. Deletion activity is recorded in the audit logs and can be reviewed by searching `_sourceCategory=deletionRule`.

Deletion is permanent. There is no recovery once a request is approved and processed.

---

## Using a CSV instead of the search

To create requests from batches you already have, such as a failed-rows file or a CSV exported from the UI:

```bash
python3 sumo_bulk_deletion_requests.py --csv /path/to/batches.csv
```

The CSV needs these columns: `batch_start`, `batch_end`, `batch_size`, `max_hour` (`batch_msgs` is accepted in place of `batch_size`). Timestamps can be ISO 8601 or epoch milliseconds. You'll be asked for the filter expression and time type; use the same ones as the search that produced the batches.

To build the CSV yourself, run the batching search in the Sumo Logic UI with your filter expression at the top, then export the results from the **Aggregates** tab.

---

## Troubleshooting

| Symptom | Fix |
|---|---|
| "Could not start the search" with 401 or 403 | The key's role can't run searches, or the Search Job API isn't on the org's plan. |
| Search ends in `CANCELLED` or `FORCE PAUSED` | The search was too large. Use a shorter time range or a larger timeslice. |
| "contain a single slice with more than N messages" | That timeslice is denser than the batch size and can't be split by time. Narrow the filter expression. |
| "found no matching messages" | Check the filter, the time range, and the time type. |
| "Unknown time zone" (CSV mode) | The prompt takes a zone name, not a number. Press Enter for UTC. If valid names like `America/New_York` also fail, run `pip install tzdata`. |
| Missing column error (CSV mode) | The CSV headers must include `batch_start`, `batch_end`, `batch_size` (or `batch_msgs`), and `max_hour`. |
| Request counts in the UI don't match `batch_size` | The filter expression or time type in the request differs from the batching search. |

---

## Example: live run

A complete live run that creates five deletion requests. Names, IDs and the query are placeholders.

<details>
<summary><strong>Show terminal output</strong></summary>

```console
$ python3 sumo_bulk_deletion_requests.py
================================================================
 Sumo Logic Bulk Deletion Request Creator
================================================================

Where do the batches come from?
  1. Run the batching search in Sumo Logic now (default)
  2. Load a CSV exported earlier
Choose a number: 1

Deployment
Pick the deployment your org is on. Your login URL tells you:
  service.sumologic.com = us1, service.us2.sumologic.com = us2, and so on.
   1. us1  https://api.sumologic.com
   2. us2  https://api.us2.sumologic.com
   3. eu   https://api.eu.sumologic.com
   4. de   https://api.de.sumologic.com
   5. ca   https://api.ca.sumologic.com
   6. au   https://api.au.sumologic.com
   7. ch   https://api.ch.sumologic.com
   8. jp   https://api.jp.sumologic.com
   9. kr   https://api.kr.sumologic.com
  10. fed  https://api.fed.sumologic.com
  11. esc  https://api.esc.sumologic.com
Choose a number or name: 1
Using SUMO_ACCESS_ID and SUMO_ACCESS_KEY from the environment.

Step 1: Data to delete
Enter the filter expression that identifies the data to delete. It is used
for the batching search and for every deletion request.
Allowed operators include where, parse, matches, lookup, contains, in, if.
Don't add timeslice or count; the batching lines are added for you.

Examples:
  _collector=bulk_ingest_collector
  _sourceCategory=prod/app/api AND _source="API Gateway Logs"
  _sourceCategory=prod/app/api | where severity = "INFO"
  _sourceCategory=prod/app/api "healthcheck"
  _sourceCategory=prod/app/api | parse "user_id=*," as user_id | where user_id = "test-user-01"

Test the filter in the Sumo Logic UI over the same time range first.
Paste it on one line, or enter several lines and finish with an empty line.
> (_collector=example_collector) AND severity | where severity = "INFO"
>
Time type (the API supports Message Time and Receipt Time):
  1. Message Time (default)
  2. Receipt Time
Choose a number: 1

Step 2: Time range
Enter From and To separately, or the whole range at the From prompt:
  11/29/2026 7:13:01 AM to 12/02/2026 7:13:01 AM
Accepted formats:
  11/29/2026 7:13:01 AM     same format as the Sumo Logic time picker
  2026-11-29 07:13:01       24-hour clock
  2026-11-29T12:13:01Z      with Z or an offset like -05:00 (no time zone prompt)
  now, -30m, -24h, -7d, -2w relative to now
From: 12/01/2026 3:00:00 PM to 12/01/2026 9:00:00 PM
To: 12/01/2026 9:00:00 PM
These times have no time zone. Enter 'local' for this computer's zone,
UTC, or a name like America/New_York. Match the zone your Sumo Logic
time picker uses.
Time zone (local is EST (UTC-05:00)) [local]:
  Range: 2026-12-01 20:00:00 UTC  to  2026-12-02 02:00:00 UTC

Step 3: Batch settings
Max messages per request (900000 is base limit) [900000]:
Timeslice (smaller slices split batches more precisely; larger slices run faster over long ranges):
  1. 1 second (default)
  2. 1 minute
  3. 1 hour
Choose a number: 1

Running batching search
(_collector=example_collector) AND severity | where severity = "INFO"
| timeslice 1s
| count by _timeslice
| sort by _timeslice asc
| accum _count as running_total
| floor((running_total - _count) / 900000) as batch
| min(_timeslice) as batch_start_ms, max(_timeslice) as last_slice_ms, sum(_count) as batch_size, max(_count) as max_hour by batch
| last_slice_ms + 1000 as batch_end_ms
| formatDate(toLong(batch_start_ms), "yyyy-MM-dd'T'HH:mm:ss'Z'", "UTC") as batch_start
| formatDate(toLong(batch_end_ms), "yyyy-MM-dd'T'HH:mm:ss'Z'", "UTC") as batch_end
| fields batch, batch_start, batch_end, batch_size, max_hour
| sort by batch asc

  Search job started (id 0A1B2C3D4E5F6A7B).
  Done Gathering Results   messages scanned:      3,559,663   42s
  Found 3,559,663 messages in 5 batch(es).
  Batches saved to /Users/you/Downloads/sumo-bulk-deletion/deletion_batches_20261202-090530.csv
  (kept as a record and for reruns; you don't need to open it)

Request naming
Enter the base name every request will share. The script adds
-PART1, -PART2, -PART3 and so on to the end of it, in batch order.
Example: base name 'origin-1234-2026004-MAY' produces
  origin-1234-2026004-MAY-PART1
  origin-1234-2026004-MAY-PART2
Base name: EXAMPLE-0000-2026-DEC
Starting part number [1]: 1

Reason
Enter the reason for these deletions. It is added as the description
(the Reason field) on every request, and approvers will see it.
Reason: Remove test data ingested in error

Options
Parsing:
  1. Auto Parse (default)
  2. Manual
Choose a number: 1

Summary
  Requests:     5  (EXAMPLE-0000-2026-DEC-PART1 to EXAMPLE-0000-2026-DEC-PART5)
  Time span:    2026-12-01 20:56:06 UTC  to  2026-12-02 01:30:09 UTC
  Messages:     3,559,663
  Parsing:      AutoParse    Time type: Message Time
  Filter:       (_collector=example_collector) AND severity | where severity = "INFO"

This will create 5 deletion request(s) at https://api.sumologic.com.
Estimated time: about 0 min 20 s. Nothing is deleted until the requests are approved.
Once approved, deleted data cannot be recovered.
Create them now? [y/N]: y

Creating requests
  [1/5] EXAMPLE-0000-2026-DEC-PART1  created  id=DELETE-00000000-0000000000001
  [2/5] EXAMPLE-0000-2026-DEC-PART2  created  id=DELETE-00000000-0000000000002
  [3/5] EXAMPLE-0000-2026-DEC-PART3  created  id=DELETE-00000000-0000000000003
  [4/5] EXAMPLE-0000-2026-DEC-PART4  created  id=DELETE-00000000-0000000000004
  [5/5] EXAMPLE-0000-2026-DEC-PART5  created  id=DELETE-00000000-0000000000005

Done
  Created: 5
  Failed:  0
  Approve the requests on the Deletion Requests page in Sumo Logic.
```

</details>
