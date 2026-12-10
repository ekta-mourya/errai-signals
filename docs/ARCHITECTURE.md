# Architecture

```
 logs (BLF ASC TRC candump CRTD CSV)  DLT (.dlt)   MDF4 (.mf4)    DBC
        |                               |              |           |
   readers.py                        dlt.py          mdf.py   architecture.py
   (stream, count what is skipped)      |              |           |
        |                               |              |           |
   ingest.py ---> Parquet + *.quality.json              |           |
        |                               |              |           |
   windows.py   per message, per second features + learned baseline
        |                                                          |
     rca.py     deviation flags -> Ochiai ranking -> suspects ---->|
        |                          + next test                     |
   language.py  numbered facts (suspect, DBC context, DLT, data quality)
        |             -> brief.md   (template, or a local model, then checked)
   timeline.py  -> timeline.svg
```

## Why these choices

**One table for all frame logs.** A frame is `(time, bus, id, length, payload, label)`. The payload of a classic
CAN frame is packed into one 64-bit integer, so tests over millions of frames are numpy operations. The raw
table is the source of truth; decoding with a DBC is a view on it, so a wrong DBC can be replaced without re-reading logs.

**Parquet with zstd.** 8.5x smaller than the text logs in the public sets, column-readable, and row-group
statistics let the analysis read only the slice of time it needs.

**Time slices, not whole logs.** Baseline learning and healthy-flag counting walk the log one hour (3,600
one-second windows) at a time. Memory is set by the slice and the chunk, not the log: 3.8 GB took 537 MB to ingest and 465 MB to analyse.

**Nothing is deleted.** Out-of-order frames, duplicates, silent gaps and unreadable rows are counted and
reported in the brief. Ids damaged by spreadsheet exports (`1E3` stored as `1.00E+03`) cannot be recovered
reliably, so they are skipped and counted, never guessed.

**Ranking by contrast, not by a score on its own.** A message that deviates in the failing seconds and not in healthy
seconds ranks above one that deviates everywhere. That is what Replay does with tests and code lines.

## The language layer (architecture briefs and notes)

Inputs: the ranked suspects, the DBC (who sends the message, how often, who reads each signal), the DLT log
(what ECU software reported near the failure), and the data-quality report.

1. `build_facts` turns them into short numbered facts. Every number the brief may ever quote is in a fact.
2. `render_template` writes the brief from fixed sentence templates. No model needed.
3. Optionally, a local language model (any server with an OpenAI-compatible `/v1/chat/completions`:
   llama.cpp, vLLM, Ollama) is asked to rewrite the facts as a short brief. The reply is accepted only if
   (a) every number and message id in it appears in a fact, and (b) it cites fact ids. Otherwise the template
   brief is used and the rejected text is kept in `findings.json` for review.
4. `architecture_notes` writes notes from a DBC alone: each ECU's messages and cycle times, whose messages
   the most other ECUs read, and, if a log is given, declared against observed rate. Sample:
   [examples/architecture_notes_ford.md](../examples/architecture_notes_ford.md).

What the model is not allowed to do: add a number, add a message id, name a cause the facts do not name,
or recommend a code change. This is checked in code, with tests, not only requested in the prompt.

What it cannot yet do: write notes about architecture that is not in a DBC (AUTOSAR ARXML, SysML or
documents). That input is the next addition and is waiting on what the Schaeffler team has.

## Where Replay and Trace connect

Replay ranks code lines for a failing test; Trace links requirements to architecture. A suspect message
names a sender ECU (from the DBC); that ECU names a software component; Replay can then rank functions in
that component's tests and Trace can list the requirements that component derives from. The first link
(message to ECU) is built. The other two are interfaces to build once a customer provides the component mapping.

## Two rankings

`rca.locate` ranks message ids from timing and payload bits (`windows.py`). With a DBC, `signals.locate_signals` ranks
them again from decoded values: what a masquerade (an impostor keeping the timing) changes. Both use `rca.rank_flags`:
Ochiai over failure windows against healthy windows plus the failing log's own earlier windows (self-reference). The
brief states the signal-level lead and whether it agrees with the message-level one.
