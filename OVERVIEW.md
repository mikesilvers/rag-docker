# rag-docker: an overview

A plain-language overview of rag-docker for business readers. It describes release v1.4.0 and was
written on 2026-12-03. Everything here comes from [FEATURES.md](FEATURES.md), the technical list
of what the release does and doesn't do, checked against the code. If the two ever disagree,
FEATURES.md is right.

## What it is

rag-docker is an open-source system that answers questions about your own documents. You add
your documents, ask a question in plain words, and get an answer with a list of the passages it
came from, so you can check it.

It is a **RAG** system. RAG stands for "retrieval-augmented generation": before an AI writes an
answer, the system first looks up the most relevant passages in your documents and gives the AI
only those to work from.

The AI is a **language model**: a program trained on large amounts of text that can read a
question and write an answer in ordinary sentences. In rag-docker, the language model runs on
your own computer, not on someone else's.

Everything runs inside **Docker**, a widely used tool that packages software into self-contained
parts that start and stop together.

**Who it's for:** organizations that want answers from their own documents without sending those
documents to an outside AI service. Someone comfortable with Docker and the command line sets it
up; after that, people use it through a web page.

## The problem it solves

- Answers are often spread across many documents, and finding them by hand takes time.
- Sending private documents to a cloud AI service may not be acceptable to the organization or its
  clients.

rag-docker keeps the documents, the search and the AI on a machine the organization controls.

## How it works

1. **You add documents.** Someone uploads files through the web page.
2. **They are split into passages.** Each document is cut into short pieces of text.
3. **The passages are indexed.** Each passage gets an **embedding**: a list of numbers that
   captures what the passage is about, so passages with similar meaning get similar numbers. The
   passages and their embeddings are kept in a **vector store**, a database built to find the
   passages closest in meaning to a question.
4. **You ask a question.** The system finds the passages closest to it.
5. **The language model answers.** It writes an answer from those passages and lists them as
   its sources.

All of this runs on your own computer. (One option, off by default, has a hosted Claude model write
the answers. It sends each question, the passages found for it (with their source file names, in
the engineer format), the collection's answer rules and the names of any exact references shown to
Anthropic.) Documents are kept in **collections**: named groups of documents, for example one per
department or per project. Each question is asked of one
collection.

## What an organization gets

- **Privacy.** The whole system runs on one machine. By default only that machine can reach it.
  Sharing it with an office network is an option, and then it uses HTTPS, the same encrypted
  connection banks and shops use on the web. It can even be installed on a machine with no
  internet connection, from a bundle prepared elsewhere.
- **By default, no per-question cloud fees.** The language model and the model that makes
  embeddings run inside the system on your machine. By default, questions and documents aren't
  sent to a paid AI service; the hosted Claude option described above sends each question and the
  passages found for it to Anthropic, which bills each question.
- **Control over its data.** You decide who may use each collection. A log records who did what.
  Collections can be exported to files, encrypted by default, and brought back in, the system's
  data can be backed up into encrypted files, and a whole collection can be deleted.

## What it can do

- **Read common document types:** PDF, Word (.docx), plain text, Markdown, CSV, JSON and
  subtitle files (.srt, .vtt), and ZIP files holding them.
- **Read scanned PDFs:** a PDF that is only a picture of a page is read with OCR (optical
  character recognition: software that turns a picture of text into text).
- **Clean up documents first, if you want:** the language model can tidy raw documents and add
  a title and a short summary, and a person reviews the result before it is added.
- **Keep several collections**, each with its own settings for how documents are split and
  searched, and rebuild a collection with new settings without losing it if the rebuild fails.
- **Answer questions with sources:** each answer lists the passages it used and the files they
  came from.
- **Give people different roles:** End Users ask questions; Developers also add documents and
  tune settings; AI Engineers also manage users, access and the activity log.
- **Two-step sign-in:** users can add a code from an authenticator app, and it can be
  required for everyone.
- **Limit each collection** to named people or groups, or open it to every user.
- **Keep an activity log** of who did what, to which collection, and whether it worked.
- **Export and import collections** as files, encrypted by default, for example to move one to
  another machine.
- **Back up and restore** the system's data, encrypted.
- **Share with an office** over HTTPS.
- **Run in a question-only mode**, where no one can add or change documents.
- **Build test question sets** ("gold standard"): the language model drafts questions and answers
  from your documents, a person approves or edits them, and the set is saved in a format that
  outside evaluation tools read. rag-docker doesn't score answers itself.
- **Check its own health and speed:** a health page and response-time figures.

## How it protects data

rag-docker doesn't claim to be "secure" in general. These are the specific protections it has:

- **Sign-in comes first.** Apart from the sign-in page and a basic health check, nothing works
  without signing in, and each role sees only what it is allowed to.
- **Passwords aren't stored as written.** They are stored scrambled with a one-way method, so the
  stored form can't be turned back into the password.
- **Guessing is slowed down.** After 5 wrong passwords for an account within 15 minutes, that
  account is locked from that address for 15 minutes.
- **Two-step sign-in** is available, and can be required for everyone.
- **Collections can be limited** to named people or groups. A person without access can't tell
  the collection exists.
- **Backups are always encrypted, and exports are encrypted by default.** When the system is
  shared with an office, exports must be encrypted.
- **Activity is logged.** The text of questions is logged only if that setting is turned on;
  answers never are.

## What it takes to run

- **A computer:** the documented setup is a Mac with Apple Silicon running Docker Desktop.
  Docker needs about 12 GB of memory; with less, answers can fail.
- **Patience with answers:** the language model runs on the computer's main processor, not a
  graphics card, so an answer can take a while; the system waits up to 300 seconds for one.
- **A technical person to set it up:** someone comfortable with Docker and the command line
  installs it and creates the first administrator account. Setup steps are in
  [README.md](README.md).

## What it can't do yet

In plain terms, the main limits of this release. The full list is in the Limitations section of
[FEATURES.md](FEATURES.md#limitations).

- **Platforms:** it is documented for Macs with Apple Silicon only; Windows and standard (x86) Linux
  machines aren't supported setups yet. Without a separately installed model server, it doesn't
  use a graphics card. An offline bundle only works on the same kind of processor it was built on,
  and nothing checks that.
- **Documents:** no older Word (.doc), PowerPoint, Excel, web page, RTF or image files. Scanned
  PDFs are read with fixed settings, with no choice of language and no warning when little text
  comes out. You can't list or delete a single document in a collection: you replace it by
  uploading a file with the same name, or rebuild the collection. Documents are only added by
  upload, not picked up from a folder.
- **Answers:** each question uses the language model twice (once to rephrase the question for
  the search, once to answer), and the rephrasing can drop exact words you used. There is no
  second ranking step to pick the best passages, no keyword-only search and no way to filter by
  document details. Answers arrive all at once, not word by word. Each question stands alone:
  it doesn't remember the previous one. Nothing measures how good the answers are.
- **Accounts and access:** no single sign-on with an organization's existing accounts, no
  password reset by email (an administrator resets passwords), and accounts can be switched off
  but not deleted. Two-step sign-in works with authenticator codes only, not hardware keys.
  Access to a collection is all or nothing: what a person can do there is set by their role, and
  administrators can't be limited. Behind Docker Desktop, every user may look like the same
  address, so they share the limit on wrong passwords.
- **Hardening:** without office sharing, it uses plain HTTP on the machine itself. Common browser
  protection headers aren't set. Most stored data (the indexed passages, the kept copies of
  documents and the activity log) isn't encrypted on disk, and the activity log has no protection
  against being edited and isn't cleared by age.
- **Scale and operations:** it runs on one machine, with no second machine to take over if it
  fails. Adding documents is limited by the processor and can be slow. A backup stops the system,
  which must then be started again by hand; backups aren't scheduled and old ones aren't removed.
- **Switched off:** a connector for other AI tools (the "MCP server") is parked and doesn't work
  in this release. Optional monitoring exports are off by default.

## A note on answers and on industry rules

Answers come from a language model working from the passages it found. Check the listed sources
before relying on an answer.

This overview makes no claim that rag-docker meets the rules of any industry, profession or law.
