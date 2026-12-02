# Disclaimer
Provided as-is, not an officially supported Sumo Logic product, test with --dry-run first, and deletions are permanent once approved.

# Sumo Logic Bulk Deletion Request Creator

`sumo_bulk_deletion_requests.py` creates Sumo Logic data deletion requests in bulk through the Data Deletion Rules API. You give it a CSV of time ranges and one filter expression, and it creates one deletion request per CSV row, named in sequence (`<base>-PART1`, `<base>-PART2`, and so on).

Use it when the data you need to delete is larger than the per-request message limit, so it has to be split into many time-bounded requests.

The script only **creates** requests. Nothing is deleted until each request is approved in the Sumo Logic UI by the required number of reviewers.

---

## How it works

1. A Sumo Logic search counts the target messages per second and groups them into batches that each stay under the deletion request limit.
2. You export those batches to CSV.
3. The script reads the CSV, prompts for a name, reason, filter expression and options, and creates one deletion request per row.
4. Reviewers approve the requests in the UI.

---

## Requirements

**Sumo Logic**

- Log Search Data Deletion enabled for the org (**Administration > Account Security Settings > Policies** in the new UI, **Administration > Security > Policies** in the classic UI). If the setting is missing from the UI, the feature has to be provisioned by Sumo Logic Support first.
- A role with **Manage Deletion Requests** (to create) and **View Deletion Requests**.
- Reviewers with **Review Deletion Requests**. By default each request needs two approvers.
- An access ID and access key created by a user with that role. A key inherits its creator's permissions, so create a new key if the capability was added to the role after the key was made.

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

## Step 1: Build the batch CSV

Run this in Sumo Logic. Put your deletion filter expression at the top, set the search time range to cover the data, and set the batch size (`900000` below) to about 10% under the deletion request limit.

```
<your filter expression here>
// SET BATCH SIZE TO 10% LESS THAN DELETION REQUEST LIMIT
// BATCH_END OFFSET MUST MATCH THE TIMESLICE (1s = 1000, 1m = 60000, 1h = 3600000)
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

Before exporting:

- **Check `max_hour`.** With 1-second slices it holds the busiest single second in each batch. If any row is over the batch size, that second can't be split by time and the filter needs to be narrowed instead.
- **Check `batch_size`** on every row is under the request limit.

Export the results to CSV from the **Aggregates** tab. The script needs these columns: `batch_start`, `batch_end`, `batch_size`, `max_hour`. It also accepts `batch_msgs` in place of `batch_size`. Timestamps can be ISO 8601 or epoch milliseconds.

Use the **same filter expression** in the script that you used in this search, so the requests delete exactly what was counted.

---

## Step 2: Create an access key

1. In Sumo Logic, go to **Administration > Security > Access Keys**.
2. Click **+ Add Access Key** and name it.
3. Copy the **Access ID** and **Access Key** right away. The key is shown only once.

Delete the key when the deletion work is finished.

---

## Step 3: Set up the terminal

**Mac or Linux**

```bash
cd ~/Downloads            # or wherever the script is
python3 --version
export SUMO_ACCESS_ID="your_access_id"
export SUMO_ACCESS_KEY="your_access_key"
```

**Windows (PowerShell)**

```powershell
cd $HOME\Downloads
python --version
$env:SUMO_ACCESS_ID="your_access_id"
$env:SUMO_ACCESS_KEY="your_access_key"
```

On Windows, use `python` instead of `python3` in every command below.

The environment variables only last for that terminal session. If you skip them, the script prompts for both and hides the key as you type.

---

## Step 4: Verify the connection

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

## Step 5: Dry run

```bash
python3 sumo_bulk_deletion_requests.py --dry-run
```

The script walks through every prompt and prints each payload it would send, without sending anything.

**Prompts**

| Prompt | What to enter |
|---|---|
| CSV path | Full path to the export. On a Mac you can drag the file into the terminal. |
| Base name | Shared prefix for every request, for example `origin-1234-202612-DEC`. No trailing spaces. |
| Starting part number | `1` for a fresh run. Use a higher number to continue a series. |
| Reason | Shown to approvers on every request. |
| Filter expression | Same expression used in Step 1. Paste on one line, or enter several lines and finish with an empty line. |
| Parsing | `1` Auto Parse (default) or `2` Manual. |
| Timestamp type | `1` Message Time (default) or `2` Receipt Time. Match what the Step 1 search used. |
| Time zone | Only asked when the CSV has timestamps without an offset. Enter a zone **name** such as `UTC` or `America/New_York`, or press Enter for UTC. The Step 1 query outputs UTC (`Z`) timestamps, so this prompt won't appear for it. |

**Check the output before going live**

- Names are in the expected format with no stray spaces.
- `startMillis` and `endMillis` match the CSV rows. Convert a couple with any epoch converter and compare them with the CSV.
- Each range's end equals the next range's start, except where there's a real gap in the data.
- The `query` field is exactly the filter you intended.

---

## Step 6: Live run

Start small. Make a copy of the CSV with only the first two rows and run:

```bash
python3 sumo_bulk_deletion_requests.py
```

Confirm on the Deletion Requests page in the UI that both requests appear with the right names, time ranges and estimated message counts. Then run the rest of the CSV, setting **Starting part number** to `3` so the names continue the series.

**During the run**

- Requests are created one every 5 seconds to stay within API rate limits.
- If the API returns 429 (rate limited), the script waits and retries up to 3 times.
- Any row that fails is written to a new CSV in the same folder, in the same format as the input. Fix the cause, then rerun with that file and the matching starting part number.

---

## Step 7: Approve and verify

1. Reviewers approve each request in the Deletion Requests page. Nothing is deleted before approval.
2. After the requests complete, rerun the Step 1 search over the same time range. It should return no results, or only what the filter intentionally left behind.
3. Deletion activity is recorded in the audit logs and can be reviewed by searching `_sourceCategory=deletionRule`.

Deletion is permanent. There is no recovery once a request is approved and processed.

---

## Troubleshooting

| Symptom | Fix |
|---|---|
| "Unknown time zone" at the time zone prompt | The prompt takes a zone name, not a menu number. Press Enter for UTC. If valid names like `America/New_York` also fail, run `pip install tzdata`. |
| Missing column error on load | The CSV headers must include `batch_start`, `batch_end`, `batch_size` (or `batch_msgs`), and `max_hour`. Rename the column in the CSV or the search. |
| Request counts in the UI don't match `batch_size` | The filter expression in the script differs from the one in the Step 1 search, or the timestamp type doesn't match. |
| Last few messages not deleted | The final row's `batch_end` may land exactly on the last message's second. Add one second to the last row and create one more request for it. |


---

## Example: live run

A complete live run that creates five deletion requests. Names, paths, IDs and the query are placeholders.

<details>
<summary><strong>Show terminal output</strong></summary>

```console
$ python3 sumo_bulk_deletion_requests.py
================================================================
 Sumo Logic Bulk Deletion Request Creator
================================================================

Step 1: CSV file
Enter the full path to the exported CSV. You can drag the file into this window.
CSV path: /Users/you/Downloads/search-results-2026-12-02T09_00_00.000-0800.csv
  Loaded 5 row(s) from search-results-2026-12-02T09_00_00.000-0800.csv

Step 2: Naming convention
Enter the base name every request will share. The script adds
-PART1, -PART2, -PART3 and so on to the end of it, in CSV row order.
Example: base name 'origin-1234-2026004-MAY' produces
  origin-1234-2026004-MAY-PART1
  origin-1234-2026004-MAY-PART2
Base name: EXAMPLE-0000-2026-DEC
Starting part number [1]: 1

Step 3: Reason
Enter the reason for these deletions. It is added as the description
(the Reason field) on every request, and approvers will see it.
Reason: Remove test data ingested in error

Step 4: Filter expression
Enter the filter expression that identifies the data to delete. The same
expression is used for every request; only the time range changes per row.
Allowed operators include where, parse, matches, lookup, contains, in, if.
Paste it on one line, or enter several lines and finish with an empty line.
> (_collector=example_collector) AND severity | where severity = "INFO"
>

Step 5: Options
Parsing:
  1. Auto Parse (default)
  2. Manual
Choose a number: 1
Timestamp the CSV time ranges refer to (the API supports Message Time and Receipt Time):
  1. Message Time (default)
  2. Receipt Time
Choose a number: 1
Time zone for CSV timestamps that have no offset (epoch values ignore this) [UTC]:

Summary
  Requests to create : 5
  First              : EXAMPLE-0000-2026-DEC-PART1  (2026-12-01 20:56:06 UTC to 2026-12-01 20:57:15 UTC)
  Last               : EXAMPLE-0000-2026-DEC-PART5  (2026-12-02 01:30:01 UTC to 2026-12-02 01:30:09 UTC)
  Reason             : Remove test data ingested in error
  Filter             : (_collector=example_collector) AND severity | where severity = "INFO"
  Pacing             : 1 create every 5s (about 0 min 25s)

Sumo Logic connection
Which deployment is the org on?
  1. US1  https://api.sumologic.com (default)
  2. US2  https://api.us2.sumologic.com
  3. EU   https://api.eu.sumologic.com
  4. DE   https://api.de.sumologic.com
  5. CA   https://api.ca.sumologic.com
  6. AU   https://api.au.sumologic.com
  7. CH   https://api.ch.sumologic.com
  8. JP   https://api.jp.sumologic.com
  9. KR   https://api.kr.sumologic.com
  10. FED  https://api.fed.sumologic.com
  11. ESC  https://api.esc.sumologic.com
Choose a number: 1

Checking GET https://api.sumologic.com/api/v1/dataDeletionRules ...
Endpoint and credentials work.

No existing requests returned. Full response:
{
  "deletionRulesList": [],
  "next": null
}

Once approved, deleted data cannot be recovered.
Create 5 deletion request(s) now? [y/N]: y

[1/5] Creating EXAMPLE-0000-2026-DEC-PART1 ... EXAMPLE-0000-2026-DEC-PART1 has been created (id DELETE-00000000-0000000000001)
[2/5] Creating EXAMPLE-0000-2026-DEC-PART2 ... EXAMPLE-0000-2026-DEC-PART2 has been created (id DELETE-00000000-0000000000002)
[3/5] Creating EXAMPLE-0000-2026-DEC-PART3 ... EXAMPLE-0000-2026-DEC-PART3 has been created (id DELETE-00000000-0000000000003)
[4/5] Creating EXAMPLE-0000-2026-DEC-PART4 ... EXAMPLE-0000-2026-DEC-PART4 has been created (id DELETE-00000000-0000000000004)
[5/5] Creating EXAMPLE-0000-2026-DEC-PART5 ... EXAMPLE-0000-2026-DEC-PART5 has been created (id DELETE-00000000-0000000000005)

================================================================
 Created: 5    Failed: 0
================================================================
Created log: /Users/you/Downloads/search-results-2026-12-02T09_00_00.000-0800_created_20261202-090530.csv
...full output...
```

</details>
