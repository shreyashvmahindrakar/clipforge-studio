# Candidate-selection profile

Run `python scripts/profile_candidates.py` from the repository root after setup.
The script creates a temporary SQLite database with 1,000 fully analysed
30-second segments (8.3 hours of synthetic timeline) and 2,000 synthetic
motion/audio events. It compares one recent worker pass with one explicit full
backfill pass, then removes the temporary database.

One run on the development machine measured 0.012 seconds for the recent pass
and 3.806 seconds for full backfill. These are wall-clock measurements of
candidate selection only. They exclude capture, decoding, transcription,
face tracking, rendering, and upload. They are a reproducible query/algorithm
check, not a throughput guarantee for long live streams.

Automatic analysis passes query a recent indexed source window and nearby
events. Manual candidate regeneration scans the full stored timeline so older
footage can be backfilled after configuration changes. Candidate history stays
bounded by the scoring policy. Full end-to-end long-run profiling with an
authorised stream and representative gaming footage remains necessary.
