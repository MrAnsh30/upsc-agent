# UPSC Daily Current-Affairs Agent — $0 Autonomous Pipeline

RSS news → free LLM filing + summaries → **five PDFs in your Google Drive** (`GS1`, `GS2`, `GS3`, `GS4`, `Newspaper Article`)
→ four narrated vertical videos → YouTube Shorts + Instagram Reels, every day, on GitHub Actions. No paid service anywhere.
Google Sheets is **not used any more**.

## 1. How it works

```
GitHub Actions cron (00:30 UTC = 06:00 IST)
 1. fetch_and_cluster.py   every feed -> every story stored (nothing dropped silently)
        Gemini files each story under ONE of: GS1 | GS2 (international relations under its own heading) | GS3 | GS4 |
        Newspaper Article (editorials, opinion, explainers) | Other stories (headline index, no summary)
        summary failed? -> stored as "needs summary" (headline + link) and retried next run
        -> data/days/<date>.json  -> pdf_builder.py (5 PDFs) -> drive_store.py (same Drive files, same share link)
 2. video_generator.py     V1 GS1+GS2 (no IR) · V2 GS3+GS4 · V3 Newspaper Articles · V4 International Relations
 3. uploader.py            YouTube Shorts + Instagram Reels, caption carries the Drive folder link on its own line
 4. cleanup.py             deletes videos after 10 days (never touches the PDFs)
 5. final_report.py        checklist + coverage table + cycle log (also shown in the run summary)
```

### The 5-day cycle (`cycle.py`, Asia/Kolkata dates)
- **tumbling (default):** Day 1-5 add to the PDFs; on Day 6 the stored days are cleared and a new cycle starts at Day 1.
  `CYCLE_MODE=sliding` keeps instead the last 5 days at all times. Same-day reruns change nothing twice.
- Every reset is written to `data/reset_log.json` and the run report. `ARCHIVE_OLD_CYCLES=1` copies the old PDFs to `Drive/Archive` first.

### Nothing is lost, nothing is repeated
- Duplicate prevention: story IDs (hash of the link) are remembered 30 days in `data/seen_ids.json`; the same title is never filed twice in a day.
- Coverage check in every report: for each feed, *returned = filed + duplicates + old news*. A mismatch is reported as an error.
- Summaries are in our own words with a link to the original; article text is never copied (copyright).

## 2. Files

| File | Role |
|---|---|
| `fetch_and_cluster.py` | Fetch all feeds, file + summarise with Gemini, save the day, rebuild PDFs, upload to Drive (`--bootstrap` = only create folder + PDFs) |
| `store.py` | Day files, seen IDs, topic index, filing rules, which video a story belongs to |
| `cycle.py` | 5-day tumbling / sliding cycle and reset log |
| `pdf_builder.py` | Builds the 5 PDFs with reportlab |
| `drive_store.py` | Google Drive upload (REST): folder, replace PDFs in place, verify, share |
| `get_drive_refresh_token.py` | One-time local helper for the Drive login |
| `video_generator.py` / `uploader.py` / `cleanup.py` | Videos, publishing, deletion after 10 days |
| `final_report.py` | Final validation checklist and report |
| `retention.py`, `state_store.py`, `common.py` | Date helpers, published-video record, shared helpers + Gemini client |
| `.github/workflows/daily.yml` | The daily pipeline |

Data committed back to the repo by the workflow: `data/days/`, `data/seen_ids.json`, `data/topic_index.json`, `data/reset_log.json`,
`state/cycle.json`, `state/drive.json` (Drive folder/file IDs), `state/published.json`.

## 3. One-time setup (≈ 30 minutes for Drive; YouTube/Instagram/Cloudinary/Gemini as before)

**A. Drive.** Cloud Console → project → enable **Google Drive API** → OAuth consent screen: External, add yourself as test user, then
**Publish app** (In production; in *Testing* the token expires in 7 days) → Credentials → OAuth client ID → *Desktop app* → download
`client_secret.json` → `pip install google-auth-oauthlib && python get_drive_refresh_token.py`, sign in with the Google account that
should own the folder → add the three secrets `DRIVE_CLIENT_ID`, `DRIVE_CLIENT_SECRET`, `DRIVE_REFRESH_TOKEN`
(*Settings → Secrets and variables → Actions*). The app only sees files it creates itself (`drive.file` scope).

**B. Create the folder.** Actions → *UPSC daily agent* → **Run workflow** → tick **bootstrap_drive** only. This creates the Drive folder
**UPSC Current Affairs** with the five PDFs (public "anyone with the link can view" unless you set repo variable `DRIVE_PUBLIC_LINK=0`).
The folder link is printed in the log and used in every caption.

**C. Gemini** (`GEMINI_API_KEY`), **images** (`PEXELS_API_KEY`), **YouTube** (`get_youtube_refresh_token.py`, secrets `YT_*`),
**Instagram** (`IG_USER_ID`, `IG_ACCESS_TOKEN`), **Cloudinary** (`CLOUDINARY_*`): unchanged from before.

**D. Test.** Run the workflow with preview *unticked* and both upload boxes *unticked*: PDFs update, videos are made, nothing is posted.

## 4. Tuning knobs
Repo *Variables*: `DRIVE_FOLDER_NAME`, `DRIVE_PUBLIC_LINK`, `CYCLE_MODE` (`tumbling`/`sliding`), `ARCHIVE_OLD_CYCLES`.
Workflow env: `WINDOW_DAYS` (5), `MAX_ITEMS` (150), `ITEMS_PER_BATCH` (6), `LOOKBACK_HOURS` (30), `MAX_VIDEOS` (4), `ITEMS_PER_VIDEO`,
`TTS_VOICE`, `GEMINI_MODEL`, `YT_PRIVACY`, `UPLOAD_YT`, `UPLOAD_IG`.

## 4b. Deleting videos by hand (Actions -> Run workflow)
| delete_mode | What it does | Needs `delete_confirm` |
|---|---|---|
| `normal` (default; always used by the daily run) | deletes only videos older than 10 days | nothing |
| `older` | **Delete older videos**: deletes videos published more than `older_than_days` days ago (default 2) and **keeps the newer ones** | `DELETE` |
| `all` | **Delete all videos** | `DELETE ALL` |

Safety: with the confirmation box empty or wrong, `older` and `all` only print what *would* be deleted (a dry run). `older` refuses if it
would delete every video (the newest included). Times are compared in UTC, so IST/UTC differences cannot shift the cutoff; a video with an
unreadable time is never deleted. Instagram may refuse API deletes; the log then lists the Reel links to delete by hand.

## 5. Local test
```bash
pip install -r requirements.txt
for m in cycle store pdf_builder drive_store retention; do python $m.py; done; python cleanup.py --selftest      # offline self-tests
GEMINI_API_KEY=... PREVIEW_MODE=1 python fetch_and_cluster.py   # PDFs are built into output/pdf, Drive untouched
```

## 9. Honest limitations (please read)

| Issue | Reality | What to do |
|---|---|---|
| **YouTube API audit** | Videos uploaded through an *unverified* API project are locked to **private** until Google audits the project. | Apply via YouTube's API Compliance Audit form (free, takes days–weeks). Until then, uploads work but stay private. |
| **YouTube quota** | 10,000 units/day; an upload costs ~1,600 → about 6 uploads/day. | `MAX_VIDEOS=5` stays inside it. |
| **Instagram prerequisites** | Needs a Professional account + Facebook Page + Meta app. Reels publishing is rate-limited (≈100 API posts/24h). Graph API versions expire periodically. | Bump `GRAPH_VERSION` when Meta announces a deprecation; long-lived tokens still need occasional refresh—monitor failures. |
| **News copyright** | Newspaper (The Hindu, Hindustan Times, Times of India and others) text and photos are copyrighted. The pipeline uses them only as *input*, writes original-wording summaries, links the source, and never uses their photos (Wikimedia/Pexels/Unsplash only, credits added to descriptions). | Keep summaries short and transformative; PIB (government) is the safest source. Get legal advice before monetising. |
| **Feed access** | Some publishers/PIB block cloud IPs or change feed URLs. | Failed feeds are skipped with a warning; edit `FEEDS`. If PIB blocks GitHub IPs, add alternate feeds. |
| **LLM accuracy** | Free LLMs can mis-summarise or mis-judge "concluded". | Spot-check the PDFs weekly. Conclusion detection is deliberately conservative (ceasefire ≠ end). |
| **"Zero human intervention"** | One-time OAuth consent and Meta setup are unavoidable; tokens occasionally need renewal. | Treat failed Actions runs as the alert (GitHub e-mails you). |
| **Free-tier limits change** | Gemini/Pexels/Cloudinary/Actions limits and model names change. | Check current limits; the pacing/model name are env-configurable. |
| **Back-ups** | The 5-day reset deletes old days from the PDFs and from `data/days/`. | Set `ARCHIVE_OLD_CYCLES=1` to copy the old PDFs into `Drive/Archive` before a reset; git history also keeps every old day file. |
| **Drive sign-in** | The Drive refresh token dies after 7 days if the Google OAuth app is left in *Testing*. | Publish the app (*In production*) once. `invalid_grant` in the log means exactly this. |
| **Instagram links** | Captions can't be tapped. | The Drive link is printed on its own line to copy; put it in your bio too. |

## QA agent (checks every script before the video is made)

`qa_agent.py` runs automatically inside `video_generator.py`, for every video, before the voice and video are made. It checks
spelling, how the voice will read the words (acronyms, numbers, pauses) and simple everyday Hindi, and fixes what it finds.
Every AI change is verified first: numbers, qualifiers ("proposed", "only") and length must stay the same, otherwise the original
wording is kept. A wrong number keeps the video off Instagram. The full audit (status, corrections, voice fixes, simple-word table
and the final script for each video) is in `qa_report.md` in the run's output artifact, and a summary line is in the daily report.
It cannot listen to audio: it fixes the text the voice reads and checks the finished audio for speaking pace and a robotic fallback voice.
Switch it off with `QA_ENABLED=0`, or keep only the local checks with `QA_USE_AI=0`. Test offline: `python qa_agent.py --selftest`.

## Priority ranking and [VIDEO FEATURE]

The AI gives every useful story a priority from 1 to 10 (national or global impact, urgency, public and UPSC relevance) in the same
call that files it. Each video then takes the highest-priority stories of its topic (up to `ITEMS_PER_VIDEO`, default 5), one per
issue first, most important first. Ties are broken the same way every run, never at random. Every story still goes into the Drive
PDFs, sorted with the video stories on top, and the ones made into videos carry **[VIDEO FEATURE]** and their priority. The ranked
list with a one-line hook and the reason for each pick is in `priority_topics.md` in the run output and in section 4b of the daily report.
