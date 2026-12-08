# rag-docker roadmap

Last updated 2026-12-03.

This is a general guide to the new features and updates planned for rag-docker. It is not a
commitment: plans change, and work can move, grow, shrink or be dropped.

## How to read it

Each theme says roughly when its work is expected:

- **Next:** planned for the next feature release.
- **Later:** planned after that.
- **Exploring:** wanted, but not yet scheduled.

There are no dates or release numbers here on purpose.

## Developer experience, testing and documentation

**Next.** Making the project easier to trust and to work on:

- documentation that matches what the code actually does;
- closing gaps in the automated tests, and a sturdier test setup and build checks;
- finishing the optional monitoring (sending traces and measurements to a monitoring tool).

**Exploring:** keeping third-party components up to date as soon as the projects they depend on
allow it.

## Retrieval and answer quality

**Later.** Better answers, and a way to show they are better:

- measuring answer quality against approved test question sets, so changes can be compared;
- finding better passages: a second ranking step that picks the best passages before the answer
  is written, keeping the exact words of a question in the search with fewer language model calls
  per question, and refinements to how documents are split and indexed (some adopted only if
  measurement shows they help);
- more natural answers: answers that appear as they are written instead of all at once, and
  follow-up questions that remember the conversation;
- a newer model server, with a choice of model sizes.

## Documents

**Later.**

- Settings and clear warnings for reading scanned PDFs, so a PDF that yields little text is
  flagged rather than stored silently.
- Listing and deleting single documents in a collection.

## Operations and backups

**Later.** Backing up and restoring a whole instance in one step, with guidance on running
backups on a schedule.

## Platforms

**Exploring.** Supporting Windows and standard (x86) Linux machines as well as Apple Silicon Macs.

## Integrations

**Exploring.** Bringing back the parked MCP server, behind sign-in. MCP (Model Context Protocol)
is a common way for AI assistants and tools to ask another system for information; it would let
them query rag-docker's collections.

## What it can't do today

What the current release can't do is listed in the Limitations section of
[FEATURES.md](FEATURES.md#limitations). Only the work described above is planned; a limitation
not mentioned here has no planned work yet.

Open feature requests are on GitHub:
[open enhancement issues](https://github.com/mikesilvers/rag-docker/issues?q=is%3Aissue+is%3Aopen+label%3Aenhancement).
